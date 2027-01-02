"""静态网关测试（WBS-09）。

builtin 模式会真实启动 ``python -m http.server`` 子进程，
因此 enable/disable/health_check 是端到端集成测试。
"""

from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path

import sys

import pytest

from local_webpage_access.config import Config
from local_webpage_access.errors import GatewayError
from local_webpage_access.paths import Workspace
from local_webpage_access.static_gateway import StaticGateway

# ---- merged imports ----
import getpass
from local_webpage_access.admin_port import LEGACY_ADMIN_PORT
from local_webpage_access.admin_port import _candidate_ports
from local_webpage_access.admin_port import admin_address
from local_webpage_access.admin_port import admin_base
from local_webpage_access.admin_port import ensure_admin_port
from local_webpage_access.admin_port import read_admin_port
from local_webpage_access.config import load_config
from local_webpage_access.updater import migrate_config_defaults

# BUG-121：本模块单测会走真实 _reload_once/caddy_start（subprocess 已 mock），需放行。
pytestmark = pytest.mark.usefixtures("_allow_caddy_admin_for_unit_tests")


@pytest.fixture()
def _allow_caddy_admin_for_unit_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_ALLOW_CADDY_ADMIN", "1")
    # BUG-783：隔离宿主机真实 :2019——caddy_start/caddy_stop 现会对 legacy admin
    # 做迁移探测（只读 GET + lsof），不得因真实网关在线而走入迁移分支。
    monkeypatch.setattr(
        StaticGateway, "_legacy_admin_alive", lambda self, **_k: False
    )


@pytest.fixture()
def workspace(workspace_root: Path) -> Workspace:
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    return ws


@pytest.fixture()
def gateway(workspace: Workspace) -> StaticGateway:
    # 强制 builtin 后端：builtin enable/disable/health 用例依赖真实 http.server
    # 子进程与 pid/gateway.log。默认 Config() 的 staticGateway=caddy，在装了
    # caddy 的机器上 detect_backend() 会返回 caddy 走 reload 路径，使这些用例
    # 非确定性地失败。caddy 专属行为由各用例自建 Config 或 monkeypatch 覆盖。
    return StaticGateway(workspace, Config(staticGateway="builtin"))


def _free_port() -> int:
    s = socket.socket()
    s.bind(("0.0.0.0", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---- 配置生成 --------------------------------------------------------------


def test_generate_site_config_writes_file(gateway: StaticGateway, workspace: Workspace) -> None:
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    path = gateway.generate_site_config("demo", 18001, root)
    assert path.is_file()
    content = path.read_text(encoding="utf-8")
    assert ":18001" in content
    assert "file_server" in content
    assert str(root).replace("\\", "/") in content


def test_generate_site_config_includes_access_log(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """IMP-028：直连端口站点写入共享 access log，供浏览量按端口归属。"""
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    assert "log {" in content
    assert "format json" not in content
    assert "format filter {" in content
    assert "wrap json" in content
    assert "delete token" in content
    assert "request>headers>X-Lwa-Token delete" in content
    assert "request>headers>Referer delete" in content
    assert str(workspace.logs / "static-access.log").replace("\\", "/") in content


def test_generate_site_config_redacts_legacy_template_log(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    tpl_dir = workspace.templates / "static"
    tpl_dir.mkdir(parents=True)
    (tpl_dir / "caddy_site.conf.tpl").write_text(
        ":{host_port} {{\n\troot * {root}\n\tfile_server\n"
        "\tlog {{\n\t\tformat json\n\t}}\n}}\n",
        encoding="utf-8",
    )
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    assert "format json" not in content
    assert "format filter {" in content
    assert "delete token" in content


def test_generate_site_config_precompressed_enabled_and_default_off(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    assert "precompressed" not in content
    assert "\tfile_server\n" in content

    gateway.generate_site_config("demo", 18001, root, precompressed=True)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    assert "file_server {\n\t\tprecompressed br zstd gzip\n\t}" in content
    assert "encode gzip" in content


def test_generate_site_config_precompressed_injected_into_legacy_template(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    tpl_dir = workspace.templates / "static"
    tpl_dir.mkdir(parents=True)
    (tpl_dir / "caddy_site.conf.tpl").write_text(
        ":{host_port} {{\n\troot * {root}\n\tfile_server\n\tencode gzip\n}}\n",
        encoding="utf-8",
    )
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root, precompressed=True)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    assert "file_server {" in content
    assert "precompressed br zstd gzip" in content
    assert "encode gzip" in content


# ---- BUG-861：前端 SPA 站点注入 try_files history 路由回退 --------------------


def test_generate_site_config_spa_fallback_injects_try_files(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """SPA 站点（spa_fallback=True）生成 try_files {path} {path}/ /index.html 回退。"""
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root, spa_fallback=True)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    assert "try_files {path} {path}/ /index.html" in content
    # 回退指令必须在 file_server 之前
    assert content.index("try_files") < content.index("file_server")


def test_generate_site_config_pure_static_has_no_try_files(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """纯静态站（默认 spa_fallback=False）保持裸 file_server：缺失文件仍 404。"""
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    assert "try_files" not in content
    assert "file_server" in content


def test_generate_site_config_spa_fallback_injected_into_legacy_template(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """旧工作区/自定义模板无 {spa_fallback_block} 占位符时兜底注入 try_files。"""
    tpl_dir = workspace.templates / "static"
    tpl_dir.mkdir(parents=True)
    (tpl_dir / "caddy_site.conf.tpl").write_text(
        ":{host_port} {{\n\troot * {root}\n\tfile_server\n\tencode gzip\n}}\n",
        encoding="utf-8",
    )
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root, spa_fallback=True)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    assert "try_files {path} {path}/ /index.html" in content
    assert content.index("try_files") < content.index("file_server")


def test_generate_site_config_repo_template_comments_not_expanded(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """评审 P1：仓库模板注释里的占位符曾被 str.format 一并替换——spa_fallback
    多行块撑破注释成为顶层 Caddyfile 内容，caddy adapt 解析失败、站点启用与
    网关重载均失败。用仓库真实模板渲染后：站点块之前只允许注释/空行，
    try_files 恰好出现一次且在 file_server 之前。"""
    import local_webpage_access.static_gateway as sg

    repo_tpl = Path(sg.__file__).parent / "templates" / "static" / "caddy_site.conf.tpl"
    tpl_dir = workspace.templates / "static"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    (tpl_dir / "caddy_site.conf.tpl").write_text(
        repo_tpl.read_text(encoding="utf-8"), encoding="utf-8"
    )
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root, spa_fallback=True)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    lines = content.splitlines()
    site_start = next(i for i, line in enumerate(lines) if line.startswith(":18001"))
    for line in lines[:site_start]:
        assert line.startswith("#") or not line.strip(), f"注释被占位符撑破: {line!r}"
    assert sum(1 for line in lines if line.strip().startswith("try_files")) == 1


def test_enable_passes_spa_fallback_to_site_config(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """enable(spa_fallback=True) 落盘的站点配置带 try_files 回退。"""
    monkeypatch.setattr(
        StaticGateway, "_start_builtin", lambda self, iid, port, root, **kw: None
    )
    monkeypatch.setattr(StaticGateway, "_stop_live_builtin_if_any", lambda self, iid: None)
    monkeypatch.setattr(StaticGateway, "_wait_until_healthy", lambda self, port: True)
    monkeypatch.setattr(StaticGateway, "_clear_stale_static_pid", lambda self, iid: None)
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.enable("demo", 18001, root, wait_health=False, spa_fallback=True)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    assert "try_files {path} {path}/ /index.html" in content


def test_remove_site_config(gateway: StaticGateway, workspace: Workspace) -> None:
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)
    assert gateway.site_config_path("demo").exists()
    gateway.remove_site_config("demo")
    assert not gateway.site_config_path("demo").exists()


# ---- 回归测试：BUG-003 ----------------------------------------------------
#
# BUG-003：detect_backend 此前只看 caddy 可执行文件，完全忽略 config.staticGateway。


def test_detect_backend_builtin_config_forces_builtin(workspace: Workspace, monkeypatch) -> None:
    """BUG-003：staticGateway=builtin 时即使环境装了 caddy 也必须用 builtin。"""
    # 假装 caddy 存在
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.shutil.which", lambda name: "/usr/bin/caddy"
    )
    gw = StaticGateway(workspace, Config(staticGateway="builtin"))
    assert gw.detect_backend() == "builtin"


def test_detect_backend_caddy_config_falls_back_when_missing(
    workspace: Workspace, monkeypatch
) -> None:
    """BUG-238：default 档配置 caddy 但缺二进制时保持 builtin 兼容兜底。"""
    monkeypatch.setattr("local_webpage_access.static_gateway.shutil.which", lambda name: None)
    gw = StaticGateway(workspace, Config(staticGateway="caddy"))
    assert gw.detect_backend() == "builtin"


def test_detect_backend_full_profile_fails_when_caddy_missing(
    workspace: Workspace, monkeypatch
) -> None:
    """BUG-238：Full Profile 仍严格要求 Caddy。"""
    from local_webpage_access.errors import GatewayError

    monkeypatch.setattr("local_webpage_access.static_gateway.shutil.which", lambda name: None)
    gw = StaticGateway(workspace, Config(profile="full", staticGateway="caddy"))
    with pytest.raises(GatewayError, match="禁止降级"):
        gw.detect_backend()


def test_detect_backend_ignores_unready_full_setup_state(workspace: Workspace, monkeypatch) -> None:
    """BUG-305：Full 安装未验收成功时不得提前启用严格 Caddy 模式。"""
    from local_webpage_access.capability import save_profile_state

    save_profile_state(
        workspace.root,
        {"profile": "full", "overall": "unready", "completedSteps": []},
    )
    monkeypatch.setattr("local_webpage_access.static_gateway.shutil.which", lambda name: None)

    assert (
        StaticGateway(workspace, Config(profile="default", staticGateway="caddy")).detect_backend()
        == "builtin"
    )


def test_ensure_caddy_running_rejects_foreign_admin(workspace: Workspace, monkeypatch) -> None:
    """IMP-033：admin 在线但非本工作区 pid → ensure 失败（owner mismatch）。"""
    gw = StaticGateway(workspace, Config(staticGateway="caddy"))
    monkeypatch.setattr(gw, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(
        gw,
        "inspect_caddy_owner",
        lambda: {
            "owner": "system_caddy",
            "process_user": "caddy",
            "pid": None,
            "workspace_match": False,
            "admin_alive": True,
            "runtime": "owner_mismatch",
        },
    )
    assert gw.ensure_caddy_running() is False


def test_inspect_caddy_owner_fails_closed_when_process_user_unknown(
    workspace: Workspace, monkeypatch
) -> None:
    """BUG-249：PID 存活但进程用户不可读时不得误认 LWA Caddy。"""
    gw = StaticGateway(workspace, Config(staticGateway="caddy"))
    gw.caddy_pid_path().parent.mkdir(parents=True, exist_ok=True)
    gw.caddy_pid_path().write_text("987654\n", encoding="utf-8")
    monkeypatch.setattr(gw, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gw, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(gw, "_process_user_for_pid", lambda pid: None)

    owner = gw.inspect_caddy_owner()
    assert owner["process_user"] is None
    assert owner["owner"] == "unknown"
    assert owner["runtime"] == "owner_mismatch"


def test_inspect_caddy_owner_uses_ps_fallback_when_no_proc(
    workspace: Workspace, monkeypatch
) -> None:
    """BUG-252：无 /proc 时通过 _process_user_for_pid（ps）识别所有者。"""
    import getpass

    gw = StaticGateway(workspace, Config(staticGateway="caddy"))
    gw.caddy_pid_path().parent.mkdir(parents=True, exist_ok=True)
    gw.caddy_pid_path().write_text("424242\n", encoding="utf-8")
    monkeypatch.setattr(gw, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gw, "_pid_alive", lambda pid: True)
    me = getpass.getuser()
    monkeypatch.setattr(gw, "_process_user_for_pid", lambda pid: me)

    owner = gw.inspect_caddy_owner()
    assert owner["process_user"] == me
    assert owner["owner"] == "lwa_service_user"
    assert owner["runtime"] == "ready"


def test_process_user_for_pid_ps_path(monkeypatch) -> None:
    """BUG-252：非 Linux 路径走 ps -o user=。"""
    calls: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = "alice\n"

    def fake_run(cmd, **kwargs):  # noqa: ANN001, ANN003
        calls.append(list(cmd))
        return _Result()

    monkeypatch.setattr("local_webpage_access.static_gateway.sys.platform", "darwin")
    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.run", fake_run)
    user = StaticGateway._process_user_for_pid(12345)
    assert user == "alice"
    assert calls and calls[0][:3] == ["ps", "-o", "user="]
    assert "-p" in calls[0] and "12345" in calls[0]


def test_process_user_for_pid_windows_uses_invoke_cim_method(monkeypatch) -> None:
    """BUG-255：Windows 必须 Invoke-CimMethod -MethodName GetOwner，禁止 .GetOwner()。"""
    calls: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = "Alice\n"

    def fake_run(cmd, **kwargs):  # noqa: ANN001, ANN003
        calls.append(list(cmd))
        return _Result()

    monkeypatch.setattr("local_webpage_access.static_gateway.sys.platform", "win32")
    monkeypatch.setattr(
        "local_webpage_access.platform_detect.subprocess_hidden_kwargs",
        lambda: {},
    )
    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.run", fake_run)
    user = StaticGateway._process_user_for_pid(4242)
    assert user == "Alice"
    assert calls, "应调用 powershell"
    command = " ".join(calls[0])
    assert "Invoke-CimMethod" in command
    assert "GetOwner" in command
    assert ".GetOwner()" not in command


def test_detect_backend_caddy_config_uses_caddy_when_present(
    workspace: Workspace, monkeypatch
) -> None:
    """BUG-003：配置 caddy 且 caddy 存在 → caddy。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.shutil.which", lambda name: "/usr/bin/caddy"
    )
    gw = StaticGateway(workspace, Config(staticGateway="caddy"))
    assert gw.detect_backend() == "caddy"


# ---- builtin enable/disable/health（真实子进程）----------------------------


def test_enable_starts_builtin_and_health_passes(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    public = workspace.app_public("demo")
    public.mkdir(parents=True)
    (public / "index.html").write_text("<html>hi</html>")

    port = _free_port()
    try:
        gateway.enable("demo", port, public, wait_health=True)
        assert gateway.is_enabled("demo") is True
        assert gateway.health_check(port) is True
        # pid 文件存在
        assert gateway._read_pid("demo") is not None
        # gateway.log 有内容
        log_file = workspace.app_logs("demo") / "gateway.log"
        assert log_file.is_file()
    finally:
        gateway.disable("demo")


def test_disable_stops_builtin(gateway: StaticGateway, workspace: Workspace) -> None:
    public = workspace.app_public("demo")
    public.mkdir(parents=True)
    (public / "index.html").write_text("<html>hi</html>")
    port = _free_port()
    gateway.enable("demo", port, public)
    try:
        assert gateway.health_check(port) is True
    finally:
        gateway.disable("demo")
    # disable 后端口不再服务
    assert gateway.health_check(port) is False
    assert gateway.is_enabled("demo") is False
    assert not gateway.site_config_path("demo").exists()


# ---- BUG-078：is_enabled 在 Caddy 模式按站点配置判定 --------------------------


def _caddy_gateway(workspace: Workspace, monkeypatch) -> StaticGateway:
    """构造确定性的 Caddy 后端 gateway（不依赖机器是否装 caddy）。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.shutil.which",
        lambda name: "/usr/bin/caddy",
    )
    return StaticGateway(workspace, Config(staticGateway="caddy"))


def test_is_enabled_caddy_true_when_site_config_exists(workspace: Workspace, monkeypatch) -> None:
    """BUG-078：Caddy 模式下站点配置存在即视为 enabled（无 per-instance pid）。"""
    gw = _caddy_gateway(workspace, monkeypatch)
    site = gw.site_config_path("demo")
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(":21100 { root */public }\n", encoding="utf-8")
    assert gw.is_enabled("demo") is True


def test_is_enabled_caddy_false_when_no_site_config(workspace: Workspace, monkeypatch) -> None:
    """BUG-078：Caddy 模式下无站点配置 → 未启用。"""
    gw = _caddy_gateway(workspace, monkeypatch)
    assert gw.is_enabled("demo") is False


def test_apply_gateway_alias_reloads_when_caddy_site_enabled(
    workspace: Workspace, monkeypatch
) -> None:
    """BUG-078 回归：Caddy 静态站点 enabled 时，在线改别名应触发 reload_all。

    修复前 is_enabled() 仅查 pid，Caddy 站点恒判未启用 → _apply_gateway_alias
    提前 return，generate_alias_config/reload_all 不被调用。
    """
    from local_webpage_access.path_alias import _apply_gateway_alias

    gw = _caddy_gateway(workspace, monkeypatch)
    # 站点配置存在 → is_enabled True
    site = gw.site_config_path("demo")
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(":21100 {}\n", encoding="utf-8")

    calls: dict[str, int] = {"reload": 0, "gen_alias": 0}

    monkeypatch.setattr(
        StaticGateway, "reload_all", lambda self: calls.__setitem__("reload", calls["reload"] + 1)
    )
    monkeypatch.setattr(
        StaticGateway,
        "generate_alias_config",
        lambda self, iid, alias, hp, **kw: calls.__setitem__("gen_alias", calls["gen_alias"] + 1),
    )

    alias_enabled, reloaded = _apply_gateway_alias(
        workspace,
        Config(staticGateway="caddy"),
        "demo",
        "myapp",
        21100,
        previous_alias=None,
        runtime="shared-static",
    )
    assert alias_enabled is True
    assert reloaded is True
    assert calls["gen_alias"] == 1
    assert calls["reload"] == 1


def test_enable_rolls_back_on_missing_root(gateway: StaticGateway, workspace: Workspace) -> None:
    port = _free_port()
    with pytest.raises(Exception):
        gateway.enable("demo", port, workspace.app_public("demo") / "nope")
    # 不应残留 pid
    assert gateway._read_pid("demo") is None


def test_enable_health_check_rolls_back(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """健康检查失败时应回滚（停进程 + 删配置）。"""
    from local_webpage_access import static_gateway as static_gateway_mod

    public = workspace.app_public("demo")
    public.mkdir(parents=True)
    (public / "index.html").write_text("<html>hi</html>")
    port = _free_port()

    # 缩短超时等待，避免负向测试耗满 8 秒启动窗口
    monkeypatch.setattr(static_gateway_mod, "_START_WAIT", 0.3)
    # 让 health_check 恒返回 False
    monkeypatch.setattr(gateway, "health_check", lambda *a, **kw: False)

    with pytest.raises(Exception, match="健康检查失败"):
        gateway.enable("demo", port, public, wait_health=True)

    # 回滚：进程已停、配置已删
    assert gateway._read_pid("demo") is None
    assert not gateway.site_config_path("demo").exists()


def test_wait_until_healthy_fails_fast_when_process_exits(
    gateway: StaticGateway,
) -> None:
    """子进程启动后立即退出时，_wait_until_healthy 应提前结束而非耗满等待窗口。"""
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(1)"])
    proc.wait(timeout=5)
    gateway._procs["dead"] = proc
    try:
        port = _free_port()
        started = time.monotonic()
        ok = gateway._wait_until_healthy(port, instance_id="dead")
        elapsed = time.monotonic() - started
        assert ok is False
        assert elapsed < 1.5
    finally:
        gateway._procs.pop("dead", None)


# ---- 健康检查逻辑 ----------------------------------------------------------


def test_health_check_false_for_dead_port(gateway: StaticGateway) -> None:
    port = _free_port()  # 没人监听
    assert gateway.health_check(port, timeout=1) is False


def test_health_check_ignores_env_http_proxy(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-380：StaticGateway.health_check 直连，不受无效代理影响。"""
    public = workspace.app_public("hc-proxy")
    public.mkdir(parents=True)
    (public / "index.html").write_text("<html>ok</html>")
    port = _free_port()
    gateway.enable("hc-proxy", port, public)
    try:
        time.sleep(0.3)
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        assert gateway.health_check(port, timeout=3) is True
    finally:
        gateway.disable("hc-proxy")


# ---- 回归测试：BUG-007 ----------------------------------------------------
#
# BUG-007：reload_all 首次无旧配置且 reload 失败时，坏的新 Caddyfile 被留在原地


class _FakeReloadResult:
    returncode = 1
    stderr = b"parse error: invalid site address"


def test_reload_all_first_time_failure_deletes_broken_config(
    gateway: StaticGateway, monkeypatch
) -> None:
    """BUG-007：首次 reload 失败且无旧配置时，坏的 Caddyfile 应被删除而非残留。

    BUG-259：必须隔离宿主机 :2019，否则真实 Caddy 会在目标断言前触发所有权保护。
    """
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    monkeypatch.setattr(gateway, "ensure_caddy_running", lambda: True)
    monkeypatch.setattr(gateway, "verify_workspace_caddy_access", lambda: None)
    main = gateway.main_config_path()
    assert not main.exists()  # 首次：没有旧配置

    monkeypatch.setattr("subprocess.run", lambda *a, **kw: _FakeReloadResult())

    with pytest.raises(GatewayError, match="reload 失败"):
        gateway.reload_all()

    # 坏配置应被删除，不残留影响后续 reload
    assert not main.exists()


def test_reload_all_existing_failure_restores_previous(gateway: StaticGateway, monkeypatch) -> None:
    """有旧配置时 reload 失败应恢复上一份内容（既有正确行为，回归保护）。

    BUG-259：隔离宿主机真实 Caddy admin，避免误入所有权保护分支。
    """
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    monkeypatch.setattr(gateway, "ensure_caddy_running", lambda: True)
    monkeypatch.setattr(gateway, "verify_workspace_caddy_access", lambda: None)
    main = gateway.main_config_path()
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text("# previous good config\n", encoding="utf-8")

    monkeypatch.setattr("subprocess.run", lambda *a, **kw: _FakeReloadResult())

    with pytest.raises(GatewayError):
        gateway.reload_all()

    # 旧配置应被恢复
    assert main.read_text(encoding="utf-8") == "# previous good config\n"


# ---- 回归测试：BUG-006 ----------------------------------------------------
#
# BUG-006：_start_builtin 把 log_fh 传给 Popen 后从不关闭，父进程侧句柄
# 锁定 gateway.log，Windows 下 disable 后再删实例目录/gateway.log 报 PermissionError。


def test_start_builtin_does_not_keep_log_handle(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """BUG-006：enable/disable 后父进程不应再持有 gateway.log 句柄。

    修复前 log_fh 在成功路径上从不 close；disable 杀掉子进程后，父进程
    （pytest）侧句柄仍锁住 gateway.log，Windows 下 unlink 会 PermissionError。
    """
    public = workspace.app_public("demo")
    public.mkdir(parents=True)
    (public / "index.html").write_text("<html>hi</html>")
    port = _free_port()
    gateway.enable("demo", port, public)
    # 子进程在服务，gateway.log 已有写入
    assert (workspace.app_logs("demo") / "gateway.log").is_file()
    gateway.disable("demo")  # 杀掉子进程；子进程侧句柄随之释放

    log_file = workspace.app_logs("demo") / "gateway.log"
    # 此时唯一可能仍持有句柄的是父进程侧的 log_fh；修复后应已关闭，可删除
    log_file.unlink()
    assert not log_file.exists()


def test_start_builtin_rotates_gateway_log_before_open(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-186：_start_builtin 须经 open_append 打开 gateway.log（先滚动再追加）。"""
    from local_webpage_access import logs as logs_mod

    calls: list[Path] = []
    real = logs_mod.open_append

    def spy(path, **kwargs):
        calls.append(Path(path))
        return real(path, **kwargs)

    monkeypatch.setattr(logs_mod, "open_append", spy)
    public = workspace.app_public("demo")
    public.mkdir(parents=True)
    (public / "index.html").write_text("<html>hi</html>")
    log_file = workspace.app_logs("demo") / "gateway.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("old-gateway\n", encoding="utf-8")
    port = _free_port()
    try:
        gateway.enable("demo", port, public)
    finally:
        gateway.disable("demo")
    assert any(c.name == "gateway.log" for c in calls)


# ---- 回归测试：BUG-014 / BUG-020 -----------------------------------------
#
# BUG-014：_assemble_main_config 此前输出 ``admin off`` 全局块，首次加载后
#          Caddy admin 端点被关闭，后续 enable/disable 的 reload 全部失败。
# BUG-020：import / root 路径未做 Caddyfile 引用，含空格的工作区路径被拆词。


def test_assemble_main_config_includes_redacted_global_default_log(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """BUG-1593：主配置全局默认 logger 对错误日志应用同一脱敏过滤器。"""
    content = gateway._assemble_main_config()
    assert "log default {" in content
    assert "format filter {" in content
    assert "delete token" in content
    assert "resp_headers>Location delete" in content


def test_write_main_config_migrates_legacy_site_log_config(
    workspace: Workspace, monkeypatch
) -> None:
    """BUG-1596：旧模型冷启动写主配置前迁移残留 sites/*.conf 的未脱敏日志。"""
    gw = StaticGateway(workspace, Config(staticGateway="caddy"))
    monkeypatch.setattr(gw, "detect_backend", lambda: "caddy")
    site = workspace.static_sites / "demo.conf"
    site.parent.mkdir(parents=True, exist_ok=True)
    legacy = (
        ":18001 {\n"
        "\troot * `/tmp/public`\n"
        "\tfile_server\n"
        "\tlog {\n"
        "\t\toutput file `/tmp/access.log` {\n"
        "\t\t\troll_size 10mb\n"
        "\t\t}\n"
        "\t\tformat json {\n"
        "\t\t\tmessage_key msg\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    site.write_text(legacy, encoding="utf-8")

    gw.write_main_config()

    migrated = site.read_text(encoding="utf-8")
    assert "format json" not in migrated
    assert "message_key" not in migrated
    assert "format filter {" in migrated
    assert "resp_headers>Location delete" in migrated
    assert "roll_size 10mb" in migrated
    main = gw.main_config_path().read_text(encoding="utf-8")
    assert "log default {" in main
    assert "format filter {" in main
    gw.write_main_config()
    assert site.read_text(encoding="utf-8") == migrated


def test_assemble_main_config_has_no_admin_off(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """BUG-014：主 Caddyfile 不得包含 ``admin off``，否则后续 reload 失败。

    BUG-783：分配了独立 admin 端口的工作区允许（且必须）出现
    ``admin 127.0.0.1:<port>`` 指令；未分配的工作区（本用例）不得出现任何
    admin 配置——保持 legacy 默认行为。
    """
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)

    content = gateway._assemble_main_config()
    assert "admin off" not in content
    assert "admin" not in content.lower().split()


def test_assemble_main_config_renders_assigned_admin_port(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-783：已分配独立 admin 端口的工作区，全局选项块必须渲染 admin 指令。"""
    from local_webpage_access.admin_port import ensure_admin_port

    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)
    assigned = ensure_admin_port(workspace)

    content = gateway._assemble_main_config()
    assert f"admin 127.0.0.1:{assigned}" in content
    assert "admin off" not in content
    # 全局选项块必须只有一个（首块）
    assert content.count("\n{\n") + content.startswith("{\n") <= 1


def test_assemble_main_config_quotes_import_paths(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-020：import 路径用反引号引用，含空格也不被拆词。"""
    # 让站点配置落在含空格的路径下（workspace_root 由 tmp_path 派生，本身可能含空格）
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    site_conf = gateway.generate_site_config("demo", 18001, root)
    assert site_conf.is_file()

    content = gateway._assemble_main_config()
    # 每行 import 的路径都被反引号包裹
    import_line = [ln for ln in content.splitlines() if ln.startswith("import ")][0]
    rest = import_line[len("import ") :]
    assert rest.startswith("`") and rest.endswith("`")
    # 引号内的路径等于站点配置的 posix 路径
    assert rest.strip("`") == site_conf.as_posix()


def test_generate_site_config_quotes_root_path(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """BUG-020：站点配置 root 路径必须被反引号引用。"""
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)
    content = gateway.site_config_path("demo").read_text(encoding="utf-8")
    # root 行形如 ``root * `.../public` ``，反引号成对出现
    assert content.count("`") >= 2
    root_line = [ln for ln in content.splitlines() if ln.lstrip().startswith("root")][0]
    assert "`" in root_line


def test_caddy_quote_wraps_in_backticks() -> None:
    """BUG-020：普通路径用反引号包裹。"""
    from local_webpage_access.static_gateway import _caddy_quote

    assert _caddy_quote("/var/www/demo") == "`/var/www/demo`"
    assert _caddy_quote("C:/Users/foo bar/site") == "`C:/Users/foo bar/site`"


def test_caddy_quote_falls_back_for_backtick_path() -> None:
    """BUG-020：路径本身含反引号时回退到双引号 + 转义。"""
    from local_webpage_access.static_gateway import _caddy_quote

    quoted = _caddy_quote("/tmp/`whoami`/site")
    assert quoted.startswith('"') and quoted.endswith('"')
    # 内部反引号原样保留（Caddyfile 双引号字符串不把反引号当特殊字符）
    assert "`whoami`" in quoted


# ---- 回归测试：BUG-015 ----------------------------------------------------
#
# BUG-015：_kill_process 此前不校验进程是否真的退出、_stop_builtin 无条件清 PID；
#          Windows 上 taskkill 返回非零可能只是"进程已退出"，旧 http.server
#          可能仍在占端口/锁 gateway.log。修复后 _kill_process 返回 bool，
#          失败时 _stop_builtin 保留 PID 文件。


def test_kill_process_returns_true_for_already_dead_pid(gateway: StaticGateway) -> None:
    """BUG-015：对一个绝不存在的 PID，_kill_process 应判为已退出（True）。"""
    # PID 0xFFFFFFFF 几乎不可能存活；_pid_alive 会返回 False → _wait_for_exit 立即 True
    assert gateway._kill_process(0xFFFFFFFE) is True


def test_stop_builtin_keeps_pid_when_kill_fails(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-015：_kill_process 失败时 _stop_builtin 不得清除 PID 文件。"""
    # 预置一个 PID 文件
    gateway._write_pid("demo", 0xFFFFFFFE)
    assert gateway._read_pid("demo") == 0xFFFFFFFE

    # 让 _kill_process 模拟"无法终止"（进程一直存活）；接受 proc= 以匹配新签名
    monkeypatch.setattr(gateway, "_kill_process", lambda pid, **kw: False)

    gateway._stop_builtin("demo")

    # PID 文件应保留，便于人工排查或重试
    assert gateway._read_pid("demo") == 0xFFFFFFFE


def test_stop_builtin_clears_pid_when_kill_succeeds(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-015：_kill_process 成功时 _stop_builtin 清除 PID（正常路径回归保护）。"""
    gateway._write_pid("demo", 12345)
    monkeypatch.setattr(gateway, "_kill_process", lambda pid, **kw: True)

    gateway._stop_builtin("demo")

    assert gateway._read_pid("demo") is None


@pytest.mark.skipif(sys.platform == "win32", reason="评审-组3：Windows os 无 killpg，打桩即 AttributeError")
def test_stop_builtin_refuses_foreign_reused_pid(gateway: StaticGateway, monkeypatch) -> None:
    """BUG-125：孤儿 PID 身份不匹配时保留 pidfile 待核实，且绝不 killpg。"""
    gateway._write_pid("demo", 4242)
    monkeypatch.setattr(gateway, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.pid_cmdline_contains",
        lambda pid, *needles: False,
    )
    killed: list[int] = []
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.os.killpg",
        lambda pgid, sig: killed.append(pgid),
    )

    gateway._stop_builtin("demo")

    assert killed == []
    assert gateway._read_pid("demo") == 4242


# ---- IMP-005：Caddy 静态频率限制 ------------------------------------------


def _caddy_present(workspace, monkeypatch, *, modules: str = "") -> StaticGateway:
    """构造一个 Caddy 后端可用、模块清单可控的 gateway。

    ``modules`` 为 ``caddy list-modules`` 的模拟 stdout；含
    ``http.handlers.rate_limit`` 即视为具备限流能力。
    """
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.shutil.which", lambda name: "/usr/bin/caddy"
    )

    class _FakeResult:
        returncode = 0
        stdout = modules.encode("utf-8")
        stderr = b""

    def fake_run(cmd, **kw):
        return _FakeResult()

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.run", fake_run)
    return StaticGateway(workspace, Config(staticGateway="caddy"))


def test_static_rate_limit_defaults() -> None:
    from local_webpage_access.config import StaticRateLimit

    rl = StaticRateLimit()
    assert rl.enabled is False
    assert rl.rps == 3
    assert rl.burst == 6


def test_static_rate_limit_rejects_invalid_ranges() -> None:
    import pytest as _pytest

    from local_webpage_access.config import StaticRateLimit

    with _pytest.raises(Exception):
        StaticRateLimit(rps=0)
    with _pytest.raises(Exception):
        StaticRateLimit(burst=0)


def test_rate_limit_directive_disabled_returns_empty(gateway: StaticGateway) -> None:
    """未启用时限流指令为空串（默认配置）。"""
    assert gateway._rate_limit_directive("demo") == ""


def test_rate_limit_directive_builtin_returns_empty(workspace: Workspace, monkeypatch) -> None:
    """builtin 后端不支持限流，指令为空。"""
    from local_webpage_access.config import StaticRateLimit

    gw = StaticGateway(
        workspace,
        Config(staticGateway="builtin", staticRateLimit=StaticRateLimit(enabled=True)),
    )
    assert gw._rate_limit_directive("demo") == ""


def test_rate_limit_directive_caddy_without_module_warns(workspace: Workspace, monkeypatch) -> None:
    """Caddy 后端但无 rate_limit 模块 → 指令为空（站点仍可访问）。"""
    gw = _caddy_present(workspace, monkeypatch, modules="http.handlers.file_server\n")
    from local_webpage_access.config import StaticRateLimit

    gw.config = Config(staticGateway="caddy", staticRateLimit=StaticRateLimit(enabled=True))
    # 重新探测前清缓存
    gw._supports_rate_limit = None
    assert gw._rate_limit_directive("demo") == ""


def test_rate_limit_directive_injected_when_capable(workspace: Workspace, monkeypatch) -> None:
    """Caddy + rate_limit 模块 → 注入指令，令牌桶参数正确。"""
    from local_webpage_access.config import StaticRateLimit

    gw = _caddy_present(
        workspace,
        monkeypatch,
        modules="http.handlers.file_server\nhttp.handlers.rate_limit\n",
    )
    gw.config = Config(
        staticGateway="caddy",
        staticRateLimit=StaticRateLimit(enabled=True, rps=3, burst=6),
    )
    gw._supports_rate_limit = None
    directive = gw._rate_limit_directive("demo")
    assert "rate_limit" in directive
    assert "zone lwa_demo" in directive
    # rps=3, burst=6 → events=6, window=2s
    assert "events 6" in directive
    assert "window 2s" in directive
    # {remote_host} 是 Caddy 占位符，作为字面值保留
    assert "{remote_host}" in directive


def test_rate_limit_window_fractional_uses_millis(workspace: Workspace, monkeypatch) -> None:
    """burst < rps 时窗口小于 1 秒，用毫秒表示（如 rps=10, burst=5 → 500ms）。"""
    from local_webpage_access.config import StaticRateLimit

    gw = _caddy_present(
        workspace,
        monkeypatch,
        modules="http.handlers.rate_limit\n",
    )
    gw.config = Config(
        staticGateway="caddy",
        staticRateLimit=StaticRateLimit(enabled=True, rps=10, burst=5),
    )
    gw._supports_rate_limit = None
    directive = gw._rate_limit_directive("demo")
    assert "events 5" in directive
    assert "window 500ms" in directive


def test_rate_limit_directive_generated_into_site_config(workspace: Workspace, monkeypatch) -> None:
    """generate_site_config 把指令写入站点 .conf。"""
    from local_webpage_access.config import StaticRateLimit

    gw = _caddy_present(
        workspace,
        monkeypatch,
        modules="http.handlers.rate_limit\n",
    )
    gw.config = Config(
        staticGateway="caddy",
        staticRateLimit=StaticRateLimit(enabled=True, rps=3, burst=6),
    )
    gw._supports_rate_limit = None
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    path = gw.generate_site_config("demo", 18001, root)
    content = path.read_text(encoding="utf-8")
    assert "rate_limit" in content
    assert "zone lwa_demo" in content


def test_rate_limit_not_injected_when_disabled_in_site_config(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """默认配置（限流关闭）生成的 .conf 不含 rate_limit 指令。"""
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    path = gateway.generate_site_config("demo", 18001, root)
    content = path.read_text(encoding="utf-8")
    # 检查指令语法（避免与测试路径名中的 rate_limit 子串混淆）
    assert "rate_limit {" not in content
    assert "zone lwa_" not in content
    assert "file_server" in content


def test_supports_rate_limit_caches_result(workspace: Workspace, monkeypatch) -> None:
    """supports_rate_limit 在实例生命周期内缓存，不重复探测。"""
    call_count = {"n": 0}

    class _FakeResult:
        returncode = 0
        stdout = b"http.handlers.rate_limit\n"
        stderr = b""

    def fake_run(cmd, **kw):
        call_count["n"] += 1
        return _FakeResult()

    monkeypatch.setattr(
        "local_webpage_access.static_gateway.shutil.which", lambda name: "/usr/bin/caddy"
    )
    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.run", fake_run)
    gw = StaticGateway(workspace, Config(staticGateway="caddy"))
    assert gw.supports_rate_limit() is True
    assert gw.supports_rate_limit() is True
    assert call_count["n"] == 1  # 第二次命中缓存


# ---- IMP-006：路径别名路由片段与统一入口 -----------------------------------


def test_generate_alias_config_writes_strip_prefix_route(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """别名片段含 handle_path（去前缀）+ handle（无尾斜杠 301）。"""
    path = gateway.generate_alias_config("demo", "voiceprint-app-demo", 18001)
    assert path.is_file()
    assert path == workspace.app_alias_config("demo")
    content = path.read_text(encoding="utf-8")
    # 去前缀反向代理到本机 hostPort
    assert "handle_path /voiceprint-app-demo/* {" in content
    assert "reverse_proxy 127.0.0.1:18001" in content
    # issue #9：显式注入 X-Real-IP（Caddy {remote_host} 占位符）
    assert "header_up X-Real-IP {remote_host}" in content
    # 无尾斜杠 → 301 到 /voiceprint-app-demo/
    assert "handle /voiceprint-app-demo {" in content
    assert "redir * /voiceprint-app-demo/ permanent" in content


def test_generate_alias_config_injects_x_real_ip_header(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """issue #9：别名片段 reverse_proxy 块显式 header_up X-Real-IP {remote_host}。

    Caddy 默认已注入 X-Forwarded-For/Proto/Host；X-Real-IP 是显式补充，
    让按 nginx 习惯读 X-Real-IP 的应用也能拿到真实客户端 IP。
    """
    path = gateway.generate_alias_config("demo", "ip-echo", 18001)
    content = path.read_text(encoding="utf-8")
    assert (
        "\treverse_proxy 127.0.0.1:18001 {\n"
        "\t\theader_up X-Real-IP {remote_host}\n"
        "\t}\n"
    ) in content

    # spa_fallback 逃生舱的回退代理同样注入（同一 reverse_proxy 路径）
    path = gateway.generate_alias_config(
        "app", "spa-app", 18002, runtime="docker-compose", spa_fallback=True
    )
    content = path.read_text(encoding="utf-8")
    assert content.count("header_up X-Real-IP {remote_host}") == 2


def test_generate_alias_config_no_spa_fallback_by_default(
    gateway: StaticGateway,
) -> None:
    """IMP-055：默认不追加 SPA 资源回退路由（无论 runtime）。"""
    # shared-static（runtime=None）
    path = gateway.generate_alias_config("demo", "blog", 18001)
    content = path.read_text(encoding="utf-8")
    assert "handle_path /blog/* {" in content
    assert "spa_assets" not in content
    assert "/assets/*" not in content

    # docker-compose 也默认不追加（撤销 BUG-465 豁免）
    path = gateway.generate_alias_config(
        "backend", "home-bookshelf", 18009, runtime="docker-compose"
    )
    content = path.read_text(encoding="utf-8")
    assert "handle_path /home-bookshelf/* {" in content
    assert "spa_assets" not in content
    assert "/assets/*" not in content


def test_generate_alias_config_spa_fallback_when_explicitly_enabled(
    gateway: StaticGateway,
) -> None:
    """IMP-055：spa_fallback=True 逃生舱追加 SPA 绝对路径资源回退 handle。"""
    path = gateway.generate_alias_config(
        "backend", "home-bookshelf", 18009, runtime="docker-compose", spa_fallback=True
    )
    content = path.read_text(encoding="utf-8")
    # 基本别名路由仍然存在
    assert "handle_path /home-bookshelf/* {" in content
    assert "reverse_proxy 127.0.0.1:18009" in content
    # SPA 资源回退路由存在
    assert "@home_bookshelf_spa_assets" in content
    assert "path /assets/* /favicon.ico /favicon.svg" in content
    assert "handle @home_bookshelf_spa_assets {" in content
    # 回退路由代理到同一后端
    # 验证 reverse_proxy 出现至少两次（别名路由 + SPA 回退）
    assert content.count("reverse_proxy 127.0.0.1:18009") >= 2


def test_generate_alias_config_spa_fallback_alias_with_hyphens(
    gateway: StaticGateway,
) -> None:
    """别名含连字符时，matcher 名用下划线替换（Caddy 标识符安全）。"""
    path = gateway.generate_alias_config(
        "app", "my-cool-app", 18010, runtime="docker-compose", spa_fallback=True
    )
    content = path.read_text(encoding="utf-8")
    assert "@my_cool_app_spa_assets" in content
    # 原别名路由仍用原名
    assert "handle_path /my-cool-app/* {" in content


def test_generate_alias_config_spa_fallback_off_for_all_runtimes(
    gateway: StaticGateway,
) -> None:
    """IMP-055：spa_fallback 未传时，shared-static 和 docker-compose 均不追加回退。"""
    path = gateway.generate_alias_config("demo", "blog", 18001, runtime="shared-static")
    content = path.read_text(encoding="utf-8")
    assert "spa_assets" not in content

    path = gateway.generate_alias_config("demo", "blog", 18001, runtime="docker-compose")
    content = path.read_text(encoding="utf-8")
    assert "spa_assets" not in content


def test_generate_alias_config_spa_fallback_after_alias_handle(
    gateway: StaticGateway,
) -> None:
    """SPA 回退路由在别名 handle_path / handle 之后（Caddy 互斥组顺序）。"""
    path = gateway.generate_alias_config(
        "backend", "home-bookshelf", 18009, runtime="docker-compose", spa_fallback=True
    )
    content = path.read_text(encoding="utf-8")
    idx_handle_path = content.index("handle_path")
    idx_handle_redir = content.index("handle /home-bookshelf")
    idx_spa = content.index("@home_bookshelf_spa_assets")
    # SPA 回退在别名路由之后
    assert idx_spa > idx_handle_path
    assert idx_spa > idx_handle_redir


def test_remove_alias_config_idempotent(gateway: StaticGateway) -> None:
    """删除不存在的别名片段不应报错。"""
    gateway.remove_alias_config("never-existed")  # 不抛


def test_assemble_main_config_emits_alias_entry_block(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """存在别名片段且端口已配置时，主 Caddyfile 追加统一入口块。"""
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)
    gateway.generate_alias_config("demo", "voiceprint", 18001)

    content = gateway._assemble_main_config()
    # 站点 import 仍在
    assert any(ln.startswith("import ") for ln in content.splitlines())
    # 统一入口块
    assert ":8080 {" in content  # 默认 staticGatewayPort=8080
    assert "# IMP-006 路径别名统一入口" in content
    # 别名片段被 import 进块（缩进一级）
    alias_conf = workspace.app_alias_config("demo").as_posix()
    assert f"\timport `{alias_conf}`" in content


def test_assemble_main_config_no_alias_block_without_fragments(
    gateway: StaticGateway, workspace: Workspace
) -> None:
    """无别名片段时不追加统一入口块（端口不被占用）。"""
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)

    content = gateway._assemble_main_config()
    assert ":8080" not in content
    assert "IMP-006" not in content


def test_assemble_main_config_no_alias_block_when_port_none(
    workspace: Workspace, monkeypatch
) -> None:
    """staticGatewayPort=None 时即便有别名片段也不注入块（入口关闭）。"""
    gw = StaticGateway(workspace, Config(staticGatewayPort=None))
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gw.generate_site_config("demo", 18001, root)
    gw.generate_alias_config("demo", "voiceprint", 18001)

    content = gw._assemble_main_config()
    assert ":8080" not in content
    assert "IMP-006" not in content


def test_assemble_main_config_alias_block_uses_configured_port(workspace: Workspace) -> None:
    """统一入口端口跟随 config.staticGatewayPort。"""
    gw = StaticGateway(workspace, Config(staticGatewayPort=9090))
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gw.generate_alias_config("demo", "voiceprint", 18001)

    content = gw._assemble_main_config()
    assert ":9090 {" in content
    assert ":8080" not in content


def test_disable_removes_alias_fragment(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """disable 同时清理站点配置与别名片段（builtin 模式也清）。"""
    monkeypatch.setattr(gateway, "detect_backend", lambda: "builtin")
    monkeypatch.setattr(gateway, "_stop_builtin", lambda iid: None)
    # 预置别名片段
    gateway.generate_alias_config("demo", "voiceprint", 18001)
    assert workspace.app_alias_config("demo").exists()

    gateway.disable("demo")
    assert not workspace.app_alias_config("demo").exists()
    assert not gateway.site_config_path("demo").exists()


# ---- 回归测试：BUG-069（悬空 import 死锁）---------------------------------
#
# BUG-069：enable/disable 删除 site/alias 片段后，主 Caddyfile 若仍 import 已删
# 文件，caddy validate/start 失败 → "恢复→失败→回滚"死锁。修复：删片段后由
# _sync_main_config 按磁盘实际文件无条件重组主 Caddyfile。


def test_enable_failure_leaves_no_dangling_import(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """首次 enable（无旧配置）且 reload 失败时，主 Caddyfile 不得残留悬空 import。"""
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    (root / "index.html").write_text("hi")

    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    monkeypatch.setattr(gateway, "caddy_start", lambda: False)

    class _Fail:
        returncode = 1
        stderr = b"reload error"

    monkeypatch.setattr(
        "local_webpage_access.static_gateway.subprocess.run",
        lambda *a, **kw: _Fail(),
    )

    with pytest.raises(GatewayError):
        gateway.enable("demo", 18001, root)

    assert not gateway.site_config_path("demo").exists()
    main = gateway.main_config_path()
    if main.exists():
        assert "demo.conf" not in main.read_text()


def test_enable_failure_restores_previous_site_and_alias(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-216：已启用实例再次 enable 失败时，须恢复旧站点配置与别名，而非悬空删除。"""
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    (root / "index.html").write_text("hi")
    old_site = gateway.generate_site_config("demo", 18001, root).read_text(encoding="utf-8")
    gateway.generate_alias_config("demo", "blog", 18001)
    old_alias = workspace.app_alias_config("demo").read_text(encoding="utf-8")
    main = gateway.main_config_path()
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(gateway._assemble_main_config(), encoding="utf-8")
    assert "demo.conf" in main.read_text()

    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    monkeypatch.setattr(gateway, "caddy_start", lambda: False)

    class _Fail:
        returncode = 1
        stderr = b"reload error"

    monkeypatch.setattr(
        "local_webpage_access.static_gateway.subprocess.run",
        lambda *a, **kw: _Fail(),
    )

    with pytest.raises(GatewayError):
        gateway.enable("demo", 18002, root, alias="blog")

    assert gateway.site_config_path("demo").read_text(encoding="utf-8") == old_site
    assert workspace.app_alias_config("demo").read_text(encoding="utf-8") == old_alias
    assert "demo.conf" in main.read_text()
    assert ":18001" in old_site
    assert ":18001" in gateway.site_config_path("demo").read_text(encoding="utf-8")


def test_enable_builtin_health_failure_restores_previous_process(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-216：builtin 重启用健康检查失败时，恢复旧站点配置并重新拉起旧进程。"""
    monkeypatch.setattr(gateway, "detect_backend", lambda: "builtin")
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    (root / "index.html").write_text("hi")
    gateway.generate_site_config("demo", 18011, root)
    old_site = gateway.site_config_path("demo").read_text(encoding="utf-8")

    # 模拟：已有存活 builtin → enable 会先停掉；新进程健康检查失败
    monkeypatch.setattr(gateway, "_read_pid", lambda iid: 4242)
    monkeypatch.setattr(gateway, "_pid_alive", staticmethod(lambda pid: pid == 4242))
    stops: list[str] = []
    starts: list[tuple[str, int, str]] = []

    def _fake_stop(iid: str) -> None:
        stops.append(iid)

    def _fake_start(iid: str, port: int, r: Path) -> None:
        starts.append((iid, port, str(r)))

    monkeypatch.setattr(gateway, "_stop_builtin", _fake_stop)
    monkeypatch.setattr(gateway, "_start_builtin", _fake_start)
    monkeypatch.setattr(gateway, "_wait_until_healthy", lambda port, **kw: False)

    with pytest.raises(GatewayError, match="健康检查失败"):
        gateway.enable("demo", 18012, root)

    assert gateway.site_config_path("demo").read_text(encoding="utf-8") == old_site
    # 至少停过一次旧进程，并按旧 port/root 再 start
    assert "demo" in stops
    assert any(p == 18011 and Path(r) == root for _, p, r in starts)


def test_caddy_failure_also_restores_previous_builtin(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """C01/M31：新模型切 Caddy 失败也要拉回已停止的旧 builtin。"""
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    starts: list[tuple[str, int, Path] ] = []
    monkeypatch.setattr(
        gateway,
        "_start_builtin",
        lambda iid, port, r, **kwargs: starts.append((iid, port, r)),
    )
    gateway._restore_after_enable_failure(
        "demo",
        backend="caddy",
        prev_site="old-site",
        prev_alias="old-alias",
        restore_builtin=True,
        prev_port=18011,
        prev_root=root,
    )
    assert starts == [("demo", 18011, root)]


def test_kill_process_unknown_identity_is_not_success(gateway: StaticGateway, monkeypatch) -> None:
    """C02/M31：身份不可读不能视为旧进程已退出或允许清理替换。"""
    monkeypatch.setattr(gateway, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(gateway, "_wait_for_exit", lambda *a, **k: False)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.pid_cmdline_contains",
        lambda *a, **k: False,
    )
    monkeypatch.setattr("local_webpage_access.static_gateway.os.getpgid", lambda pid: 999)
    monkeypatch.setattr("local_webpage_access.static_gateway.os.getpgrp", lambda: 999)
    assert gateway._kill_process(4242, proc=None) is False


def test_disable_leaves_no_dangling_import(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-069：Caddy 模式 disable 后主 Caddyfile 不再 import 已删站点。"""
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    gateway.generate_site_config("demo", 18001, root)
    main = gateway.main_config_path()
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(gateway._assemble_main_config(), encoding="utf-8")
    assert "demo.conf" in main.read_text()

    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    monkeypatch.setattr(gateway, "caddy_start", lambda: False)

    class _Fail:
        returncode = 1
        stderr = b"err"

    monkeypatch.setattr(
        "local_webpage_access.static_gateway.subprocess.run",
        lambda *a, **kw: _Fail(),
    )

    gateway.disable("demo")

    assert not gateway.site_config_path("demo").exists()
    assert "demo.conf" not in main.read_text()


def test_write_main_config_writes_assembled_without_reload(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """BUG-420：write_main_config 只原子落盘组装结果，不 reload / self-heal。"""
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    side_effects: list[str] = []
    monkeypatch.setattr(
        gateway,
        "_reload_with_self_heal",
        lambda: side_effects.append("reload") or (True, ""),
    )
    monkeypatch.setattr(
        gateway,
        "ensure_caddy_running",
        lambda: side_effects.append("ensure") or True,
    )
    main = gateway.main_config_path()
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text("# stale\nimport `/old/workspace/missing.conf`\n", encoding="utf-8")

    gateway.write_main_config()

    content = main.read_text(encoding="utf-8")
    assert "missing.conf" not in content
    assert "import" not in content
    assert side_effects == []


def test_sync_main_config_writes_assembled_content(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """_sync_main_config 经 write_main_config 落盘后 reload（BUG-069 / BUG-420）。"""
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    reloads: list[int] = []
    monkeypatch.setattr(gateway, "_reload_with_self_heal", lambda: reloads.append(1) or (True, ""))
    main = gateway.main_config_path()
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text("# stale\nimport `/nope/missing.conf`\n", encoding="utf-8")

    gateway._sync_main_config()

    # 无任何 site/alias 片段 → 主配置为空组装（无悬空 import）
    content = main.read_text(encoding="utf-8")
    assert "missing.conf" not in content
    assert "import" not in content
    assert reloads == [1]


# ---- 回归测试：IMP-010（Caddy master 生命周期 + reload 自愈）--------------

_DEAD_PID = 0xFFFFFFFE  # 几乎不可能存活的 pid，用于 stale pid 测试


def test_reload_with_self_heal_retries_after_failure(gateway: StaticGateway, monkeypatch) -> None:
    """IMP-010/0.4：reload 首次失败、ensure 成功后应再 reload 一次并成功。"""
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    state = {"n": 0}

    def fake_reload_once():
        state["n"] += 1
        return (False, "err") if state["n"] == 1 else (True, "")

    monkeypatch.setattr(gateway, "_reload_once", fake_reload_once)
    monkeypatch.setattr(gateway, "ensure_caddy_running", lambda: True)

    ok, stderr = gateway._reload_with_self_heal()
    assert ok is True
    assert state["n"] == 2  # 失败一次后自愈再 reload 成功


def test_reload_with_self_heal_gives_up_when_start_fails(
    gateway: StaticGateway, monkeypatch
) -> None:
    """IMP-010/0.4：reload 失败且 master 无法拉起时放弃，返回 False。"""
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    monkeypatch.setattr(gateway, "_reload_once", lambda: (False, "err"))
    monkeypatch.setattr(gateway, "ensure_caddy_running", lambda: False)

    ok, stderr = gateway._reload_with_self_heal()
    assert ok is False


def test_reload_all_invokes_ensure_caddy_running(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """IMP-010/0.3：reload_all 在 reload 前必须 ensure_caddy_running。

    BUG-259：admin 离线路径才调用 ensure；需 mock _admin_alive=False，
    避免宿主机真实 :2019 走入所有权保护。
    """
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    monkeypatch.setattr(gateway, "verify_workspace_caddy_access", lambda: None)
    called = {"ensure": False}

    def fake_ensure():
        called["ensure"] = True
        return True

    monkeypatch.setattr(gateway, "ensure_caddy_running", fake_ensure)
    monkeypatch.setattr(gateway, "_reload_once", lambda: (True, ""))

    gateway.reload_all()
    assert called["ensure"] is True


def test_ensure_caddy_running_starts_when_admin_down(gateway: StaticGateway, monkeypatch) -> None:
    """IMP-010/0.3：admin 不在线时调 caddy_start 拉起。"""
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    monkeypatch.setattr(gateway, "caddy_start", lambda: True)
    assert gateway.ensure_caddy_running() is True


def test_ensure_caddy_running_returns_true_when_admin_up(
    gateway: StaticGateway, monkeypatch
) -> None:
    """IMP-010/0.3 + IMP-033：admin 在线且归属本工作区时直接 True，不重复 start。"""
    started = {"n": 0}
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(
        gateway,
        "inspect_caddy_owner",
        lambda: {
            "owner": "lwa_service_user",
            "process_user": "test",
            "pid": 1234,
            "workspace_match": True,
            "admin_alive": True,
            "runtime": "ready",
        },
    )
    monkeypatch.setattr(
        gateway, "caddy_start", lambda: started.__setitem__("n", started["n"] + 1) or True
    )
    assert gateway.ensure_caddy_running() is True
    assert started["n"] == 0  # admin 在线，不触发 start


def test_ensure_caddy_running_returns_false_when_start_fails(
    gateway: StaticGateway, monkeypatch
) -> None:
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    monkeypatch.setattr(gateway, "caddy_start", lambda: False)
    assert gateway.ensure_caddy_running() is False


class _FakeCaddyPopen:
    """ADJ-036 / BUG-412：模拟 ``caddy start`` 子进程（Popen + poll/wait）。"""

    def __init__(
        self,
        cmd,
        *,
        returncode: int | None = 0,
        stderr: bytes = b"",
        hang: bool = False,
        hang_communicate: bool = False,
    ):
        self.args = cmd
        self._returncode = returncode
        self.returncode = None if hang else returncode
        self._stderr = stderr
        self._hang = hang
        self._hang_communicate = hang_communicate
        self._killed = False
        self.communicate_calls = 0

    def poll(self):
        if self._hang and not self._killed:
            return None
        return self._returncode

    def communicate(self, timeout=None):  # noqa: ANN001
        import subprocess as sp

        self.communicate_calls += 1
        if self._hang_communicate:
            # 模拟 caddy daemon 继承 PIPE 写端：无超时则永久阻塞
            if timeout is None:
                raise AssertionError("BUG-412：caddy_start 不得对 PIPE 调用无超时 communicate()")
            raise sp.TimeoutExpired(cmd=self.args, timeout=timeout)
        self.returncode = self._returncode if self._returncode is not None else 0
        return b"", self._stderr

    def wait(self, timeout=None):  # noqa: ANN001
        import subprocess as sp

        if self._hang and not self._killed:
            raise sp.TimeoutExpired(cmd=self.args, timeout=timeout or 0)
        self.returncode = self._returncode if self._returncode is not None else 0
        return self.returncode

    def kill(self) -> None:
        self._killed = True
        self.returncode = self._returncode if self._returncode is not None else -9


def test_caddy_start_uses_devnull_not_pipes(gateway: StaticGateway, monkeypatch) -> None:
    """BUG-412：Popen 禁 PIPE，避免 daemon 继承 PIPE 写端死锁。

    CHK-280 起 stderr 落盘 ``logs/caddy-runtime.log``（追加文件句柄——非
    PIPE，无 communicate 死锁面）；stdout 保持 DEVNULL。
    """
    captured: dict = {}

    def fake_popen(cmd, **kw):
        captured["kwargs"] = kw
        return _FakeCaddyPopen(cmd, returncode=0)

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.Popen", fake_popen)
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: True)
    assert gateway.caddy_start() is True
    assert captured["kwargs"].get("stdout") is subprocess.DEVNULL
    stderr = captured["kwargs"].get("stderr")
    assert stderr is not subprocess.PIPE
    assert not isinstance(stderr, int), "stderr 应为日志文件句柄而非 fd 常量"
    assert str(getattr(stderr, "name", "")).endswith("caddy-runtime.log")


def test_caddy_start_isolates_process_group(gateway: StaticGateway, monkeypatch) -> None:
    """BUG-613：caddy start 的 Popen 须进程组隔离——``caddy start`` daemonize 后
    master 不 setsid，仍继承调用方（daemon/gateway_service）进程组；launchd
    ``kickstart -k`` 重启 daemon 单元时组内 SIGTERM 会连带杀掉 master。
    POSIX 用 start_new_session，Windows 用 CREATE_NEW_PROCESS_GROUP。
    """
    captured: dict = {}

    def fake_popen(cmd, **kw):
        captured["kwargs"] = kw
        return _FakeCaddyPopen(cmd, returncode=0)

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.Popen", fake_popen)
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: True)
    assert gateway.caddy_start() is True
    if os.name == "nt":
        assert (
            captured["kwargs"].get("creationflags")
            == subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        )
    else:
        assert captured["kwargs"].get("start_new_session") is True


def test_caddy_start_does_not_call_bare_communicate_after_exit(
    gateway: StaticGateway, monkeypatch
) -> None:
    """BUG-412：前台已退出时不得调用会永久阻塞的 communicate()。"""
    fake = _FakeCaddyPopen(["caddy", "start"], returncode=1, hang_communicate=True, stderr=b"x")

    monkeypatch.setattr(
        "local_webpage_access.static_gateway.subprocess.Popen",
        lambda cmd, **kw: fake,
    )
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: True)
    assert gateway.caddy_start() is True
    assert fake.communicate_calls == 0


def test_caddy_start_uses_main_when_present(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """IMP-010：主 Caddyfile 存在且非空时，caddy start 用它（并带 --pidfile）。"""
    main = gateway.main_config_path()
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text("# real config\n", encoding="utf-8")
    captured = {}

    def fake_popen(cmd, **kw):
        captured["cmd"] = cmd
        return _FakeCaddyPopen(cmd, returncode=0)

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.Popen", fake_popen)
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)

    assert gateway.caddy_start() is True
    cmd_str = " ".join(captured["cmd"])
    assert str(main) in cmd_str
    assert "--pidfile" in cmd_str


def test_caddy_start_records_runtime_binary_metadata(
    gateway: StaticGateway, workspace: Workspace, monkeypatch, tmp_path: Path
) -> None:
    """BUG-1595：启动成功时记录二进制路径与内容指纹，供 doctor 核对实际运行版本。"""
    from local_webpage_access.caddy_runtime import (
        metadata_matches_binary,
        read_caddy_runtime,
        snapshot_caddy_runtime,
    )

    fake_bin = tmp_path / "caddy"
    fake_bin.write_bytes(b"caddy-binary-v1")
    snapshot = snapshot_caddy_runtime(str(fake_bin))
    assert snapshot is not None
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.snapshot_caddy_runtime", lambda: snapshot
    )

    def fake_popen(cmd, **kw):
        return _FakeCaddyPopen(cmd, returncode=0)

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.Popen", fake_popen)
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: True)
    assert gateway.caddy_start() is True
    recorded = read_caddy_runtime(workspace.root)
    assert recorded is not None
    assert metadata_matches_binary(recorded, fake_bin)


def test_caddy_start_falls_back_to_bootstrap_when_no_main(
    gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    """IMP-010：无主 Caddyfile时写最小 bootstrap 并用它启动。"""
    main = gateway.main_config_path()
    assert not main.exists()
    captured = {}

    def fake_popen(cmd, **kw):
        captured["cmd"] = cmd
        return _FakeCaddyPopen(cmd, returncode=0)

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.Popen", fake_popen)
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)

    assert gateway.caddy_start() is True
    assert gateway._bootstrap_config_path().is_file()
    assert str(gateway._bootstrap_config_path()) in " ".join(captured["cmd"])


def test_caddy_start_admin_probe_when_cmd_fails_but_admin_alive(
    gateway: StaticGateway, monkeypatch
) -> None:
    """BUG-102：caddy start 非零退出但 admin + 本工作区 pidfile 就绪 → True。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.subprocess.Popen",
        lambda cmd, **kw: _FakeCaddyPopen(cmd, returncode=1, stderr=b"pingback timeout"),
    )
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: True)
    assert gateway.caddy_start() is True  # 假失败恢复


def test_caddy_start_returns_false_when_cmd_fails_and_admin_down(
    gateway: StaticGateway, monkeypatch
) -> None:
    """BUG-102：caddy start 命令失败且 admin 始终不可达 → 真失败，返回 False。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.subprocess.Popen",
        lambda cmd, **kw: _FakeCaddyPopen(cmd, returncode=1, stderr=b"real error"),
    )
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    monkeypatch.setattr("local_webpage_access.static_gateway._ADMIN_STARTUP_WAIT", 0.05)
    assert gateway.caddy_start() is False


def test_caddy_start_recovers_on_timeout_exception(gateway: StaticGateway, monkeypatch) -> None:
    """ADJ-036/BUG-102：pingback 子进程挂起但本工作区 admin+pidfile 就绪 → 提前 True。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.subprocess.Popen",
        lambda cmd, **kw: _FakeCaddyPopen(cmd, hang=True),
    )
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: True)
    assert gateway.caddy_start() is True


def test_caddy_start_file_not_found_is_hard_fail(gateway: StaticGateway, monkeypatch) -> None:
    """§10.2-C2：PATH 无 caddy（FileNotFoundError）立即失败，不认领孤儿 admin。"""

    def _missing(*a, **kw):
        raise FileNotFoundError("caddy")

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.Popen", _missing)
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: True)
    assert gateway.caddy_start() is False


def test_caddy_start_rejects_orphan_admin_without_workspace_pid(
    gateway: StaticGateway, monkeypatch
) -> None:
    """§10.2-C2：pingback 失败后 admin 在线但本工作区 pidfile 无效 → 不认领。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.subprocess.Popen",
        lambda cmd, **kw: _FakeCaddyPopen(cmd, returncode=1, stderr=b"pingback timeout"),
    )
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: False)
    assert gateway.caddy_start() is False


def test_caddy_stop_clears_pid_when_admin_down(gateway: StaticGateway, monkeypatch) -> None:
    """IMP-010/BUG-070：admin 不在线时 caddy_stop 视为已停并清理 stale caddy pid。"""
    monkeypatch.setattr(gateway, "_admin_alive", lambda **kw: False)
    caddy_pid = gateway.caddy_pid_path()
    caddy_pid.parent.mkdir(parents=True, exist_ok=True)
    caddy_pid.write_text(str(_DEAD_PID), encoding="utf-8")
    assert gateway.caddy_stop() is True
    assert not caddy_pid.exists()


# ---- 回归测试：BUG-070（stale pid 清理）----------------------------------


def test_clear_stale_static_pid_removes_dead_pid(gateway: StaticGateway) -> None:
    gateway._write_pid("demo", _DEAD_PID)
    assert gateway._pid_path("demo").is_file()
    gateway._clear_stale_static_pid("demo")
    assert not gateway._pid_path("demo").exists()


def test_clear_stale_static_pid_keeps_alive_pid(gateway: StaticGateway) -> None:
    gateway._write_pid("demo", os.getpid())  # 当前进程存活
    gateway._clear_stale_static_pid("demo")
    assert gateway._read_pid("demo") == os.getpid()


def test_clear_stale_static_pid_noop_when_absent(gateway: StaticGateway) -> None:
    gateway._clear_stale_static_pid("never-existed")  # 不抛


def test_clear_stale_caddy_pid_removes_dead_pid(gateway: StaticGateway) -> None:
    path = gateway.caddy_pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(_DEAD_PID), encoding="utf-8")
    gateway._clear_stale_caddy_pid()
    assert not path.exists()


# ---- BUG-324：主 Caddyfile 跨进程锁 + 原子写 --------------------------------


def test_atomic_write_text_uses_replace(tmp_path: Path, monkeypatch) -> None:
    """BUG-324：主配置经临时文件 + os.replace，避免半写可见。"""
    from local_webpage_access.static_gateway import _atomic_write_text

    target = tmp_path / "Caddyfile"
    target.write_text("old\n", encoding="utf-8")
    replaced: list[tuple[str, str]] = []
    real_replace = os.replace

    def tracking_replace(src, dst):  # noqa: ANN001
        replaced.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", tracking_replace)
    _atomic_write_text(target, "new-content\n")
    assert target.read_text(encoding="utf-8") == "new-content\n"
    assert replaced
    assert replaced[0][1] == str(target)


def test_reload_all_waits_on_gateway_config_lock(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-324：持有 gateway-config.lock 时 reload_all 应超时失败，而非并发 RMW。"""
    from local_webpage_access.file_lock import ensure_lockable, try_acquire_exclusive
    from local_webpage_access.static_gateway import (
        StaticGateway,
        _GATEWAY_MUTATION_TIMEOUT,
    )

    cfg = Config(staticGateway="caddy", staticGatewayPort=8080)
    gw = StaticGateway(workspace, cfg)
    monkeypatch.setattr(gw, "detect_backend", lambda: "caddy")
    monkeypatch.setattr(gw, "verify_workspace_caddy_access", lambda: None)
    monkeypatch.setattr(gw, "_admin_alive", lambda: False)
    monkeypatch.setattr(gw, "ensure_caddy_running", lambda: True)
    monkeypatch.setattr(gw, "_assemble_main_config", lambda: "# assembled\n")
    monkeypatch.setattr(gw, "_reload_with_self_heal", lambda: (True, ""))

    lock_path = workspace.run / "gateway-config.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    ensure_lockable(fd)
    try_acquire_exclusive(fd)
    monkeypatch.setattr("local_webpage_access.static_gateway._GATEWAY_MUTATION_TIMEOUT", 0.05)
    monkeypatch.setattr("local_webpage_access.static_gateway.time.sleep", lambda *_: None)
    try:
        with pytest.raises(GatewayError, match="配置锁"):
            gw.reload_all()
    finally:
        os.close(fd)
    assert _GATEWAY_MUTATION_TIMEOUT > 0


def test_enable_holds_gateway_config_lock(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-324：enable 全程持锁，嵌套 reload/_sync 可重入。"""
    from local_webpage_access.static_gateway import StaticGateway, _gateway_mutation_state

    cfg = Config(staticGateway="builtin")
    gw = StaticGateway(workspace, cfg)
    public = workspace.app_public("demo")
    public.mkdir(parents=True, exist_ok=True)
    (public / "index.html").write_text("ok\n", encoding="utf-8")
    depths: list[int] = []

    def capture_start(iid, port, root):  # noqa: ANN001
        depths.append(int(getattr(_gateway_mutation_state, "depth", 0)))

    monkeypatch.setattr(gw, "_start_builtin", capture_start)
    monkeypatch.setattr(gw, "_wait_until_healthy", lambda *_a, **_k: True)
    monkeypatch.setattr(gw, "_clear_stale_static_pid", lambda *_a, **_k: None)
    monkeypatch.setattr(gw, "_stop_live_builtin_if_any", lambda *_a, **_k: False)

    port = _free_port()
    gw.enable("demo", port, public, wait_health=True)
    assert depths == [1]
    assert (workspace.run / "gateway-config.lock").is_file()


# ---- merged from test_issue43_gateway_adopt.py ----

def _gateway(workspace: Workspace) -> StaticGateway:
    return StaticGateway(workspace, Config(staticGateway="caddy"))


def _patch_orphan(
    monkeypatch,
    gateway: StaticGateway,
    *,
    pid: int = 4242,
    cmdline: str | None = None,
    user: str | None = None,
) -> None:
    """把 gateway 打成「admin 在线 + pidfile 丢失 + holder 可见」的孤儿现场。"""
    monkeypatch.setattr(gateway, "_admin_alive", lambda timeout=1.0: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: False)
    monkeypatch.setattr(gateway, "_admin_holder_pid", lambda: pid)
    monkeypatch.setattr(gateway, "_pid_alive", lambda p: p == pid)
    monkeypatch.setattr(
        gateway, "_process_user_for_pid", lambda p: user if user else getpass.getuser()
    )
    main_conf = str(gateway.main_config_path())
    monkeypatch.setattr(
        StaticGateway,
        "_pid_cmdline",
        staticmethod(lambda p: cmdline if cmdline is not None else f"caddy run --config {main_conf} --adapter caddyfile"),
    )


def test_adopt_rebuilds_pidfile_for_owned_master(workspace: Workspace, monkeypatch) -> None:
    """认领成功：命令行含本工作区主 Caddyfile → 重建 pidfile 并返回 pid。"""
    gateway = _gateway(workspace)
    _patch_orphan(monkeypatch, gateway)

    pidfile = gateway.caddy_pid_path()
    assert not pidfile.is_file(), "前置：pidfile 丢失"

    adopted = gateway.adopt_orphan_master()
    assert adopted == 4242
    assert pidfile.read_text(encoding="utf-8") == "4242\n"


def test_adopt_accepts_bootstrap_and_pidfile_paths(workspace: Workspace, monkeypatch) -> None:
    """引导配置路径或 pidfile 路径命中命令行同样可认领（bootstrap 启动的 master）。"""
    gateway = _gateway(workspace)
    _patch_orphan(
        monkeypatch,
        gateway,
        cmdline=f"caddy run --config {gateway._bootstrap_config_path()} --adapter caddyfile",
    )
    assert gateway.adopt_orphan_master() == 4242

    gateway.caddy_pid_path().unlink()
    _patch_orphan(
        monkeypatch,
        gateway,
        cmdline=f"caddy run --pidfile {gateway.caddy_pid_path()}",
    )
    assert gateway.adopt_orphan_master() == 4242


def test_adopt_rejects_foreign_config(workspace: Workspace, monkeypatch) -> None:
    """安全闸 3：命令行不含本工作区路径（真外来 Caddy）→ 拒绝且不写 pidfile。"""
    gateway = _gateway(workspace)
    _patch_orphan(
        monkeypatch, gateway, cmdline="caddy run --config /etc/caddy/Caddyfile"
    )
    assert gateway.adopt_orphan_master() is None
    assert not gateway.caddy_pid_path().is_file()


def test_adopt_rejects_user_mismatch(workspace: Workspace, monkeypatch) -> None:
    """安全闸 4：进程用户与 serviceUser 不符 → 拒绝。"""
    gateway = _gateway(workspace)
    _patch_orphan(monkeypatch, gateway, user="someone_else")
    assert gateway.adopt_orphan_master() is None


def test_adopt_rejects_when_pidfile_healthy(workspace: Workspace, monkeypatch) -> None:
    """pidfile 健在（无需认领）→ 返回 None 且不覆写。"""
    gateway = _gateway(workspace)
    monkeypatch.setattr(gateway, "_admin_alive", lambda timeout=1.0: True)
    monkeypatch.setattr(gateway, "_workspace_caddy_pid_alive", lambda: True)
    assert gateway.adopt_orphan_master() is None


def test_start_gateway_adopts_instead_of_rejecting(workspace: Workspace, monkeypatch) -> None:
    """端到端：admin 在线 + 孤儿 master 场景下 `lwa gateway on` 走认领恢复。"""
    from local_webpage_access import gateway_service as gs

    gateway = _gateway(workspace)
    _patch_orphan(monkeypatch, gateway)

    rejected: list[str] = []
    monkeypatch.setattr(
        gs,
        "StaticGateway",
        lambda ws, cfg: gateway,
    )
    # is_gateway_running 判定：认领前 False（pidfile 缺失）→ 认领后 True
    monkeypatch.setattr(
        gs,
        "is_gateway_running",
        lambda ws, cfg: gateway.caddy_pid_path().is_file(),
    )
    # 已在线恢复路径的副作用打桩（reload/finalize/capability/TLS 验证）
    monkeypatch.setattr(gateway, "write_main_config", lambda: None)
    monkeypatch.setattr(gateway, "stop_all_builtin", lambda: [])
    monkeypatch.setattr(gateway, "reload_all", lambda: True)
    monkeypatch.setattr(gs, "_post_switch_finalize", lambda *a, **k: None)
    monkeypatch.setattr(gs, "_refresh_gateway_capability", lambda *a: None)
    monkeypatch.setattr(gs, "verify_tls_entries", lambda *a, **k: None)

    pid = gs.start_gateway(workspace, Config(staticGateway="caddy"))
    assert pid == 4242, "应认领孤儿 master 并按已在线路径返回其 pid"
    assert not rejected
    state = gs.read_state(workspace)
    assert state is not None and state.pid == 4242
    assert state.consecutive_start_failures == 0


# ---- merged from test_bug783_admin_port.py ----

# ---- 分配与登记 --------------------------------------------------------------


def test_admin_port_assigned_deterministically_and_persisted(workspace) -> None:
    """分配确定性（同一工作区稳定）且登记落盘，跨调用/重启不变。"""
    first = ensure_admin_port(workspace)
    assert first == ensure_admin_port(workspace)
    assert read_admin_port(workspace) == first
    assert 20201 <= first <= 20500
    # 登记文件物化
    assert (workspace.run / "admin-port").read_text(encoding="utf-8").strip() == str(first)


def test_admin_port_unassigned_falls_back_to_legacy(workspace) -> None:
    """未分配的工作区（含全部存量行为）回退 legacy :2019。"""
    assert read_admin_port(workspace) is None
    assert admin_base(workspace) == f"http://127.0.0.1:{LEGACY_ADMIN_PORT}"
    assert admin_address(workspace) == f"127.0.0.1:{LEGACY_ADMIN_PORT}"


def test_admin_port_skips_listening_candidate(workspace, monkeypatch) -> None:
    """候选端口已被占用（其他工作区/外部进程）时顺序顺延。"""
    first_candidate = _candidate_ports(workspace)[0]
    monkeypatch.setattr(
        "local_webpage_access.admin_port.is_port_listening",
        lambda port: port == first_candidate,
    )

    assigned = ensure_admin_port(workspace)

    assert assigned != first_candidate
    assert 20201 <= assigned <= 20500


def test_admin_port_two_workspaces_use_distinct_ports(workspace, tmp_path, monkeypatch) -> None:
    """不同工作区绝不共用 admin 端口：先分配者监听其端口时，后分配者顺延。"""
    from local_webpage_access.paths import Workspace

    other_root = tmp_path / "ws-other"
    other = Workspace(other_root)
    other.ensure_workspace_dirs()

    first = ensure_admin_port(workspace)
    # 模拟先分配者的 master 已在监听其端口（运行时常态）
    monkeypatch.setattr(
        "local_webpage_access.admin_port.is_port_listening",
        lambda port: port == first,
    )
    second = ensure_admin_port(other)

    assert second != first


# ---- 主 Caddyfile / bootstrap 渲染 admin 指令 ---------------------------------


def test_bootstrap_config_text_renders_admin_directive() -> None:
    """bootstrap 最小配置带 admin 指令，保证冷启动 master 绑对端口。"""
    from local_webpage_access.static_gateway import _bootstrap_config_text

    assert "admin 127.0.0.1:20333" in _bootstrap_config_text(20333)
    # 未分配（legacy）时不引入任何 admin 指令，行为与旧版一致
    assert "admin 127.0.0.1" not in _bootstrap_config_text(None)


def test_admin_urls_follow_assigned_port(workspace, config) -> None:
    """BUG-783：reload/stop/探活的 admin URL 全部指向分配端口（结构上孤儿推 :2019 够不到）。"""
    gateway = StaticGateway(workspace, config)
    assigned = ensure_admin_port(workspace)

    assert assigned != LEGACY_ADMIN_PORT
    assert gateway._admin_base_url() == f"http://127.0.0.1:{assigned}"
    assert gateway._admin_config_url() == f"http://127.0.0.1:{assigned}/config/"
    assert gateway._admin_stop_url() == f"http://127.0.0.1:{assigned}/stop"


def test_reload_once_targets_assigned_admin_port(workspace, config, monkeypatch) -> None:
    """``caddy reload --address`` 指向分配端口——POST /load 只可能落到本工作区 master。"""
    import subprocess

    gateway = StaticGateway(workspace, config)
    assigned = ensure_admin_port(workspace)
    captured: dict[str, list[str]] = {}

    monkeypatch.setattr(
        "local_webpage_access.static_gateway._refuse_caddy_admin_in_pytest",
        lambda action: None,
    )

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    ok, _stderr = gateway._reload_once()

    assert ok is True
    assert "--address" in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--address") + 1] == (
        f"127.0.0.1:{assigned}"
    )


# ---- 平滑迁移：legacy :2019 旧 master 处理 -----------------------------------


def test_migration_stops_legacy_master_when_ours(workspace, config, monkeypatch) -> None:
    """升级后首次 start：legacy :2019 仍是本工作区旧 master → 先 POST /stop 再拉起。"""
    gateway = StaticGateway(workspace, config)
    ensure_admin_port(workspace)
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(gateway, "_legacy_admin_alive", lambda **_k: True)
    monkeypatch.setattr(gateway, "_legacy_master_is_ours", lambda: True)
    monkeypatch.setattr(
        gateway,
        "_post_admin_stop",
        lambda stop_url, config_url: calls.append((stop_url, config_url)) or True,
    )

    gateway._stop_legacy_master_for_migration()

    assert calls == [
        (
            f"http://127.0.0.1:{LEGACY_ADMIN_PORT}/stop",
            f"http://127.0.0.1:{LEGACY_ADMIN_PORT}/config/",
        )
    ]


def test_migration_never_stops_foreign_legacy_master(workspace, config, monkeypatch) -> None:
    """legacy :2019 归其他工作区/外部 → 不停（BUG-176 语义），只告警。"""
    gateway = StaticGateway(workspace, config)
    ensure_admin_port(workspace)
    calls: list[str] = []
    monkeypatch.setattr(gateway, "_legacy_admin_alive", lambda **_k: True)
    monkeypatch.setattr(gateway, "_legacy_master_is_ours", lambda: False)
    monkeypatch.setattr(
        gateway,
        "_post_admin_stop",
        lambda stop_url, config_url: calls.append(stop_url) or True,
    )

    gateway._stop_legacy_master_for_migration()

    assert calls == []  # fail-closed：不替用户停外部 Caddy


def test_caddy_stop_also_stops_legacy_master(workspace, config, monkeypatch) -> None:
    """``lwa gateway off``：分配端口 + legacy 端口都尝试停（升级窗口内的旧 master 不残留）。"""
    gateway = StaticGateway(workspace, config)
    ensure_admin_port(workspace)
    calls: list[str] = []
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **_k: False)
    monkeypatch.setattr(gateway, "_legacy_admin_alive", lambda **_k: True)
    monkeypatch.setattr(gateway, "_legacy_master_is_ours", lambda: True)
    monkeypatch.setattr(
        gateway,
        "_post_admin_stop",
        lambda stop_url, config_url: calls.append(stop_url) or True,
    )

    stopped = gateway.caddy_stop()

    assert stopped is True
    # admin（分配端口）不在线 → 无需 POST /stop；legacy 旧 master 被迁移收尾停掉
    assert calls == [f"http://127.0.0.1:{LEGACY_ADMIN_PORT}/stop"]


# ---- 旧代码孤儿的结构性阻断 ---------------------------------------------------


def test_orphan_pushing_legacy_port_cannot_reach_workspace_admin(
    workspace, config
) -> None:
    """升级后本工作区 admin 与 :2019 解绑：旧代码孤儿推 :2019 结构上够不到本网关。

    对应事故（S1 退出验收新发现 1）：孤儿 daemon POST /load 到共享 :2019 清空真实
    工作区配置。分配独立端口后，真实工作区的 master 不再监听 :2019。
    """
    gateway = StaticGateway(workspace, config)
    ensure_admin_port(workspace)

    assert str(LEGACY_ADMIN_PORT) not in gateway._admin_config_url()
    assert gateway._admin_config_url().startswith("http://127.0.0.1:20")


# ---- merged from test_imp067_nginx_convergence.py ----

def test_new_config_model_rejects_nginx() -> None:
    """067.a：严格模型不再接受 nginx，报错带迁移指引。"""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="nginx 从未实现"):
        Config(staticGateway="nginx")


def test_cli_enum_has_no_nginx() -> None:
    """067.a：init/setup 的网关枚举仅 caddy | builtin。"""
    from local_webpage_access.cli import StaticGatewayChoice

    assert {m.value for m in StaticGatewayChoice} == {"caddy", "builtin"}


def test_legacy_yaml_maps_builtin_once_without_rewrite(
    workspace, monkeypatch, caplog
) -> None:
    """067.b/067.d：旧 YAML 按 builtin 兼容；单进程一次警告；加载不改文件。"""
    import logging

    import local_webpage_access.config as config_mod

    # 全局「单进程一次」标志会被同进程先前的用例消耗——本用例验证的是首次
    # 警告行为，显式复位以保证与执行顺序无关。
    monkeypatch.setattr(config_mod, "_LEGACY_GATEWAY_WARNED", False)
    workspace.config_path.write_text(
        "managerPort: 17800\nstaticGateway: nginx  # 历史值\n", encoding="utf-8"
    )
    with caplog.at_level(logging.WARNING, logger="local_webpage_access.config"):
        cfg = load_config(workspace)
        assert cfg.staticGateway == "builtin"
        warnings_first = [
            r for r in caplog.records if "nginx" in r.getMessage()
        ]
        assert len(warnings_first) == 1
        load_config(workspace)  # 同进程第二次不再警告
        assert len([r for r in caplog.records if "nginx" in r.getMessage()]) == 1
    # 加载阶段不改写文件
    assert "staticGateway: nginx" in workspace.config_path.read_text(encoding="utf-8")


def test_other_invalid_gateway_still_fails_closed(workspace) -> None:
    workspace.config_path.write_text(
        "managerPort: 17800\nstaticGateway: traefik\n", encoding="utf-8"
    )
    with pytest.raises(Exception, match="staticGateway"):
        load_config(workspace)


def test_updater_persists_nginx_migration_with_backup(workspace) -> None:
    """067.c：update 迁移阶段备份后原子写回 builtin；可重跑幂等。"""
    workspace.config_path.write_text(
        "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n"
        "staticGateway: nginx  # 历史值\n",
        encoding="utf-8",
    )
    cfg = load_config(workspace)
    missing, written = migrate_config_defaults(workspace, cfg)

    assert written is True
    assert any("nginx→builtin" in m for m in missing)
    raw = workspace.config_path.read_text(encoding="utf-8")
    assert "staticGateway: builtin" in raw and "nginx  # 历史值" not in raw
    # 行内注释保留
    assert "staticGateway: builtin  # 历史值" in raw
    # 备份保留原文件
    backup = workspace.config_path.with_suffix(".yml.bak")
    assert "staticGateway: nginx" in backup.read_text(encoding="utf-8")

    # 重跑幂等：无 nginx、无缺失键 → 不再写盘
    missing2, written2 = migrate_config_defaults(workspace, load_config(workspace))
    assert written2 is False and missing2 == []


def test_updater_does_not_rewrite_nginx_lookalikes(workspace) -> None:
    """``nginx-custom`` / ``nginx2`` 不是历史值，迁移不得改写。"""
    original = (
        "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n"
        "staticGateway: nginx-custom\n"
    )
    workspace.config_path.write_text(original, encoding="utf-8")
    missing, _written = migrate_config_defaults(workspace, Config())
    raw = workspace.config_path.read_text(encoding="utf-8")
    assert "staticGateway: nginx-custom" in raw
    assert "builtin" not in raw.split("staticGateway:", 1)[1].splitlines()[0]
    assert not any("nginx→builtin" in item for item in missing)

    workspace.config_path.write_text(
        "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n"
        "staticGateway: nginx2\n",
        encoding="utf-8",
    )
    missing2, _written2 = migrate_config_defaults(workspace, Config())
    raw2 = workspace.config_path.read_text(encoding="utf-8")
    assert "staticGateway: nginx2" in raw2
    assert not any("nginx→builtin" in item for item in missing2)


def test_updater_migration_failure_keeps_original(workspace, monkeypatch) -> None:
    """067.c：备份失败（目录只读）→ 中止写回，原文件保持 nginx。"""
    workspace.config_path.write_text(
        "managerPort: 17800\nstaticGateway: nginx\n", encoding="utf-8"
    )
    cfg = load_config(workspace)
    ws_root = workspace.config_path.parent
    mode = ws_root.stat().st_mode
    try:
        os.chmod(ws_root, 0o500)
        _missing, written = migrate_config_defaults(workspace, cfg)
        assert written is False
        assert "staticGateway: nginx" in workspace.config_path.read_text(encoding="utf-8")
    finally:
        os.chmod(ws_root, mode)
