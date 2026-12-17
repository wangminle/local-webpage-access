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
    runner = _runner_from_map({("caddy", "version"): _proc(0, stdout="v2.10.0\n")})
    r = check_caddy(config, runner=runner)
    assert r.status == STATUS_OK


def test_check_caddy_missing_warns_and_falls_back(env, monkeypatch) -> None:
    """默认 caddy 缺失时运行时会降级 builtin，doctor 只能告警。"""
    _ws, config, _reg = env
    config.staticGateway = "caddy"
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: None)

    r = check_caddy(config, runner=_failing_runner)

    assert r.status == STATUS_WARN
    assert "builtin" in r.message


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
    assert names.get("caddy_health") == "warn"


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
    """staticGateway=caddy 但 PATH 无 caddy（shutil.which=None）→ WARN，不污染 stdout。"""
    ws, config, _reg = env
    config.staticGateway = "caddy"
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda name: None)
    r = check_caddy_health(ws, config, runner=_failing_runner)
    assert r.status == STATUS_WARN
    assert "builtin" in r.message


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
    entry_port = config.staticGatewayPort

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
    entry = int(config.staticGatewayPort)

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
    entry = int(config.staticGatewayPort)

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


def test_base_image_readiness_skip_when_docker_unavailable(env) -> None:
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    r = check_base_image_readiness(ws, runner=_failing_runner)
    assert r.status == STATUS_SKIP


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


def test_base_image_readiness_warn_when_docker_info_unreadable(env) -> None:
    """docker info 读取失败不假绿：WARN 并说明未能读取加速配置。"""
    ws, _config, _reg = env
    _seed_container_dockerfile(ws)
    mapping = _docker_ok_runner()
    mapping[("docker", "image", "inspect")] = _proc(1, stderr="No such image\n")
    mapping[("docker", "info")] = _proc(1, stderr="boom")
    r = check_base_image_readiness(ws, runner=_runner_from_map(mapping))
    assert r.status == STATUS_WARN
    assert "未能读取" in r.message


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
