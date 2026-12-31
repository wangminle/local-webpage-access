"""CLI 真实入口契约测试：覆盖 alias/ca/daemon/probe/registry/mcp/gateway/autostart 命令路由与输出契约。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from local_webpage_access.cli import app
from local_webpage_access.config import Config
from local_webpage_access.errors import LwaError
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from tests.scripts._helpers import make_static_manifest

runner = CliRunner()


class _NoCloseProxy:
    """透传 Registry 方法但屏蔽 CLI 内部 close()，由 pytest 夹具统一收尾关闭连接。"""

    def __init__(self, target: Registry) -> None:
        self._target = target

    def close(self) -> None:
        return None

    def __getattr__(self, name: str):
        return getattr(self._target, name)


def _bind_cli_workspace(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Workspace,
    config: Config,
    registry: Registry | None = None,
) -> None:
    """将 CLI 工作区解析定向到临时 workspace，不污染真实环境。"""
    monkeypatch.setenv("LWA_WORKSPACE", str(workspace.root))
    if not workspace.config_path.is_file():
        workspace.config_path.write_text("staticGateway: builtin\n", encoding="utf-8")
    if registry is not None:
        proxy = _NoCloseProxy(registry)

        def _fake_open():
            return workspace, config, proxy

        for mod in (
            "local_webpage_access.cli._common",
            "local_webpage_access.cli.alias",
            "local_webpage_access.cli.autostart",
            "local_webpage_access.cli.daemon",
            "local_webpage_access.cli.gateway",
            "local_webpage_access.cli.probe",
            "local_webpage_access.cli.registry",
        ):
            monkeypatch.setattr(f"{mod}.open_workspace_registry", _fake_open, raising=False)


# ---- lwa alias set / clear -------------------------------------------------


def test_cli_alias_set_and_clear_contracts(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bind_cli_workspace(monkeypatch, workspace, config, registry)

    # 1) 设置成功：route_url + live_verified + html_warnings + html_verified=False
    monkeypatch.setattr(
        "local_webpage_access.path_alias.set_instance_path_alias",
        lambda *_a, **_kw: SimpleNamespace(
            unchanged=False,
            route_url="http://192.168.1.10:8080/demo/",
            compat_check_skipped=False,
            live_verified=True,
            html_warnings=["/favicon.ico"],
            html_verified=False,
        ),
    )
    res = runner.invoke(app, ["alias", "set", "demo", "demo"])
    assert res.exit_code == 0
    assert "已设置路径别名：/demo/" in res.output
    assert "别名活验证已通过" in res.output
    assert "/favicon.ico" in res.output
    assert "未验证入口 HTML" in res.output

    # 2) --skip-compat-check 与 unchanged 分支
    monkeypatch.setattr(
        "local_webpage_access.path_alias.set_instance_path_alias",
        lambda *_a, **_kw: SimpleNamespace(
            unchanged=False,
            route_url=None,
            compat_check_skipped=True,
            live_verified=False,
            html_warnings=[],
            html_verified=True,
        ),
    )
    res = runner.invoke(app, ["alias", "set", "demo", "demo", "--skip-compat-check"])
    assert res.exit_code == 0 and "已跳过入口 HTML 守卫与别名活验证" in res.output

    monkeypatch.setattr(
        "local_webpage_access.path_alias.set_instance_path_alias",
        lambda *_a, **_kw: SimpleNamespace(unchanged=True),
    )
    res = runner.invoke(app, ["alias", "set", "demo", "demo"])
    assert res.exit_code == 0 and "路径别名未变化" in res.output

    # 3) clear：未设置 vs 清除成功 vs LwaError
    res = runner.invoke(app, ["alias", "clear", "demo"])
    assert res.exit_code == 0 and "本无路径别名" in res.output

    monkeypatch.setattr(
        "local_webpage_access.path_alias.set_instance_path_alias",
        lambda *_a, **_kw: SimpleNamespace(unchanged=False),
    )
    res = runner.invoke(app, ["alias", "clear", "demo"])
    assert res.exit_code == 0 and "已清除实例 demo 的路径别名" in res.output

    def _boom(*_a, **_kw):
        raise LwaError("别名冲突", code="ALIAS_CONFLICT")

    monkeypatch.setattr("local_webpage_access.path_alias.set_instance_path_alias", _boom)
    assert runner.invoke(app, ["alias", "set", "demo", "bad"]).exit_code == 1
    assert runner.invoke(app, ["alias", "clear", "demo"]).exit_code == 1


# ---- lwa ca export ---------------------------------------------------------


def test_cli_ca_export_contracts(
    workspace: Workspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) 工作区不存在 → exit 1
    monkeypatch.setenv("LWA_WORKSPACE", str(tmp_path / "missing-ws"))
    res = runner.invoke(app, ["ca", "export"])
    assert res.exit_code == 1

    # 2) 工作区存在但根证书缺失 → exit 1 + 提示
    monkeypatch.setenv("LWA_WORKSPACE", str(workspace.root))
    workspace.config_path.write_text("staticGateway: caddy\n", encoding="utf-8")
    cert_path = tmp_path / "pki" / "root.crt"
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.caddy_root_cert_path",
        lambda _ws: cert_path,
    )
    res = runner.invoke(app, ["ca", "export"])
    assert res.exit_code == 1 and "未找到内部 CA 根证书" in res.output

    # 3) 导出到目录与指定文件路径（含 SHA-256 指纹）
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_bytes(b"FAKE-CA-CERT")
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.caddy_root_cert_fingerprint",
        lambda _ws: "AA:BB:CC:DD",
    )
    out_dir = tmp_path / "export-dir"
    out_dir.mkdir()
    res = runner.invoke(app, ["ca", "export", "--out", str(out_dir)])
    assert res.exit_code == 0
    assert (out_dir / "lwa-root-ca.crt").read_bytes() == b"FAKE-CA-CERT"
    assert "SHA-256 指纹：AA:BB:CC:DD" in res.output

    out_file = tmp_path / "custom" / "my-ca.crt"
    res2 = runner.invoke(app, ["ca", "export", "-o", str(out_file)])
    assert res2.exit_code == 0 and out_file.read_bytes() == b"FAKE-CA-CERT"


# ---- lwa daemon on / off / status ------------------------------------------


def test_cli_daemon_on_off_status_contracts(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bind_cli_workspace(monkeypatch, workspace, config, registry)

    # on 成功 / 失败
    monkeypatch.setattr(
        "local_webpage_access.daemon.start_daemon", lambda _ws, _cfg, poll_interval=None: 4321
    )
    res = runner.invoke(app, ["daemon", "on", "--poll", "2"])
    assert res.exit_code == 0 and "pid=4321" in res.output

    monkeypatch.setattr(
        "local_webpage_access.daemon.start_daemon",
        lambda *_a, **_kw: (_ for _ in ()).throw(LwaError("启动失败")),
    )
    assert runner.invoke(app, ["daemon", "on"]).exit_code == 1

    # off：自启动停用失败阻断 / 停止成功 / 超时提示 / 异常
    monkeypatch.setattr(
        "local_webpage_access.cli.daemon.coordinated_autostart_disable",
        lambda _ws, _name: ("自启动单元无法停用", False),
    )
    res = runner.invoke(app, ["daemon", "off"])
    assert res.exit_code == 1 and "无法停用" in res.output

    monkeypatch.setattr(
        "local_webpage_access.cli.daemon.coordinated_autostart_disable",
        lambda _ws, _name: ("已停用自启动", True),
    )
    monkeypatch.setattr("local_webpage_access.daemon.stop_daemon", lambda _ws: True)
    res = runner.invoke(app, ["daemon", "off"])
    assert res.exit_code == 0 and "daemon 已停止" in res.output

    monkeypatch.setattr("local_webpage_access.daemon.stop_daemon", lambda _ws: False)
    res = runner.invoke(app, ["daemon", "off"])
    assert res.exit_code == 0 and "未在超时内退出" in res.output

    # status 三态：running / enabled-but-dead / disabled / LwaError
    monkeypatch.setattr(
        "local_webpage_access.daemon.daemon_status",
        lambda _ws: {"running": True, "enabled": True, "pid": 999, "pollInterval": 5},
    )
    assert "运行中" in runner.invoke(app, ["daemon", "status"]).output

    monkeypatch.setattr(
        "local_webpage_access.daemon.daemon_status",
        lambda _ws: {"running": False, "enabled": True, "pid": 999, "pollInterval": 5},
    )
    assert "未检测到进程" in runner.invoke(app, ["daemon", "status"]).output

    monkeypatch.setattr(
        "local_webpage_access.daemon.daemon_status",
        lambda _ws: {"running": False, "enabled": False, "pid": None, "pollInterval": 5},
    )
    assert "未开启" in runner.invoke(app, ["daemon", "status"]).output

    monkeypatch.setattr(
        "local_webpage_access.daemon.daemon_status",
        lambda _ws: (_ for _ in ()).throw(LwaError("读取失败")),
    )
    assert runner.invoke(app, ["daemon", "status"]).exit_code == 1


# ---- lwa probe show / set / auto / reset -----------------------------------


def test_cli_probe_lifecycle_contracts(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bind_cli_workspace(monkeypatch, workspace, config, registry)
    workspace.ensure_app_dirs("demo")
    manifest = make_static_manifest("demo")
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)

    # 不存在的实例 → exit 1
    assert runner.invoke(app, ["probe", "show", "missing"]).exit_code == 1
    assert runner.invoke(app, ["probe", "set", "missing", "/health"]).exit_code == 1
    assert runner.invoke(app, ["probe", "reset", "missing", "--yes"]).exit_code == 1
    assert runner.invoke(app, ["probe", "auto", "missing", "off"]).exit_code == 1

    # set 新增（不带前导 / 自动归一化 + --disable-auto）& 覆盖更新同路径
    res = runner.invoke(
        app,
        ["probe", "set", "demo", "healthz", "--expected-status", "204", "--disable-auto"],
    )
    assert res.exit_code == 0 and "/healthz" in res.output
    res = runner.invoke(
        app,
        ["probe", "set", "demo", "/healthz", "--expected-status", "200", "--description", "就绪检查"],
    )
    assert res.exit_code == 0

    # show 返回 JSON，包含已合并探针
    res = runner.invoke(app, ["probe", "show", "demo"])
    assert res.exit_code == 0
    payload = json.loads(res.output)
    assert payload["overrides"]["disableAutoProbes"] is True
    assert payload["overrides"]["probes"][0]["expectedStatus"] == 200

    # auto 非法值拒 / on / off
    assert runner.invoke(app, ["probe", "auto", "demo", "maybe"]).exit_code == 1
    assert runner.invoke(app, ["probe", "auto", "demo", "on"]).exit_code == 0
    assert runner.invoke(app, ["probe", "auto", "demo", "off"]).exit_code == 0

    # reset 取消确认不清空；--yes 清空
    res_cancel = runner.invoke(app, ["probe", "reset", "demo"], input="n\n")
    assert res_cancel.exit_code == 0
    assert json.loads(runner.invoke(app, ["probe", "show", "demo"]).output)["overrides"]["probes"]

    res_ok = runner.invoke(app, ["probe", "reset", "demo", "--yes"])
    assert res_ok.exit_code == 0 and "已清除" in res_ok.output
    assert not json.loads(runner.invoke(app, ["probe", "show", "demo"]).output)["overrides"]


# ---- lwa registry check / repair -------------------------------------------


def test_cli_registry_check_and_repair_contracts(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bind_cli_workspace(monkeypatch, workspace, config, registry)

    # 1) 无孤儿：文本与 JSON
    res = runner.invoke(app, ["registry", "check"])
    assert res.exit_code == 0 and "无孤儿数据" in res.output
    assert json.loads(runner.invoke(app, ["registry", "check", "--json"]).output)["count"] == 0
    assert runner.invoke(app, ["registry", "repair"]).exit_code == 0
    assert json.loads(runner.invoke(app, ["registry", "repair", "--json"]).output)["deleted"] == 0

    # 2) 有孤儿：check 展示聚合、repair 非 TTY 缺 --yes 拒绝、加 --yes 清理
    orphans = [
        {"table": "events", "instance_id": "ghost-a"},
        {"table": "events", "instance_id": "ghost-b"},
    ]
    monkeypatch.setattr(registry, "find_orphan_rows", lambda: orphans)
    monkeypatch.setattr(registry, "purge_orphan_rows", lambda: 2)

    res = runner.invoke(app, ["registry", "check"])
    assert res.exit_code == 0 and "发现 2 条孤儿数据" in res.output and "ghost-a" in res.output

    # 非 TTY 未带 --yes → exit 1
    res_block = runner.invoke(app, ["registry", "repair"])
    assert res_block.exit_code == 1 and "--yes" in res_block.output

    # --yes 文本与 JSON
    res_yes = runner.invoke(app, ["registry", "repair", "--yes"])
    assert res_yes.exit_code == 0 and "已清理 2 条" in res_yes.output
    assert json.loads(runner.invoke(app, ["registry", "repair", "--yes", "--json"]).output) == {
        "deleted": 2
    }


# ---- lwa mcp --workspace ---------------------------------------------------


def test_cli_mcp_fatal_diagnostics_and_dispatch(
    workspace: Workspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) 缺 MCP SDK → 双通道 JSON 诊断 + exit 1
    monkeypatch.setattr("local_webpage_access.cli.mcp._sdk_available", lambda: False)
    res = runner.invoke(app, ["mcp", "--workspace", str(workspace.root)])
    assert res.exit_code == 1 and '"lwaMcpFatal": "missing-dependency"' in res.output

    # 2) 非绝对路径 → workspace-not-absolute
    monkeypatch.setattr("local_webpage_access.cli.mcp._sdk_available", lambda: True)
    res = runner.invoke(app, ["mcp", "--workspace", "relative/ws"])
    assert res.exit_code == 1 and '"lwaMcpFatal": "workspace-not-absolute"' in res.output

    # 3) 未初始化目录 → workspace-invalid
    empty_dir = tmp_path / "uninit"
    empty_dir.mkdir()
    res = runner.invoke(app, ["mcp", "--workspace", str(empty_dir)])
    assert res.exit_code == 1 and '"lwaMcpFatal": "workspace-invalid"' in res.output

    # 4) 合法工作区：调用 run_stdio_server & LwaError 映射 lwa-error
    workspace.config_path.write_text("staticGateway: builtin\n", encoding="utf-8")
    called = []
    monkeypatch.setattr(
        "local_webpage_access.mcp.server.run_stdio_server", lambda ws: called.append(ws.root)
    )
    res = runner.invoke(app, ["mcp", "--workspace", str(workspace.root)])
    assert res.exit_code == 0 and called == [workspace.root]

    monkeypatch.setattr(
        "local_webpage_access.mcp.server.run_stdio_server",
        lambda _ws: (_ for _ in ()).throw(LwaError("bridge failed")),
    )
    res = runner.invoke(app, ["mcp", "--workspace", str(workspace.root)])
    assert res.exit_code == 1 and '"lwaMcpFatal": "lwa-error"' in res.output


# ---- lwa gateway on / off / status / switch --------------------------------


def test_cli_gateway_on_off_status_and_switch_contracts(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.staticGateway = "caddy"
    _bind_cli_workspace(monkeypatch, workspace, config, registry)

    # 1) _require_caddy_version 拒绝：非 caddy / 无二进制 / 版本过低
    config.staticGateway = "builtin"
    res = runner.invoke(app, ["gateway", "on"])
    assert res.exit_code == 1 and "仅适用于 caddy 后端" in res.output

    config.staticGateway = "caddy"
    monkeypatch.setattr("shutil.which", lambda _name: None)
    res = runner.invoke(app, ["gateway", "on"])
    assert res.exit_code == 1 and "未找到 caddy" in res.output

    monkeypatch.setattr("shutil.which", lambda _name: "/usr/local/bin/caddy")
    monkeypatch.setattr(
        "subprocess.run",
        lambda *_a, **_kw: subprocess.CompletedProcess(["caddy", "version"], 0, "v2.0.0", ""),
    )
    res = runner.invoke(app, ["gateway", "on"])
    assert res.exit_code == 1 and "不满足要求" in res.output

    # 2) gateway on 成功 + access review 通过 / 异常分支
    monkeypatch.setattr(
        "subprocess.run",
        lambda *_a, **_kw: subprocess.CompletedProcess(["caddy", "version"], 0, "v2.11.4", ""),
    )
    monkeypatch.setattr("local_webpage_access.gateway_switch.rewrite_alias_fragments", lambda *a: None)
    monkeypatch.setattr("local_webpage_access.gateway_service.start_gateway", lambda *a, **kw: 7777)
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda _cfg: "192.168.1.20")
    monkeypatch.setattr(
        "local_webpage_access.access_workflow.run_access_pass",
        lambda *a, **kw: SimpleNamespace(
            review=SimpleNamespace(has_failures=False), review_error=None
        ),
    )
    monkeypatch.setattr(
        "local_webpage_access.access.maybe_rebuild_after_review",
        lambda *a, **kw: SimpleNamespace(all_ok=True),
    )
    monkeypatch.setattr(
        "local_webpage_access.access.format_review_report",
        lambda *_a, **_kw: "review ok",
    )
    res = runner.invoke(app, ["gateway", "on"])
    assert res.exit_code == 0 and "pid=7777" in res.output and "review ok" in res.output

    monkeypatch.setattr(
        "local_webpage_access.access_workflow.run_access_pass",
        lambda *a, **kw: SimpleNamespace(review=None, review_error="probe failed"),
    )
    res = runner.invoke(app, ["gateway", "on"])
    assert res.exit_code == 1 and "访问复核失败" in res.output

    # 3) gateway off：自启停用失败 / stop 失败 / 成功
    monkeypatch.setattr(
        "local_webpage_access.cli.gateway.coordinated_autostart_disable",
        lambda _ws, _name: ("自启未停用", False),
    )
    assert runner.invoke(app, ["gateway", "off"]).exit_code == 1

    monkeypatch.setattr(
        "local_webpage_access.cli.gateway.coordinated_autostart_disable",
        lambda _ws, _name: (None, True),
    )
    monkeypatch.setattr("local_webpage_access.gateway_service.stop_gateway", lambda *a: False)
    assert runner.invoke(app, ["gateway", "off"]).exit_code == 1
    monkeypatch.setattr("local_webpage_access.gateway_service.stop_gateway", lambda *a: True)
    res = runner.invoke(app, ["gateway", "off"])
    assert res.exit_code == 0 and "网关已停止" in res.output

    # 4) gateway status：orphanMaster vs 未运行
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.gateway_status",
        lambda *a: {
            "orphanMaster": True,
            "running": True,
            "backend": "builtin",
            "configured": "builtin",
            "enabled": False,
            "pid": 888,
            "adminPort": 2019,
            "port": 8080,
        },
    )
    res = runner.invoke(app, ["gateway", "status"])
    assert res.exit_code == 0 and "残留 Caddy master" in res.output

    monkeypatch.setattr(
        "local_webpage_access.gateway_service.gateway_status",
        lambda *a: {
            "orphanMaster": False,
            "running": False,
            "backend": "caddy",
            "configured": "caddy",
            "enabled": False,
            "pid": None,
            "adminPort": 2019,
            "port": None,
        },
    )
    res = runner.invoke(app, ["gateway", "status"])
    assert res.exit_code == 0 and "lwa gateway on" in res.output

    # 5) gateway switch：noop / dry-run / 失败 degraded / 成功但 access_ok=False / JSON LwaError
    monkeypatch.setattr(
        "local_webpage_access.gateway_switch.switch_gateway",
        lambda *a, **kw: SimpleNamespace(
            noop=True,
            ok=True,
            degraded=False,
            access_ok=None,
            from_backend="caddy",
            to_backend="caddy",
            error=None,
            repair_hint=None,
            plan=None,
            to_dict=lambda: {"ok": True, "noop": True},
        ),
    )
    res = runner.invoke(app, ["gateway", "switch", "caddy"])
    assert res.exit_code == 0 and "noop" in res.output
    assert json.loads(runner.invoke(app, ["gateway", "switch", "caddy", "--json"]).output)["noop"]

    monkeypatch.setattr(
        "local_webpage_access.gateway_switch.switch_gateway",
        lambda *a, **kw: SimpleNamespace(
            noop=False,
            ok=True,
            degraded=False,
            access_ok=None,
            from_backend="caddy",
            to_backend="builtin",
            error=None,
            repair_hint=None,
            plan=SimpleNamespace(
                notes=["将切换为 builtin"],
                instances=[{"id": "demo", "action": "restart", "hostPort": 21001, "routeHost": None}],
            ),
            to_dict=lambda: {"ok": True, "dryRun": True},
        ),
    )
    res = runner.invoke(app, ["gateway", "switch", "builtin", "--dry-run"])
    assert res.exit_code == 0 and "[dry-run] caddy → builtin" in res.output

    monkeypatch.setattr(
        "local_webpage_access.gateway_switch.switch_gateway",
        lambda *a, **kw: SimpleNamespace(
            noop=False,
            ok=False,
            degraded=True,
            access_ok=None,
            from_backend="caddy",
            to_backend="builtin",
            error="rollback failed",
            repair_hint="lwa doctor",
            plan=None,
            to_dict=lambda: {"ok": False, "degraded": True},
        ),
    )
    res = runner.invoke(app, ["gateway", "switch", "builtin"])
    assert res.exit_code == 1 and "degraded" in res.output and "lwa doctor" in res.output

    monkeypatch.setattr(
        "local_webpage_access.gateway_switch.switch_gateway",
        lambda *a, **kw: SimpleNamespace(
            noop=False,
            ok=True,
            degraded=False,
            access_ok=False,
            from_backend="caddy",
            to_backend="builtin",
            error=None,
            repair_hint=None,
            plan=None,
            to_dict=lambda: {"ok": True, "accessOk": False},
        ),
    )
    res = runner.invoke(app, ["gateway", "switch", "builtin"])
    assert res.exit_code == 1 and "未假绿" in res.output

    monkeypatch.setattr(
        "local_webpage_access.gateway_switch.switch_gateway",
        lambda *a, **kw: (_ for _ in ()).throw(LwaError("非法后端", code="INVALID_BACKEND")),
    )
    res = runner.invoke(app, ["gateway", "switch", "unknown", "--json"])
    assert res.exit_code == 1
    assert json.loads(res.stdout)["code"] == "INVALID_BACKEND"


# ---- lwa autostart install / enable / disable / uninstall / status / check / repair


def test_cli_autostart_commands_contracts(
    workspace: Workspace, config: Config, registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import autostart as asm

    _bind_cli_workspace(monkeypatch, workspace, config, registry)

    unit_file = tmp_path / "lwa-manager.plist"
    unit_file.write_text("plist", encoding="utf-8")
    unit = SimpleNamespace(name="manager", path=unit_file, legacy=True)
    bad_cmd = SimpleNamespace(ok=False, cmd=["launchctl", "load"], returncode=1, stderr="perm denied")

    # 1) install：成功含 WSL 脚本/linger 提示、以及 enable 失败退出 1
    monkeypatch.setattr(
        asm,
        "install",
        lambda *a, **kw: SimpleNamespace(
            platform="macos",
            services=["manager"],
            written=[unit],
            enabled=True,
            enable_ok=True,
            enable_outcomes=[],
            linger_attempted=True,
            linger_ok=False,
            wsl_windows_script="schtasks /create",
            notes=["请检查权限"],
        ),
    )
    res = runner.invoke(app, ["autostart", "install"])
    assert res.exit_code == 0 and "已启用" in res.output and "enable-linger 失败" in res.output

    monkeypatch.setattr(
        asm,
        "install",
        lambda *a, **kw: SimpleNamespace(
            platform="macos",
            services=["manager"],
            written=[unit],
            enabled=True,
            enable_ok=False,
            enable_outcomes=[bad_cmd],
            linger_attempted=False,
            linger_ok=True,
            wsl_windows_script="",
            notes=[],
        ),
    )
    assert runner.invoke(app, ["autostart", "install"]).exit_code == 1

    # 2) enable / disable / uninstall 成功与失败
    monkeypatch.setattr(asm, "enable", lambda *a, **kw: SimpleNamespace(success=True, outcomes=[]))
    assert runner.invoke(app, ["autostart", "enable", "--service", "manager"]).exit_code == 0
    monkeypatch.setattr(
        asm, "disable", lambda *a, **kw: SimpleNamespace(success=False, outcomes=[bad_cmd])
    )
    assert runner.invoke(app, ["autostart", "disable", "--service", "manager"]).exit_code == 1
    monkeypatch.setattr(
        asm, "uninstall", lambda *a, **kw: SimpleNamespace(success=True, outcomes=[])
    )
    assert runner.invoke(app, ["autostart", "uninstall", "--purge-linger"]).exit_code == 0

    # 3) status：JSON 契约 + 文本模式 + 不支持平台退出码
    fake_backend = SimpleNamespace(
        unit_path=lambda name: unit_file,
        is_legacy=lambda name: name == "manager",
    )
    monkeypatch.setattr(asm, "detect_platform", lambda: "macos")
    monkeypatch.setattr(asm, "select_backend", lambda: fake_backend)
    monkeypatch.setattr(asm, "installed_services", lambda _ws, _b: ["manager", "daemon", "gateway"])
    monkeypatch.setattr(asm, "is_service_loaded", lambda _n: True)
    monkeypatch.setattr(asm, "service_supervision_mode", lambda _n: asm.SERVICE_MODE_BARE)
    monkeypatch.setattr("local_webpage_access.daemon.is_running", lambda _ws: True)
    monkeypatch.setattr(
        "local_webpage_access.manager_service.manager_status", lambda *a: {"running": True}
    )
    monkeypatch.setattr("local_webpage_access.gateway_service.is_gateway_running", lambda *a: False)

    res_json = runner.invoke(app, ["autostart", "status", "--json"])
    assert res_json.exit_code == 0
    assert json.loads(res_json.output)["platform"] == "macos"

    res_txt = runner.invoke(app, ["autostart", "status"])
    assert res_txt.exit_code == 0 and "[manager]" in res_txt.output and "旧 detached" in res_txt.output

    # 4) check：ok/fail + JSON
    item_ok = SimpleNamespace(status="ok", category="unit", name="manager", message="正常", fix=None)
    item_fail = SimpleNamespace(
        status="fail", category="proc", name="daemon", message="未启动", fix="lwa daemon on"
    )
    monkeypatch.setattr(
        asm,
        "run_check",
        lambda *a: SimpleNamespace(
            platform="macos",
            overall="fail",
            items=[item_ok, item_fail],
            to_dict=lambda: {"overall": "fail"},
        ),
    )
    res_chk = runner.invoke(app, ["autostart", "check"])
    assert res_chk.exit_code == 1 and "修复：lwa daemon on" in res_chk.output
    res_chk_json = runner.invoke(app, ["autostart", "check", "--json"])
    assert res_chk_json.exit_code == 1 and json.loads(res_chk_json.output)["overall"] == "fail"

    # 5) repair 成功/失败 & doctor-hints & AutostartError 退出码
    monkeypatch.setattr(
        asm,
        "repair",
        lambda *a, **kw: (
            SimpleNamespace(written=[unit], enable_ok=True, enable_outcomes=[]),
            ["重写 manager plist"],
        ),
    )
    res_rep = runner.invoke(app, ["autostart", "repair"])
    assert res_rep.exit_code == 0 and "修复完成" in res_rep.output

    monkeypatch.setattr(asm, "doctor_hints", lambda *a: "人工待办清单")
    assert "人工待办清单" in runner.invoke(app, ["autostart", "doctor-hints"]).output

    monkeypatch.setattr(
        asm,
        "select_backend",
        lambda: (_ for _ in ()).throw(asm.AutostartError("Windows 暂不支持")),
    )
    res_unsup = runner.invoke(app, ["autostart", "status"])
    assert res_unsup.exit_code == asm.EXIT_UNSUPPORTED
