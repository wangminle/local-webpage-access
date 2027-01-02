"""托管流程测试（WBS-10 / WBS-11）。

静态流程用真实 builtin 网关做端到端；
前端构建流程用 monkeypatch 模拟 npm 命令，避免依赖 Node 环境。
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from local_webpage_access.config import Config, PortPool
from local_webpage_access.errors import BuildError, DockerError, HostingError
from local_webpage_access.hosting import (
    build_and_host_frontend,
    find_build_output,
    find_index_html,
    host_instance,
    host_static,
    run_command,
    stop_instance,
    sync_dir,
    sync_static_to_public,
)
from local_webpage_access.importer import build_manifest_from_detection
from local_webpage_access.models import Kind, ResourceProfile, Runtime, ServingMode, Status
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.scanner import DetectionResult

# ---- merged imports ----
import shlex
import sys
import threading
import zipfile
from fastapi.testclient import TestClient
from typer.testing import CliRunner
from local_webpage_access.cli import app
from local_webpage_access.errors import LifecycleError
from local_webpage_access.importer import Importer
from local_webpage_access.lifecycle import rebuild_instance
from local_webpage_access.models import ContainerConfig
from local_webpage_access.models import DesiredState
from local_webpage_access.models import EntryConfig
from local_webpage_access.models import InstanceManifest
from local_webpage_access.lifecycle import _compute_deployment_fingerprints
from local_webpage_access.lifecycle import instance_lock
import json
import sqlite3
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock
from local_webpage_access import daemon
from local_webpage_access import docker_runtime as dr
from local_webpage_access import workspace_migrate as wm
from local_webpage_access.errors import MigrateError
from local_webpage_access.init_workspace import init_workspace
import shutil
from contextlib import closing
from local_webpage_access.models import DatabaseConfig
from local_webpage_access.scanner import Scanner
from tests.scripts._helpers import make_container_manifest
from local_webpage_access import hosting
from local_webpage_access import rebuild_txn
from local_webpage_access.hosting import _rescue_container_data_before_rebuild as _real_rescue
from local_webpage_access.hosting import _ensure_static_port
from local_webpage_access.hosting import _gateway_holds_static_port
from local_webpage_access.ownership import Ownership
from local_webpage_access.static_gateway import StaticGateway
import contextlib
import yaml
from local_webpage_access.build_proxy import BuildProxy
from local_webpage_access.build_proxy import write_build_proxy
from local_webpage_access.config import load_config
from local_webpage_access.errors import ConfigError
from local_webpage_access.updater import UpdateOptions
from local_webpage_access.updater import migrate_config_defaults
from local_webpage_access.updater import run_update
from fastapi import Depends
from fastapi import FastAPI
from local_webpage_access import rollback
from local_webpage_access import scanner
from local_webpage_access import versions
from local_webpage_access.manager_history_routes import register_history_routes
from local_webpage_access.manager_history_routes import versions_payload
from tests.scripts import test_s3_01_rollback as s301


# ---- fixtures --------------------------------------------------------------


@pytest.fixture()
def workspace(workspace_root: Path) -> Workspace:
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    return ws


@pytest.fixture()
def registry(workspace_root: Path) -> Registry:
    workspace_root.joinpath("registry").mkdir(parents=True, exist_ok=True)
    reg = Registry(workspace_root / "registry" / "local-web.db")
    reg.open()
    yield reg
    reg.close()


@pytest.fixture()
def config(workspace_root: Path) -> Config:
    # 强制 builtin：host_static 用例依赖真实 builtin 静态子进程（pid/health/port
    # 回滚）。默认 staticGateway=caddy 在装了 caddy 的机器上会走 reload 路径使
    # 这些用例非确定性失败。caddy 专属行为（如别名片段）由各用例自设 config 覆盖。
    return Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050))


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _seed_static_instance(workspace: Workspace, registry: Registry, iid: str = "demo") -> None:
    """构造一个已导入的静态实例（current/ 含 index.html + manifest + registry 记录）。"""
    workspace.ensure_app_dirs(iid)
    current = workspace.app_current(iid)
    (current / "index.html").write_text("<html><body>hello</body></html>")
    (current / "style.css").write_text("body{}")
    detection = DetectionResult(
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        form="static",
        confidence="high",
    )
    manifest = build_manifest_from_detection(
        instance_id=iid,
        display_name="Demo",
        detection=detection,
        workspace=workspace,
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)


def _seed_frontend_instance(workspace: Workspace, registry: Registry, iid: str = "spa") -> None:
    """构造一个已导入的前端实例（current/ 含 package.json，build 脚本存在）。"""
    workspace.ensure_app_dirs(iid)
    current = workspace.app_current(iid)
    (current / "package.json").write_text(
        '{"dependencies":{"react":"^18"},"scripts":{"build":"vite build"}}'
    )
    detection = DetectionResult(
        kind=Kind.NODE,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        form="frontend-static",
        confidence="high",
        stack=["react"],
        entry={"install": "npm ci", "build": "npm run build", "start": None},
    )
    from local_webpage_access.models import EntryConfig

    detection.entry = EntryConfig(install="npm ci", build="npm run build")
    manifest = build_manifest_from_detection(
        instance_id=iid,
        display_name="Spa",
        detection=detection,
        workspace=workspace,
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)


# ---- 辅助函数 --------------------------------------------------------------

# ---- find_index_html ------------------------------------------------------


def test_find_index_html_top_level(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("x")
    assert find_index_html(tmp_path) == tmp_path / "index.html"


def test_find_index_html_subdir(tmp_path: Path) -> None:
    sub = tmp_path / "site"
    sub.mkdir()
    (sub / "index.html").write_text("x")
    assert find_index_html(tmp_path) == sub / "index.html"


def test_find_index_html_missing(tmp_path: Path) -> None:
    assert find_index_html(tmp_path) is None


def test_find_index_html_accepts_arbitrary_html_name(tmp_path: Path) -> None:
    """无 index.html 时，顶层任意 .html 可作为入口。"""
    page = tmp_path / "kakeya-3d-chapters.html"
    page.write_text("<html></html>", encoding="utf-8")
    assert find_index_html(tmp_path) == page


# ---- find_build_output ----------------------------------------------------


def test_find_build_output_dist(tmp_path: Path) -> None:
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "index.html").write_text("x")
    assert find_build_output(tmp_path) == tmp_path / "dist"


def test_find_build_output_empty_skipped(tmp_path: Path) -> None:
    (tmp_path / "dist").mkdir()  # 空目录
    assert find_build_output(tmp_path) is None


def test_find_build_output_none(tmp_path: Path) -> None:
    assert find_build_output(tmp_path) is None


def test_find_build_output_rejects_outside_hint(tmp_path: Path) -> None:
    """BUG-508：hint 指向仓库外目录时不得当作构建产物。"""
    project = tmp_path / "proj"
    outside = tmp_path / "shared" / "dist"
    project.mkdir()
    outside.mkdir(parents=True)
    (outside / "index.html").write_text("x", encoding="utf-8")
    assert find_build_output(project, hint="../shared/dist") is None


# ---- sync_dir / sync_static_to_public -------------------------------------


def test_sync_dir_copies_and_clears(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    (src / "a.txt").write_text("a")
    (src / "sub").mkdir()
    (src / "sub" / "b.txt").write_text("b")
    # dst 先有旧内容
    dst.mkdir()
    (dst / "old.txt").write_text("old")
    sync_dir(src, dst)
    assert (dst / "a.txt").read_text() == "a"
    assert (dst / "sub" / "b.txt").read_text() == "b"
    assert not (dst / "old.txt").exists()


def test_sync_dir_copy_failure_preserves_previous_public_tree(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "new.txt").write_text("new", encoding="utf-8")
    (dst / "old.txt").write_text("old", encoding="utf-8")
    monkeypatch.setattr(
        "local_webpage_access.restricted_fs.copy_regular_file_fd",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(OSError, match="disk full"):
        sync_dir(src, dst)
    assert (dst / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (dst / "new.txt").exists()


def test_sync_static_to_public_skips_engineering_files(tmp_path: Path) -> None:
    current = tmp_path / "current"
    public = tmp_path / "public"
    current.mkdir()
    (current / "index.html").write_text("x")
    (current / "package.json").write_text("{}")
    (current / "node_modules").mkdir()
    sync_static_to_public(current, public)
    assert (public / "index.html").exists()
    assert not (public / "package.json").exists()
    assert not (public / "node_modules").exists()


def test_build_cancel_restores_previous_observed_status(workspace, registry, config, monkeypatch) -> None:
    from local_webpage_access.errors import BuildCancelled
    from local_webpage_access.models import InstanceManifest

    _seed_frontend_instance(workspace, registry, "spa")
    registry.update_status("spa", Status.RUNNING.value)
    public = workspace.app_public("spa")
    public.mkdir(parents=True, exist_ok=True)
    (public / "index.html").write_text("old", encoding="utf-8")
    monkeypatch.setattr(
        "local_webpage_access.instance_settings.effective_build_env",
        lambda manifest: (_ for _ in ()).throw(BuildCancelled("cancelled")),
    )
    with pytest.raises(BuildCancelled):
        build_and_host_frontend(workspace, config, registry, "spa")
    assert registry.get_instance("spa")["status"] == Status.RUNNING.value
    assert InstanceManifest.load(workspace.app_manifest_path("spa")).status != Status.BUILDING


def test_flask_empty_db_condition_quotes_shell_path() -> None:
    from local_webpage_access.scanner import _flask_empty_db_condition

    condition = _flask_empty_db_condition("/tmp/path with space/app.db")
    assert "'/tmp/path with space/app.db'" in condition


# ---- run_command ----------------------------------------------------------


def test_run_command_success(tmp_path: Path) -> None:
    log = tmp_path / "out.log"
    # 跨平台简单命令：写一个文件
    import sys

    if sys.platform == "win32":
        cmd = "echo hello > result.txt"
    else:
        cmd = "echo hello > result.txt"
    run_command(cmd, cwd=tmp_path, log_path=log)
    assert (tmp_path / "result.txt").exists()
    assert log.is_file()


@pytest.mark.skipif(
    __import__("sys").platform == "win32",
    reason="POSIX shell 语义",
)
def test_run_command_stdout_not_duplicated(tmp_path: Path) -> None:
    """BUG-273：成功路径下 communicate 全量输出不应被二次 drain 翻倍。

    轮询取消循环里，首次 communicate 成功已返回全量 stdout；若再调一次
    communicate(timeout=5) 会重复返回同一份全量，导致构建日志翻倍。
    """
    log = tmp_path / "out.log"
    # 用 seq 5 输出 1..5：命令文本不含 "3"，输出含一个 "3"。
    # 若 stdout 被二次 drain 翻倍，"3" 会出现两次。
    run_command("seq 5", cwd=tmp_path, log_path=log)
    text = log.read_text(encoding="utf-8")
    numbered = [ln.strip() for ln in text.splitlines() if ln.strip().isdigit()]
    assert numbered == ["1", "2", "3", "4", "5"], f"stdout 被重复收集：\n{text}"


def test_run_command_rotates_log_before_append(tmp_path: Path, monkeypatch) -> None:
    """BUG-186：run_command 写日志须经 open_append（先滚动再追加）。"""
    from local_webpage_access import logs as logs_mod

    calls: list[Path] = []
    real = logs_mod.open_append

    def spy(path, **kwargs):
        calls.append(Path(path))
        return real(path, **kwargs)

    monkeypatch.setattr(logs_mod, "open_append", spy)
    log = tmp_path / "out.log"
    log.write_text("old", encoding="utf-8")
    run_command("echo hi", cwd=tmp_path, log_path=log)
    assert any(c == log or c.resolve() == log.resolve() for c in calls)


def test_run_command_failure(tmp_path: Path) -> None:
    log = tmp_path / "out.log"
    with pytest.raises(BuildError):
        run_command("exit 7", cwd=tmp_path, log_path=log)


def test_run_command_failure_message_points_to_build_log(tmp_path: Path) -> None:
    """BUG-875：BUILD_ERROR 消息须附 build.log 完整路径，便于定位细节日志。"""
    log = tmp_path / "apps" / "spa" / "logs" / "build.log"
    with pytest.raises(BuildError, match="详细日志见") as exc_info:
        run_command("exit 1", cwd=tmp_path, log_path=log)
    assert str(log) in str(exc_info.value)


def test_run_command_timeout_message_points_to_build_log(tmp_path: Path) -> None:
    """BUG-875：超时分支同样附日志路径。"""
    log = tmp_path / "build.log"
    with pytest.raises(BuildError, match="详细日志见"):
        run_command("exit 0", cwd=tmp_path, log_path=log, timeout=0)


# ---- BUG-860 / BUG-877：宿主安装命令工具链解析 -------------------------------


def _fake_which(monkeypatch, available: set[str]):
    """桩 hosting.shutil.which：available 集合内的可执行视为在 PATH。"""
    monkeypatch.setattr(
        "local_webpage_access.hosting.shutil.which",
        lambda name, path=None: f"/usr/bin/{name}" if name in available else None,
    )


def test_resolve_host_install_command_pm_on_path_drops_corepack_enable(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-860：pnpm 已在 PATH → 去掉 corepack enable 前缀直接执行（免 root）。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"pnpm", "corepack"})
    cmd = "corepack enable && pnpm install --frozen-lockfile"
    assert _resolve_host_install_command(cmd, tmp_path) == "pnpm install --frozen-lockfile"


def test_resolve_host_install_command_falls_back_to_corepack_exec(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-860：pnpm 不在 PATH 但 corepack 可用 → corepack pnpm（免 enable 形式）。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"corepack"})
    cmd = "corepack enable && pnpm install --frozen-lockfile"
    assert _resolve_host_install_command(cmd, tmp_path) == "corepack pnpm install --frozen-lockfile"


def test_resolve_host_install_command_keeps_original_when_nothing_available(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-860：corepack 与 pnpm 均不可用 → 原样执行（如实失败）。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, set())
    cmd = "corepack enable && yarn install --frozen-lockfile"
    assert _resolve_host_install_command(cmd, tmp_path) == cmd


def test_resolve_host_install_command_declared_package_manager_via_corepack(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-877：package.json 声明 pnpm@11.0.1 且 corepack 可用 → corepack 按需取声明版本。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"pnpm", "corepack"})
    (tmp_path / "package.json").write_text(
        '{"packageManager": "pnpm@11.0.1"}', encoding="utf-8"
    )
    cmd = "corepack enable && pnpm install --frozen-lockfile"
    assert (
        _resolve_host_install_command(cmd, tmp_path)
        == "corepack pnpm@11.0.1 install --frozen-lockfile"
    )


def test_resolve_host_install_command_declared_without_corepack_warns_and_uses_path(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-877：声明了版本但 corepack 不可用 → 退回 PATH 版本（告警留痕）。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"pnpm"})
    (tmp_path / "package.json").write_text(
        '{"packageManager": "pnpm@11.0.1"}', encoding="utf-8"
    )
    cmd = "corepack enable && pnpm install --frozen-lockfile"
    assert _resolve_host_install_command(cmd, tmp_path) == "pnpm install --frozen-lockfile"


def test_resolve_host_install_command_non_corepack_form_untouched(
    tmp_path: Path, monkeypatch
) -> None:
    """非 corepack enable && 形态（npm ci / npm install）原样返回。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"corepack"})
    assert _resolve_host_install_command("npm ci", tmp_path) == "npm ci"
    assert _resolve_host_install_command("npm install", tmp_path) == "npm install"


@pytest.mark.skipif(
    __import__("sys").platform == "win32",
    reason="POSIX 进程组语义",
)
def test_run_command_timeout_kills_child_tree(tmp_path: Path) -> None:
    """BUG-183：超时时杀整个进程树，不残留孙进程孤儿。"""
    import os
    import time

    log = tmp_path / "out.log"
    child_pid_file = tmp_path / "child.pid"
    # shell 启动后台 sleep 子进程、记录其 pid，然后 wait（阻塞直到超时触发）
    cmd = f"sleep 30 & echo $! > {child_pid_file}; wait"
    with pytest.raises(BuildError, match="超时"):
        run_command(cmd, cwd=tmp_path, log_path=log, timeout=2)
    time.sleep(0.5)  # 等 SIGKILL 生效
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text().strip())
    alive = True
    try:
        os.kill(child_pid, 0)
    except (ProcessLookupError, PermissionError):
        alive = False
    assert not alive, f"孙进程 {child_pid} 超时后仍存活（孤儿，BUG-183 未修）"


# ---- WBS-10 纯静态托管（端到端）------------------------------------------


def test_host_static_end_to_end(workspace: Workspace, registry: Registry, config: Config) -> None:
    _seed_static_instance(workspace, registry, "demo")
    manifest = host_static(workspace, config, registry, "demo")

    # manifest 状态
    assert manifest.status == Status.RUNNING
    assert manifest.runtime == Runtime.SHARED_STATIC
    assert manifest.static is not None
    assert manifest.static.hostPort is not None
    assert manifest.static.gateway in ("caddy", "builtin")
    assert manifest.static.enabled is True

    # public/ 已同步
    assert (workspace.app_public("demo") / "index.html").is_file()

    # registry
    row = registry.get_instance("demo")
    assert row["status"] == "running"

    # 清理子进程
    stop_instance(workspace, config, registry, "demo")


def test_host_static_missing_index_html(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    _seed_static_instance(workspace, registry, "demo")
    # 删掉 index.html
    (workspace.app_current("demo") / "index.html").unlink()

    with pytest.raises(HostingError, match="HTML"):
        host_static(workspace, config, registry, "demo")

    row = registry.get_instance("demo")
    assert row["status"] == "failed"


def test_host_static_arbitrary_html_entry_serves_root(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """仅有非 index 名 HTML 时也应托管，并使 GET / 可用（写入 public/index.html）。"""
    _seed_static_instance(workspace, registry, "chapters")
    current = workspace.app_current("chapters")
    # 换成非 index 入口
    (current / "index.html").unlink(missing_ok=True)
    (current / "kakeya-3d-chapters.html").write_text(
        "<html><body>chapters</body></html>", encoding="utf-8"
    )
    (current / "vendor").mkdir(exist_ok=True)
    (current / "vendor" / "a.js").write_text("1", encoding="utf-8")

    manifest = host_static(workspace, config, registry, "chapters")
    assert manifest.status == Status.RUNNING
    public = workspace.app_public("chapters")
    assert (public / "index.html").is_file()
    assert (public / "kakeya-3d-chapters.html").is_file()
    assert (public / "vendor" / "a.js").is_file()
    stop_instance(workspace, config, registry, "chapters")


def test_host_instance_dispatches_static(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    _seed_static_instance(workspace, registry, "demo")
    manifest = host_instance(workspace, config, registry, "demo")
    assert manifest.status == Status.RUNNING
    stop_instance(workspace, config, registry, "demo")


def test_stop_instance_disables_gateway(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    _seed_static_instance(workspace, registry, "demo")
    host_static(workspace, config, registry, "demo")
    ports = registry.allocated_ports()
    assert len(ports) == 1
    held_port = ports[0]

    manifest = stop_instance(workspace, config, registry, "demo")
    assert manifest.status == Status.STOPPED
    # BUG-045：静态实例 stop 后端口登记应保留（与容器路径一致），供 start 复用，
    # 避免端口被重新分配给其他实例而造成跨实例内容混淆。
    assert registry.allocated_ports() == [held_port]
    assert registry.port_owner(held_port) == "demo"
    row = registry.get_instance("demo")
    assert row["status"] == "stopped"


def test_stop_static_then_restart_reuses_port(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """BUG-045 回归：静态实例 stop 后再 start 复用同一端口，lanUrl 稳定。"""
    # 真实子进程使用独立端口池，不与并行测试共享 21000。
    start = min(_free_port(), 65525)
    config.portPool = PortPool(start=start, end=start + 10)
    _seed_static_instance(workspace, registry, "demo")
    first = host_static(workspace, config, registry, "demo")
    port = first.network.hostPort
    assert port is not None

    stop_instance(workspace, config, registry, "demo")
    # stop 后端口登记仍在
    assert port in registry.allocated_ports()

    second = host_static(workspace, config, registry, "demo")
    assert second.network.hostPort == port
    # BUG：泄漏兜底——第二次 start 又起了一个 http.server 子进程，必须 stop，
    # 否则跨用例累积孤儿进程会占满端口池（全量测试连跑即红）。
    stop_instance(workspace, config, registry, "demo")


def test_rehost_static_while_listening_reuses_port(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """BUG-631：静态站点仍在监听时再次 host（rebuild 路径）必须复用原端口。"""
    _seed_static_instance(workspace, registry, "demo")
    first = host_static(workspace, config, registry, "demo")
    port = first.network.hostPort
    assert port is not None

    second = host_static(workspace, config, registry, "demo")
    assert second.network.hostPort == port
    assert registry.port_owner(port) == "demo"
    stop_instance(workspace, config, registry, "demo")


def test_rehost_static_reallocates_when_live_port_is_not_own_site(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """端口上有监听者、但登记已不是本实例活跃站点时，不得把该端口当成可复用。"""
    _seed_static_instance(workspace, registry, "demo")
    first = host_static(workspace, config, registry, "demo")
    port = first.network.hostPort
    assert port is not None
    registry.set_static_enabled("demo", False)

    second = host_static(workspace, config, registry, "demo")
    assert second.network.hostPort != port
    stop_instance(workspace, config, registry, "demo")


def test_ensure_static_port_skips_foreign_listener_when_caddy_is_down(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """BUG-737：Caddy 已停、登记仍 enabled，外部进程占端口时不得复用。"""
    from local_webpage_access.hosting import _ensure_static_port
    from local_webpage_access.static_gateway import StaticGateway

    _seed_static_instance(workspace, registry, "demo")
    registry.upsert_static_site(
        "demo",
        {"root": "public", "gateway": "caddy", "hostPort": 21000, "enabled": True},
    )
    assert registry.allocate_port("demo", 21000)
    site = StaticGateway(workspace, config).site_config_path("demo")
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(":21000 {\n\troot * /tmp\n}\n", encoding="utf-8")
    monkeypatch.setattr("local_webpage_access.hosting.is_port_listening", lambda _p: True)
    monkeypatch.setattr("local_webpage_access.ports.is_port_in_use", lambda _p, **_k: False)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **_k: False)

    port, fresh = _ensure_static_port(workspace, config, registry, "demo")

    assert fresh is True
    assert registry.port_owner(port) == "demo"


def test_ensure_static_port_reuses_when_caddy_still_holds_port(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """本网关仍在线且站点配置绑着该端口时，监听中的端口可以复用。"""
    from local_webpage_access.hosting import _ensure_static_port
    from local_webpage_access.static_gateway import StaticGateway

    _seed_static_instance(workspace, registry, "demo")
    registry.upsert_static_site(
        "demo",
        {"root": "public", "gateway": "caddy", "hostPort": 21000, "enabled": True},
    )
    assert registry.allocate_port("demo", 21000)
    site = StaticGateway(workspace, config).site_config_path("demo")
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(":21000 {\n\troot * /tmp\n}\n", encoding="utf-8")
    monkeypatch.setattr("local_webpage_access.hosting.is_port_listening", lambda _p: True)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **_k: True)
    monkeypatch.setattr(
        "local_webpage_access.hosting._listen_process_names",
        lambda _p: ["caddy"],
    )

    port, fresh = _ensure_static_port(workspace, config, registry, "demo")

    assert fresh is False
    assert port == 21000


def test_stopped_static_port_not_reassigned(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """BUG-045 回归：静态实例 stop 后保留的端口不会被分配给另一实例。"""
    # 该用例连续启动两次真实服务，避免和其他测试会话共享 21000 端口池。
    start = min(_free_port(), 65525)
    config.portPool = PortPool(start=start, end=start + 10)
    _seed_static_instance(workspace, registry, "demo")
    _seed_static_instance(workspace, registry, "other")
    host_static(workspace, config, registry, "demo")
    demo_port = registry.allocated_ports()[0]

    stop_instance(workspace, config, registry, "demo")
    # demo 的端口仍登记在案，other 启动时不应抢到它
    host_static(workspace, config, registry, "other")
    ports = registry.allocated_ports()
    assert demo_port in ports
    assert registry.port_owner(demo_port) == "demo"
    other_port = next(p for p in ports if p != demo_port)
    assert registry.port_owner(other_port) == "other"
    # BUG：泄漏兜底——other 实例的 http.server 子进程仍在跑，必须 stop，
    # 否则跨用例累积孤儿进程会占满端口池（全量测试连跑即红）。
    stop_instance(workspace, config, registry, "other")


# ---- WBS-11 前端构建（mock npm）-------------------------------------------


def test_build_and_host_frontend_success(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    _seed_frontend_instance(workspace, registry, "spa")

    # 模拟 npm ci + npm run build：执行时创建 dist/index.html
    def fake_run(cmd, *, cwd, log_path, **kw):
        if "build" in cmd:
            dist = Path(cwd) / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("<html>built</html>")

        return _subprocess_completed(0)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)

    manifest = build_and_host_frontend(workspace, config, registry, "spa")
    assert manifest.status == Status.RUNNING
    assert (workspace.app_public("spa") / "index.html").is_file()

    # builds 表记录成功
    builds = registry.list_builds("spa")
    assert len(builds) == 1
    assert builds[0]["status"] == "success"

    # BUG-861：前端 SPA 站点生成的站点配置带 try_files history 路由回退
    from local_webpage_access.static_gateway import StaticGateway

    site_conf = StaticGateway(workspace, config).site_config_path("spa")
    assert "try_files {path} {path}/ /index.html" in site_conf.read_text(encoding="utf-8")

    stop_instance(workspace, config, registry, "spa")


def test_host_static_site_config_has_no_spa_fallback(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """BUG-861：纯静态站（folder 导入、无 entry.build）保持裸 file_server，不注入回退。"""
    _seed_static_instance(workspace, registry, "plain")

    host_static(workspace, config, registry, "plain")

    from local_webpage_access.static_gateway import StaticGateway

    site_conf = StaticGateway(workspace, config).site_config_path("plain")
    assert "try_files" not in site_conf.read_text(encoding="utf-8")

    stop_instance(workspace, config, registry, "plain")


def test_build_and_host_frontend_precompress_opt_in(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """P1 试点：仅显式开启 staticPrecompress 时构建产物生成侧车并启用预压缩。"""
    _seed_frontend_instance(workspace, registry, "spa")
    config.staticPrecompress = True

    def fake_run(cmd, *, cwd, log_path, **kw):
        if "build" in cmd:
            dist = Path(cwd) / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("<html>built</html>" * 50)
            (dist / "app.js").write_text("console.log('hello');" * 100)
            (dist / "logo.png").write_bytes(b"PNGDATA" * 20)
        return _subprocess_completed(0)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)

    manifest = build_and_host_frontend(workspace, config, registry, "spa")
    public = workspace.app_public("spa")
    assert (public / "index.html.gz").is_file()
    assert (public / "index.html.zst").is_file()
    assert (public / "app.js.gz").is_file()
    assert not (public / "logo.png.gz").exists()
    assert manifest.static is not None
    assert manifest.static.precompressed is True
    from local_webpage_access.static_gateway import StaticGateway

    site_conf = StaticGateway(workspace, config).site_config_path("spa")
    content = site_conf.read_text(encoding="utf-8")
    assert "precompressed br zstd gzip" in content

    stop_instance(workspace, config, registry, "spa")


def test_host_static_never_precompresses_user_directory(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """用户可编辑的纯静态目录即使全局开关为开也不生成预压缩侧车。"""
    _seed_static_instance(workspace, registry, "plain")
    config.staticPrecompress = True

    manifest = host_static(workspace, config, registry, "plain")
    public = workspace.app_public("plain")
    assert (public / "index.html").is_file()
    assert not list(public.rglob("*.gz"))
    assert not list(public.rglob("*.zst"))
    assert not list(public.rglob("*.br"))
    assert manifest.static is not None
    assert manifest.static.precompressed is False
    from local_webpage_access.static_gateway import StaticGateway

    site_conf = StaticGateway(workspace, config).site_config_path("plain")
    assert "precompressed" not in site_conf.read_text(encoding="utf-8")
    stop_instance(workspace, config, registry, "plain")


def test_build_and_host_frontend_resolves_corepack_install(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """BUG-860/877：宿主执行前安装命令经工具链解析（corepack enable 被改写）。"""
    from local_webpage_access.models import EntryConfig, InstanceManifest

    _seed_frontend_instance(workspace, registry, "spa")
    mpath = workspace.app_manifest_path("spa")
    manifest = InstanceManifest.load(mpath)
    manifest.entry = EntryConfig(
        install="corepack enable && pnpm install --frozen-lockfile",
        build="pnpm run build",
    )
    manifest.save(mpath)

    seen: list[str] = []

    def fake_run(cmd, *, cwd, log_path, env=None, **kw):
        seen.append(cmd)
        if "build" in cmd:
            dist = Path(cwd) / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("<html>built</html>")
        return _subprocess_completed(0)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)
    # pnpm 在 PATH 且 corepack 可用：安装命令应去掉 corepack enable 前缀
    monkeypatch.setattr(
        "local_webpage_access.hosting.shutil.which",
        lambda name, path=None: f"/usr/bin/{name}" if name in ("pnpm", "corepack") else None,
    )

    build_and_host_frontend(workspace, config, registry, "spa")

    assert seen[0] == "pnpm install --frozen-lockfile"

    stop_instance(workspace, config, registry, "spa")


def test_build_and_host_frontend_injects_build_env(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """DEV-132：manifest.buildEnv 注入安装/构建命令环境（os.environ 为底合并）。"""
    from local_webpage_access.models import InstanceManifest

    _seed_frontend_instance(workspace, registry, "spa")
    mpath = workspace.app_manifest_path("spa")
    manifest = InstanceManifest.load(mpath)
    manifest.buildEnv = {"VITE_BASE": "/alias-demo/"}
    manifest.save(mpath)

    seen: dict[str, dict | None] = {}

    def fake_run(cmd, *, cwd, log_path, env=None, **kw):
        seen[cmd] = env
        if "build" in cmd:
            dist = Path(cwd) / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("<html>built</html>")
        return _subprocess_completed(0)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)

    build_and_host_frontend(workspace, config, registry, "spa")

    import os

    assert len(seen) == 2  # install + build 均注入
    for cmd, env in seen.items():
        assert env is not None, f"{cmd} 未收到 env"
        assert env.get("VITE_BASE") == "/alias-demo/"
        # subprocess env 整体替换语义：须以 os.environ 为底，PATH 不得丢失
        assert env.get("PATH") == os.environ.get("PATH")

    stop_instance(workspace, config, registry, "spa")


def test_build_and_host_frontend_build_failure(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    _seed_frontend_instance(workspace, registry, "spa")

    def fake_run(cmd, *, cwd, log_path, **kw):
        raise BuildError("npm run build 失败", command=cmd, exit_code=1)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)

    with pytest.raises(BuildError):
        build_and_host_frontend(workspace, config, registry, "spa")

    # 状态：failed
    row = registry.get_instance("spa")
    assert row["status"] == "failed"

    # builds 表记录失败 + error_summary
    builds = registry.list_builds("spa")
    assert builds[0]["status"] == "failed"
    assert builds[0]["error_summary"]

    # 事件记录
    events = registry.list_events("spa")
    assert any(e["event_type"] == "error" for e in events)


def test_build_and_host_frontend_no_artifact(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """构建成功但无产物目录 → BuildError。"""
    _seed_frontend_instance(workspace, registry, "spa")

    def fake_run(cmd, *, cwd, log_path, **kw):
        # 不创建 dist/
        return _subprocess_completed(0)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)

    with pytest.raises(BuildError, match="产物"):
        build_and_host_frontend(workspace, config, registry, "spa")

    builds = registry.list_builds("spa")
    assert builds[0]["status"] == "failed"


def test_build_and_host_frontend_subdir_uses_subdir_cwd(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """BUG-503：frontend/ 子目录实例的 install/build 必须在子目录执行，
    否则 npm ci / npm run build 在 current/ 根找不到子包 package.json。"""
    from local_webpage_access.models import EntryConfig

    workspace.ensure_app_dirs("spa-sub")
    current = workspace.app_current("spa-sub")
    fe = current / "frontend"
    fe.mkdir()
    (fe / "package.json").write_text(
        '{"dependencies":{"vue":"^3"},"scripts":{"build":"vite build"}}'
    )

    detection = DetectionResult(
        kind=Kind.NODE,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        form="frontend-static",
        confidence="high",
        stack=["vue", "vite"],
        source_subdir="frontend",
    )
    detection.entry = EntryConfig(
        install="npm ci",
        build="npm run build",
        buildOutputDir="frontend/dist",
    )
    manifest = build_manifest_from_detection(
        instance_id="spa-sub",
        display_name="SpaSub",
        detection=detection,
        workspace=workspace,
    )
    manifest.save(workspace.app_manifest_path("spa-sub"))
    registry.upsert_from_manifest(manifest)

    cwds: list[Path] = []

    def fake_run(cmd, *, cwd, log_path, **kw):
        cwds.append(Path(cwd))
        if "build" in cmd:
            dist = Path(cwd) / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("<html>built</html>")
        return _subprocess_completed(0)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)

    built = build_and_host_frontend(workspace, config, registry, "spa-sub")
    assert built.status == Status.RUNNING
    # install 与 build 都在 frontend/ 子目录执行
    assert cwds and all(cwd == fe for cwd in cwds)
    # 产物来自 frontend/dist，被同步到 public/
    assert (workspace.app_public("spa-sub") / "index.html").is_file()

    stop_instance(workspace, config, registry, "spa-sub")


def test_build_and_host_frontend_rejects_source_subdir_escape(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """BUG-507：被污染的 sourceSubdir=../outside 不得成为 npm cwd。"""
    from local_webpage_access.models import EntryConfig

    workspace.ensure_app_dirs("spa-escape")
    current = workspace.app_current("spa-escape")
    outside = current.parent / "outside"
    outside.mkdir()
    (outside / "package.json").write_text('{"scripts":{"build":"vite build"}}')
    fe = current / "frontend"
    fe.mkdir()
    (fe / "package.json").write_text(
        '{"dependencies":{"vue":"^3"},"scripts":{"build":"vite build"}}'
    )

    detection = DetectionResult(
        kind=Kind.NODE,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        form="frontend-static",
        confidence="high",
        stack=["vue", "vite"],
        source_subdir="frontend",
    )
    detection.entry = EntryConfig(
        install="npm ci",
        build="npm run build",
        buildOutputDir="frontend/dist",
    )
    manifest = build_manifest_from_detection(
        instance_id="spa-escape",
        display_name="SpaEscape",
        detection=detection,
        workspace=workspace,
    )
    manifest.save(workspace.app_manifest_path("spa-escape"))
    registry.upsert_from_manifest(manifest)

    import local_webpage_access.hosting as hosting_mod

    real_load = hosting_mod._load_manifest

    def poisoned_load(ws, iid):
        loaded = real_load(ws, iid)
        loaded.sourceSubdir = "../outside"
        return loaded

    monkeypatch.setattr(hosting_mod, "_load_manifest", poisoned_load)

    cwds: list[Path] = []

    def fake_run(cmd, *, cwd, log_path, **kw):
        cwds.append(Path(cwd))
        return _subprocess_completed(0)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)

    with pytest.raises(BuildError):
        build_and_host_frontend(workspace, config, registry, "spa-escape")
    assert cwds == []
    assert not any(cwd.resolve() == outside.resolve() for cwd in cwds)


# ---- 辅助 ------------------------------------------------------------------


def _subprocess_completed(returncode: int):
    """构造一个假的 CompletedProcess。"""
    import subprocess

    return subprocess.CompletedProcess(args="cmd", returncode=returncode)


# ---- 回归测试：BUG-001/002/006 -------------------------------------------
#
# BUG-001：嵌套 index.html 未拍平，public/ 根目录缺少首页、健康检查误报成功
# BUG-002：对已运行的静态实例再次 start，旧进程成为孤儿、旧端口泄漏
# BUG-006：stop_instance 对容器实例静默无操作，CLI 仍报"已停止"


def _seed_nested_static_instance(
    workspace: Workspace, registry: Registry, iid: str = "demo"
) -> None:
    """构造一个 index.html 嵌套于子目录 site/ 的静态实例。"""
    workspace.ensure_app_dirs(iid)
    current = workspace.app_current(iid)
    (current / "site").mkdir()
    (current / "site" / "index.html").write_text("<html><body>nested</body></html>")
    (current / "site" / "style.css").write_text("body{}")
    detection = DetectionResult(
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        form="static",
        confidence="high",
    )
    manifest = build_manifest_from_detection(
        instance_id=iid,
        display_name="Demo",
        detection=detection,
        workspace=workspace,
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)


def test_host_static_nested_index_flattened_to_public_root(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """BUG-001：index.html 在 site/ 子目录时，应拍平到 public/index.html。"""
    _seed_nested_static_instance(workspace, registry, "demo")
    manifest = host_static(workspace, config, registry, "demo")
    assert manifest.status == Status.RUNNING

    public = workspace.app_public("demo")
    # index.html 已提升到 public/ 根（GET / 命中首页，而非目录列表）
    assert (public / "index.html").is_file()
    assert (public / "style.css").is_file()
    # 整个 current/ 被同步，原 site/ 子目录路径也保留（BUG-004 边界）
    assert (public / "site" / "index.html").is_file()

    stop_instance(workspace, config, registry, "demo")


def test_host_static_nested_index_preserves_root_sibling_resources(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """BUG-013：嵌套 index + 根目录同级资源（shared.css/README.md）不应丢失。

    复现：current/site/index.html（入口）与 current/shared.css 同级存在于根。
    修复前只同步 site/，根目录 sibling 全部丢失。
    """
    _seed_nested_static_instance(workspace, registry, "demo")
    current = workspace.app_current("demo")
    # 在 current/ 根目录追加同级资源
    (current / "shared.css").write_text(".shared{}")
    (current / "README.md").write_text("# demo")

    manifest = host_static(workspace, config, registry, "demo")
    assert manifest.status == Status.RUNNING

    public = workspace.app_public("demo")
    # index 所在子目录内容提升到 public/ 根
    assert (public / "index.html").is_file()
    assert (public / "style.css").is_file()
    # 根目录同级资源保留（修复前会丢失）
    assert (public / "shared.css").is_file()
    assert (public / "README.md").is_file()
    # 原子目录路径下的资源也仍在（绝对路径引用可命中）
    assert (public / "site" / "style.css").is_file()

    stop_instance(workspace, config, registry, "demo")


def test_host_static_restart_kills_old_process(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """BUG-002：再次 start 应停掉旧进程，不产生孤儿/端口泄漏。"""
    from local_webpage_access.static_gateway import StaticGateway

    _seed_static_instance(workspace, registry, "demo")
    host_static(workspace, config, registry, "demo")

    pid_path = workspace.run / "static-demo.pid"
    assert pid_path.is_file()
    old_pid = int(pid_path.read_text().strip())
    gw = StaticGateway(workspace, config)
    assert gw._pid_alive(old_pid)  # 旧进程确实在跑
    old_port_count = len(registry.allocated_ports())
    assert old_port_count == 1

    # 再次启动（重启用场景）
    manifest = host_static(workspace, config, registry, "demo")
    assert manifest.status == Status.RUNNING

    # 旧进程应已终止，没有孤儿
    assert not gw._pid_alive(old_pid)
    # 仍只有一个端口被占用（没有泄漏第二个端口）
    assert len(registry.allocated_ports()) == 1
    # 新进程在服务
    new_pid = int(pid_path.read_text().strip())
    assert new_pid != old_pid
    assert gw._pid_alive(new_pid)

    stop_instance(workspace, config, registry, "demo")


# ---- 回归测试：BUG-016 ----------------------------------------------------
#
# BUG-016：网关启用失败后已分配端口未回滚。_enable_static 在 gateway.enable
# 抛错时只往上传播异常，端口留在 registry；连续失败耗尽端口池。修复后失败
# 路径释放刚分配的端口。host_container 在 build/up 失败时同理释放实例端口。


def test_enable_static_keeps_external_lan_observation(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """重启/重建写回 network 时必须保留外部观测，不能 NetworkConfig(**entry) 整对象替换抹掉。"""
    from local_webpage_access.hosting import _enable_static
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.static_gateway import StaticGateway

    _seed_static_instance(workspace, registry, "demo")
    public = workspace.app_public("demo")
    public.mkdir(parents=True, exist_ok=True)
    path = workspace.app_manifest_path("demo")
    manifest = InstanceManifest.load(path)
    observation = {
        "vantage": "lan-client",
        "protocol": "http",
        "evidence": "content-match",
        "observedAt": "2026-10-22T04:00:00Z",
        "fingerprint": "keep-me",
        "statusCode": 200,
        "url": "http://10.180.105.74:8080/demo/",
    }
    manifest.network.externalLanObservation = observation
    manifest.save(path)
    monkeypatch.setattr(StaticGateway, "enable", lambda *a, **k: None)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "builtin")
    updated = _enable_static(workspace, config, registry, "demo", manifest, public)
    assert updated.network.externalLanObservation == observation
    updated.save(path)
    saved = InstanceManifest.load(path)
    assert saved.network.externalLanObservation == observation


def test_enable_static_releases_port_on_gateway_failure(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """BUG-016：gateway.enable 抛错时，_enable_static 应释放刚分配的端口。"""
    from local_webpage_access.hosting import _enable_static
    from local_webpage_access.static_gateway import StaticGateway

    _seed_static_instance(workspace, registry, "demo")
    public = workspace.app_public("demo")
    public.mkdir(parents=True, exist_ok=True)
    manifest = build_manifest_from_detection(
        instance_id="demo",
        display_name="Demo",
        detection=DetectionResult(
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            form="static",
            confidence="high",
        ),
        workspace=workspace,
    )

    # 让 gateway.enable 模拟失败
    def _boom(self, *a, **kw):
        raise RuntimeError("gateway boom")

    monkeypatch.setattr(StaticGateway, "enable", _boom)

    with pytest.raises(RuntimeError, match="gateway boom"):
        _enable_static(workspace, config, registry, "demo", manifest, public)

    # 端口不应残留在 registry
    assert registry.allocated_ports() == []


def test_host_static_releases_port_when_health_check_fails(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """BUG-016 端到端：健康检查失败 → host_static 抛错 → 端口不残留。"""
    from local_webpage_access.static_gateway import StaticGateway

    _seed_static_instance(workspace, registry, "demo")

    # 让 health_check 恒失败，触发 enable 内部回滚 + 抛错
    monkeypatch.setattr(StaticGateway, "health_check", lambda self, port, **kw: False)

    with pytest.raises(Exception):
        host_static(workspace, config, registry, "demo")

    # 失败后端口不应残留
    assert registry.allocated_ports() == []


def test_host_container_releases_port_on_build_failure(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """BUG-016：host_container 在 build/up 阶段失败时应释放实例端口。"""
    from local_webpage_access.hosting import host_container
    from tests.scripts._helpers import make_container_manifest

    workspace.ensure_app_dirs("api")
    m = make_container_manifest("api")
    m.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(m)

    # 让 ensure_available 通过，但 build 阶段抛错
    class _FakeRuntime:
        ensure_available = staticmethod(lambda: None)

        def __init__(self, *a, **kw):
            pass

        def is_running(self, iid):
            return False

        def down(self, iid, **kw):
            pass

        def build(self, iid, **kw):
            raise DockerError("build boom")

    monkeypatch.setattr("local_webpage_access.hosting.DockerRuntime", _FakeRuntime)

    with pytest.raises(DockerError, match="build boom"):
        host_container(workspace, config, registry, "api")

    # 端口不应残留（build 失败前 _ensure_container_port 已分配）
    assert registry.allocated_ports() == []


# ---- 回归测试：BUG-603（issue #16）、S2-08（issue #59）-------------------------
#
# BUG-603：daemon 进程触发的重建（reconcile 自动恢复 / inbox 处理）阶段
#          日志只落 daemon.log，lwa.log 看起来"构建卡死"。修复后非 CLI
#          来源把 lifecycle_stage 镜像进 lwa.log，行首带 source=<来源>；
#          CLI 进程本就把阶段写进 lwa.log，不重复镜像。


class _OkRuntime:
    """build/up 全成功 + 可观测身份的假 runtime。"""

    ensure_available = staticmethod(lambda: None)

    def __init__(self, *a, **kw):
        pass

    def is_running(self, iid):
        return False

    def down(self, iid, **kw):
        pass

    def build(self, iid, **kw):
        return None

    def up(self, iid, **kw):
        return None

    def container_id(self, iid, **kw):
        return "fake-cid"

    def image_id(self, iid, **kw):
        return "fake-iid"


def _seed_ok_container(workspace: Workspace, registry: Registry) -> None:
    from tests.scripts._helpers import make_container_manifest

    workspace.ensure_app_dirs("api")
    m = make_container_manifest("api")
    m.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(m)


def test_host_container_stages_mirrored_to_lwa_log_in_daemon_process(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """BUG-603 / S2-08：非 CLI 来源 lifecycle_stage 全量镜像到 lwa.log，带 source=。"""
    from local_webpage_access.hosting import host_container

    _seed_ok_container(workspace, registry)
    monkeypatch.setattr("local_webpage_access.hosting.DockerRuntime", _OkRuntime)
    monkeypatch.setattr(
        "local_webpage_access.hosting._evaluate_container_verification",
        lambda *a, **k: {"overall_status": "passed"},
    )
    monkeypatch.setenv("LWA_DAEMON_PROCESS", "1")
    monkeypatch.delenv("LWA_OP_SOURCE", raising=False)

    host_container(workspace, config, registry, "api")

    text = (workspace.logs / "lwa.log").read_text(encoding="utf-8")
    for stage in (
        "host_start",
        "dockerfile_ready",
        "compose_ready",
        "compose_build_start",
        "compose_build_done",
        "compose_up_start",
        "compose_up_done",
    ):
        assert f"source=daemon lifecycle_stage instance=api stage={stage}" in text


def test_host_container_stages_not_mirrored_outside_daemon_process(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """S2-08：CLI 来源（默认）不重复镜像，lwa.log 不出现 source= 阶段行。"""
    from local_webpage_access.hosting import host_container

    _seed_ok_container(workspace, registry)
    monkeypatch.setattr("local_webpage_access.hosting.DockerRuntime", _OkRuntime)
    monkeypatch.setattr(
        "local_webpage_access.hosting._evaluate_container_verification",
        lambda *a, **k: {"overall_status": "passed"},
    )
    monkeypatch.delenv("LWA_DAEMON_PROCESS", raising=False)
    monkeypatch.delenv("LWA_OP_SOURCE", raising=False)

    host_container(workspace, config, registry, "api")

    assert not (workspace.logs / "lwa.log").exists()


def test_host_container_keeps_reused_port_on_build_failure(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """复用旧端口时 build 失败不得释放端口登记（与静态网关 BUG-182 对称）。"""
    from local_webpage_access.hosting import host_container
    from tests.scripts._helpers import make_container_manifest

    workspace.ensure_app_dirs("api")
    m = make_container_manifest("api")
    m.container.hostPort = 18080
    m.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(m)
    assert registry.allocate_port("api", 18080)

    class _FakeRuntime:
        ensure_available = staticmethod(lambda: None)

        def __init__(self, *a, **kw):
            pass

        def is_running(self, iid):
            return False

        def down(self, iid, **kw):
            pass

        def build(self, iid, **kw):
            raise DockerError("build boom")

    monkeypatch.setattr("local_webpage_access.hosting.DockerRuntime", _FakeRuntime)
    monkeypatch.setattr("local_webpage_access.hosting.is_port_listening", lambda _p: False)

    with pytest.raises(DockerError, match="build boom"):
        host_container(workspace, config, registry, "api")

    assert 18080 in registry.allocated_ports()
    row = registry.get_container("api")
    assert row is not None
    assert int(row["host_port"]) == 18080


# ---- IMP-006 路径别名端到端 ------------------------------------------------
#
# 覆盖 WBS 006.06 的"端口 + 路径并存"流程：带 path_alias 的静态实例经
# host_static 后，hostPort 仍正常分配（端口可达），同时 network.routeMode=name
# / routeUrl 写入（路径可达）。并验证 Caddy 模式下别名片段落盘、stop 后清理。


def _seed_static_instance_with_alias(
    workspace: Workspace, registry: Registry, iid: str, alias: str
) -> None:
    """构造一个带路径别名的已导入静态实例。"""
    workspace.ensure_app_dirs(iid)
    current = workspace.app_current(iid)
    (current / "index.html").write_text("<html><body>hello</body></html>")
    detection = DetectionResult(
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        form="static",
        confidence="high",
    )
    manifest = build_manifest_from_detection(
        instance_id=iid,
        display_name="Demo",
        detection=detection,
        workspace=workspace,
        path_alias=alias,
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)


def test_host_static_with_alias_port_and_path_coexist(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """IMP-006：带别名的静态实例托管后端口与路径并存（builtin 模式）。

    builtin 模式无统一入口，别名片段不落盘，但 manifest 层的 routeMode/routeUrl
    仍正确写入——这是后端无关的纯数据层断言。hostPort 照常分配保证端口可达。
    """
    # 固定 lanIp + staticGatewayPort，使 routeUrl 可确定断言
    config.lanIpStrategy = "manual"
    config.manualLanIp = "192.168.1.100"
    config.staticGatewayPort = 8080

    # 真实子进程使用独立端口池，不与并行测试共享 21000。
    start = min(_free_port(), 65525)
    config.portPool = PortPool(start=start, end=start + 10)
    _seed_static_instance_with_alias(workspace, registry, "demo", "voiceprint")
    manifest = host_static(workspace, config, registry, "demo")

    # 端口侧：hostPort 已分配（端口可达）
    assert manifest.network.hostPort is not None
    assert manifest.network.hostPort in registry.allocated_ports()
    # 路径侧：routeMode=name，routeUrl 指向统一入口
    assert manifest.network.routeMode == "name"
    assert manifest.network.routeHost == "voiceprint"
    assert manifest.network.routeUrl == "http://192.168.1.100:8080/voiceprint/"
    # lanUrl 仍保留（端口直达）
    assert manifest.network.lanUrl is not None
    # static 配置保留别名
    assert manifest.static is not None
    assert manifest.static.routeMode == "name"
    assert manifest.static.routeHost == "voiceprint"

    stop_instance(workspace, config, registry, "demo")


def test_host_static_without_alias_keeps_port_mode(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """IMP-006：不传别名时默认行为不变（routeMode=port，无 routeUrl）。"""
    _seed_static_instance(workspace, registry, "demo")
    manifest = host_static(workspace, config, registry, "demo")

    assert manifest.network.routeMode == "port"
    assert manifest.network.routeHost is None
    assert manifest.network.routeUrl is None
    assert manifest.network.hostPort is not None
    assert manifest.static is not None
    assert manifest.static.routeMode == "port"
    assert manifest.static.routeHost is None

    stop_instance(workspace, config, registry, "demo")


def test_host_static_alias_writes_caddy_fragment(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """IMP-006：Caddy 模式下 host_static 应写出别名片段，stop 后清理。

    monkeypatch detect_backend→caddy 并 stub reload_all（无真实 caddy 二进制），
    验证 generate_alias_config 的落盘内容：handle_path 去前缀 + reverse_proxy +
    无尾斜杠 301。
    """
    from local_webpage_access.static_gateway import StaticGateway

    config.staticGateway = "caddy"
    config.lanIpStrategy = "manual"
    config.manualLanIp = "192.168.1.100"
    config.staticGatewayPort = 8080

    _seed_static_instance_with_alias(workspace, registry, "demo", "voiceprint")

    # 探测不到真实 caddy 时 detect_backend 会降级 builtin；强制走 caddy 路径
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticGateway, "reload_all", lambda self: None)
    monkeypatch.setattr(StaticGateway, "_sync_main_config", lambda self: None)

    manifest = host_static(workspace, config, registry, "demo")

    # 别名片段已落盘
    fragment = workspace.app_alias_config("demo")
    assert fragment.is_file()
    text = fragment.read_text(encoding="utf-8")
    assert "handle_path /voiceprint/*" in text
    assert "reverse_proxy 127.0.0.1:" in text
    assert "handle /voiceprint" in text
    assert "redir * /voiceprint/ permanent" in text

    # manifest 仍正确
    assert manifest.network.routeMode == "name"
    assert manifest.network.routeUrl == "http://192.168.1.100:8080/voiceprint/"

    stop_instance(workspace, config, registry, "demo")
    # stop 后别名片段已清理（disable 在 caddy 路径删除片段 + reload）
    assert not fragment.exists()


# ---- BUG-422：静态派生路径回写 ---------------------------------------------


def test_derived_path_host_static_refreshes_stale_paths(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    """host_static / _enable_static 成功后刷新 appPath 与 gatewayConfigPath。"""
    from local_webpage_access.models import InstanceManifest

    _seed_static_instance(workspace, registry, "demo")
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    external_zip = "/external/old.zip"
    manifest.appPath = "/old/workspace/apps/demo/current"
    manifest.sourceZipPath = external_zip
    if manifest.static is None:
        from local_webpage_access.models import StaticConfig

        manifest.static = StaticConfig(root="public", gateway="builtin")
    manifest.static.gatewayConfigPath = "/old/workspace/static-gateway/sites/demo.conf"
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)

    try:
        hosted = host_static(workspace, config, registry, "demo")
        expected_app = str(workspace.app_current("demo"))
        expected_gw = str(workspace.app_gateway_config("demo"))
        assert hosted.appPath == expected_app
        assert hosted.sourceZipPath == external_zip
        assert hosted.static is not None
        assert hosted.static.gatewayConfigPath == expected_gw

        reloaded = InstanceManifest.load(workspace.app_manifest_path("demo"))
        assert reloaded.appPath == expected_app
        assert reloaded.sourceZipPath == external_zip
        assert reloaded.static is not None
        assert reloaded.static.gatewayConfigPath == expected_gw

        row = registry.get_instance("demo")
        assert row is not None
        assert row["app_path"] == expected_app
        assert row["source_zip_path"] == external_zip
        srow = registry.get_static_site("demo")
        assert srow is not None
        assert srow["gateway_config_path"] == expected_gw
    finally:
        stop_instance(workspace, config, registry, "demo")


# ---- BUG-887：find_build_output 子包 hint 父目录回退 -------------------------


def test_find_build_output_hint_parent_fallback(tmp_path: Path) -> None:
    """BUG-887：hint 为 <pkg>/dist 而实际产物在 <pkg>/build（vite outDir、
    CRA/Docusaurus）时，先在子包目录内按常规候选名找，不误报未找到产物。"""
    pkg = tmp_path / "excalidraw-app"
    (pkg / "build").mkdir(parents=True)
    (pkg / "build" / "index.html").write_text("x", encoding="utf-8")
    assert find_build_output(tmp_path, hint="excalidraw-app/dist") == pkg / "build"


def test_find_build_output_hint_parent_priority_over_root(tmp_path: Path) -> None:
    """BUG-887：子包内的产物候选优先于根级同名目录（更具体的归属）。"""
    pkg = tmp_path / "web"
    (pkg / "out").mkdir(parents=True)
    (pkg / "out" / "index.html").write_text("x", encoding="utf-8")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "index.html").write_text("x", encoding="utf-8")
    assert find_build_output(tmp_path, hint="web/dist") == pkg / "out"


def test_find_build_output_hint_parent_missing_falls_back_to_root(tmp_path: Path) -> None:
    """BUG-887：子包目录无任何产物候选时，仍回退根级常规扫描。"""
    (tmp_path / "web").mkdir()
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "index.html").write_text("x", encoding="utf-8")
    assert find_build_output(tmp_path, hint="web/dist") == tmp_path / "dist"


def test_find_build_output_hint_parent_outside_not_scanned(tmp_path: Path) -> None:
    """BUG-887：越界 hint（../shared/dist）的父目录在仓库外，不得扫描其下候选。"""
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "shared" / "build"
    outside.mkdir(parents=True)
    (outside / "index.html").write_text("x", encoding="utf-8")
    assert find_build_output(project, hint="../shared/dist") is None


# ---- BUG-889：宿主构建命令的 corepack 工具链解析 ------------------------------


def test_resolve_host_build_command_declared_version_via_corepack(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-889：build 与 install 同一工具链——声明 yarn@4.5.1 且 corepack 可用
    时，yarn 开头的 build 也走 corepack 固定版本（不再裸跑 127/版本漂移）。"""
    from local_webpage_access.hosting import _resolve_host_build_command

    _fake_which(monkeypatch, {"corepack"})
    (tmp_path / "package.json").write_text(
        '{"packageManager": "yarn@4.5.1"}', encoding="utf-8"
    )
    assert (
        _resolve_host_build_command("yarn workspace excalidraw-app run build", tmp_path)
        == "corepack yarn@4.5.1 workspace excalidraw-app run build"
    )


def test_resolve_host_build_command_pm_on_path_runs_as_is(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-889：PATH 已有 pnpm 且未声明版本 → build 原样执行。"""
    from local_webpage_access.hosting import _resolve_host_build_command

    _fake_which(monkeypatch, {"pnpm", "corepack"})
    cmd = "pnpm --filter web run build"
    assert _resolve_host_build_command(cmd, tmp_path) == cmd


def test_resolve_host_build_command_corepack_proxy_when_pm_missing(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-889：pnpm 不在 PATH 但 corepack 可用 → corepack pnpm 代理形式。"""
    from local_webpage_access.hosting import _resolve_host_build_command

    _fake_which(monkeypatch, {"corepack"})
    assert (
        _resolve_host_build_command("pnpm run build", tmp_path)
        == "corepack pnpm run build"
    )


def test_resolve_host_build_command_npm_and_non_pm_untouched(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-889：npm run build / 非包管理器命令不经 corepack 改写。"""
    from local_webpage_access.hosting import _resolve_host_build_command

    _fake_which(monkeypatch, {"corepack"})
    assert _resolve_host_build_command("npm run build", tmp_path) == "npm run build"
    assert _resolve_host_build_command("vite build", tmp_path) == "vite build"


def test_read_declared_package_manager_strips_sha_suffix(tmp_path: Path) -> None:
    """BUG-889：packageManager 的 +sha 校验后缀须剥离——corepack CLI 的
    <pm>@<version> 参数只接受纯版本号。"""
    from local_webpage_access.hosting import _read_declared_package_manager

    (tmp_path / "package.json").write_text(
        '{"packageManager": "pnpm@9.12.0+sha512.1234abcd"}', encoding="utf-8"
    )
    assert _read_declared_package_manager(tmp_path) == ("pnpm", "9.12.0")


def test_resolve_host_build_command_and_chain_segments_all_resolved(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-896：monorepo 拓扑构建是 ``&&`` 多段命令——每段 yarn/pnpm 都须
    走同一工具链解析，不能只改写第一段（第二段裸跑仍会 127/版本漂移）。"""
    from local_webpage_access.hosting import _resolve_host_build_command

    _fake_which(monkeypatch, {"corepack"})
    (tmp_path / "package.json").write_text(
        '{"packageManager": "yarn@4.5.1"}', encoding="utf-8"
    )
    cmd = (
        "yarn workspace @excalidraw/core run build"
        " && yarn workspace excalidraw-app run build"
    )
    assert _resolve_host_build_command(cmd, tmp_path) == (
        "corepack yarn@4.5.1 workspace @excalidraw/core run build"
        " && corepack yarn@4.5.1 workspace excalidraw-app run build"
    )


def test_resolve_host_build_command_mixed_chain_only_pm_segments(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-896 对照：非 yarn/pnpm 开头的分段（npm/echo）保持原文不改写。"""
    from local_webpage_access.hosting import _resolve_host_build_command

    _fake_which(monkeypatch, {"corepack"})
    cmd = "npm run build && echo done"
    assert _resolve_host_build_command(cmd, tmp_path) == cmd


def test_read_declared_package_manager_rejects_non_version_chars(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-897：packageManager 版本号含白名单外字符（如注入串）时按未声明
    处理——版本号会被拼进宿主 sh -c 与 Dockerfile RUN，不得原样放行。"""
    from local_webpage_access.hosting import (
        _read_declared_package_manager,
        _resolve_host_build_command,
    )

    (tmp_path / "package.json").write_text(
        '{"packageManager": "pnpm@9.12.0; touch /tmp/lwa-pwned"}', encoding="utf-8"
    )
    assert _read_declared_package_manager(tmp_path) is None
    _fake_which(monkeypatch, {"corepack"})
    assert _resolve_host_build_command("pnpm run build", tmp_path) == "corepack pnpm run build"


# ---- BUG-902：构建子进程的 yarn/pnpm corepack shim ---------------------------


def test_frontend_needs_pm_shims_when_install_rewritten_to_corepack(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-902：install 已改写为 corepack 直跑且宿主无 yarn/pnpm——build 脚本
    内部嵌套调用（build: "yarn run compile"）没有入口会 127，需要 shim。"""
    from local_webpage_access.hosting import _frontend_needs_pm_shims

    _fake_which(monkeypatch, {"corepack"})
    assert _frontend_needs_pm_shims(
        tmp_path, "corepack pnpm install --frozen-lockfile", "npm run build"
    )


def test_frontend_needs_pm_shims_via_declared_pm_or_lockfile(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-902：命令本身不含 corepack（npm ci + npm run build），但项目声明
    packageManager=yarn 或存在 yarn.lock/pnpm-lock.yaml 时嵌套调用同样可能
    发生——宿主缺 yarn/pnpm 即需要 shim。"""
    from local_webpage_access.hosting import _frontend_needs_pm_shims

    _fake_which(monkeypatch, {"corepack"})
    (tmp_path / "package.json").write_text(
        '{"packageManager": "yarn@4.5.1"}', encoding="utf-8"
    )
    assert _frontend_needs_pm_shims(tmp_path, "npm ci", "npm run build")

    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "yarn.lock").write_text("", encoding="utf-8")
    assert _frontend_needs_pm_shims(tmp_path, "npm ci", "npm run build")


def test_frontend_needs_pm_shims_uses_build_path_not_process_path(
    tmp_path: Path, monkeypatch
) -> None:
    """CHK-431：进程 PATH 有 yarn/pnpm 而构建 PATH 没有时，仍要补 shim。"""
    from local_webpage_access.hosting import _frontend_needs_pm_shims

    def which(name: str, path: str | None = None) -> str | None:
        if path is not None:
            return None
        if name in {"yarn", "pnpm"}:
            return f"/usr/bin/{name}"
        return None

    monkeypatch.setattr("local_webpage_access.hosting.shutil.which", which)
    assert _frontend_needs_pm_shims(
        tmp_path,
        "corepack pnpm install --frozen-lockfile",
        "npm run build",
        path="/opt/empty-build-bin",
    )


def test_frontend_needs_pm_shims_false_when_both_pm_on_path(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-902：yarn 与 pnpm 都已在 PATH 时嵌套调用本就可行，无需 shim。"""
    from local_webpage_access.hosting import _frontend_needs_pm_shims

    _fake_which(monkeypatch, {"yarn", "pnpm", "corepack"})
    assert not _frontend_needs_pm_shims(
        tmp_path, "corepack pnpm install --frozen-lockfile", "npm run build"
    )


def test_frontend_needs_pm_shims_false_for_plain_npm_project(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-902 对照：纯 npm 项目（无 packageManager/无 yarn·pnpm 锁文件、
    命令不经 corepack）不引入 shim。"""
    from local_webpage_access.hosting import _frontend_needs_pm_shims

    _fake_which(monkeypatch, {"corepack"})
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    assert not _frontend_needs_pm_shims(tmp_path, "npm ci", "npm run build")


def test_ensure_corepack_shim_dir_none_without_corepack(
    workspace: Workspace, monkeypatch
) -> None:
    """BUG-902：corepack 不可用时返回 None（按原链路执行，如实失败）。"""
    from local_webpage_access.hosting import _ensure_corepack_shim_dir

    _fake_which(monkeypatch, set())
    assert _ensure_corepack_shim_dir(workspace) is None


def test_ensure_corepack_shim_dir_creates_and_reuses(
    workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    """BUG-902：corepack enable --install-directory 在工作区生成 yarn/pnpm
    shim（免 root），再次调用幂等复用同一目录。"""
    import os
    import stat

    from local_webpage_access.hosting import _ensure_corepack_shim_dir

    fake = tmp_path / "corepack"
    fake.write_text(
        "#!/bin/sh\n"
        '# fake corepack：corepack enable --install-directory <dir> yarn pnpm\n'
        'for n in yarn yarnpkg pnpm pnpx; do touch "$3/$n"; done\n',
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(
        "local_webpage_access.hosting.shutil.which",
        lambda name: str(fake) if name == "corepack" else None,
    )

    shim_dir = _ensure_corepack_shim_dir(workspace)
    assert shim_dir is not None
    assert (Path(shim_dir) / "yarn").is_file()
    assert (Path(shim_dir) / "pnpm").is_file()
    # 幂等复用（不重复执行 corepack enable）
    assert _ensure_corepack_shim_dir(workspace) == shim_dir
    assert os.pathsep not in shim_dir


# ---- merged from test_bug1003_zip_hostbuild_retry.py ----

def _make_python_zip(zip_path: Path) -> Path:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("requirements.txt", "flask\n")
        zf.writestr("app.py", "app = None\n")
    return zip_path


def _container_manifest(iid: str) -> InstanceManifest:
    return InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName=f"lwa-{iid}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        entry=EntryConfig(install="pip install -r requirements.txt", start="python app.py"),
        desiredState=DesiredState.RUNNING,
        status=Status.RUNNING,
    )


def _seed(workspace: Workspace, registry: Registry, manifest: InstanceManifest) -> None:
    workspace.ensure_app_dirs(manifest.id)
    current = workspace.app_current(manifest.id)
    current.mkdir(parents=True, exist_ok=True)
    (current / "app.py").write_text("app = None\n", encoding="utf-8")
    manifest.save(workspace.app_manifest_path(manifest.id))
    registry.upsert_from_manifest(manifest)


def _fake_host_container_ok(ws: Workspace, cfg, reg: Registry, iid: str, **_kw):
    from local_webpage_access.lifecycle import _compute_deployment_fingerprints

    manifest = InstanceManifest.load(ws.app_manifest_path(iid))
    manifest.status = Status.RUNNING
    manifest.deploymentFingerprints = _compute_deployment_fingerprints(ws, manifest)
    manifest.save(ws.app_manifest_path(iid))
    return manifest


# ---- lifecycle：pending 的置位 / 清位 / 保持 ----------------------------------


def test_host_build_failure_leaves_pending_flag(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """预构建失败 → BuildError，且 manifest.hostBuildPending 落盘为 True。"""
    monkeypatch.setattr(
        "local_webpage_access.hosting.host_container",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("失败时不应进入 host_container")),
    )
    manifest = _container_manifest("demo")
    manifest.hostBuild = "exit 3"
    _seed(workspace, registry, manifest)

    with pytest.raises(BuildError):
        rebuild_instance(workspace, config, registry, "demo", host_build=True)

    reloaded = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert reloaded.hostBuildPending is True


def test_successful_host_build_rebuild_clears_pending(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """重试成功（预构建 + 镜像构建）→ pending 立即收口为 False。"""
    monkeypatch.setattr(
        "local_webpage_access.hosting.host_container", _fake_host_container_ok
    )
    manifest = _container_manifest("demo")
    manifest.hostBuild = "echo rebuilt > built.txt"
    manifest.hostBuildPending = True
    _seed(workspace, registry, manifest)

    rebuild_instance(workspace, config, registry, "demo", host_build=True)

    reloaded = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert reloaded.hostBuildPending is False
    assert (workspace.app_current("demo") / "built.txt").is_file()


def test_explicit_host_build_opt_out_keeps_pending(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch
) -> None:
    """内部调用显式禁用预构建时不执行用户命令，也不误清 pending。"""
    monkeypatch.setattr(
        "local_webpage_access.hosting.host_container", _fake_host_container_ok
    )
    manifest = _container_manifest("demo")
    manifest.hostBuild = "echo rebuilt > built.txt"
    manifest.hostBuildPending = True
    _seed(workspace, registry, manifest)

    rebuild_instance(workspace, config, registry, "demo", host_build=False)

    reloaded = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert reloaded.hostBuildPending is True
    assert not (workspace.app_current("demo") / "built.txt").exists()


# ---- importer：同 hash 跳过对 pending 放行 ------------------------------------


def test_same_zip_reimport_not_skipped_when_pending(
    workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    """pending 实例同一 zip 重新 update 不再被 sourceZipHash 短路。"""
    importer = Importer(workspace, Config(), registry)
    zip_path = _make_python_zip(tmp_path / "site.zip")
    iid = importer.import_zip(zip_path).instance_id

    # 正常对照：无 pending 时同包更新 → skipped（既有 BUG-112 语义不变）。
    assert importer.update_zip(zip_path, iid, restart=False).skipped is True

    manifest = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert manifest.runtime.value == "docker-compose"
    manifest.hostBuild = "echo built > built.txt"
    manifest.hostBuildPending = True
    manifest.save(workspace.app_manifest_path(iid))

    result = importer.update_zip(zip_path, iid, restart=False)
    assert result.skipped is False
    # 重扫生成的新 manifest 保留 pending 与 hostBuild（本轮 needs_rebuild=False
    # 时也不会被默认值抹掉）。
    assert result.manifest.hostBuildPending is True
    assert result.manifest.hostBuild == "echo built > built.txt"


def test_pending_flag_survives_manifest_roundtrip(workspace: Workspace) -> None:
    """hostBuildPending 随 manifest 序列化往返，默认 False。"""
    manifest = _container_manifest("demo")
    assert manifest.hostBuildPending is False
    manifest.hostBuildPending = True
    manifest.save(workspace.app_manifest_path("demo"))
    assert InstanceManifest.load(workspace.app_manifest_path("demo")).hostBuildPending is True


def test_zip_hash_and_pending_are_committed_together(
    workspace, registry, config, tmp_path
) -> None:
    """导入后尚未进入重建就中断，也必须能同包重试，不能留新哈希/旧标记窗口。"""
    importer = Importer(workspace, config, registry)
    iid = importer.import_zip(_make_python_zip(tmp_path / "old.zip")).instance_id
    manifest = InstanceManifest.load(workspace.app_manifest_path(iid))
    manifest.hostBuild = "echo fresh > built.txt"
    manifest.desiredState = DesiredState.RUNNING
    manifest.status = Status.RUNNING
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    updated = _make_python_zip(tmp_path / "new.zip")
    with zipfile.ZipFile(updated, "a") as archive:
        archive.writestr("revision.txt", "new")

    result = importer.update_zip(updated, iid, restart=False)
    saved = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert saved.sourceZipHash == result.zip_hash
    assert saved.hostBuildPending is True
    retry = importer.update_zip(updated, iid, restart=True)
    assert retry.skipped is False
    assert retry.needs_rebuild is True


# ---- CLI：--sync 拒绝 zip 的提示包含重试入口 -----------------------------------


def test_sync_refusal_message_mentions_zip_retry(
    workspace: Workspace, registry: Registry, config: Config, monkeypatch, tmp_path: Path
) -> None:
    """zip 实例 rebuild --sync 的报错指明「同一 zip 重新 import 即可重试」。"""
    importer = Importer(workspace, Config(), registry)
    iid = importer.import_zip(_make_python_zip(tmp_path / "site.zip")).instance_id

    def open_env():
        reg = Registry(workspace.db_path)
        reg.open()
        return workspace, config, reg

    monkeypatch.setattr(
        "local_webpage_access.cli.lifecycle.open_workspace_registry", open_env
    )
    result = CliRunner().invoke(app, ["rebuild", iid, "--sync"])
    assert result.exit_code == 2
    assert "同一 zip 重新 import 即可重试" in result.output


@pytest.mark.parametrize("failure_stage", ["host", "image"])
@pytest.mark.parametrize("transport", ["cli", "api"])
def test_cli_same_zip_retry_rebuilds_artifact_and_clears_pending(
    workspace, registry, config, monkeypatch, tmp_path, failure_stage, transport, request
) -> None:
    """真实导入/CLI/预构建链：失败保旧，同包重试后产物进入重建且标记收口。"""
    from local_webpage_access.cli.importing import _do_update

    importer = Importer(workspace, config, registry)
    old = _make_python_zip(tmp_path / "old.zip")
    iid = importer.import_zip(old).instance_id
    ready = tmp_path / "dependency-ready"
    manifest = InstanceManifest.load(workspace.app_manifest_path(iid))
    manifest.status = Status.RUNNING
    manifest.desiredState = DesiredState.RUNNING
    manifest.container.containerId = "healthy-old"
    manifest.hostBuild = (
        f"test -f {shlex.quote(str(ready))} && printf fresh > frontend-artifact.txt"
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    updated = _make_python_zip(workspace.inbox / "new.zip")
    with zipfile.ZipFile(updated, "a") as archive:
        archive.writestr("revision.txt", "new")
    builds = []

    def host(ws, cfg, reg, target, **kwargs):
        builds.append((ws.app_current(target) / "frontend-artifact.txt").read_text())
        if failure_stage == "image" and len(builds) == 1:
            raise DockerError("controlled image build failure")
        return _fake_host_container_ok(ws, cfg, reg, target)

    monkeypatch.setattr("local_webpage_access.hosting.host_container", host)
    client = request.getfixturevalue("update_client") if transport == "api" else None

    def update():
        if client is not None:
            return client.post(
                f"/api/instances/{iid}/update",
                json={"zipPath": updated.name},
            )
        _do_update(
            importer, workspace, config, registry, zip_path=str(updated), instance_id=iid,
            restart=True, keep_data=True, yes=True, dry_run=False, force_kind_change=False,
        )

    if failure_stage == "image":
        ready.touch()
    if transport == "cli":
        with pytest.raises(BuildError if failure_stage == "host" else DockerError):
            update()
    else:
        response = update()
        assert response.status_code >= 400, response.text
    current = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert current.hostBuildPending is True, response.text if transport == "api" else ""
    assert current.status == Status.RUNNING
    assert current.container.containerId == "healthy-old"
    ready.touch()
    response = update()
    if client is not None:
        assert response.status_code == 200, response.text
        assert response.json()["rebuiltRuntime"] is True
    assert (workspace.app_current(iid) / "frontend-artifact.txt").read_text() == "fresh"
    assert builds == (["fresh"] if failure_stage == "host" else ["fresh", "fresh"])
    assert InstanceManifest.load(workspace.app_manifest_path(iid)).hostBuildPending is False
    # 成功后的第三次同包更新应恢复正常短路，不重复执行用户命令。
    before = len(builds)
    response = update()
    if client is not None:
        assert response.status_code == 200, response.text
        assert response.json()["skipped"] is True
    assert len(builds) == before


@pytest.fixture()
def update_client(workspace, registry, config, monkeypatch):
    from local_webpage_access.manager_api import create_app, ensure_token

    # 容器构建使用替身；不要让状态采集触碰宿主真实 Docker。
    monkeypatch.setattr("local_webpage_access.status.sync_status", lambda *a, **k: None)
    token = ensure_token(workspace)
    with TestClient(create_app(workspace, config, registry, token=token)) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client


def test_pending_write_failure_aborts_before_user_command(
    workspace, registry, config, monkeypatch
) -> None:
    """关键重试状态无法持久化时，禁止继续运行可能失败的用户命令。"""
    manifest = _container_manifest("demo")
    manifest.hostBuild = "printf executed > should-not-exist.txt"
    _seed(workspace, registry, manifest)
    real_save = InstanceManifest.save

    def save(self, path):
        if self.hostBuildPending:
            raise OSError("controlled manifest write failure")
        return real_save(self, path)

    monkeypatch.setattr(InstanceManifest, "save", save)
    monkeypatch.setattr("local_webpage_access.hosting.host_container", _fake_host_container_ok)
    with pytest.raises(OSError, match="controlled manifest write failure"):
        rebuild_instance(workspace, config, registry, "demo", host_build=True)
    assert not (workspace.app_current("demo") / "should-not-exist.txt").exists()
    assert InstanceManifest.load(workspace.app_manifest_path("demo")).status == Status.RUNNING


@pytest.mark.skipif(sys.platform == "win32", reason="取消探针使用 POSIX 子进程")
def test_cancelled_host_build_keeps_pending_and_old_service(
    workspace, registry, config, monkeypatch, tmp_path
) -> None:
    from local_webpage_access import lifecycle
    from local_webpage_access.build_queue import _reset_global_queue
    from tests.scripts.test_lifecycle import _assert_pid_dead, _capture, _wait_child_pid

    _reset_global_queue()
    child_pid_file = tmp_path / "host-child.pid"
    manifest = _container_manifest("demo")
    manifest.container.containerId = "healthy-old"
    manifest.hostBuild = f"sleep 60 & echo $! > {shlex.quote(str(child_pid_file))}; wait"
    _seed(workspace, registry, manifest)
    builds = []
    monkeypatch.setattr(
        "local_webpage_access.hosting.host_container", lambda *a, **k: builds.append(a)
    )
    errors = []
    worker = threading.Thread(
        target=_capture,
        args=(errors, rebuild_instance, workspace, config, registry, "demo"),
        kwargs={"host_build": True},
    )
    worker.start()
    try:
        child_pid = _wait_child_pid(child_pid_file)
        result = lifecycle.cancel_build(workspace, config, registry, "demo")
        assert result.outcome == "cancelled"
        worker.join(10)
        assert not worker.is_alive()
        assert len(errors) == 1 and isinstance(errors[0], LifecycleError), errors
        _assert_pid_dead(child_pid)
        current = InstanceManifest.load(workspace.app_manifest_path("demo"))
        assert current.hostBuildPending is True
        assert current.status == Status.RUNNING
        assert current.container.containerId == "healthy-old"
        assert registry.get_instance("demo")["status"] == Status.RUNNING.value
        assert builds == []
    finally:
        if worker.is_alive():
            lifecycle.cancel_build(workspace, config, registry, "demo")
            worker.join(10)
        _reset_global_queue()


# ---- merged from test_bug1010_update_retry.py ----

def _mark_deployed(workspace, manifest: InstanceManifest) -> None:
    manifest.container.containerId = "running-container"
    manifest.status = Status.RUNNING
    manifest.desiredState = DesiredState.RUNNING
    manifest.deploymentFingerprints = _compute_deployment_fingerprints(workspace, manifest)
    manifest.save(workspace.app_manifest_path(manifest.id))


def test_same_zip_retries_until_image_deploys_then_skips(
    workspace, registry, config, tmp_path: Path
) -> None:
    importer = Importer(workspace, config, registry)
    old = _make_python_zip(tmp_path / "old.zip")
    iid = importer.import_zip(old).instance_id
    manifest = InstanceManifest.load(workspace.app_manifest_path(iid))
    _mark_deployed(workspace, manifest)

    new = _make_python_zip(tmp_path / "new.zip")
    with zipfile.ZipFile(new, "a") as archive:
        archive.writestr("revision.txt", "new")
    first = importer.update_zip(new, iid, restart=True)
    assert first.skipped is False and first.needs_rebuild is True

    pending = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert pending.hostBuildPending is False
    assert pending.deploymentFingerprints["sourceHash"] == manifest.deploymentFingerprints["sourceHash"]
    retry = importer.update_zip(new, iid, restart=True)
    assert retry.skipped is False and retry.needs_rebuild is True

    _mark_deployed(workspace, InstanceManifest.load(workspace.app_manifest_path(iid)))
    assert importer.update_zip(new, iid, restart=True).skipped is True


def test_same_zip_skip_waits_for_instance_lock(
    workspace, registry, config, tmp_path: Path
) -> None:
    importer = Importer(workspace, config, registry)
    archive = _make_python_zip(tmp_path / "site.zip")
    iid = importer.import_zip(archive).instance_id
    started = threading.Event()
    finished = threading.Event()
    results = []
    errors = []

    def update() -> None:
        started.set()
        try:
            results.append(importer.update_zip(archive, iid))
        except Exception as exc:  # noqa: BLE001 - 传回主线程断言
            errors.append(exc)
        finally:
            finished.set()

    with instance_lock(workspace, iid):
        worker = threading.Thread(target=update)
        worker.start()
        assert started.wait(5)
        assert not finished.wait(0.2)
    worker.join(5)
    assert not worker.is_alive()
    assert errors == []
    assert len(results) == 1 and results[0].skipped is True


# ---- merged from test_bug763_765_migration_quiesce.py ----

@pytest.fixture()
def ws_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager",
        lambda *a, **k: None,
    )
    root = tmp_path / "old-ws"
    init_workspace(root, static_gateway="builtin")
    return root


@pytest.fixture(autouse=True)
def _guard_real_autostart_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """BUG-781 安全围栏：本文件任何测试不得改写宿主机真实自启动单元。

    快照经 ``autostart.installed_services`` 读到真实已装服务时，走完迁移的
    用例会在 regenerate 阶段对 pytest 临时目录执行真实 ``autostart.repair``，
    把 ``~/Library/LaunchAgents`` 里生产单元的 ``--workspace`` 重绑到临时路径
    （2026-10-13 曾致 runtime 工作区服务错绑中断 8.8 小时）。CI/未装服务的
    机器上此缺陷不可见，故按文件级围栏兜底；测试内的显式 patch 可覆盖本围栏。
    """

    def _forbid(*args: object, **kwargs: object) -> None:
        raise AssertionError("测试不得触碰真实自启动单元（BUG-781 围栏）")

    monkeypatch.setattr("local_webpage_access.autostart.installed_services", lambda *a, **k: [])
    monkeypatch.setattr("local_webpage_access.autostart.repair", _forbid)
    monkeypatch.setattr("local_webpage_access.autostart.enable", _forbid)
    monkeypatch.setattr("local_webpage_access.autostart.install", _forbid)


def _patch_services_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("local_webpage_access.autostart.disable", lambda *a, **k: None)
    monkeypatch.setattr("local_webpage_access.manager_service.stop_manager", lambda *a, **k: True)
    monkeypatch.setattr("local_webpage_access.gateway_service.stop_gateway", lambda *a, **k: True)
    monkeypatch.setattr("local_webpage_access.daemon.is_running", lambda *a, **k: False)
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda *a, **k: False)
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.is_gateway_running", lambda *a, **k: False
    )


def _patch_migrate_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    """move 之后阶段的副作用补丁（regenerate/restore/verify）。"""
    monkeypatch.setattr("local_webpage_access.lifecycle.start_instance", lambda *a, **k: None)
    monkeypatch.setattr(
        "local_webpage_access.autostart.repair",
        lambda *a, **k: (MagicMock(success=True), []),
    )
    monkeypatch.setattr("local_webpage_access.autostart.installed_services", lambda *a, **k: [])
    monkeypatch.setattr(
        "local_webpage_access.autostart.run_check",
        lambda *a, **k: MagicMock(overall="ok", items=[]),
    )

    class FakeGW:
        def __init__(self, *a, **k) -> None:
            pass

        def _sync_main_config(self) -> None:
            pass

    monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", FakeGW)
    monkeypatch.setattr(wm, "verify_migrate", lambda *a, **k: (True, []))


def _inject_live_daemon(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """daemon 终止失败（_terminate_pid=False）且 PID 存活、归属本工作区。"""
    cmdline = f"python local_webpage_access.daemon {Workspace(root).root}"
    monkeypatch.setattr(daemon, "is_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "read_pid_cmdline", lambda pid: cmdline)
    monkeypatch.setattr(daemon, "pid_cmdline_contains", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "_terminate_pid", lambda *a, **k: False)


def _spawn_dummy_daemon(ws: Workspace) -> subprocess.Popen:
    """真实休眠子进程，argv 含 daemon 与工作区归属特征（复现脚本手法）。"""
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(120)",
            "local_webpage_access.daemon",
            str(ws.root),
        ]
    )
    daemon.write_state(ws, daemon.DaemonState(enabled=True, pid=child.pid))
    return child


# ---- BUG-763（F02）：daemon 终止失败、PID 仍活时迁移不得进入 MOVE -----------


def test_quiesce_records_daemon_terminate_failure(
    ws_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(ws_root)
    daemon.write_state(ws, daemon.DaemonState(enabled=True, pid=999991))
    _patch_services_stopped(monkeypatch)
    _inject_live_daemon(monkeypatch, ws_root)

    from local_webpage_access.config import load_config

    reg = Registry(ws.db_path)
    reg.open()
    try:
        result = wm.quiesce_workspace(ws, load_config(ws), reg, wm.MigrateSnapshot())
    finally:
        reg.close()

    assert any("stop:daemon" in f for f in result.failures)
    assert any("daemon 仍在运行" in f for f in result.failures)


def test_run_migrate_aborts_when_daemon_terminate_fails(
    ws_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(ws_root)
    daemon.write_state(ws, daemon.DaemonState(enabled=True, pid=999991))
    _patch_services_stopped(monkeypatch)
    _inject_live_daemon(monkeypatch, ws_root)
    moved: list[tuple[Path, Path]] = []
    monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

    result = wm.run_migrate(ws_root, tmp_path / "new-ws", yes=True)

    assert result.ok is False
    assert result.phase == wm.MigratePhase.QUIESCE.value
    assert "迁移前停机未完成" in (result.error or "")
    assert moved == []
    assert ws_root.is_dir()
    journal = wm.read_journal(Workspace(ws_root))
    assert journal is not None and journal["phase"] == wm.MigratePhase.QUIESCE.value


def test_run_migrate_resume_reblocks_when_daemon_still_alive(
    ws_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resume 重跑 QUIESCE：停机仍失败时必须再次中止，不得带着活进程进 MOVE。"""
    ws = Workspace(ws_root)
    daemon.write_state(ws, daemon.DaemonState(enabled=True, pid=999991))
    wm.write_journal(
        ws,
        {
            "phase": "quiesce",
            "old": str(ws_root.resolve()),
            "new": str((tmp_path / "new-ws").resolve()),
            "snapshot": wm.MigrateSnapshot(captured_at="2026-10-13T00:00:00Z").to_dict(),
        },
    )
    _patch_services_stopped(monkeypatch)
    _inject_live_daemon(monkeypatch, ws_root)
    moved: list[tuple[Path, Path]] = []
    monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

    result = wm.run_migrate(ws_root, tmp_path / "new-ws", yes=True, resume=True)

    assert result.ok is False
    assert result.phase == wm.MigratePhase.QUIESCE.value
    assert moved == []
    assert ws_root.is_dir()


def test_run_migrate_force_quiesce_bypasses_daemon_failure(
    ws_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(ws_root)
    daemon.write_state(ws, daemon.DaemonState(enabled=True, pid=999991))
    _patch_services_stopped(monkeypatch)
    _inject_live_daemon(monkeypatch, ws_root)
    moved: list[tuple[Path, Path]] = []
    monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

    result = wm.run_migrate(ws_root, tmp_path / "new-ws", yes=True, force_quiesce=True)

    assert len(moved) == 1
    assert "迁移前停机未完成" not in (result.error or "")


def test_quiesce_passes_when_daemon_terminates(
    ws_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对照：终止成功（_terminate_pid=True）时停机步骤不再误报失败。"""
    ws = Workspace(ws_root)
    daemon.write_state(ws, daemon.DaemonState(enabled=True, pid=999991))
    _patch_services_stopped(monkeypatch)
    terminated: list[int] = []
    cmdline = f"python local_webpage_access.daemon {ws.root}"

    def _fake_terminate(pid: int, **k: object) -> bool:
        terminated.append(pid)
        return True

    monkeypatch.setattr(daemon, "_terminate_pid", _fake_terminate)
    monkeypatch.setattr(daemon, "is_pid_alive", lambda pid: pid not in terminated)
    monkeypatch.setattr(
        daemon,
        "read_pid_cmdline",
        lambda pid: None if pid in terminated else cmdline,
    )
    monkeypatch.setattr(
        daemon, "pid_cmdline_contains", lambda pid, *n: pid not in terminated
    )

    from local_webpage_access.config import load_config

    reg = Registry(ws.db_path)
    reg.open()
    try:
        result = wm.quiesce_workspace(ws, load_config(ws), reg, wm.MigrateSnapshot())
    finally:
        reg.close()

    assert result.failures == []


# ---- BUG-764（F03）：Docker 查询失败不得被当成"容器已停止" -------------------


def _make_compose_instance(ws: Workspace) -> None:
    compose = ws.app_compose_path("demo")
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    conn = sqlite3.connect(ws.db_path)
    try:
        conn.execute(
            "INSERT INTO instances (id, name, version, kind, runtime, serving_mode, "
            "status, desired_state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("demo", "demo", "1", "app", "docker", "container", "running", "running", "t", "t"),
        )
        conn.commit()
    finally:
        conn.close()


_FAILED_PS = SimpleNamespace(
    ok=False,
    returncode=1,
    stdout="",
    stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
    "Is the docker daemon running?",
)


def test_verify_quiesced_blocks_when_docker_query_fails(
    ws_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(ws_root)
    _make_compose_instance(ws)
    registry = MagicMock()
    registry.list_instances.return_value = [{"id": "demo"}]
    monkeypatch.setattr(dr, "_execute", lambda *a, **k: _FAILED_PS)

    from local_webpage_access.config import load_config

    result = wm.QuiesceResult()
    wm._verify_quiesced(ws, load_config(ws), registry, result)

    assert result.failures
    assert any("无法确认已停止" in f for f in result.failures)


def test_verify_quiesced_passes_when_no_running_container(
    ws_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对照：查询成功且无运行容器（ps -q 空输出）时不计失败。"""
    ws = Workspace(ws_root)
    _make_compose_instance(ws)
    registry = MagicMock()
    registry.list_instances.return_value = [{"id": "demo"}]
    monkeypatch.setattr(
        dr, "_execute", lambda *a, **k: SimpleNamespace(ok=True, returncode=0, stdout="", stderr="")
    )
    _patch_services_stopped(monkeypatch)

    from local_webpage_access.config import load_config

    result = wm.QuiesceResult()
    wm._verify_quiesced(ws, load_config(ws), registry, result)

    assert result.failures == []


def test_run_migrate_aborts_when_docker_query_fails(
    ws_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(ws_root)
    _make_compose_instance(ws)
    _patch_services_stopped(monkeypatch)
    monkeypatch.setattr(wm, "_compose_down", lambda *a, **k: None)
    monkeypatch.setattr(dr, "_execute", lambda *a, **k: _FAILED_PS)
    moved: list[tuple[Path, Path]] = []
    monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

    result = wm.run_migrate(ws_root, tmp_path / "new-ws", yes=True)

    assert result.ok is False
    assert result.phase == wm.MigratePhase.QUIESCE.value
    assert "无法确认已停止" in (result.error or "")
    assert moved == []
    assert ws_root.is_dir()


# ---- BUG-765（F04）：回滚同样受停机安全门约束，显式 force 才允许搬移 --------


def _rollback_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    old = tmp_path / "old-ws"
    new = tmp_path / "new-ws"
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager",
        lambda *a, **k: None,
    )
    init_workspace(new, static_gateway="builtin")
    wm.write_journal(
        Workspace(new),
        {
            "old": str(old),
            "new": str(new),
            "phase": "complete",
            "snapshot": wm.MigrateSnapshot().to_dict(),
        },
    )
    return old, new


def test_rollback_aborts_when_quiesce_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = _rollback_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(
        wm,
        "quiesce_workspace",
        lambda *a, **k: wm.QuiesceResult(failures=["实例 demo：容器仍在运行"]),
    )
    moved: list[tuple[Path, Path]] = []
    monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

    with pytest.raises(MigrateError, match="回滚前停机未完成"):
        wm.run_migrate(old, new, rollback=True)

    assert moved == []
    assert new.is_dir() and not old.exists()
    journal = wm.read_journal(Workspace(new))
    assert journal is not None and journal["phase"] == "complete"


def test_rollback_aborts_when_quiesce_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = _rollback_fixture(tmp_path, monkeypatch)

    def _boom(*a, **k):
        raise RuntimeError("停机步骤崩溃")

    monkeypatch.setattr(wm, "quiesce_workspace", _boom)
    moved: list[tuple[Path, Path]] = []
    monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

    with pytest.raises(MigrateError, match="回滚前停机未完成"):
        wm.run_migrate(old, new, rollback=True)

    assert moved == []
    assert new.is_dir() and not old.exists()


def test_rollback_force_quiesce_bypasses_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = _rollback_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(
        wm,
        "quiesce_workspace",
        lambda *a, **k: wm.QuiesceResult(failures=["实例 demo：容器仍在运行"]),
    )
    moved: list[tuple[Path, Path]] = []
    monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

    result = wm.run_migrate(old, new, rollback=True, force_quiesce=True)

    assert len(moved) == 1
    assert result.ok
    assert result.phase == "rollback"
    journal = wm.read_journal(Workspace(old))
    assert journal is not None and journal["phase"] == "rollback"
    assert json.loads((old / "run" / wm.JOURNAL_NAME).read_text(encoding="utf-8"))


# ---- BUG-776：命令行查询失败 = 归属无法确认，必须阻断且不得误杀/清 PID -------


def test_run_migrate_blocks_when_daemon_cmdline_unreadable(
    ws_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实休眠子进程作 daemon，仅注入 read_pid_cmdline=None：迁移阻断、
    不终止未知进程、PID 不被静默清除。"""
    ws = Workspace(ws_root)
    child = _spawn_dummy_daemon(ws)
    try:
        _patch_services_stopped(monkeypatch)
        monkeypatch.setattr(daemon, "read_pid_cmdline", lambda pid: None)
        attempted: list[int] = []
        monkeypatch.setattr(
            daemon, "_terminate_pid", lambda pid, **k: attempted.append(pid) or False
        )
        moved: list[tuple[Path, Path]] = []
        monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

        result = wm.run_migrate(ws_root, tmp_path / "new-ws", yes=True)

        assert result.ok is False
        assert result.phase == wm.MigratePhase.QUIESCE.value
        assert "无法确认" in (result.error or "")
        assert moved == []
        assert attempted == []
        assert child.poll() is None
        state = daemon.read_state(ws)
        assert state is not None and state.pid == child.pid
        assert ws_root.is_dir()
    finally:
        child.terminate()
        child.wait(timeout=10)


def test_quiesce_foreign_daemon_pid_does_not_block(
    ws_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对照：PID 存活但命令行明确属于其他进程（可读的 foreign）不阻断迁移。"""
    import os

    ws = Workspace(ws_root)
    daemon.write_state(ws, daemon.DaemonState(enabled=True, pid=os.getpid()))
    _patch_services_stopped(monkeypatch)

    from local_webpage_access.config import load_config

    reg = Registry(ws.db_path)
    reg.open()
    try:
        result = wm.quiesce_workspace(ws, load_config(ws), reg, wm.MigrateSnapshot())
    finally:
        reg.close()

    assert result.failures == []


# ---- BUG-777：MOVE 阶段 journal 的 resume 必须重新过停机安全门 ---------------


def _write_move_journal(ws: Workspace, new: Path) -> None:
    wm.write_journal(
        ws,
        {
            "old": str(ws.root),
            "new": str(new),
            "phase": "move",
            "moving": True,
            "snapshot": wm.MigrateSnapshot(captured_at="2026-10-13T00:00:00Z").to_dict(),
        },
    )


def test_resume_move_requiesces_and_blocks_when_daemon_alive(
    ws_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """rename 前中断留下 phase=move journal；恢复后旧目录 daemon 复活，
    resume 必须重新停机校验，失败即阻断不搬移。"""
    ws = Workspace(ws_root)
    new = tmp_path / "new-ws"
    child = _spawn_dummy_daemon(ws)
    try:
        _write_move_journal(ws, new)
        _patch_services_stopped(monkeypatch)
        attempted: list[int] = []
        monkeypatch.setattr(
            daemon, "_terminate_pid", lambda pid, **k: attempted.append(pid) or False
        )
        moved: list[tuple[Path, Path]] = []
        monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

        result = wm.run_migrate(ws_root, new, yes=True, resume=True)

        assert attempted == [child.pid]
        assert moved == []
        assert result.ok is False
        assert result.phase == wm.MigratePhase.MOVE.value
        assert "停机未完成" in (result.error or "")
        assert child.poll() is None
        state = daemon.read_state(ws)
        assert state is not None and state.pid == child.pid
        assert ws_root.is_dir() and not new.exists()
    finally:
        child.terminate()
        child.wait(timeout=10)


def test_resume_move_force_quiesce_proceeds(
    ws_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(ws_root)
    new = tmp_path / "new-ws"
    child = _spawn_dummy_daemon(ws)
    try:
        _write_move_journal(ws, new)
        _patch_services_stopped(monkeypatch)
        _patch_migrate_tail(monkeypatch)
        monkeypatch.setattr(daemon, "_terminate_pid", lambda *a, **k: False)
        moved: list[tuple[Path, Path]] = []
        monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

        result = wm.run_migrate(ws_root, new, yes=True, resume=True, force_quiesce=True)

        assert len(moved) == 1
        assert "停机未完成" not in (result.error or "")
    finally:
        child.terminate()
        child.wait(timeout=10)


def test_resume_move_after_rename_skips_requiesce(
    ws_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """目录已搬到 NEW 的 MOVE journal resume：不再搬移也不再停机，继续后续阶段。"""
    ws = Workspace(ws_root)
    new = tmp_path / "new-ws"
    child = _spawn_dummy_daemon(ws)
    try:
        _write_move_journal(ws, new)
        ws_root.rename(new)
        ws_new = Workspace(new)
        _patch_services_stopped(monkeypatch)
        _patch_migrate_tail(monkeypatch)
        quiesce_calls: list[bool] = []
        original = wm.quiesce_workspace

        def _count_quiesce(*a: object, **k: object):
            quiesce_calls.append(True)
            return original(*a, **k)

        monkeypatch.setattr(wm, "quiesce_workspace", _count_quiesce)
        moved: list[tuple[Path, Path]] = []
        monkeypatch.setattr(wm, "move_workspace_root", lambda o, n: moved.append((o, n)))

        result = wm.run_migrate(ws_root, new, yes=True, resume=True)

        assert moved == []
        assert quiesce_calls == []
        assert result.ok, result.error
        assert result.phase == wm.MigratePhase.COMPLETE.value
        assert new.is_dir() and not ws_root.exists()
        journal = wm.read_journal(ws_new)
        assert journal is not None and journal["phase"] == "complete"
    finally:
        child.terminate()
        child.wait(timeout=10)


def test_resume_move_requiesce_succeeds_and_moves(
    ws_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对照：MOVE journal resume 时旧目录服务确已停止 → 重新校验通过后完成搬移。"""
    ws = Workspace(ws_root)
    new = tmp_path / "new-ws"
    _write_move_journal(ws, new)
    _patch_services_stopped(monkeypatch)
    _patch_migrate_tail(monkeypatch)

    result = wm.run_migrate(ws_root, new, yes=True, resume=True)

    assert result.ok, result.error
    assert result.phase == wm.MigratePhase.COMPLETE.value
    assert new.is_dir() and not ws_root.exists()
    journal = wm.read_journal(Workspace(new))
    assert journal is not None and journal["phase"] == "complete"


# ---- merged from test_bug919_921.py ----

# ---- BUG-919：runtime recreate 路径同样先救出可写层数据 ----------------------


def _write_flask_instance_app(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    pkg = root / "flaskr"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "import os\n"
        "from flask import Flask\n"
        "def create_app():\n"
        "    app = Flask(__name__, instance_relative_config=True)\n"
        "    app.config['DATABASE'] = os.path.join(app.instance_path, 'flaskr.sqlite')\n"
        "    return app\n",
        encoding="utf-8",
    )


def test_recreate_container_runtime_rescues_before_replace(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-919：只改 runtimeConfigHash 的 start/restart 走 force-recreate，
    旧容器可写层里的 instance 库必须先救出，再停机替换。"""
    from unittest.mock import MagicMock

    from local_webpage_access import hosting

    workspace.ensure_app_dirs("recreate")
    _write_flask_instance_app(workspace.app_current("recreate"))
    workspace.app_compose_path("recreate").write_text("services: {}\n")
    workspace.app_env_path("recreate").write_text("FOO=bar\n")

    manifest = InstanceManifest(
        id="recreate",
        name="recreate",
        version="1",
        kind=Kind.PYTHON,
        stack=["flask"],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        hasDatabase=True,
        database=DatabaseConfig(type="sqlite"),
        container=ContainerConfig(
            projectName="lwa-recreate",
            composePath=str(workspace.app_compose_path("recreate")),
            dockerfilePath=str(workspace.app_dockerfile_path("recreate")),
            hostPort=21101,
            internalPort=8000,
            containerId="cid-old",
            imageId="sha256:old",
        ),
    )
    manifest.save(workspace.app_manifest_path("recreate"))
    registry.upsert_from_manifest(manifest)

    order: list[str] = []

    class _FakeRuntime:
        def __init__(self, ws, reg):
            self.up_kwargs = {}

        def is_running(self, iid):
            return True

        def stop(self, iid):
            order.append("stop")

        def up(self, iid, *, force_recreate=False):
            order.append("up")
            self.up_kwargs = {"force_recreate": force_recreate}

        def container_id(self, iid):
            return "cid-new"

        def image_id(self, iid):
            return "sha256:old"

        def rescue_container_data(self, iid, host_data, candidates):
            order.append("rescue_data")
            return 0

        def rescue_bound_directory(self, iid, host_dir, container_path, **kw):
            order.append(f"rescue_instance:{container_path}")
            return 0

    fake = _FakeRuntime(workspace, registry)
    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock())
    hosting.DockerRuntime.ensure_available = lambda: None
    hosting.DockerRuntime.return_value = fake
    monkeypatch.setattr(
        hosting,
        "_evaluate_container_verification",
        lambda *a, **k: {"overall_status": "passed", "liveness_passed": True},
    )

    hosting.recreate_container_runtime(workspace, config, registry, "recreate")
    assert order[:2] == ["rescue_data", "rescue_instance:/app/instance"]
    assert order[2:] == ["stop", "up"]


# ---- BUG-920：救援合并在失败时撤回本次写入 -----------------------------------


def test_merge_tree_rolls_back_new_files_on_copy_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """主库复制成功后第二个文件失败（磁盘满/IO）：本次新写入全部撤回，
    重试时不会把半成品主库当成既有业务数据。"""
    from local_webpage_access import docker_runtime as dr

    staged = tmp_path / "staged"
    host = tmp_path / "host"
    staged.mkdir()
    host.mkdir()
    (staged / "app.sqlite").write_bytes(b"container-db")
    (staged / "payload.bin").write_bytes(b"payload")

    calls = {"n": 0}
    real_copyfile = dr.shutil.copyfile

    def flaky_copyfile(src, dst, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("No space left on device")
        return real_copyfile(src, dst, **kwargs)

    monkeypatch.setattr(dr.shutil, "copyfile", flaky_copyfile)
    with pytest.raises(OSError, match="No space left"):
        dr._merge_tree_keep_host(staged, host)
    assert calls["n"] == 2
    # 无论 rglob 先遍历哪个文件，本次写入都必须整体撤回
    assert not (host / "app.sqlite").exists()
    assert not (host / "payload.bin").exists()


def test_merge_tree_rolls_back_replaced_seed_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """被替换的是「与种子逐字节相同」的宿主副本时，回滚按种子恢复；
    既有宿主业务文件不受影响。"""
    from local_webpage_access import docker_runtime as dr

    seed = tmp_path / "seed"
    host = tmp_path / "host"
    staged = tmp_path / "staged"
    for d in (seed, host, staged):
        d.mkdir()
    (seed / "app.sqlite").write_bytes(b"seed-bytes")
    (host / "app.sqlite").write_bytes(b"seed-bytes")  # 与种子相同 → 可被救援替换
    (host / "keep.txt").write_text("host-owned", encoding="utf-8")
    (staged / "app.sqlite").write_bytes(b"real-container-db")
    (staged / "sidecar.bin").write_bytes(b"sidecar")

    calls = {"n": 0}
    real_copyfile = dr.shutil.copyfile

    def flaky_copyfile(src, dst, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("I/O error")
        return real_copyfile(src, dst, **kwargs)

    monkeypatch.setattr(dr.shutil, "copyfile", flaky_copyfile)
    with pytest.raises(OSError, match="I/O error"):
        dr._merge_tree_keep_host(staged, host, seed_dir=seed)
    # 全部复制成功之前不提交，失败时不再复制种子来恢复。
    assert calls["n"] == 2
    # 种子副本与宿主业务文件原样
    assert (host / "app.sqlite").read_bytes() == b"seed-bytes"
    assert (host / "keep.txt").read_text(encoding="utf-8") == "host-owned"
    assert not (host / "sidecar.bin").exists()


@pytest.mark.parametrize("failed_file", ["app.sqlite", "app.sqlite-wal"])
@pytest.mark.parametrize("with_seed", [False, True])
def test_merge_partial_sqlite_copy_failure_is_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_file: str, with_seed: bool
) -> None:
    """主库或 WAL 部分写入后报错，宿主原样保留；重试须找回已提交事务。"""
    from local_webpage_access import docker_runtime as dr

    staged, host, seed = (tmp_path / name for name in ("staged", "host", "seed"))
    for directory in (staged, host, seed):
        directory.mkdir()
    (host / "keep.txt").write_bytes(b"host-owned")
    with closing(sqlite3.connect(staged / "app.sqlite")) as db:
        db.execute("CREATE TABLE records(value TEXT)")
        db.commit()
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO records VALUES ('committed-record')")
        db.commit()
        if with_seed:
            shutil.copyfile(staged / "app.sqlite", seed / "app.sqlite")
            shutil.copyfile(seed / "app.sqlite", host / "app.sqlite")
        original = {p.name: p.read_bytes() for p in host.iterdir()}
        real_copyfile = dr.shutil.copyfile
        real_rglob = Path.rglob

        def database_first(path, pattern):
            return iter(sorted(real_rglob(path, pattern), key=lambda p: p.as_posix()))

        def partial_copy(src, dst, **kwargs):
            if Path(src).parent == staged and Path(src).name == failed_file:
                Path(dst).write_bytes(Path(src).read_bytes()[:32])
                raise OSError("No space left after partial write")
            return real_copyfile(src, dst, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "rglob", database_first)
            fault.setattr(dr.shutil, "copyfile", partial_copy)
            with pytest.raises(OSError, match="after partial write"):
                dr._merge_tree_keep_host(staged, host, seed_dir=seed)
        assert {p.name: p.read_bytes() for p in host.iterdir()} == original
        copied, conflicts = dr._merge_tree_keep_host(staged, host, seed_dir=seed)
        assert copied >= 2
        assert conflicts == []
        assert (host / "keep.txt").read_bytes() == b"host-owned"
        with closing(sqlite3.connect(host / "app.sqlite")) as recovered:
            assert recovered.execute("SELECT * FROM records").fetchall() == [
                ("committed-record",)
            ]


@pytest.mark.parametrize("failed_target", ["payload.bin", "zz.sqlite"])
@pytest.mark.parametrize("exception_type", [OSError, KeyboardInterrupt])
def test_merge_commit_failure_restores_originals_without_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_target: str, exception_type: type
) -> None:
    """提交失败时已替换的种子与新增文件均撤回，回滚无需再写文件内容。"""
    from local_webpage_access import docker_runtime as dr

    staged, host, seed = (tmp_path / name for name in ("staged", "host", "seed"))
    for directory in (staged, host, seed):
        directory.mkdir()
    for name in ("app.sqlite", "zz.sqlite"):
        (seed / name).write_bytes(b"source-seed")
        (host / name).write_bytes(b"source-seed")
        (staged / name).write_bytes(b"container-data")
    (staged / "payload.bin").write_bytes(b"new-file")
    (host / "keep.txt").write_bytes(b"host-owned")
    original = {p.name: p.read_bytes() for p in host.iterdir()}
    real_replace, real_copyfile, real_rglob = Path.replace, dr.shutil.copyfile, Path.rglob
    failed = False

    def failing_replace(path, target):
        nonlocal failed
        if not failed and Path(target) == host / failed_target:
            failed = True
            raise exception_type("commit failed")
        return real_replace(path, target)

    def no_copy_during_rollback(src, dst, **kwargs):
        assert not failed, "磁盘故障后回滚不能依赖重新复制文件内容"
        return real_copyfile(src, dst, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", failing_replace)
        fault.setattr(dr.shutil, "copyfile", no_copy_during_rollback)
        fault.setattr(
            Path, "rglob", lambda path, pattern: iter(sorted(real_rglob(path, pattern)))
        )
        with pytest.raises(exception_type, match="commit failed"):
            dr._merge_tree_keep_host(staged, host, seed_dir=seed)
    assert {p.name: p.read_bytes() for p in host.iterdir()} == original
    assert dr._merge_tree_keep_host(staged, host, seed_dir=seed) == (3, [])
    assert (host / "app.sqlite").read_bytes() == b"container-data"
    assert (host / "zz.sqlite").read_bytes() == b"container-data"
    assert (host / "payload.bin").read_bytes() == b"new-file"
    assert (host / "keep.txt").read_bytes() == b"host-owned"


@pytest.mark.parametrize("rollback_error", [OSError, KeyboardInterrupt])
def test_merge_failed_rollback_preserves_backup_and_blocks_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollback_error: type
) -> None:
    """恢复本身也失败时保留原件，下一次救援必须明确拒绝继续。"""
    from local_webpage_access import docker_runtime as dr
    from local_webpage_access.errors import DockerError

    staged, host, seed = (tmp_path / name for name in ("staged", "host", "seed"))
    for directory in (staged, host, seed):
        directory.mkdir()
    (staged / "app.sqlite").write_bytes(b"container-db")
    (host / "app.sqlite").write_bytes(b"seed-db")
    (seed / "app.sqlite").write_bytes(b"seed-db")
    real_replace = Path.replace
    commit_failed = False

    def fail_target_write(path, target):
        nonlocal commit_failed
        if Path(target) == host / "app.sqlite":
            if not commit_failed:
                commit_failed = True
                raise OSError("commit failed")
            raise rollback_error("restore failed")
        return real_replace(path, target)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", fail_target_write)
        expected = DockerError if rollback_error is OSError else KeyboardInterrupt
        with pytest.raises(expected):
            dr._merge_tree_keep_host(staged, host, seed_dir=seed)
    transaction = host / ".lwa-rescue-pending"
    assert (transaction / "old" / "app.sqlite").read_bytes() == b"seed-db"
    assert (transaction / "new" / "app.sqlite").read_bytes() == b"container-db"
    with pytest.raises(DockerError, match="未完成事务"):
        dr._merge_tree_keep_host(staged, host, seed_dir=seed)
    assert (transaction / "old" / "app.sqlite").read_bytes() == b"seed-db"


def test_merge_backup_move_failure_keeps_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import docker_runtime as dr

    staged, host, seed = (tmp_path / name for name in ("staged", "host", "seed"))
    for directory in (staged, host, seed):
        directory.mkdir()
    (staged / "app.sqlite").write_bytes(b"container-db")
    (host / "app.sqlite").write_bytes(b"seed-db")
    (seed / "app.sqlite").write_bytes(b"seed-db")
    real_replace = Path.replace

    def fail_backup_move(path, target):
        if path == host / "app.sqlite":
            raise OSError("backup move failed")
        return real_replace(path, target)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", fail_backup_move)
        with pytest.raises(OSError, match="backup move failed"):
            dr._merge_tree_keep_host(staged, host, seed_dir=seed)
    assert {p.name: p.read_bytes() for p in host.iterdir()} == {"app.sqlite": b"seed-db"}
    assert dr._merge_tree_keep_host(staged, host, seed_dir=seed) == (1, [])
    assert (host / "app.sqlite").read_bytes() == b"container-db"


def test_merge_rejects_reserved_transaction_path(tmp_path: Path) -> None:
    from local_webpage_access.docker_runtime import _merge_tree_keep_host
    from local_webpage_access.errors import DockerError

    staged, host = tmp_path / "staged", tmp_path / "host"
    reserved = staged / ".lwa-rescue-pending"
    reserved.mkdir(parents=True)
    (reserved / "new-0").write_bytes(b"untrusted")
    with pytest.raises(DockerError, match="保留事务路径"):
        _merge_tree_keep_host(staged, host)
    assert not list(host.iterdir())


# ---- BUG-921：Django 迁移纳入副作用识别与迁移契约 ----------------------------


def test_django_migrate_produces_side_effect_record() -> None:
    """迁移成功而必选探针失败时，Django 迁移与 Alembic 一样阻断自动降级。"""
    from local_webpage_access.hosting import (
        _collect_side_effect_records,
        _migration_command_succeeded,
    )

    manifest = make_container_manifest("dj")
    manifest.entry = EntryConfig(
        start=(
            'sh -c "python manage.py migrate --noinput '
            '&& exec gunicorn -b 0.0.0.0:8000 mysite.wsgi:application"'
        ),
    )
    records = _collect_side_effect_records(
        manifest, liveness_ok=False, verification_status="failed"
    )
    assert len(records) == 1
    assert records[0].kind == "migration"
    assert records[0].autoRecoverable is False
    assert "django" in records[0].description.lower()
    # 存活（&& 后的 gunicorn 已执行）即迁移前置已成功
    assert _migration_command_succeeded(manifest, liveness_ok=True) is True
    assert _migration_command_succeeded(manifest, liveness_ok=False) is False


def test_alembic_side_effect_record_unchanged() -> None:
    """既有 Alembic 识别不回归。"""
    from local_webpage_access.hosting import _collect_side_effect_records

    manifest = make_container_manifest("al")
    manifest.entry = EntryConfig(
        start="alembic upgrade head && python -m uvicorn app:app --host 0.0.0.0 --port 8000",
    )
    records = _collect_side_effect_records(
        manifest, liveness_ok=True, verification_status="passed"
    )
    assert len(records) == 1
    assert "alembic" in records[0].description.lower()


def _write_django_with_migrations(root: Path) -> None:
    (root / "requirements.txt").write_text("django\n", encoding="utf-8")
    (root / "manage.py").write_text("import os\n", encoding="utf-8")
    project = root / "mysite"
    project.mkdir()
    (project / "__init__.py").write_text("", encoding="utf-8")
    (project / "wsgi.py").write_text(
        "import os\napplication = os.environ.get('WSGI')\n",
        encoding="utf-8",
    )
    mig = root / "bookmarks" / "migrations"
    mig.mkdir(parents=True)
    (mig / "__init__.py").write_text("", encoding="utf-8")


def test_django_migrate_marks_contract_requires_migrations(
    workspace, tmp_path: Path
) -> None:
    """Scanner→manifest 全链路：迁移包装命令必须把 requiresMigrations
    写进能力契约，否则迁移后失败仍可能被判定可安全自动降级。"""
    project = tmp_path / "project"
    project.mkdir()
    _write_django_with_migrations(project)
    detection = Scanner().detect(project)
    manifest = build_manifest_from_detection(
        instance_id="dj",
        display_name="dj",
        detection=detection,
        workspace=workspace,
        zip_hash=None,
        name_source=None,
    )
    start = manifest.entry.start or ""
    assert "manage.py migrate" in start
    contract = manifest.capabilityContract
    assert isinstance(contract, dict)
    assert contract.get("requiresMigrations") is True


def test_no_migration_command_leaves_contract_flag_unset(
    workspace, tmp_path: Path
) -> None:
    """无迁移前置的普通 Django 项目（无 migrations 包）不误标。"""
    project = tmp_path / "plain"
    project.mkdir()
    _write_django_with_migrations(project)
    shutil.rmtree(project / "bookmarks")
    detection = Scanner().detect(project)
    manifest = build_manifest_from_detection(
        instance_id="plain",
        display_name="plain",
        detection=detection,
        workspace=workspace,
        zip_hash=None,
        name_source=None,
    )
    start = manifest.entry.start or ""
    assert "migrate" not in start
    contract = manifest.capabilityContract
    assert isinstance(contract, dict)
    assert contract.get("requiresMigrations") is not True


# ---- merged from test_s2_03_rebuild_txn.py ----

OLD_COMPOSE = "services:\n  app:\n    image: old\n"
NEW_COMPOSE = "services:\n  app:\n    image: new\n"


@pytest.fixture()
def deployed(workspace, registry):
    """已部署且在跑的容器实例；docker/ 下已有旧生成物。"""
    workspace.ensure_app_dirs("demo")
    manifest = make_container_manifest("demo", status=Status.RUNNING)
    manifest.appPath = str(workspace.app_current("demo"))
    manifest.container.containerId = "old-container"
    manifest.container.imageId = "old-image"
    manifest.container.hostPort = 21001
    manifest.container.composePath = str(workspace.app_compose_path("demo"))
    manifest.container.dockerfilePath = str(workspace.app_dockerfile_path("demo"))
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    workspace.app_docker("demo").mkdir(parents=True, exist_ok=True)
    workspace.app_compose_path("demo").write_text(OLD_COMPOSE, encoding="utf-8")
    return manifest


@pytest.fixture()
def env(workspace, registry, config, deployed, monkeypatch):
    """替换 Docker 与生成器，记录调用顺序；返回 (order, runtime, tags)。"""
    order: list[str] = []
    tags: list[tuple[str, str]] = []
    rt = MagicMock(name="runtime")
    rt.is_running.return_value = True
    rt.image_id.return_value = "old-image"
    rt.container_id.return_value = "new-container"

    def _rec(name, *, fail: bool = False, msg: str = ""):
        def _call(*a, **k):
            order.append(name)
            if fail:
                raise DockerError(msg or f"模拟 {name} 失败", instance_id="demo", action=name)

        return _call

    rt.build.side_effect = _rec("build")
    rt.down.side_effect = _rec("down")
    rt.up.side_effect = _rec("up")

    def _tag(src, dst):
        tags.append((src, dst))

    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock(return_value=rt))
    monkeypatch.setattr(rebuild_txn, "tag_image", _tag)
    monkeypatch.setattr(
        "local_webpage_access.container_identity.ensure_non_root_identity_ready",
        lambda *a: None,
    )
    # S3-01：本机若恰好存在同名 <repo>:latest 镜像，留档会多打 b<id> 标签——
    # 本套件只验证 S2-03 事务语义，固定关闭留档解析保持确定性。
    monkeypatch.setattr(
        "local_webpage_access.versions.resolve_repo_image_id", lambda repo: None
    )
    monkeypatch.setattr(
        hosting,
        "_rescue_container_data_before_rebuild",
        lambda *a, **k: order.append("rescue"),
    )

    def _write_new_compose(*a, **k):
        workspace.app_compose_path("demo").write_text(NEW_COMPOSE, encoding="utf-8")

    monkeypatch.setattr(hosting, "generate_dockerfile", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_compose", _write_new_compose)
    monkeypatch.setattr(hosting, "generate_env", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "_ensure_container_port", lambda *a, **k: (21001, False))
    monkeypatch.setattr(hosting, "_wait_for_http", lambda *a, **k: True)
    monkeypatch.setattr(
        hosting,
        "_evaluate_container_verification",
        lambda *a, **k: {
            "overall_status": "passed",
            "liveness_passed": True,
            "mandatory_all_passed": True,
            "optional_warnings": [],
            "probe_notes": [],
            "observed_capabilities": ["ui"],
        },
    )
    return order, rt, tags


def _set_strategy(workspace, deployed, value: str) -> None:
    deployed.container.rebuildStrategy = value
    deployed.save(workspace.app_manifest_path("demo"))


def test_build_first_success_builds_before_stopping_old(
    workspace, registry, config, deployed, env
) -> None:
    order, rt, tags = env
    manifest = hosting.host_container(workspace, config, registry, "demo")

    assert order == ["build", "rescue", "down", "up"]
    assert len(tags) == 1 and tags[0][0] == "old-image" and tags[0][1].endswith(":prev")
    assert manifest.status == Status.RUNNING
    assert manifest.lastOperation and manifest.lastOperation["status"] == "succeeded"


@pytest.mark.parametrize("strategy", ["build-first", "stop-first"])
def test_flask_instance_rescue_failure_keeps_old_container(
    workspace, registry, config, deployed, env, monkeypatch, strategy
) -> None:
    """instance 迁移失败必须在两种重建策略的 down 前中止。"""
    order, rt, _ = env
    current = workspace.app_current("demo")
    (current / "app.py").write_text(
        "import os\nfrom flask import Flask\n"
        "app = Flask(__name__)\n"
        "app.config['DATABASE'] = os.path.join(app.instance_path, 'app.sqlite')\n"
    )
    _set_strategy(workspace, deployed, strategy)
    monkeypatch.setattr(hosting, "_rescue_container_data_before_rebuild", _real_rescue)
    rt.rescue_bound_directory.side_effect = DockerError("copy failed")

    with pytest.raises(HostingError, match="救援"):
        hosting.host_container(workspace, config, registry, "demo")

    assert "down" not in order and "up" not in order
    saved = hosting._load_manifest(workspace, "demo")
    assert saved.container.containerId == "old-container"


def test_build_failure_keeps_old_container_and_restores_generated_files(
    workspace, registry, config, deployed, env
) -> None:
    order, rt, _ = env
    rt.build.side_effect = lambda *a, **k: (order.append("build"), _raise_docker())[0]

    with pytest.raises(DockerError, match="构建失败，旧版本仍在服务"):
        hosting.host_container(workspace, config, registry, "demo")

    assert "down" not in order and "up" not in order
    assert workspace.app_compose_path("demo").read_text(encoding="utf-8") == OLD_COMPOSE
    saved = hosting._load_manifest(workspace, "demo")
    assert saved.container.containerId == "old-container"
    assert saved.container.imageId == "old-image"
    assert saved.status == Status.RUNNING
    assert registry.get_instance("demo")["status"] == Status.RUNNING.value
    # 操作态的权威来源是 registry.last_operation_json（S2-02）；build 失败不改 manifest
    op = json.loads(registry.get_instance("demo")["last_operation_json"])
    assert op["status"] == "failed"
    assert op["kind"] == "rebuild"


def test_up_failure_after_stop_compensates_back_to_previous(
    workspace, registry, config, deployed, env
) -> None:
    order, rt, tags = env
    calls = {"up": 0}

    def _up(*a, **k):
        order.append("up")
        calls["up"] += 1
        if calls["up"] == 1:
            raise DockerError("新版本 up 失败", instance_id="demo", action="up")

    rt.up.side_effect = _up

    with pytest.raises(HostingError, match="已回滚到旧版本并恢复服务"):
        hosting.host_container(workspace, config, registry, "demo")

    assert order == ["build", "rescue", "down", "up", "down", "up"]
    # 补偿时 :prev 被重新打回 :latest，让 compose up 使用旧镜像
    assert tags[-1][1].endswith(":latest") and tags[-1][0].endswith(":prev")
    assert workspace.app_compose_path("demo").read_text(encoding="utf-8") == OLD_COMPOSE
    saved = hosting._load_manifest(workspace, "demo")
    assert saved.status == Status.RUNNING
    assert saved.lastOperation["status"] == "failed"
    assert saved.lastOperation["rollback"] == "restored"
    assert registry.get_instance("demo")["status"] == Status.RUNNING.value


def test_verification_failure_after_up_compensates(
    workspace, registry, config, deployed, env, monkeypatch
) -> None:
    order, rt, _ = env
    monkeypatch.setattr(
        hosting,
        "_evaluate_container_verification",
        lambda *a, **k: {
            "overall_status": "failed",
            "liveness_passed": True,
            "mandatory_all_passed": False,
            "error": "必选探针未通过",
        },
    )

    with pytest.raises(HostingError, match="已回滚到旧版本并恢复服务"):
        hosting.host_container(workspace, config, registry, "demo")

    assert order[-2:] == ["down", "up"]
    saved = hosting._load_manifest(workspace, "demo")
    assert saved.status == Status.RUNNING
    assert saved.lastOperation["rollback"] == "restored"


def test_compensation_failure_marks_failed_and_lists_residuals(
    workspace, registry, config, deployed, env, monkeypatch
) -> None:
    order, rt, _ = env
    rt.up.side_effect = lambda *a, **k: (order.append("up"), _raise_docker())[0]
    monkeypatch.setattr(hosting, "_wait_for_http", lambda *a, **k: False)

    with pytest.raises(HostingError, match="回滚未完成"):
        hosting.host_container(workspace, config, registry, "demo")

    saved = hosting._load_manifest(workspace, "demo")
    assert saved.status == Status.FAILED
    assert saved.lastOperation["rollback"] == "failed"
    assert saved.lastOperation["rollbackNotes"]


def test_stop_first_strategy_keeps_legacy_order(
    workspace, registry, config, deployed, env
) -> None:
    order, _, tags = env
    _set_strategy(workspace, deployed, "stop-first")

    hosting.host_container(workspace, config, registry, "demo")

    assert order.index("down") < order.index("build") < order.index("up")
    assert tags == []


def test_prepare_failure_aborts_before_touching_anything(
    workspace, registry, config, deployed, env, monkeypatch
) -> None:
    order, rt, _ = env

    def _tag_fail(src, dst):
        raise DockerError("docker tag 失败", instance_id="demo", action="tag")

    monkeypatch.setattr(rebuild_txn, "tag_image", _tag_fail)

    with pytest.raises(HostingError, match="无法保留旧镜像"):
        hosting.host_container(workspace, config, registry, "demo")

    assert order == []
    assert workspace.app_compose_path("demo").read_text(encoding="utf-8") == OLD_COMPOSE


def test_identity_save_failure_after_stop_compensates(
    workspace, registry, config, deployed, env, monkeypatch
) -> None:
    """S2 审计 P1-1：停机成功 → 清身份写盘失败 → 必须补偿回旧版本并恢复服务。

    旧代码 ``old_stopped`` 在 ``_clear_container_identity`` 之后才置位：身份写盘
    抛 OSError 时异常分支误判「旧版本仍在服务」，不补偿、registry 谎报 running，
    服务实际已下线（审计复现 docker 调用序止于 build → rescue → down）。
    """
    order, _rt, _tags = env
    original_save = InstanceManifest.save

    def _fail_when_identity_cleared(self, *args, **kwargs):
        # _clear_container_identity 落盘时机：containerId 已置 None
        if self.container is not None and self.container.containerId is None:
            raise OSError("模拟身份清空写盘失败")
        return original_save(self, *args, **kwargs)

    monkeypatch.setattr(InstanceManifest, "save", _fail_when_identity_cleared)

    with pytest.raises(HostingError, match="已回滚到旧版本并恢复服务"):
        hosting.host_container(workspace, config, registry, "demo")

    # 旧容器确实停过（down）；补偿必须把旧版本重新拉起——最后一个 docker 动作是 up
    assert order[-1] == "up"
    assert order.count("down") >= 1
    assert workspace.app_compose_path("demo").read_text(encoding="utf-8") == OLD_COMPOSE
    saved = hosting._load_manifest(workspace, "demo")
    assert saved.status == Status.RUNNING
    assert saved.lastOperation["rollback"] == "restored"
    # registry 状态与实际服务一致（旧版本已被 up 恢复），不是无补偿的谎报
    assert registry.get_instance("demo")["status"] == Status.RUNNING.value


def test_rebuild_strategy_defaults_to_build_first(deployed) -> None:
    assert rebuild_txn.rebuild_strategy(deployed) == "build-first"
    deployed.container.rebuildStrategy = "stop-first"
    assert rebuild_txn.rebuild_strategy(deployed) == "stop-first"


def test_image_repo_follows_compose_default_naming(deployed) -> None:
    repo = rebuild_txn.image_repo(deployed)
    assert repo == f"{deployed.container.projectName}-{deployed.container.serviceName}"


def _raise_docker():
    raise DockerError("模拟失败", instance_id="demo", action="x")


def test_build_first_reuses_listening_registered_port(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-790：先建后换在 build 前分配端口时旧容器仍占用旧端口——按登记复用，不漂移。"""
    from local_webpage_access import hosting

    workspace.ensure_app_dirs("demo")
    manifest = make_container_manifest("demo", status=Status.RUNNING)
    manifest.container.hostPort = 21001
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)

    monkeypatch.setattr(hosting, "is_port_listening", lambda port: True)
    # DEV-166：分配器会真实 bind 探测端口池；并行/残留进程占着 21000 时旧断言会漂到 21001。
    # 这里模拟“只有旧容器的 21001 被占用、其余端口空闲”，让结果与宿主机状态无关。
    monkeypatch.setattr(
        "local_webpage_access.ports.is_port_in_use", lambda port, **kw: port == 21001
    )

    port, fresh = hosting._ensure_container_port(
        config, registry, "demo", allow_listening_reuse=True
    )
    assert (port, fresh) == (21001, False)

    # 不带旗标（首次部署/旧顺序）维持原语义：监听中不复用，重新分配
    port2, fresh2 = hosting._ensure_container_port(config, registry, "demo")
    assert fresh2 is True
    assert port2 != 21001


# ---- merged from test_s2_07_ownership.py ----

def _seed_caddy_static_site(workspace, config, registry, monkeypatch, port: int = 21000):
    """登记 enabled 静态站点 + 磁盘站点片段（绑 port），并把后端伪装成 caddy。"""
    from tests.scripts._helpers import make_static_manifest

    manifest = make_static_manifest("demo")
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    registry.upsert_static_site(
        "demo",
        {"root": "public", "gateway": "caddy", "hostPort": port, "enabled": True},
    )
    assert registry.allocate_port("demo", port)
    site = StaticGateway(workspace, config).site_config_path("demo")
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(f":{port} {{\n\troot * /tmp\n}}\n", encoding="utf-8")
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    return site


# ---- _gateway_holds_static_port：caddy 后端 -----------------------------------


def test_gateway_holds_static_port_caddy_foreign_when_admin_down(
    workspace, config, monkeypatch
) -> None:
    """本网关 admin 不在线 = 确证不持有（FOREIGN），维持 BUG-737 重新分配语义。"""
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **_k: False)

    assert (
        _gateway_holds_static_port(workspace, config, "demo", 21000)
        is Ownership.FOREIGN
    )


def test_gateway_holds_static_port_caddy_unknown_when_lsof_missing(
    workspace, config, monkeypatch
) -> None:
    """lsof 缺失（监听者身份不可见）→ UNKNOWN：旧代码此处默默放行，三态显式可见。"""
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **_k: True)
    site = StaticGateway(workspace, config).site_config_path("demo")
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(":21000 {\n\troot * /tmp\n}\n", encoding="utf-8")
    monkeypatch.setattr(
        "local_webpage_access.hosting._listen_process_names", lambda _p: None
    )

    assert (
        _gateway_holds_static_port(workspace, config, "demo", 21000)
        is Ownership.UNKNOWN
    )


def test_gateway_holds_static_port_caddy_ours_and_foreign_listener(
    workspace, config, monkeypatch
) -> None:
    """lsof 看清监听者：caddy → OURS；其他进程 → FOREIGN。"""
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **_k: True)
    site = StaticGateway(workspace, config).site_config_path("demo")
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(":21000 {\n\troot * /tmp\n}\n", encoding="utf-8")

    monkeypatch.setattr(
        "local_webpage_access.hosting._listen_process_names", lambda _p: ["caddy"]
    )
    assert (
        _gateway_holds_static_port(workspace, config, "demo", 21000) is Ownership.OURS
    )

    monkeypatch.setattr(
        "local_webpage_access.hosting._listen_process_names", lambda _p: ["python3"]
    )
    assert (
        _gateway_holds_static_port(workspace, config, "demo", 21000)
        is Ownership.FOREIGN
    )


# ---- _gateway_holds_static_port：builtin 后端 ---------------------------------


def test_gateway_holds_static_port_builtin_branches(workspace, config, monkeypatch) -> None:
    """builtin：pid 死/命令行不符 → FOREIGN；lsof 缺失 → UNKNOWN；python 监听 → OURS。"""
    import local_webpage_access.daemon as dm

    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "builtin")
    monkeypatch.setattr(StaticGateway, "_read_pid", lambda self, _i: 4242)
    monkeypatch.setattr(StaticGateway, "_pid_alive", staticmethod(lambda pid: True))
    monkeypatch.setattr(
        dm, "pid_cmdline_contains", lambda pid, *needles: "http.server" in needles
    )
    (workspace.app_public("demo")).mkdir(parents=True, exist_ok=True)

    # lsof 缺失：UNKNOWN（身份不可见，维持放行但可见）
    monkeypatch.setattr(
        "local_webpage_access.hosting._listen_process_names", lambda _p: None
    )
    assert (
        _gateway_holds_static_port(workspace, config, "demo", 21000)
        is Ownership.UNKNOWN
    )

    # 监听者为 python → OURS
    monkeypatch.setattr(
        "local_webpage_access.hosting._listen_process_names", lambda _p: ["python3.13"]
    )
    assert (
        _gateway_holds_static_port(workspace, config, "demo", 21000) is Ownership.OURS
    )

    # pid 已死 → FOREIGN
    monkeypatch.setattr(StaticGateway, "_pid_alive", staticmethod(lambda pid: False))
    assert (
        _gateway_holds_static_port(workspace, config, "demo", 21000)
        is Ownership.FOREIGN
    )


# ---- UNKNOWN 可见性：事件 + 复用放行 ------------------------------------------


def test_ensure_static_port_unknown_reuses_and_writes_event(
    workspace, config, registry, monkeypatch
) -> None:
    """S2-07：端口归属 UNKNOWN（缺少 lsof）时维持复用放行，并写事件保持可见。"""
    _seed_caddy_static_site(workspace, config, registry, monkeypatch)
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **_k: True)
    monkeypatch.setattr(
        "local_webpage_access.hosting.is_port_listening", lambda _p: True
    )
    monkeypatch.setattr(
        "local_webpage_access.hosting._listen_process_names", lambda _p: None
    )

    port, fresh = _ensure_static_port(workspace, config, registry, "demo")

    assert fresh is False  # UNKNOWN 维持放行（复用），与旧「names None → True」一致
    assert port == 21000
    events = registry.list_events("demo")
    assert any(e["event_type"] == "port_ownership_unknown" for e in events)


def test_ensure_static_port_foreign_listener_reallocates(
    workspace, config, registry, monkeypatch
) -> None:
    """FOREIGN（Caddy 已停、外部进程占端口）→ 不复用、重新分配（BUG-737 语义不变）。"""
    _seed_caddy_static_site(workspace, config, registry, monkeypatch)
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **_k: False)
    monkeypatch.setattr("local_webpage_access.hosting.is_port_listening", lambda _p: True)
    monkeypatch.setattr(
        "local_webpage_access.ports.is_port_in_use", lambda _p, **_k: False
    )

    port, fresh = _ensure_static_port(workspace, config, registry, "demo")

    assert fresh is True
    assert registry.port_owner(port) == "demo"
    events = registry.list_events("demo")
    assert not any(e["event_type"] == "port_ownership_unknown" for e in events)


# ---- _port_2019_foreign / _check_caddy 三态与文案 -----------------------------


def _patch_socket_connect(monkeypatch, exc: Exception | None):
    """把 socket.socket 替换为 connect 恒抛 exc（None 表示可连）的假货。"""

    class _FakeSock:
        def settimeout(self, t):
            pass

        def connect(self, addr):
            if exc is not None:
                raise exc

        def close(self):
            pass

    monkeypatch.setattr("socket.socket", lambda *a, **k: _FakeSock())


def _caddy_check_env(tmp_path, monkeypatch):
    from local_webpage_access import autostart as asm

    root = tmp_path / "ws"
    root.mkdir()
    from local_webpage_access.paths import Workspace

    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    monkeypatch.setattr(asm, "detect_platform", lambda: "macos")
    monkeypatch.setattr(
        asm.shutil,
        "which",
        lambda c: "/usr/local/bin/caddy" if c == "caddy" else None,
    )
    from local_webpage_access.config import Config

    return asm, ws, Config()


def test_port_2019_unknown_blocks_with_probe_details(tmp_path, monkeypatch) -> None:
    """admin 端口 UNKNOWN：仍阻断，文案「无法确认归属」+ 列出探测异常，不说「占用」。"""
    import local_webpage_access.daemon as dm

    asm, ws, config = _caddy_check_env(tmp_path, monkeypatch)
    # 无任何本工作区证据；连通性探测抛非拒绝类异常 → UNKNOWN
    monkeypatch.setattr(dm, "is_pid_alive", lambda pid: False)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.inspect_caddy_owner",
        lambda self: {"admin_alive": False},
    )
    _patch_socket_connect(monkeypatch, OSError("network unreachable"))

    ownership, errors = asm._port_2019_probe(ws, config)
    assert ownership is Ownership.UNKNOWN
    assert errors  # 各探测异常必须收集上屏

    item = asm._check_caddy(ws, config)
    assert item.status == "fail"
    assert "无法确认" in item.message
    assert "2019" in item.message
    assert "占用" not in item.message
    assert errors[0] in item.message


def test_port_2019_refused_is_ours(tmp_path, monkeypatch) -> None:
    """连接明确被拒 = 端口空闲 → OURS（不属于外部），不阻断。"""
    asm, ws, config = _caddy_check_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.inspect_caddy_owner",
        lambda self: {"admin_alive": False},
    )

    _patch_socket_connect(monkeypatch, ConnectionRefusedError())

    assert asm._port_2019_foreign(ws, config) is Ownership.OURS


def test_check_caddy_unknown_uses_assigned_admin_port(tmp_path, monkeypatch) -> None:
    """BUG-783：已分配独立 admin 端口的工作区，UNKNOWN 文案按分配端口表述。"""
    import local_webpage_access.daemon as dm
    from local_webpage_access.admin_port import ensure_admin_port

    asm, ws, config = _caddy_check_env(tmp_path, monkeypatch)
    assigned = ensure_admin_port(ws)
    assert assigned != 2019
    monkeypatch.setattr(dm, "is_pid_alive", lambda pid: False)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.inspect_caddy_owner",
        lambda self: {"admin_alive": False},
    )
    _patch_socket_connect(monkeypatch, OSError("timeout"))

    item = asm._check_caddy(ws, config)
    assert item.status == "fail"
    assert f"无法确认 :{assigned} 归属" in item.message


def test_check_caddy_foreign_message_keeps_occupied_wording(tmp_path, monkeypatch) -> None:
    """FOREIGN 保留原有「已被外部 Caddy/进程占用」文案（确证占用时才说占用）。"""
    asm, ws, config = _caddy_check_env(tmp_path, monkeypatch)
    _patch_socket_connect(monkeypatch, None)  # 端口可连、无本工作区证据 → FOREIGN

    item = asm._check_caddy(ws, config)
    assert item.status == "fail"
    assert "占用" in item.message
    assert "2019" in item.message


# ---- merged from test_eval16_findings.py ----

# ---- 配置迁移：顶层 flow 映射 --------------------------------------------------

#: 现场迁移前的原文（2026-12-08-eval16/workspace/local-web.yml.bak），JSON 写法。
EVAL16_ORIGINAL_CONFIG = (
    "{\n"
    '  "managerHost": "127.0.0.1",\n'
    '  "managerPort": 56830,\n'
    '  "instanceBindHost": "127.0.0.1",\n'
    '  "portPool": {\n'
    '    "start": 47100,\n'
    '    "end": 47119\n'
    "  },\n"
    '  "staticGateway": "builtin",\n'
    '  "staticGatewayPort": null\n'
    "}\n"
)


def _write(ws: Workspace, text: str) -> None:
    ws.config_path.parent.mkdir(parents=True, exist_ok=True)
    ws.config_path.write_text(text, encoding="utf-8")


def _read(ws: Workspace) -> str:
    return ws.config_path.read_text(encoding="utf-8")


def test_migrate_keeps_json_style_top_level_as_single_document(workspace: Workspace) -> None:
    """顶层是 JSON 写法时，缺失键并入 ``}`` 之内，文件仍是一个文档。"""
    _write(workspace, EVAL16_ORIGINAL_CONFIG)

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    assert "managerEnabled" in missing and len(missing) > 10
    updated = _read(workspace)
    # 旧实现追加在 ``}`` 之后：YAML 把它读成两个文档，safe_load 直接抛错。
    data = yaml.safe_load(updated)
    assert isinstance(data, dict)
    assert set(missing) <= set(data)
    assert data["managerPort"] == 56830
    assert data["portPool"] == {"start": 47100, "end": 47119}
    assert load_config(workspace).managerPort == 56830
    # 仍是 JSON 写法，原键原样保留
    assert updated.startswith("{\n")
    assert '"managerHost": "127.0.0.1",\n' in updated
    assert updated.rstrip().endswith("}")
    assert updated.count("\n}") == 1
    # 备份是原文；重跑幂等
    backup = workspace.config_path.with_suffix(".yml.bak").read_text(encoding="utf-8")
    assert backup == EVAL16_ORIGINAL_CONFIG
    assert migrate_config_defaults(workspace, Config()) == ([], False)


@pytest.mark.parametrize(
    ("original", "kept_line"),
    [
        (
            "{managerPort: 17800, portPool: {start: 19000, end: 19100}}\n# keep-comment\n",
            "# keep-comment",
        ),
        ("{managerPort: 17800, portPool: {start: 19000, end: 19100},}\n", "managerPort: 17800,"),
        ("{\n  managerPort: 17800  # 端口说明\n}\n", "# 端口说明"),
        ("{}\n", "{"),
        ("# 顶部注释\n---\n{managerPort: 17800, portPool: {start: 19000, end: 19100}}\n", "# 顶部注释"),
    ],
    ids=["single-line", "trailing-comma", "comment-before-close", "empty", "document-start"],
)
def test_migrate_flow_top_level_variants(workspace: Workspace, original: str, kept_line: str) -> None:
    """单行 flow、尾逗号、闭合前注释、空映射、``---`` 头：并入后都必须可加载。"""
    _write(workspace, original)

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    updated = _read(workspace)
    assert kept_line in updated
    data = yaml.safe_load(updated)
    if "managerPort" in original:
        assert data["managerPort"] == 17800
    assert "managerEnabled" in data
    assert load_config(workspace).managerEnabled is True


def test_plan_keeps_crlf_when_given_crlf_text() -> None:
    """改写计划直接拿到 CRLF 文本时沿用 CRLF（文件路径经 read_text 已归一为 LF）。"""
    import local_webpage_access.updater as upd

    original = "{\r\n  managerPort: 17800,\r\n  portPool: {start: 19000, end: 19100}\r\n}\r\n"

    plan = upd._plan_config_migration(original, Config().model_dump())

    assert "\n" not in plan.updated.replace("\r\n", "")
    assert plan.updated.endswith("\r\n}\r\n")
    data = yaml.safe_load(plan.updated)
    assert data["managerPort"] == 17800 and "managerEnabled" in data


def test_migrate_flow_nested_missing_children_in_flow_top_level(workspace: Workspace) -> None:
    """顶层 flow 里的嵌套映射缺子键：并入该映射自己的 ``}`` 之内。"""
    _write(workspace, '{\n  "managerPort": 17800,\n  "portPool": {"start": 19000}\n}\n')

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    data = yaml.safe_load(_read(workspace))
    assert data["portPool"] == {"start": 19000, "end": Config().portPool.end}
    assert '"portPool": {"start": 19000, "end": %d}' % Config().portPool.end in _read(workspace)


def test_migrate_keeps_flow_style_of_nested_mapping_in_block_document(workspace: Workspace) -> None:
    """块状文档里的 ``portPool: {start: …}  # 备注`` 保持 flow 写法，备注不丢。"""
    _write(
        workspace,
        "# keep-me\nmanagerPort: 17800\nportPool: {start: 19000}  # 端口池备注\n",
    )

    migrate_config_defaults(workspace, Config())

    updated = _read(workspace)
    assert "# keep-me" in updated
    assert "portPool: {start: 19000, end: %d}  # 端口池备注" % Config().portPool.end in updated
    assert yaml.safe_load(updated)["portPool"] == {
        "start": 19000,
        "end": Config().portPool.end,
    }


def test_migrate_multiline_nested_flow_in_block_document(workspace: Workspace) -> None:
    """跨行的嵌套 flow 映射缺子键：并入自身 ``}`` 之前，不留悬空的半行。"""
    _write(workspace, "managerPort: 17800\nportPool: {\n  start: 19000\n}\nmanagerHost: 127.0.0.1\n")

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    updated = _read(workspace)
    data = yaml.safe_load(updated)
    assert data["portPool"]["end"] == Config().portPool.end
    assert data["managerHost"] == "127.0.0.1"
    assert updated.index("portPool: {") < updated.index("managerHost: 127.0.0.1")


def test_migrate_block_nested_children_still_inserted_into_section(workspace: Workspace) -> None:
    """块状嵌套（既有行为不变）：缺失子键插进该段，后面的注释与键不动。"""
    _write(
        workspace,
        "# head\nmanagerPort: 17800\nportPool:\n  start: 19000\n# next note\nmanagerHost: 127.0.0.1\n",
    )

    migrate_config_defaults(workspace, Config())

    updated = _read(workspace)
    data = yaml.safe_load(updated)
    assert data["portPool"] == {"start": 19000, "end": Config().portPool.end}
    assert data["managerHost"] == "127.0.0.1"
    assert "# next note" in updated and "# head" in updated
    assert updated.index("  end: %d" % Config().portPool.end) < updated.index("# next note")


def test_migrate_persists_legacy_nginx_in_flow_document(workspace: Workspace) -> None:
    """flow 写法的 ``"staticGateway": "nginx"`` 同样持久迁移为 builtin。"""
    _write(
        workspace,
        '{\n  "managerPort": 17800,\n  "staticGateway": "nginx",  # 历史值\n'
        '  "portPool": {"start": 19000, "end": 19100}\n}\n',
    )

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    assert any("nginx→builtin" in item for item in missing)
    updated = _read(workspace)
    assert '"staticGateway": builtin,  # 历史值' in updated
    assert yaml.safe_load(updated)["staticGateway"] == "builtin"


def test_migrate_refuses_result_that_is_not_a_single_document(workspace: Workspace) -> None:
    """改写结果解析失败时不写盘、不备份，并如实报告原因。"""
    original = "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n...\n"
    _write(workspace, original)

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is False
    assert "managerEnabled" in missing
    assert missing[-1].startswith("未写回：") and "无法解析" in missing[-1]
    assert _read(workspace) == original
    assert not workspace.config_path.with_suffix(".yml.bak").exists()


def test_migrate_refuses_result_that_differs_from_expectation(workspace: Workspace) -> None:
    """重复的 ``portPool`` 段让补齐落到被覆盖的那段：结果与预期不符，拒绝写盘。"""
    original = (
        "managerPort: 17800\n"
        "portPool:\n"
        "  end: 19100\n"
        "portPool:\n"
        "  start: 19000\n"
    )
    _write(workspace, original)

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is False
    assert missing[-1].startswith("未写回：") and "不一致" in missing[-1]
    assert _read(workspace) == original


def test_migrate_writes_inside_save_lock_with_atomic_replace(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读-改-写全程持有配置保存锁，落盘走原子替换。"""
    import local_webpage_access.updater as upd

    _write(workspace, "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n")
    events: list[str] = []
    real_atomic = upd.atomic_write_text

    @contextlib.contextmanager
    def _lock(path):
        events.append("lock-enter")
        yield
        events.append("lock-exit")

    def _atomic(path, text, *, mode=None):
        if path != workspace.config_path:
            return real_atomic(path, text, mode=mode)
        assert events == ["lock-enter"], "写盘必须发生在锁内"
        events.append("atomic-write")
        real_atomic(path, text, mode=mode)

    monkeypatch.setattr(upd, "config_save_lock", _lock)
    monkeypatch.setattr(upd, "atomic_write_text", _atomic)

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    assert events == ["lock-enter", "atomic-write", "lock-exit"]


def test_migrate_rereads_file_after_taking_lock(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """锁内重读：拿锁之前文件被别的写入方更新过，以锁内读到的内容为准。"""
    import local_webpage_access.updater as upd

    _write(workspace, "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n")
    real_lock = upd.config_save_lock

    @contextlib.contextmanager
    def _lock(path):
        # 排队等锁期间，管理页把端口改成了 17801
        _write(workspace, "managerPort: 17801\nportPool:\n  start: 19000\n  end: 19100\n")
        with real_lock(path):
            yield

    monkeypatch.setattr(upd, "config_save_lock", _lock)

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    assert load_config(workspace).managerPort == 17801


def test_migrate_lock_unavailable_skips_without_touching_file(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.updater as upd

    original = "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n"
    _write(workspace, original)

    @contextlib.contextmanager
    def _busy(path):
        raise ConfigError("另一个配置保存操作进行中，请稍后重试")
        yield  # pragma: no cover

    monkeypatch.setattr(upd, "config_save_lock", _busy)

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is False
    assert "managerEnabled" in missing
    assert missing[-1] == "未写回：另一个配置保存操作进行中，请稍后重试"
    assert _read(workspace) == original


def test_migrate_noop_leaves_no_lock_file_or_backup(workspace: Workspace) -> None:
    """配置已完整：不建保存锁、不备份、不写盘。"""
    full = Config(portPool=PortPool(start=19000, end=19100)).model_dump()
    original = yaml.safe_dump(full, allow_unicode=True, sort_keys=False)
    _write(workspace, original)

    assert migrate_config_defaults(workspace, Config()) == ([], False)
    assert _read(workspace) == original
    assert not workspace.config_path.with_suffix(".yml.bak").exists()
    assert not list(workspace.config_path.parent.glob(".*.save-lock"))


def test_update_report_does_not_claim_migration_when_nothing_written(
    workspace: Workspace, registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未写回时 migrateConfig 步骤如实说明原因，不再显示「补齐 N 个缺失字段」。"""
    import local_webpage_access.updater as upd

    monkeypatch.setattr(
        upd,
        "run_migrate_config_defaults",
        lambda ws: (["managerEnabled", "未写回：备份失败（disk full）"], False),
    )

    report = run_update(
        workspace, Config(managerEnabled=False), registry, options=_opts()
    )

    step = report.step("migrateConfig")
    assert step is not None and step.status == "skipped"
    assert "未写回：备份失败（disk full）" in step.message
    assert "原文件保持不变" in step.message and "managerEnabled" in step.message
    assert not step.message.startswith("补齐")


# ---- 构建代理：顶层 flow 映射上保存 ---------------------------------------------


def test_write_build_proxy_inserts_into_flow_top_level(workspace: Workspace) -> None:
    """顶层 flow 映射缺 buildProxy：并入 ``}`` 之内，其余键与注释保留。"""
    path = workspace.config_path
    path.write_text(
        "{\n"
        '  "managerPort": 17800,  # 管理页端口\n'
        '  "portPool": {"start": 19000, "end": 19100}\n'
        "}\n",
        encoding="utf-8",
    )

    write_build_proxy(path, BuildProxy(enabled=True, url="http://127.0.0.1:10812"))

    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert data["buildProxy"] == {"enabled": True, "url": "http://127.0.0.1:10812"}
    assert data["managerPort"] == 17800
    assert "# 管理页端口" in text
    assert text.rstrip().endswith("}")
    assert load_config(workspace).buildProxy.url == "http://127.0.0.1:10812"


def test_write_build_proxy_inserts_into_single_line_flow_top_level(workspace: Workspace) -> None:
    path = workspace.config_path
    path.write_text("{managerPort: 17800}\n", encoding="utf-8")

    write_build_proxy(path, BuildProxy(enabled=True, url="http://127.0.0.1:10812"))

    text = path.read_text(encoding="utf-8")
    assert yaml.safe_load(text) == {
        "managerPort": 17800,
        "buildProxy": {"enabled": True, "url": "http://127.0.0.1:10812"},
    }
    assert text.count("\n") == 1  # 单行映射保持单行


def test_write_build_proxy_replaces_existing_entry_in_flow_top_level(workspace: Workspace) -> None:
    path = workspace.config_path
    path.write_text(
        '{managerPort: 17800, buildProxy: {enabled: false, url: ""}, profile: "default"}\n',
        encoding="utf-8",
    )

    write_build_proxy(path, BuildProxy(enabled=True, url="http://10.1.2.3:8080"))

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["buildProxy"] == {"enabled": True, "url": "http://10.1.2.3:8080"}
    assert data["profile"] == "default" and data["managerPort"] == 17800


def test_write_build_proxy_rejects_duplicate_entry_in_flow_top_level(workspace: Workspace) -> None:
    """flow 映射里残留重复 buildProxy：拒绝写入，磁盘保持原样。"""
    path = workspace.config_path
    original = (
        '{buildProxy: {enabled: false, url: ""}, '
        'buildProxy: {enabled: false, url: "http://stale:1"}}\n'
    )
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ConfigError, match="重复的 buildProxy 段"):
        write_build_proxy(path, BuildProxy(enabled=True, url="http://127.0.0.1:10812"))
    assert path.read_text(encoding="utf-8") == original


# ---- lwa update：waitReady 只等实际重启的服务 -----------------------------------


def _opts(**kw) -> UpdateOptions:
    """默认关闭 doctor/同步/重启/复核，单测按需开启，避免触发真实 subprocess。"""
    base = dict(
        dry_run=False,
        skip_pip=True,
        sync_skills=False,
        sync_templates=False,
        restart_manager=False,
        restart_daemon=False,
        restart_gateway=False,
        restart_instances=False,
        run_doctor=False,
        review_access=False,
        repo=None,
    )
    base.update(kw)
    return UpdateOptions(**base)


def _forbid_autostart(monkeypatch: pytest.MonkeyPatch) -> None:
    """自启动在管路径不应被走到：重启协调一律回「未托管」，拉起直接失败。"""
    import local_webpage_access.cli._common as common

    monkeypatch.setattr(
        common, "coordinated_autostart_restart", lambda ws, name: (None, True, False)
    )

    def _no_start(ws, name, *a, **k):
        pytest.fail(f"不应触达自启动拉起：{name}")

    monkeypatch.setattr(common, "coordinated_autostart_start", _no_start)


def test_update_wait_ready_skips_services_that_were_not_restarted(
    workspace: Workspace, registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """daemon / gateway / manager 都是 skipped：不得再等 30s 并误报「仍未就绪」。"""
    import local_webpage_access.daemon as dmod
    import local_webpage_access.manager_service as msvc
    import local_webpage_access.updater as upd

    config = Config(managerEnabled=False)
    _forbid_autostart(monkeypatch)
    monkeypatch.setattr(dmod, "is_running", lambda ws: False)
    monkeypatch.setattr(msvc, "is_running", lambda ws, cfg: False)
    monkeypatch.setattr(
        upd,
        "_service_ready",
        lambda name, ws, cfg: pytest.fail(f"未重启的服务不应等待就绪：{name}"),
    )

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(restart_manager=True, restart_daemon=True, restart_gateway=True),
    )

    assert report.step("restartManager").status == "skipped"
    assert report.step("restartDaemon").status == "skipped"
    assert report.step("restartGateway").status == "skipped"
    assert report.step("waitReady") is None
    assert not report.has_warnings


def test_update_wait_ready_waits_only_for_restarted_services(
    workspace: Workspace, registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """daemon 实际重启、gateway 无需重启、manager 跳过：只等 daemon。"""
    import local_webpage_access.daemon as dmod
    import local_webpage_access.manager_service as msvc
    import local_webpage_access.updater as upd

    config = Config(managerEnabled=False)
    _forbid_autostart(monkeypatch)
    monkeypatch.setattr(dmod, "is_running", lambda ws: True)
    monkeypatch.setattr(dmod, "stop_daemon_internal", lambda ws: True)
    monkeypatch.setattr(dmod, "start_daemon", lambda ws, cfg, **kw: 5252)
    monkeypatch.setattr(msvc, "is_running", lambda ws, cfg: False)
    waited: list[list[str]] = []

    def _fake_wait(ws, cfg, names):
        waited.append(list(names))
        return True, 0.3, []

    monkeypatch.setattr(upd, "_wait_services_ready", _fake_wait)

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(restart_manager=True, restart_daemon=True, restart_gateway=True),
    )

    assert report.step("restartDaemon").status == "ok"
    assert report.step("restartGateway").status == "skipped"
    assert waited == [["daemon"]]
    assert report.step("waitReady").status == "ok"


def test_update_wait_ready_ignores_service_whose_restart_failed(
    workspace: Workspace, registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重启失败的服务不纳入就绪等待：失败已由 restart 步骤报告，不再追加超时 warning。"""
    import local_webpage_access.daemon as dmod
    import local_webpage_access.updater as upd

    _forbid_autostart(monkeypatch)
    monkeypatch.setattr(dmod, "is_running", lambda ws: True)
    monkeypatch.setattr(dmod, "stop_daemon_internal", lambda ws: False)
    monkeypatch.setattr(
        upd, "_wait_services_ready", lambda ws, cfg, names: pytest.fail("不应等待就绪")
    )

    report = run_update(
        workspace,
        Config(managerEnabled=False),
        registry,
        options=_opts(restart_daemon=True),
    )

    assert report.step("restartDaemon").status == "failed"
    assert report.step("waitReady") is None


# ---- 构建失败诊断：apt 全源失败与 pip 找不到版本 -------------------------------

#: 与 dockerfile_templates._APT_FAIL_HINT 同文（模板在 apt 切源链失败后必定打印）。
_APT_HINT = (
    "lwa: apt 安装失败。可能是镜像源不可达或过慢——可在 local-web.yml 的 "
    "buildMirrors 中调整 aptMirror / aptFallbacks / aptRetries / aptTimeout / aptBudget，"
    "或把系统包装入 systemDeps 后重试"
)
_PIP_HINT = (
    "lwa: 依赖安装失败。若日志是超时、连接失败或找不到版本，可在 local-web.yml 的 "
    "buildMirrors 中调整 pip / pipFallbacks / pipRetries / pipTimeout，"
    "或 enabled: false 走官方 PyPI；若是编译错误（缺少 gcc 或系统库），换源不会解决"
)
_APT_COMMAND_ECHO = (
    'process "/bin/sh -c set -eux;   rm -f /etc/apt/apt.conf.d/docker-clean;   '
    "echo 'Binary::apt::APT::Keep-Downloaded-Packages \\\"true\\\";' "
    "> /etc/apt/apt.conf.d/keep-cache; ( ( timeout -k 10 35 sh -c apt-get update && "
    "apt-get install -y --no-install-recommends --fix-missing hello ) ) "
    f"|| ( echo '{_APT_HINT}' && exit 1 )\""
)


def _apt_failure_body(source: str, *, fetch_lines: bool) -> str:
    """仿现场 build.log 的 apt 步骤失败输出（set -eux 跟踪行夹在真实报错之间）。"""
    step = [f"#8 [stage-0 3/8] RUN --mount=type=cache,target=/var/cache/apt {source}"]
    step += [
        "#8 0.035 + rm -f /etc/apt/apt.conf.d/docker-clean",
        "#8 0.036 + echo Binary::apt::APT::Keep-Downloaded-Packages \"true\";",
        "#8 0.036 + [ ! -f /tmp/lwa-official-debian.sources ]",
        "#8 0.040 + true",
        f"#8 0.040 + sed -i s/deb.debian.org/{source}/g /etc/apt/sources.list.d/debian.sources",
        "#8 0.041 + timeout -k 10 35 sh -c apt-get update",
    ]
    if fetch_lines:
        step += [
            f"#8 0.052 Err:1 http://{source}/debian trixie InRelease",
            f"#8 0.052 Could not connect to {source}:80 ({source}). - connect (111: Connection refused)",
            f"#8 0.052 Err:2 http://{source}/debian trixie-updates InRelease",
            f"#8 0.052 Unable to connect to {source}:http:",
            "#8 0.052 Reading package lists...",
            f"#8 0.060 W: Failed to fetch http://{source}/debian/dists/trixie/InRelease "
            f"Could not connect to {source}:80 ({source}). - connect (111: Connection refused)",
            "#8 0.060 W: Some index files failed to download. They have been ignored, "
            "or old ones used instead.",
        ]
    step += [
        "#8 0.065 Reading package lists...",
        "#8 0.066 Building dependency tree...",
        "#8 0.067 E: Unable to locate package hello",
        "#8 0.067 + rc=100",
        "#8 0.067 + [ 100 -eq 124 ]",
        "#8 0.067 + [ 100 -eq 137 ]",
        "#8 0.067 + exit 100",
        f"#8 0.069 + echo '{_APT_HINT}'",
        f"#8 0.069 {_APT_HINT}",
        "#8 0.069 + exit 1",
        f"#8 ERROR: {_APT_COMMAND_ECHO} did not complete successfully: exit code: 1",
        "------",
        f" > [stage-0 3/8] RUN --mount=type=cache,target=/var/cache/apt {source}",
        " 0.067 E: Unable to locate package hello",
        f" 0.069 {_APT_HINT}",
        "------",
        "Dockerfile:17",
        "--------------------",
        "",
        "  17 | >>> RUN --mount=type=cache,target=/var/cache/apt set -eux; rm -f …",
        f"  25 | >>>   ( ( timeout -k 10 35 sh -c apt-get update ) ) || ( echo '{_APT_HINT}' && exit 1 );",
        "--------------------",
        "",
        f"failed to solve: {_APT_COMMAND_ECHO} did not complete successfully: exit code: 1",
        "",
        "",
        "View build details: docker-desktop://dashboard/build/x/y/z",
    ]
    return (
        "#1 [internal] load build definition from Dockerfile\n#1 DONE 0.0s\n"
        "#5 DONE 0.0s\n#7 DONE 0.0s\n" + "\n".join(step) + "\n"
    )


def test_classify_apt_all_sources_refused_despite_trace_lines() -> None:
    """apt 源全部拒绝连接：``Err:`` 被 set -x 跟踪行挤出 8 行窗口时仍须归因为镜像源。"""
    from local_webpage_access.build_diagnostics import classify_build_failure

    hint = classify_build_failure(_apt_failure_body("127.0.0.1", fetch_lines=True))

    assert hint is not None and hint.kind == "apt" and hint.confidence == "likely"
    assert "镜像源不可达" in hint.summary


def test_classify_apt_package_missing_without_fetch_failure_is_uncertain() -> None:
    """步骤里只有「找不到包」：如实说明可能是包名写错，不断言镜像源不可达。"""
    from local_webpage_access.build_diagnostics import classify_build_failure

    hint = classify_build_failure(_apt_failure_body("mirrors.aliyun.com", fetch_lines=False))

    assert hint is not None and hint.kind == "apt" and hint.confidence == "uncertain"
    assert "包名写错" in hint.summary and "镜像源不可达" not in hint.summary


def test_classify_pip_no_matching_distribution() -> None:
    from local_webpage_access.build_diagnostics import classify_build_failure

    text = (
        "#9 DONE 1.2s\n"
        "#10 [stage-0 5/7] RUN --mount=type=cache,target=/root/.cache/pip "
        f"( pip install -r requirements.txt ) || ( echo '{_PIP_HINT}' && exit 1 )\n"
        "#10 0.998 Looking in indexes: http://host.docker.internal:52268/pip-all/bad/simple\n"
        "#10 1.006 ERROR: Could not find a version that satisfies the requirement "
        "Flask==3.1.2 (from versions: none)\n"
        "#10 1.007 ERROR: No matching distribution found for Flask==3.1.2\n"
        "#10 1.245 lwa: 依赖安装失败。若日志是超时、连接失败或找不到版本\n"
        '#10 ERROR: process "/bin/sh -c ( pip install -r requirements.txt ) '
        "|| ( echo 'lwa: 依赖安装失败。若日志是超时' && exit 1 )\" "
        "did not complete successfully: exit code: 1\n"
        "------\n"
        "Dockerfile:19\n"
        "--------------------\n"
        f"  19 | >>> RUN ( pip install -r requirements.txt ) || ( echo '{_PIP_HINT}' && exit 1 )\n"
        "--------------------\n"
        'failed to solve: process "/bin/sh -c ( pip install ) '
        "|| ( echo 'lwa: 依赖安装失败。若日志是超时' && exit 1 )\" "
        "did not complete successfully: exit code: 1\n"
    )

    hint = classify_build_failure(text)

    assert hint is not None and hint.kind == "pip" and hint.confidence == "uncertain"
    assert "No matching distribution" in hint.summary and "pipFallbacks" in hint.summary


def test_classify_pip_source_unreachable_with_connection_error_is_likely() -> None:
    from local_webpage_access.build_diagnostics import classify_build_failure

    text = (
        "#10 1.1 WARNING: Retrying (Retry(total=0)) after connection broken by "
        "'NewConnectionError': Failed to establish a new connection: [Errno 111] "
        "Connection refused': /simple/flask/\n"
        "#10 1.2 ERROR: No matching distribution found for Flask==3.1.2\n"
        "#10 ERROR: process \"/bin/sh -c pip install\" did not complete successfully: exit code: 1\n"
    )

    hint = classify_build_failure(text)

    assert hint is not None and hint.kind == "pip" and hint.confidence == "likely"
    assert "pip 源不可达" in hint.summary


def test_command_echo_and_dockerfile_excerpt_do_not_drive_classification() -> None:
    """CHK-460 同理：只有命令回显/摘录里出现出口提示与分类关键词、步骤输出里没有，不得归因。"""
    from local_webpage_access.build_diagnostics import classify_build_failure

    def _text(solve_tail: str) -> str:
        return (
            "#12 [stage-0 7/7] RUN cp -r dist /srv\n"
            '#12 ERROR: process "/bin/sh -c cp -r dist /srv && echo \'Failed building wheel '
            f"{_PIP_HINT} {_APT_HINT}' && echo lwa: apt 安装失败\" did not complete successfully\n"
            "------\n"
            " > [stage-0 7/7] RUN cp -r dist /srv && echo 'Failed building wheel "
            f"{_PIP_HINT}'\n"
            "Dockerfile:30\n"
            "  30 | >>> RUN cp -r dist /srv && echo 'Failed building wheel "
            f"{_PIP_HINT}'\n"
            "--------------------\n"
            'failed to solve: process "/bin/sh -c cp -r dist /srv && echo \'lwa: apt 安装失败 '
            "No matching distribution found\" did not complete successfully: exit code: 1"
            + solve_tail
        )

    assert classify_build_failure(_text("\n")) is None
    # 没有闭合引号的异常形态：整行都按命令回显处理，同样不得归因
    unclosed = _text("\n").replace('No matching distribution found" did', "No matching distribution found did")
    assert classify_build_failure(unclosed) is None
    # buildx CLI 前缀形态（定位回退到其前的 #N ERROR:）同理
    buildx = _text("\n").replace(
        "\nfailed to solve: process ", "\nERROR: failed to build: failed to solve: process "
    )
    assert buildx != _text("\n")
    assert classify_build_failure(buildx) is None


def test_failure_region_keeps_non_trace_lines_when_trace_floods_tail() -> None:
    """窗口按非跟踪行计 8 行：跟踪行再多，倒数第 8 条真实输出仍在窗口内。"""
    from local_webpage_access.build_diagnostics import _failure_region

    real = [f"#8 1.{i} real output line {i}" for i in range(8)]
    trace = [f"#8 2.{i} + step_{i}" for i in range(12)]
    blob = (
        "#8 0.1 earliest\n"
        + "\n".join(real)
        + "\n"
        + "\n".join(trace)
        + '\n#8 ERROR: process "/bin/sh -c x" did not complete successfully\n'
    )

    region = _failure_region(blob)

    assert "real output line 0" in region  # 倒数第 8 条非跟踪行
    assert "earliest" not in region
    assert "+ step_11" in region  # 窗口内的跟踪行保留作上下文


def test_error_summary_shows_real_failure_lines_not_command_echo() -> None:
    """摘要附失败步骤的实际输出，不再被 failed-to-solve 的长命令回显占满。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    summary = _error_summary_with_hint(_apt_failure_body("127.0.0.1", fetch_lines=True))

    assert "镜像源不可达：apt 拉取失败" in summary
    assert "E: Unable to locate package hello" in summary
    assert "Connection refused" in summary
    assert "exit code: 1" in summary and "完整命令见 build.log" in summary
    # 长命令回显只剩开头；重复回显、Dockerfile 摘录与跟踪行不再出现
    assert "sed -i s/deb.debian.org" not in summary
    assert "Binary::apt::APT::Keep-Downloaded-Packages" not in summary
    assert ">>> RUN" not in summary
    assert "+ rc=100" not in summary
    assert summary.count("E: Unable to locate package hello") == 1
    assert len(summary) <= 1200


def test_error_summary_keeps_raw_tail_for_plain_docker_errors() -> None:
    """非 BuildKit 构建失败（普通 compose 命令输出）仍附原始尾部。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    text = "service \"app\" refers to undefined network net1: invalid compose project\n"

    assert _error_summary_with_hint(text) == text.strip()


def _buildx_form(text: str) -> str:
    """``docker buildx build`` 的输出形态：failed-to-solve 行首多一层汇总前缀。"""
    replaced = text.replace(
        "\nfailed to solve: process ", "\nERROR: failed to build: failed to solve: process "
    )
    assert replaced != text  # 自证：样本里确有 failed-to-solve 行
    return replaced


@pytest.mark.parametrize("location", ["Dockerfile:17", "Dockerfile:17-25", "Dockerfile.alt:2"])
def test_error_summary_omits_dockerfile_excerpt_location_line(location: str) -> None:
    """Dockerfile 摘录块的定位行不是报错，不得作为残片混进摘要（BUG-1057 复验补修）。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    body = _apt_failure_body("127.0.0.1", fetch_lines=True).replace("Dockerfile:17", location)
    assert location in body  # 自证

    for text in (body, _buildx_form(body)):
        summary = _error_summary_with_hint(text)

        assert "镜像源不可达：apt 拉取失败" in summary
        assert "E: Unable to locate package hello" in summary
        assert location not in summary


def test_error_summary_truncated_command_echo_closes_with_single_quote() -> None:
    """截断后的 failed-to-solve 行：命令开头 + 截断说明 + 原有闭合引号，不多出一个引号。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    body = _apt_failure_body("127.0.0.1", fetch_lines=True)

    for text, solve_prefix in (
        (body, "failed to solve: process "),
        (_buildx_form(body), "ERROR: failed to build: failed to solve: process "),
    ):
        summary = _error_summary_with_hint(text)
        solve_lines = [ln for ln in summary.splitlines() if ln.startswith(solve_prefix)]

        assert len(solve_lines) == 1
        assert "完整命令见 build.log" in solve_lines[0]
        assert solve_lines[0].endswith('build.log）" did not complete successfully: exit code: 1')
        assert "Binary::apt::APT::Keep-Downloaded-Packages" not in summary


def test_failure_region_locates_step_before_buildx_summary_line() -> None:
    """末尾的 ``ERROR: failed to build: failed to solve: …`` 不带步骤号：
    失败步骤须按其前的 ``#N ERROR:`` 定位，否则窗口落在 Dockerfile 摘录上。"""
    from local_webpage_access.build_diagnostics import _failure_region

    region = _failure_region(_buildx_form(_apt_failure_body("127.0.0.1", fetch_lines=True)))

    assert "E: Unable to locate package hello" in region
    assert "Connection refused" in region
    assert "ERROR: failed to build: failed to solve: process " in region


def test_apt_source_refused_is_diagnosed_in_buildx_cli_output() -> None:
    """buildx CLI 形态下同样归因为镜像源不可达，摘要带步骤真实输出（BUG-1057 复验补修）。"""
    from local_webpage_access.build_diagnostics import classify_build_failure
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    text = _buildx_form(_apt_failure_body("127.0.0.1", fetch_lines=True))

    hint = classify_build_failure(text)

    assert hint is not None and hint.kind == "apt" and hint.confidence == "likely"
    assert "镜像源不可达" in hint.summary
    summary = _error_summary_with_hint(text)
    assert "镜像源不可达：apt 拉取失败" in summary
    assert "E: Unable to locate package hello" in summary
    assert "Connection refused" in summary
    assert "exit code: 1" in summary
    assert len(summary) <= 1200


def test_failure_window_stays_inside_the_failing_build_of_an_appended_log() -> None:
    """build.log 追加写：上一次构建里同号步骤的输出不得混进本次失败摘要与归因。"""
    from local_webpage_access.build_diagnostics import classify_build_failure
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    # 第一次构建：源 10.0.0.1 拒绝连接（有拉取失败特征）；
    # 第二次构建：源 127.0.0.1 可达但包不存在（只有「找不到包」）。
    appended = _apt_failure_body("10.0.0.1", fetch_lines=True) + _apt_failure_body(
        "127.0.0.1", fetch_lines=False
    )
    assert appended.count("#8 [stage-0 3/8] RUN") == 2  # 自证：同号步骤头出现两次

    hint = classify_build_failure(appended)

    assert hint is not None and hint.kind == "apt" and hint.confidence == "uncertain"
    summary = _error_summary_with_hint(appended)
    _, _, raw_tail = summary.partition("\n——\n")
    assert "包名写错" in summary and "镜像源不可达：apt 拉取失败" not in summary
    # 上一构建（10.0.0.1）的步骤输出不得出现；「下载源」一行按整段文本列出，不在本例范围
    assert "10.0.0.1" not in raw_tail
    assert "E: Unable to locate package hello" in raw_tail


def test_error_summary_keeps_repeated_error_lines_from_each_failed_source() -> None:
    """主源、备用源依次失败会打出内容相同的报错：都是证据，不得按内容去重；
    只去掉 ERROR 行之后 BuildKit 重复回显的尾行。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    def _attempt(index: str) -> list[str]:
        return [
            f"#10 0.9 Looking in indexes: {index}",
            "#10 1.0 ERROR: Could not find a version that satisfies the requirement "
            "Flask==3.1.2 (from versions: none)",
            "#10 1.1 ERROR: No matching distribution found for Flask==3.1.2",
        ]

    text = (
        "#10 [stage-0 5/7] RUN --mount=type=cache,target=/root/.cache/pip "
        "( pip install -r requirements.txt ) || ( echo 'lwa: 依赖安装失败' && exit 1 )\n"
        + "\n".join(_attempt("http://a/simple") + _attempt("http://b/simple"))
        + f"\n#10 1.2 {_PIP_HINT}\n"
        + '#10 ERROR: process "/bin/sh -c ( pip install -r requirements.txt ) || '
        "( echo 'lwa: 依赖安装失败' && exit 1 )\" "
        "did not complete successfully: exit code: 1\n"
        "------\n"
        " > [stage-0 5/7] RUN --mount=type=cache,target=/root/.cache/pip ( pip install )\n"
        "------\n"
        + "\n".join(
            line.removeprefix("#10 ") for line in _attempt("http://a/simple")
        )
        + "\n------\n"
        'failed to solve: process "/bin/sh -c ( pip install -r requirements.txt ) || '
        "( echo 'lwa: 依赖安装失败' && exit 1 )\" "
        "did not complete successfully: exit code: 1\n"
    )

    summary = _error_summary_with_hint(text)
    lines = summary.splitlines()

    assert "pip 在当前源找不到可用版本" in summary
    assert summary.count("ERROR: No matching distribution found for Flask==3.1.2") == 2
    assert summary.count("Could not find a version that satisfies") == 2
    positions = [next(i for i, ln in enumerate(lines) if key in ln) for key in (
        "http://a/simple",
        "http://b/simple",
        _PIP_HINT,
        "failed to solve: process ",
    )]
    assert positions == sorted(positions)  # 主源 → 备用源 → 出口提示 → 汇总行，顺序不乱
    assert summary.count(_PIP_HINT) == 1


# ---- 重复 remove：实例行已删时的事件写入 ---------------------------------------

#: 与现场 lwa.log 报错对应的实例（保数据移除后 apps/<id>/ 仍在）。
_GHOST = "eval16-mac-1208-apt-container"


@pytest.fixture()
def lwa_log(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    """捕获产品日志；返回取记录的函数，并保证「没捕获到」不会被当成「没有 ERROR」。"""
    import logging

    logger = logging.getLogger("local_webpage_access")
    # setup_logging 会把该 logger 的 propagate 关掉，caplog 挂在根 logger 上收不到。
    monkeypatch.setattr(logger, "propagate", True, raising=False)
    caplog.set_level(logging.DEBUG, logger="local_webpage_access")

    def _records() -> list[logging.LogRecord]:
        return [
            r for r in caplog.records if r.name.startswith("local_webpage_access")
        ]

    return _records


def _error_messages(records) -> list[str]:
    return [r.getMessage() for r in records if r.levelno >= 40]


def _instance_row(iid: str) -> dict:
    """instances 表的最小完整行（绕过 manifest，仅用于 registry 层用例）。"""
    now = "2026-12-08T00:00:00"
    return {
        "id": iid,
        "name": iid,
        "version": "1",
        "kind": "static",
        "runtime": "shared-static",
        "serving_mode": "shared-static",
        "resource_profile": "tiny",
        "stack_json": "[]",
        "has_database": 0,
        "database_type": None,
        "database_json": None,
        "desired_state": "stopped",
        "status": "stopped",
        "app_path": None,
        "source_zip_path": None,
        "created_at": now,
        "updated_at": now,
        "last_started_at": None,
        "last_health_check_at": None,
        "last_error": None,
    }


def test_event_for_unregistered_instance_is_recorded_as_orphan(
    workspace: Workspace, registry, lwa_log
) -> None:
    """实例行已删：DockerRuntime 的实例级事件改记 orphan，不再刷 ERROR 堆栈。"""
    from local_webpage_access.docker_runtime import DockerRuntime

    DockerRuntime(workspace, registry)._event(_GHOST, "stop", "容器已停止")

    records = lwa_log()
    assert any("改记为 orphan 事件" in r.getMessage() for r in records), [  # 确实捕获到了
        r.getMessage() for r in records
    ]
    assert _error_messages(records) == []
    events = registry.list_events(None)
    assert events[0]["instance_id"] is None
    assert events[0]["event_type"] == "stop"
    assert events[0]["message"] == f"[instance={_GHOST}] 容器已停止"


def test_add_event_keeps_events_linked_while_instance_row_exists(registry) -> None:
    """实例行存在时事件仍关联到该实例——只有外键失败才降级为 orphan。"""
    registry.upsert_instance(_instance_row(_GHOST))

    event_id = registry.add_event(_GHOST, "stop", "容器已停止")
    linked = [e for e in registry.list_events(_GHOST) if e["id"] == event_id]

    assert linked and linked[0]["instance_id"] == _GHOST
    assert linked[0]["message"] == "容器已停止"


def test_add_event_still_raises_other_integrity_errors(registry) -> None:
    """只有外键失败才降级；其它完整性错误（如 NOT NULL）照常上抛。"""
    from local_webpage_access.errors import RegistryError

    with pytest.raises(RegistryError, match="NOT NULL"):
        registry.add_event(None, None, "缺少事件类型")


def test_repeated_remove_of_kept_data_instance_logs_no_error(
    workspace: Workspace, registry, config, lwa_log, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端：实例已从 registry 移除、apps/<id>/ 保留，再 remove 一次不产生 ERROR 日志。"""
    from local_webpage_access import docker_runtime
    from local_webpage_access.lifecycle import remove_instance

    workspace.ensure_app_dirs(_GHOST)
    workspace.app_docker(_GHOST).mkdir(parents=True, exist_ok=True)
    workspace.app_compose_path(_GHOST).write_text("services: {}\n", encoding="utf-8")
    workspace.app_dockerfile_path(_GHOST).write_text("FROM scratch\n", encoding="utf-8")
    InstanceManifest(
        id=_GHOST,
        name=_GHOST,
        version="1",
        kind=Kind.PYTHON,
        stack=["flask"],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName=f"lwa-{_GHOST}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            containerId="cid-ghost",
            hostPort=21000,
        ),
        entry=EntryConfig(install="pip install -r requirements.txt", start="python app.py"),
        status=Status.STOPPED,
        desiredState=DesiredState.STOPPED,
    ).save(workspace.app_manifest_path(_GHOST))

    def _ok(args, *, cwd, log_path=None, timeout=60, env=None):
        return docker_runtime.ComposeResult(args=list(args), returncode=0, stdout="", stderr="")

    monkeypatch.setattr(docker_runtime, "_execute", _ok)
    monkeypatch.setattr("local_webpage_access.hosting._http_ok", lambda port, **kw: False)

    remove_instance(workspace, config, registry, _GHOST)  # registry 里本来就没有这一行

    records = lwa_log()
    messages = [r.getMessage() for r in records]
    assert any("不在 registry 中" in m for m in messages), messages  # 确实捕获到了
    assert _error_messages(records) == []
    assert registry.get_instance(_GHOST) is None
    stops = [e for e in registry.list_events(None) if e["event_type"] == "stop"]
    assert stops and all(e["instance_id"] is None for e in stops)
    assert all(_GHOST in e["message"] for e in stops)  # 实例 ID 仍可追溯
    assert workspace.app_manifest_path(_GHOST).is_file()  # 非 purge：目录保留


# ---- merged from test_s3_migration_start_command.py ----

deployed__s3_migration_start_command = s301.deployed
rt = s301.rt


@pytest.fixture()
def scanner_start(tmp_path):
    project = tmp_path / "fastapi"
    project.mkdir()
    (project / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")
    (project / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    command = scanner._python_start_command(["fastapi"], scanner.summarize(project))
    assert command and "alembic upgrade head" in command
    return command


@pytest.fixture()
def target_start(workspace, deployed__s3_migration_start_command, scanner_start):
    """目标有迁移，当前配置没有；模拟已经产生的空命令留档。"""
    snap = versions.build_snapshot_dir(workspace, "demo", deployed__s3_migration_start_command["b1"])
    (snap / "Dockerfile").write_text(
        "FROM python:3.13\nCMD " + json.dumps(["sh", "-c", scanner_start]) + "\n",
        encoding="utf-8",
    )
    versions.write_migration_archive(workspace, "demo", deployed__s3_migration_start_command["b1"], "")
    assert not rollback.prestart_has_migration(deployed__s3_migration_start_command["manifest"])
    return deployed__s3_migration_start_command["b1"]


@pytest.fixture()
def verification_passed(monkeypatch):
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: s301._verify("passed")
    )


def test_scanner_start_requires_current_confirmation(scanner_start):
    manifest = make_container_manifest("demo")
    manifest.entry.start = scanner_start
    assert not manifest.preStart and not manifest.buildHooks
    assert rollback.prestart_has_migration(manifest)


def test_archive_includes_scanner_start(workspace, scanner_start):
    manifest = make_container_manifest("demo")
    manifest.entry.start = scanner_start
    rollback.archive_version_migration(workspace, "demo", 1, manifest)
    archived = versions.read_migration_archive(workspace, "demo", 1)
    assert archived == (scanner_start, "commands")


def test_archiving_does_not_hide_scanner_migration(workspace, deployed__s3_migration_start_command, target_start, scanner_start):
    snap = versions.build_snapshot_dir(workspace, "demo", target_start)
    (snap / versions.MIGRATION_COMMANDS_FILE).unlink()
    assert rollback.target_version_has_migration(workspace, "demo", target_start)
    manifest = deployed__s3_migration_start_command["manifest"].model_copy(deep=True)
    manifest.entry.start = scanner_start
    rollback.archive_version_migration(workspace, "demo", target_start, manifest)
    assert rollback.target_version_has_migration(workspace, "demo", target_start)


@pytest.mark.parametrize("commands", ["", "echo ready"])
def test_incomplete_archive_cannot_hide_snapshot_migration(workspace, target_start, commands):
    versions.write_migration_archive(workspace, "demo", target_start, commands)
    assert rollback.target_version_has_migration(workspace, "demo", target_start)


def test_snapshot_comments_do_not_require_confirmation(workspace):
    versions.write_migration_archive(workspace, "demo", 1, "echo ready")
    snap = versions.build_snapshot_dir(workspace, "demo", 1)
    (snap / "Dockerfile").write_text(
        '# RUN alembic upgrade head\nFROM python:3.13\nCMD ["python", "app.py"]\n',
        encoding="utf-8",
    )
    assert not rollback.target_version_has_migration(workspace, "demo", 1)


def test_rollback_rejects_incomplete_archive_before_side_effects(
    workspace, registry, config, target_start, rt, verification_passed
):
    _, order, tags = rt
    before = workspace.app_manifest_path("demo").read_bytes()
    revision = registry.get_revision("demo")
    with pytest.raises(rollback.RollbackNeedsYes):
        rollback.rollback_instance(workspace, config, registry, "demo", to_build_id=target_start)
    assert order == [] and tags == []
    assert workspace.app_manifest_path("demo").read_bytes() == before
    assert registry.get_revision("demo") == revision


def test_rollback_explicit_confirmation_allows_scanner_migration(
    workspace, registry, config, target_start, rt, verification_passed
):
    _, order, _ = rt
    manifest = rollback.rollback_instance(
        workspace, config, registry, "demo", to_build_id=target_start, yes=True
    )
    assert manifest.lastOperation["toBuildId"] == target_start
    assert order == ["stop", "up"]


def test_cli_rejects_target_scanner_migration_without_yes(
    workspace, registry, config, target_start, rt, verification_passed, monkeypatch
):
    from local_webpage_access.cli import app

    monkeypatch.setattr(
        "local_webpage_access.cli.versions.open_workspace_registry",
        lambda: (workspace, config, registry),
    )
    _, order, tags = rt
    result = CliRunner().invoke(app, ["rollback", "demo", "--to", str(target_start)])
    assert result.exit_code == 1, result.output
    assert "--yes" in result.output
    assert order == [] and tags == []


def test_manager_version_flags_include_target_scanner_migration(
    workspace, registry, config, target_start, rt, monkeypatch
):
    monkeypatch.setattr(versions, "image_disk_usage_bytes", lambda refs: 0)
    payload = versions_payload(workspace, config, registry, "demo")
    item = next(row for row in payload["versions"] if row["id"] == target_start)
    assert item["hasMigration"] and item["requiresConfirm"]
    assert payload["requiresConfirm"]


def test_manager_rejects_target_scanner_migration_without_confirm(
    workspace, registry, config, target_start, rt, verification_passed, monkeypatch
):
    # 真实历史路由、Registry 和回滚守卫；只隔离认证、Docker 能力与状态探测。
    monkeypatch.setattr("local_webpage_access.status.sync_status", lambda *a, **k: None)
    monkeypatch.setattr(
        "local_webpage_access.status.instance_status",
        lambda *a, **k: SimpleNamespace(to_dict=lambda: {}),
    )
    app = FastAPI()
    app.state.workspace = workspace
    app.state.config = config
    app.state.registry = registry
    register_history_routes(
        app, api=Depends(lambda: None), docker_ops_blocked_reason=lambda *a: None
    )
    _, order, tags = rt
    with TestClient(app) as client:
        response = client.post(
            "/api/instances/demo/rollback", json={"toBuildId": target_start, "confirm": False}
        )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error"]["code"] == "rollback_needs_yes"
    assert order == [] and tags == []


def test_static_success_replaces_failed_operation_and_observes_folder(workspace, registry, config):
    import json
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.status import instance_status

    _seed_static_instance(workspace, registry, "demo")
    path = workspace.app_manifest_path("demo")
    m = InstanceManifest.load(path)
    m.lastOperation = {"kind": "deploy", "status": "failed", "error": "old template"}
    m.sourceKind = "folder"
    source = workspace.root.parent / "gone"
    m.sourceDirPath = str(source)
    m.save(path)
    registry.upsert_from_manifest(m)
    assert instance_status(workspace, config, registry, "demo").to_dict()["sourceDirAvailable"] is False
    host_static(workspace, config, registry, "demo")
    try:
        op = json.loads(registry.get_instance("demo")["last_operation_json"])
        assert op == InstanceManifest.load(path).lastOperation
        assert op["status"] == "succeeded" and op["finishedAt"] and "error" not in op
        source.mkdir()
        assert instance_status(workspace, config, registry, "demo").to_dict()["sourceDirAvailable"]
    finally:
        stop_instance(workspace, config, registry, "demo")


# ---- W03/H1 受限发布复制：链接/越界不落盘，旧站保留 ---------------------------


def _h1_outside_marker(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "secret.txt").write_text("OUTSIDE-MARKER-H1", encoding="utf-8")
    return outside


def _h1_old_dst(tmp_path: Path) -> Path:
    dst = tmp_path / "public"
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "old.txt").write_text("old-site-ok", encoding="utf-8")
    return dst


@pytest.mark.parametrize(
    "case", ["file_link", "dir_link", "broken_link", "link_loop", "nested_dir_link"]
)
def test_w03_1_h1_sync_dir_rejects_links_and_preserves_old_site(
    tmp_path: Path, case: str
) -> None:
    from local_webpage_access.restricted_fs import RestrictedPathError

    outside = _h1_outside_marker(tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    (src / "index.html").write_text("new-ok", encoding="utf-8")
    if case == "file_link":
        (src / "leak.txt").symlink_to(outside / "secret.txt")
    elif case == "dir_link":
        (src / "leakdir").symlink_to(outside, target_is_directory=True)
    elif case == "broken_link":
        (src / "broken.txt").symlink_to(outside / "missing-target.txt")
    elif case == "link_loop":
        (src / "loop-a").symlink_to(src / "loop-b")
        (src / "loop-b").symlink_to(src / "loop-a")
    elif case == "nested_dir_link":
        sub = src / "sub"
        sub.mkdir()
        (sub / "ok.txt").write_text("ok", encoding="utf-8")
        (sub / "leak.txt").symlink_to(outside / "secret.txt")
    dst = _h1_old_dst(tmp_path)
    with pytest.raises(RestrictedPathError):
        sync_dir(src, dst)
    assert (dst / "old.txt").read_text(encoding="utf-8") == "old-site-ok"
    assert not (dst / "index.html").exists()
    all_text = "".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in dst.rglob("*")
        if p.is_file() and not p.is_symlink()
    )
    assert "OUTSIDE-MARKER-H1" not in all_text
    # 暂存目录失败后清理，不残留兄弟临时目录
    leftovers = [p for p in dst.parent.iterdir() if p.name.startswith(".public.new-")]
    assert leftovers == []


def test_w03_1_h1_sync_dir_rejects_link_swapped_after_check(
    tmp_path: Path, monkeypatch
) -> None:
    from local_webpage_access import restricted_fs

    outside = _h1_outside_marker(tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("a-ok", encoding="utf-8")
    (src / "b.txt").write_text("b-ok", encoding="utf-8")
    dst = _h1_old_dst(tmp_path)
    real_copy = restricted_fs.copy_regular_file_fd
    swapped = {"done": False}

    def _race_copy(src_fd, target, **kwargs):
        real_copy(src_fd, target, **kwargs)
        if not swapped["done"] and Path(target).name == "a.txt":
            swapped["done"] = True
            (src / "b.txt").unlink()
            (src / "b.txt").symlink_to(outside / "secret.txt")

    monkeypatch.setattr(restricted_fs, "copy_regular_file_fd", _race_copy)
    with pytest.raises(restricted_fs.RestrictedPathError):
        sync_dir(src, dst)
    assert swapped["done"] is True
    assert (dst / "old.txt").read_text(encoding="utf-8") == "old-site-ok"
    assert not (dst / "a.txt").exists() and not (dst / "b.txt").exists()
    leftovers = [p for p in dst.parent.iterdir() if p.name.startswith(".public.new-")]
    assert leftovers == []


def test_w03_1_h1_sync_dir_publishes_normal_tree(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "index.html").write_text("new-ok", encoding="utf-8")
    (src / "assets").mkdir()
    (src / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    dst = _h1_old_dst(tmp_path)
    sync_dir(src, dst)
    assert (dst / "index.html").read_text(encoding="utf-8") == "new-ok"
    assert (dst / "assets" / "app.js").read_text(encoding="utf-8") == "console.log(1)"
    assert not (dst / "old.txt").exists()


def test_w03_1_h1_copy_item_and_promote_reject_links_and_preserve_target(
    tmp_path: Path,
) -> None:
    from local_webpage_access import hosting
    from local_webpage_access.restricted_fs import RestrictedPathError

    outside = _h1_outside_marker(tmp_path)
    public = tmp_path / "public"
    public.mkdir()
    (public / "old.txt").write_text("old-site-ok", encoding="utf-8")
    # 单文件链接复制：拒绝且旧目标保留
    link_file = tmp_path / "linked.html"
    link_file.symlink_to(outside / "secret.txt")
    target_old = public / "index.html"
    target_old.write_text("old-index", encoding="utf-8")
    with pytest.raises(RestrictedPathError):
        hosting._copy_item(link_file, target_old)
    assert target_old.read_text(encoding="utf-8") == "old-index"
    # promote 子目录含链接：拒绝且 public 旧内容保持
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "ok.txt").write_text("new-nested", encoding="utf-8")
    (nested / "leak.txt").symlink_to(outside / "secret.txt")
    with pytest.raises(RestrictedPathError):
        hosting._promote_to_root(nested, public)
    assert (public / "old.txt").read_text(encoding="utf-8") == "old-site-ok"
    assert not (public / "ok.txt").exists()
    assert not (public / "leak.txt").exists()
