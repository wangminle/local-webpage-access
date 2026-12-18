"""W01 可见范围策略、身份、持久化与配置合并测试。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
import yaml

from local_webpage_access.config import Config, PortPool, load_config
from local_webpage_access.config_edit import save_workspace_visibility
from local_webpage_access.errors import ConfigError
from local_webpage_access.lan_policy import write_lan_policy
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.registry.connection import (
    CURRENT_SCHEMA_VERSION,
    get_schema_version,
)
from local_webpage_access.visibility_policy import (
    ApplicationDefaultPolicy,
    InstanceVisibilityPolicy,
    ManagementPolicy,
    OutletPolicy,
    PublicGrant,
    VisibilityConflictError,
    VisibilityPolicyError,
    WorkspaceVisibilityPolicy,
    assert_port_usable,
    default_workspace_visibility,
    forbidden_port_reason,
    normalize_lan_networks,
    parse_instance_visibility,
    parse_workspace_visibility,
    validate_listen_target,
)
from local_webpage_access.visibility_store import (
    classify_workspace,
    create_operation,
    ensure_instance_identity,
    get_instance_state,
    get_operation,
    list_grants,
    mark_workspace_model_ready,
    release_reservation,
    reserve_resource,
    reserved_aliases,
    reserved_ports,
    retire_instance_identity,
    set_instance_policy,
    source_identity_for,
    update_operation,
    update_public_binding,
)


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


# ---- W01.01 policy model -----------------------------------------------------


def test_model_defaults_and_roundtrip() -> None:
    policy = InstanceVisibilityPolicy(private=["tailscale", "lan"])
    assert policy.private == ["lan", "tailscale"]
    assert policy.preset == "lan+tailscale"
    assert policy.is_local is False
    dumped = policy.model_dump(mode="json")
    assert dumped == {
        "version": 1,
        "private": ["lan", "tailscale"],
        "public": None,
        "lanNetworks": None,
    }
    assert InstanceVisibilityPolicy.model_validate(dumped) == policy

    grant = PublicGrant(mode="direct")
    assert grant.protocol == "http"
    dumped = InstanceVisibilityPolicy(private=["lan"], public=grant).model_dump(mode="json")
    assert dumped["public"]["mode"] == "direct"
    assert InstanceVisibilityPolicy.model_validate(dumped).public is not None

    # 中文/JSON 双重往返
    assert parse_instance_visibility(json.loads(json.dumps(dumped))) == InstanceVisibilityPolicy(
        private=["lan"], public=PublicGrant(mode="direct")
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"private": ["lan", "lan"]},
        {"private": ["localhost"]},
        {"private": ["local"]},
        {"private": ["public"]},
        {"private": ["lan"], "public": {"mode": "unknown"}},
        {"private": ["lan"], "public": {}},
        {"private": ["lan"], "public": {"mode": None}},
        {"public": {"mode": "direct"}, "unknownField": True},
        {"visibility": "public"},
        {"public": True},
        {"defaultPublic": True},
        {"private": "lan"},
        {"version": 2},
        {"public": {"mode": "direct", "protocol": "https"}},
    ],
)
def test_instance_policy_rejects_illegal_inputs(payload: dict) -> None:
    with pytest.raises((ValueError, VisibilityPolicyError)):
        parse_instance_visibility(payload)


def test_public_preset_requires_explicit_mode() -> None:
    with pytest.raises(VisibilityPolicyError, match="direct"):
        InstanceVisibilityPolicy.from_preset("public")
    assert InstanceVisibilityPolicy.from_preset("local").is_local
    assert InstanceVisibilityPolicy.from_preset("lan").private == ["lan"]


def test_management_policy_single_choice_and_lan_networks() -> None:
    assert ManagementPolicy().scope == "local"
    assert ManagementPolicy(scope="tailscale").networks == []
    lan = ManagementPolicy(scope="lan", networks=["192.168.1.0/24", "10.2.3.4/32"])
    assert lan.networks == ["192.168.1.0/24", "10.2.3.4/32"]
    with pytest.raises((ValueError, VisibilityPolicyError), match="主机位越界"):
        ManagementPolicy(scope="lan", networks=["192.168.1.50/24"])
    for kwargs in (
        {"scope": "public"},
        {"scope": "lan"},
        {"scope": "lan", "networks": []},
        {"scope": "local", "networks": ["192.168.1.0/24"]},
        {"scope": "tailscale", "networks": ["10.0.0.1/8"]},
        {"scope": "lan", "networks": ["0.0.0.0/0"]},
        {"scope": "lan", "networks": ["8.8.8.0/24"]},
        {"scope": "lan", "networks": ["fd00::/8"]},
        {"scope": "lan", "networks": ["not-a-cidr"]},
        {"scope": "lan", "networks": ["192.168.1.0/24", "192.168.1.1/24"]},
        {"scope": "local", "networks": ["127.0.0.1/32"]},
    ):
        with pytest.raises((ValueError, VisibilityPolicyError)):
            ManagementPolicy(**kwargs)


def test_application_default_forbids_public_and_workspace_defaults_local() -> None:
    assert ApplicationDefaultPolicy().preset == "local"
    assert ApplicationDefaultPolicy(private=["lan", "tailscale"]).preset == "lan+tailscale"
    with pytest.raises(ValueError):
        ApplicationDefaultPolicy(private=["public"])
    with pytest.raises(ValueError):
        ApplicationDefaultPolicy(private=["tailscale", "tailscale"])
    ws = default_workspace_visibility()
    assert ws.version == 1
    assert ws.management.scope == "local"
    assert ws.applicationDefault.private == []
    assert ws.outlet.enabled is False
    dumped = ws.model_dump(mode="json")
    assert WorkspaceVisibilityPolicy.model_validate(dumped) == ws
    with pytest.raises(ValueError):
        WorkspaceVisibilityPolicy.model_validate(
            {**dumped, "applicationDefault": {"private": ["public"]}}
        )
    with pytest.raises(ValueError):
        OutletPolicy(enabled="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        parse_workspace_visibility({"management": {"scope": "public"}})
    with pytest.raises(ValueError):
        parse_workspace_visibility({"management": {"scope": "local"}, "extra": 1})


def test_normalize_lan_networks_canonical_and_unique() -> None:
    assert normalize_lan_networks(["192.168.1.0/24", "10.0.0.0/8"]) == [
        "192.168.1.0/24",
        "10.0.0.0/8",
    ]
    with pytest.raises(ValueError, match="主机位越界.*192.168.1.0/24"):
        normalize_lan_networks(["192.168.1.7/24", "10.0.0.0/8"])
    with pytest.raises(ValueError):
        normalize_lan_networks(["192.168.1.0/24", "192.168.1.0/24"])


def test_config_visibility_section_load_and_legacy_default() -> None:
    legacy = Config()
    assert legacy.visibility is None
    assert "visibility" not in yaml.safe_load(legacy.to_yaml())
    cfg = Config.from_dict(
        {
            "staticGateway": "builtin",
            "visibility": {
                "version": 1,
                "management": {"scope": "tailscale"},
                "applicationDefault": {"private": ["lan"]},
                "outlet": {"enabled": False},
            },
        }
    )
    assert cfg.visibility is not None
    assert cfg.visibility.management.scope == "tailscale"
    assert cfg.visibility.applicationDefault.private == ["lan"]
    assert "visibility" in yaml.safe_load(cfg.to_yaml())
    with pytest.raises(ConfigError):
        Config.from_dict({"visibility": {"management": {"scope": "public"}}})
    with pytest.raises(ConfigError):
        Config.from_dict({"visibility": {"applicationDefault": {"private": ["public"]}}})


# ---- W01.05 config merge -----------------------------------------------------


def test_save_workspace_visibility_merges_preserving_comments_and_other_fields(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "# keep-header\n"
        "staticGateway: builtin\n"
        "lanIpStrategy: auto # keep-lan-comment\n"
        'buildProxy:\n  enabled: false\n  url: ""\n  network: ""\n',
        encoding="utf-8",
    )
    policy = WorkspaceVisibilityPolicy(
        management=ManagementPolicy(scope="lan", networks=["192.168.1.0/24"]),
        applicationDefault=ApplicationDefaultPolicy(private=["lan"]),
    )
    saved = save_workspace_visibility(ws, policy)
    assert saved.visibility == policy
    text = ws.config_path.read_text(encoding="utf-8")
    assert "# keep-header" in text
    assert "# keep-lan-comment" in text
    assert "buildProxy:" in text
    loaded = load_config(ws)
    assert loaded.visibility == policy
    assert loaded.lanIpStrategy == "auto"

    # LAN 策略写入不丢 visibility 段
    write_lan_policy(ws, "192.168.1.20")
    loaded2 = load_config(ws)
    assert loaded2.manualLanIp == "192.168.1.20"
    assert loaded2.visibility == policy

    # 二次写入替换 visibility 段而非追加重复键
    policy2 = WorkspaceVisibilityPolicy(outlet=OutletPolicy(enabled=True))
    save_workspace_visibility(ws, policy2)
    text2 = ws.config_path.read_text(encoding="utf-8")
    assert text2.count("\nvisibility:") == 1
    assert load_config(ws).visibility == policy2


def test_save_workspace_visibility_handles_json_style_and_conflict(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        json.dumps({"staticGateway": "builtin", "managerPort": 17800}),
        encoding="utf-8",
    )
    policy = WorkspaceVisibilityPolicy(management=ManagementPolicy(scope="tailscale"))
    save_workspace_visibility(ws, policy)
    loaded = load_config(ws)
    assert loaded.managerPort == 17800
    assert loaded.visibility == policy

    with pytest.raises(VisibilityConflictError):
        save_workspace_visibility(ws, default_workspace_visibility(), expected_digest="wrong")
    # 失败不写入
    assert load_config(ws).visibility == policy


def test_save_workspace_visibility_concurrent_with_lan_and_build_fields(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "staticGateway: builtin\nlanIpStrategy: auto\nmanualLanIp: null\n"
        'buildProxy:\n  enabled: false\n  url: ""\n  network: ""\n',
        encoding="utf-8",
    )
    errors: list[BaseException] = []

    def save_visibility() -> None:
        try:
            for idx in range(5):
                save_workspace_visibility(
                    ws,
                    WorkspaceVisibilityPolicy(outlet=OutletPolicy(enabled=bool(idx % 2))),
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def save_lan() -> None:
        try:
            for idx in range(5):
                write_lan_policy(ws, "192.168.1.20" if idx % 2 else None)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=save_visibility), threading.Thread(target=save_lan)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    final = load_config(ws)
    assert final.visibility is not None
    assert final.staticGateway == "builtin"


# ---- W01.02 / W01.03 identities and store ------------------------------------


def test_identity_stable_for_normal_use_and_new_after_delete_or_recreate(
    registry: Registry,
) -> None:
    source = source_identity_for("zip", path="/tmp/a.zip")
    first = ensure_instance_identity(registry, "demo", source_identity=source)
    again = ensure_instance_identity(registry, "demo")
    assert first["identity"] == again["identity"]
    assert first["identity"] == again["identity"]
    assert len(first["identity"]) == 32
    # 常规更新保留身份（来源变更只更新 source_identity）
    new_source = source_identity_for("folder", path="/tmp/dir")
    updated = ensure_instance_identity(registry, "demo", source_identity=new_source)
    assert updated["identity"] == first["identity"]
    assert updated["source_identity"] == new_source

    # 删除/墓碑后同 ID 重建必须获得新身份，旧授权不可复用
    retire_instance_identity(registry, "demo", state="deleted")
    recreated = ensure_instance_identity(registry, "demo", source_identity=source)
    assert recreated["identity"] != first["identity"]
    assert recreated["policy_revision"] == 1
    assert list_grants(registry, instance_id="demo") == []


def test_schema_v9_fresh_old_and_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "new.db"
    reg = Registry(db)
    reg.open()
    try:
        assert CURRENT_SCHEMA_VERSION == 9
        assert get_schema_version(reg.conn) == 9
        tables = {
            row[0]
            for row in reg.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {
            "visibility_identities",
            "visibility_grants",
            "visibility_operations",
            "visibility_reservations",
        } <= tables
        assert get_schema_version(reg.conn) == 9
    finally:
        reg.close()
    # 二次打开/迁移幂等
    reg2 = Registry(db)
    reg2.open()
    assert get_schema_version(reg2.conn) == 9
    reg2.close()


def test_set_instance_policy_cas_grants_and_public_binding(registry: Registry) -> None:
    ensure_instance_identity(registry, "demo")
    state = set_instance_policy(
        registry,
        "demo",
        InstanceVisibilityPolicy(private=["lan"]),
        expected_revision=1,
    )
    assert state["policy_revision"] == 2
    assert state["private_scope"] == ["lan"]
    assert state["public_mode"] is None
    grants = list_grants(registry, instance_id="demo")
    assert [g["scope"] for g in grants] == ["lan"]
    # 过期修订被拒绝
    with pytest.raises(VisibilityConflictError):
        set_instance_policy(registry, "demo", InstanceVisibilityPolicy(), expected_revision=1)
    # 合法修订替换 grants，不累积旧授权
    state = set_instance_policy(
        registry,
        "demo",
        InstanceVisibilityPolicy(private=["tailscale"], public=PublicGrant(mode="loopback")),
        expected_revision=2,
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 20001,
        },
    )
    assert state["public_mode"] == "loopback"
    assert state["policy_revision"] == 3
    active = list_grants(registry, instance_id="demo")
    assert sorted(g["scope"] for g in active) == ["public", "tailscale"]
    public = [g for g in active if g["scope"] == "public"][0]
    assert public["public_mode"] == "loopback"
    assert public["address_family"] == "ipv4"
    assert public["listen_host"] == "127.0.0.1"
    assert public["listen_port"] == 20001
    # 直接绑定更新且拒绝身份不匹配
    with pytest.raises(VisibilityConflictError):
        update_public_binding(
            registry,
            "demo",
            identity="other",
            mode="direct",
            address_family="ipv4",
            listen_host="203.0.113.10",
            listen_port=20002,
        )
    updated = update_public_binding(
        registry,
        "demo",
        mode="direct",
        address_family="ipv4",
        listen_host="203.0.113.10",
        listen_port=20002,
    )
    assert updated["public_mode"] == "direct"


def test_operation_journal_idempotency_and_stage_updates(registry: Registry) -> None:
    payload = {"instance": "demo", "target": ["lan"]}
    op = create_operation(
        registry,
        operation_id="op-1",
        kind="visibility.set",
        payload=payload,
        instance_id="demo",
    )
    assert op["stage"] == "previewed"
    again = create_operation(
        registry,
        operation_id="op-1",
        kind="visibility.set",
        payload=payload,
        instance_id="demo",
    )
    assert again["operation_id"] == "op-1"
    with pytest.raises(VisibilityConflictError):
        create_operation(
            registry,
            operation_id="op-1",
            kind="visibility.set",
            payload={"instance": "other"},
        )
    done = update_operation(
        registry,
        "op-1",
        stage="verified",
        status="succeeded",
        result={"route": "ok"},
    )
    assert done["stage"] == "verified"
    assert done["status"] == "succeeded"
    assert done["result"] == {"route": "ok"}
    assert get_operation(registry, "op-1")["request_hash"] == op["request_hash"]


def test_resource_reservations_survive_delete_and_block_reuse_until_release(
    registry: Registry, tmp_path: Path
) -> None:
    ws_id = registry.get_or_create_workspace_id()
    ensure_instance_identity(registry, "demo")
    identity = get_instance_state(registry, "demo")["identity"]
    reg = reserve_resource(
        registry,
        port=20001,
        address_family="ipv4",
        listen_host="203.0.113.10",
        instance_id="demo",
        instance_identity=identity,
        purpose="public",
        reason="retracted: bridge reload failed",
        workspace_id=ws_id,
    )
    assert reg["state"] == "reserved"
    assert 20001 in reserved_ports(registry)
    # 幂等重试
    assert (
        reserve_resource(
            registry,
            port=20001,
            address_family="ipv4",
            listen_host="203.0.113.10",
            instance_id="demo",
            instance_identity=identity,
            reason="retry",
            workspace_id=ws_id,
        )["state"]
        == "reserved"
    )
    # 其他实例/新身份不能复用
    with pytest.raises(VisibilityConflictError):
        reserve_resource(
            registry,
            port=20001,
            address_family="ipv4",
            listen_host="203.0.113.10",
            instance_id="demo",
            instance_identity="new-identity",
            reason="reuse",
            workspace_id=ws_id,
        )
    # 别名保留
    alias_row = reserve_resource(
        registry,
        port=0,
        instance_id="demo",
        instance_identity=identity,
        alias="demo",
        reason="retracted alias",
        workspace_id=ws_id,
    )
    assert alias_row["state"] == "reserved"
    assert reserved_aliases(registry) == {"demo": "demo"}

    # 实例删除不影响保留记录
    registry.delete_instance("demo")
    assert 20001 in reserved_ports(registry)
    assert reserved_aliases(registry) == {"demo": "demo"}

    with pytest.raises(ValueError):
        release_reservation(
            registry,
            port=20001,
            address_family="ipv4",
            listen_host="203.0.113.10",
            verified_clear=False,
            confirmed_by="maintainer",
            release_reason="mapping removed",
            release_evidence={"active_connections": 0, "backend_clear": True, "external_mapping": "confirmed_removed"},
        )
    with pytest.raises(ValueError):
        release_reservation(
            registry,
            port=20001,
            address_family="ipv4",
            listen_host="203.0.113.10",
            verified_clear=True,
            confirmed_by="",
            release_reason="mapping removed",
            release_evidence={"active_connections": 0, "backend_clear": True, "external_mapping": "confirmed_removed"},
        )
    released = release_reservation(
        registry,
        port=20001,
        address_family="ipv4",
        listen_host="203.0.113.10",
        verified_clear=True,
        confirmed_by="maintainer",
        release_reason="external mapping removed",
        release_evidence={"active_connections": 0, "backend_clear": True, "external_mapping": "confirmed_removed"},
    )
    assert released["state"] == "released"
    assert 20001 not in reserved_ports(registry)
    # 释放后可被新实例复用
    ensure_instance_identity(registry, "fresh")
    fresh_identity = get_instance_state(registry, "fresh")["identity"]
    assert (
        reserve_resource(
            registry,
            port=20001,
            address_family="ipv4",
            listen_host="203.0.113.10",
            instance_id="fresh",
            instance_identity=fresh_identity,
            reason="new publish",
            workspace_id=ws_id,
        )["state"]
        == "reserved"
    )


def test_host_ledger_blocks_cross_workspace_reuse(registry: Registry, tmp_path: Path) -> None:
    other_reg = Registry(tmp_path / "other" / "local-web.db")
    other_reg.open()
    try:
        ws1 = registry.get_or_create_workspace_id()
        ws2 = other_reg.get_or_create_workspace_id()
        ensure_instance_identity(registry, "demo", workspace_id=ws1)
        ensure_instance_identity(other_reg, "other", workspace_id=ws2)
        reserve_resource(
            registry,
            port=20002,
            address_family="ipv4",
            listen_host="127.0.0.1",
            instance_id="demo",
            instance_identity=get_instance_state(registry, "demo")["identity"],
            reason="retracted",
            workspace_id=ws1,
        )
        with pytest.raises(VisibilityConflictError):
            reserve_resource(
                other_reg,
                port=20002,
                address_family="ipv4",
                listen_host="127.0.0.1",
                instance_id="other",
                instance_identity=get_instance_state(other_reg, "other")["identity"],
                reason="new",
                workspace_id=ws2,
            )
        # 失败不应在本工作区表留下污染行
        assert reserved_ports(other_reg, include_host_ledger=False) == set()
    finally:
        other_reg.close()


def test_workspace_classification_and_markers(tmp_path: Path) -> None:
    import shutil

    root = tmp_path / "ws-new"
    root.mkdir()
    assert classify_workspace(root) == "new"

    legacy = Workspace(tmp_path / "legacy")
    legacy.ensure_workspace_dirs()
    shutil.copy2(
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "visibility_baseline"
        / "legacy-local-web.yml",
        legacy.config_path,
    )
    shutil.copy2(
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "visibility_baseline"
        / "legacy-registry-schema8.sqlite",
        legacy.db_path,
    )
    assert classify_workspace(legacy.root) == "legacy"

    # 新模型配置但旧库实例尚未写模型标记 → 不得当作已完成/正常，进入恢复诊断
    save_workspace_visibility(legacy, default_workspace_visibility())
    assert classify_workspace(legacy.root) == "recovery_required"

    # W09-C11：冲突态默认 open() 不得自动升库到 v9，须显式 migrate_schema=True 才升级。
    reg = Registry(legacy.db_path)
    reg.open()
    try:
        assert get_schema_version(reg.conn) == 8
    finally:
        reg.close()
    reg = Registry(legacy.db_path)
    reg.open(migrate_schema=True)
    try:
        assert get_schema_version(reg.conn) == 9
        mark_workspace_model_ready(reg)
        assert classify_workspace(legacy.root) == "current"
        reg.conn.execute(
            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES "
            "('visibility_migration_state', 'in_progress')"
        )
    finally:
        reg.close()
    assert classify_workspace(legacy.root) == "recovery_required"

    # 配置文件损坏
    legacy.config_path.write_text("visibility: [unclosed\n", encoding="utf-8")
    assert classify_workspace(legacy.root) == "recovery_required"


# ---- W01.06 port and purpose validation --------------------------------------


def test_port_purpose_validation_covers_reserved_roles_and_changed_ports() -> None:
    config = Config(
        managerPort=27800,
        managerTlsPort=29443,
        gatewayTlsPort=28443,
        gatewayPlainPort=28080,
        staticGatewayPort=28081,
        portPool=PortPool(start=30000, end=30010),
    )
    base = dict(
        config=config,
        purpose="public",
        admin_port=31111,
        existing_instance_ports=[31001],
        reserved_ports=[31002],
    )
    for port, match in (
        (80, "80"),
        (443, "443"),
        (27800, "管理服务后端"),
        (29443, "管理"),
        (28443, "HTTPS"),
        (28080, "明文"),
        (28081, "别名"),
        (30005, "端口池"),
        (2019, "管理接口"),
        (31111, "管理接口"),
        (31001, "实例后端"),
        (31002, "保留记录"),
        (0, "越界"),
        (70000, "越界"),
    ):
        assert forbidden_port_reason(port, **base) is not None, port
    assert forbidden_port_reason(32001, **base) is None
    # 改号后原用途端口恢复可用，但新用途端口必须被拒绝；不能只看端口号
    changed = Config(managerPort=27800, portPool=PortPool(start=30000, end=30010))
    assert forbidden_port_reason(17800, config=changed) is None
    assert forbidden_port_reason(27800, config=changed) is not None
    with pytest.raises(VisibilityPolicyError):
        assert_port_usable(27800, config=changed)


def test_listen_target_validation_for_direct_and_loopback() -> None:
    assert validate_listen_target("loopback", "127.0.0.1", 20001) == (
        "ipv4",
        "127.0.0.1",
        20001,
    )
    assert validate_listen_target("loopback", "[::1]", 20001, "ipv6") == (
        "ipv6",
        "::1",
        20001,
    )
    assert validate_listen_target("direct", "203.0.113.10", 20002, "ipv4") == (
        "ipv4",
        "203.0.113.10",
        20002,
    )
    for kwargs in (
        ("direct", "127.0.0.1", 20002, None),
        ("direct", "0.0.0.0", 20002, None),
        ("loopback", "203.0.113.10", 20002, None),
        ("loopback", "127.0.0.1", 20002, "ipv6"),
        ("direct", "fe80::1", 20002, "ipv6"),
        ("direct", "203.0.113.10", 0, "ipv4"),
        ("direct", "203.0.113.10", 70000, "ipv4"),
        ("unknown", "203.0.113.10", 20002, "ipv4"),
    ):
        with pytest.raises(ValueError):
            validate_listen_target(*kwargs)
