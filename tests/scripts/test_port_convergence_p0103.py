"""P01～P03 实施任务回归测试（端口收敛与逐实例私网 HTTP 分享基础）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import socket
from pathlib import Path

import pytest

from local_webpage_access.config import (
    GATEWAY_TLS_PORT_DEFAULT,
    MANAGER_TLS_PORT_DEFAULT,
    NEW_GATEWAY_TLS_PORT,
    NEW_HTTP_SHARE_PORT,
    NEW_MANAGER_PORT,
    NEW_MANAGER_TLS_PORT,
    NEW_PORT_POOL_END,
    NEW_PORT_POOL_START,
    PORT_POOL_END_DEFAULT,
    PORT_POOL_START_DEFAULT,
    STATIC_GATEWAY_PORT_DEFAULT,
    Config,
    PortPool,
    http_share_port,
    load_config,
    new_workspace_config_text,
    validate_new_workspace_config,
)
from local_webpage_access.errors import PortError
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.models import (
    DesiredState,
    InstanceManifest,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
    StaticConfig,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.ports import (
    PortAllocator,
    inspect_port_pool_capacity,
    is_port_in_use,
)
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_policy import (
    ApplicationDefaultPolicy,
    ManagementPolicy,
    WorkspaceVisibilityPolicy,
)
from local_webpage_access.visibility_routes import (
    PRIVATE_PORT_PURPOSE_PRIMARY_HTTP,
    PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
    PRIVATE_PORT_PURPOSE_SHARE_HTTP,
    _allocate_private_gateway_port,
    _load_private_gateway_ports,
    _private_port_key,
    RouteConflictError,
    _store_private_gateway_port,
    compile_workspace_routes_from_state,
    release_private_gateway_port,
)
from local_webpage_access.visibility_runtime import (
    BUILTIN_RESTRICTION_REASON,
    decide_gateway_backend,
    gateway_runtime_status,
    verified_builtin_preview_running,
)
from local_webpage_access.visibility_store import (
    _host_connect,
    ensure_instance_identity,
    get_instance_state,
)

# ---------------------------------------------------------------------------
# P01.01 / P01.02 / P01.03：配置、新装、端口来源
# ---------------------------------------------------------------------------


def test_new_workspace_config_text_writes_target_defaults() -> None:
    import yaml

    text = new_workspace_config_text()
    cfg = Config.from_dict(yaml.safe_load(text))
    assert cfg.managerPort == NEW_MANAGER_PORT == 17800
    assert cfg.gatewayTls == "internal"
    assert cfg.gatewayTlsPort == NEW_GATEWAY_TLS_PORT == 17843
    assert cfg.managerTlsPort == NEW_MANAGER_TLS_PORT == 17943
    assert cfg.staticGatewayPort == NEW_HTTP_SHARE_PORT == 17880
    assert cfg.gatewayPlainPort is None
    assert http_share_port(cfg) == 17880
    assert (cfg.portPool.start, cfg.portPool.end) == (18000, 18999)
    assert len(cfg.portPool) == 1000
    assert cfg.managerHost == "127.0.0.1"
    assert cfg.instanceBindHost == "127.0.0.1"
    assert cfg.visibility is not None
    assert cfg.visibility.management.scope == "local"
    assert list(cfg.visibility.applicationDefault.private) == []
    assert validate_new_workspace_config(cfg) == []


def test_new_workspace_builtin_preview_template_is_explicitly_off() -> None:
    import yaml

    cfg = Config.from_dict(yaml.safe_load(new_workspace_config_text(static_gateway="builtin")))
    assert cfg.staticGateway == "builtin"
    assert cfg.gatewayTls == "off"
    assert validate_new_workspace_config(cfg) == []


def test_init_workspace_writes_targets_and_reports_ca_and_missing_caddy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import visibility_runtime

    monkeypatch.setattr(visibility_runtime, "caddy_available", lambda: False)
    root = tmp_path / "ws"
    summary = init_workspace(root, start_manager=False)
    cfg = load_config(Workspace(root))
    assert validate_new_workspace_config(cfg) == []
    assert cfg.managerPort == 17800
    assert cfg.gatewayTls == "internal"
    assert cfg.gatewayTlsPort == 17843
    assert "lwa ca export" in summary
    assert "未检测到 Caddy" in summary
    assert "不会自动降级为明文" in summary
    # 不因缺 Caddy 暗改配置为明文。
    assert "gatewayTls: internal" in (root / "local-web.yml").read_text(encoding="utf-8")


def test_legacy_defaults_remain_for_existing_configs() -> None:
    import yaml

    from local_webpage_access.config import CONFIG_EXAMPLE, example_config_text
    _ = yaml

    for raw in ({}, yaml.safe_load(CONFIG_EXAMPLE), yaml.safe_load(example_config_text())):
        cfg = Config.from_dict(raw or {})
        assert cfg.staticGatewayPort == STATIC_GATEWAY_PORT_DEFAULT == 8080
        assert cfg.gatewayTls == "off"
        assert cfg.gatewayTlsPort == GATEWAY_TLS_PORT_DEFAULT == 8443
        assert cfg.managerTlsPort == MANAGER_TLS_PORT_DEFAULT == 9443
        assert (cfg.portPool.start, cfg.portPool.end) == (
            PORT_POOL_START_DEFAULT,
            PORT_POOL_END_DEFAULT,
        ) == (18000, 19999)


def test_port_pool_missing_parts_and_override_do_not_drift() -> None:
    cfg_start_only = Config.from_dict({"portPool": {"start": 18500}})
    assert (cfg_start_only.portPool.start, cfg_start_only.portPool.end) == (18500, 19999)
    cfg_end_only = Config.from_dict({"portPool": {"end": 18999}})
    assert (cfg_end_only.portPool.start, cfg_end_only.portPool.end) == (18000, 18999)
    import yaml

    cfg_override = Config.from_dict(
        {"portPool": {"start": 18100, "end": 18120}, "managerPort": 17700}
    )
    assert (cfg_override.portPool.start, cfg_override.portPool.end) == (18100, 18120)
    # 加载后无关写回：有效端口与授权不漂移
    original = Config.from_dict(
        {
            "managerPort": 17800,
            "gatewayTls": "internal",
            "visibility": {"version": 1, "management": {"scope": "local"}},
        }
    )
    roundtrip = Config.from_dict(yaml.safe_load(original.to_yaml()))
    assert roundtrip.portPool == original.portPool
    assert roundtrip.gatewayTlsPort == original.gatewayTlsPort == 8443
    assert roundtrip.managerTlsPort == original.managerTlsPort == 9443
    assert roundtrip.staticGatewayPort == original.staticGatewayPort == 8080
    assert roundtrip.visibility == original.visibility


def test_legacy_plaintext_config_does_not_create_share_authorization() -> None:
    import yaml

    cfg = Config.from_dict(
        yaml.safe_load(
            """
managerPort: 17800
portPool: {start: 18000, end: 19999}
staticGatewayPort: 8080
gatewayTls: internal
gatewayPlainPort: 8080
gatewayTlsPort: 8443
managerTlsPort: 9443
visibility:
  version: 1
  management: {scope: local}
  applicationDefault: {private: []}
"""
        )
    )
    # 明文端口只是配置；旧模型/无分享授权不因此自动产生 share 字段或授权。
    assert http_share_port(cfg) == 8080
    assert not hasattr(cfg.visibility.applicationDefault, "httpShareScopes")


def test_http_share_port_override_and_disable() -> None:
    base = dict(staticGateway="caddy", gatewayTls="internal", managerPort=17800)
    default = Config(**base, staticGatewayPort=17880, gatewayPlainPort=None)
    assert http_share_port(default) == 17880
    override = Config(**base, staticGatewayPort=17880, gatewayPlainPort=27880)
    assert http_share_port(override) == 27880
    disabled_static = Config(**base, staticGatewayPort=None, gatewayPlainPort=None)
    assert http_share_port(disabled_static) is None
    # 仅 gatewayPlainPort 显式关闭而 staticGatewayPort 保留（复用 static）语义不变
    disabled_plain = Config(**base, staticGatewayPort=17880, gatewayPlainPort=None)
    assert http_share_port(disabled_plain) == 17880


def test_fixed_port_validation_rejects_collisions_and_pool_endpoints() -> None:
    # 管理与应用同号
    with pytest.raises(ValueError):
        Config(managerPort=17843, gatewayTlsPort=17843)
    # 明文与 TLS 同号
    with pytest.raises(ValueError):
        Config(gatewayTls="internal", gatewayPlainPort=8443, gatewayTlsPort=8443)
    # 固定端口落入池端点（含首尾）
    for kwargs in (
        {"managerPort": 18000, "portPool": PortPool(start=18000, end=18999)},
        {"staticGatewayPort": 18999, "portPool": PortPool(start=18000, end=18999)},
        {"managerTlsPort": 18000, "portPool": PortPool(start=18000, end=18999)},
        {
            "gatewayTls": "internal",
            "gatewayPlainPort": 18999,
            "gatewayTlsPort": 8443,
            "portPool": PortPool(start=18000, end=18999),
        },
    ):
        with pytest.raises(ValueError):
            Config(**kwargs)
    # Caddy 内部控制端口与容器内 8080 不在固定端口替换范围
    from local_webpage_access.visibility_policy import ADMIN_DEFAULT_PORT

    assert ADMIN_DEFAULT_PORT == 2019


# ---------------------------------------------------------------------------
# P01.04 / BUG-1546：统一后端判定与真实状态
# ---------------------------------------------------------------------------


def _new_model_config(**kwargs: object) -> Config:
    policy = WorkspaceVisibilityPolicy(
        management=ManagementPolicy(scope="local"),
        applicationDefault=ApplicationDefaultPolicy(private=[]),
    )
    defaults: dict[str, object] = {
        "staticGateway": "caddy",
        "managerHost": "127.0.0.1",
        "instanceBindHost": "127.0.0.1",
        "visibility": policy,
    }
    defaults.update(kwargs)
    return Config(**defaults)  # type: ignore[arg-type]


def test_backend_decision_blocks_full_and_new_model_internal_without_caddy(
    tmp_path: Path,
) -> None:
    full = Config(staticGateway="caddy", profile="full")
    decision = decide_gateway_backend(full, caddy_bin=False)
    assert decision.blocked is True
    assert decision.allowed_backend is None
    assert "Full" in (decision.blocked_reason or "")

    # 持久 Full/ready 同样阻断
    ws_root = tmp_path / "fullws"
    (ws_root / "run").mkdir(parents=True)
    (ws_root / "run" / "full-setup-state.json").write_text(
        json.dumps({"profile": "full", "overall": "ready"}), encoding="utf-8"
    )
    persisted = Config(staticGateway="caddy")
    decision2 = decide_gateway_backend(persisted, workspace_root=ws_root, caddy_bin=False)
    assert decision2.blocked is True
    assert decision2.allowed_backend is None

    internal = _new_model_config(gatewayTls="internal")
    decision3 = decide_gateway_backend(internal, caddy_bin=False)
    assert decision3.blocked is True
    assert decision3.allowed_backend is None
    assert "内部 HTTPS" in (decision3.blocked_reason or "")

    # Default 关闭 TLS 可选 builtin 受限预览
    plain = _new_model_config(gatewayTls="off")
    decision4 = decide_gateway_backend(plain, caddy_bin=False)
    assert decision4.blocked is False
    assert decision4.allowed_backend == "builtin"
    assert decision4.restricted is True
    assert BUILTIN_RESTRICTION_REASON in decision4.restrictions

    explicit = Config(staticGateway="builtin")
    assert decide_gateway_backend(explicit, caddy_bin=False).allowed_backend == "builtin"
    assert decide_gateway_backend(
        Config(staticGateway="builtin", profile="full"), caddy_bin=False
    ).blocked is True


def test_runtime_status_matches_start_decision_and_never_guesses_actual(tmp_path: Path) -> None:
    internal = _new_model_config(gatewayTls="internal")
    status = gateway_runtime_status(internal, caddy_bin=False)
    assert status.blocked is True
    assert status.allowed_gateway is None
    assert status.actual_gateway is None
    assert status.status == "blocked"
    # 读取状态不得因 PATH 探测改成 builtin 接管
    assert status.expected_gateway == "caddy"

    full_root = tmp_path / "full"
    (full_root / "run").mkdir(parents=True)
    (full_root / "run" / "full-setup-state.json").write_text(
        json.dumps({"profile": "full", "overall": "ready"}), encoding="utf-8"
    )
    full_status = gateway_runtime_status(
        Config(staticGateway="caddy"), workspace_root=full_root, caddy_bin=False
    )
    assert full_status.blocked is True
    assert full_status.actual_gateway is None

    allowed = _new_model_config(gatewayTls="off")
    not_running = gateway_runtime_status(allowed, caddy_bin=False, running=False)
    assert not_running.allowed_gateway == "builtin"
    assert not_running.actual_gateway is None
    assert not_running.restricted is True
    verified = gateway_runtime_status(
        allowed, caddy_bin=False, running=True, actual_gateway="builtin"
    )
    assert verified.actual_gateway == "builtin"
    assert verified.status == "restricted_preview"


def test_detect_backend_matches_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import local_webpage_access.static_gateway as sg
    from local_webpage_access.errors import GatewayError

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    monkeypatch.setattr(sg.shutil, "which", lambda name: None)
    full_cfg = Config(staticGateway="caddy", profile="full")
    with pytest.raises(GatewayError, match="Full"):
        sg.StaticGateway(ws, full_cfg).detect_backend()
    internal = _new_model_config(gatewayTls="internal")
    with pytest.raises(GatewayError, match="内部 HTTPS"):
        sg.StaticGateway(ws, internal).detect_backend()
    plain = _new_model_config(gatewayTls="off")
    assert sg.StaticGateway(ws, plain).detect_backend() == "builtin"


def test_verified_builtin_preview_requires_live_process_and_loopback_listener(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import local_webpage_access.daemon as daemon_mod

    cmdline_holder = {"value": None}
    monkeypatch.setattr(
        daemon_mod, "read_pid_cmdline", lambda pid: cmdline_holder["value"]
    )
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    manifest = InstanceManifest(
        id="demo",
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=23111),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path("demo"))
    (ws.run / "static-demo.pid").write_text(str(__import__("os").getpid()), encoding="utf-8")
    assert verified_builtin_preview_running(ws) is False
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(("127.0.0.1", 23111))
        server.listen(1)
        # PID 被无关进程复用：命令行不含静态服务模块/本工作区路径 → 不得误判。
        cmdline_holder["value"] = "/usr/bin/some-unrelated-daemon --flag"
        assert verified_builtin_preview_running(ws) is False
        cmdline_holder["value"] = (
            f"python -m http.server 23111 --directory {ws.root}/apps/demo/public"
        )
        assert verified_builtin_preview_running(ws) is True
    finally:
        server.close()
    assert verified_builtin_preview_running(ws) is False


# ---------------------------------------------------------------------------
# P02.01：千号池边界、耗尽与释放
# ---------------------------------------------------------------------------


def _registry_ws(tmp_path: Path, name: str = "ws") -> tuple[Workspace, Registry]:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


def _insert_instance(reg: Registry, iid: str, host_port: int | None = None) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=host_port) if host_port else None,
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    reg.upsert_from_manifest(manifest)


def test_pool_boundaries_exhaustion_and_release(tmp_path: Path) -> None:
    ws, reg = _registry_ws(tmp_path)
    try:
        _insert_instance(reg, "demo")
        cfg = Config(
            staticGateway="caddy",
            portPool=PortPool(start=NEW_PORT_POOL_START, end=NEW_PORT_POOL_END),
        )
        allocator = PortAllocator(cfg, reg)
        allocated: list[int] = []
        for _ in range(1000):
            port = allocator.allocate("demo", probe_host=False)
            allocated.append(port)
        assert allocated[0] == 18000
        assert allocated[-1] == 18999
        assert len(set(allocated)) == 1000
        with pytest.raises(PortError):
            allocator.allocate("demo", probe_host=False)
        assert 19000 not in reg.allocated_ports()
        # 释放末号后可复用，绝不借用 19000
        allocator.release(18999)
        assert allocator.allocate("demo", probe_host=False) == 18999
    finally:
        reg.close()


def test_pool_allocator_skips_real_bind_conflict(tmp_path: Path) -> None:
    ws, reg = _registry_ws(tmp_path, "conflict")
    bound_port: int | None = None
    sock: socket.socket | None = None
    for candidate in range(18700, 18711):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", candidate))
        except OSError:
            s.close()
            continue
        sock = s
        bound_port = candidate
        break
    if sock is None or bound_port is None:
        reg.close()
        pytest.skip("18700-18710 无可用端口用于绑定冲突测试")
    sock.listen(1)
    try:
        _insert_instance(reg, "demo")
        cfg = Config(
            staticGateway="caddy",
            portPool=PortPool(start=18700, end=18710),
        )
        assert is_port_in_use(bound_port) is True
        port = PortAllocator(cfg, reg).allocate("demo", probe_host=True)
        assert port != bound_port
    finally:
        sock.close()
        reg.close()


# ---------------------------------------------------------------------------
# P02.02：专口用途隔离、旧键兼容与双账释放
# ---------------------------------------------------------------------------


def test_private_port_keys_distinguish_purpose() -> None:
    https_key = _private_port_key("demo", "lan", "192.168.1.10", PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS)
    http_key = _private_port_key("demo", "lan", "192.168.1.10", PRIVATE_PORT_PURPOSE_SHARE_HTTP)
    assert https_key != http_key
    assert https_key.endswith(":primary_https")
    assert http_key.endswith(":share_http")
    assert _private_port_key("demo", "lan", "fd00::1", PRIVATE_PORT_PURPOSE_PRIMARY_HTTP).endswith(
        ":ipv6:primary_http"
    )


def test_store_private_port_does_not_overwrite_primary_with_share(tmp_path: Path) -> None:
    ws, reg = _registry_ws(tmp_path / "store")
    try:
        mapping = {
            "demo:lan:ipv4:primary_https": {
                "port": 18100,
                "instance_id": "demo",
                "instance_identity": "id-1",
                "scope": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "purpose": PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
            }
        }
        _store_private_gateway_port(
            reg,
            mapping,
            "demo:lan:ipv4:share_http",
            {
                "port": 18101,
                "instance_id": "demo",
                "instance_identity": "id-1",
                "scope": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "purpose": PRIVATE_PORT_PURPOSE_SHARE_HTTP,
            },
        )
        stored = _load_private_gateway_ports(reg)
        assert stored["demo:lan:ipv4:primary_https"]["port"] == 18100
        assert stored["demo:lan:ipv4:share_http"]["port"] == 18101
    finally:
        reg.close()


def _seed_private_instance(ws: Workspace, reg: Registry, iid: str = "demo") -> None:
    _insert_instance(reg, iid, 18000)
    reg.allocate_port(iid, 18000)
    reg.conn.execute(
        "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
        (
            "visibility_model_version",
            "1",
        ),
    )
    ensure_instance_identity(reg, iid, default_private=["lan"])


def test_share_http_allocation_keeps_https_and_release_only_share(tmp_path: Path) -> None:
    import local_webpage_access.visibility_routes as routes

    ws, reg = _registry_ws(tmp_path / "alloc")
    original_probe = routes.is_port_in_use
    routes.is_port_in_use = lambda *_a, **_k: False
    try:
        _seed_private_instance(ws, reg)
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        cfg = load_config(ws)
        identity = str((get_instance_state(reg, "demo") or {})["identity"])
        https_port = _allocate_private_gateway_port(
            reg,
            cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={17800, 17843, 17880, 17943, 18000},
            instance_identity=identity,
            purpose=PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
        )
        share_port = _allocate_private_gateway_port(
            reg,
            cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={17800, 17843, 17880, 17943, 18000, https_port},
            instance_identity=identity,
            purpose=PRIVATE_PORT_PURPOSE_SHARE_HTTP,
        )
        assert share_port != https_port
        mapping = _load_private_gateway_ports(reg)
        assert mapping[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}"]["port"] == https_port
        assert mapping[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_SHARE_HTTP}"]["port"] == share_port
        # 释放 HTTP 分享专口：HTTPS 专口与后端端口不变，其他用途记录保留
        result = release_private_gateway_port(
            reg,
            instance_id="demo",
            instance_identity=identity,
            scope="lan",
            listen_host="192.168.1.10",
            purpose=PRIVATE_PORT_PURPOSE_SHARE_HTTP,
            verified_clear=True,
            confirmed_by="test",
            release_reason="关闭 HTTP 分享",
            listener_check=lambda _host, _port: "closed",
        )
        assert result["released"] is True
        assert result["port"] == share_port
        mapping_after = _load_private_gateway_ports(reg)
        assert f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}" in mapping_after
        assert mapping_after[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}"]["port"] == https_port
        assert f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_SHARE_HTTP}" not in mapping_after
        ports = set(reg.instance_ports("demo"))
        assert 18000 in ports and https_port in ports and share_port not in ports
        with contextlib.closing(_host_connect()) as conn:
            rows = conn.execute(
                "SELECT port, purpose, state FROM host_visibility_reservations ORDER BY port"
            ).fetchall()
            by_port = {int(row["port"]): dict(row) for row in rows}
        assert by_port[share_port]["state"] == "released"
        assert by_port[https_port]["state"] == "reserved"
    finally:
        routes.is_port_in_use = original_probe
        reg.close()


def test_legacy_unscoped_key_only_reused_by_primary_and_never_by_share(tmp_path: Path) -> None:
    import local_webpage_access.visibility_routes as routes

    ws, reg = _registry_ws(tmp_path / "legacy")
    original_probe = routes.is_port_in_use
    routes.is_port_in_use = lambda *_a, **_k: False
    try:
        _seed_private_instance(ws, reg)
        identity = str((get_instance_state(reg, "demo") or {})["identity"])
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        cfg = load_config(ws)
        # 旧 TLS off 配置的存量主入口与无用途旧键
        plain_cfg = cfg.model_copy(update={"gatewayTls": "off"})
        legacy_port = 18102
        legacy = {
            "demo:lan:ipv4": {
                "port": legacy_port,
                "instance_id": "demo",
                "instance_identity": identity,
                "scope": "lan",
                "listen_host": "192.168.1.10",
            }
        }
        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                ("visibility_private_gateway_ports", json.dumps(legacy)),
            )
        # 新增 HTTP 分享永不认领无用途旧键
        share_port = _allocate_private_gateway_port(
            reg,
            plain_cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={18000, legacy_port},
            instance_identity=identity,
            purpose=PRIVATE_PORT_PURPOSE_SHARE_HTTP,
        )
        assert share_port != legacy_port
        mapping = _load_private_gateway_ports(reg)
        assert "demo:lan:ipv4" in mapping  # 旧键未被 HTTP 分享删除或覆盖
        # 原主入口仍可复用旧端口并收敛到带用途键
        primary_port = _allocate_private_gateway_port(
            reg,
            plain_cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={18000, share_port},
            instance_identity=identity,
            purpose=PRIVATE_PORT_PURPOSE_PRIMARY_HTTP,
        )
        assert primary_port == legacy_port
        mapping = _load_private_gateway_ports(reg)
        assert "demo:lan:ipv4" not in mapping
        assert mapping[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTP}"]["port"] == legacy_port
        assert mapping[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_SHARE_HTTP}"]["port"] == share_port
    finally:
        routes.is_port_in_use = original_probe
        reg.close()


def test_private_allocation_avoids_other_workspace_reservations(tmp_path: Path) -> None:
    import local_webpage_access.visibility_routes as routes
    from local_webpage_access.visibility_store import now_iso

    ws, reg = _registry_ws(tmp_path / "other")
    original_probe = routes.is_port_in_use
    routes.is_port_in_use = lambda *_a, **_k: False
    try:
        _seed_private_instance(ws, reg)
        identity = str((get_instance_state(reg, "demo") or {})["identity"])
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        cfg = load_config(ws).model_copy(
            update={"portPool": PortPool(start=19100, end=19110)}
        )
        # 另一工作区保留了 19100~19109，只剩 19110 可用
        with contextlib.closing(_host_connect()) as conn, conn:
            for port in range(19100, 19110):
                conn.execute(
                    "INSERT OR REPLACE INTO host_visibility_reservations("
                    "port, address_family, listen_host, workspace_id, instance_id, "
                    "instance_identity, alias, purpose, reason, state, reserved_at"
                    ") VALUES (?, 'ipv4', '192.168.1.99', 'other-ws', 'other', 'other-id', "
                    "'', 'private_dedicated', 'other workspace', 'reserved', ?)",
                    (port, now_iso()),
                )
        port = _allocate_private_gateway_port(
            reg,
            cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={18000},
            instance_identity=identity,
            purpose=PRIVATE_PORT_PURPOSE_SHARE_HTTP,
        )
        assert port == 19110
        # 其他工作区保留未被动过
        with contextlib.closing(_host_connect()) as conn:
            reserved = {
                int(row[0])
                for row in conn.execute(
                    "SELECT port FROM host_visibility_reservations "
                    "WHERE workspace_id='other-ws' AND state='reserved'"
                ).fetchall()
            }
        assert reserved == set(range(19100, 19110))
    finally:
        routes.is_port_in_use = original_probe
        reg.close()


def test_private_allocation_rejects_reusing_old_identity_port(tmp_path: Path) -> None:
    import local_webpage_access.visibility_routes as routes

    ws, reg = _registry_ws(tmp_path / "rebuild")
    original_probe = routes.is_port_in_use
    routes.is_port_in_use = lambda *_a, **_k: False
    try:
        _seed_private_instance(ws, reg)
        identity = str((get_instance_state(reg, "demo") or {})["identity"])
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        cfg = load_config(ws).model_copy(update={"portPool": PortPool(start=19200, end=19210)})
        first = _allocate_private_gateway_port(
            reg,
            cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={18000},
            instance_identity=identity,
            purpose=PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
        )
        second = _allocate_private_gateway_port(
            reg,
            cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={18000},
            instance_identity="new-identity",
            purpose=PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
        )
        assert second != first
        mapping = _load_private_gateway_ports(reg)
        assert mapping["demo:lan:ipv4:primary_https"]["port"] == second
        # 旧端口仍在 registry 保留给旧身份（不释放）
        assert first in reg.instance_ports("demo")
    finally:
        routes.is_port_in_use = original_probe
        reg.close()


def test_aliased_private_route_uses_shared_port_without_dedicated_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.visibility_routes as routes

    monkeypatch.setattr(routes, "is_port_in_use", lambda *_a, **_k: False)
    ws = Workspace(tmp_path / "alias")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=18000, routeMode="name", routeHost="demo"),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        reg.allocate_port("demo", 18000)
        ensure_instance_identity(reg, "demo", default_private=["lan"])
        # 写入 route_host=alias（registry 的 static_sites 或 manifest routeHost）
        reg.conn.execute(
            "UPDATE static_sites SET route_mode='name', route_host='demo' WHERE instance_id='demo'"
        )
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="internal",
            managerPort=17800,
            gatewayTlsPort=17843,
            managerTlsPort=17943,
            staticGatewayPort=17880,
            portPool=PortPool(start=18000, end=18999),
            instanceBindHost="127.0.0.1",
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault=ApplicationDefaultPolicy(private=[]),
            ),
        )
        evidence = [
            {
                "interface": "eth0",
                "address": "192.168.1.10",
                "prefixlen": 24,
                "network": "192.168.1.10/24",
                "source": "test",
                "trusted": True,
                "unavailableReason": None,
            }
        ]
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        private_routes = [r for r in plan.routes if r.scope == "private"]
        assert private_routes, "样例应有私网路由"
        assert {r.listen_port for r in private_routes} == {17843}
        assert _load_private_gateway_ports(reg) == {}
        # 后端端口仍是 18000，未消耗专口号码
        assert reg.instance_ports("demo") == [18000]
    finally:
        reg.close()


# ---------------------------------------------------------------------------
# P02.03：按端口号合并容量报告
# ---------------------------------------------------------------------------


def test_port_pool_capacity_merges_sources_without_double_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _registry_ws(tmp_path / "capacity")
    try:
        cfg = Config(
            staticGateway="caddy",
            portPool=PortPool(start=18000, end=18010),
            managerPort=17800,
        )
        _insert_instance(reg, "demo")
        # registry 分配 18000、18001；其中 18000 同时在工作区保留/主机账本重复登记
        reg.allocate_port("demo", 18000)
        reg.allocate_port("demo", 18001)
        # 池外登记不扣目标池容量
        reg.allocate_port("demo", 19000)
        now = "2026-12-28T00:00:00+08:00"
        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO visibility_reservations("
                "port, address_family, listen_host, instance_id, instance_identity, alias, "
                "purpose, reason, state, reserved_at) VALUES "
                "(18000,'ipv4','127.0.0.1','demo','id','', 'private_dedicated','dup','reserved',?)",
                (now,),
            )
            tx.execute(
                "INSERT OR REPLACE INTO visibility_reservations("
                "port, address_family, listen_host, instance_id, instance_identity, alias, "
                "purpose, reason, state, reserved_at) VALUES "
                "(18002,'ipv4','127.0.0.1','demo','id','', 'private_dedicated','r','reserved',?)",
                (now,),
            )
        with contextlib.closing(_host_connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO host_visibility_reservations("
                "port, address_family, listen_host, workspace_id, instance_id, instance_identity, "
                "alias, purpose, reason, state, reserved_at) VALUES "
                "(18000,'ipv4','127.0.0.1','ws-a','demo','id','', 'private_dedicated','dup','reserved',?)",
                (now,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO host_visibility_reservations("
                "port, address_family, listen_host, workspace_id, instance_id, instance_identity, "
                "alias, purpose, reason, state, reserved_at) VALUES "
                "(18003,'ipv4','127.0.0.1','other-ws','other','oid','', 'private_dedicated','other','reserved',?)",
                (now,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO host_visibility_reservations("
                "port, address_family, listen_host, workspace_id, instance_id, instance_identity, "
                "alias, purpose, reason, state, reserved_at) VALUES "
                "(19100,'ipv4','127.0.0.1','other-ws','other','oid','', 'private_dedicated','outside','reserved',?)",
                (now,),
            )

        def probe(port: int) -> bool:
            if port == 18004:
                return True
            if port == 18005:
                raise OSError("probe failed")
            return False

        report = inspect_port_pool_capacity(cfg, reg, probe_host=True, probe=probe)
        assert report.total == 11
        assert report.registry_ports == (18000, 18001)
        assert report.reserved_ports == (18000, 18002, 18003)
        assert report.occupied_ports == (18000, 18001, 18002, 18003)
        assert report.booked_free == 7
        assert report.system_in_use == (18004,)
        assert report.system_unknown == (18005,)
        assert report.bindable == 5  # 7 - 1 in use - 1 unknown
        # 读取容量报告不释放其他工作区保留
        with contextlib.closing(_host_connect()) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM host_visibility_reservations WHERE state='reserved'"
            ).fetchone()[0]
        assert count == 3
    finally:
        reg.close()


# ---------------------------------------------------------------------------
# P03：只读迁移预览
# ---------------------------------------------------------------------------


def _write_p03_config(ws: Workspace) -> None:
    ws.config_path.write_text(
        """\
managerPort: 17800
managerHost: 127.0.0.1
portPool:
  start: 18000
  end: 19999
staticGateway: caddy
staticGatewayPort: 8080
gatewayTls: internal
gatewayTlsPort: 8443
managerTlsPort: 9443
instanceBindHost: 127.0.0.1
visibility:
  version: 1
  management:
    scope: local
  applicationDefault:
    private: []
  outlet:
    enabled: false
""",
        encoding="utf-8",
    )


def _seed_p03_workspace(tmp_path: Path) -> tuple[Workspace, Registry]:
    ws = Workspace(tmp_path / "p03ws")
    ws.ensure_workspace_dirs()
    _write_p03_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    # 后端端口：池内保留、池端点保留、越界/池外换号
    backends = {
        "a": 18000,
        "b": 18001,
        "c": 18999,
        "d": 19000,
        "e": 20050,
    }
    identities: dict[str, str] = {}
    for iid, port in backends.items():
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=port),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        manifest.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(manifest)
        reg.allocate_port(iid, port)
        ensure_instance_identity(reg, iid, default_private=["lan"])
        identities[iid] = str((get_instance_state(reg, iid) or {})["identity"])
    # 私网专口映射：同实例跨地址族和用途各自独立；“18999 端点保留”由 c 后端体现
    mapping = {
        f"d:lan:ipv6:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}": {
            "port": 19998,
            "instance_id": "d",
            "instance_identity": identities["d"],
            "scope": "lan",
            "address_family": "ipv6",
            "listen_host": "fe80::1",
            "purpose": PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
        },
        f"d:lan:ipv6:{PRIVATE_PORT_PURPOSE_SHARE_HTTP}": {
            "port": 19997,
            "instance_id": "d",
            "instance_identity": identities["d"],
            "scope": "lan",
            "address_family": "ipv6",
            "listen_host": "fe80::1",
            "purpose": PRIVATE_PORT_PURPOSE_SHARE_HTTP,
        },
        f"d:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}": {
            "port": 19999,
            "instance_id": "d",
            "instance_identity": identities["d"],
            "scope": "lan",
            "address_family": "ipv4",
            "listen_host": "192.168.1.20",
            "purpose": PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
        },
        # 无用途旧键
        "a:tailscale": {
            "port": 19002,
            "instance_id": "a",
            "instance_identity": identities["a"],
            "scope": "tailscale",
            "listen_host": "100.64.0.8",
        },
    }
    with reg.txn() as tx:
        tx.execute(
            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
            ("visibility_private_gateway_ports", json.dumps(mapping)),
        )
    for port in (19998, 19997, 19999, 19002):
        reg.allocate_port("d" if port != 19002 else "a", port)
    # 路由清单：别名 HTTPS、根路径专口、远程管理 HTTPS、独立公网
    routes = {
        "workspace_id": "ws-p03",
        "policy_revision": 1,
        "routes": [
            {
                "entry_id": "r-a-alias",
                "workspace_id": "ws-p03",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "instance_id": "a",
                "instance_identity": identities["a"],
                "aliases": ["a"],
                "allowed_sources": ["192.168.1.0/24"],
                "serve": "proxy",
                "upstream_port": 18000,
            },
            {
                "entry_id": "r-b-alias",
                "workspace_id": "ws-p03",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "instance_id": "b",
                "instance_identity": identities["b"],
                "aliases": ["b"],
                "allowed_sources": ["192.168.1.0/24"],
                "serve": "proxy",
                "upstream_port": 18001,
            },
            {
                "entry_id": "r-d-root",
                "workspace_id": "ws-p03",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.20",
                "listen_port": 19999,
                "protocol": "https",
                "tls": "internal",
                "instance_id": "d",
                "instance_identity": identities["d"],
                "aliases": [],
                "allowed_sources": ["192.168.1.0/24"],
                "serve": "proxy",
                "upstream_port": 19000,
            },
            {
                "entry_id": "r-mgmt",
                "workspace_id": "ws-p03",
                "scope": "management",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 9443,
                "protocol": "https",
                "tls": "internal",
                "aliases": [],
                "allowed_sources": ["192.168.1.0/24"],
                "serve": "proxy",
                "upstream_port": 17800,
            },
            {
                "entry_id": "r-public",
                "workspace_id": "ws-p03",
                "scope": "public",
                "access_mode": "direct",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 18080,
                "protocol": "http",
                "tls": "off",
                "instance_id": "b",
                "instance_identity": identities["b"],
                "aliases": [],
                "allowed_sources": [],
                "serve": "proxy",
                "upstream_port": 18001,
            },
        ],
        "warnings": [],
    }
    routes_path = ws.static_gateway / "visibility-routes.json"
    routes_path.write_text(json.dumps(routes, ensure_ascii=False, indent=2), encoding="utf-8")
    # 其他工作区在目标池内的保留（必须避让且不得释放）
    with contextlib.closing(_host_connect()) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO host_visibility_reservations("
            "port, address_family, listen_host, workspace_id, instance_id, instance_identity, "
            "alias, purpose, reason, state, reserved_at) VALUES "
            "(18005,'ipv4','192.168.1.99','other-ws','other','oid','', 'private_dedicated',"
            "'other workspace','reserved','2026-12-28T00:00:00+08:00')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO host_visibility_reservations("
            "port, address_family, listen_host, workspace_id, instance_id, instance_identity, "
            "alias, purpose, reason, state, reserved_at) VALUES "
            "(19010,'ipv4','192.168.1.99','other-ws','other','oid','', 'private_dedicated',"
            "'other workspace old','reserved','2026-12-28T00:00:00+08:00')"
        )
    return ws, reg


def _file_fingerprint(path: Path) -> str:
    if not path.is_file():
        return "<missing>"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_port_migration_preview_is_readonly_replayable_and_maps_items(
    tmp_path: Path,
) -> None:
    from local_webpage_access.port_migration import (
        KEEP,
        RENUMBER,
        preview_port_migration,
    )

    ws, reg = _seed_p03_workspace(tmp_path)
    reg.close()
    route_path = ws.static_gateway / "visibility-routes.json"
    watched = [ws.config_path, ws.db_path, route_path]
    before = {str(p): _file_fingerprint(p) for p in watched}
    # 先读取一次，确认指纹不变（只读 URI 不创建 -wal/-shm）
    first = preview_port_migration(ws, listeners=[])
    second = preview_port_migration(ws, listeners=[])
    after = {str(p): _file_fingerprint(p) for p in watched}
    assert before == after
    assert first == second
    assert first["digest"] == second["digest"]
    assert first["readOnly"] is True
    assert first["summary"]["blocked"] is False

    # 逐项分类：18000/18001/18999 保留；19000/20050 换号到新池；专口逐用途映射
    items_by_id = {item["id"]: item for item in first["items"]}
    assert items_by_id["backend:a"]["classification"] == KEEP
    assert items_by_id["backend:a"]["targetPort"] == 18000
    assert items_by_id["backend:c"]["classification"] == KEEP
    assert items_by_id["backend:c"]["targetPort"] == 18999
    for iid in ("d", "e"):
        item = items_by_id[f"backend:{iid}"]
        assert item["classification"] == RENUMBER
        assert 18000 <= int(item["targetPort"]) <= 18999
        assert item["targetPort"] != 18005  # 避开其他工作区保留
    # 同一实例 d 的跨地址族/用途三个专口各自独立换号，不按实例名合并
    d_dedicated = [
        item
        for item in first["items"]
        if item["kind"] == "private_dedicated" and item["instance_id"] == "d"
    ]
    assert len(d_dedicated) == 3
    assert all(item["classification"] == RENUMBER for item in d_dedicated)
    assert len({item["targetPort"] for item in d_dedicated}) == 3
    assert {item["purpose"] for item in d_dedicated} == {
        PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
        PRIVATE_PORT_PURPOSE_SHARE_HTTP,
    }
    assert all(18000 <= int(item["targetPort"]) <= 18999 for item in d_dedicated)
    # 无用途旧键仅按原主入口兼容处理，不自动成为分享授权
    legacy_item = next(
        item
        for item in first["items"]
        if item["kind"] == "private_dedicated" and item["legacyKey"] is True
    )
    assert legacy_item["instance_id"] == "a"
    assert legacy_item["purpose"] == "legacy_unscoped"
    assert legacy_item["classification"] == RENUMBER

    # 链接对照：两条 HTTPS 别名 8443 → 17843；根路径专口按映射换号；管理 9443 → 17943；公网不变
    links = first["links"]
    alias_links = [
        link for link in links if link["kind"] == "alias" and link["scope"] == "private"
    ]
    assert len(alias_links) == 2
    assert all(link["oldPort"] == 8443 and link["newPort"] == 17843 for link in alias_links)
    assert all(link["status"] == "renumber" for link in alias_links)
    assert all(link["oldUrl"].startswith("https://192.168.1.10:8443/") for link in alias_links)
    assert all(link["newUrl"].startswith("https://192.168.1.10:17843/") for link in alias_links)
    root_link = next(
        link for link in links if link["kind"] == "root" and link["scope"] == "private"
    )
    assert root_link["oldPort"] == 19999
    assert root_link["newPort"] == next(
        item["targetPort"]
        for item in d_dedicated
        if item["purpose"] == PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS
        and item["address_family"] == "ipv4"
    )
    mgmt = next(link for link in links if link["scope"] == "management")
    assert mgmt["oldPort"] == 9443 and mgmt["newPort"] == 17943
    public = next(link for link in links if link["scope"] == "public")
    assert public["status"] == "retain" and public["newPort"] == 18080

    # 旧全量明文标记（旧模型）与分享判定入口存在
    assert first["config"]["legacyPlaintext"]["becomesShareAuthorization"] is False
    # 容量：其他工作区池内保留计入并避让，旧区间保留不改归属
    assert first["capacity"]["otherWorkspaceReservationsInPool"] == [18005]
    host_ports = {r["port"] for r in first["inventory"]["reservations"]["host"]}
    assert {18005, 19010}.issubset(host_ports)
    assert first["inventory"]["reservations"]["host"]
    assert all(r["targetPort"] != 18005 for r in first["items"] if r.get("kind") == "backend")
    # 恢复入口
    assert first["recovery"]["localManagerUrl"] == "http://127.0.0.1:17800/"
    # 重启对象：越界后端/专口 + 网关入口变化
    kinds = {obj["kind"] for obj in first["restartObjects"]}
    assert {"instance_backend", "private_dedicated", "gateway"}.issubset(kinds)
    # 重复执行摘要稳定（实际执行前应重算）
    assert first["digest"] == second["digest"]


def test_port_migration_preview_blocks_unknown_owner_target_and_capacity(
    tmp_path: Path,
) -> None:
    from local_webpage_access.port_migration import (
        CONFLICT,
        UNKNOWN_OWNER,
        preview_port_migration,
    )

    ws, reg = _seed_p03_workspace(tmp_path)
    reg.close()
    # 目标池内注入归属不明监听 → 阻止并分类 unknown_owner
    result = preview_port_migration(
        ws,
        listeners=[
            {
                "host": "192.168.1.10",
                "port": 18050,
                "pid": 9999,
                "process": "other",
                "address_family": "ipv4",
            }
        ],
    )
    assert not result["blockers"]
    assert result["summary"]["blocked"] is False
    assert any("unknown_owner" in w for w in result["warnings"])
    unknown_items = [item for item in result["items"] if item["classification"] == UNKNOWN_OWNER]
    assert unknown_items and unknown_items[0].get("blocked") is False

    # 固定目标端口被监听 → 冲突阻断
    result_fixed = preview_port_migration(
        ws,
        listeners=[
            {
                "host": "192.168.1.10",
                "port": 17843,
                "pid": 8888,
                "process": "other",
                "address_family": "ipv4",
            }
        ],
    )
    assert any("target_occupied" in b for b in result_fixed["blockers"])
    assert any(item["classification"] == CONFLICT for item in result_fixed["items"])

    # 容量不足：把目标池内其余号码全部由其他工作区保留 → 换号对象受阻
    from local_webpage_access.visibility_store import now_iso

    with contextlib.closing(_host_connect()) as conn, conn:
        for port in range(18000, 18999):
            if port in {18000, 18001, 18999, 18005}:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO host_visibility_reservations("
                "port, address_family, listen_host, workspace_id, instance_id, instance_identity, "
                "alias, purpose, reason, state, reserved_at) VALUES "
                "(?,'ipv4','192.168.1.99','other-ws','other','oid','', 'private_dedicated',"
                "'fill','reserved',?)",
                (port, now_iso()),
            )
    exhausted = preview_port_migration(ws, listeners=[])
    assert any("capacity_insufficient" in b for b in exhausted["blockers"])
    assert exhausted["summary"]["blocked"] is True
    assert any(item["classification"] == CONFLICT for item in exhausted["items"])


def test_port_migration_preview_distinguishes_legacy_plaintext_and_explicit_share(
    tmp_path: Path,
) -> None:
    from local_webpage_access.port_migration import preview_port_migration

    ws, reg = _seed_p03_workspace(tmp_path)
    reg.close()
    # 旧模型（无 visibility 段）全量明文：不得推导为分享授权
    ws.config_path.write_text(
        """\
managerPort: 17800
portPool: {start: 18000, end: 19999}
staticGateway: caddy
staticGatewayPort: 8080
gatewayTls: off
instanceBindHost: 0.0.0.0
""",
        encoding="utf-8",
    )
    legacy = preview_port_migration(ws, listeners=[])
    assert legacy["model"] == "legacy"
    assert legacy["config"]["legacyPlaintext"]["detected"] is True
    assert legacy["config"]["legacyPlaintext"]["becomesShareAuthorization"] is False
    assert legacy["summary"]["sharesReconfirm"] >= 1 or legacy["config"]["legacyPlaintext"]["action"] == "requires_explicit_choice"
    # 恢复成新模型后，显式分享元数据被识别为保留
    _write_p03_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        identity = str((get_instance_state(reg, "a") or {})["identity"])
        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (f"visibility_http_share_scopes:{identity}", json.dumps(["lan"])),
            )
    finally:
        reg.close()
    # 在清单中补一条 LAN HTTP 别名路径
    route_path = ws.static_gateway / "visibility-routes.json"
    data = json.loads(route_path.read_text(encoding="utf-8"))
    data["routes"].append(
        {
            "entry_id": "r-a-http",
            "workspace_id": "ws-p03",
            "scope": "private",
            "access_mode": "lan",
            "address_family": "ipv4",
            "listen_host": "192.168.1.10",
            "listen_port": 8080,
            "protocol": "http",
            "tls": "off",
            "instance_id": "a",
            "instance_identity": identity,
            "aliases": ["a"],
            "allowed_sources": ["192.168.1.0/24"],
            "serve": "proxy",
            "upstream_port": 18000,
        }
    )
    route_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    explicit = preview_port_migration(ws, listeners=[])
    assert explicit["summary"]["sharesRetained"] == 1
    http_link = next(
        link
        for link in explicit["links"]
        if link["scope"] == "private" and link["protocol"] == "http"
    )
    assert http_link["newPort"] == 17880
    assert http_link["status"] == "renumber"
    assert explicit["explicitShareLinks"]


def test_port_migration_preview_cli_is_readonly_without_log_or_sidecars(
    tmp_path: Path,
) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws, reg = _seed_p03_workspace(tmp_path)
    reg.close()
    before = {
        p.relative_to(ws.root).as_posix(): _file_fingerprint(p)
        for p in ws.root.rglob("*")
        if p.is_file()
    }
    res = CliRunner().invoke(
        app,
        ["--workspace", str(ws.root), "workspace", "port-migration-preview", "--json"],
    )
    assert res.exit_code in (0, 1)
    payload = json.loads(res.stdout)
    assert payload["readOnly"] is True
    assert payload["digest"]
    assert not (ws.logs / "lwa.log").exists()
    assert not ws.db_path.with_name(ws.db_path.name + "-wal").exists()
    assert not ws.db_path.with_name(ws.db_path.name + "-shm").exists()
    after = {
        p.relative_to(ws.root).as_posix(): _file_fingerprint(p)
        for p in ws.root.rglob("*")
        if p.is_file()
    }
    assert after == before


# ---------------------------------------------------------------------------
# P01～P03 审计缺陷回归（B1～B11）
# ---------------------------------------------------------------------------


def test_audit_gatewayplainport_validated_even_when_tls_off() -> None:
    """B4：gatewayTls=off 时 gatewayPlainPort 仍须与管理口/TLS 口/端口池互斥。"""
    from local_webpage_access.errors import ConfigError

    base = {"gatewayTls": "off", "managerPort": 17800}
    for bad in (17800, 8443, 9443, 18000, 18999):
        with pytest.raises(ConfigError):
            Config.from_dict({**base, "gatewayPlainPort": bad})
    ok = Config.from_dict({**base, "gatewayPlainPort": 17880})
    assert http_share_port(ok) == 17880


def test_audit_manager_ui_treats_blocked_gateway_as_restricted() -> None:
    """B2：blocked 网关必须与 restricted 一样禁用写入口并显示横幅。"""
    import local_webpage_access

    app_js = (
        Path(local_webpage_access.__file__).parent / "manager_static" / "app.js"
    ).read_text(encoding="utf-8")
    assert "snap.gateway.restricted || snap.gateway.blocked" in app_js
    banner_lines = [line for line in app_js.splitlines() if "data-gateway-banner" in line]
    assert len(banner_lines) == 2
    for line in banner_lines:
        assert "gateway.restricted || visibility.snapshot.gateway.blocked" in line
    # 回归：新装内部 HTTPS 缺 Caddy 时后端确为 blocked 且 restricted=False。
    status = gateway_runtime_status(
        _new_model_config(gatewayTls="internal"), caddy_bin=False
    )
    assert status.blocked is True and status.restricted is False


def test_audit_snapshot_verifies_builtin_even_when_caddy_not_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B3：gateway_running=False（仅表示 Caddy）不得短路 builtin 预览核实。"""
    import local_webpage_access.visibility_status as vs

    ws, reg = _registry_ws(tmp_path, "snap")
    try:
        cfg = _new_model_config(gatewayTls="off")
        monkeypatch.setattr(vs, "verified_builtin_preview_running", lambda _ws: True)
        snap = vs.collect_visibility_snapshot(
            ws, config=cfg, registry=reg, gateway_running=False
        )
        assert snap["gateway"]["actualGateway"] == "builtin"
        monkeypatch.setattr(vs, "verified_builtin_preview_running", lambda _ws: False)
        snap2 = vs.collect_visibility_snapshot(
            ws, config=cfg, registry=reg, gateway_running=False
        )
        assert snap2["gateway"]["actualGateway"] is None
    finally:
        reg.close()


def test_audit_release_private_port_uses_stored_listen_host(tmp_path: Path) -> None:
    """B5：以映射内 listen_host 为实际绑定地址核实关闭，调用方换 IP 不得绕过。"""
    import local_webpage_access.visibility_routes as routes

    ws, reg = _registry_ws(tmp_path / "rel")
    original_probe = routes.is_port_in_use
    routes.is_port_in_use = lambda *_a, **_k: False
    try:
        _seed_private_instance(ws, reg)
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        cfg = load_config(ws)
        identity = str((get_instance_state(reg, "demo") or {})["identity"])
        port = _allocate_private_gateway_port(
            reg,
            cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={17800, 17843, 17880, 17943, 18000},
            instance_identity=identity,
            purpose=PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
        )
        states = {("192.168.1.10", port): "open"}  # 真实监听仍在原地址

        def checker(host: str, p: int) -> str:
            return states.get((host, p), "closed")

        with pytest.raises(RouteConflictError):
            release_private_gateway_port(
                reg,
                instance_id="demo",
                instance_identity=identity,
                scope="lan",
                listen_host="192.168.1.99",  # 同族另一 IP
                purpose=PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
                verified_clear=True,
                confirmed_by="test",
                release_reason="换网后探测",
                listener_check=checker,
            )
        assert f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}" in _load_private_gateway_ports(reg)
        # 原地址关闭后，即便调用方传入另一 IP，也按持久化地址清理保留。
        states.clear()
        result = release_private_gateway_port(
            reg,
            instance_id="demo",
            instance_identity=identity,
            scope="lan",
            listen_host="192.168.1.99",
            purpose=PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
            verified_clear=True,
            confirmed_by="test",
            release_reason="已关闭",
            listener_check=checker,
        )
        assert result["released"] is True
        assert result["listen_host"] == "192.168.1.10"
        with contextlib.closing(_host_connect()) as conn:
            leftovers = conn.execute(
                "SELECT state FROM host_visibility_reservations WHERE port = ?", (port,)
            ).fetchall()
        assert leftovers and all(row["state"] == "released" for row in leftovers)
        local_left = reg.conn.execute(
            "SELECT state FROM visibility_reservations WHERE port = ?", (port,)
        ).fetchall()
        assert all(row["state"] == "released" for row in local_left)
    finally:
        routes.is_port_in_use = original_probe
        reg.close()


def test_audit_port_pool_capacity_passes_explicit_ipv4_host(tmp_path: Path) -> None:
    """B6：显式 IPv4 host 必须传给探测器。"""
    ws, reg = _registry_ws(tmp_path, "cap")
    try:
        cfg = Config(portPool={"start": 18000, "end": 18019})
        seen: list[tuple[int, object]] = []

        def probe(port: int, **kwargs: object) -> bool:
            seen.append((port, kwargs.get("host")))
            return False

        inspect_port_pool_capacity(cfg, reg, probe=probe, host="127.0.0.1")
        assert seen and all(host == "127.0.0.1" for _p, host in seen)
        seen.clear()

        def legacy_probe(port: int) -> bool:  # 默认通配地址保持单参数兼容
            seen.append((port, None))
            return False

        inspect_port_pool_capacity(cfg, reg, probe=legacy_probe)
        assert len(seen) == 20
    finally:
        reg.close()


def test_audit_compose_port_entries_split_host_and_container(tmp_path: Path) -> None:
    """B7：HOST:CONTAINER 不得拆反，/tcp 后缀、IP 前缀、长语法均正确。"""
    from local_webpage_access.port_migration import (
        _parse_compose_mappings,
        _parse_compose_port_entry,
    )

    assert _parse_compose_port_entry("18001:3000") == (18001, 3000)
    assert _parse_compose_port_entry("18002:4000/tcp") == (18002, 4000)
    assert _parse_compose_port_entry("127.0.0.1:18003:5000") == (18003, 5000)
    assert _parse_compose_port_entry("[::1]:18004:6000/udp") == (18004, 6000)
    assert _parse_compose_port_entry("3000") == (None, 3000)
    assert _parse_compose_port_entry({"target": 80, "published": 18005}) == (18005, 80)
    assert _parse_compose_port_entry("18000-18002:3000-3002") == (None, None)

    ws, reg = _registry_ws(tmp_path, "compose")
    try:
        compose = ws.root / "apps" / "a" / "docker" / "compose.yaml"
        compose.parent.mkdir(parents=True)
        compose.write_text(
            "services:\n  web:\n    ports:\n      - '18001:3000'\n      - '18002:4000/tcp'\n",
            encoding="utf-8",
        )
        mappings = _parse_compose_mappings(
            ws,
            [{"id": "a"}],
            [{"instance_id": "a", "host_port": 18000, "internal_port": 3000}],
        )
        pairs = {(m["raw"], m["hostPort"], m["containerPort"]) for m in mappings}
        assert pairs == {("18001:3000", 18001, 3000), ("18002:4000/tcp", 18002, 4000)}
        assert all(m["registryHostPort"] == 18000 for m in mappings)
    finally:
        reg.close()


def test_bug1570_unrelated_pool_listener_warns_without_blocking_no_renumber_workspace(
    tmp_path: Path,
) -> None:
    """BUG-1570：无需换号时，池内无关监听仅告警并排除候选，不再阻断整次迁移。"""
    from local_webpage_access.port_migration import UNKNOWN_OWNER, preview_port_migration

    ws, reg = _registry_ws(tmp_path / "bug1570")
    try:
        _insert_instance(reg, "demo")
        reg.allocate_port("demo", 18000)
    finally:
        reg.close()
    ws.config_path.write_text(
        """\
managerPort: 17800
managerHost: 127.0.0.1
portPool:
  start: 18000
  end: 18999
staticGateway: caddy
staticGatewayPort: 17880
gatewayTls: internal
gatewayTlsPort: 17843
managerTlsPort: 17943
instanceBindHost: 127.0.0.1
visibility:
  version: 1
  management:
    scope: local
  applicationDefault:
    private: []
  outlet:
    enabled: false
""",
        encoding="utf-8",
    )
    result = preview_port_migration(
        ws,
        listeners=[
            {
                "host": "127.0.0.1",
                "port": 18488,
                "pid": 7777,
                "process": "WorkBuddy",
                "address_family": "ipv4",
            }
        ],
    )
    assert result["capacity"]["renumberNeeded"] == 0
    assert result["summary"]["blocked"] is False
    assert not result["blockers"]
    assert any("unknown_owner" in w and "18488" in w for w in result["warnings"])
    item = next(item for item in result["items"] if item.get("kind") == "listener")
    assert item["classification"] == UNKNOWN_OWNER
    assert item["blocked"] is False


def test_audit_unknown_owner_listener_is_not_assigned_as_candidate(tmp_path: Path) -> None:
    """B8：目标池内归属未明的监听端口不得被分配给越界实例。"""
    from local_webpage_access.port_migration import preview_port_migration

    ws, reg = _seed_p03_workspace(tmp_path)
    reg.close()
    # 种子占用 18000/18001/18005/18999，首个空闲候选原为 18002。
    result = preview_port_migration(
        ws,
        listeners=[
            {
                "host": "0.0.0.0",
                "port": 18002,
                "pid": 4242,
                "process": "stranger",
                "address_family": "ipv4",
            }
        ],
    )
    assert not result["blockers"]
    assert any("unknown_owner" in w and "18002" in w for w in result["warnings"])
    assigned = [
        item["targetPort"]
        for item in result["items"]
        if item["kind"] in ("backend", "private_dedicated")
        and item.get("targetPort") is not None
    ]
    assert 18002 not in assigned


def test_audit_http_links_and_shares_agree_without_authorization(tmp_path: Path) -> None:
    """B9：无逐实例授权或入口禁用时，links 与 shares 均为关闭。"""
    from local_webpage_access.port_migration import preview_port_migration

    ws, reg = _seed_p03_workspace(tmp_path)
    identity = str((get_instance_state(reg, "a") or {})["identity"])
    reg.close()
    route_path = ws.static_gateway / "visibility-routes.json"
    data = json.loads(route_path.read_text(encoding="utf-8"))
    data["routes"].append(
        {
            "entry_id": "r-a-http",
            "workspace_id": "ws-p03",
            "scope": "private",
            "access_mode": "lan",
            "address_family": "ipv4",
            "listen_host": "192.168.1.10",
            "listen_port": 8080,
            "protocol": "http",
            "tls": "off",
            "instance_id": "a",
            "instance_identity": identity,
            "aliases": ["a"],
            "allowed_sources": ["192.168.1.0/24"],
            "serve": "proxy",
            "upstream_port": 18000,
        }
    )
    route_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def http_link(result: dict) -> dict:
        return next(
            link
            for link in result["links"]
            if link["scope"] == "private" and link["protocol"] == "http"
        )

    # 无显式授权：不得宣称迁移到 17880。
    no_auth = preview_port_migration(ws, listeners=[])
    assert http_link(no_auth)["status"] == "closed_or_reconfirm"
    assert http_link(no_auth)["newPort"] is None
    assert no_auth["shares"][0]["status"] == "closed"

    # 有显式授权但 HTTP 分享入口被禁用：同样关闭。
    reg = Registry(ws.db_path)
    reg.open()
    try:
        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (f"visibility_http_share_scopes:{identity}", json.dumps(["lan"])),
            )
    finally:
        reg.close()
    ws.config_path.write_text(
        _read_cfg_without_static_port(ws.config_path.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    disabled = preview_port_migration(ws, listeners=[])
    assert http_link(disabled)["status"] == "closed_or_reconfirm"
    assert disabled["shares"][0]["status"] == "closed"


def _read_cfg_without_static_port(text: str) -> str:
    return "\n".join(
        "staticGatewayPort: null" if line.startswith("staticGatewayPort:") else line
        for line in text.splitlines()
    ) + "\n"


def test_audit_capacity_retained_counts_before_plan_allocation(tmp_path: Path) -> None:
    """B10：retainedOrReserved 只统计分配前原保留，不含计划新分配端口。"""
    from local_webpage_access.port_migration import preview_port_migration

    ws, reg = _seed_p03_workspace(tmp_path)
    reg.close()
    capacity = preview_port_migration(ws, listeners=[])["capacity"]
    # 种子：后端 18000/18001/18999 + 其他工作区保留 18005 = 4 个原保留。
    assert capacity["retainedOrReserved"] == 4
    assert capacity["occupiedAfterPlan"] == (
        capacity["retainedOrReserved"] + capacity["renumberNeeded"]
    )


def test_audit_host_reservations_block_fixed_target_and_pool_backend(tmp_path: Path) -> None:
    """B11：其他工作区主机保留同样阻断固定目标端口与池内后端端口。"""
    from local_webpage_access.port_migration import CONFLICT, preview_port_migration
    from local_webpage_access.visibility_store import now_iso

    ws, reg = _seed_p03_workspace(tmp_path)
    reg.close()
    with contextlib.closing(_host_connect()) as conn, conn:
        for port in (17843, 18001):
            conn.execute(
                "INSERT OR REPLACE INTO host_visibility_reservations("
                "port, address_family, listen_host, workspace_id, instance_id, "
                "instance_identity, alias, purpose, reason, state, reserved_at) VALUES "
                "(?,'ipv4','192.168.1.99','other-ws','other','oid','','private_dedicated',"
                "'other','reserved',?)",
                (port, now_iso()),
            )
    result = preview_port_migration(ws, listeners=[])
    assert any("target_occupied" in b and "gateway_https" in b for b in result["blockers"])
    backend_b = next(i for i in result["items"] if i["id"] == "backend:b")
    assert backend_b["classification"] == CONFLICT and backend_b["blocked"] is True
    assert any("池内端口 18001" in b for b in result["blockers"])
