"""W00 基线测试：init→manager 启动链与旧工作区样本（W00.01 / W00.02）。

这些用例只固化 0.10.4（``07c8c28``）的既有行为，不包含新可见范围模型。
后续 W03 把默认监听改为仅本机时，应在新测试文件中写失败用例并同步更新本文件；
W00 本身不遗留失败测试。测试只用替身捕获第一次监听参数，不启动真实服务。
"""

from __future__ import annotations

import ipaddress
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from local_webpage_access.config import Config, PortPool, example_config_text, load_config
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.registry.connection import CURRENT_SCHEMA_VERSION, get_schema_version

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "visibility_baseline"
LEGACY_CONFIG = FIXTURES / "legacy-local-web.yml"
LEGACY_DB = FIXTURES / "legacy-registry-schema8.sqlite"


IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
ALLOWED_FIXTURE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)


def _assert_sanitized_fixture_text(value: str) -> None:
    lowered = value.lower()
    assert "/users/" not in lowered
    assert "/home/" not in lowered
    assert "c:\\users\\" not in lowered
    for match in IPV4_RE.finditer(value):
        address = ipaddress.ip_address(match.group())
        assert address == ipaddress.ip_address("127.0.0.1") or any(
            address in network for network in ALLOWED_FIXTURE_NETWORKS
        )


@pytest.fixture()
def fresh_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    """初始化隔离工作区，并阻止 init 拉起真实 manager。"""
    from local_webpage_access.init_workspace import init_workspace

    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager",
        lambda *a, **k: None,
    )
    root = tmp_path / "ws"
    init_workspace(root)
    return Workspace(root)


def test_init_chain_wildcard_config_and_spawn_without_host_arg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """init → 写配置 → 打开 registry → maybe_start_manager → 后台 spawn 参数。"""
    from local_webpage_access import manager_service
    from local_webpage_access.init_workspace import init_workspace

    spawns: list[tuple[list[str], dict]] = []

    class FakePopen:
        def __init__(self, cmd: list[str], **kwargs) -> None:
            self.pid = 4242
            spawns.append((cmd, kwargs))

    monkeypatch.setattr(manager_service.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(manager_service, "is_running", lambda *a, **k: False)
    monkeypatch.setattr(manager_service, "health_matches_workspace", lambda *a, **k: False)
    monkeypatch.setattr(manager_service, "health_ok", lambda *a, **k: False)
    monkeypatch.setattr(manager_service, "_wait_for_health", lambda *a, **k: True)

    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)

    raw = ws.config_path.read_text(encoding="utf-8")
    assert "managerHost: 0.0.0.0" in raw
    config = load_config(ws)
    assert config.managerHost == "0.0.0.0"
    assert config.managerPort == 17800
    assert config.managerEnabled is True

    assert len(spawns) == 1
    cmd, kwargs = spawns[0]
    assert cmd == [
        sys.executable,
        "-m",
        "local_webpage_access.manager_service",
        "--workspace",
        str(root),
    ]
    assert "--host" not in cmd
    assert kwargs["start_new_session"] is True

    state = manager_service.read_state(ws)
    assert state is not None
    assert state.host == "0.0.0.0"
    assert state.port == 17800
    assert state.pid == 4242

    conn = sqlite3.connect(ws.db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION == 8
    finally:
        conn.close()


def _install_fake_uvicorn(monkeypatch: pytest.MonkeyPatch) -> dict:
    from local_webpage_access import manager_api

    captured: dict = {}

    class FakeUvicornConfig:
        def __init__(self, app, **kwargs) -> None:
            captured.update(kwargs)

    class FakeServer:
        def __init__(self, config_obj) -> None:
            self.config_obj = config_obj

        def run(self) -> None:
            captured["ran"] = True

    monkeypatch.setitem(
        sys.modules,
        "uvicorn",
        SimpleNamespace(Config=FakeUvicornConfig, Server=FakeServer),
    )
    monkeypatch.setattr(manager_api, "ensure_token", lambda workspace: "test-token")
    monkeypatch.setattr(manager_api, "create_app", lambda *a, **k: object())
    return captured


@pytest.mark.parametrize(
    ("gateway_tls", "expected_host"),
    [("off", "0.0.0.0"), ("internal", "127.0.0.1")],
)
def test_background_service_main_binds_config_host_and_tls_forces_loopback(
    fresh_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    gateway_tls: str,
    expected_host: str,
) -> None:
    """后台真实子进程入口不传 host；最终 uvicorn 绑定由配置与 TLS 决定。"""
    from local_webpage_access import manager_service

    config = Config(
        managerHost="0.0.0.0",
        managerPort=17891,
        staticGateway="caddy",
        gatewayTls=gateway_tls,
        portPool=PortPool(start=21000, end=21050),
    )
    captured = _install_fake_uvicorn(monkeypatch)
    monkeypatch.setattr("local_webpage_access.config.load_config", lambda workspace: config)
    monkeypatch.setattr(
        sys,
        "argv",
        ["lwa-manager", "--workspace", str(fresh_workspace.root)],
    )

    assert manager_service.run_service_main() == 0
    assert captured["host"] == expected_host
    assert captured["port"] == 17891
    assert captured["ran"] is True


def _foreground_manager_start(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Workspace,
    config: Config,
    *,
    host: str | None,
) -> dict:
    from local_webpage_access import manager_api
    from local_webpage_access.cli import manager as manager_cli

    captured = _install_fake_uvicorn(monkeypatch)

    class FakeRegistry:
        def close(self) -> None:
            captured["registry_closed"] = True

    monkeypatch.setattr(
        manager_cli, "open_workspace_registry", lambda: (workspace, config, FakeRegistry())
    )
    monkeypatch.setattr(manager_api, "maybe_rotate_token", lambda *a, **k: None)
    monkeypatch.setattr(manager_api, "read_token", lambda workspace: "test-token")

    args = ["start"]
    if host is not None:
        args.extend(["--host", host])
    result = CliRunner().invoke(manager_cli.app, args)
    captured["exit_code"] = result.exit_code
    captured["output"] = result.output
    return captured


@pytest.mark.parametrize("host", [None, "0.0.0.0", "127.0.0.1", "192.0.2.20"])
def test_manager_start_cli_host_omitted_vs_explicit(
    fresh_workspace: Workspace, monkeypatch: pytest.MonkeyPatch, host: str | None
) -> None:
    """Typer 解析省略/显式 --host，真实 run_manager 最终绑定到对应地址。"""
    config = Config(
        managerHost="0.0.0.0",
        managerPort=17892,
        staticGateway="builtin",
        portPool=PortPool(start=21000, end=21050),
    )
    captured = _foreground_manager_start(monkeypatch, fresh_workspace, config, host=host)
    expected = config.managerHost if host is None else host
    assert captured["exit_code"] == 0, captured["output"]
    assert captured["host"] == expected
    assert captured["port"] == 17892
    assert captured["ran"] is True
    assert captured["registry_closed"] is True


def test_manager_start_cli_omitted_host_tls_gap_baseline(
    fresh_workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧版真实前台 TLS 链省略 --host 后，uvicorn 仍绑定 0.0.0.0。"""
    config = Config(
        managerHost="0.0.0.0",
        managerPort=17893,
        staticGateway="caddy",
        gatewayTls="internal",
        portPool=PortPool(start=21000, end=21050),
    )
    captured = _foreground_manager_start(monkeypatch, fresh_workspace, config, host=None)
    assert captured["exit_code"] == 0, captured["output"]
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 17893
    assert captured["ran"] is True


def test_manager_on_background_passes_config_without_host_override(
    fresh_workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后台 on 只传 workspace/config；监听地址由子进程读取配置决定。"""
    from local_webpage_access import manager_api, manager_service, ports
    from local_webpage_access.cli import manager as manager_cli

    config = load_config(fresh_workspace)
    captured: dict = {}

    class FakeRegistry:
        def close(self) -> None:
            pass

    def fake_start_manager(workspace, config, *, source="manual") -> int:
        captured["config_host"] = config.managerHost
        captured["workspace"] = workspace
        captured["source"] = source
        return 4321

    monkeypatch.setattr(
        manager_cli,
        "open_workspace_registry",
        lambda: (fresh_workspace, config, FakeRegistry()),
    )
    monkeypatch.setattr(manager_api, "maybe_rotate_token", lambda *a, **k: None)
    monkeypatch.setattr(manager_api, "read_token", lambda workspace: "tok")
    monkeypatch.setattr(manager_service, "start_manager", fake_start_manager)
    monkeypatch.setattr(ports, "resolve_lan_ip", lambda config: "192.0.2.10")
    monkeypatch.setattr(ports, "manager_entry_url", lambda config, lan_ip: None)

    manager_cli.manager_on()
    assert captured["config_host"] == "0.0.0.0"
    assert captured["workspace"] == fresh_workspace
    assert captured["source"] == "manual"


def test_default_config_visibility_baseline_fields() -> None:
    raw = example_config_text()
    parsed = yaml.safe_load(raw)
    assert parsed["managerHost"] == "0.0.0.0"
    assert parsed["managerPort"] == 17800
    assert parsed["staticGateway"] == "caddy"
    assert "gatewayTls: off" in raw
    assert parsed["instanceBindHost"] == "0.0.0.0"
    assert not any("visibility" in str(key).lower() for key in parsed)


def test_legacy_config_sample_loads_with_wildcard_defaults(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    shutil.copy2(LEGACY_CONFIG, ws.config_path)

    config = load_config(ws)
    assert config.managerHost == "0.0.0.0"
    assert config.managerPort == 17800
    assert config.staticGateway == "caddy"
    assert config.gatewayTls == "internal"
    assert config.gatewayTlsPort == 8443
    assert config.managerTlsPort == 9443
    assert config.gatewayPlainPort == 8080
    assert config.instanceBindHost == "0.0.0.0"
    assert config.serviceUser == "lwa-demo"
    assert config.nodeFallbackPaths == ["/opt/lwa/node/bin/node"]


def test_legacy_registry_sample_is_schema8_without_visibility_schema(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    shutil.copy2(LEGACY_DB, ws.db_path)

    reg = Registry(ws.db_path)
    reg.open()
    reg.close()

    conn = sqlite3.connect(ws.db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert CURRENT_SCHEMA_VERSION == 8
        assert get_schema_version(conn) == 8
        ids = [r[0] for r in conn.execute("SELECT id FROM instances ORDER BY id")]
        assert ids == [
            "legacy-docker-a",
            "legacy-docker-b",
            "legacy-static-a",
            "legacy-static-b",
        ]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not any("visibility" in name or "grant" in name for name in tables)
        columns = {r[1] for r in conn.execute("PRAGMA table_info(instances)")}
        assert not {"visibility", "visibility_mode", "public_grants"} & columns
        static_rows = list(
            conn.execute(
                "SELECT instance_id, gateway, route_mode, route_host FROM static_sites "
                "ORDER BY instance_id"
            )
        )
        assert [tuple(r) for r in static_rows] == [
            ("legacy-static-a", "caddy", "name", "legacy-static-a"),
            ("legacy-static-b", "caddy", "name", "legacy-static-b"),
        ]
        for table in tables:
            if table in ("sqlite_sequence", "schema_version"):
                continue
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                for value in row:
                    if isinstance(value, str):
                        _assert_sanitized_fixture_text(value)
    finally:
        conn.close()
