"""W03.01–W03.05 / W03.07 监听收敛、受限 builtin 与绑定测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from local_webpage_access.config import (
    Config,
    PortPool,
    example_config_text,
    load_config,
    new_workspace_config_text,
)
from local_webpage_access.errors import GatewayError
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.models import (
    ContainerConfig,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.visibility_policy import (
    VisibilityBlockedError,
    default_workspace_visibility,
)
from local_webpage_access.visibility_runtime import (
    BUILTIN_RESTRICTION_REASON,
    assert_builtin_preview_allowed,
    assert_workspace_startable,
    gateway_runtime_status,
    resolve_manager_bind,
    resolve_static_bind,
)


def _new_config(**overrides) -> Config:
    base = dict(
        staticGateway="builtin",
        portPool=PortPool(start=21000, end=21050),
        managerHost="0.0.0.0",
        instanceBindHost="127.0.0.1",
        visibility=default_workspace_visibility(),
    )
    base.update(overrides)
    return Config(**base)


def test_new_workspace_config_defaults_loopback_and_legacy_example_unchanged() -> None:
    legacy = example_config_text()
    parsed_legacy = yaml.safe_load(legacy)
    assert parsed_legacy["managerHost"] == "0.0.0.0"
    assert parsed_legacy["instanceBindHost"] == "0.0.0.0"
    assert "visibility" not in parsed_legacy

    raw = new_workspace_config_text()
    parsed = yaml.safe_load(raw)
    assert parsed["managerHost"] == "127.0.0.1"
    assert parsed["instanceBindHost"] == "127.0.0.1"
    assert parsed["visibility"] == {
        "version": 1,
        "management": {"scope": "local"},
        "applicationDefault": {"private": []},
        "outlet": {"enabled": False},
    }


def test_init_workspace_persists_visibility_model_before_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list = []
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager",
        lambda ws, cfg: started.append((ws.root, cfg)) or None,
    )
    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    config = load_config(ws)
    assert config.managerHost == "127.0.0.1"
    assert config.instanceBindHost == "127.0.0.1"
    assert config.visibility is not None
    assert len(started) == 1
    assert assert_workspace_startable(ws, config) == "current"
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert (
            reg._fetchone("SELECT value FROM workspace_meta WHERE key='visibility_model_version'")[
                "value"
            ]
            == "1"
        )
        assert (
            reg._fetchone("SELECT value FROM workspace_meta WHERE key='visibility_host_identity'")
            is not None
        )
    finally:
        reg.close()

    # start_manager=False 时先不启动依赖网关的服务
    started.clear()
    root2 = tmp_path / "ws2"
    init_workspace(root2, start_manager=False)
    assert started == []


def test_workspace_recovery_required_blocks_start(tmp_path: Path) -> None:
    from tests.scripts._helpers import make_static_manifest

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        reg.upsert_from_manifest(make_static_manifest("legacy-row"))
    finally:
        reg.close()
    cfg = load_config(ws)
    with pytest.raises(VisibilityBlockedError, match="recovery_required"):
        assert_workspace_startable(ws, cfg)


def test_resolve_manager_bind_new_model_vs_legacy() -> None:
    new_cfg = _new_config()
    assert resolve_manager_bind(new_cfg) == "127.0.0.1"
    assert resolve_manager_bind(new_cfg, host="127.0.0.1", explicit_host=True) == "127.0.0.1"
    for bad in ("0.0.0.0", "::", "192.168.1.10", "localhost"):
        with pytest.raises(VisibilityBlockedError, match="只允许监听"):
            resolve_manager_bind(new_cfg, host=bad, explicit_host=True)
    legacy = Config(staticGateway="builtin", managerHost="0.0.0.0")
    assert resolve_manager_bind(legacy) == "0.0.0.0"
    assert resolve_manager_bind(legacy, host="192.168.1.10", explicit_host=True) == "192.168.1.10"


def test_run_manager_foreground_loopback_without_tls_and_rejects_override(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    from local_webpage_access import manager_api
    from local_webpage_access.registry import Registry

    ws = workspace
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    reg.close()
    cfg = _new_config(managerPort=23101)
    captured: dict = {}

    class FakeConfig:
        def __init__(self, app, *, host, port, **kwargs):
            captured.update(host=host, port=port)

    class FakeServer:
        def __init__(self, config_obj):
            self.config_obj = config_obj

        def run(self):
            captured["served"] = True

    monkeypatch.setattr(uvicorn, "Config", FakeConfig)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    manager_api.run_manager(ws, cfg)
    assert captured == {"host": "127.0.0.1", "port": 23101, "served": True}

    captured.clear()
    with pytest.raises(VisibilityBlockedError):
        manager_api.run_manager(ws, cfg, host="0.0.0.0")
    assert "serve" not in captured and "served" not in captured

    # 显式同值 127.0.0.1 允许
    manager_api.run_manager(ws, cfg, host="127.0.0.1")
    assert captured["host"] == "127.0.0.1"


def test_background_manager_writes_loopback_host_before_spawn(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import manager_service

    ws = workspace
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = _new_config(managerPort=23102)
    assert manager_service._effective_manager_host(cfg) == "127.0.0.1"
    monkeypatch.setattr(
        manager_service,
        "_spawn_manager",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no spawn")),
    )
    with pytest.raises(RuntimeError):
        manager_service.start_manager(ws, cfg)
    state = manager_service.read_state(ws)
    assert state is not None
    assert state.host == "127.0.0.1"
    assert state.port == 23102


def test_static_bind_and_builtin_restrictions(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _new_config()
    assert resolve_static_bind(cfg) == "127.0.0.1"
    bad = _new_config(instanceBindHost="0.0.0.0")
    with pytest.raises(VisibilityBlockedError, match="只允许绑定"):
        resolve_static_bind(bad)

    # 受限 builtin：别名/内部 HTTPS 拒绝；无法确保回环时拒绝启动
    with pytest.raises(ValueError, match="路径别名"):
        assert_builtin_preview_allowed(cfg, alias="demo")
    tls_cfg = _new_config(staticGateway="caddy", gatewayTls="internal")
    with pytest.raises(ValueError, match="内部 HTTPS"):
        assert_builtin_preview_allowed(tls_cfg)

    # 配置 caddy 但缺失二进制时，新模型 + 内部 HTTPS 拒绝降级
    import local_webpage_access.static_gateway as sg

    monkeypatch.setattr(sg.shutil, "which", lambda name: None)
    gw = StaticGateway(workspace, tls_cfg)
    with pytest.raises(GatewayError, match="内部 HTTPS"):
        gw.detect_backend()
    fallback_cfg = _new_config(staticGateway="caddy")
    assert StaticGateway(workspace, fallback_cfg).detect_backend() == "builtin"
    status = gateway_runtime_status(fallback_cfg, caddy_bin=False)
    assert status.expected_gateway == "caddy"
    assert status.actual_gateway == "builtin"
    assert status.restricted is True
    assert BUILTIN_RESTRICTION_REASON in status.restrictions
    assert status.steps

    # 受限 builtin 启用带别名站点直接拒绝
    root = workspace.app_public("demo")
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
    with pytest.raises(GatewayError, match="路径别名"):
        StaticGateway(workspace, cfg).enable("demo", 23103, root, alias="demo", wait_health=False)


def test_builtin_start_binds_loopback_only(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.static_gateway as sg

    root = workspace.app_public("demo")
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
    commands: list[list[str]] = []

    class FakeProc:
        pid = 4321

        def wait(self, timeout=None):
            return 0

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProc()

    monkeypatch.setattr(sg.subprocess, "Popen", fake_popen)
    gw = StaticGateway(workspace, _new_config())
    gw._start_builtin("demo", 23104, root)
    assert commands
    cmd = commands[0]
    assert cmd[cmd.index("--bind") + 1] == "127.0.0.1"

    bad_gw = StaticGateway(workspace, _new_config(instanceBindHost="0.0.0.0"))
    with pytest.raises(GatewayError, match="只允许绑定"):
        bad_gw._start_builtin("demo", 23104, root)
    assert len(commands) == 1


def test_caddy_site_config_bind_placeholder_and_wildcard_rejection(
    workspace: Workspace, tmp_path: Path
) -> None:
    template = workspace.templates / "static" / "caddy_site.conf.tpl"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(
        ": {host_port} {{\n{bind_directive}\troot * {root}\n\tfile_server\n}}\n",
        encoding="utf-8",
    )
    root = workspace.app_public("demo")
    root.mkdir(parents=True, exist_ok=True)
    gw = StaticGateway(workspace, _new_config(staticGateway="caddy"))
    path = gw.generate_site_config("demo", 23105, root)
    content = path.read_text(encoding="utf-8")
    assert "bind 127.0.0.1" in content

    # 自定义模板缺少 {bind_directive} 时拒绝
    template.write_text(": {host_port} {{\n\troot * {root}\n\tfile_server\n}}\n", encoding="utf-8")
    with pytest.raises(GatewayError, match="bind_directive"):
        gw.generate_site_config("demo", 23105, root)
    # 模板硬编码通配 bind 时拒绝
    template.write_text(
        ": {host_port} {{\n{bind_directive}\tbind 0.0.0.0\n\troot * {root}\n\tfile_server\n}}\n",
        encoding="utf-8",
    )
    with pytest.raises(GatewayError, match="通配"):
        gw.generate_site_config("demo", 23105, root)


def test_compose_new_model_publish_loopback_and_reject_wildcard(
    workspace: Workspace,
) -> None:
    from local_webpage_access.compose import generate_compose
    from local_webpage_access.models import DesiredState, InstanceManifest, Status

    manifest = InstanceManifest(
        id="demo",
        name="Demo",
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName="lwa-demo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    (workspace.app_current("demo")).mkdir(parents=True, exist_ok=True)
    path = generate_compose(
        manifest,
        workspace,
        host_port=23106,
        config=_new_config(instanceBindHost="127.0.0.1"),
    )
    content = path.read_text(encoding="utf-8")
    assert "127.0.0.1:${HOST_PORT}:${INTERNAL_PORT}" in content

    with pytest.raises(VisibilityBlockedError, match="只允许绑定"):
        generate_compose(
            manifest,
            workspace,
            host_port=23106,
            config=_new_config(instanceBindHost="0.0.0.0"),
        )
    # 旧模型保持不变
    legacy = generate_compose(
        manifest,
        workspace,
        host_port=23106,
        config=Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050)),
    )
    assert '"${HOST_PORT}:${INTERNAL_PORT}"' in legacy.read_text(encoding="utf-8")
