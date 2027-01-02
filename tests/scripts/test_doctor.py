"""doctor 模块测试（WBS-26 lwa doctor 与排障辅助）。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Sequence

import pytest

from local_webpage_access.config import load_config
from local_webpage_access.doctor import (
    STATUS_FAIL,
    STATUS_OK,
    STATUS_SKIP,
    STATUS_WARN,
    CheckResult,
    diagnose_instance,
    check_docker,
    check_docker_compose,
    check_caddy,
    check_caddy_health,
    check_caddy_log_redaction,
    check_lan_url_stale,
    check_wsl_lan_exposure,
    check_backend_handoff,
    check_port_contention,
    check_disk_space,
    check_memory,
    check_port_pool,
    check_python_packages,
    check_python_version,
    check_base_image_readiness,
    _dockerfile_from_images,
    check_node_toolchain,
    check_registry,
    check_static_gateway,
    format_report,
    run_doctor,
)
from tests.scripts._helpers import make_container_manifest

from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry

# ---- merged imports ----
import json
from local_webpage_access import autostart as asm
from local_webpage_access.doctor import check_restart_resilience
from local_webpage_access.doctor import check_service_runtime_state
from unittest.mock import MagicMock
from local_webpage_access.host_bootstrap import ComponentNeed
from local_webpage_access.host_bootstrap import DockerEngineState
from local_webpage_access.host_bootstrap import DockerOfferResult
from local_webpage_access.host_bootstrap import detect_caddy
from local_webpage_access.host_bootstrap import detect_docker_compose
from local_webpage_access.host_bootstrap import detect_docker_engine
from local_webpage_access.host_bootstrap import plan_full_install
from local_webpage_access.host_bootstrap import resolve_install_script
from local_webpage_access.host_bootstrap import resolve_profile
from local_webpage_access.host_bootstrap import run_full_bootstrap
from local_webpage_access.host_bootstrap import should_offer_docker_install
from local_webpage_access.host_bootstrap import maybe_offer_docker_install
from local_webpage_access.caddy_runtime import save_caddy_runtime, snapshot_caddy_runtime
from local_webpage_access.version_requirements import MIN_CADDY_VERSION, RECOMMENDED_CADDY_VERSION
from local_webpage_access.version_requirements import MIN_COMPOSE_VERSION
from local_webpage_access.version_requirements import MIN_DOCKER_VERSION
import os
import shlex
from importlib.resources import files
from local_webpage_access import setup as setup_mod
from local_webpage_access.setup import format_setup_report
from local_webpage_access.setup import render_setup_script
from local_webpage_access.setup import run_setup
from datetime import datetime
from types import SimpleNamespace
from local_webpage_access.config import default_config
from local_webpage_access.doctor import check_service_version_drift
from local_webpage_access.models import ContainerConfig
from local_webpage_access.models import EntryConfig
from local_webpage_access.models import InstanceManifest
from local_webpage_access.models import Kind
from local_webpage_access.models import ResourceProfile
from local_webpage_access.models import Runtime
from local_webpage_access.models import ServingMode
from local_webpage_access.models import Status
import sys
import time
from local_webpage_access import host_bootstrap
from local_webpage_access.host_bootstrap import InstallPlanItem


# ---- 辅助：可注入的假 runner / port checker --------------------------------


def _proc(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _runner_from_map(
    mapping: dict[tuple[str, ...], subprocess.CompletedProcess],
):
    """构造一个按 args 前缀匹配返回结果的 runner。"""

    def runner(args: Sequence[str]):
        key = tuple(args)
        # 精确匹配优先，再退到前缀
        if key in mapping:
            return mapping[key]
        for prefix, result in mapping.items():
            if key[: len(prefix)] == prefix:
                return result
        return _proc(127, stderr="not found")

    return runner


def _failing_runner(args: Sequence[str]) -> subprocess.CompletedProcess:
    return _proc(127, stderr="command not found")


def _all_ports_free(port: int) -> bool:
    return False


def _port_busy(port: int) -> bool:
    return True


# ---- 通用 fixture ---------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path):
    """初始化一个工作区，返回 (ws, config, reg)。"""
    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    yield ws, config, reg
    reg.close()


# ---- WBS-26.02 Python 版本 ------------------------------------------------


def test_check_python_version_ok() -> None:
    r = check_python_version()
    assert r.status == STATUS_OK
    assert "Python" in r.message


def test_pid_alive_local_windows_does_not_os_kill(monkeypatch) -> None:
    """BUG-178：Windows 上 _pid_alive_local 用 OpenProcess(SYNCHRONIZE)，不调 os.kill。

    os.kill(pid, 0) 在 Windows 走 TerminateProcess 会真的杀进程；只读诊断
    （check_caddy_health 探 caddy.pid）若走它将误杀 Caddy master。
    """
    import ctypes

    import local_webpage_access.doctor as doc

    monkeypatch.setattr(doc.sys, "platform", "win32")
    killed: list[tuple] = []
    monkeypatch.setattr(doc.os, "kill", lambda *a, **k: killed.append(a))

    class _FakeKernelAlive:
        def OpenProcess(self, access, inherit, pid):
            return 42  # 非零句柄 → 视为存活

        def CloseHandle(self, handle):
            return 1

    class _FakeKernelDead:
        def OpenProcess(self, access, inherit, pid):
            return 0  # 零句柄 → 进程不存在

        def CloseHandle(self, handle):
            return 1

    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: _FakeKernelAlive(), raising=False)
    assert doc._pid_alive_local(1234) is True
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: _FakeKernelDead(), raising=False)
    assert doc._pid_alive_local(1234) is False
    # 关键：win32 分支绝不走 os.kill（否则 TerminateProcess 误杀）
    assert killed == []


# ---- WBS-26.03 Docker -----------------------------------------------------


def test_check_docker_ok() -> None:
    runner = _runner_from_map({("docker", "version"): _proc(0, stdout="29.6.1\n")})
    r = check_docker(runner=runner)
    assert r.status == STATUS_OK
    assert "29.6.1" in r.message


def test_check_docker_version_too_low() -> None:
    runner = _runner_from_map({("docker", "version"): _proc(0, stdout="28.9.9\n")})
    r = check_docker(runner=runner)
    assert r.status == STATUS_FAIL
    assert "29.0.0" in r.message


def test_check_docker_unavailable() -> None:
    """WBS-26 验收：Docker 未安装时 doctor 能明确指出。"""
    r = check_docker(runner=_failing_runner)
    assert r.status == STATUS_FAIL
    assert "Docker 不可用" in r.message
    assert r.suggestion is not None


def test_check_docker_daemon_down() -> None:
    runner = _runner_from_map(
        {("docker", "version"): _proc(1, stderr="Cannot connect to the Docker daemon")}
    )
    r = check_docker(runner=runner)
    assert r.status == STATUS_FAIL


def test_check_docker_permission_denied_suggests_newgrp() -> None:
    """BUG-230：docker.sock 权限不足时 doctor 给出 newgrp + 重启 manager/daemon 指引。"""
    runner = _runner_from_map(
        {
            ("docker", "version"): _proc(
                1,
                stderr=(
                    "permission denied while trying to connect to the Docker daemon "
                    "socket at unix:///var/run/docker.sock"
                ),
            )
        }
    )
    r = check_docker(runner=runner)
    assert r.status == STATUS_FAIL
    assert "权限不足" in r.message
    assert r.suggestion is not None
    assert "newgrp" in r.suggestion
    assert "manager" in r.suggestion


# ---- WBS-26.04 Docker Compose ---------------------------------------------


def test_check_docker_compose_v2_ok() -> None:
    runner = _runner_from_map({("docker", "compose", "version"): _proc(0, stdout="v5.2.0\n")})
    r = check_docker_compose(runner=runner)
    assert r.status == STATUS_OK
    assert "5.2.0" in r.message


def test_check_docker_compose_supported_v2_warns_without_failing() -> None:
    runner = _runner_from_map({("docker", "compose", "version"): _proc(0, stdout="v2.40.3\n")})
    r = check_docker_compose(runner=runner)
    assert r.status == STATUS_WARN
    assert "推荐" in r.message
    assert "5.2.0" in (r.suggestion or "")


def test_check_docker_compose_version_too_low() -> None:
    runner = _runner_from_map({("docker", "compose", "version"): _proc(0, stdout="2.39.9\n")})
    r = check_docker_compose(runner=runner)
    assert r.status == STATUS_FAIL
    assert "2.40.2" in r.message


def test_check_docker_compose_unavailable() -> None:
    r = check_docker_compose(runner=_failing_runner)
    assert r.status == STATUS_FAIL
    assert "Compose" in r.message


def test_check_docker_compose_v1_fallback_fails() -> None:
    runner = _runner_from_map(
        {
            ("docker", "compose", "version"): _proc(1, stderr="no such command"),
            ("docker-compose", "version"): _proc(0, stdout="1.29.2\n"),
        }
    )
    r = check_docker_compose(runner=runner)
    assert r.status == STATUS_FAIL
    assert "v1" in r.message


# ---- Caddy / Python 包版本 --------------------------------------------------


def test_check_caddy_skipped_for_builtin(env) -> None:
    _ws, config, _reg = env
    config.staticGateway = "builtin"
    r = check_caddy(config, runner=_failing_runner)
    assert r.status == STATUS_SKIP


def test_check_caddy_required_and_ok(env, monkeypatch) -> None:
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: "/usr/bin/caddy")
    runner = _runner_from_map(
        {("caddy", "version"): _proc(0, stdout=f"v{RECOMMENDED_CADDY_VERSION}\n")}
    )
    r = check_caddy(config, runner=runner)
    assert r.status == STATUS_OK
    assert RECOMMENDED_CADDY_VERSION in r.message


def test_check_caddy_old_compatible_version_warns(env, monkeypatch) -> None:
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: "/usr/bin/caddy")
    runner = _runner_from_map({("caddy", "version"): _proc(0, stdout="v2.10.0\n")})
    r = check_caddy(config, runner=runner)
    assert r.status == STATUS_WARN
    assert "建议安全版本" in r.message
    assert RECOMMENDED_CADDY_VERSION in r.message


def test_check_caddy_running_binary_mismatch_warns(env, monkeypatch) -> None:
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    monkeypatch.setattr(
        "local_webpage_access.doctor.shutil.which", lambda _: "/usr/local/bin/caddy"
    )
    monkeypatch.setattr("local_webpage_access.doctor._pid_alive_local", lambda _pid: True)
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda _pid: f"/opt/old-caddy/caddy run --config {_ws.static_gateway}/Caddyfile",
    )
    pid_path = _ws.root / "run" / "caddy.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("4242\n", encoding="utf-8")
    runner = _runner_from_map(
        {
            ("caddy", "version"): _proc(0, stdout=f"v{RECOMMENDED_CADDY_VERSION}\n"),
            ("/opt/old-caddy/caddy", "version"): _proc(0, stdout="v2.10.0\n"),
        }
    )
    r = check_caddy(config, runner=runner, workspace_root=_ws.root)
    assert r.status == STATUS_WARN
    assert "实际运行二进制与 PATH 不一致" in r.message
    assert "实际运行 Caddy v2.10.0 低于建议安全版本" in r.message


def test_check_caddy_running_matches_path_ok(env, monkeypatch, tmp_path) -> None:
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    bin_path = tmp_path / "caddy"
    bin_path.write_bytes(b"fake-caddy-binary")
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: str(bin_path))
    monkeypatch.setattr("local_webpage_access.doctor._pid_alive_local", lambda _pid: True)
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda _pid: f"{bin_path} run --config {_ws.static_gateway}/Caddyfile",
    )
    pid_path = _ws.root / "run" / "caddy.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("4242\n", encoding="utf-8")
    metadata = snapshot_caddy_runtime(str(bin_path))
    assert metadata is not None
    save_caddy_runtime(_ws.root, metadata)
    runner = _runner_from_map(
        {("caddy", "version"): _proc(0, stdout=f"v{RECOMMENDED_CADDY_VERSION}\n")}
    )
    r = check_caddy(config, runner=runner, workspace_root=_ws.root)
    assert r.status == STATUS_OK


def test_check_caddy_running_same_path_without_metadata_warns(
    env, monkeypatch, tmp_path
) -> None:
    """BUG-1595/1599：同路径无法确认运行版本时不得误报 OK。"""
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    bin_path = tmp_path / "caddy"
    bin_path.write_bytes(b"fake-caddy-binary")
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: str(bin_path))
    monkeypatch.setattr("local_webpage_access.doctor._pid_alive_local", lambda _pid: True)
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda _pid: f"{bin_path} run --config {_ws.static_gateway}/Caddyfile",
    )
    pid_path = _ws.root / "run" / "caddy.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("4242\n", encoding="utf-8")
    runner = _runner_from_map(
        {("caddy", "version"): _proc(0, stdout=f"v{RECOMMENDED_CADDY_VERSION}\n")}
    )
    r = check_caddy(config, runner=runner, workspace_root=_ws.root)
    assert r.status == STATUS_WARN
    assert "缺少运行中 Caddy" in r.message


def test_check_caddy_running_same_path_binary_replaced_warns(
    env, monkeypatch, tmp_path
) -> None:
    """BUG-1595/1599：同路径原地覆盖升级后，运行中旧进程不能复用磁盘新版本 OK。"""
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    bin_path = tmp_path / "caddy"
    bin_path.write_bytes(b"old-bin-content")
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: str(bin_path))
    monkeypatch.setattr("local_webpage_access.doctor._pid_alive_local", lambda _pid: True)
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda _pid: f"{bin_path} run --config {_ws.static_gateway}/Caddyfile",
    )
    pid_path = _ws.root / "run" / "caddy.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("4242\n", encoding="utf-8")
    metadata = snapshot_caddy_runtime(str(bin_path))
    assert metadata is not None
    save_caddy_runtime(_ws.root, metadata)
    # 模拟原地覆盖：inode 可能不变，但内容大小/修改时间变化。
    bin_path.write_bytes(b"new-bin-content-longer")
    runner = _runner_from_map(
        {("caddy", "version"): _proc(0, stdout=f"v{RECOMMENDED_CADDY_VERSION}\n")}
    )
    r = check_caddy(config, runner=runner, workspace_root=_ws.root)
    assert r.status == STATUS_WARN
    assert "磁盘 Caddy 二进制已在进程启动后变化" in r.message


def test_check_caddy_deleted_running_binary_warns(env, monkeypatch) -> None:
    """BUG-1599：Linux /proc/pid/exe 返回 (deleted) 时不得崩溃或误报 OK。"""
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    monkeypatch.setattr(
        "local_webpage_access.doctor.shutil.which", lambda _: "/usr/local/bin/caddy"
    )
    monkeypatch.setattr(
        "local_webpage_access.doctor._running_caddy_binary",
        lambda _root: (4242, "/usr/local/bin/caddy (deleted)"),
    )
    runner = _runner_from_map(
        {("caddy", "version"): _proc(0, stdout=f"v{RECOMMENDED_CADDY_VERSION}\n")}
    )
    r = check_caddy(config, runner=runner, workspace_root=_ws.root)
    assert r.status == STATUS_WARN
    assert "已被删除或替换" in r.message


def test_check_caddy_probe_oserror_warns_instead_of_crash(env, monkeypatch) -> None:
    """BUG-1599：自定义 runner 抛 FileNotFoundError 时必须转为 WARN。"""
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    monkeypatch.setattr(
        "local_webpage_access.doctor.shutil.which", lambda _: "/usr/local/bin/caddy"
    )
    monkeypatch.setattr(
        "local_webpage_access.doctor._running_caddy_binary",
        lambda _root: (4242, "/opt/removed/caddy"),
    )

    def runner(cmd, **_kwargs):
        if cmd == ["caddy", "version"]:
            return _proc(0, stdout=f"v{RECOMMENDED_CADDY_VERSION}\n")
        raise FileNotFoundError("removed caddy binary")

    r = check_caddy(config, runner=runner, workspace_root=_ws.root)
    assert r.status == STATUS_WARN
    assert "无法读取实际运行 Caddy" in r.message


def test_check_caddy_missing_warns_and_falls_back(env, monkeypatch) -> None:
    """Default + 关闭内部 HTTPS 且缺 caddy 时允许受限 builtin 预览，doctor 告警。"""
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    config.gatewayTls = "off"
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: None)

    r = check_caddy(config, runner=_failing_runner)

    assert r.status == STATUS_WARN
    assert "builtin" in r.message


def test_check_caddy_missing_blocks_new_model_internal_tls(env, monkeypatch) -> None:
    """新模型内部 HTTPS 缺 Caddy：与启动判定一致报告 FAIL，不再声称降级 builtin。"""
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    config.gatewayTls = "internal"
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: None)

    r = check_caddy(config, runner=_failing_runner)

    assert r.status == STATUS_FAIL
    assert "内部 HTTPS" in r.message


def test_check_caddy_version_too_low(env, monkeypatch) -> None:
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: "/usr/bin/caddy")
    runner = _runner_from_map({("caddy", "version"): _proc(0, stdout="v2.9.9\n")})
    r = check_caddy(config, runner=runner)
    assert r.status == STATUS_FAIL


# ---- BUG-860 / BUG-877：宿主 Node 前端工具链预检 -----------------------------


def test_check_node_toolchain_missing_node_warns(monkeypatch) -> None:
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: None)

    r = check_node_toolchain(runner=_failing_runner)

    assert r.status == STATUS_WARN
    assert "node" in r.message
    assert "frontend-static" in (r.detail or "")


def test_check_node_toolchain_ok_with_corepack(monkeypatch) -> None:
    monkeypatch.setattr(
        "local_webpage_access.doctor.shutil.which",
        lambda name: f"/usr/bin/{name}" if name in ("node", "corepack", "pnpm") else None,
    )
    runner = _runner_from_map(
        {
            ("node", "--version"): _proc(0, stdout="v22.11.0\n"),
            ("pnpm", "--version"): _proc(0, stdout="9.15.0\n"),
        }
    )

    r = check_node_toolchain(runner=runner)

    assert r.status == STATUS_OK
    assert "node v22.11.0" in r.message
    assert "pnpm 9.15.0" in r.message
    assert "corepack 可用" in r.message


def test_check_node_toolchain_no_corepack_warns_not_fails(monkeypatch) -> None:
    """corepack 缺失（Ubuntu apt node 常见）：WARN 且如实提示宿主前端构建将失败。"""
    monkeypatch.setattr(
        "local_webpage_access.doctor.shutil.which",
        lambda name: f"/usr/bin/{name}" if name == "node" else None,
    )
    runner = _runner_from_map({("node", "--version"): _proc(0, stdout="v20.18.0\n")})

    r = check_node_toolchain(runner=runner)

    assert r.status == STATUS_WARN
    assert "corepack" in r.message
    assert "宿主前端构建将失败" in r.message


def test_check_python_packages_ok() -> None:
    from importlib.metadata import version as pkg_version

    from local_webpage_access.version_requirements import (
        MIN_FASTAPI_VERSION,
        MIN_UVICORN_VERSION,
        version_ge,
    )

    if not version_ge(pkg_version("fastapi"), MIN_FASTAPI_VERSION):
        pytest.skip("fastapi 版本低于项目最低要求")
    if not version_ge(pkg_version("uvicorn"), MIN_UVICORN_VERSION):
        pytest.skip("uvicorn 版本低于项目最低要求")
    r = check_python_packages()
    assert r.status == STATUS_OK


# ---- WBS-26.05 端口池 -----------------------------------------------------


def test_check_port_pool_all_free() -> None:
    from local_webpage_access.config import Config

    cfg = Config()  # 默认配置
    r = check_port_pool(cfg, port_in_use=_all_ports_free)
    assert r.status == STATUS_OK


def test_check_port_pool_conflict() -> None:
    """WBS-26 验收：端口冲突时 doctor 能定位。"""
    from local_webpage_access.config import Config

    cfg = Config()
    r = check_port_pool(cfg, port_in_use=_port_busy)
    assert r.status == STATUS_FAIL
    assert "占用" in r.message
    assert r.suggestion is not None


def test_check_port_pool_ignores_allocated_instance_ports() -> None:
    """BUG-039：当前工作区实例已登记端口不应被 doctor 判为冲突。"""
    from local_webpage_access.config import Config, PortPool

    cfg = Config(portPool=PortPool(start=21000, end=21010))

    def busy_allocated_only(port: int) -> bool:
        return port == 21000

    r = check_port_pool(cfg, port_in_use=busy_allocated_only, allocated_ports={21000})
    assert r.status == STATUS_OK


def test_check_port_pool_excludes_manager_port_when_busy() -> None:
    """建议 H：managerPort 由 lwa 自用，被占用不应判为端口池冲突。"""
    from local_webpage_access.config import Config, PortPool

    cfg = Config(managerPort=22000, portPool=PortPool(start=21000, end=21010))

    def manager_busy(port: int) -> bool:
        return port == 22000

    r = check_port_pool(cfg, port_in_use=manager_busy, allocated_ports={22000})
    assert r.status == STATUS_OK  # managerPort 是自用端口，排除


def test_check_port_pool_excludes_static_gateway_port_when_busy() -> None:
    """建议 H：staticGatewayPort（别名入口）由 caddy 自用，不判为冲突。"""
    from local_webpage_access.config import Config, PortPool

    cfg = Config(staticGatewayPort=8090, portPool=PortPool(start=21000, end=21010))

    def entry_busy(port: int) -> bool:
        return port == 8090

    r = check_port_pool(cfg, port_in_use=entry_busy)
    assert r.status == STATUS_OK


def test_check_port_pool_flags_external_squatter_in_pool() -> None:
    """建议 H：端口池范围内的外部占用仍应判 FAIL。"""
    from local_webpage_access.config import Config, PortPool

    cfg = Config(portPool=PortPool(start=21000, end=21010))

    def external_busy(port: int) -> bool:
        return port == 21005  # 非自用、非已分配

    r = check_port_pool(cfg, port_in_use=external_busy)
    assert r.status == STATUS_FAIL
    assert "21005" in (r.detail or "")


def test_check_port_pool_custom_config() -> None:
    from local_webpage_access.config import Config

    cfg = Config()
    cfg.portPool.start = 21000
    cfg.portPool.end = 21010
    r = check_port_pool(cfg, port_in_use=_all_ports_free)
    assert r.status == STATUS_OK
    assert "21000" in r.message


def test_default_port_in_use_detects_wildcard_listener() -> None:
    """BUG-029 回归：_default_port_in_use 不得用 SO_REUSEADDR。

    此前 _default_port_in_use 自行 setsockopt(SO_REUSEADDR)，在 Windows 上会
    把已监听端口判为空闲（BUG-002 的回归）。修复后应委托给 is_port_in_use，
    对 0.0.0.0 监听的端口如实返回 True。
    """
    import socket

    from local_webpage_access.doctor import _default_port_in_use

    s = socket.socket()
    s.bind(("0.0.0.0", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        assert _default_port_in_use(port) is True
    finally:
        s.close()


# ---- WBS-26.06 SQLite registry --------------------------------------------


def test_check_registry_ok(env) -> None:
    ws, _config, _reg = env
    # 关闭后再检查（doctor 自行打开）
    r = check_registry(ws)
    assert r.status == STATUS_OK
    assert "schema" in r.message


def test_check_registry_missing_db(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    r = check_registry(ws)
    assert r.status == STATUS_FAIL
    assert "不存在" in r.message


# ---- WBS-26.07 静态网关 ----------------------------------------------------


def test_check_static_gateway_ok(env) -> None:
    ws, _config, _reg = env
    r = check_static_gateway(ws)
    assert r.status == STATUS_OK


def test_check_static_gateway_missing(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    # 不创建目录
    r = check_static_gateway(ws)
    assert r.status == STATUS_WARN


def test_check_caddy_log_redaction_warns_on_legacy_site_and_passes_after_fix(
    tmp_path: Path,
) -> None:
    from local_webpage_access.caddy_logging import (
        redact_legacy_format_json,
        render_global_log_options,
    )
    from local_webpage_access.config import Config

    ws = Workspace(tmp_path / "ws")
    (ws.static_gateway / "sites").mkdir(parents=True, exist_ok=True)
    config = Config()
    main = ws.static_gateway / "Caddyfile"
    main.write_text(
        "{\n" + render_global_log_options() + "\n}\n",
        encoding="utf-8",
    )
    site = ws.static_sites / "demo.conf"
    legacy = (
        ":18001 {\n\troot * `/tmp/public`\n\tfile_server\n"
        "\tlog {\n\t\tformat json\n\t}\n}\n"
    )
    site.write_text(legacy, encoding="utf-8")

    warned = check_caddy_log_redaction(ws, config)
    assert warned.status == STATUS_WARN
    assert "demo.conf" in (warned.detail or "")

    site.write_text(redact_legacy_format_json(legacy), encoding="utf-8")
    fixed = check_caddy_log_redaction(ws, config)
    assert fixed.status == STATUS_OK

    main.write_text("{\n\tadmin off\n}\n", encoding="utf-8")
    missing = check_caddy_log_redaction(ws, config)
    assert missing.status == STATUS_WARN
    assert "log default" in (missing.detail or "")


def test_check_caddy_log_redaction_ignores_unloaded_sites_in_visibility_model(
    tmp_path: Path,
) -> None:
    """BUG-1604：可见范围新模型下未加载的残留 sites/*.conf 不应引发长期告警。"""
    from local_webpage_access.caddy_logging import render_global_log_options
    from local_webpage_access.config import Config

    ws = Workspace(tmp_path / "ws")
    (ws.static_gateway / "sites").mkdir(parents=True, exist_ok=True)
    config = Config.model_validate({"staticGateway": "caddy", "visibility": {}})
    main = ws.static_gateway / "Caddyfile"
    main.write_text(
        "{\n" + render_global_log_options() + "\n}\n",
        encoding="utf-8",
    )
    legacy_site = ws.static_sites / "legacy.conf"
    legacy_site.write_text(
        ":18001 {\n\troot * `/tmp/public`\n\tfile_server\n\tlog {\n\t\tformat json\n\t}\n}\n",
        encoding="utf-8",
    )

    # 主 Caddyfile 无 import：未加载的旧片段不误报 WARN。
    res = check_caddy_log_redaction(ws, config)
    assert res.status == STATUS_OK

    # 若主 Caddyfile 显式 import 片段：仍必须检出未脱敏配置。
    main.write_text(
        "{\n" + render_global_log_options() + "\n}\nimport sites/*.conf\n",
        encoding="utf-8",
    )
    imported = check_caddy_log_redaction(ws, config)
    assert imported.status == STATUS_WARN
    assert "legacy.conf" in (imported.detail or "")


# ---- WBS-26.08 磁盘空间 ----------------------------------------------------


def test_check_disk_space_ok(env) -> None:
    ws, _config, _reg = env
    r = check_disk_space(ws)
    assert r.status in (STATUS_OK, STATUS_WARN)
    assert "GB" in r.message


def test_check_disk_space_high_threshold_triggers_fail(env) -> None:
    ws, _config, _reg = env
    r = check_disk_space(ws, min_gb=1e9)  # 不可能满足
    assert r.status == STATUS_FAIL
    assert r.suggestion is not None


# ---- WBS-26.09 内存 --------------------------------------------------------


def test_check_memory_returns_result() -> None:
    r = check_memory()
    # 在 CI 上可能 SKIP（无 psutil 且非 Linux），但不应抛异常
    assert r.status in (STATUS_OK, STATUS_WARN, STATUS_FAIL, STATUS_SKIP)


# ---- WBS-26.10/11 单实例诊断 -----------------------------------------------


def test_diagnose_instance_unknown_id(env) -> None:
    ws, _config, reg = env
    results = diagnose_instance(ws, reg, "does-not-exist")
    assert results
    assert any(r.status == STATUS_FAIL for r in results)


def test_diagnose_instance_invalid_id(env) -> None:
    ws, _config, reg = env
    results = diagnose_instance(ws, reg, "../etc/passwd")
    assert results
    assert all(r.status == STATUS_FAIL for r in results)


def _import_static(env):
    """导入一个可识别的静态 zip，返回 instance_id。"""
    import zipfile

    from local_webpage_access.importer import Importer

    ws, config, reg = env
    zip_path = ws.inbox / "demo.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("index.html", "<h1>hello</h1>")
    importer = Importer(ws, config, reg)
    result = importer.import_zip(str(zip_path))
    return result.instance_id


def test_diagnose_instance_known(env) -> None:
    ws, _config, reg = env
    instance_id = _import_static(env)
    results = diagnose_instance(ws, reg, instance_id)
    statuses = [r.status for r in results]
    # manifest 与文件应 ok；logs 可能 warn（未启动）
    assert STATUS_OK in statuses
    # 不应有 fail
    assert STATUS_FAIL not in statuses


def test_diagnose_instance_failed_status(env) -> None:
    """WBS-26 验收：实例失败时 doctor 能列出最近错误与建议。"""
    from tests.scripts._helpers import make_static_manifest

    ws, _config, reg = env
    reg.upsert_from_manifest(make_static_manifest("broken"))
    reg.update_status("broken", "failed", last_error="健康检查连续失败")
    results = diagnose_instance(ws, reg, "broken")
    status_check = [r for r in results if r.name.endswith(":status")]
    assert status_check
    assert status_check[0].status == STATUS_FAIL
    assert status_check[0].detail == "健康检查连续失败"
    assert status_check[0].suggestion is not None


# ---- run_doctor 聚合 -------------------------------------------------------


def test_run_doctor_full_report(env) -> None:
    ws, config, _reg = env
    report = run_doctor(
        ws,
        config,
        runner=_runner_from_map(
            {
                ("docker", "version"): _proc(0, stdout="29.6.1\n"),
                ("docker", "compose", "version"): _proc(0, stdout="5.2.1\n"),
            }
        ),
        port_in_use=_all_ports_free,
    )
    assert len(report.checks) >= 10
    # Python + registry + static_gateway + disk 应 ok
    names = [c.name for c in report.checks]
    assert "python_version" in names
    assert "python_packages" in names
    assert "docker" in names
    assert "docker_compose" in names
    assert "caddy" in names
    assert "port_pool" in names
    assert "registry" in names
    assert "disk_space" in names
    assert "workspace_path_consistency" in names


def test_run_doctor_with_instance(env) -> None:
    ws, config, _reg = env
    instance_id = _import_static(env)
    report = run_doctor(
        ws,
        config,
        instance_id=instance_id,
        runner=_failing_runner,
        port_in_use=_all_ports_free,
    )
    assert report.instance_id == instance_id
    assert len(report.instance_checks) > 0


def test_run_doctor_overall_fail(env) -> None:
    ws, config, _reg = env
    report = run_doctor(ws, config, runner=_failing_runner, port_in_use=_all_ports_free)
    # Docker / Compose 失败 → overall 应 fail
    assert report.has_failures
    assert report.overall == STATUS_FAIL
    assert len(report.failures()) >= 2


def test_format_report_renders(env) -> None:
    ws, config, _reg = env
    report = run_doctor(ws, config, runner=_failing_runner, port_in_use=_all_ports_free)
    text = format_report(report)
    assert "环境检查" in text
    assert "总体" in text
    assert "FAIL" in text or "WARN" in text or "OK" in text


def test_check_result_to_dict_and_passed() -> None:
    r = CheckResult("x", STATUS_OK, "ok", detail="d", suggestion="s")
    d = r.to_dict()
    assert d == {"name": "x", "status": "ok", "message": "ok", "detail": "d", "suggestion": "s"}
    assert r.passed
    fail = CheckResult("x", STATUS_FAIL, "boom")
    assert not fail.passed


# ---- CLI 端到端 ------------------------------------------------------------


def test_cli_doctor_command(env, monkeypatch) -> None:
    """`lwa doctor` 应可执行并返回 0（环境基本健康时）。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws, _config, _reg = env
    monkeypatch.chdir(ws.root)

    runner = CliRunner()
    result = runner.invoke(app, ["doctor"])
    # Docker 可能不可用 → 可能 exit 1，但不应崩溃
    assert result.exit_code in (0, 1)
    assert "环境检查" in result.output or "总体" in result.output


def test_cli_doctor_json_output(env, monkeypatch) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws, _config, _reg = env
    monkeypatch.chdir(ws.root)

    runner = CliRunner()
    result = runner.invoke(app, ["doctor", "--json"])
    import json

    # BUG-241 / IMP-036：--json 纯 stdout；stderr 可能有日志，勿用 result.output
    data = json.loads(result.stdout)
    assert "overall" in data
    assert "checks" in data
    assert isinstance(data["checks"], list)
    assert len(data["checks"]) >= 8
    assert "platformSupport" in data
    for key in (
        "platform",
        "distroId",
        "architecture",
        "supported",
        "reasons",
        "action",
    ):
        assert key in data["platformSupport"]


def test_cli_doctor_full_json_stdout_is_pure_json(env, monkeypatch) -> None:
    """BUG-241：--json --profile full 不得混入 Full Profile 人类文本。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws, _config, _reg = env
    monkeypatch.chdir(ws.root)
    result = CliRunner().invoke(app, ["doctor", "--json", "--profile", "full"])
    import json

    data = json.loads(result.stdout)
    assert "checks" in data
    assert "capabilities" in data
    assert "[Full Profile]" not in result.stdout


def test_cli_doctor_json_valid_when_caddy_hidden(env, monkeypatch) -> None:
    """BUG-075：caddy 缺失时 check_caddy_health 不得 log.warning 污染 --json 输出。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws, _config, _reg = env
    # 默认配置即 staticGateway=caddy；隐藏 caddy 使 check_caddy_health 走"降级 builtin"WARN
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda name: None)
    monkeypatch.chdir(ws.root)

    runner = CliRunner()
    result = runner.invoke(app, ["doctor", "--json"])
    import json

    # BUG-241 / IMP-036：--json 纯 stdout；bootstrap/日志走 stderr，勿用 result.output
    # （否则进程首个 CLI 用例的「文件日志」INFO 会混入导致 JSONDecodeError）。
    data = json.loads(result.stdout)  # 不应 JSONDecodeError（无 warning 污染 stdout）
    assert "checks" in data
    names = {c["name"]: c["status"] for c in data["checks"]}
    assert names.get("caddy_health") in {"warn", "fail"}


# ---- IMP-020：Caddy 健康探针 -------------------------------------------------


def _patch_static_gateway(monkeypatch, ws, *, backend="caddy", admin_alive=True, health=None):
    """把 doctor 内 lazy import 的 StaticGateway 换成可控替身，返回共享状态。

    同时把 ``doctor.shutil.which`` 桩为 caddy 存在，使 ok/fail/validate/stale
    用例确定性地越过 check_caddy_health 的 caddy-缺失 WARN 分支（不依赖机器是否
    装了 caddy）。``health`` 为 ``port -> bool``，控制 IMP-020 站点/入口探测结果。
    """
    state = {"backend": backend, "admin_alive": admin_alive, "health": health}

    class _Fake:
        def __init__(self, w, c):
            self._ws = w

        def detect_backend(self):
            return state["backend"]

        def _admin_alive(self, **kw):
            return state["admin_alive"]

        def health_check(self, port, *, timeout=1.0, path="/", **kw):
            fn = state["health"]
            return bool(fn(port, path)) if fn else True

        def main_config_path(self):
            return ws.static_gateway / "Caddyfile"

        def caddy_pid_path(self):
            return ws.run / "caddy.pid"

    monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _Fake)
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda name: "/usr/bin/caddy")
    return state


def test_check_caddy_health_skip_for_builtin(env, monkeypatch) -> None:
    ws, config, _reg = env
    config.staticGateway = "builtin"
    r = check_caddy_health(ws, config, runner=_failing_runner)
    assert r.status == STATUS_SKIP


def test_check_caddy_health_warns_when_caddy_missing(env, monkeypatch) -> None:
    """Default 关闭内部 HTTPS 且 PATH 无 caddy → 允许受限预览 WARN，不污染 stdout。"""
    ws, config, _reg = env
    config.staticGateway = "caddy"
    config.gatewayTls = "off"
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda name: None)
    r = check_caddy_health(ws, config, runner=_failing_runner)
    assert r.status == STATUS_WARN
    assert "builtin" in r.message


def test_check_caddy_health_blocks_new_model_internal_tls_without_caddy(env, monkeypatch) -> None:
    ws, config, _reg = env
    config.staticGateway = "caddy"
    config.gatewayTls = "internal"
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda name: None)
    r = check_caddy_health(ws, config, runner=_failing_runner)
    assert r.status == STATUS_FAIL
    assert "内部 HTTPS" in r.message


def test_check_caddy_health_ok_when_admin_up_and_validate_passes(env, monkeypatch) -> None:
    ws, config, _reg = env
    config.staticGateway = "caddy"
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=True)
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    runner = _runner_from_map({("caddy", "validate"): _proc(0, stdout="valid")})
    r = check_caddy_health(ws, config, runner=runner)
    assert r.status == STATUS_OK


def test_check_caddy_health_fail_when_admin_down(env, monkeypatch) -> None:
    """admin :2019 不可达 → FAIL，suggestion 提示 lwa gateway on。"""
    ws, config, _reg = env
    config.staticGateway = "caddy"
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=False)
    runner = _runner_from_map({("caddy", "validate"): _proc(0)})
    r = check_caddy_health(ws, config, runner=runner)
    assert r.status == STATUS_FAIL
    assert "gateway on" in (r.suggestion or "")


def test_check_caddy_health_fail_when_validate_fails(env, monkeypatch) -> None:
    """主 Caddyfile validate 失败 → FAIL，提示悬空 import（BUG-069）。"""
    ws, config, _reg = env
    config.staticGateway = "caddy"
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=True)
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text("bad config")
    runner = _runner_from_map(
        {("caddy", "validate"): _proc(1, stderr="Caddyfile:3 invalid directive")}
    )
    r = check_caddy_health(ws, config, runner=runner)
    assert r.status == STATUS_FAIL
    assert "validate" in r.message


def test_check_caddy_health_warn_on_stale_pid(env, monkeypatch) -> None:
    """admin 在线、validate 通过，但 caddy.pid 指向已死进程 → WARN（BUG-070）。"""
    ws, config, _reg = env
    config.staticGateway = "caddy"
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=True)
    runner = _runner_from_map({("caddy", "validate"): _proc(0)})
    pid_path = ws.run / "caddy.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("999999999")  # 几乎不可能存活的 pid
    r = check_caddy_health(ws, config, runner=runner)
    assert r.status == STATUS_WARN


# ---- IMP-020：master 在线时的站点/入口可达性探测 -----------------------------


def _seed_static_for_doctor(ws, reg, iid, *, host_port, alias=None, lan_url=None, route_url=None):
    """落一个 enabled 静态实例到 registry，供 check_caddy_health 站点探测。"""
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        Kind,
        NetworkConfig,
        ResourceProfile,
        Runtime,
        ServingMode,
        StaticConfig,
        Status,
    )

    ws.ensure_app_dirs(iid)
    static = StaticConfig(hostPort=host_port, enabled=True)
    if alias:
        static.routeMode = "name"
        static.routeHost = alias
    network = NetworkConfig(hostPort=host_port)
    if alias:
        network.routeMode = "name"
        network.routeHost = alias
    if lan_url:
        network.lanUrl = lan_url
    if route_url:
        network.routeUrl = route_url
    m = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        desiredState=DesiredState.RUNNING,
        status=Status.RUNNING,
        static=static,
        network=network,
    )
    m.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(m)
    reg.set_static_enabled(iid, True)


def test_check_caddy_health_warns_on_unreachable_site(env, monkeypatch) -> None:
    """IMP-020：master 在线但 enabled 站点 hostPort 不可达 → WARN。"""
    ws, config, reg = env
    config.staticGateway = "caddy"
    _seed_static_for_doctor(ws, reg, "demo", host_port=21100)
    _patch_static_gateway(
        monkeypatch, ws, backend="caddy", admin_alive=True, health=lambda p, path: False
    )
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    runner = _runner_from_map({("caddy", "validate"): _proc(0, stdout="valid")})
    r = check_caddy_health(ws, config, runner=runner, registry=reg)
    assert r.status == STATUS_WARN
    assert "21100" in r.message


def test_check_caddy_health_warns_on_unreachable_alias_entry(env, monkeypatch) -> None:
    """IMP-020：有别名但 :staticGatewayPort 入口不可达 → WARN。"""
    ws, config, reg = env
    config.staticGateway = "caddy"
    _seed_static_for_doctor(ws, reg, "demo", host_port=21100, alias="myapp")
    # 站点 hostPort 可达，但别名入口端口不可达（任何路径都不通）
    entry_port = int(config.gatewayTlsPort if config.gatewayTls == "internal" else config.staticGatewayPort)

    def _health(port, path="/"):
        return port != entry_port

    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=True, health=_health)
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    runner = _runner_from_map({("caddy", "validate"): _proc(0, stdout="valid")})
    r = check_caddy_health(ws, config, runner=runner, registry=reg)
    assert r.status == STATUS_WARN
    assert str(entry_port) in r.message


def test_check_caddy_health_entry_probe_uses_alias_path(env, monkeypatch) -> None:
    """BUG-080 / S2-05：入口探测打 /<alias>/（根路径无路由会 404 误报）。

    S2-05 起别名检查复用 verify_alias_live（抓取入口 HTML 并探测引用资源），
    不再用 health_check 只探「/alias/ 可达」；此处 mock verify_alias_live。
    """
    from local_webpage_access import path_alias

    ws, config, reg = env
    config.staticGateway = "caddy"
    _seed_static_for_doctor(ws, reg, "demo", host_port=21100, alias="myapp")
    seen: list[str] = []

    def _verify(config_, alias, **kwargs):
        seen.append(alias)
        return path_alias.AliasLiveVerifyResult()

    monkeypatch.setattr(path_alias, "verify_alias_live", _verify)
    # 站点 hostPort 探测与 admin 存活仍走 StaticGateway 替身（与别名检查无关）。
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=True)
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    runner = _runner_from_map({("caddy", "validate"): _proc(0, stdout="valid")})
    r = check_caddy_health(ws, config, runner=runner, registry=reg)
    assert r.status == STATUS_OK  # 不因根路径 404 误报
    assert "myapp" in seen


def test_check_caddy_health_alias_live_verify_failure_warns(env, monkeypatch) -> None:
    """S2-05 / #52：verify_alias_live 失败（content 级）→ WARN，文案含失败原因。"""
    from local_webpage_access import path_alias
    from local_webpage_access.errors import RecognitionError

    ws, config, reg = env
    config.staticGateway = "caddy"
    _seed_static_for_doctor(ws, reg, "demo", host_port=21100, alias="myapp")

    def _fail(config_, alias, **kwargs):
        raise RecognitionError("别名资源 /myapp/a.js 返回了 HTML", kind="content")

    monkeypatch.setattr(path_alias, "verify_alias_live", _fail)
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=True)
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    runner = _runner_from_map({("caddy", "validate"): _proc(0, stdout="valid")})
    r = check_caddy_health(ws, config, runner=runner, registry=reg)
    assert r.status == STATUS_WARN
    assert "myapp" in r.message
    assert "content" in r.message


def test_check_caddy_health_ok_when_all_sites_reachable(env, monkeypatch) -> None:
    """IMP-020：master 在线 + 站点/入口均可达 → OK。"""
    ws, config, reg = env
    config.staticGateway = "caddy"
    _seed_static_for_doctor(ws, reg, "demo", host_port=21100)
    _patch_static_gateway(
        monkeypatch, ws, backend="caddy", admin_alive=True, health=lambda p, path: True
    )
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    runner = _runner_from_map({("caddy", "validate"): _proc(0, stdout="valid")})
    r = check_caddy_health(ws, config, runner=runner, registry=reg)
    assert r.status == STATUS_OK


def test_check_caddy_health_skips_disabled_static_alias(env, monkeypatch) -> None:
    """停服/禁用静态站点保留别名记录但网关路由已移除，不应被别名活验证误报。"""
    from local_webpage_access import path_alias

    ws, config, reg = env
    config.staticGateway = "caddy"
    _seed_static_for_doctor(ws, reg, "demo", host_port=21100, alias="myapp")
    reg.set_static_enabled("demo", False)
    called: list[str] = []

    def _verify(config_, alias, **kwargs):
        called.append(alias)
        return path_alias.AliasLiveVerifyResult()

    monkeypatch.setattr(path_alias, "verify_alias_live", _verify)
    _patch_static_gateway(
        monkeypatch, ws, backend="caddy", admin_alive=True, health=lambda *a, **k: True
    )
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    runner = _runner_from_map({("caddy", "validate"): _proc(0, stdout="valid")})
    r = check_caddy_health(ws, config, runner=runner, registry=reg)
    assert r.status == STATUS_OK, r.message
    assert called == []


# ---- 建议项 F：lan_url_stale / backend_handoff / port_contention -----------


def test_check_lan_url_stale_warns_on_drift(env, monkeypatch) -> None:
    """lanUrl host 与当前 LAN IP 不一致 → WARN。"""
    ws, config, reg = env
    _seed_static_for_doctor(ws, reg, "demo", host_port=18000, lan_url="http://10.0.0.99:18000")
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    r = check_lan_url_stale(ws, config, reg)
    assert r.status == STATUS_WARN
    assert "refresh" in (r.suggestion or "")
    assert "demo" in (r.detail or "")


def test_check_lan_url_stale_ok_when_current(env, monkeypatch) -> None:
    """lanUrl host 与当前 LAN IP 一致 → OK。"""
    ws, config, reg = env
    _seed_static_for_doctor(ws, reg, "demo", host_port=18000, lan_url="http://192.168.1.50:18000")
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: None
    )
    r = check_lan_url_stale(ws, config, reg)
    assert r.status == STATUS_OK


def test_check_lan_url_stale_warns_when_only_route_url_is_benchmark(env, monkeypatch) -> None:
    ws, config, reg = env
    _seed_static_for_doctor(
        ws,
        reg,
        "demo",
        host_port=18000,
        alias="demo",
        lan_url="http://192.168.1.50:18000",
        route_url="http://198.18.0.1:8080/demo/",
    )
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    r = check_lan_url_stale(ws, config, reg)
    assert r.status == STATUS_WARN
    assert "routeUrl" in (r.detail or "")
    assert "198.18.0.1" in (r.detail or "")
    assert "refresh" in (r.suggestion or "")


def test_check_lan_url_stale_warns_when_both_urls_are_benchmark(env, monkeypatch) -> None:
    ws, config, reg = env
    _seed_static_for_doctor(
        ws,
        reg,
        "demo",
        host_port=18000,
        alias="demo",
        lan_url="http://198.18.0.1:18000",
        route_url="http://198.18.0.1:8080/demo/",
    )
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    r = check_lan_url_stale(ws, config, reg)
    assert r.status == STATUS_WARN
    assert "lanUrl" in (r.detail or "")
    assert "routeUrl" in (r.detail or "")


def test_check_lan_url_stale_reports_known_bad_url_without_current_candidate(env, monkeypatch) -> None:
    from types import SimpleNamespace

    ws, config, reg = env
    _seed_static_for_doctor(
        ws, reg, "demo", host_port=18000, lan_url="http://198.18.0.1:18000"
    )
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: None)
    monkeypatch.setattr(
        "local_webpage_access.ports.resolve_lan_resolution",
        lambda cfg: SimpleNamespace(reason="no_candidates", probe_address=None),
    )
    r = check_lan_url_stale(ws, config, reg)
    assert r.status == STATUS_WARN
    assert "基准测试" in r.message
    assert "lan show" in (r.suggestion or "")
    assert "lan set" in (r.suggestion or "")


def test_check_lan_url_stale_ok_when_both_urls_match_current(env, monkeypatch) -> None:
    ws, config, reg = env
    _seed_static_for_doctor(
        ws,
        reg,
        "demo",
        host_port=18000,
        alias="demo",
        lan_url="http://192.168.1.50:18000",
        route_url="http://192.168.1.50:8080/demo/",
    )
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: None
    )
    r = check_lan_url_stale(ws, config, reg)
    assert r.status == STATUS_OK


def test_check_lan_url_stale_warns_on_wsl_nat_even_when_consistent(
    env, monkeypatch
) -> None:
    """BUG-923：WSL NAT 下地址一致也不能报局域网 OK。"""
    from types import SimpleNamespace

    ws, config, reg = env
    _seed_static_for_doctor(ws, reg, "demo", host_port=18000, lan_url="http://172.22.148.94:18000")
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "172.22.148.94")
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: SimpleNamespace(guest_reachability="windows-host"),
    )
    r = check_lan_url_stale(ws, config, reg)
    assert r.status == STATUS_WARN
    assert "宿主" in r.message


def test_check_wsl_lan_exposure_skips_off_wsl(env, monkeypatch) -> None:
    ws, config, reg = env
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: None
    )
    r = check_wsl_lan_exposure(ws, config, reg)
    assert r.status == STATUS_SKIP


def test_check_wsl_lan_exposure_warns_when_nat_entry_missing(env, monkeypatch) -> None:
    from tests.scripts.test_wsl_network import _yi14_snapshot

    ws, config, reg = env
    _seed_static_for_doctor(
        ws,
        reg,
        "hello-lwa",
        host_port=18000,
        alias="hello-lwa",
        lan_url="http://172.22.148.94:18000",
    )
    snap = _yi14_snapshot()
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: snap
    )
    r = check_wsl_lan_exposure(ws, config, reg)
    assert r.status == STATUS_WARN
    assert r.suggestion
    assert "不会自动" in (r.suggestion or "") or "不自动" in (r.suggestion or "")
    assert "tcp_listen" in (r.detail or "")
    assert "firewall" in (r.detail or "")


def test_check_wsl_lan_exposure_reports_independent_listen_unknown(env, monkeypatch) -> None:
    from local_webpage_access.wsl_network import InteropOutputs, collect_wsl_network_snapshot
    from tests.scripts.test_wsl_network import YI14_NETIP, YI14_NETROUTE, YI14_PORTPROXY, YI14_WSL_VERSION

    ws, config, reg = env
    _seed_static_for_doctor(
        ws, reg, "hello-lwa", host_port=18000, alias="hello-lwa"
    )
    snap = collect_wsl_network_snapshot(
        platform="wsl",
        guest_ip="172.22.148.94",
        outputs=InteropOutputs(
            wsl_version_text=YI14_WSL_VERSION,
            wslinfo_text="nat\n",
            netip_text=YI14_NETIP,
            netroute_text=YI14_NETROUTE,
            portproxy_text=YI14_PORTPROXY,
            errors={"tcp_listen": "timeout", "hyperv_firewall": "exit-1"},
            firewall_text="Private|Block\n",
        ),
        use_cache=False,
    )
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: snap
    )
    r = check_wsl_lan_exposure(ws, config, reg)
    assert r.status == STATUS_WARN
    assert "tcp_listen:unknown(timeout)" in (r.detail or "")
    assert "hyperv_firewall:unknown(exit-1)" in (r.detail or "")
    assert "firewall:available" in (r.detail or "") or "Private" in (r.detail or "")


def test_check_lan_url_stale_warns_when_lan_ip_unresolvable(env, monkeypatch) -> None:
    """BUG-358：无法解析 LAN IP 且实例带 lanUrl 时不得静默 OK。"""
    ws, config, reg = env
    _seed_static_for_doctor(ws, reg, "demo", host_port=18000, lan_url="http://10.0.0.99:18000")
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: None)
    r = check_lan_url_stale(ws, config, reg)
    assert r.status in (STATUS_WARN, STATUS_SKIP)
    assert r.status != STATUS_OK


def test_check_port_contention_skips_for_builtin(env) -> None:
    """builtin 后端不占用 :2019/别名入口 → SKIP。"""
    ws, config, _reg = env
    config.staticGateway = "builtin"
    r = check_port_contention(ws, config)
    assert r.status == STATUS_SKIP


def test_check_port_contention_detects_orphan_admin(env, monkeypatch) -> None:
    """§2.7：:2019 被非本工作区进程占用（测试孤儿）且 admin 不可达 → FAIL。"""
    ws, config, _reg = env
    config.staticGateway = "caddy"
    # 无 caddy.pid（caddy_pid=None），:2019 被某 caddy 占，admin 不可达（非健康 master）
    monkeypatch.setattr(
        "local_webpage_access.doctor._list_listeners",
        lambda port: [("caddy", "75224")] if port == 2019 else [],
    )

    class _FakeGateway:
        def __init__(self, w, c):
            self._ws = w

        def caddy_pid_path(self):
            return self._ws.run / "caddy.pid"  # 不存在

        def _admin_alive(self, **kw):
            return False

    # check_port_contention 内部 lazy `from static_gateway import StaticGateway`
    monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _FakeGateway)
    r = check_port_contention(ws, config)
    assert r.status == STATUS_FAIL
    assert "2019" in r.message


def test_check_port_contention_fails_on_mixed_entry_listeners(env, monkeypatch) -> None:
    """BUG-107：别名入口同时有 caddy 与 python 监听 → FAIL（不得因有 caddy 放行）。"""
    ws, config, _reg = env
    config.staticGateway = "caddy"
    entry = int(config.gatewayTlsPort if config.gatewayTls == "internal" else config.staticGatewayPort)

    def fake_listeners(port):
        if port == entry:
            return [("caddy", "1"), ("python", "2")]
        return []

    monkeypatch.setattr("local_webpage_access.doctor._list_listeners", fake_listeners)

    class _FakeGateway:
        def __init__(self, w, c):
            self._ws = w

        def caddy_pid_path(self):
            return self._ws.run / "caddy.pid"

        def _admin_alive(self, **kw):
            return True

    monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _FakeGateway)
    r = check_port_contention(ws, config)
    assert r.status == STATUS_FAIL
    assert str(entry) in r.message
    assert "python" in r.message


def test_check_port_contention_ok_when_entry_only_caddy(env, monkeypatch) -> None:
    """别名入口仅 caddy 监听 → OK。"""
    ws, config, _reg = env
    config.staticGateway = "caddy"
    entry = int(config.gatewayTlsPort if config.gatewayTls == "internal" else config.staticGatewayPort)

    monkeypatch.setattr(
        "local_webpage_access.doctor._list_listeners",
        lambda port: [("caddy", "1")] if port == entry else [],
    )

    class _FakeGateway:
        def __init__(self, w, c):
            self._ws = w

        def caddy_pid_path(self):
            return self._ws.run / "caddy.pid"

        def _admin_alive(self, **kw):
            return True

    monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _FakeGateway)
    r = check_port_contention(ws, config)
    assert r.status == STATUS_OK


def test_check_backend_handoff_detects_double_serve(env, monkeypatch) -> None:
    """同一 hostPort 上 caddy + python 同时监听 → FAIL（切换残留）。"""
    ws, config, reg = env
    config.staticGateway = "caddy"
    _seed_static_for_doctor(ws, reg, "demo", host_port=18000, lan_url="http://127.0.0.1:18000")

    def fake_listeners(port):
        if port == 18000:
            return [("caddy", "1"), ("python", "2")]
        return []

    monkeypatch.setattr("local_webpage_access.doctor._list_listeners", fake_listeners)
    r = check_backend_handoff(ws, config, reg)
    assert r.status == STATUS_FAIL
    assert "18000" in (r.detail or "")


def test_check_backend_handoff_ok_single_listener(env, monkeypatch) -> None:
    """hostPort 仅 caddy 监听（无 builtin 残留）→ OK。"""
    ws, config, reg = env
    config.staticGateway = "caddy"
    _seed_static_for_doctor(ws, reg, "demo", host_port=18000, lan_url="http://127.0.0.1:18000")

    monkeypatch.setattr(
        "local_webpage_access.doctor._list_listeners",
        lambda port: [("caddy", "1")] if port == 18000 else [],
    )
    r = check_backend_handoff(ws, config, reg)
    assert r.status == STATUS_OK


# ---- BUG-093：cli 包 -m 执行入口 ------------------------------------------


def test_cli_dash_m_executable() -> None:
    """BUG-093：``python3 -m local_webpage_access.cli`` 必须可执行。

    DEV-044 把单文件 ``cli.py`` 拆成 ``cli/`` 包后缺少 ``__main__.py``，``-m`` 执行
    报 ``No module named local_webpage_access.cli.__main__``。
    """
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "local_webpage_access.cli", "--help"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    # typer --help 输出包含根 app 用法
    assert "Usage:" in result.stdout or "Usage:" in result.stderr


# ---- IMP-038/040：doctor --access 与 JSON 漂移字段 ---------------------------


def test_run_doctor_json_fields_current_lan_and_drifted(env, monkeypatch) -> None:
    """040.06：DoctorReport 暴露 currentLanIp / driftedInstanceIds。"""
    from local_webpage_access.doctor import run_doctor

    ws, config, reg = env
    # 本用例验证旧模型 IMP-040 漂移诊断；新可见范围模型不读取 manifest 旧 URL。
    config.visibility = None
    _seed_static_for_doctor(ws, reg, "demo", host_port=18000, lan_url="http://10.0.0.99:18000")
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    report = run_doctor(ws, config)
    assert report.current_lan_ip == "192.168.1.50"
    assert "demo" in report.drifted_instance_ids


def test_doctor_access_reuses_review_access(env, monkeypatch) -> None:
    """038.03：doctor --access 委托 review_access，不重写探测。"""
    from local_webpage_access.access import AccessReviewReport
    from local_webpage_access.doctor import run_doctor

    ws, config, reg = env
    _seed_static_for_doctor(ws, reg, "demo", host_port=18000)
    called = {"n": 0}

    def fake_review(ws_, cfg, registry):
        called["n"] += 1
        return AccessReviewReport(lan_ip="192.168.1.50")

    monkeypatch.setattr("local_webpage_access.access_workflow.review_access", fake_review)
    report = run_doctor(ws, config, access_review=True)
    assert called["n"] == 1
    assert report.access_review is not None
    assert report.access_review.lan_ip == "192.168.1.50"


def test_check_registry_does_not_create_or_migrate(tmp_path: Path) -> None:
    """BUG-331：doctor 只读打开 registry，不得创建缺失库或静默迁移。"""
    import sqlite3

    from local_webpage_access.registry.connection import CURRENT_SCHEMA_VERSION

    root = tmp_path / "ws"
    root.mkdir()
    ws = Workspace(root)
    ws.ensure_workspace_dirs()

    # 缺失：报告失败且不得创建文件
    missing = check_registry(ws)
    assert missing.status == STATUS_FAIL
    assert "不存在" in missing.message
    assert not ws.db_path.exists()

    # 旧 schema：只读诊断，版本保持不变
    conn = sqlite3.connect(str(ws.db_path))
    try:
        conn.execute(
            "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (1, 'seed')")
        conn.execute("CREATE TABLE instances (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    result = check_registry(ws)
    assert result.status == STATUS_WARN
    assert "schema" in result.message.lower() or "版本" in result.message

    conn = sqlite3.connect(str(ws.db_path))
    try:
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    finally:
        conn.close()
    assert version == 1
    assert version != CURRENT_SCHEMA_VERSION


# ---- DEV-094：workspace_path_consistency ------------------------------------


def _seed_static_with_canonical_paths(ws, reg, iid="demo", *, host_port=18000):
    """落盘静态实例，派生路径字段与当前 workspace 一致。"""
    from local_webpage_access.hosting import expected_workspace_derived_paths
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        Kind,
        NetworkConfig,
        ResourceProfile,
        Runtime,
        ServingMode,
        StaticConfig,
        Status,
    )

    ws.ensure_app_dirs(iid)
    expected = expected_workspace_derived_paths(ws, iid)
    m = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        desiredState=DesiredState.RUNNING,
        status=Status.RUNNING,
        appPath=expected["appPath"],
        sourceZipPath="/external/archives/demo.zip",
        static=StaticConfig(
            hostPort=host_port,
            enabled=True,
            gatewayConfigPath=expected["gatewayConfigPath"],
        ),
        network=NetworkConfig(hostPort=host_port),
    )
    m.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(m)
    return m


def _seed_sqlite_container_with_canonical_paths(ws, reg, iid="api"):
    """落盘 SQLite 容器实例，派生路径与当前 workspace 一致。"""
    from local_webpage_access.hosting import expected_workspace_derived_paths
    from local_webpage_access.models import (
        ContainerConfig,
        DatabaseConfig,
        DesiredState,
        InstanceManifest,
        Kind,
        ResourceProfile,
        Runtime,
        ServingMode,
        Status,
    )

    ws.ensure_app_dirs(iid)
    expected = expected_workspace_derived_paths(ws, iid)
    m = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        desiredState=DesiredState.RUNNING,
        status=Status.RUNNING,
        hasDatabase=True,
        database=DatabaseConfig(type="sqlite"),
        appPath=expected["appPath"],
        sourceZipPath="/external/archives/api.zip",
        container=ContainerConfig(
            projectName=f"lwa-{iid}",
            internalPort=8000,
            hostPort=21000,
            containerId="abc123def",
            composePath=expected["composePath"],
            dockerfilePath=expected["dockerfilePath"],
        ),
    )
    m.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(m)
    return m


def test_workspace_consistency_ok_when_paths_canonical(env, monkeypatch) -> None:
    """当前规范路径 → OK。"""
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerRuntime

    ws, config, reg = env
    _seed_static_with_canonical_paths(ws, reg, "demo")
    monkeypatch.setattr(DockerRuntime, "is_available", staticmethod(lambda: False))

    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.name == "workspace_path_consistency"
    assert r.status == STATUS_OK


def test_workspace_consistency_warns_on_stale_derived_fields(env, monkeypatch) -> None:
    """manifest/registry 派生字段陈旧 → WARN，detail 含实例、字段、实际/期望。"""
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerRuntime
    from local_webpage_access.hosting import expected_workspace_derived_paths

    ws, config, reg = env
    m = _seed_static_with_canonical_paths(ws, reg, "demo")
    expected = expected_workspace_derived_paths(ws, "demo")
    stale_app = "/old/workspace/apps/demo/current"
    stale_gw = "/old/workspace/static-gateway/sites/demo.conf"
    m.appPath = stale_app
    assert m.static is not None
    m.static.gatewayConfigPath = stale_gw
    m.save(ws.app_manifest_path("demo"))
    reg.upsert_from_manifest(m)
    monkeypatch.setattr(DockerRuntime, "is_available", staticmethod(lambda: False))

    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_WARN
    detail = r.detail or ""
    assert "demo" in detail
    assert "appPath" in detail
    assert stale_app in detail
    assert expected["appPath"] in detail
    assert "gatewayConfigPath" in detail
    assert stale_gw in detail
    assert expected["gatewayConfigPath"] in detail
    assert r.suggestion is not None
    assert "relocate" in r.suggestion


def test_workspace_consistency_warns_on_missing_caddy_paths(env, monkeypatch) -> None:
    """Caddy 片段引用不存在本地路径 → WARN。"""
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerRuntime

    ws, config, reg = env
    _seed_static_with_canonical_paths(ws, reg, "demo")
    missing = "/nonexistent/old/apps/demo/public"
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(
        f"import `{ws.static_sites / 'demo.conf'}`\nroot * `{missing}`\n",
        encoding="utf-8",
    )
    site = ws.static_sites / "demo.conf"
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(f":18000 {{\n\troot * `{missing}`\n}}\n", encoding="utf-8")
    monkeypatch.setattr(DockerRuntime, "is_available", staticmethod(lambda: False))

    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_WARN
    assert missing in (r.detail or "")
    assert r.suggestion is not None


def test_workspace_consistency_warns_on_sqlite_mount_drift(env, monkeypatch) -> None:
    """SQLite data mount 漂移 → WARN。"""
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import BindMount

    ws, config, reg = env
    _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    expected_src = str(ws.app_data("api").resolve())
    drifted = "/old/workspace/apps/api/data"

    class _FakeRT:
        def __init__(self, workspace, registry=None):
            self.workspace = workspace

        @staticmethod
        def is_available():
            return True

        def bind_mounts(self, iid, *, all_containers=True):
            return [
                BindMount(
                    source=drifted,
                    destination="/app/data",
                    type="bind",
                )
            ]

    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _FakeRT)

    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_WARN
    detail = r.detail or ""
    assert "api" in detail
    assert drifted in detail
    assert expected_src in detail
    assert r.suggestion is not None


def test_workspace_consistency_ignores_external_zip_and_history(env, monkeypatch) -> None:
    """外部 sourceZipPath 与历史 builds/events → 不告警。"""
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerRuntime

    ws, config, reg = env
    m = _seed_static_with_canonical_paths(ws, reg, "demo")
    # 外部源 ZIP（合法，不在当前 workspace）
    m.sourceZipPath = "/somewhere/else/archives/demo-v1.zip"
    m.save(ws.app_manifest_path("demo"))
    reg.upsert_from_manifest(m)
    # 历史 builds / events 里塞旧路径字符串，不应触发 WARN
    reg.add_build(
        "demo",
        status="success",
        log_path="/old/workspace/apps/demo/logs/build-old.log",
    )
    reg.add_event(
        "demo",
        "info",
        "historical note mentioning /old/workspace/apps/demo/current",
    )
    monkeypatch.setattr(DockerRuntime, "is_available", staticmethod(lambda: False))

    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_OK
    assert "/somewhere/else" not in (r.detail or "")
    assert "/old/workspace" not in (r.detail or "")


def test_workspace_consistency_skips_mounts_when_docker_unavailable(env, monkeypatch) -> None:
    """Docker 不可用/观测失败 → 挂载部分 SKIP，仍返回其他路径检查结果。"""
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerError

    ws, config, reg = env
    m = _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    # 同时制造一个陈旧派生字段，确保路径检查仍生效
    stale = "/old/workspace/apps/api/current"
    m.appPath = stale
    m.save(ws.app_manifest_path("api"))
    reg.upsert_from_manifest(m)

    class _FakeUnavailable:
        def __init__(self, workspace, registry=None):
            self.workspace = workspace

        @staticmethod
        def is_available():
            return False

        def bind_mounts(self, iid, *, all_containers=True):
            raise AssertionError("Docker 不可用时不应调用 bind_mounts")

    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _FakeUnavailable)
    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_WARN  # 陈旧 appPath 仍 WARN
    assert stale in (r.detail or "")
    assert "appPath" in (r.detail or "")
    # 挂载子项应标记跳过，不得因 Docker 把整体 FAIL
    assert r.status != STATUS_FAIL
    detail_lower = (r.detail or "").lower() + " " + (r.message or "").lower()
    assert (
        "skip" in detail_lower
        or "跳过" in detail_lower
        or "不可用" in (r.detail or "")
        or "不可用" in (r.message or "")
    )

    class _FakeInspectFail:
        def __init__(self, workspace, registry=None):
            self.workspace = workspace

        @staticmethod
        def is_available():
            return True

        def bind_mounts(self, iid, *, all_containers=True):
            raise DockerError("inspect mounts failed", instance_id=iid)

    # 恢复规范路径，仅测观测失败时挂载 SKIP、整体不 FAIL
    m2 = _seed_sqlite_container_with_canonical_paths(ws, reg, "api2")
    assert m2.appPath
    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _FakeInspectFail)
    r2 = check_workspace_path_consistency(ws, config, registry=reg)
    assert r2.status != STATUS_FAIL
    # api 的陈旧字段仍在；api2 规范路径 + 挂载 SKIP → 仍可能 WARN（来自 api）
    # 但不得因为挂载观测失败而整体 FAIL
    assert (
        "api2" not in (r2.detail or "")
        or "bind" not in ((r2.detail or "").lower())
        or "skip" in ((r2.detail or "") + (r2.message or "")).lower()
        or "跳过" in ((r2.detail or "") + (r2.message or ""))
    )


def test_workspace_consistency_warns_on_caddy_ref_outside_workspace_even_if_exists(
    env, monkeypatch, tmp_path
) -> None:
    """BUG-426：旧路径被 Docker 重建后仍存在，仅查存在性会漏报——越界即 WARN。"""
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerRuntime

    ws, config, reg = env
    _seed_static_with_canonical_paths(ws, reg, "demo")
    # 旧工作区路径真实存在（模拟 Docker 自动重建的 bind 源目录）
    old_root = tmp_path / "old-workspace" / "apps" / "demo" / "public"
    old_root.mkdir(parents=True)
    (old_root / "index.html").write_text("stale", encoding="utf-8")
    site = ws.static_sites / "demo.conf"
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(f":18000 {{\n\troot * `{old_root}`\n}}\n", encoding="utf-8")
    monkeypatch.setattr(DockerRuntime, "is_available", staticmethod(lambda: False))

    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_WARN
    detail = r.detail or ""
    assert str(old_root) in detail
    assert "不在当前工作区" in detail


@pytest.mark.parametrize("quote", ['"', "`"])
def test_workspace_consistency_ignores_missing_caddy_output_log(env, monkeypatch, quote) -> None:
    """BUG-428：``log { output file <path> }`` 的日志文件由 Caddy 运行时
    按需创建，全新工作区/无访问时尚不存在属正常——不得对它做存在性校验
    而误报并错误建议 rebuild/recover（双引号与反引号两种引用格式均覆盖）。
    """
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerRuntime

    ws, config, reg = env
    _seed_static_with_canonical_paths(ws, reg, "demo")
    site = ws.static_sites / "demo.conf"
    site.parent.mkdir(parents=True, exist_ok=True)
    # static_gateway 实际生成格式：output file "<ws>/logs/static-access.log"
    log_ref = (ws.logs / "static-access.log").as_posix()
    site.write_text(
        "log {\n"
        f"\toutput file {quote}{log_ref}{quote} {{\n"
        "\t\troll_size 10mb\n"
        "\t}\n"
        "\tformat json\n"
        "}\n",
        encoding="utf-8",
    )
    # 日志文件确实不存在（模拟全新工作区/无访问）
    assert not (ws.logs / "static-access.log").exists()
    monkeypatch.setattr(DockerRuntime, "is_available", staticmethod(lambda: False))

    r = check_workspace_path_consistency(ws, config, registry=reg)
    # 不得因缺失日志文件而误报 WARN
    assert r.status == STATUS_OK
    assert r.detail is None


def test_workspace_consistency_ignores_missing_log_with_comment_header(env, monkeypatch) -> None:
    """BUG-428：``generate_site_config`` 生成的片段首行是 ``# 渲染变量：…``
    注释头，其中已含同一日志路径；若豁免逻辑只看首次出现位置，命中的是
    注释行而非 ``output file`` 指令行，豁免失效仍会误报。必须扫描所有
    出现位置，任一处于 ``output file`` 指令行即豁免。
    """
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerRuntime

    ws, config, reg = env
    _seed_static_with_canonical_paths(ws, reg, "demo")
    site = ws.static_sites / "demo.conf"
    site.parent.mkdir(parents=True, exist_ok=True)
    log_ref = (ws.logs / "static-access.log").as_posix()
    public_ref = (ws.apps / "demo" / "public").as_posix()
    # 真实 generate_site_config 输出格式：注释头先含日志路径，之后才是指令
    site.write_text(
        f"# 渲染变量：18000、`{public_ref}`、demo、`{log_ref}`（IMP-028）\n"
        f"# 访问日志统一写 `{log_ref}`\n"
        ":18000 {\n"
        f"\troot * `{public_ref}`\n"
        "\tlog {\n"
        f"\t\toutput file `{log_ref}` {{\n"
        "\t\t\troll_size 10mb\n"
        "\t\t}\n"
        "\t\tformat json\n"
        "\t}\n"
        "}\n",
        encoding="utf-8",
    )
    assert not (ws.logs / "static-access.log").exists()
    monkeypatch.setattr(DockerRuntime, "is_available", staticmethod(lambda: False))

    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_OK
    assert r.detail is None


def test_workspace_consistency_warns_on_caddy_output_log_outside_workspace(
    env, monkeypatch
) -> None:
    """BUG-428 配套：``output file`` 路径落在当前工作区之外（挂载漂移残留）
    仍必须 WARN——log 路径豁免的只是“文件本身不存在”，不是“越界”。
    """
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerRuntime

    ws, config, reg = env
    _seed_static_with_canonical_paths(ws, reg, "demo")
    site = ws.static_sites / "demo.conf"
    site.parent.mkdir(parents=True, exist_ok=True)
    drifted = "/old/workspace/logs/static-access.log"
    site.write_text(
        f'log {{\n\toutput file "{drifted}" {{\n\t\troll_size 10mb\n\t}}\n\tformat json\n}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(DockerRuntime, "is_available", staticmethod(lambda: False))

    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_WARN
    assert drifted in (r.detail or "")
    assert "不在当前工作区" in (r.detail or "")


def test_workspace_consistency_skip_status_when_mount_check_not_done(env, monkeypatch) -> None:
    """BUG-427：无其他发现但挂载检查未完成 → STATUS_SKIP，不得报 OK。"""
    from local_webpage_access.doctor import check_workspace_path_consistency
    from local_webpage_access.docker_runtime import DockerRuntime

    ws, config, reg = env
    _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    monkeypatch.setattr(DockerRuntime, "is_available", staticmethod(lambda: False))

    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_SKIP
    assert "SKIP" in (r.message or "") or "跳过" in (r.detail or "")
    assert r.suggestion is not None


def test_workspace_consistency_skip_when_registry_unavailable(env) -> None:
    """BUG-430：registry 为 None（run_doctor 降级路径）→ STATUS_SKIP，不得假绿。"""
    from local_webpage_access.doctor import check_workspace_path_consistency

    ws, config, _reg = env
    r = check_workspace_path_consistency(ws, config, registry=None)
    assert r.status == STATUS_SKIP
    assert "registry" in (r.detail or "")
    assert r.suggestion is not None


def test_workspace_consistency_skip_when_registry_read_fails(env, monkeypatch) -> None:
    """BUG-430：registry.list_instances 抛错 → STATUS_SKIP，不得静默 rows=[] 报 OK。"""
    from local_webpage_access.doctor import check_workspace_path_consistency

    ws, config, reg = env

    def _boom():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(reg, "list_instances", _boom)
    r = check_workspace_path_consistency(ws, config, registry=reg)
    assert r.status == STATUS_SKIP
    assert "registry" in (r.detail or "")
    assert "database is locked" in (r.detail or "")


# ---- issue #14：base_image_readiness（纯本地基础镜像就绪度）-------------------


def _seed_container_dockerfile(ws: Workspace, iid: str = "api", image: str = "python:3.13-slim") -> None:
    d = ws.apps / iid / "docker"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Dockerfile").write_text(
        f"# demo\nFROM --platform=linux/arm64 {image} AS runtime\nCMD [\"python\"]\n",
        encoding="utf-8",
    )


def _docker_ok_runner() -> dict:
    return {("docker", "version"): _proc(0, stdout="29.6.1\n")}


def test_base_image_readiness_unknown_when_docker_unavailable(env) -> None:
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    r = check_base_image_readiness(ws, runner=_failing_runner)
    assert r.status == "unknown"
    assert r.unknown_reason is not None


def test_base_image_readiness_skip_without_dockerfiles(env) -> None:
    """纯静态站工作区（无容器 Dockerfile）→ SKIP，不假红不假绿。"""
    ws, _config, _reg = env
    r = check_base_image_readiness(ws, runner=_runner_from_map(_docker_ok_runner()))
    assert r.status == STATUS_SKIP


def test_base_image_readiness_ok_when_all_cached(env) -> None:
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    mapping = _docker_ok_runner()
    mapping[("docker", "image", "inspect")] = _proc(0, stdout="sha256:abc\n")
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == STATUS_OK
    assert "python:3.13-slim" in r.message


def test_base_image_readiness_warn_when_uncached_and_no_acceleration(env) -> None:
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    mapping = _docker_ok_runner()
    mapping[("docker", "image", "inspect")] = _proc(1, stderr="No such image\n")
    mapping[("docker", "info")] = _proc(0, stdout='[]|""|""\n')
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == STATUS_WARN
    assert "registry-mirrors" in (r.suggestion or "")
    assert "python:3.13-slim" in (r.detail or "")
    assert "api" in (r.detail or "")


def test_base_image_readiness_ok_when_mirror_configured(env) -> None:
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    mapping = _docker_ok_runner()
    mapping[("docker", "image", "inspect")] = _proc(1, stderr="No such image\n")
    mapping[("docker", "info")] = _proc(0, stdout='["https://docker.example.mirror"]|""|""\n')
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == STATUS_OK
    assert "docker.example.mirror" in r.message


def test_base_image_readiness_ok_when_daemon_proxy_configured(env) -> None:
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    mapping = _docker_ok_runner()
    mapping[("docker", "image", "inspect")] = _proc(1, stderr="No such image\n")
    mapping[("docker", "info")] = _proc(0, stdout='[]|"http://127.0.0.1:7890"|""\n')
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == STATUS_OK


def test_dockerfile_from_images_joins_continuations_and_skips_stages() -> None:
    """CHK-261：续行 FROM、scratch、前序 stage 别名都不是需要拉取的外部镜像。"""
    text = (
        "FROM --platform=linux/arm64 \\\n"
        "    python:3.13-slim AS base\n"
        "RUN pip install uv\n"
        "FROM scratch AS export\n"
        "COPY --from=base /app /app\n"
        "FROM base AS final\n"
        "CMD [\"python\"]\n"
    )
    assert _dockerfile_from_images(text) == ["python:3.13-slim"]


def test_base_image_readiness_ok_for_multistage_when_real_image_cached(env) -> None:
    """合法多阶段 Dockerfile 不得因 scratch/stage 别名/续行反斜杠误报未缓存。"""
    ws, _config, _reg = env
    d = ws.apps / "api" / "docker"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Dockerfile").write_text(
        "FROM --platform=linux/arm64 \\\n"
        "    python:3.13-slim AS base\n"
        "FROM scratch AS export\n"
        "FROM base AS final\n",
        encoding="utf-8",
    )
    inspect_calls: list[str] = []

    def runner(cmd: Sequence[str], **_kwargs) -> subprocess.CompletedProcess:
        if cmd[:2] == ["docker", "version"]:
            return _proc(0, stdout="29.6.1\n")
        if cmd[:3] == ["docker", "image", "inspect"]:
            inspect_calls.append(cmd[3])
            if cmd[3] == "python:3.13-slim":
                return _proc(0, stdout="sha256:abc\n")
            return _proc(1, stderr="No such image\n")
        return _proc(1, stderr="unexpected")

    r = check_base_image_readiness(ws, runner=runner)
    assert inspect_calls == ["python:3.13-slim"]
    assert r.status == STATUS_OK


def test_base_image_readiness_unknown_when_docker_info_unreadable(env) -> None:
    """docker info 读取失败不假绿：UNKNOWN 并保留未核实原因。"""
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    mapping = _docker_ok_runner()
    mapping[("docker", "image", "inspect")] = _proc(1, stderr="No such image\n")
    mapping[("docker", "info")] = _proc(1, stderr="boom")
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == "unknown"
    assert "无法读取" in r.message
    assert r.unknown_reason is not None


def test_base_image_readiness_null_mirrors_does_not_crash(env) -> None:
    """BUG-596：docker info 的 Mirrors 序列化为 null（Go 空切片）不中断 doctor。"""
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    mapping = _docker_ok_runner()
    mapping[("docker", "image", "inspect")] = _proc(1, stderr="No such image\n")
    mapping[("docker", "info")] = _proc(0, stdout='null|""|""\n')
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == STATUS_WARN
    assert "未缓存" in r.message


def test_base_image_readiness_null_mirrors_with_proxy_ok(env) -> None:
    """BUG-596：Mirrors 为 null 但配了代理时仍判 OK，不因 null 崩。"""
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    mapping = _docker_ok_runner()
    mapping[("docker", "image", "inspect")] = _proc(1, stderr="No such image\n")
    mapping[("docker", "info")] = _proc(0, stdout='null|"http://127.0.0.1:7890"|""\n')
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == STATUS_OK


def test_base_image_readiness_third_party_registry_hint(env) -> None:
    """BUG-597：ghcr.io 未缓存且无代理时，不得建议配 Docker Hub registry-mirrors。"""
    ws, _config, _reg = env
    _seed_container_dockerfile(ws, iid="web", image="ghcr.io/org/app:latest")
    mapping = _docker_ok_runner()
    mapping[("docker", "image", "inspect")] = _proc(1, stderr="No such image\n")
    mapping[("docker", "info")] = _proc(0, stdout='[]|""|""\n')
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == STATUS_WARN
    assert "registry-mirrors" not in (r.suggestion or "")
    assert "ghcr.io" in (r.message or "")
    assert "代理" in (r.suggestion or "")


def test_base_image_readiness_scratch_only_skip_message(env) -> None:
    """P3：仅 FROM scratch 时 SKIP，但文案不得称「纯静态站」。"""
    ws, _config, _reg = env
    _seed_container_dockerfile(ws, image="scratch")
    mapping = _docker_ok_runner()
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == STATUS_SKIP
    assert "纯静态站" not in (r.message or "")
    assert "scratch" in (r.message or "")


# ---- doctor：check_database_url_alignment（issue #15）-----------------------


def test_db_url_alignment_warns_on_misaligned_target(env) -> None:
    """issue #15：DATABASE_URL 指向空/缺失库而 data/ 另有非空库 → WARN。"""
    from local_webpage_access.doctor import check_database_url_alignment

    ws, _config, reg = env
    _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    data_dir = ws.app_data("api")
    (data_dir / "app.sqlite").write_bytes(b"")  # 被指向的空库（升级踩坑现场）
    (data_dir / "bookshelf.db").write_bytes(b"x" * 512)  # 真实数据
    env_path = ws.app_env_path("api")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("DATABASE_URL=sqlite:////app/data/app.sqlite\n", encoding="utf-8")

    r = check_database_url_alignment(ws)
    assert r.name == "database_url_alignment"
    assert r.status == STATUS_WARN
    assert "api" in (r.detail or "")
    assert "bookshelf.db" in (r.detail or "")
    assert "rebuild" in (r.suggestion or "")


def test_db_url_alignment_ok_when_target_nonempty(env) -> None:
    """issue #15：指向的库在位且非空 → OK（其他库文件不干扰）。"""
    from local_webpage_access.doctor import check_database_url_alignment

    ws, _config, reg = env
    _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    data_dir = ws.app_data("api")
    (data_dir / "app.sqlite").write_bytes(b"x" * 100)
    (data_dir / "legacy.db").write_bytes(b"y" * 100)
    env_path = ws.app_env_path("api")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("DATABASE_URL=sqlite:////app/data/app.sqlite\n", encoding="utf-8")

    r = check_database_url_alignment(ws)
    assert r.status == STATUS_OK


def test_db_url_alignment_ok_without_env_db_url(env) -> None:
    """A.R01：.env 无 DATABASE_URL（未注入）的实例不参与检查。"""
    from local_webpage_access.doctor import check_database_url_alignment

    ws, _config, reg = env
    _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    (ws.app_data("api") / "bookshelf.db").write_bytes(b"x" * 100)
    # docker/.env 不存在（从未 rebuild）→ 不判错位

    r = check_database_url_alignment(ws)
    assert r.status == STATUS_OK


# ---- BUG-600：带引号/查询参数/非 sqlite 的 URL 解析 ---------------------------


def _write_alignment_env(ws, url: str) -> None:
    env_path = ws.app_env_path("api")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(f"DATABASE_URL={url}\n", encoding="utf-8")


def test_db_url_alignment_quoted_url_ok(env) -> None:
    """BUG-600 复现（反向）：引号包裹的 URL 指向在位非空库 → 不得误报 WARN。"""
    from local_webpage_access.doctor import check_database_url_alignment

    ws, _config, reg = env
    _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    (ws.app_data("api") / "app.sqlite").write_bytes(b"x" * 100)
    _write_alignment_env(ws, '"sqlite:////app/data/app.sqlite"')

    r = check_database_url_alignment(ws)
    assert r.status == STATUS_OK


def test_db_url_alignment_query_url_reports_correct_name(env) -> None:
    """BUG-600：带 query 的 URL 指向空库 → WARN 中文件名不带 ? 参数、不串引号。"""
    from local_webpage_access.doctor import check_database_url_alignment

    ws, _config, reg = env
    _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    data_dir = ws.app_data("api")
    (data_dir / "app.sqlite").write_bytes(b"")
    (data_dir / "bookshelf.db").write_bytes(b"x" * 100)
    _write_alignment_env(ws, 'sqlite:////app/data/app.sqlite?mode=ro&cache=shared')

    r = check_database_url_alignment(ws)
    assert r.status == STATUS_WARN
    assert "app.sqlite" in (r.detail or "")
    assert '"' not in (r.detail or "")
    assert "mode=ro" not in (r.detail or "")  # 文件名不含 query 残留


def test_db_url_alignment_skips_non_sqlite_scheme(env) -> None:
    """BUG-600：非 sqlite scheme（如 postgresql://）不参与文件对账。"""
    from local_webpage_access.doctor import check_database_url_alignment

    ws, _config, reg = env
    _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    (ws.app_data("api") / "bookshelf.db").write_bytes(b"x" * 100)
    _write_alignment_env(ws, "postgresql://user:pass@db:5432/app?sslmode=require")

    r = check_database_url_alignment(ws)
    assert r.status == STATUS_OK


def test_db_url_alignment_skips_memory_and_foreign_dir(env) -> None:
    """BUG-600：:memory: 与非 /app/data 目录（手工配置）不评判、不误报。"""
    from local_webpage_access.doctor import check_database_url_alignment

    ws, _config, reg = env
    _seed_sqlite_container_with_canonical_paths(ws, reg, "api")
    (ws.app_data("api") / "bookshelf.db").write_bytes(b"x" * 100)
    _write_alignment_env(ws, "sqlite:///:memory:")

    assert check_database_url_alignment(ws).status == STATUS_OK
    _write_alignment_env(ws, "sqlite:////var/lib/myapp/custom.db")
    assert check_database_url_alignment(ws).status == STATUS_OK


# ---- BUG-794：admin 端口归属诊断（不自动切换） -------------------------------


def test_check_caddy_health_reports_foreign_admin_port_occupier(env, monkeypatch) -> None:
    """master 未运行且登记端口被其它进程占用 → 归属告警 + 针对性处置建议。"""
    import local_webpage_access.doctor as doctor_mod

    ws, config, _reg = env
    config.staticGateway = "caddy"
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=False)
    monkeypatch.setattr(doctor_mod, "_port_listener_hint", lambda port: "python3/pid=4321")
    runner = _runner_from_map({("caddy", "validate"): _proc(0)})
    r = check_caddy_health(ws, config, runner=runner)
    assert r.status == STATUS_FAIL
    assert "被其它进程占用" in r.message and "python3/pid=4321" in r.message
    suggestion = r.suggestion or ""
    assert "不自动切换" in suggestion and "gateway on" in suggestion


def test_check_caddy_health_admin_down_port_free_keeps_plain_hint(env, monkeypatch) -> None:
    """端口空闲（无人监听）→ 维持原文案；缺 lsof 时建议标注「归属未确认」。"""
    import local_webpage_access.doctor as doctor_mod

    ws, config, _reg = env
    config.staticGateway = "caddy"
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=False)
    monkeypatch.setattr(doctor_mod, "_port_listener_hint", lambda port: None)
    monkeypatch.setattr(
        "local_webpage_access.doctor.shutil.which",
        lambda name: "/usr/bin/caddy" if name == "caddy" else None,
    )
    runner = _runner_from_map({("caddy", "validate"): _proc(0)})
    r = check_caddy_health(ws, config, runner=runner)
    assert r.status == STATUS_FAIL
    assert "不可达" in r.message
    assert "归属未确认" in (r.suggestion or "")


def test_port_listener_hint_tolerates_lsof_failure(monkeypatch) -> None:
    """lsof 不在 PATH / 执行失败 → None（不抛异常，交由调用方按语义处理）。"""
    import local_webpage_access.doctor as doctor_mod

    monkeypatch.setattr(
        "local_webpage_access.doctor.shutil.which", lambda name: None
    )
    assert doctor_mod._port_listener_hint(20999) is None

    monkeypatch.setattr(
        "local_webpage_access.doctor.shutil.which",
        lambda name: "/usr/sbin/lsof" if name == "lsof" else None,
    )
    monkeypatch.setattr(
        doctor_mod.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("boom"))
    )
    assert doctor_mod._port_listener_hint(20999) is None


# ---- IMP-066：开发服务器 fallback 同源警告 -----------------------------------


def test_dev_server_fallback_check_warns_for_flask_run(env) -> None:
    """容器实例 entry.start 为 flask run / manage.py runserver → WARN + 建议。"""
    from local_webpage_access.doctor import check_dev_server_fallback
    from local_webpage_access.models import EntryConfig

    ws, _config, reg = env
    manifest = make_container_manifest("flaskdemo")
    manifest.entry = EntryConfig(
        install="pip install -r requirements.txt",
        build=None,
        start="flask --app app run --host 0.0.0.0 --port 5000",
    )
    manifest.save(ws.app_manifest_path("flaskdemo"))
    reg.upsert_from_manifest(manifest)

    r = check_dev_server_fallback(ws, reg)
    assert r.status == STATUS_WARN
    assert "flaskdemo" in r.message
    assert "IMP-066" in (r.suggestion or "")


def test_dev_server_fallback_check_ok_for_gunicorn(env) -> None:
    from local_webpage_access.doctor import check_dev_server_fallback
    from local_webpage_access.models import EntryConfig

    ws, _config, reg = env
    manifest = make_container_manifest("prod")
    manifest.entry = EntryConfig(
        install="pip install -r requirements.txt",
        build=None,
        start="gunicorn --workers 1 --threads 4 -b 0.0.0.0:8000 app:app",
    )
    manifest.save(ws.app_manifest_path("prod"))
    reg.upsert_from_manifest(manifest)

    r = check_dev_server_fallback(ws, reg)
    assert r.status == STATUS_OK


def test_dev_server_fallback_check_skips_without_registry(env) -> None:
    from local_webpage_access.doctor import check_dev_server_fallback

    ws, _config, _reg = env
    r = check_dev_server_fallback(ws, None)
    assert r.status == STATUS_SKIP


def test_doctor_unknown_is_not_ok() -> None:
    from local_webpage_access.doctor import STATUS_WARN, CheckResult, DoctorReport

    report = DoctorReport(checks=[CheckResult("x", "unknown", "cannot tell")])
    assert report.overall == "unknown"
    assert report.overall != "ok"
    warn = DoctorReport(checks=[CheckResult("x", STATUS_WARN, "w")])
    assert warn.overall == "warn"


# ---- merged from test_doctor_service_checks.py ----

# ---- fixtures --------------------------------------------------------------


@pytest.fixture()
def workspace__doctor_service_checks(tmp_path: Path) -> Workspace:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "managerPort: 17800\n"
        "managerHost: 127.0.0.1\n"
        "managerEnabled: true\n"
        "portPool:\n"
        "  start: 21000\n"
        "  end: 21050\n"
        "staticGateway: caddy\n",
        encoding="utf-8",
    )
    return ws


@pytest.fixture()
def config__doctor_service_checks(workspace__doctor_service_checks: Workspace):
    return load_config(workspace__doctor_service_checks)


def _write_state(ws: Workspace, filename: str, payload: dict) -> None:
    ws.run.mkdir(parents=True, exist_ok=True)
    (ws.run / filename).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _proc__doctor_service_checks(returncode: int, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _docker_runner(containers: dict[str, str] | None = None):
    """docker 子命令 runner：ps 列容器名，inspect 返回 restart policy。"""

    def runner(args: Sequence[str], **kwargs):  # noqa: ARG001
        if args[:3] == ["docker", "ps", "--no-trunc"]:
            names = "\n".join(containers or {})
            return _proc__doctor_service_checks(0, names)
        if args[:2] == ["docker", "inspect"]:
            name = args[-1]
            return _proc__doctor_service_checks(0, (containers or {}).get(name, "no"))
        return _proc__doctor_service_checks(127)

    return runner


class _FakeBackend:
    """假自启后端：单元文件按 installed 集合存在。

    ``enabled`` 控制服务管理器层面的启用态（BUG-533：文件存在 ≠ enabled）；
    缺省与 installed 相同，保持既有用例行为。
    """

    def __init__(self, installed: set[str], base: Path, enabled: set[str] | None = None) -> None:
        self.installed = installed
        self.enabled_set = set(installed) if enabled is None else enabled
        self.base = base
        base.mkdir(parents=True, exist_ok=True)
        for name in installed:
            (base / f"{name}.unit").write_text("unit", encoding="utf-8")

    def unit_path(self, name: str) -> Path:
        return self.base / f"{name}.unit"

    def is_enabled(self, name: str, runner=None) -> bool:
        return name in self.enabled_set


# ---- 060.01 service_runtime_state -------------------------------------------


def test_runtime_state_enabled_not_running_fails(workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch) -> None:
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "manager.json", {"enabled": True})
    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access import gateway_service, manager_service

    monkeypatch.setattr(daemon_mod, "is_running", lambda ws: False)
    monkeypatch.setattr(manager_service, "is_running", lambda ws, cfg: False)
    monkeypatch.setattr(gateway_service, "is_gateway_running", lambda ws, cfg: False)

    result = check_service_runtime_state(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_FAIL
    assert "daemon" in result.message and "manager" in result.message
    assert "lwa daemon on" in (result.suggestion or "")
    assert "lwa manager on" in (result.suggestion or "")


def test_runtime_state_enabled_and_running_ok(workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch) -> None:
    # CHK-224#3：disabled+运行中会判残留 WARN，故凡 monkeypatch 为运行中的
    # 服务都必须同时声明 enabled 意图，才是「enabled 且运行中 → OK」形态。
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "manager.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "gateway.json", {"enabled": True})
    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access import gateway_service, manager_service

    monkeypatch.setattr(daemon_mod, "is_running", lambda ws: True)
    monkeypatch.setattr(manager_service, "is_running", lambda ws, cfg: True)
    monkeypatch.setattr(gateway_service, "is_gateway_running", lambda ws, cfg: True)

    result = check_service_runtime_state(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_OK
    assert "enabled 且运行中" in (result.detail or "")


def test_runtime_state_disabled_intent_passes(workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch) -> None:
    """enabled=false → PASS + INFO「已按意图停用」，不误升 FAIL。"""
    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access import gateway_service, manager_service

    monkeypatch.setattr(daemon_mod, "is_running", lambda ws: False)
    monkeypatch.setattr(manager_service, "is_running", lambda ws, cfg: False)
    monkeypatch.setattr(gateway_service, "is_gateway_running", lambda ws, cfg: False)

    result = check_service_runtime_state(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_OK
    assert "已按意图停用" in (result.detail or "")


def test_runtime_state_gateway_not_applicable(workspace__doctor_service_checks, monkeypatch) -> None:
    workspace__doctor_service_checks.config_path.write_text(
        workspace__doctor_service_checks.config_path.read_text(encoding="utf-8").replace(
            "staticGateway: caddy", "staticGateway: builtin"
        ),
        encoding="utf-8",
    )
    cfg = load_config(workspace__doctor_service_checks)
    result = check_service_runtime_state(workspace__doctor_service_checks, cfg)
    assert result.status == STATUS_OK
    assert "不适用" in (result.detail or "")


# ---- 060.02 restart_resilience ----------------------------------------------


def test_resilience_no_units_warns_with_full_command(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path
) -> None:
    """事故形态：enabled 服务 + 未装任何自启单元 → WARN + 完整修复命令。"""
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    backend = _FakeBackend(set(), tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: False)

    monkeypatch.setattr("local_webpage_access.doctor._default_runner", _docker_runner())
    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_WARN
    assert "lwa autostart install --with-caddy --linger" in (result.suggestion or "")


def test_resilience_gateway_unit_missing_warns(workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path) -> None:
    """caddy 在用但 gateway 单元缺失（缺 --with-caddy 的形态）→ WARN。"""
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "gateway.json", {"enabled": True})
    backend = _FakeBackend({"daemon"}, tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: True)

    monkeypatch.setattr("local_webpage_access.doctor._default_runner", _docker_runner())
    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_WARN
    assert "--with-caddy" in (result.suggestion or "")
    # CHK-224#1：逐项差集文案，缺 gateway 单元时点名 gateway + 别名入口失效
    assert "gateway" in (result.detail or "")
    assert "别名入口会失效" in (result.detail or "")


def test_resilience_no_linger_warns(workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path) -> None:
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    backend = _FakeBackend({"daemon"}, tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: False)

    monkeypatch.setattr("local_webpage_access.doctor._default_runner", _docker_runner())
    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_WARN
    assert "enable-linger" in (result.suggestion or "")


def test_resilience_container_policy_mismatch_warns(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path
) -> None:
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    backend = _FakeBackend({"daemon"}, tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: True)

    monkeypatch.setattr(
        "local_webpage_access.doctor._default_runner",
        _docker_runner({"lwa-v1": "no", "lwa-ok": "unless-stopped"}),
    )
    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_WARN
    assert "lwa-v1" in (result.detail or "")


def test_resilience_enabled_probe_failure_is_unknown(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path
) -> None:
    backend = _FakeBackend({"daemon"}, tmp_path / "units")
    backend.enabled_state = lambda name, runner: None
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: None)
    monkeypatch.setattr("local_webpage_access.doctor._default_runner", _docker_runner())
    from local_webpage_access.doctor import STATUS_UNKNOWN

    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_UNKNOWN
    assert "enabled 状态无法读取" in (result.detail or "")
    assert "linger 状态无法读取" in (result.detail or "")


def test_base_image_probe_and_json_failures_are_unknown(workspace__doctor_service_checks) -> None:
    from local_webpage_access.doctor import STATUS_UNKNOWN, check_base_image_readiness

    dockerfile = workspace__doctor_service_checks.apps / "demo" / "docker" / "Dockerfile"
    dockerfile.parent.mkdir(parents=True, exist_ok=True)
    dockerfile.write_text("FROM python:3.13-slim\n", encoding="utf-8")
    responses = iter([
        SimpleNamespace(returncode=0, stdout="29.1.0"),
        SimpleNamespace(returncode=1, stdout="missing", stderr="No such image"),
        SimpleNamespace(returncode=0, stdout="not-json"),
    ])
    result = check_base_image_readiness(
        workspace__doctor_service_checks,
        runner=lambda *args, **kwargs: next(responses),
    )
    assert result.status == STATUS_UNKNOWN
    assert "daemon 配置解析失败" in (result.message or "")


def test_log_redaction_unreadable_file_preserves_unknown_reason(
    workspace__doctor_service_checks, monkeypatch
) -> None:
    from local_webpage_access.doctor import DoctorReport

    main = workspace__doctor_service_checks.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text("{ admin 127.0.0.1:2019 }\n", encoding="utf-8")
    original_read_text = Path.read_text

    def unreadable_main(self: Path, *args, **kwargs):
        if self == main:
            raise OSError("permission denied")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable_main)
    result = check_caddy_log_redaction(workspace__doctor_service_checks)
    assert result.status == STATUS_WARN
    assert "permission denied" in (result.unknown_reason or "")
    reasons = DoctorReport(checks=[result]).summary_dict()["unknownReasons"]
    assert reasons == [
        {
            "name": "caddy_log_redaction",
            "status": STATUS_WARN,
            "reason": result.unknown_reason,
        }
    ]


def test_resilience_all_green_no_warn(workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path) -> None:
    """全绿环境：单元齐 + linger + 策略符合 → OK，不引入噪声。"""
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "manager.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "gateway.json", {"enabled": True})
    backend = _FakeBackend({"daemon", "manager", "gateway"}, tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: True)

    monkeypatch.setattr(
        "local_webpage_access.doctor._default_runner", _docker_runner({"lwa-v1": "unless-stopped"})
    )
    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_OK


def test_resilience_unit_installed_but_disabled_warns(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path
) -> None:
    """BUG-533：单元文件存在但未被服务管理器启用 → WARN，不得报 OK。"""
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "manager.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "gateway.json", {"enabled": True})
    # 三份单元文件都在，但全部 disabled（实证事故形态）
    backend = _FakeBackend({"daemon", "manager", "gateway"}, tmp_path / "units", enabled=set())
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: True)

    monkeypatch.setattr(
        "local_webpage_access.doctor._default_runner", _docker_runner({"lwa-v1": "unless-stopped"})
    )
    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_WARN
    assert "未被服务管理器启用" in (result.detail or "")
    assert "lwa autostart enable" in (result.suggestion or "")


def test_resilience_bare_process_stays_warn_not_fail(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path
) -> None:
    """裸进程是合法模式：enabled + 无单元只 WARN，不升 FAIL。"""
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    backend = _FakeBackend(set(), tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)

    monkeypatch.setattr("local_webpage_access.doctor._default_runner", _docker_runner())
    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_WARN


# ---- 060.03 接入主报告 -------------------------------------------------------


def test_run_doctor_includes_new_checks(workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch) -> None:
    """两项新检查进入默认 doctor 报告。"""
    monkeypatch.setattr(
        "local_webpage_access.doctor.check_service_runtime_state",
        lambda ws, cfg: type("R", (), {"name": "service_runtime_state", "status": STATUS_OK})(),
    )
    monkeypatch.setattr(
        "local_webpage_access.doctor.check_restart_resilience",
        lambda ws, cfg, **k: type("R", (), {"name": "restart_resilience", "status": STATUS_WARN})(),
    )
    report = run_doctor(workspace__doctor_service_checks, config__doctor_service_checks, runner=_docker_runner())
    names = [c.name for c in report.checks]
    assert "service_runtime_state" in names
    assert "restart_resilience" in names


# ---- CHK-224 复核修复 -------------------------------------------------------


def test_resilience_partial_install_warns_missing_manager(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path
) -> None:
    """CHK-224#1：daemon+manager enabled 但只装了 daemon 单元 → WARN（不误报 OK）。"""
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "manager.json", {"enabled": True})
    backend = _FakeBackend({"daemon"}, tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: True)

    monkeypatch.setattr("local_webpage_access.doctor._default_runner", _docker_runner())
    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_WARN
    assert "manager" in (result.detail or "")
    assert "缺自启单元" in (result.detail or "")
    assert "lwa autostart install --with-caddy --linger" in (result.suggestion or "")


def test_resilience_missing_daemon_unit_warns_even_if_gateway_present(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path
) -> None:
    """差集对任一 enabled 服务生效（反向：缺 daemon 单元也告警）。"""
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    _write_state(workspace__doctor_service_checks, "gateway.json", {"enabled": True})
    backend = _FakeBackend({"gateway"}, tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: True)

    monkeypatch.setattr("local_webpage_access.doctor._default_runner", _docker_runner())
    result = check_restart_resilience(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_WARN
    assert "daemon" in (result.detail or "")


def test_runtime_state_disabled_but_running_warns_residual(workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch) -> None:
    """CHK-224#3：已停用但进程仍在（残留）→ WARN，不假绿。"""
    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access import gateway_service, manager_service

    monkeypatch.setattr(daemon_mod, "is_running", lambda ws: True)  # 残留
    monkeypatch.setattr(manager_service, "is_running", lambda ws, cfg: False)
    monkeypatch.setattr(gateway_service, "is_gateway_running", lambda ws, cfg: False)

    result = check_service_runtime_state(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_WARN
    assert "daemon" in result.message
    assert "残留" in result.message
    assert "lwa daemon off" in (result.suggestion or "")


def test_runtime_state_fail_takes_precedence_over_residual(workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch) -> None:
    """同时存在 enabled 未运行与残留进程：FAIL 优先（更严重的故障先报）。"""
    _write_state(workspace__doctor_service_checks, "manager.json", {"enabled": True})
    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access import gateway_service, manager_service

    monkeypatch.setattr(daemon_mod, "is_running", lambda ws: True)  # daemon 残留
    monkeypatch.setattr(manager_service, "is_running", lambda ws, cfg: False)  # enabled 未运行
    monkeypatch.setattr(gateway_service, "is_gateway_running", lambda ws, cfg: False)

    result = check_service_runtime_state(workspace__doctor_service_checks, config__doctor_service_checks)
    assert result.status == STATUS_FAIL
    assert "manager" in result.message
    assert "残留" in (result.detail or "")


# ---- CHK-225（外部复核）修复回归 ---------------------------------------------


def test_restart_resilience_decoupled_from_injected_runner() -> None:
    """CHK-225 高③④：check_restart_resilience 不再接收注入 runner。

    doctor 侧注入 runner 约定为单参数签名；autostart 后端/linger/docker 探测
    需要 kwargs（capture_output 等）。透传会让 TypeError 被兜底 except 吞掉，
    检查退化为死代码或恒定 WARN。此测试锁定解耦契约，防回归。
    """
    import inspect

    params = inspect.signature(check_restart_resilience).parameters
    assert "runner" not in params, "不得重新引入 runner 透传（单参签名不兼容 kwargs 探测）"


def test_run_doctor_with_single_arg_runner_keeps_resilience_alive(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch
) -> None:
    """单参数注入 runner（test_doctor 既有约定）下 run_doctor 不炸、韧性检查在。"""
    from local_webpage_access.doctor import run_doctor

    def single_arg_runner(args):
        import subprocess as sp

        return sp.CompletedProcess(args=args, returncode=127, stdout="", stderr="not found")

    report = run_doctor(workspace__doctor_service_checks, config__doctor_service_checks, runner=single_arg_runner)
    names = [c.name for c in report.checks]
    assert "restart_resilience" in names
    assert "service_runtime_state" in names


# ---- merged from test_host_bootstrap.py ----

def _proc__host_bootstrap(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_resolve_install_script_docker_linux() -> None:
    path = resolve_install_script("docker", "linux")
    assert path.is_file()
    assert path.name == "install-docker-linux.sh"


def test_resolve_install_script_docker_macos() -> None:
    path = resolve_install_script("docker", "macos")
    assert path.is_file()
    assert path.name == "install-docker-macos.sh"


def test_resolve_install_script_caddy() -> None:
    assert resolve_install_script("caddy", "linux").name == "install-caddy-linux.sh"
    assert resolve_install_script("caddy", "macos").name == "install-caddy-macos.sh"


def test_resolve_install_script_wsl_uses_linux() -> None:
    assert resolve_install_script("docker", "wsl").name == "install-docker-linux.sh"


def test_resolve_install_script_outlives_temporary_resource(tmp_path: Path, monkeypatch) -> None:
    import contextlib
    from local_webpage_access import host_bootstrap

    extracted = tmp_path / "scripts" / "install-docker-linux.sh"
    extracted.parent.mkdir(parents=True)
    extracted.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

    @contextlib.contextmanager
    def temporary_resource(_candidate):
        extracted.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        yield extracted
        extracted.unlink()

    base_path = type(host_bootstrap.Path())

    class ResourcePath(base_path):
        def is_file(self) -> bool:
            if str(self).endswith("local_webpage_access/scripts/install-docker-linux.sh"):
                return False
            return super().is_file()

    monkeypatch.setattr(host_bootstrap, "Path", ResourcePath)
    monkeypatch.setattr(host_bootstrap.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(
        host_bootstrap.resources,
        "files",
        lambda _package: tmp_path,
    )
    monkeypatch.setattr(host_bootstrap.resources, "as_file", temporary_resource)
    path = host_bootstrap.resolve_install_script("docker", "linux")
    assert path.is_file()
    assert path.read_text(encoding="utf-8") == "#!/bin/sh\necho ok\n"
    path.write_text("poisoned", encoding="utf-8")
    extracted.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    repaired = host_bootstrap.resolve_install_script("docker", "linux")
    assert repaired.read_text(encoding="utf-8") == "#!/bin/sh\necho ok\n"
    assert repaired.parent.stat().st_mode & 0o777 == 0o700
    repaired.chmod(0o666)
    repaired.write_text("poisoned-world", encoding="utf-8")
    extracted.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    repaired_mode = host_bootstrap.resolve_install_script("docker", "linux")
    assert repaired_mode.read_text(encoding="utf-8") == "#!/bin/sh\necho ok\n"
    assert repaired_mode.stat().st_mode & 0o077 == 0


def test_resolve_profile_default_when_neither() -> None:
    assert resolve_profile(default=False, full=False) == "default"


def test_resolve_profile_rejects_both() -> None:
    with pytest.raises(ValueError, match="互斥"):
        resolve_profile(default=True, full=True)


def test_resolve_profile_full() -> None:
    assert resolve_profile(default=False, full=True) == "full"


def test_detect_docker_engine_missing(monkeypatch) -> None:
    monkeypatch.setattr("local_webpage_access.host_bootstrap.shutil.which", lambda _: None)
    state = detect_docker_engine(runner=lambda _: _proc__host_bootstrap(127))
    assert state.status == "missing"
    assert should_offer_docker_install(state) is True


def test_detect_docker_engine_daemon_down(monkeypatch) -> None:
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.shutil.which", lambda cmd: "/usr/bin/docker"
    )

    def runner(args):
        if args[-1] == "{{.Client.Version}}":
            return _proc__host_bootstrap(0, "29.1.0\n")
        return _proc__host_bootstrap(1, stderr="Cannot connect to the Docker daemon")

    state = detect_docker_engine(runner=runner)
    assert state.status == "daemon_down"
    assert should_offer_docker_install(state) is False


def test_detect_docker_engine_outdated(monkeypatch) -> None:
    monkeypatch.setattr("local_webpage_access.host_bootstrap.shutil.which", lambda _: "/bin/docker")

    def runner(args):
        if "Server" in args[-1]:
            return _proc__host_bootstrap(0, "27.0.0\n")
        return _proc__host_bootstrap(0, "27.0.0\n")

    state = detect_docker_engine(runner=runner)
    assert state.status == "outdated"
    assert state.version == "27.0.0"
    assert should_offer_docker_install(state) is False  # 询问升级路径，不默认重装


def test_detect_docker_engine_ok(monkeypatch) -> None:
    monkeypatch.setattr("local_webpage_access.host_bootstrap.shutil.which", lambda _: "/bin/docker")

    def runner(args):
        return _proc__host_bootstrap(0, f"{MIN_DOCKER_VERSION}\n")

    state = detect_docker_engine(runner=runner)
    assert state.status == "ok"
    assert should_offer_docker_install(state) is False


def test_detect_compose_and_caddy(monkeypatch) -> None:
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.shutil.which",
        lambda cmd: "/bin/caddy" if cmd == "caddy" else "/bin/docker",
    )

    def runner(args):
        if args[:3] == ["docker", "compose", "version"]:
            return _proc__host_bootstrap(0, f"{MIN_COMPOSE_VERSION}\n")
        if args[0] == "caddy":
            return _proc__host_bootstrap(0, f"v{MIN_CADDY_VERSION}\n")
        return _proc__host_bootstrap(127)

    assert detect_docker_compose(runner=runner).status == "ok"
    caddy_state = detect_caddy(runner=runner)
    assert caddy_state.status == "ok"
    assert caddy_state.recommended is False


def test_detect_caddy_recommended(monkeypatch) -> None:
    monkeypatch.setattr("local_webpage_access.host_bootstrap.shutil.which", lambda _: "/bin/caddy")
    state = detect_caddy(
        runner=lambda args: _proc__host_bootstrap(0, f"v{RECOMMENDED_CADDY_VERSION}\n")
    )
    assert state.status == "ok"
    assert state.recommended is True


def test_plan_full_install_lists_missing(monkeypatch) -> None:
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_engine",
        lambda **_: DockerEngineState(status="missing"),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_compose",
        lambda **_: ComponentNeed(name="compose", status="missing"),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_caddy",
        lambda **_: ComponentNeed(name="caddy", status="missing"),
    )
    plan = plan_full_install(platform="linux")
    kinds = [p.kind for p in plan]
    assert "docker" in kinds
    assert "caddy" in kinds


def test_run_full_bootstrap_requires_yes_without_tty(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.plan_full_install",
        lambda **_: [MagicMock(kind="docker", script=Path("/tmp/x.sh"), reason="missing")],
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._stdin_is_interactive",
        lambda: False,
    )
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _proc__host_bootstrap(0)

    result = run_full_bootstrap(
        platform="linux",
        yes=False,
        confirm=None,
        runner=fake_run,
        workspace_root=tmp_path,
    )
    assert result.ok is False
    assert result.skipped_no_confirm is True
    assert calls == []


def test_run_full_bootstrap_yes_runs_scripts(monkeypatch, tmp_path: Path) -> None:
    from local_webpage_access.capability import CapabilityReport

    script = tmp_path / "install-docker-linux.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.plan_full_install",
        lambda **_: [type("P", (), {"kind": "docker", "script": script, "reason": "missing"})()],
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_engine",
        lambda **_: DockerEngineState(status="ok", version=MIN_DOCKER_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_compose",
        lambda **_: ComponentNeed(name="compose", status="ok", version=MIN_COMPOSE_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_caddy",
        lambda **_: ComponentNeed(name="caddy", status="ok", version=MIN_CADDY_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._try_start_backends_for_capability",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **_: CapabilityReport(profile="full", overall="ready"),
    )
    ran: list[Path] = []

    def fake_run(cmd, **kwargs):
        ran.append(Path(cmd[1]))
        return _proc__host_bootstrap(0)

    result = run_full_bootstrap(
        platform="linux",
        yes=True,
        confirm=lambda _msg: False,
        runner=fake_run,
        workspace_root=tmp_path,
    )
    assert result.ok is True
    assert ran == [script]


def test_run_full_bootstrap_requires_initialized_workspace(monkeypatch) -> None:
    """BUG-248：没有工作区时不得以 components-only 结果假报 Full ready。"""
    called = {"plan": False}

    def fake_plan(**kwargs):
        called["plan"] = True
        return []

    monkeypatch.setattr("local_webpage_access.host_bootstrap.plan_full_install", fake_plan)
    result = run_full_bootstrap(platform="linux", yes=True, workspace_root=None)
    assert result.ok is False
    assert result.overall == "unready"
    assert result.exit_code == 1
    assert called["plan"] is False
    assert any("先执行 lwa init" in msg for msg in result.messages)


def test_run_full_bootstrap_resume_reinstalls_missing_components(
    monkeypatch, tmp_path: Path
) -> None:
    """BUG-242：已记 components_installed 但组件缺失时 resume 必须重装。"""
    from local_webpage_access.capability import CapabilityReport, save_profile_state

    script = tmp_path / "install-caddy-linux.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    save_profile_state(
        tmp_path,
        {
            "profile": "full",
            "completedSteps": ["components_installed"],
        },
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.plan_full_install",
        lambda **_: [type("P", (), {"kind": "caddy", "script": script, "reason": "missing"})()],
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_engine",
        lambda **_: DockerEngineState(status="ok", version=MIN_DOCKER_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_compose",
        lambda **_: ComponentNeed(name="compose", status="ok", version=MIN_COMPOSE_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_caddy",
        lambda **_: ComponentNeed(name="caddy", status="ok", version=MIN_CADDY_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._try_start_backends_for_capability",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **_: CapabilityReport(profile="full", overall="ready"),
    )
    ran: list[Path] = []
    result = run_full_bootstrap(
        platform="linux",
        yes=True,
        resume=True,
        workspace_root=tmp_path,
        runner=lambda cmd, **_: ran.append(Path(cmd[1])) or _proc__host_bootstrap(0),
    )
    assert result.ok is True
    assert ran == [script]


def test_run_full_bootstrap_rejects_without_backend_capability_loop(
    monkeypatch, tmp_path: Path
) -> None:
    """BUG-234：有工作区时不得仅凭 CLI Docker/Caddy 二进制假绿成功退出。"""
    from local_webpage_access.capability import CapabilityReport
    from local_webpage_access.config import example_config_text
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")

    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.plan_full_install",
        lambda **_: [],
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_engine",
        lambda **_: DockerEngineState(status="ok", version=MIN_DOCKER_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_compose",
        lambda **_: ComponentNeed(name="compose", status="ok", version=MIN_COMPOSE_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_caddy",
        lambda **_: ComponentNeed(name="caddy", status="ok", version=MIN_CADDY_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.probe_docker_access_state",
        lambda: "ready",
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._try_start_backends_for_capability",
        lambda *_a, **_k: None,
    )
    # CLI ready，但 manager/daemon/gateway 仍 unknown → overall unready
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **kwargs: CapabilityReport(
            profile="full",
            overall="unready",
            cli_docker_access="ready",
            caddy_binary="ready",
            manager_docker_access="unknown",
            daemon_docker_access="unknown",
            gateway_access="unknown",
            action="启动 manager/daemon 后 resume",
        ),
    )

    result = run_full_bootstrap(
        platform="linux",
        yes=True,
        workspace_root=tmp_path,
        runner=lambda *a, **k: _proc__host_bootstrap(0),
    )
    assert result.ok is False
    assert result.exit_code == 1
    assert result.overall == "unready"
    assert any("强制闭环" in m or "能力验收未通过" in m for m in result.messages)
    from local_webpage_access.config import load_config

    assert load_config(ws).profile == "default"


def test_persist_full_config_only_writes_profile_when_ready(tmp_path: Path) -> None:
    """BUG-305：验收失败时不得把 profile 持久化为 full。"""
    from local_webpage_access.config import example_config_text, load_config
    from local_webpage_access.host_bootstrap import _persist_full_config
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    assert load_config(ws).profile == "default"

    _persist_full_config(tmp_path, "lwa", ready=False)
    assert load_config(ws).profile == "default"

    _persist_full_config(tmp_path, "lwa", ready=True)
    assert load_config(ws).profile == "full"


def test_maybe_offer_propagates_script_failure(monkeypatch, tmp_path: Path) -> None:
    """BUG-197：脚本非零退出时 script_ok=False。"""
    script = tmp_path / "install-docker-linux.sh"
    script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_engine",
        lambda **_: DockerEngineState(status="missing"),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.resolve_install_script",
        lambda *a, **k: script,
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._stdin_is_interactive",
        lambda: False,
    )

    def fake_run(cmd, **kwargs):
        return _proc__host_bootstrap(1)

    result = maybe_offer_docker_install(install_docker=True, runner=fake_run)
    assert isinstance(result, DockerOfferResult)
    assert result.attempted is True
    assert result.script_ok is False
    assert result.recheck_ok is False


def test_maybe_offer_script_failure_includes_stderr(monkeypatch, tmp_path: Path) -> None:
    """审查 L5：Docker 安装脚本失败须带回 stderr，便于排障。"""
    script = tmp_path / "install-docker-linux.sh"
    script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_engine",
        lambda **_: DockerEngineState(status="missing"),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.resolve_install_script",
        lambda *a, **k: script,
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._stdin_is_interactive",
        lambda: False,
    )

    def fake_run(cmd, **kwargs):
        return _proc__host_bootstrap(1, stderr="apt-get: package not found")

    result = maybe_offer_docker_install(install_docker=True, runner=fake_run)
    joined = "\n".join(result.messages)
    assert "exit 1" in joined
    assert "apt-get: package not found" in joined


def test_run_full_bootstrap_script_failure_includes_stderr(monkeypatch, tmp_path: Path) -> None:
    """审查 L5：full bootstrap 脚本失败消息须含 stderr 摘要。"""
    script = tmp_path / "install-caddy-linux.sh"
    script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.plan_full_install",
        lambda **_: [type("P", (), {"kind": "caddy", "script": script, "reason": "missing"})()],
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._stdin_is_interactive",
        lambda: False,
    )

    def fake_run(cmd, **kwargs):
        return _proc__host_bootstrap(7, stderr="caddy: unsupported distro")

    result = run_full_bootstrap(
        platform="linux",
        yes=True,
        confirm=None,
        runner=fake_run,
        workspace_root=tmp_path,
    )
    assert result.ok is False
    joined = "\n".join(result.messages)
    assert "脚本失败" in joined
    assert "exit 7" in joined
    assert "caddy: unsupported distro" in joined


def test_maybe_offer_rechecks_after_success(monkeypatch, tmp_path: Path) -> None:
    """BUG-197：脚本成功后复检 Engine/Compose。"""
    script = tmp_path / "install-docker-linux.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    states = iter(
        [
            DockerEngineState(status="missing"),
            DockerEngineState(status="ok", version=MIN_DOCKER_VERSION),
        ]
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_engine",
        lambda **_: next(states),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_compose",
        lambda **_: ComponentNeed(name="compose", status="ok", version=MIN_COMPOSE_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.resolve_install_script",
        lambda *a, **k: script,
    )

    result = maybe_offer_docker_install(install_docker=True, runner=lambda *a, **k: _proc__host_bootstrap(0))
    assert result.attempted is True
    assert result.script_ok is True
    assert result.recheck_ok is True


# ---- issue #29：resume 验收遇后台 Docker 缓存未就绪时触发即时重探 -------------


def _patch_full_bootstrap_components_ok(monkeypatch) -> None:
    """公共 mock：组件全部就绪、无需安装、后台拉起短路。"""
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.plan_full_install",
        lambda **_: [],
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_engine",
        lambda **_: DockerEngineState(status="ok", version=MIN_DOCKER_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_docker_compose",
        lambda **_: ComponentNeed(name="compose", status="ok", version=MIN_COMPOSE_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.detect_caddy",
        lambda **_: ComponentNeed(name="caddy", status="ok", version=MIN_CADDY_VERSION),
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.probe_docker_access_state",
        lambda: "ready",
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._try_start_backends_for_capability",
        lambda *_a, **_k: None,
    )


def _write_minimal_workspace(tmp_path: Path) -> None:
    from local_webpage_access.config import example_config_text
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")


def test_run_full_bootstrap_resume_triggers_manager_refresh(
    monkeypatch, tmp_path: Path
) -> None:
    """issue #29：CLI ready 而 manager/daemon 缓存 daemon_unavailable 时，
    resume 须触发 manager 即时重探并等 daemon 快探收敛后复验为 ready。"""
    from local_webpage_access.capability import CapabilityReport, load_profile_state

    _write_minimal_workspace(tmp_path)
    _patch_full_bootstrap_components_ok(monkeypatch)

    reports = iter(
        [
            CapabilityReport(
                profile="full",
                overall="unready",
                cli_docker_access="ready",
                manager_docker_access="daemon_unavailable",
                daemon_docker_access="daemon_unavailable",
                caddy_binary="ready",
                caddy_runtime="ready",
                caddy_owner="lwa_service_user",
                caddy_workspace_access="ready",
                gateway_access="ready",
                action="执行：lwa doctor --profile full 与 lwa setup --full --resume",
            ),
            CapabilityReport(
                profile="full",
                overall="ready",
                cli_docker_access="ready",
                manager_docker_access="ready",
                daemon_docker_access="ready",
                caddy_binary="ready",
                caddy_runtime="ready",
                caddy_owner="lwa_service_user",
                caddy_workspace_access="ready",
                gateway_access="ready",
            ),
        ]
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **_: next(reports),
    )
    called: dict[str, bool] = {"refresh": False, "await": False}

    def fake_refresh(root, messages):  # noqa: ANN001, ANN202
        called["refresh"] = True
        messages.append("已触发本机 manager 即时能力重探（/api/capability?refresh=true）。")
        return True

    def fake_await(root, **kwargs):  # noqa: ANN001, ANN202
        called["await"] = True
        return True

    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._request_manager_capability_refresh",
        fake_refresh,
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._await_daemon_capability_ready",
        fake_await,
    )

    result = run_full_bootstrap(
        platform="linux",
        yes=True,
        resume=True,
        workspace_root=tmp_path,
        runner=lambda *a, **k: _proc__host_bootstrap(0),
    )
    assert result.ok is True
    assert result.exit_code == 0
    assert result.overall == "ready"
    assert called["refresh"] is True
    assert called["await"] is True
    assert any("即时能力重探" in m for m in result.messages)
    # 验收通过后持久化状态不得残留旧建议文案
    assert load_profile_state(tmp_path).get("action") is None


def test_run_full_bootstrap_resume_refresh_failure_keeps_real_blocker(
    monkeypatch, tmp_path: Path
) -> None:
    """issue #29：manager 重探触发失败时不空转，按原缓存给出真实失败原因。"""
    from local_webpage_access.capability import CapabilityReport

    _write_minimal_workspace(tmp_path)
    _patch_full_bootstrap_components_ok(monkeypatch)
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **_: CapabilityReport(
            profile="full",
            overall="unready",
            cli_docker_access="ready",
            manager_docker_access="daemon_unavailable",
            daemon_docker_access="daemon_unavailable",
            caddy_binary="ready",
            caddy_runtime="ready",
            caddy_owner="lwa_service_user",
            caddy_workspace_access="ready",
            gateway_access="ready",
            action="执行：lwa doctor --profile full 与 lwa setup --full --resume",
        ),
    )

    def fake_refresh(root, messages):  # noqa: ANN001, ANN202
        messages.append("触发 manager 能力重探未成功（继续按缓存验收）：connection refused")
        return False

    def no_await(root, **kwargs):  # noqa: ANN001, ANN202
        raise AssertionError("manager 重探未触发时不应等待 daemon 缓存")

    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._request_manager_capability_refresh",
        fake_refresh,
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._await_daemon_capability_ready",
        no_await,
    )

    result = run_full_bootstrap(
        platform="linux",
        yes=True,
        resume=True,
        workspace_root=tmp_path,
        runner=lambda *a, **k: _proc__host_bootstrap(0),
    )
    assert result.ok is False
    assert result.exit_code == 1
    assert any("触发 manager 能力重探未成功" in m for m in result.messages)
    # 失败明细仍列出真实阻塞字段（daemonDocker=daemon_unavailable）
    assert any("daemonDocker=daemon_unavailable" in m for m in result.messages)


def test_run_full_bootstrap_no_refresh_when_cli_docker_not_ready(
    monkeypatch, tmp_path: Path
) -> None:
    """issue #29：CLI 视角 Docker 也未就绪时不触发 manager 重探（真阻塞，非缓存陈旧）。"""
    from local_webpage_access.capability import CapabilityReport

    _write_minimal_workspace(tmp_path)
    _patch_full_bootstrap_components_ok(monkeypatch)
    monkeypatch.setattr(
        "local_webpage_access.capability.probe_docker_access_state",
        lambda: "daemon_unavailable",
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **_: CapabilityReport(
            profile="full",
            overall="unready",
            cli_docker_access="daemon_unavailable",
            manager_docker_access="daemon_unavailable",
            daemon_docker_access="daemon_unavailable",
            action="执行：lwa doctor --profile full 与 lwa setup --full --resume",
        ),
    )

    def no_refresh(root, messages):  # noqa: ANN001, ANN202
        raise AssertionError("CLI Docker 未就绪时不应触发 manager 重探")

    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap._request_manager_capability_refresh",
        no_refresh,
    )

    result = run_full_bootstrap(
        platform="linux",
        yes=True,
        resume=True,
        workspace_root=tmp_path,
        runner=lambda *a, **k: _proc__host_bootstrap(0),
    )
    assert result.ok is False
    assert result.exit_code == 1


def test_await_daemon_capability_ready(tmp_path: Path) -> None:
    """issue #29：daemon 缓存就绪立即返回；仍 pending 且有界超时后返回 False。"""
    from local_webpage_access.capability import CapabilityReport, write_capability_cache
    from local_webpage_access.host_bootstrap import _await_daemon_capability_ready

    write_capability_cache(
        tmp_path,
        "daemon",
        CapabilityReport(daemon_docker_access="ready", details={"role": "daemon"}),
    )
    assert _await_daemon_capability_ready(tmp_path, timeout=5.0, interval=0.01) is True

    write_capability_cache(
        tmp_path,
        "daemon",
        CapabilityReport(
            daemon_docker_access="daemon_unavailable", details={"role": "daemon"}
        ),
    )
    assert _await_daemon_capability_ready(tmp_path, timeout=0.0, interval=0.01) is False


def test_request_manager_capability_refresh_brackets_ipv6_host(
    tmp_path: Path, monkeypatch
) -> None:
    """BUG-628：managerHost=:: 时重探 URL 必须是 http://[::1]:port/...，不能是 ::1 裸字面。"""
    from types import SimpleNamespace

    from local_webpage_access.host_bootstrap import _request_manager_capability_refresh
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text("profile: full\n", encoding="utf-8")

    captured: dict[str, str] = {}

    def fake_urlopen(req, timeout=None):  # noqa: ANN001, ANN202
        captured["url"] = req.full_url
        raise AssertionError("stop-after-capture")

    monkeypatch.setattr(
        "local_webpage_access.config.load_config",
        lambda _ws: SimpleNamespace(managerHost="::", managerPort=17800),
    )
    monkeypatch.setattr("local_webpage_access.probe.urlopen_direct", fake_urlopen)

    messages: list[str] = []
    assert _request_manager_capability_refresh(tmp_path, messages) is False
    assert "url" in captured
    assert captured["url"].startswith("http://[::1]:17800/api/capability?refresh=true")
    assert "http://::1:" not in captured["url"]


# ---- merged from test_debian_docker_conflicts.py ----

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "src/local_webpage_access/scripts/install-docker-linux.sh"
)
_APT_CONFLICTS = (
    "docker.io",
    "docker-compose",
    "docker-compose-v2",
    "docker-doc",
    "podman-docker",
)
_CE_PACKAGES = (
    "docker-ce",
    "docker-ce-cli",
    "containerd.io",
    "docker-buildx-plugin",
    "docker-compose-plugin",
)
_UNRELATED = ("docker-unrelated", "docker-buildx-plugin", "docker-ce-cli", "containerd", "runc")


def _install_commands(family: str, installed: tuple[str, ...]) -> list[list[str]]:
    """执行真实 main/清理/安装函数，仅模拟系统探测和系统操作。"""
    source = _SCRIPT.read_text(encoding="utf-8")
    invocation = '\nmain "$@"\n'
    assert source.endswith(invocation), "必须先移除入口调用，避免执行真实系统操作"
    source = source.removesuffix(invocation)
    stubs = r"""
need_cmd() { :; }
ensure_sudo() { :; }
check_apt_pkg() { :; }
already_good() { return 1; }
detect_distro_family() { printf '%s\n%s\n' "$LWA_TEST_FAMILY" test-release; }
setup_apt_repo() { :; }
setup_dnf_repo() { :; }
write_daemon_mirrors() { :; }
start_docker() { :; }
add_user_to_docker_group() { :; }
verify_install() { :; }
run_sudo() {
  printf 'COMMAND'
  printf ' %s' "$@"
  printf '\n'
}
dpkg() {
  [[ "$1" == "--get-selections" ]] || return 99
  shift
  local pkg
  for pkg in "$@"; do
    case " $LWA_TEST_INSTALLED " in
      *" $pkg "*) printf '%s\tinstall\n' "$pkg" ;;
    esac
  done
}
rpm() {
  [[ "$1" == "-q" ]] || return 99
  case " $LWA_TEST_INSTALLED " in
    *" $2 "*) return 0 ;;
    *) return 1 ;;
  esac
}
main
"""
    result = subprocess.run(
        ["bash", "-s"],
        input=source + "\n" + stubs,
        env={
            **os.environ,
            # macOS Bash 3.2 在 UTF-8 locale 下可能把中文标点误并入变量名。
            "LC_ALL": "C",
            "LWA_TEST_FAMILY": family,
            "LWA_TEST_INSTALLED": " ".join(installed),
            "LWA_APT_PKG_BROKEN": "0",
        },
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [
        shlex.split(line.removeprefix("COMMAND "))
        for line in result.stdout.splitlines()
        if line.startswith(("COMMAND apt-get ", "COMMAND dnf "))
    ]


@pytest.mark.parametrize(
    "conflicts",
    [
        ("docker-cli", "docker-buildx"),
        ("docker-cli",),
        ("docker-buildx",),
        (*_APT_CONFLICTS, "docker-cli", "docker-buildx"),
        (),
    ],
    ids=["cli-and-buildx", "cli-only", "buildx-only", "all-conflicts", "no-conflicts"],
)
def test_debian_removes_installed_conflicts_before_ce(conflicts: tuple[str, ...]) -> None:
    commands = _install_commands("debian", (*conflicts, *_UNRELATED))
    expected = []
    if conflicts:
        expected.append(["apt-get", "remove", "-y", *conflicts])
    expected.append(["apt-get", "install", "-y", *_CE_PACKAGES])
    assert commands == expected


def test_ubuntu_keeps_original_apt_conflict_boundary() -> None:
    installed = (*_APT_CONFLICTS, "docker-cli", "docker-buildx", *_UNRELATED)
    assert _install_commands("ubuntu", installed) == [
        ["apt-get", "remove", "-y", *_APT_CONFLICTS],
        ["apt-get", "install", "-y", *_CE_PACKAGES],
    ]


def test_fedora_keeps_original_dnf_conflict_boundary() -> None:
    conflicts = ("docker-cli", "moby-engine", "podman-docker")
    installed = (*conflicts, "containerd", "runc", "docker-buildx", *_UNRELATED)
    assert _install_commands("fedora", installed) == [
        ["dnf", "remove", "-y", *conflicts],
        ["dnf", "install", "-y", *_CE_PACKAGES],
    ]


# ---- merged from test_install_docker_scripts.py ----

_SCRIPTS = Path(__file__).resolve().parents[2] / "src" / "local_webpage_access" / "scripts"
_LINUX = _SCRIPTS / "install-docker-linux.sh"
_MACOS = _SCRIPTS / "install-docker-macos.sh"


@pytest.mark.parametrize("path", [_LINUX, _MACOS], ids=["linux", "macos"])
def test_install_docker_script_exists_and_executable(path: Path) -> None:
    assert path.is_file(), f"missing {path}"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in text
    assert MIN_DOCKER_VERSION in text
    assert MIN_COMPOSE_VERSION in text


def test_linux_script_follows_official_ubuntu_apt_flow() -> None:
    text = _LINUX.read_text(encoding="utf-8")
    # 官方文档步骤关键词
    assert "https://docs.docker.com/engine/install/ubuntu/" in text
    assert "docker.sources" in text
    assert "docker-ce" in text
    assert "docker-ce-cli" in text
    assert "containerd.io" in text
    assert "docker-buildx-plugin" in text
    assert "docker-compose-plugin" in text
    assert "docker.io" in text  # 冲突包卸载
    apt = _bash_function(text, "uninstall_conflicts_apt")
    # BUG-945：Debian 13 把 CLI / buildx 拆成独立包，与 docker-ce-cli、
    # docker-buildx-plugin 抢同一路径。必须在安装 CE 前卸掉。
    assert "docker-cli" in apt
    assert "docker-buildx" in apt
    assert "docker-buildx-plugin" not in apt
    assert "podman-docker" in text
    # 阿里云默认包源
    assert "mirrors.aliyun.com/docker-ce" in text
    assert "--official" in text
    assert "registry-mirrors" in text


def test_linux_script_checks_apt_pkg() -> None:
    """BUG-203：预检 apt_pkg，避免 Python 3.13 宿主上 apt-get update 假死。"""
    text = _LINUX.read_text(encoding="utf-8")
    assert "check_apt_pkg" in text
    assert "import apt_pkg" in text
    assert "LWA_APT_PKG_BROKEN" in text
    assert "APT::Update::Post-Invoke" in text
    assert "apt_get()" in text
    # main 调用预检
    assert "check_apt_pkg" in text.split("main()")[1]


@pytest.mark.parametrize("path", [_LINUX, _MACOS], ids=["linux", "macos"])
def test_docker_scripts_default_registry_mirrors_nonempty(path: Path) -> None:
    """BUG-195：默认必须配置镜像拉取加速，不能空跳过。"""
    text = path.read_text(encoding="utf-8")
    assert "docker.m.daocloud.io" in text or "mirror.aliyuncs.com" in text
    # 默认非空；仅 none/- 才跳过
    assert "LWA_DOCKER_REGISTRY_MIRRORS:-" in text or "LWA_DOCKER_REGISTRY_MIRRORS-" in text
    assert "跳过 registry-mirrors" in text or "跳过 ~/.docker/daemon.json" in text
    # 跳过条件应是 none，而非默认空
    assert '== "none"' in text


def test_macos_script_uses_desktop_cask() -> None:
    text = _MACOS.read_text(encoding="utf-8")
    assert "brew install --cask docker" in text
    assert "registry-mirrors" in text
    assert ".docker/daemon.json" in text


def test_scripts_packaged_with_importlib_resources() -> None:
    root = files("local_webpage_access")
    scripts = root.joinpath("scripts")
    assert scripts.joinpath("install-docker-linux.sh").is_file()
    assert scripts.joinpath("install-docker-macos.sh").is_file()
    assert scripts.joinpath("install-caddy-linux.sh").is_file()
    assert scripts.joinpath("install-caddy-macos.sh").is_file()


def test_caddy_scripts_exist() -> None:
    from local_webpage_access.version_requirements import MIN_CADDY_VERSION

    for name in ("install-caddy-linux.sh", "install-caddy-macos.sh"):
        path = _SCRIPTS / name
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert "set -euo pipefail" in text
        assert MIN_CADDY_VERSION in text
        assert RECOMMENDED_CADDY_VERSION in text
        assert "verify_modules" in text

    linux_text = (_SCRIPTS / "install-caddy-linux.sh").read_text(encoding="utf-8")
    assert "tr '[:upper:]' '[:lower:]'" in linux_text
    assert "expected_sha" in linux_text


def test_caddy_linux_github_fallback_verifies_builtin_sha256() -> None:
    """BUG-1597：GitHub 回退默认强制校验内置官方 2.11.9 摘要。"""
    text = (_SCRIPTS / "install-caddy-linux.sh").read_text(encoding="utf-8")
    assert "default_caddy_tarball_sha256" in text
    assert "2.11.9:amd64" in text
    assert "2.11.9:arm64" in text
    assert "2.11.9:armv7" in text
    assert "5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb" in text
    assert "5e377cff994fc9362a6fcf695c53f226cfca3a3ef85bd3a3687cf252d6310165" in text
    assert "8c191dd2688c30dbe19793a0a3f532ede64547c5a70a47eebf7d8ab43a4d7514" in text
    assert 'if [[ -n "${LWA_CADDY_TARBALL_SHA256:-}" ]]' in text
    assert "未内置 Caddy" in text
    macos_text = (_SCRIPTS / "install-caddy-macos.sh").read_text(encoding="utf-8")
    assert "不固定为 2.11.9" in macos_text


def test_caddy_linux_guards_against_ubuntu_old_package() -> None:
    """BUG-209：Cloudsmith 未就绪时不得静默装 Ubuntu universe 旧包；需候选门禁 + GitHub 回退。"""
    text = (_SCRIPTS / "install-caddy-linux.sh").read_text(encoding="utf-8")
    assert "dl.cloudsmith.io/public/caddy/stable" in text
    assert "cloudsmith_candidate_ok" in text
    assert "apt-cache policy caddy" in text
    assert "install_via_github_release" in text
    assert "github.com/caddyserver/caddy/releases" in text
    assert "chmod o+r" in text
    assert "disable --now caddy.service" in text
    assert "refresh_apt_with_retry" in text
    # IMP-033 / BUG-231：already_good 路径也必须 disable 系统 caddy
    assert "仍检查并停用系统 caddy.service" in text
    assert "Full Profile 禁止与系统 Caddy 双托管" in text
    # 安装前必须确认候选 ≥ MIN，避免 apt 落到 universe 2.6.x
    assert "避免 apt 静默装上 Ubuntu universe 旧包" in text
    # curl 须带 -S，避免 -s 静默失败导致「无报错就回到 shell」
    assert "curl -1sSfL" in text


def test_linux_script_supports_debian_family_without_ubuntu_spoof() -> None:
    """IMP-036：Debian 走 /linux/debian，不得伪装成 Ubuntu 代号。"""
    text = _LINUX.read_text(encoding="utf-8")
    assert "detect_distro_family" in text
    assert "/linux/debian" in text or "linux/${family}" in text or "linux/${family}" in text
    assert "bookworm" in text
    # 不得在 Debian 分支写死 ubuntu apt 路径伪装
    assert "严禁把 Debian 伪装成 Ubuntu 代号" in text


def test_linux_script_rejects_debian_sid_and_ubuntu_non_lts() -> None:
    """BUG-261：安装脚本拒绝 Debian sid 与 Ubuntu 非 LTS。"""
    text = _LINUX.read_text(encoding="utf-8")
    assert "sid|unstable|testing" in text
    assert "die" in text
    assert "jammy|noble" in text
    assert "questing" not in text
    caddy = (_SCRIPTS / "install-caddy-linux.sh").read_text(encoding="utf-8")
    assert "LTS" in caddy
    assert "sid|unstable|testing" in caddy
    assert "jammy|noble" in caddy


def test_caddy_linux_script_accepts_debian() -> None:
    caddy = _SCRIPTS / "install-caddy-linux.sh"
    text = caddy.read_text(encoding="utf-8")
    assert "detect_distro_family" in text
    assert "Debian" in text or "debian" in text


def _bash_function(text: str, name: str) -> str:
    marker = f"{name}() {{"
    start = text.index(marker)
    collected: list[str] = []
    for line in text[start:].splitlines():
        collected.append(line)
        if line == "}":
            break
    return "\n".join(collected)


# Docker Fedora 官方冲突包清单：
# https://docs.docker.com/engine/install/fedora/#uninstall-old-versions
_FEDORA_OFFICIAL_CONFLICTS = (
    "docker",
    "docker-client",
    "docker-client-latest",
    "docker-common",
    "docker-latest",
    "docker-latest-logrotate",
    "docker-logrotate",
    "docker-selinux",
    "docker-engine-selinux",
    "docker-engine",
)


def test_linux_script_supports_fedora_dnf_flow() -> None:
    """Fedora：dnf 仓库直写（不依赖 config-manager 插件）+ rpm 导入 GPG key。"""
    text = _LINUX.read_text(encoding="utf-8")
    assert "https://docs.docker.com/engine/install/fedora/" in text
    assert "fedora)" in text
    assert "need_cmd dnf" in text
    assert "/etc/yum.repos.d/docker-ce.repo" in text
    assert "rpm --import" in text
    assert "dnf install -y" in text
    assert "moby-engine" in text  # Fedora 冲突包卸载（docker.io 是 Debian 系的）
    assert "dnf remove -y" in text
    # 阿里云镜像对 fedora 同样生效（$releasever/$basearch 由 dnf 展开）
    assert '\\$releasever' in text
    assert '\\$basearch' in text


def test_fedora_uninstall_follows_official_conflict_list() -> None:
    """BUG-622：Fedora 冲突包须严格采用官方清单；不得默认卸 containerd/runc。"""
    import re

    text = _LINUX.read_text(encoding="utf-8")
    fn = _bash_function(text, "uninstall_conflicts_fedora")
    for pkg in _FEDORA_OFFICIAL_CONFLICTS:
        assert pkg in fn, f"漏掉官方冲突包 {pkg}"
    # 已证明必要的发行版兼容包（注释须说明理由）
    assert "moby-engine" in fn
    assert "podman-docker" in fn
    code_lines = [
        ln for ln in fn.splitlines() if ln.strip() and not ln.lstrip().startswith("#")
    ]
    code = "\n".join(code_lines)
    # Fedora 43/44 将 CLI 拆成可独立显式安装的 docker-cli 子包；它直接拥有
    # /usr/bin/docker，不能依赖删除 moby-engine 时的依赖清理来顺带移除。
    assert re.search(r"(?<![\w-])docker-cli(?![\w-])", code) is not None
    assert "containerd" not in code
    assert re.search(r"(?<![\w-])runc(?![\w-])", code) is None
    # 已安装冲突包的卸载失败不得被 || true 吞掉
    assert re.search(r"dnf remove[^\n]*\|\|\s*true", fn) is None


def test_linux_script_fedora_window_synced_with_platform_support() -> None:
    """Fedora 允许窗口须与 platform_support.SUPPORTED_FEDORA_RELEASES 一致。"""
    from local_webpage_access.platform_support import SUPPORTED_FEDORA_RELEASES

    releases = sorted(SUPPORTED_FEDORA_RELEASES)
    docker = _LINUX.read_text(encoding="utf-8")
    caddy = (_SCRIPTS / "install-caddy-linux.sh").read_text(encoding="utf-8")
    for script, name in ((docker, "docker"), (caddy, "caddy")):
        assert "|".join(str(r) for r in releases) in script, f"{name} 脚本 Fedora 窗口不同步"
        for ver in releases:
            assert f"低于最低要求 {releases[0]}" in script or str(ver) in script


def test_caddy_linux_script_supports_fedora() -> None:
    """Fedora：dnf 官方仓库优先，GitHub Release 二进制兜底；拒绝 Rawhide。"""
    text = (_SCRIPTS / "install-caddy-linux.sh").read_text(encoding="utf-8")
    assert "install_via_dnf" in text
    assert "dnf install -y caddy" in text
    assert "rawhide" in text
    assert "install_via_github_release" in text  # 兜底路径发行版无关


def test_linux_daemon_json_invalid_aborts_instead_of_empty_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-332：既有 daemon.json 非法 JSON 时必须中止，不得清空重建。"""
    daemon = tmp_path / "daemon.json"
    daemon.write_text("{not-json: true, keep: me}\n", encoding="utf-8")
    original = daemon.read_text(encoding="utf-8")

    # 抽取脚本内嵌 Python，替换目标路径后执行
    text = _LINUX.read_text(encoding="utf-8")
    start = text.index("import json, os, pathlib, shutil, stat, tempfile")
    end = text.index("tmp_path.replace(path)", start) + len("tmp_path.replace(path)")
    snippet = text[start:end]
    snippet = snippet.replace(
        'path = pathlib.Path("/etc/docker/daemon.json")',
        f"path = pathlib.Path({str(daemon)!r})",
    )

    monkeypatch.setenv("MIRRORS_CSV", "https://example.invalid/mirror")
    with pytest.raises(SystemExit) as ei:
        exec(snippet, {"__name__": "__main__"})  # noqa: S102 — 回归脚本内嵌逻辑
    assert ei.value.code  # 非空消息 / 非零
    assert "无法解析" in str(ei.value)
    assert daemon.read_text(encoding="utf-8") == original
    assert not daemon.with_suffix(".json.bak-lwa").exists()


# ---- merged from test_imp068_ubuntu2204_bootstrap.py ----

REPO_ROOT = Path(__file__).resolve().parents[2]

# 发行版自带的 python3 低于 3.13，仓库里也没有 python3.13 包。
NO_PY313 = [
    ("ubuntu", "22.04"),
    ("ubuntu", "24.04"),  # BUG-1037：noble 只带 3.12，apt 索引里没有 python3.13
    ("debian", "12"),
    ("fedora", "40"),
]
# 发行版自带的 python3 已满足 ≥ 3.13。注意各发行版的默认主版本不同：
# Ubuntu 24.10/25.x 是 3.13，26.04（resolute）是 3.14；Debian 13 是 3.13；
# Fedora 41/42 是 3.13，43/44 是 3.14。指引不能写死 python3.13（BUG-1041）。
PY313_PLUS = [
    ("ubuntu", "24.10", "3.13"),
    ("ubuntu", "26.04", "3.14"),
    ("debian", "13", "3.13"),
    ("fedora", "43", "3.14"),
    ("fedora", "44", "3.14"),
]


def _proc__imp068_ubuntu2204_bootstrap(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _force_linux_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试机可能是 macOS；发行版分流只在 linux 分支生效，故固定平台。"""
    monkeypatch.setattr(setup_mod, "detect_platform", lambda: "linux")


def _runner(args: Sequence[str]) -> subprocess.CompletedProcess:
    """让 docker/caddy/node 都报「未安装」，把关注点收敛到 python 提示。"""
    return _proc__imp068_ubuntu2204_bootstrap(127, stderr="not found")


def _python_hint(distro: tuple[str | None, str | None]) -> str:
    report = run_setup(static_gateway="builtin", runner=_runner, distro=distro)
    item = next(i for i in report.items if i.name == "python")
    return item.install_hint


# ---- 068.02：setup 的 Python 建议按发行版分流 --------------------------------


@pytest.mark.parametrize(("distro_id", "version"), NO_PY313)
def test_python_hint_without_py313_package_points_to_uv(distro_id: str, version: str) -> None:
    hint = _python_hint((distro_id, version))
    assert "apt install python3.13" not in hint, f"{distro_id} {version} 仓库没有 python3.13"
    assert "dnf install python3.13" not in hint
    assert "uv" in hint, "无 python3.13 包时应给出 uv 路径"
    assert "--seed" in hint, "uv venv 必须带 --seed，否则后续 update 的 pip 链会断"
    assert ".venv/bin/python -m pip" in hint, "须给出可自证的 pip 预检命令"


@pytest.mark.parametrize(("distro_id", "version", "_py_ver"), PY313_PLUS)
def test_python_hint_for_modern_distro_uses_system_interpreter(
    distro_id: str, version: str, _py_ver: str
) -> None:
    """默认 python3 已 ≥ 3.13 时，直接用系统解释器建 venv，不装指定小版本包。

    BUG-1041：Ubuntu 26.04 自带 3.14、仓库里没有 python3.13，
    任何写死 ``python3.13`` 的安装建议在那里都装不上。
    """
    hint = _python_hint((distro_id, version))
    assert "python3 -m venv" in hint, "应给出与版本无关的建 venv 命令"
    assert "apt install python3.13" not in hint
    assert "dnf install python3.13" not in hint
    assert "python3.13-venv" not in hint
    assert "uv" in hint or "pyenv" in hint, "仍应给出 uv/pyenv 备选路径"


def test_python_hint_unknown_distro_is_conservative() -> None:
    hint = _python_hint((None, None))
    assert "apt install python3.13" not in hint
    assert "dnf install python3.13" not in hint
    assert "uv" in hint


def test_ubuntu_2204_hint_explains_why_apt_is_not_viable() -> None:
    hint = _python_hint(("ubuntu", "22.04"))
    assert "22.04" in hint, "提示应点名具体发行版版本，方便用户判断"
    assert "3.10" in hint, "应说明 22.04 自带的是 3.10"


def test_ubuntu_derivative_label_preserves_actual_distro_name() -> None:
    from local_webpage_access.python_bootstrap import (
        distro_label,
        linux_python_install_hint,
    )

    assert distro_label(("linuxmint", "22")) == "Linux Mint 22"
    assert distro_label(("pop", "22.04")) == "Pop!_OS 22.04"
    pop_hint = linux_python_install_hint(("pop", "22.04"))
    assert "Pop!_OS 22.04" in pop_hint
    assert "Ubuntu 22.04" not in pop_hint
    # Mint 22 的 VERSION_ID 不是 Ubuntu 版本号，应走保守未知分支而非误用其它版本结论
    mint_hint = linux_python_install_hint(("linuxmint", "22"))
    assert "python3 -V" in mint_hint
    assert "Ubuntu 22" not in mint_hint


def test_format_renders_distro_aware_python_hint() -> None:
    """渲染路径（非 OK 项才打印安装指引）同样不能出现不可执行的 apt 指令。"""
    item = setup_mod.SetupItem(
        name="python",
        status="fail",
        message="Python 3.10.12 低于 ≥ 3.13",
        required="Python ≥ 3.13",
        install_hint=setup_mod._python_install_hint("linux", ("ubuntu", "22.04")),
    )
    text = format_setup_report(setup_mod.SetupReport(platform="linux", items=[item]))
    assert "apt install python3.13" not in text
    assert "--seed" in text


# ---- 068.04：参考脚本按发行版给出可执行路径 ----------------------------------


def test_linux_script_ubuntu_2204_has_no_unusable_apt() -> None:
    script = render_setup_script("linux", distro=("ubuntu", "22.04"))
    assert "sudo apt install python3.13" not in script
    assert "python3.13-venv" not in script
    assert "uv venv --seed" in script
    assert ".venv/bin/python -m pip --version" in script


def test_linux_script_with_py313_package_may_use_apt() -> None:
    """默认 python3 已 ≥ 3.13 的发行版走包管理器，但包名必须与版本无关。"""
    script = render_setup_script("linux", distro=("ubuntu", "24.10"))
    assert "apt install python3-venv" in script
    assert "python3 -m venv .venv" in script


def test_linux_script_never_auto_executes_uv_installer() -> None:
    """068.e：参考脚本只给可审阅步骤，installer 必须保持注释/未执行。"""
    for distro in (("ubuntu", "22.04"), ("ubuntu", "24.04"), (None, None)):
        script = render_setup_script("linux", distro=distro)
        for line in script.splitlines():
            stripped = line.strip()
            if "astral.sh/uv/install.sh" in stripped:
                assert stripped.startswith("#"), (
                    f"uv installer 不得在参考脚本里自动执行：{stripped!r}"
                )


def test_render_setup_script_default_linux_smoke() -> None:
    """不传 distro 时仍返回可用脚本（按宿主 /etc/os-release 分流）。"""
    assert "#!/usr/bin/env bash" in render_setup_script("linux")
    assert "Docker Engine" in render_setup_script("linux")


# ---- 068.05：pip / update 闭环静态断言 ---------------------------------------


def test_readme_quickstart_activates_venv_before_workspace_cd() -> None:
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for heading, next_heading in (
        ("## Quick start", "## Everyday operations"),
        ("## 快速开始", "## 常用操作"),
    ):
        section = text.split(heading, 1)[1].split(next_heading, 1)[0]
        activated = section.index("source .venv/bin/activate")
        initialized = section.index("lwa init --workspace")
        changed_directory = section.index("cd ~/lwa-workspace")
        assert activated < initialized < changed_directory


def test_bootstrap_docs_use_seeded_venv_and_absolute_pip_check() -> None:
    """README 与装配指南必须先给 uv 引导，再给 --seed 与绝对 pip 自证。"""
    for rel in ("README.md", "docs/operations-playbook.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "uv venv --seed" in text, f"{rel} 缺少 `uv venv --seed` 引导"
        assert ".venv/bin/python -m pip --version" in text, (
            f"{rel} 缺少 `.venv/bin/python -m pip --version` 自证步骤"
        )
        assert ".venv/bin/lwa" in text, f"{rel} 缺少 venv 内 lwa 的绝对入口"


def test_bootstrap_docs_do_not_recommend_apt_python313() -> None:
    """`apt install python3.13` 只能出现在「为什么行不通」的说明里，不能是推荐命令。"""
    warning_markers = ("没有", "失败", "不要", "不能", "不存在")
    for rel in ("README.md", "docs/operations-playbook.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if "apt install python3.13" not in line:
                continue
            assert any(marker in line for marker in warning_markers), (
                f"{rel}:{lineno} 把 Ubuntu 22.04 不可执行的 apt 命令当成建议：{line.strip()!r}"
            )
            assert not line.lstrip().startswith("sudo apt"), (
                f"{rel}:{lineno} 出现可直接复制的 sudo apt 安装 python3.13"
            )


def test_setup_host_skill_covers_seeded_venv() -> None:
    skill = (
        REPO_ROOT / "src/local_webpage_access/skills/lwa-setup-host-environment/SKILL.md"
    ).read_text(encoding="utf-8")
    assert "--seed" in skill
    assert ".venv/bin/python -m pip" in skill


def test_update_path_reuses_interpreter_pip() -> None:
    """update 用当前解释器的 -m pip，故 venv 必须带 pip 模块（--seed）。"""
    source = (REPO_ROOT / "src/local_webpage_access/updater.py").read_text(encoding="utf-8")
    assert '"-m", "pip"' in source, "update 的 pip install 必须走当前解释器的 -m pip"


def test_hint_platform_keeps_wsl_on_linux_guidance(monkeypatch) -> None:
    """WSL 复用 Linux 指引，发行版信息同样生效。"""
    monkeypatch.setattr(setup_mod, "detect_platform", lambda: "wsl")
    monkeypatch.setattr(setup_mod, "detect_distro_identity", lambda: ("ubuntu", "22.04"))
    report = run_setup(static_gateway="builtin", runner=_runner)
    hint = next(i for i in report.items if i.name == "python").install_hint
    assert "apt install python3.13" not in hint
    assert "--seed" in hint

# ---- BUG-1037：Ubuntu 24.04（noble）仓库没有 python3.13 -----------------------


def test_ubuntu_2404_script_has_no_apt_python313() -> None:
    """noble 只带 3.12，3.13 从 24.10 才有；参考脚本不能给 apt 安装命令。"""
    script = render_setup_script("linux", distro=("ubuntu", "24.04"))
    assert "sudo apt install python3.13" not in script
    assert "python3.13-venv" not in script
    assert "uv python install 3.13" in script


def test_ubuntu_2404_hint_points_to_uv() -> None:
    hint = _python_hint(("ubuntu", "24.04"))
    assert "apt install python3.13" not in hint
    assert "uv" in hint
    assert "3.12" in hint, "应说明 24.04 自带的是 3.12"


# ---- BUG-1038：命令必须钉住 3.13，并给出 uv 的 PATH 引导 ----------------------


def test_bootstrap_docs_pin_python313() -> None:
    """宿主的 .python-version 或更新的系统解释器会抢走 uv 的选择。"""
    for rel in ("README.md", "docs/operations-playbook.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "--python 3.13" in text, f"{rel} 的 uv venv 未钉 --python 3.13"


def test_reference_scripts_pin_python313() -> None:
    for distro in (("ubuntu", "22.04"), ("ubuntu", "24.10"), (None, None)):
        script = render_setup_script("linux", distro=distro)
        assert "--python 3.13" in script, f"{distro} 参考脚本未钉 --python 3.13"


def test_bootstrap_docs_explain_uv_path() -> None:
    """uv installer 装到 ~/.local/bin，新 shell 里未必能直接敲 `uv`。"""
    for rel in ("README.md", "docs/operations-playbook.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert ".local/bin" in text, f"{rel} 未说明 uv 装在 ~/.local/bin 及如何加进 PATH"


def test_setup_host_skill_pins_python313() -> None:
    skill = (
        REPO_ROOT / "src/local_webpage_access/skills/lwa-setup-host-environment/SKILL.md"
    ).read_text(encoding="utf-8")
    assert "--python 3.13" in skill
    assert ".local/bin" in skill


# ---- BUG-1039：包管理器分支也要先建 venv -------------------------------------


def test_package_manager_script_creates_venv_before_use() -> None:
    for distro in (("ubuntu", "24.10"), ("debian", "13"), ("fedora", "43")):
        script = render_setup_script("linux", distro=distro)
        created = max(script.find("uv venv"), script.find("-m venv"))
        used = script.find(".venv/bin/")
        assert created != -1, f"{distro} 参考脚本从未创建 venv"
        assert used != -1
        assert created < used, f"{distro} 参考脚本先用了 .venv/bin/ 才创建 venv"


def test_uv_branch_also_creates_venv_before_use() -> None:
    script = render_setup_script("linux", distro=("ubuntu", "22.04"))
    assert script.find("uv venv") < script.find(".venv/bin/")
    assert "--seed" in script


# ---- BUG-1040：doctor 的低版本提示要按发行版给 --------------------------------


def test_doctor_python_suggestion_is_distro_aware() -> None:
    from local_webpage_access.doctor import check_python_version

    result = check_python_version(version_info=(3, 10, 12), distro=("ubuntu", "22.04"))
    assert result.status == "fail"
    suggestion = result.suggestion or ""
    assert "uv" in suggestion
    assert "--seed" in suggestion
    assert "sudo apt install python3.13" not in suggestion


def test_doctor_python_suggestion_keeps_package_manager_on_modern_distro() -> None:
    """默认 3.13 的发行版：直接用系统解释器，不点名某个小版本的包（BUG-1041）。"""
    from local_webpage_access.doctor import check_python_version

    result = check_python_version(version_info=(3, 10, 12), distro=("debian", "13"))
    suggestion = result.suggestion or ""
    assert "python3 -m venv" in suggestion
    assert "apt install python3.13" not in suggestion
    assert "uv" in suggestion or "pyenv" in suggestion


def test_doctor_python_ok_path_unchanged() -> None:
    from local_webpage_access.doctor import check_python_version

    result = check_python_version(version_info=(3, 13, 18), distro=("ubuntu", "22.04"))
    assert result.status == "ok"


# ---- BUG-1041：Ubuntu 26.04 自带 3.14，仓库里没有 python3.13 -------------------


def test_ubuntu_2604_script_uses_its_own_python() -> None:
    """"24.10 之后都有 python3.13" 的假设在 26.04（resolute）不成立。"""
    script = render_setup_script("linux", distro=("ubuntu", "26.04"))
    assert "3.14" in script, "26.04 自带的 python3 是 3.14，应点名实际版本"
    assert "python3.13-venv" not in script
    assert "python3 -m venv .venv" in script


def test_ubuntu_2604_hint_uses_its_own_python() -> None:
    hint = _python_hint(("ubuntu", "26.04"))
    assert "3.14" in hint
    assert "apt install python3.13" not in hint
    assert "python3.13-venv" not in hint


def test_fedora_43_does_not_install_python313() -> None:
    script = render_setup_script("linux", distro=("fedora", "43"))
    assert "dnf install python3.13" not in script
    assert "3.14" in script


def test_fedora_44_uses_system_python_and_dnf() -> None:
    script = render_setup_script("linux", distro=("fedora", "44"))
    assert "自带的 python3 已是 3.14" in script
    assert "sudo dnf install python3-pip" in script
    assert "python3 -m venv .venv" in script
    assert "sudo apt install python3-venv" not in script


def test_unknown_version_uses_known_package_manager() -> None:
    script = render_setup_script("linux", distro=("fedora", "99"))
    assert "sudo dnf install python3-pip" in script
    assert "python3-venv" not in script


def test_unknown_distro_does_not_assume_debian_packages() -> None:
    for distro in (("arch", "2026.11"), (None, None)):
        script = render_setup_script("linux", distro=distro)
        assert "sudo apt install python3-venv" not in script
        assert "本发行版的包管理器" in script


@pytest.mark.parametrize(("distro_id", "version", "_py_ver"), PY313_PLUS)
def test_modern_distro_script_hardcodes_no_minor_version(
    distro_id: str, version: str, _py_ver: str
) -> None:
    """指引里出现的包名必须与具体小版本无关，否则下个发行版就会再次装不上。"""
    script = render_setup_script("linux", distro=(distro_id, version))
    for line in script.splitlines():
        if line.lstrip().startswith("#") and ("apt install" in line or "dnf install" in line):
            assert "python3.13-venv" not in line, line
            assert "pip install python3.13" not in line, line


def test_docs_do_not_promise_python313_on_2410_plus() -> None:
    """文档也不能再写「24.10+ 自带 python3.13」——26.04 就是反例。"""
    for rel in (
        "README.md",
        "docs/operations-playbook.md",
        "src/local_webpage_access/skills/lwa-setup-host-environment/SKILL.md",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "python3 -m venv" in text, f"{rel} 缺少与版本无关的建 venv 命令"
        for lineno, line in enumerate(text.splitlines(), 1):
            if "24.10+" in line:
                # 允许提「老发行版装不上 python3.13」，不允许声称新版发行版自带它。
                assert "自带 python3.13" not in line and "自带 `python3.13`" not in line, (
                    f"{rel}:{lineno} 仍声称 24.10+ 自带 python3.13：{line.strip()!r}"
                )
                assert "3.14" in line or "默认" in line, (
                    f"{rel}:{lineno} 应说明各发行版默认主版本不同：{line.strip()!r}"
                )


def test_readme_quickstart_activates_venv_before_workspace_commands() -> None:
    """无全局 lwa 时，快速入门必须在切到工作区前激活 venv（BUG-1043）。

    安装步骤用 ``.venv/bin/lwa`` 绝对入口；但下一节的 ``lwa init --workspace``
    是裸命令，且切换目录后相对 ``.venv/bin`` 也失效。中英文两段都必须自己
    含激活步骤，不能靠另一段或新 shell 的 PATH。
    """
    lines = (REPO_ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    for idx, line in enumerate(lines):
        if "lwa init --workspace" not in line:
            continue
        block_start = max((i for i in range(idx) if lines[i].startswith("## ")), default=0)
        block = "\n".join(lines[block_start:idx])
        assert "source .venv/bin/activate" in block, (
            f"README 第 {idx + 1} 行调用裸 lwa，但本段此前没有激活 venv"
        )


def test_macos_script_uses_version_check_and_venv_entries() -> None:
    """BUG-1048：macOS 参考脚本不能只看 python3 是否存在，也不能裸调 lwa。

    装了 Xcode CLT 的 Mac 自带 /usr/bin/python3（3.9），命令存在性检查会跳过
    brew 安装，随后用 3.9 建环境；脚本又从未建 venv，最后的裸 lwa setup
    在无全局 lwa 的机器上必然 command not found。
    """
    script = render_setup_script("macos")
    assert "sys.version_info >= (3, 13)" in script
    assert "command -v python3" not in script
    assert ".venv/bin/python -m pip install -e ." in script
    assert ".venv/bin/lwa setup" in script
    assert "\nlwa setup" not in script
    assert "\npython3 -m pip install -e ." not in script


def test_linux_script_guards_missing_venv_before_verification() -> None:
    """BUG-1049：创建 venv 属于参考步骤，验证段必须给明确提示而非 No such file。"""
    for distro in (("ubuntu", "22.04"), ("ubuntu", "24.10"), ("fedora", "99")):
        script = render_setup_script("linux", distro=distro)
        assert "[ ! -x .venv/bin/python ]" in script
        assert "请先按上面的 Python 段创建 venv" in script
        assert "[ -x .venv/bin/lwa ]" in script


def test_windows_script_does_not_recommend_bare_pip() -> None:
    """BUG-1050：Windows/WSL 参考脚本也必须走 seed venv，而不是裸 pip。"""
    script = render_setup_script("windows")
    assert "uv venv --seed --python 3.13 .venv" in script
    assert ".venv/bin/python -m pip install -e ." in script
    assert "（在 WSL 内）pip install -e ." not in script


# ---- merged from test_bug667_673.py ----

def _container_manifest(iid: str = "demo") -> InstanceManifest:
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
        entry=EntryConfig(install="pip install .", start="uvicorn main:app"),
    )


def test_fill_missing_bind_version_does_not_mutate_or_clobber_child(
    workspace: Workspace,
) -> None:
    """BUG-667：父进程 write_state 不得把子进程新 bind 覆写成盘上旧值。"""
    from local_webpage_access.daemon import DaemonState, write_state, state_path
    from local_webpage_access.version_info import fill_missing_bind_version

    path = state_path(workspace)
    write_state(
        workspace,
        DaemonState(
            enabled=True,
            pid=1,
            bind_version="V0.8.16",
            bind_revision="aaa111aaa111",
        ),
    )
    parent = DaemonState(enabled=True, pid=1)
    payload = fill_missing_bind_version(parent, path)
    assert payload["bind_version"] == "V0.8.16"
    assert parent.bind_version is None
    assert parent.bind_revision is None

    write_state(workspace, parent)
    write_state(
        workspace,
        DaemonState(
            enabled=True,
            pid=42,
            bind_version="V0.8.17",
            bind_revision="bbb222bbb222",
        ),
    )
    parent.pid = 42
    write_state(workspace, parent)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["bind_version"] == "V0.8.17"
    assert data["bind_revision"] == "bbb222bbb222"
    assert parent.bind_version is None


def test_persist_circuit_skips_deleted_manifest_and_merges_latest(
    workspace: Workspace,
) -> None:
    """BUG-668：熔断落盘持锁、不复活已删实例，且不覆盖盘上其它字段。"""
    from local_webpage_access.reconcile_circuit import persist_circuit, record_failure

    iid = "gone"
    workspace.ensure_app_dirs(iid)
    path = workspace.app_manifest_path(iid)
    live = _container_manifest(iid)
    live.deploymentFingerprints = {"sourceHash": "abc"}
    live.save(path)

    stale = InstanceManifest.load(path)
    stale.deploymentFingerprints = None
    record_failure(stale)
    persist_circuit(workspace, iid, stale)
    merged = InstanceManifest.load(path)
    assert merged.consecutiveReconcileFailures == 1
    assert merged.deploymentFingerprints == {"sourceHash": "abc"}

    snapshot = InstanceManifest.load(path)
    record_failure(snapshot)
    path.unlink()
    persist_circuit(workspace, iid, snapshot)
    assert not path.is_file()


def test_node_toolchain_retries_distinct_tarball_urls(workspace: Workspace) -> None:
    """BUG-670：Node tarball 各次尝试必须换 host，不能三次同一 URL。"""
    from local_webpage_access.dockerfile_templates import generate_dockerfile

    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "package.json").write_text(
        '{"name":"app","dependencies":{}}', encoding="utf-8"
    )
    manifest = _container_manifest("api")
    content = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    urls = set()
    for token in content.replace("\\\n", " ").split():
        if "node-v24.22.1-linux-" in token and "http" in token:
            urls.add(token.strip('"'))
    assert len(urls) >= 2
    apt_runs = [line for line in content.splitlines() if "apt-get" in line]
    tarball_runs = [line for line in content.splitlines() if "node-v24.22.1-linux-" in line]
    assert apt_runs
    assert tarball_runs
    assert all("node-v24.22.1-linux-" not in line for line in apt_runs)
    assert "nodeDistBase" in content


def test_doctor_probe_none_is_unknown_not_ok(workspace: Workspace, monkeypatch) -> None:
    """BUG-671：探测异常不得整项假绿。"""
    from local_webpage_access import doctor as doctor_mod

    monkeypatch.setattr(
        doctor_mod,
        "_service_observed_running",
        lambda name, ws, config: None,
    )
    result = check_service_version_drift(workspace, default_config())
    assert result.status == STATUS_WARN
    assert "未知" in result.message
    assert result.status != STATUS_OK


def test_read_manager_health_version_uses_bound_host(
    workspace: Workspace, monkeypatch
) -> None:
    """BUG-671：manager 健康探测复用 _health_check_host，不用写死 127.0.0.1。"""
    from local_webpage_access import doctor as doctor_mod
    from local_webpage_access.manager_service import ManagerState
    from local_webpage_access.ports import format_http_host

    cfg = default_config()
    cfg.managerHost = "::"
    cfg.managerPort = 17800
    monkeypatch.setattr(
        "local_webpage_access.manager_service.read_state",
        lambda ws: ManagerState(enabled=True, pid=1, host="::", port=17800),
    )
    seen: list[str] = []

    class _Resp:
        def read(self) -> bytes:
            return b'{"version":"V0.8.16","ok":true}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(url, timeout=2.0):
        seen.append(url)
        return _Resp()

    monkeypatch.setattr("local_webpage_access.probe.urlopen_direct", fake_open)
    version = doctor_mod._read_manager_health_version(workspace, cfg)
    assert version == "V0.8.16"
    assert seen
    assert format_http_host("::1") in seen[0]
    assert "127.0.0.1" not in seen[0]


def test_bind_process_revision_is_fixed_length(monkeypatch) -> None:
    """BUG-673：git --short 变长时仍归一成 12 位，避免同提交误报漂移。"""
    from local_webpage_access import version_info

    monkeypatch.setattr(version_info, "_repo_root", lambda: "/tmp/lwa")

    class _Result:
        returncode = 0
        stdout = "abcdef1234567\n"

    monkeypatch.setattr(
        version_info.subprocess,
        "run",
        lambda *a, **k: _Result(),
    )
    rev = version_info.bind_process_revision()
    assert rev == "abcdef123456"
    assert version_info.revisions_equivalent("abcdef123456", "abcdef1234567") is True
    assert version_info.revisions_equivalent("abcdef123456", "ffffffff0000") is False


def test_retry_at_uses_local_timezone() -> None:
    """BUG-673：熔断下次重试时间按本地时区落盘。"""
    from local_webpage_access.reconcile_circuit import record_failure

    manifest = _container_manifest()
    record_failure(manifest)
    until = manifest.reconcileNextRetryAt
    assert until
    dt = datetime.fromisoformat(until)
    assert dt.tzinfo is not None
    assert dt.utcoffset() == datetime.now().astimezone().utcoffset()


def test_inspect_state_swallows_status_errors(workspace, registry, monkeypatch) -> None:
    """BUG-673：inspect_state 在 status() 抛错时返回空 dict。"""
    from local_webpage_access.docker_runtime import DockerError, DockerRuntime

    monkeypatch.setattr(
        DockerRuntime,
        "status",
        lambda self, iid: (_ for _ in ()).throw(DockerError("boom")),
    )
    ins = DockerRuntime(workspace, registry).inspect_state("api")
    assert ins == {}


def test_probe_context_keeps_build_log_when_logs_fail(
    workspace, registry, monkeypatch
) -> None:
    """BUG-673：logs() 失败不得丢掉 build_log。"""
    from local_webpage_access import hosting
    from local_webpage_access.docker_runtime import DockerRuntime

    class _Boom(DockerRuntime):
        def status(self, instance_id):
            return SimpleNamespace(state="restarting", container_id="c1")

        def inspect_state(self, instance_id):
            return {"exit_code": 1, "oom_killed": False, "restart_count": 2}

        def logs(self, instance_id, tail=80):
            raise RuntimeError("logs unavailable")

    monkeypatch.setattr(hosting, "DockerRuntime", _Boom)
    extra = hosting._container_probe_context(workspace, registry, "api")
    assert extra.get("build_log")
    assert extra["build_log"].endswith("logs/build.log")


def test_restart_clears_reconcile_circuit(
    workspace: Workspace, registry, config, monkeypatch
) -> None:
    """BUG-672：lwa restart 成功路径必须清熔断。"""
    from local_webpage_access import lifecycle
    from local_webpage_access.reconcile_circuit import MANUAL_THRESHOLD, record_failure

    iid = "demo"
    workspace.ensure_app_dirs(iid)
    manifest = _container_manifest(iid)
    # 本例验证已部署实例重启清熔断；pending 实例应被 BUG-915 门禁拒绝。
    manifest.status = Status.RUNNING
    for _ in range(MANUAL_THRESHOLD):
        record_failure(manifest)
    assert manifest.reconcileCircuitManual is True
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)

    monkeypatch.setattr(
        "local_webpage_access.hosting.stop_instance", lambda *a, **k: None
    )
    # S2-01：deployed 路径改走 stop_or_abort，直接打桩跳过真实 Docker 停止。
    monkeypatch.setattr(
        "local_webpage_access.hosting.stop_or_abort", lambda *a, **k: None
    )
    # S2-04：restart 先做收敛指纹决策，打桩为「无变化」走 stop+start 路径。
    monkeypatch.setattr(
        "local_webpage_access.lifecycle._deployed_action",
        lambda *a, **k: ("none", []),
    )
    monkeypatch.setattr(
        "local_webpage_access.hosting.start_container",
        lambda ws, cfg, reg, instance_id: InstanceManifest.load(
            ws.app_manifest_path(instance_id)
        ),
    )
    monkeypatch.setattr(
        "local_webpage_access.lifecycle._is_deployed_container", lambda m: True
    )
    monkeypatch.setattr("local_webpage_access.lifecycle._sync_alias_port", lambda *a, **k: None)

    result = lifecycle.restart_instance(workspace, config, registry, iid)
    assert result.reconcileCircuitManual is False
    assert result.consecutiveReconcileFailures == 0
    disk = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert disk.reconcileCircuitManual is False


# ---- merged from test_bug766_768_bootstrap.py ----

def _proc__bug766_768_bootstrap(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


# ---- BUG-766：忽略 SIGTERM 的子进程持 stdout 时不得永久挂起 -------------------


def test_script_runner_reaps_group_held_by_term_ignoring_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """父进程响应 TERM 退出、子进程忽略 TERM 并持有 stdout 时，
    runner 仍须按进程组是否仍存在强制收尾，并在总预算内返回。"""
    monkeypatch.setattr(host_bootstrap, "_SCRIPT_KILL_GRACE", 0.1)
    pidfile = tmp_path / "child.pid"
    child = (
        "import signal,time,os,pathlib;"
        "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
        f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid()));"
        "time.sleep(30)"
    )
    leader = (
        "import subprocess,sys,time;"
        f"subprocess.Popen([sys.executable,'-c',{child!r}]);"
        "time.sleep(30)"
    )
    started = time.monotonic()
    result = host_bootstrap._default_subprocess_run([sys.executable, "-c", leader], timeout=0.5)
    elapsed = time.monotonic() - started

    assert elapsed < 10, "总时限到期后应强制收尾进程组，而不是永久挂起在 stdout EOF"
    assert result.returncode != 0
    assert "超过总时限" in result.stdout
    child_pid = int(pidfile.read_text(encoding="utf-8"))

    def _child_alive() -> bool:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            return False
        return True

    deadline = time.monotonic() + 5
    while _child_alive():
        if time.monotonic() >= deadline:
            pytest.fail("返回后子进程仍在，进程组未收尾")
        time.sleep(0.05)


def test_script_runner_success_path_unchanged(tmp_path: Path) -> None:
    """自然完成的脚本仍按退出码与输出返回，不触发强制收尾。"""
    script = tmp_path / "ok.sh"
    script.write_text("echo hello\n", encoding="utf-8")
    result = host_bootstrap._default_subprocess_run(["bash", str(script)], timeout=20)
    assert result.returncode == 0
    assert "hello" in result.stdout


def test_script_runner_early_eof_waits_for_natural_completion(tmp_path: Path) -> None:
    """stdout 提前 EOF（进程关闭输出但继续静默工作）时，runner 须在剩余预算内
    等待自然完成，不得提前终止尚未到期的进程组。"""
    marker = tmp_path / "done"
    script = (
        "import os,time,pathlib;"
        "os.close(1);"
        "time.sleep(0.5);"
        f"pathlib.Path({str(marker)!r}).write_text('done', encoding='utf-8')"
    )
    started = time.monotonic()
    result = host_bootstrap._default_subprocess_run([sys.executable, "-c", script], timeout=10)
    elapsed = time.monotonic() - started
    assert result.returncode == 0
    assert elapsed < 10
    assert marker.read_text(encoding="utf-8") == "done"


def test_script_runner_timeout_message_keeps_subsecond_precision(tmp_path: Path) -> None:
    """亚秒级超时的提示消息不得因 ``:.0f`` 格式化成「0s」（生产预算 1800s 不受影响）。"""
    result = host_bootstrap._default_subprocess_run(
        [sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.2
    )
    assert result.returncode != 0
    assert "超过总时限 0.2s" in result.stdout


# ---- BUG-767：日志初始化失败不得泄漏已启动的安装进程 ---------------------------


def test_script_runner_log_init_failure_starts_no_installer(tmp_path: Path) -> None:
    """``logs`` 被同名普通文件占用时 mkdir/open 失败，安装进程不得已启动。"""
    logs_blocker = tmp_path / "logs"
    logs_blocker.write_text("occupied", encoding="utf-8")
    pidfile = tmp_path / "installer.pid"
    script = (
        "import os,time,pathlib;"
        f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid()));"
        "time.sleep(30)"
    )
    with pytest.raises(OSError):
        host_bootstrap._default_subprocess_run(
            [sys.executable, "-c", script],
            timeout=5,
            log_path=logs_blocker / "bootstrap.log",
        )
    time.sleep(0.5)
    assert not pidfile.exists(), "日志初始化失败时不得残留安装进程"


def test_script_runner_log_write_failure_reaps_whole_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-778：日志运行中写入失败（ENOSPC）走异常路径时，须按进程组是否存活收尾；
    leader 已退出、同组子进程继续输出也不得泄漏。"""
    real_open = Path.open
    log_path = tmp_path / "failing.log"

    class _FailingLog:
        def __init__(self, fh):  # noqa: ANN001
            self.fh = fh

        def write(self, value):  # noqa: ANN001, ANN202
            raise OSError(28, "No space left on device")

        def flush(self) -> None:
            self.fh.flush()

        def close(self) -> None:
            self.fh.close()

    def failing_open(path, *a, **kw):  # noqa: ANN001, ANN002, ANN202
        fh = real_open(path, *a, **kw)
        return _FailingLog(fh) if path == log_path else fh

    leader_pidfile = tmp_path / "leader.pid"
    child_pidfile = tmp_path / "child.pid"
    child_code = (
        "import os,time,pathlib;"
        f"pathlib.Path({str(child_pidfile)!r}).write_text(str(os.getpid()));"
        'time.sleep(.4); print("child output",flush=True); time.sleep(30)'
    )
    leader_code = (
        "import os,subprocess,sys,pathlib;"
        f"pathlib.Path({str(leader_pidfile)!r}).write_text(str(os.getpid()));"
        f"subprocess.Popen([sys.executable,'-c',{child_code!r}]);"
    )
    monkeypatch.setattr(Path, "open", failing_open)
    with pytest.raises(OSError, match="No space left"):
        host_bootstrap._default_subprocess_run(
            [sys.executable, "-c", leader_code], timeout=10, log_path=log_path
        )
    child_pid = int(child_pidfile.read_text(encoding="utf-8"))
    pgid = int(leader_pidfile.read_text(encoding="utf-8"))

    def _child_alive() -> bool:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            return False
        return True

    deadline = time.monotonic() + 5
    while _child_alive():
        if time.monotonic() >= deadline:
            pytest.fail("日志写入异常返回后同组子进程仍未被清理")
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.killpg(pgid, 0)


# ---- BUG-768：sudo 预认证按安装项目限定平台 ------------------------------------


def _patch_full_install_env(
    monkeypatch: pytest.MonkeyPatch,
    plan: list[InstallPlanItem],
) -> tuple[list, list]:
    monkeypatch.setattr(host_bootstrap, "plan_full_install", lambda **_: plan)
    monkeypatch.setattr(
        host_bootstrap,
        "detect_docker_engine",
        lambda **_: DockerEngineState("ok", MIN_DOCKER_VERSION),
    )
    sudo_calls: list = []
    script_calls: list = []
    monkeypatch.setattr(
        host_bootstrap,
        "_sudo_preflight",
        lambda: sudo_calls.append(1) and None,
    )
    return sudo_calls, script_calls


def test_macos_caddy_only_plan_skips_sudo_preflight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """macOS Caddy 脚本用普通用户 brew 安装，不得被 sudo 预检提前拒绝。"""
    plan = [
        InstallPlanItem(
            "caddy",
            host_bootstrap.resolve_install_script("caddy", "macos"),
            "caddy=missing",
        )
    ]
    sudo_calls, script_calls = _patch_full_install_env(monkeypatch, plan)
    monkeypatch.setattr(
        host_bootstrap,
        "_default_subprocess_run",
        lambda cmd, **_: script_calls.append(cmd) or _proc__bug766_768_bootstrap(1, stderr="install failed"),
    )
    result = run_full_bootstrap(platform="macos", yes=True, workspace_root=tmp_path)
    assert sudo_calls == []
    assert len(script_calls) == 1
    assert result.ok is False
    assert any("脚本失败" in m for m in result.messages)


def test_linux_plan_still_preflights_sudo_and_blocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Linux 安装脚本确需 sudo：预检拒绝时不得执行安装脚本。"""
    plan = [
        InstallPlanItem(
            "docker",
            host_bootstrap.resolve_install_script("docker", "linux"),
            "docker=missing",
        )
    ]
    sudo_calls: list = []
    script_calls: list = []
    monkeypatch.setattr(host_bootstrap, "plan_full_install", lambda **_: plan)
    monkeypatch.setattr(
        host_bootstrap,
        "detect_docker_engine",
        lambda **_: DockerEngineState("missing"),
    )
    def fake_preflight() -> str:
        sudo_calls.append(1)
        return "安装需要 sudo 权限，但当前为非交互环境"

    monkeypatch.setattr(host_bootstrap, "_sudo_preflight", fake_preflight)
    monkeypatch.setattr(
        host_bootstrap,
        "_default_subprocess_run",
        lambda cmd, **_: script_calls.append(cmd) or _proc__bug766_768_bootstrap(0),
    )
    result = run_full_bootstrap(platform="linux", yes=True, workspace_root=tmp_path)
    assert len(sudo_calls) == 1
    assert script_calls == []
    assert result.ok is False
    assert any("sudo" in m for m in result.messages)


def test_linux_plan_runs_script_after_sudo_ok(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Linux 安装脚本预检通过后正常执行。"""
    plan = [
        InstallPlanItem(
            "caddy",
            host_bootstrap.resolve_install_script("caddy", "linux"),
            "caddy=outdated",
        )
    ]
    sudo_calls, script_calls = _patch_full_install_env(monkeypatch, plan)
    monkeypatch.setattr(
        host_bootstrap,
        "_default_subprocess_run",
        lambda cmd, **_: script_calls.append(cmd) or _proc__bug766_768_bootstrap(1, stderr="install failed"),
    )
    result = run_full_bootstrap(platform="linux", yes=True, workspace_root=tmp_path)
    assert len(sudo_calls) == 1
    assert len(script_calls) == 1
    assert result.ok is False


def test_visibility_log_redaction_follows_imported_fragments_only(tmp_path: Path) -> None:
    """BUG-1604：新模型忽略不再加载的旧文件，仍检查主文件及实际引用。"""
    from local_webpage_access.caddy_logging import render_global_log_options
    from local_webpage_access.config import Config

    ws = Workspace(tmp_path / "ws with spaces")
    for folder in (ws.static_sites, ws.static_aliases):
        folder.mkdir(parents=True, exist_ok=True)
    config = Config(visibility={})
    main = ws.static_gateway / "Caddyfile"
    base = "{\n" + render_global_log_options() + "\n}\n"
    legacy = ":18000 {\n\tlog {\n\t\tformat json\n\t}\n}\n"
    stale = ws.static_sites / "stale.conf"
    active = ws.static_aliases / "active.conf"
    stale.write_text(legacy, encoding="utf-8")
    active.write_text(legacy, encoding="utf-8")
    main.write_text(base + "# import sites/*.conf\n", encoding="utf-8")
    assert check_caddy_log_redaction(ws, config).status == STATUS_OK
    assert stale.read_text(encoding="utf-8") == legacy
    for ref in (f"`{active.as_posix()}`", '"aliases/*.conf" # active'):
        main.write_text(base + f"import {ref}\n", encoding="utf-8")
        result = check_caddy_log_redaction(ws, config)
        assert result.status == STATUS_WARN
        assert "active.conf" in result.detail and "stale.conf" not in result.detail
    active.write_text("import ../sites/stale.conf\n", encoding="utf-8")
    result = check_caddy_log_redaction(ws, config)
    assert result.status == STATUS_WARN and "stale.conf" in result.detail
    main.write_text(base + legacy, encoding="utf-8")
    result = check_caddy_log_redaction(ws, config)
    assert result.status == STATUS_WARN
    assert "Caddyfile" in result.detail and "stale.conf" not in result.detail


# ---- W16.3 / M40：探测异常、未知、不适用与汇总一致性 ------------------------


def test_only_verified_check_result_counts_as_passed() -> None:
    unknown = CheckResult("x", "unknown", "无法核实", unknown_reason="超时")
    skip = CheckResult("y", STATUS_SKIP, "不适用")
    assert unknown.passed is False
    assert skip.passed is False
    assert CheckResult("z", STATUS_OK, "ok").passed is True
    d = unknown.to_dict()
    assert d["unknownReason"] == "超时"


def test_caddy_health_registry_listing_failure_is_unknown(env, monkeypatch) -> None:
    ws, config, reg = env
    config.staticGateway = "caddy"
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=True)
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    runner = _runner_from_map({("caddy", "validate"): _proc(0, stdout="valid")})
    monkeypatch.setattr(
        reg,
        "list_route_hosts",
        lambda: (_ for _ in ()).throw(PermissionError("permission denied")),
    )
    monkeypatch.setattr(reg, "list_instances", lambda: [])
    r = check_caddy_health(ws, config, runner=runner, registry=reg)
    assert r.status == "unknown"
    assert r.status != STATUS_OK
    assert "权限不足" in r.message
    assert r.unknown_reason and "权限不足" in r.unknown_reason
    assert r.passed is False


def test_caddy_health_registry_instance_timeout_is_unknown(env, monkeypatch) -> None:
    ws, config, reg = env
    config.staticGateway = "caddy"
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=True)
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    runner = _runner_from_map({("caddy", "validate"): _proc(0, stdout="valid")})
    monkeypatch.setattr(reg, "list_route_hosts", lambda: {})
    monkeypatch.setattr(
        reg,
        "list_instances",
        lambda: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(["registry"], 1)
        ),
    )
    r = check_caddy_health(ws, config, runner=runner, registry=reg)
    assert r.status == "unknown"
    assert "超时" in r.message
    assert r.unknown_reason and "超时" in r.unknown_reason


@pytest.mark.parametrize(
    ("mode", "needle"),
    [("timeout", "超时"), ("missing", "缺少工具"), ("permission", "权限不足")],
)
def test_caddy_health_validate_probe_failure_is_unknown(env, monkeypatch, mode, needle) -> None:
    ws, config, _reg = env
    config.staticGateway = "caddy"
    _patch_static_gateway(monkeypatch, ws, backend="caddy", admin_alive=True)
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(":8080 {}\n")
    if mode == "timeout":
        def runner(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 1)
    elif mode == "missing":
        runner = _runner_from_map(
            {("caddy", "validate"): _proc(127, stderr="caddy: command not found")}
        )
    else:
        runner = _runner_from_map(
            {("caddy", "validate"): _proc(1, stderr="permission denied")}
        )
    r = check_caddy_health(ws, config, runner=runner)
    assert r.status == "unknown"
    assert needle in r.message
    assert r.unknown_reason and needle in r.unknown_reason
    assert "validate 通过" not in r.message


@pytest.mark.parametrize(
    ("mode", "needle"),
    [("timeout", "超时"), ("missing", "缺少工具"), ("permission", "权限不足")],
)
def test_restart_resilience_docker_probe_failure_is_unknown(
    workspace__doctor_service_checks,
    config__doctor_service_checks,
    monkeypatch,
    tmp_path,
    mode,
    needle,
) -> None:
    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    backend = _FakeBackend({"daemon"}, tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: True)

    if mode == "timeout":
        def runner(args, **kwargs):
            raise subprocess.TimeoutExpired(args, 1)
    elif mode == "missing":
        def runner(args, **kwargs):
            return _proc__doctor_service_checks(127)
    else:
        def runner(args, **kwargs):
            raise PermissionError("permission denied")
    monkeypatch.setattr("local_webpage_access.doctor._default_runner", runner)

    result = check_restart_resilience(
        workspace__doctor_service_checks, config__doctor_service_checks
    )
    assert result.status == "unknown"
    assert result.status != STATUS_OK
    assert needle in result.message
    assert result.unknown_reason and needle in result.unknown_reason
    assert result.passed is False


def test_restart_resilience_inspect_probe_failure_is_unknown(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: _FakeBackend(set(), tmp_path))
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: True)

    def runner(args, **kwargs):
        if args[:2] == ["docker", "ps"]:
            return _proc__doctor_service_checks(0, "lwa-v1\n")
        raise subprocess.TimeoutExpired(args, 1)

    monkeypatch.setattr("local_webpage_access.doctor._default_runner", runner)
    result = check_restart_resilience(
        workspace__doctor_service_checks, config__doctor_service_checks
    )
    assert result.status == "unknown"
    assert "lwa-v1" in result.message and "超时" in result.message


def test_restart_resilience_service_manager_probe_failure_is_unknown(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch, tmp_path
) -> None:
    backend = _FakeBackend({"daemon"}, tmp_path / "units")
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: backend)
    monkeypatch.setattr(asm, "linger_enabled", lambda **k: True)
    monkeypatch.setattr(
        backend,
        "is_enabled",
        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("systemctl timed out")),
    )
    monkeypatch.setattr(
        "local_webpage_access.doctor._default_runner", _docker_runner({"lwa-v1": "unless-stopped"})
    )
    result = check_restart_resilience(
        workspace__doctor_service_checks, config__doctor_service_checks
    )
    assert result.status == "unknown"
    assert "超时" in result.message
    assert result.unknown_reason and "超时" in result.unknown_reason


def test_restart_resilience_unsupported_platform_is_skip_not_pass(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch
) -> None:
    monkeypatch.setattr(
        asm,
        "detect_platform",
        lambda: (_ for _ in ()).throw(asm.AutostartError("当前平台不支持自启动")),
    )
    result = check_restart_resilience(
        workspace__doctor_service_checks, config__doctor_service_checks
    )
    assert result.status == STATUS_SKIP
    assert result.passed is False
    assert "不支持" in (result.detail or "")


def test_service_runtime_state_probe_exception_is_unknown(
    workspace__doctor_service_checks, config__doctor_service_checks, monkeypatch
) -> None:
    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access import gateway_service, manager_service

    _write_state(workspace__doctor_service_checks, "daemon.json", {"enabled": True})
    monkeypatch.setattr(
        daemon_mod,
        "is_running",
        lambda ws: (_ for _ in ()).throw(PermissionError("permission denied")),
    )
    monkeypatch.setattr(manager_service, "is_running", lambda ws, cfg: False)
    monkeypatch.setattr(gateway_service, "is_gateway_running", lambda ws, cfg: False)
    result = check_service_runtime_state(
        workspace__doctor_service_checks, config__doctor_service_checks
    )
    assert result.status == "unknown"
    assert "权限不足" in result.message
    assert result.unknown_reason and "权限不足" in result.unknown_reason
    assert result.passed is False


def test_summary_and_cli_json_keep_unknown_reasons(env, monkeypatch) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from local_webpage_access.doctor import DoctorReport

    ws, _config, _reg = env
    report = DoctorReport(
        checks=[
            CheckResult("ok_item", STATUS_OK, "正常"),
            CheckResult(
                "docker",
                "unknown",
                "docker 探测超时（退出码 124）",
                unknown_reason="docker 探测超时（退出码 124）",
            ),
            CheckResult("wsl", STATUS_SKIP, "不适用平台"),
        ]
    )
    text = format_report(report)
    assert "0 已核实通过" not in text or "1 已核实通过" in text
    assert "1 未知" in text
    assert "未核实原因" in text
    assert "docker 探测超时（退出码 124）" in text
    assert report.summary_dict()["counts"] == {
        "ok": 1,
        "warn": 0,
        "fail": 0,
        "unknown": 1,
        "skip": 1,
    }
    assert report.summary_dict()["notApplicable"] == ["wsl"]

    monkeypatch.setattr("local_webpage_access.doctor.run_doctor", lambda *a, **k: report)
    from types import SimpleNamespace

    monkeypatch.setattr(
        "local_webpage_access.platform_support.collect_platform_support_report",
        lambda **k: SimpleNamespace(
            supported=True,
            reasons=[],
            platform="linux",
            wsl_version=None,
            distro_id="ubuntu",
            distro_version="24.04",
            action="",
            to_dict=lambda: {"supported": True, "reasons": []},
        ),
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **k: SimpleNamespace(to_dict=lambda: {"overall": "ready"}),
    )
    monkeypatch.chdir(ws.root)
    runner = CliRunner()
    res_json = runner.invoke(app, ["doctor", "--json"])
    import json as _json

    payload = _json.loads(res_json.stdout)
    assert payload["overall"] == "unknown"
    assert payload["summary"]["counts"]["unknown"] == 1
    assert payload["unknownReasons"][0]["reason"] == "docker 探测超时（退出码 124）"
    assert payload["checks"][1]["unknownReason"] == "docker 探测超时（退出码 124）"

    res_human = runner.invoke(app, ["doctor"])
    assert "未知/未核实原因" in res_human.stdout
    assert "docker 探测超时（退出码 124）" in res_human.stdout
