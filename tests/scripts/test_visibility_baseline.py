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
    """init → 写配置 → 打开 registry → maybe_start_manager → 后台 spawn 参数。

    W03 起新工作区默认本机回环监听（旧通配默认移至显式 legacy 配置用例）。
    """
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
    assert "managerHost: 127.0.0.1" in raw
    config = load_config(ws)
    assert config.managerHost == "127.0.0.1"
    assert config.visibility is not None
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
    assert state.host == "127.0.0.1"
    assert state.port == 17800
    assert state.pid == 4242

    conn = sqlite3.connect(ws.db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION == 9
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
    assert captured["config_host"] == "127.0.0.1"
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


def test_legacy_registry_sample_migrates_from_schema8_without_visibility_schema(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    shutil.copy2(LEGACY_DB, ws.db_path)

    raw = sqlite3.connect(ws.db_path)
    raw.row_factory = sqlite3.Row
    try:
        assert get_schema_version(raw) == 8
        raw_tables = {
            r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert not any("visibility" in name or "grant" in name for name in raw_tables)
    finally:
        raw.close()

    reg = Registry(ws.db_path)
    reg.open()
    reg.close()
    unchanged = sqlite3.connect(ws.db_path)
    unchanged.row_factory = sqlite3.Row
    try:
        assert get_schema_version(unchanged) == 8
    finally:
        unchanged.close()

    reg = Registry(ws.db_path)
    reg.open(migrate_schema=True)
    reg.close()

    conn = sqlite3.connect(ws.db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert CURRENT_SCHEMA_VERSION == 9
        assert get_schema_version(conn) == 9
        ids = [r[0] for r in conn.execute("SELECT id FROM instances ORDER BY id")]
        assert ids == [
            "legacy-docker-a",
            "legacy-docker-b",
            "legacy-static-a",
            "legacy-static-b",
        ]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "visibility_identities",
            "visibility_grants",
            "visibility_operations",
            "visibility_reservations",
        } <= tables
        columns = {r[1] for r in conn.execute("PRAGMA table_info(instances)")}
        assert not {"visibility", "visibility_mode", "public_grants"} & columns
        for table in (
            "visibility_identities",
            "visibility_grants",
            "visibility_operations",
            "visibility_reservations",
        ):
            assert conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0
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


# ---- W00.04 混合可见范围样本 ------------------------------------------------


SAMPLES = Path(__file__).resolve().parents[1] / "fixtures" / "visibility_samples"


def test_visibility_samples_cover_mixed_scopes_and_unique_markers() -> None:
    import json

    manifest = json.loads((SAMPLES / "manifest.json").read_text(encoding="utf-8"))
    expected = {
        "scratch",
        "album",
        "ledger",
        "demo",
        "blog",
        "root-alpha",
        "root-beta",
    }
    assert set(manifest["sites"]) == expected
    markers: list[str] = []
    for name, meta in manifest["sites"].items():
        marker = meta["marker"]
        markers.append(marker)
        index = (SAMPLES / name / "index.html").read_text(encoding="utf-8")
        assert marker in index
        assert "LWA-SAMPLE-" in index
        _assert_sanitized_fixture_text(index)
        if meta["root_path_required"]:
            assert 'href="/style.css"' in index
            assert 'src="/app.js"' in index
            assert (SAMPLES / name / "style.css").is_file()
            assert (SAMPLES / name / "app.js").is_file()
            assert "LWA-SAMPLE-" in (SAMPLES / name / "app.js").read_text(encoding="utf-8")
    assert len(markers) == len(set(markers))
    # 每个可辨标记都包含实例名，便于 200 页面串站识别
    for name in expected:
        assert name in manifest["sites"][name]["marker"].lower() or name.replace(
            "-", ""
        ) in manifest["sites"][name]["marker"].lower().replace("-", "")
    legacy_names = {item["name"] for item in manifest["legacy_variants"]}
    assert legacy_names == {
        "legacy-alias",
        "legacy-no-alias",
        "legacy-docker",
        "legacy-builtin",
    }
    by_name = {item["name"]: item for item in manifest["legacy_variants"]}
    assert by_name["legacy-alias"]["alias"] == "legacy-alias"
    assert by_name["legacy-no-alias"]["alias"] is None
    assert by_name["legacy-docker"]["kind"] == "docker-compose"
    assert by_name["legacy-builtin"]["gateway"] == "builtin"
    repo_root = Path(__file__).resolve().parents[2]
    for item in manifest["legacy_variants"]:
        assert (repo_root / item["source"]).is_file()


# ---- W00.07 默认安装与回退基线（CHK-585）-----------------------------------


def _run_init_cli(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *args: str,
) -> tuple[object, dict]:
    from local_webpage_access import autostart as asm
    from local_webpage_access import host_bootstrap
    from local_webpage_access.cli import app as cli_app
    from local_webpage_access.host_bootstrap import DockerOfferResult

    captured: dict = {"docker": [], "full": []}

    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.existing_foreign_manager_hint",
        lambda *a, **k: None,
    )

    def fake_docker_offer(**kwargs):
        captured["docker"].append(kwargs)
        return DockerOfferResult(messages=[])

    monkeypatch.setattr(host_bootstrap, "maybe_offer_docker_install", fake_docker_offer)
    monkeypatch.setattr(
        asm,
        "maybe_offer_autostart_install",
        lambda *a, **k: SimpleNamespace(messages=[], attempted=False, ok=True),
    )

    def fake_full_bootstrap(**kwargs):
        from local_webpage_access.host_bootstrap import FullBootstrapResult

        captured["full"].append(kwargs)
        return FullBootstrapResult(ok=True, planned=[], ran=[], messages=[], exit_code=0)

    monkeypatch.setattr(host_bootstrap, "run_full_bootstrap", fake_full_bootstrap)
    result = CliRunner().invoke(cli_app, ["init", "--workspace", str(root), *args])
    return result, captured


def test_w00_07_init_default_writes_caddy_and_only_asks_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    result, captured = _run_init_cli(monkeypatch, root)
    assert result.exit_code == 0, result.output
    raw = (root / "local-web.yml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert parsed["staticGateway"] == "caddy"
    assert load_config(Workspace(root)).profile == "default"
    assert len(captured["docker"]) == 1
    assert captured["docker"][0].get("install_docker") is None
    assert captured["full"] == []


def test_w00_07_init_explicit_builtin_skips_caddy_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws-builtin"
    result, captured = _run_init_cli(monkeypatch, root, "--static-gateway", "builtin")
    assert result.exit_code == 0, result.output
    parsed = yaml.safe_load((root / "local-web.yml").read_text(encoding="utf-8"))
    assert parsed["staticGateway"] == "builtin"
    # 显式 builtin 仍走 default 档的 Docker 询问，但不隐式安装 Caddy
    assert len(captured["docker"]) == 1
    assert captured["full"] == []


def test_w00_07_init_full_keeps_complete_install_and_writes_caddy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws-full"
    result, captured = _run_init_cli(monkeypatch, root, "--full", "--yes")
    assert result.exit_code == 0, result.output
    parsed = yaml.safe_load((root / "local-web.yml").read_text(encoding="utf-8"))
    assert parsed["staticGateway"] == "caddy"
    assert len(captured["full"]) == 1
    assert captured["full"][0]["workspace_root"] == root.resolve()
    assert captured["full"][0]["yes"] is True
    assert captured["docker"] == []


def test_w00_07_default_profile_missing_caddy_falls_back_but_full_rejects(
    fresh_workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import static_gateway as sg
    from local_webpage_access.errors import GatewayError

    monkeypatch.setattr(sg.shutil, "which", lambda name: None)
    default_gw = sg.StaticGateway(
        fresh_workspace,
        Config(staticGateway="caddy", profile="default", portPool=PortPool(start=21000, end=21050)),
    )
    assert default_gw.detect_backend() == "builtin"

    full_gw = sg.StaticGateway(
        fresh_workspace,
        Config(staticGateway="caddy", profile="full", portPool=PortPool(start=21000, end=21050)),
    )
    with pytest.raises(GatewayError, match="禁止降级"):
        full_gw.detect_backend()

    # profile 字段仍是 default，但持久化 full/ready 状态后也按严格模式拒绝回退
    import local_webpage_access.capability as capability

    monkeypatch.setattr(
        capability,
        "load_profile_state",
        lambda root: {"profile": "full", "overall": "ready"},
    )
    strict_gw = sg.StaticGateway(
        fresh_workspace,
        Config(staticGateway="caddy", profile="default", portPool=PortPool(start=21000, end=21050)),
    )
    with pytest.raises(GatewayError, match="禁止降级"):
        strict_gw.detect_backend()


def test_w00_07_docker_offer_distinguishes_missing_outdated_daemon_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from local_webpage_access import host_bootstrap as hb
    from local_webpage_access.host_bootstrap import DockerEngineState

    script = tmp_path / "install-docker-macos.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(hb, "resolve_install_script", lambda kind, platform=None: script)
    monkeypatch.setattr(hb, "_stdin_is_interactive", lambda: False)

    monkeypatch.setattr(hb, "detect_docker_engine", lambda **_: DockerEngineState(status="missing"))
    missing = hb.maybe_offer_docker_install()
    assert missing.attempted is False
    assert any("非交互终端" in msg for msg in missing.messages)

    monkeypatch.setattr(
        hb,
        "detect_docker_engine",
        lambda **_: DockerEngineState(status="outdated", version="27.0.0"),
    )
    outdated = hb.maybe_offer_docker_install()
    assert outdated.attempted is False
    assert any("可手动升级" in msg for msg in outdated.messages)

    monkeypatch.setattr(
        hb,
        "detect_docker_engine",
        lambda **_: DockerEngineState(status="daemon_down", version="29.1.0"),
    )
    down = hb.maybe_offer_docker_install()
    assert down.attempted is False
    assert any("daemon 未运行" in msg for msg in down.messages)


def test_w00_07_install_scripts_side_effects_are_pinned_for_w03() -> None:
    """W00.07 固化旧脚本对宿主已有系统服务的影响，W03.06 需要改为不破坏外部服务。"""
    scripts = Path(__file__).resolve().parents[2] / "src" / "local_webpage_access" / "scripts"
    linux = (scripts / "install-caddy-linux.sh").read_text(encoding="utf-8")
    macos = (scripts / "install-caddy-macos.sh").read_text(encoding="utf-8")
    assert "systemctl disable --now caddy.service" in linux
    assert linux.count("disable_system_caddy_service") >= 4
    assert "brew install caddy" in macos
    assert "brew upgrade caddy" in macos
    assert "caddy.service" in (scripts / "install-caddy-linux.sh").read_text(encoding="utf-8")
