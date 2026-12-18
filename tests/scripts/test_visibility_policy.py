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

# ---- merged imports ----
from local_webpage_access.config import example_config_text
from local_webpage_access.config import new_workspace_config_text
from local_webpage_access.errors import GatewayError
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.models import ContainerConfig
from local_webpage_access.models import Kind
from local_webpage_access.models import ResourceProfile
from local_webpage_access.models import Runtime
from local_webpage_access.models import ServingMode
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.visibility_policy import VisibilityBlockedError
from local_webpage_access.visibility_runtime import BUILTIN_RESTRICTION_REASON
from local_webpage_access.visibility_runtime import assert_builtin_preview_allowed
from local_webpage_access.visibility_runtime import assert_workspace_startable
from local_webpage_access.visibility_runtime import gateway_runtime_status
from local_webpage_access.visibility_runtime import resolve_manager_bind
from local_webpage_access.visibility_runtime import resolve_static_bind
import zipfile
from local_webpage_access.errors import PathError
from local_webpage_access.errors import ZipImportError
from local_webpage_access.importer import Importer
from local_webpage_access.models import DesiredState
from local_webpage_access.models import InstanceManifest
from local_webpage_access.models import StaticConfig
from local_webpage_access.models import Status
from local_webpage_access.ports import PortAllocator
from local_webpage_access.visibility_service import VisibilityServiceCode
from local_webpage_access.visibility_service import apply_policy_change
from local_webpage_access.visibility_service import complete_visibility_callback
from local_webpage_access.visibility_service import create_restored_authorization_context
from local_webpage_access.visibility_service import preview_instance_policy
from local_webpage_access.visibility_service import publish_public_visibility
from local_webpage_access.visibility_service import revoke_public_visibility
from local_webpage_access.visibility_service import suspend_public_for_review
from local_webpage_access.visibility_service import verify_workspace_host
from local_webpage_access.visibility_service import visibility_operation_lock
from local_webpage_access.visibility_store import bind_workspace_host
from local_webpage_access.visibility_store import list_operations
from local_webpage_access.visibility_store import reserve_alias_retraction
from local_webpage_access import status as status_mod
from local_webpage_access.cli.status import _echo_source_lines
from local_webpage_access.status import _MANIFEST_ERROR_LOGGED
from local_webpage_access.status import _manifest_error_summary
from local_webpage_access.status import instance_status
from tests.scripts.test_scanner import _seed_static
import os
from typing import Any
from local_webpage_access import access as access_mod
from local_webpage_access import visibility_apply as apply_mod
from local_webpage_access import visibility_routes as routes_mod
from local_webpage_access.visibility_publish import preflight_public_checks
from local_webpage_access.visibility_routes import compile_workspace_routes_from_state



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


# ---- merged from test_visibility_binding.py ----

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


# ---- merged from test_visibility_changes.py ----

def _config(private: list[str] | None = None) -> Config:
    return Config(
        staticGateway="caddy",
        portPool=PortPool(start=21000, end=21050),
        visibility=WorkspaceVisibilityPolicy(
            applicationDefault=ApplicationDefaultPolicy(private=list(private or []))
        ),
    )


def _seed_instance(registry: Registry, iid: str = "demo") -> InstanceManifest:
    manifest = InstanceManifest(
        id=iid,
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=21001),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    registry.upsert_from_manifest(manifest)
    return manifest


def _make_zip(path: Path, files: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return path


class FakeGateway:
    def __init__(self, *, fail: bool = False, verify_ok: bool = True) -> None:
        self.fail = fail
        self.verify_ok = verify_ok
        self.applied: list[dict] = []
        self.verified: list[dict] = []
        self.rolled_back: list[dict] = []
        self._lock = threading.Lock()

    def apply_visibility(self, plan: dict) -> dict:
        with self._lock:
            self.applied.append(plan)
        if self.fail:
            raise RuntimeError("caddy reload failed")
        return {"applied": True, "operation_id": plan["operation_id"]}

    def verify_visibility(self, plan: dict, result: dict) -> dict:
        with self._lock:
            self.verified.append({"plan": plan, "result": result})
        return {"ok": self.verify_ok}

    def rollback_visibility(self, plan: dict) -> dict:
        with self._lock:
            self.rolled_back.append(plan)
        return {"ok": True, "verified": True, "rolledBack": True}


def _enable_outlet(config: Config) -> Config:
    from local_webpage_access.visibility_policy import (
        OutletPolicy,
        WorkspaceVisibilityPolicy,
    )

    visibility = config.visibility or WorkspaceVisibilityPolicy()
    if visibility.outlet.enabled:
        return config
    return config.model_copy(
        update={
            "visibility": visibility.model_copy(
                update={"outlet": OutletPolicy(enabled=True)}
            )
        }
    )


def _publish(registry: Registry, iid: str, *, mode: str, listen_host: str, listen_port: int,
             gateway, config: Config, confirmed: bool = True, private: list[str] | None = None):
    cfg = _enable_outlet(config)
    from local_webpage_access.config import load_config
    from local_webpage_access.config_edit import save_workspace_visibility

    workspace = Workspace(Path(registry.db_path).resolve().parent.parent)
    save_workspace_visibility(workspace, cfg.visibility)
    cfg = load_config(workspace)
    state = get_instance_state(registry, iid)
    target_private = list(state.get("private_scope") or []) if private is None else list(private)
    binding = {
        "address_family": None,
        "listen_host": listen_host,
        "listen_port": listen_port,
    }
    preview = preview_instance_policy(
        registry,
        iid,
        InstanceVisibilityPolicy(private=target_private, public=PublicGrant(mode=mode, protocol="http")),
        config=cfg,
        gateway=gateway,
        public_binding=binding,
    )
    return publish_public_visibility(
        registry,
        iid,
        mode=mode,
        listen_host=listen_host,
        listen_port=listen_port,
        gateway=gateway,
        config=cfg,
        confirmed=confirmed,
        preview_digest=preview["confirmation_digest"],
    )


@pytest.fixture()
def public_instance(registry: Registry, config: Config):
    _seed_instance(registry, "demo")
    ensure_instance_identity(
        registry,
        "demo",
        source_identity=source_identity_for("zip", path="/tmp/demo.zip"),
        default_private=["lan"],
    )
    return registry


# ---- W02.01 preview / confirm / apply ---------------------------------------


def test_preview_apply_idempotent_and_stale_or_missing_confirmation(
    public_instance: Registry, config: Config
) -> None:
    gateway = FakeGateway()
    target = InstanceVisibilityPolicy(private=["lan", "tailscale"])
    preview = preview_instance_policy(
        public_instance, "demo", target, config=config, gateway=gateway
    )
    assert preview["policy_revision"] == 1
    assert preview["added"] == [{"kind": "private", "scope": "tailscale"}]
    assert preview["removed"] == []
    assert preview["requires_confirmation"] is False
    assert preview["blocked"] is False
    digest = preview["confirmation_digest"]

    # 缺少确认摘要中止
    with pytest.raises(VisibilityBlockedError) as exc_info:
        apply_policy_change(public_instance, "demo", target, gateway=gateway, config=config)
    assert exc_info.value.code == VisibilityServiceCode.MISSING_CONFIRMATION

    # 过期摘要 / 错误实例摘要 / 修订冲突中止
    with pytest.raises(VisibilityBlockedError) as exc_info:
        apply_policy_change(
            public_instance,
            "demo",
            target,
            gateway=gateway,
            config=config,
            preview_digest="wrong",
            expected_revision=1,
        )
    assert exc_info.value.code == VisibilityServiceCode.STALE_PREVIEW
    with pytest.raises(VisibilityBlockedError):
        apply_policy_change(
            public_instance,
            "demo",
            target,
            gateway=gateway,
            config=config,
            preview_digest=digest,
            expected_revision=0,
        )
    with pytest.raises(VisibilityConflictError):
        apply_policy_change(
            public_instance,
            "demo",
            target,
            gateway=gateway,
            config=config,
            preview_digest=digest,
            expected_revision=1,
            source_identity="other-source",
        )

    result = apply_policy_change(
        public_instance,
        "demo",
        target,
        gateway=gateway,
        config=config,
        preview_digest=digest,
        expected_revision=1,
        operation_id="op-add",
    )
    assert result["policy_revision"] == 2
    assert result["added"] == [{"kind": "private", "scope": "tailscale"}]
    assert result["verified"] is True
    assert len(gateway.applied) == 1
    state = get_instance_state(public_instance, "demo")
    assert state["private_scope"] == ["lan", "tailscale"]
    grants = list_grants(public_instance, instance_id="demo")
    assert sorted(g["scope"] for g in grants) == ["lan", "tailscale"]

    # 同一操作重试幂等：不重复授权、不重复调用网关
    again = apply_policy_change(
        public_instance,
        "demo",
        target,
        gateway=gateway,
        config=config,
        preview_digest=digest,
        expected_revision=1,
        operation_id="op-add",
    )
    assert again["idempotent"] is True
    assert len(gateway.applied) == 1
    assert get_instance_state(public_instance, "demo")["policy_revision"] == 2
    assert len(list_grants(public_instance, instance_id="demo")) == 2
    # 相同 operation_id 不同请求参数冲突
    with pytest.raises(VisibilityConflictError):
        apply_policy_change(
            public_instance,
            "demo",
            InstanceVisibilityPolicy(private=["lan"]),
            gateway=gateway,
            config=config,
            preview_digest=digest,
            operation_id="op-add",
        )


def test_reduction_requires_explicit_confirmation_and_public_requires_binding(
    public_instance: Registry, config: Config
) -> None:
    set_instance_policy(
        public_instance, "demo", InstanceVisibilityPolicy(private=["lan", "tailscale"])
    )
    gateway = FakeGateway()
    reduced = InstanceVisibilityPolicy(private=["lan"])
    preview = preview_instance_policy(
        public_instance, "demo", reduced, config=config, gateway=gateway
    )
    assert preview["requires_confirmation"] is True
    assert preview["removed"] == [{"kind": "private", "scope": "tailscale"}]
    with pytest.raises(VisibilityBlockedError) as exc_info:
        apply_policy_change(
            public_instance,
            "demo",
            reduced,
            gateway=gateway,
            config=config,
            preview_digest=preview["confirmation_digest"],
        )
    assert exc_info.value.code == VisibilityServiceCode.CONFIRMATION_REQUIRED

    # 公网缺少显式监听元组时被阻止
    no_binding = preview_instance_policy(
        public_instance,
        "demo",
        {"private": ["lan"], "public": {"mode": "loopback"}},
        config=config,
    )
    assert no_binding["blocked"] is True
    assert any("监听" in reason for reason in no_binding["blocked_reasons"])

    # 80/443 与实例池端口被拒绝
    for port in (80, 443, 21000):
        blocked = preview_instance_policy(
            public_instance,
            "demo",
            {"private": ["lan"], "public": {"mode": "loopback"}},
            config=config,
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": port,
            },
        )
        assert blocked["blocked"] is True

    published = _publish(
        public_instance,
        "demo",
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=20030,
        gateway=gateway,
        config=config,
        confirmed=True,
    )
    assert published["public_binding"] == {
        "mode": "loopback",
        "protocol": "http",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": 20030,
    }
    public_grants = [
        g for g in list_grants(public_instance, instance_id="demo") if g["scope"] == "public"
    ]
    assert len(public_grants) == 1
    assert public_grants[0]["public_mode"] == "loopback"
    assert 20030 in reserved_ports(public_instance)

    # 方式切换必须换专用端口（旧端口仍保留），撤回保留记录不消失
    switched = _publish(
        public_instance,
        "demo",
        mode="direct",
        listen_host="203.0.113.10",
        listen_port=20031,
        gateway=gateway,
        config=config,
        confirmed=True,
    )
    assert switched["public_binding"]["mode"] == "direct"
    assert 20030 in reserved_ports(public_instance)
    assert 20031 in reserved_ports(public_instance)
    # 同端口切回 loopback 被旧保留阻止（需先释放旧端口）
    same_port = preview_instance_policy(
        public_instance,
        "demo",
        {"private": ["lan"], "public": {"mode": "loopback"}},
        config=config,
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 20031,
        },
    )
    assert same_port["blocked"] is True

    revoked = revoke_public_visibility(
        public_instance,
        "demo",
        gateway=gateway,
        config=config,
        confirmed=True,
    )
    assert revoked["public_binding"] is None
    assert 20031 in reserved_ports(public_instance)
    assert sorted(g["scope"] for g in list_grants(public_instance, instance_id="demo")) == [
        "lan",
        "tailscale",
    ]


def test_gateway_failure_and_verify_failure_keep_old_policy(
    public_instance: Registry, config: Config
) -> None:
    target = InstanceVisibilityPolicy(private=["lan"], public=PublicGrant(mode="loopback"))
    binding = {
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": 20040,
    }
    preview = preview_instance_policy(
        public_instance, "demo", target, config=config, public_binding=binding
    )
    failing = FakeGateway(fail=True)
    with pytest.raises(VisibilityBlockedError, match="网关应用失败"):
        apply_policy_change(
            public_instance,
            "demo",
            target,
            gateway=failing,
            config=config,
            preview_digest=preview["confirmation_digest"],
            public_binding=binding,
            confirmed=True,
            operation_id="op-fail",
        )
    assert get_instance_state(public_instance, "demo")["public_mode"] is None
    assert [g["scope"] for g in list_grants(public_instance, instance_id="demo")] == ["lan"]
    # 本次失败尝试新写出的端口保留必须清理，不能在回滚后永久占用端口。
    assert 20040 not in reserved_ports(public_instance)
    assert len(failing.rolled_back) == 1
    assert get_operation(public_instance, "op-fail")["status"] == "rolled_back"

    # 失败操作允许用相同 operation_id 重试；核实失败则回退路由并保持旧策略
    verify_fail = FakeGateway(verify_ok=False)
    # 新端口避免与上次失败保留端口冲突
    binding2 = {**binding, "listen_port": 20041}
    preview2 = preview_instance_policy(
        public_instance, "demo", target, config=config, public_binding=binding2
    )
    with pytest.raises(VisibilityBlockedError, match="核实失败"):
        apply_policy_change(
            public_instance,
            "demo",
            target,
            gateway=verify_fail,
            config=config,
            preview_digest=preview2["confirmation_digest"],
            public_binding=binding2,
            confirmed=True,
            operation_id="op-verify",
        )
    assert get_instance_state(public_instance, "demo")["public_mode"] is None
    assert get_operation(public_instance, "op-verify")["status"] == "rolled_back"
    assert len(verify_fail.rolled_back) == 1


# ---- W02.02 imports ---------------------------------------------------------


def test_import_sources_initial_private_default_ignores_package_public_claims(
    workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    config = _config(["lan"])
    importer = Importer(workspace, config, registry)
    zip_path = _make_zip(
        tmp_path / "claimed.zip",
        {
            "index.html": "<html><body>claimed</body></html>",
            "local-web.json": json.dumps(
                {"visibility": {"public": {"mode": "direct"}}, "public": True}
            ),
        },
    )
    result = importer.import_zip(zip_path)
    assert result.visibility is not None
    state = get_instance_state(registry, result.instance_id)
    assert state["private_scope"] == ["lan"]
    assert state["public_mode"] is None
    assert [g["scope"] for g in list_grants(registry, instance_id=result.instance_id)] == ["lan"]
    assert any("忽略包内声明" in warning for warning in result.visibility_warnings)
    # 包内 public 声明不能覆盖已有实例
    events = registry.list_events(result.instance_id)
    assert any("ignored" not in e["message"] and "忽略包内声明" in e["message"] for e in events)

    # 更改工作区默认不追溯旧实例；新实例取新默认
    config2 = _config(["tailscale"])
    importer2 = Importer(workspace, config2, registry)
    zip2 = _make_zip(tmp_path / "second.zip", {"index.html": "<html><body>second</body></html>"})
    second = importer2.import_zip(zip2, visibility="local")
    assert get_instance_state(registry, second.instance_id)["private_scope"] == []
    zip3 = _make_zip(tmp_path / "third.zip", {"index.html": "<html><body>third</body></html>"})
    third = importer2.import_zip(zip3)
    assert get_instance_state(registry, third.instance_id)["private_scope"] == ["tailscale"]
    assert get_instance_state(registry, result.instance_id)["private_scope"] == ["lan"]

    # 显式 public 导入被拒绝，且不产生实例目录
    bad_zip = _make_zip(tmp_path / "public.zip", {"index.html": "<h1>x</h1>"})
    with pytest.raises(VisibilityPolicyError):
        importer.import_zip(
            bad_zip,
            visibility={"private": [], "public": {"mode": "loopback"}},
        )
    assert not workspace.app_dir("public").exists()

    # 文件夹源：显式私有 + 忽略包内声明
    source_dir = tmp_path / "folder-src"
    source_dir.mkdir()
    (source_dir / "index.html").write_text("<h1>folder</h1>", encoding="utf-8")
    (source_dir / "lwa.json").write_text(json.dumps({"visibility": "public"}), encoding="utf-8")
    folder_result = importer.import_from_dir(source_dir, visibility="tailscale")
    folder_state = get_instance_state(registry, folder_result.instance_id)
    assert folder_state["private_scope"] == ["tailscale"]
    assert folder_state["source_identity"] == source_identity_for(
        "folder", path=str(source_dir.resolve())
    )
    assert any("忽略包内声明" in w for w in folder_result.visibility_warnings)

    # Git 源（本地 bare remote 注入）：显式私有，不自动公开
    from tests.scripts.test_git_source import GitEnv

    env = GitEnv(tmp_path / "git")
    git_result = importer.import_from_git(
        "https://github.com/acme/workbench",
        clone_url=str(env.remote),
        visibility="lan",
    )
    git_state = get_instance_state(registry, git_result.instance_id)
    assert git_state["private_scope"] == ["lan"]
    assert git_state["public_mode"] is None
    assert git_state["source_identity"] == source_identity_for(
        "git", repo="https://github.com/acme/workbench", subdir=None
    )


def test_daemon_inbox_uses_workspace_default_and_conflict_cannot_override(
    workspace: Workspace, registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import daemon as daemon_mod

    config = _config(["tailscale"])
    workspace.config_path.write_text(
        new_workspace_config_text(static_gateway="builtin").replace(
            "  applicationDefault:\n    private: []",
            "  applicationDefault:\n    private:\n      - tailscale",
        ),
        encoding="utf-8",
    )
    inbox = workspace.inbox
    first = _make_zip(
        inbox / "claimed.zip",
        {"readme.txt": "unknown", "package.json": json.dumps({"lwa": {"visibility": "public"}})},
    )
    summary = daemon_mod.process_zip(workspace, config, registry, first)
    assert summary["action"] == "pending"
    iid = summary["instance_id"]
    state = get_instance_state(registry, iid)
    assert state["private_scope"] == ["tailscale"]
    assert state["public_mode"] is None
    events = registry.list_events(iid)
    assert any("忽略包内声明" in e["message"] for e in events)

    # 同名冲突包不能改名覆盖或改写已有实例公开状态
    second = _make_zip(
        inbox / "claimed2.zip",
        {"readme.txt": "unknown2", "package.json": json.dumps({"visibility": "public"})},
    )
    # 直接调用 importer 冲突路径（daemon 根据 zip 文件名生成 slug，这里显式复现同名）
    importer = Importer(workspace, config, registry)
    with pytest.raises(ZipImportError):
        importer.import_zip(second, name="claimed", on_conflict="error")
    assert get_instance_state(registry, "claimed")["public_mode"] is None


# ---- W02.03 updates and source changes --------------------------------------


def test_public_instance_source_change_requires_two_confirmations_and_update_preserves_auth(
    workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    config = _config(["lan"])
    importer = Importer(workspace, config, registry)
    zip_path = _make_zip(tmp_path / "site.zip", {"index.html": "<h1>v1</h1>"})
    result = importer.import_zip(zip_path)
    iid = result.instance_id
    identity = get_instance_state(registry, iid)["identity"]
    set_instance_policy(
        registry,
        iid,
        InstanceVisibilityPolicy(private=["lan"], public=PublicGrant(mode="loopback")),
        expected_revision=1,
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 20050,
        },
    )
    # 常规 zip 更新（同一来源路径）不改授权；坏包失败也不改变授权
    new_zip = _make_zip(zip_path, {"index.html": "<h1>v2</h1>"})
    regular = importer.update_zip(new_zip, iid, restart=False)
    assert regular.visibility_public is True
    assert get_instance_state(registry, iid)["public_mode"] == "loopback"
    bad_zip = tmp_path / "broken.zip"
    bad_zip.write_text("not a zip", encoding="utf-8")
    with pytest.raises(ZipImportError):
        importer.update_zip(bad_zip, iid, restart=False)
    assert get_instance_state(registry, iid)["public_mode"] == "loopback"
    public0 = [g for g in list_grants(registry, instance_id=iid) if g["scope"] == "public"]
    assert len(public0) == 1 and public0[0]["listen_port"] == 20050

    folder = tmp_path / "folder-v2"
    folder.mkdir()
    (folder / "index.html").write_text("<h1>v3</h1>", encoding="utf-8")

    with pytest.raises(ZipImportError) as exc_info:
        importer.update_from_dir(iid, source_dir=folder, restart=False)
    assert exc_info.value.code == VisibilityServiceCode.SOURCE_CHANGE_CONFIRM
    with pytest.raises(ZipImportError) as exc_info:
        importer.update_from_dir(
            iid,
            source_dir=folder,
            restart=False,
            allow_source_dir_change=True,
        )
    assert exc_info.value.code == VisibilityServiceCode.CONTINUE_PUBLIC_CONFIRM
    assert get_instance_state(registry, iid)["identity"] == identity

    updated = importer.update_from_dir(
        iid,
        source_dir=folder,
        restart=False,
        allow_source_dir_change=True,
        confirm_continue_public=True,
    )
    assert updated.visibility_public is True
    state = get_instance_state(registry, iid)
    assert state["identity"] == identity
    assert state["public_mode"] == "loopback"
    assert state["source_identity"] == source_identity_for("folder", path=str(folder.resolve()))
    public = [g for g in list_grants(registry, instance_id=iid) if g["scope"] == "public"]
    assert len(public) == 1 and public[0]["listen_port"] == 20050


# ---- W02.04 retraction-first reservations -----------------------------------


def test_delete_retraction_reserves_public_port_and_alias_and_blocks_reuse(
    workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    config = _config(["lan"])
    importer = Importer(workspace, config, registry)
    zip_path = _make_zip(tmp_path / "site.zip", {"index.html": "<h1>v1</h1>"})
    result = importer.import_zip(zip_path)
    iid = result.instance_id
    set_instance_policy(
        registry,
        iid,
        InstanceVisibilityPolicy(private=["lan"], public=PublicGrant(mode="loopback")),
        expected_revision=1,
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 20060,
        },
    )
    manifest = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert manifest.static is not None
    manifest.static.routeMode = "name"
    manifest.static.routeHost = "demo-alias"
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)

    registry.delete_instance(iid)
    assert get_instance_state(registry, iid)["state"] == "deleted"
    assert 20060 in reserved_ports(registry)
    assert reserved_aliases(registry) == {"demo-alias": iid}
    ops = list_operations(registry, instance_id=iid)
    assert any(
        op["kind"] == "visibility.retract_on_delete" and op["status"] == "pending" for op in ops
    )
    # 删除后端口与别名占用检查仍识别保留记录
    other_zip = _make_zip(tmp_path / "other.zip", {"index.html": "<h1>other</h1>"})
    with pytest.raises(PathError, match="已被其他实例占用"):
        importer.import_zip(other_zip, path_alias="demo-alias")

    # 端口分配器跳过保留端口
    ensure_instance_identity(registry, "legacy", default_private=[])
    reserve_resource(
        registry,
        port=21000,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id="legacy",
        reason="retracted test",
    )
    _seed_instance(registry, "fresh")
    allocator = PortAllocator(config, registry)
    assert allocator.allocate("fresh", probe_host=False) == 21001

    # 释放保留别名需明确确认且核实清理
    with pytest.raises(VisibilityBlockedError):
        release_reservation(
            registry,
            port=0,
            alias="demo-alias",
            verified_clear=False,
            confirmed_by="maintainer",
            release_reason="cleanup",
            release_evidence={"active_connections": 0, "backend_clear": True, "external_mapping": "confirmed_removed"},
        )
    released = release_reservation(
        registry,
        port=0,
        alias="demo-alias",
        verified_clear=True,
        confirmed_by="maintainer",
        release_reason="external mapping removed",
        release_evidence={"active_connections": 0, "backend_clear": True, "external_mapping": "confirmed_removed"},
    )
    assert released["state"] == "released"
    assert reserved_aliases(registry) == {}
    # 公共端口保留跨工作区主机账本生效
    other_ws = Workspace(tmp_path / "other-ws")
    other_ws.ensure_workspace_dirs()
    other_reg = Registry(tmp_path / "other-ws" / "registry" / "local-web.db")
    other_reg.open()
    try:
        ensure_instance_identity(
            other_reg, "x", workspace_id=other_reg.get_or_create_workspace_id()
        )
        with pytest.raises(VisibilityConflictError):
            reserve_resource(
                other_reg,
                port=20060,
                address_family="ipv4",
                listen_host="127.0.0.1",
                instance_id="x",
                reason="reuse",
            )
    finally:
        other_reg.close()


def test_alias_retraction_supports_multiple_aliases_and_change_hook(
    registry: Registry, workspace: Workspace, config: Config
) -> None:
    _seed_instance(registry, "demo")
    ensure_instance_identity(registry, "demo", default_private=[])
    first = reserve_alias_retraction(registry, "demo", "old-a", reason="alias change")
    second = reserve_alias_retraction(registry, "demo", "old-b", reason="alias change")
    assert first is not None and second is not None
    assert reserved_aliases(registry) == {"old-a": "demo", "old-b": "demo"}
    # 非新模型/无身份实例保持旧行为
    assert reserve_alias_retraction(registry, "missing", "old-a") is None


# ---- W02.05 restore / rollback ----------------------------------------------


def test_restore_clone_and_host_change_never_revive_public_grants(
    public_instance: Registry, config: Config
) -> None:
    gateway = FakeGateway()
    published = _publish(
        public_instance,
        "demo",
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=20070,
        gateway=gateway,
        config=config,
        confirmed=True,
    )
    old_identity = published["instance_identity"]
    snapshot = {"public": {"mode": "loopback"}, "private": ["lan"]}
    restored = create_restored_authorization_context(
        public_instance,
        "demo",
        snapshot=snapshot,
        default_private=["lan"],
        source_identity="new-source",
        host_identity="host-b",
        stored_host_identity="host-a",
    )
    assert restored["instance_identity"] != old_identity
    assert restored["ignored_public"] is True
    assert restored["review_required"] is True
    state = get_instance_state(public_instance, "demo")
    assert state["public_mode"] is None
    assert state["private_scope"] == ["lan"]
    assert [g["scope"] for g in list_grants(public_instance, instance_id="demo")] == ["lan"]
    op = get_operation(public_instance, restored["operation_id"])
    assert op["status"] == "pending" and op["stage"] == "awaiting_review"

    # 主机身份变化时暂停已有公网入口并保留端口
    _seed_instance(public_instance, "second")
    ensure_instance_identity(
        public_instance, "second", source_identity="s2", default_private=["lan"]
    )
    _publish(
        public_instance,
        "second",
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=20071,
        gateway=gateway,
        config=config,
        confirmed=True,
    )
    bind_workspace_host(public_instance, "host-a")
    assert verify_workspace_host(public_instance, host_identity="host-a")["restored"] is False
    check = verify_workspace_host(public_instance, host_identity="host-b")
    assert check["restored"] is True
    assert any(item["instance_id"] == "second" for item in check["suspended"])
    state2 = get_instance_state(public_instance, "second")
    assert state2["public_mode"] is None
    assert 20071 in reserved_ports(public_instance)

    # 直接暂停公开入口也保留端口并记录复核
    _seed_instance(public_instance, "third")
    ensure_instance_identity(public_instance, "third", default_private=[])
    set_instance_policy(
        public_instance,
        "third",
        InstanceVisibilityPolicy(private=[], public=PublicGrant(mode="loopback")),
        expected_revision=1,
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 20072,
        },
    )
    suspended = suspend_public_for_review(public_instance, "third", reason="manual review")
    assert suspended["suspended"] is True
    assert 20072 in reserved_ports(public_instance)
    assert get_instance_state(public_instance, "third")["public_mode"] is None


# ---- W02.06 concurrency / locks / callbacks ---------------------------------


def test_concurrent_changes_one_winner_and_stale_async_callback_rejected(
    public_instance: Registry, config: Config
) -> None:
    gateway = FakeGateway()
    target_a = InstanceVisibilityPolicy(private=["lan"])
    target_b = InstanceVisibilityPolicy(private=["tailscale"])
    preview_a = preview_instance_policy(public_instance, "demo", target_a, config=config)
    preview_b = preview_instance_policy(public_instance, "demo", target_b, config=config)
    results: list[dict] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def run(target, digest):
        try:
            barrier.wait(timeout=5)
            results.append(
                apply_policy_change(
                    public_instance,
                    "demo",
                    target,
                    gateway=gateway,
                    config=config,
                    preview_digest=digest,
                    expected_revision=1,
                )
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(target_a, preview_a["confirmation_digest"])),
        threading.Thread(target=run, args=(target_b, preview_b["confirmation_digest"])),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert len(results) == 1
    assert len(errors) == 1
    final_scope = get_instance_state(public_instance, "demo")["private_scope"]
    assert final_scope in (["lan"], ["tailscale"])
    assert len(list_grants(public_instance, instance_id="demo")) == 1

    # 异步回调对比修订与路由版本，旧回调不能覆盖新撤回
    state = get_instance_state(public_instance, "demo")
    create_operation(
        public_instance,
        operation_id="async-op",
        kind="visibility.publish",
        payload={"instance": "demo"},
        instance_id="demo",
        instance_identity=state["identity"],
    )
    with pytest.raises(VisibilityConflictError):
        complete_visibility_callback(
            public_instance,
            "async-op",
            expected_revision=state["policy_revision"] - 1,
            expected_route_version=state["route_version"],
            verified=True,
        )
    assert get_operation(public_instance, "async-op")["status"] == "rejected"
    create_operation(
        public_instance,
        operation_id="async-op-2",
        kind="visibility.publish",
        payload={"instance": "demo"},
        instance_id="demo",
        instance_identity=state["identity"],
    )
    done = complete_visibility_callback(
        public_instance,
        "async-op-2",
        expected_revision=state["policy_revision"],
        expected_route_version=state["route_version"],
        verified=True,
        result={"route": "verified"},
    )
    assert done["status"] == "succeeded"

    # 工作区可见范围操作锁互斥
    events: list[str] = []
    start_barrier = threading.Barrier(2)

    def hold(name: str) -> None:
        start_barrier.wait(timeout=5)
        with visibility_operation_lock(_WorkspaceShim(public_instance.db_path.parent.parent)):
            events.append(f"enter-{name}")
            import time

            time.sleep(0.05)
            events.append(f"exit-{name}")

    t1 = threading.Thread(target=hold, args=("a",))
    t2 = threading.Thread(target=hold, args=("b",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    # 不会重叠：第二个 enter 必须紧跟在第一个 exit 之后
    assert events[0].startswith("enter-")
    assert events[1].startswith("exit-")
    assert events[2].startswith("enter-")


def test_visibility_operation_lock_reentrant_after_workspace_rename(tmp_path: Path) -> None:
    old = Workspace(tmp_path / "old-ws")
    old.ensure_workspace_dirs()
    new = Workspace(tmp_path / "new-ws")
    with visibility_operation_lock(old):
        old.root.rename(new.root)
        with visibility_operation_lock(new, timeout=0.2):
            assert (new.run / "visibility-operation.lock").is_file()


class _WorkspaceShim:
    def __init__(self, run: Path) -> None:
        self.run = run


def test_two_workspaces_competing_for_same_public_port(tmp_path: Path) -> None:
    root_a = tmp_path / "ws-a"
    root_b = tmp_path / "ws-b"
    ws_a = Workspace(root_a)
    ws_a.ensure_workspace_dirs()
    ws_b = Workspace(root_b)
    ws_b.ensure_workspace_dirs()
    reg_a = Registry(root_a / "registry" / "local-web.db")
    reg_b = Registry(root_b / "registry" / "local-web.db")
    reg_a.open()
    reg_b.open()
    try:
        _seed_instance(reg_a, "a")
        _seed_instance(reg_b, "b")
        ensure_instance_identity(reg_a, "a", default_private=[])
        ensure_instance_identity(reg_b, "b", default_private=[])
        cfg = _config()
        _publish(
            reg_a,
            "a",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=20080,
            gateway=FakeGateway(),
            config=cfg,
            confirmed=True,
        )
        preview = preview_instance_policy(
            reg_b,
            "b",
            {"private": [], "public": {"mode": "loopback"}},
            config=cfg,
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 20080,
            },
        )
        assert preview["blocked"] is True
        assert any("保留" in reason for reason in preview["blocked_reasons"])
    finally:
        reg_a.close()
        reg_b.close()


@pytest.mark.parametrize("port", [True, 42000.7, 42000.0, "42000"])
def test_strict_public_port_before_coercion(public_instance, port):
    from local_webpage_access.visibility_policy import PublicGrant
    from local_webpage_access.visibility_store import set_instance_policy

    binding = {"listen_host": "127.0.0.1", "listen_port": port}
    target = {"public": {"mode": "loopback"}}
    preview = preview_instance_policy(public_instance, "demo", target,
                                      config=_config(), public_binding=binding)
    assert preview["blocked"] and preview["public_binding"] is None
    with pytest.raises(ValueError):
        PublicGrant(mode="loopback", addressFamily="ipv4", listenHost="127.0.0.1", listenPort=port)
    with pytest.raises(ValueError, match="整数"):
        set_instance_policy(public_instance, "demo", target, public_binding=binding)


@pytest.mark.parametrize("verdict", [None, {}, {"ok": "false"}, {"verified": False, "ok": True}])
def test_uncertain_verdict_never_commits_or_releases_port(public_instance, config, verdict):
    class UncertainGateway(FakeGateway):
        def verify_visibility(self, plan, result):
            return verdict

        def rollback_visibility(self, plan):
            return {"rolledBack": True, "ok": True, "verified": False}

    target = {"private": ["lan"], "public": {"mode": "loopback"}}
    binding = {"listen_host": "127.0.0.1", "listen_port": 42017}
    preview = preview_instance_policy(
        public_instance, "demo", target, config=config, public_binding=binding
    )
    with pytest.raises(VisibilityBlockedError, match="回滚结果未知"):
        apply_policy_change(
            public_instance, "demo", target, gateway=UncertainGateway(), config=config,
            public_binding=binding, confirmed=True, preview_digest=preview["confirmation_digest"],
        )
    assert get_instance_state(public_instance, "demo")["public_mode"] is None
    assert 42017 in reserved_ports(public_instance)


# ---- merged from test_manifest_visibility_s1_07.py ----

def test_corrupt_manifest_is_reported_not_defaulted_to_zip(workspace, registry, config) -> None:
    _seed_static(workspace, registry, "demo", host_port=21100)
    workspace.app_manifest_path("demo").write_text("{not json", encoding="utf-8")

    st = instance_status(workspace, config, registry, "demo")

    assert st.manifest_error
    assert st.source_kind is None
    payload = st.to_dict()
    assert payload["manifestError"] == st.manifest_error
    assert payload["sourceKind"] is None


def test_healthy_manifest_has_no_manifest_error(workspace, registry, config) -> None:
    _seed_static(workspace, registry, "demo", host_port=21100)

    st = instance_status(workspace, config, registry, "demo")

    assert st.manifest_error is None
    assert st.to_dict()["manifestError"] is None


def test_cli_shows_manifest_read_failure_instead_of_zip(capsys) -> None:
    class _Status:
        port_mapping_label = None
        source_kind = None
        manifest_error = "JSONDecodeError: Expecting value"

    _echo_source_lines(_Status())

    out = capsys.readouterr().out
    assert "manifest 读取失败" in out
    assert "zip" not in out


def test_manifest_error_warning_is_rate_limited(monkeypatch) -> None:
    _MANIFEST_ERROR_LOGGED.clear()
    warnings: list[tuple] = []
    monkeypatch.setattr(status_mod.log, "warning", lambda *a, **k: warnings.append(a))

    exc = ValueError("bad manifest")
    first = _manifest_error_summary("rate-limited", exc)
    second = _manifest_error_summary("rate-limited", exc)

    assert first == second == "ValueError: bad manifest"
    assert len(warnings) == 1
    _MANIFEST_ERROR_LOGGED.clear()


# ---- merged from test_visibility_round9_bugfixes.py ----

def _workspace(tmp_path: Path, name: str = "ws") -> tuple[Workspace, Registry]:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


def _seed(reg: Registry, ws: Workspace, iid: str = "demo", *, private: list[str] | None = None) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid.title(),
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=21001),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=list(private) if private is not None else ["lan"])


def _candidate() -> dict[str, Any]:
    return {
        "interface": "eth0",
        "address": "192.168.1.10",
        "prefixlen": 24,
        "network": "192.168.1.10/24",
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }


def _dual_stack_snapshot() -> dict[str, Any]:
    return {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "ipv6": "fd7a:115c:a1e0::8",
        "interfaceChecks": {
            "ipv4": {
                "address": "100.64.0.8",
                "owned": True,
                "interface": "tailscale0",
            },
            "ipv6": {
                "address": "fd7a:115c:a1e0::8",
                "owned": True,
                "interface": "tailscale0",
            },
        },
    }


def test_w06_b05_dual_stack_repeated_compile_is_idempotent_and_reuses_legacy_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        routes_mod, "is_port_in_use", lambda *_a, **_k: False
    )
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["tailscale"])
        identity = str((get_instance_state(reg, "demo") or {})["identity"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=19100, end=19110),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        # 兼容旧版 instance:scope key：同一地址族应复用旧端口并收敛到新 key。
        legacy = {
            "demo:tailscale": {
                "port": 19102,
                "instance_id": "demo",
                "instance_identity": identity,
                "scope": "tailscale",
                "listen_host": "100.64.0.8",
            }
        }
        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                ("visibility_private_gateway_ports", json.dumps(legacy)),
            )
        snapshot = _dual_stack_snapshot()
        first: list[tuple[str, int]] = []
        expected: list[tuple[str, int]] | None = None
        reservation_counts: list[int] = []
        for round_index in range(12):
            if round_index:
                reg.close()
                reg = Registry(ws.db_path)
                reg.open()
            plan = compile_workspace_routes_from_state(
                ws, cfg, reg, tailscale_snapshot=snapshot
            )
            routes = sorted(
                (r.address_family, int(r.listen_port))
                for r in plan.by_scope("private")
                if r.instance_id == "demo" and r.access_mode == "tailscale"
            )
            assert len(routes) == 2, routes
            assert len({port for _family, port in routes}) == 2
            if round_index == 0:
                first = routes
                by_family = dict(routes)
                assert by_family["ipv4"] == 19102, "旧版映射的 IPv4 端口应被复用"
                mapping = routes_mod._load_private_gateway_ports(reg)
                assert "demo:tailscale" not in mapping
                assert mapping["demo:tailscale:ipv4"]["port"] == 19102
                assert "demo:tailscale:ipv6" in mapping
                expected = routes
            assert routes == expected, f"第 {round_index + 1} 次编译端口漂移：{routes}"
            reserved = reg._fetchall(
                "SELECT * FROM visibility_reservations WHERE state = 'reserved' "
                "AND purpose = 'private_dedicated'"
            )
            reservation_counts.append(len(reserved))
        assert first == expected
        assert set(reservation_counts) == {2}, reservation_counts
    finally:
        reg.close()


@pytest.mark.parametrize("perm", [0o400, 0o444])
@pytest.mark.parametrize("nested", [False, True])
def test_w07_b10_unreadable_directory_metadata_reports_incomplete_not_pass(
    tmp_path: Path, perm: int, nested: bool
) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 用户不受目录权限限制")
    ws, reg = _workspace(tmp_path / f"{perm}-{nested}")
    public_dir = ws.app_public("demo")
    target_dir = public_dir / "nested" if nested else public_dir
    try:
        _seed(reg, ws, "demo", private=["lan"])
        ws.app_current("demo").mkdir(parents=True, exist_ok=True)
        public_dir.mkdir(parents=True, exist_ok=True)
        target_dir.mkdir(parents=True, exist_ok=True)
        target_dir.joinpath(".env").write_text("SECRET=1\n", encoding="utf-8")
        normal = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert normal["sensitive_files"]["status"] == "fail"

        target_dir.chmod(perm)
        try:
            checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
            assert checks["sensitive_files"]["status"] == "unknown", checks
            assert "扫描不完整" in checks["sensitive_files"]["message"]
        finally:
            target_dir.chmod(0o755)
    finally:
        for directory in (target_dir, public_dir):
            if directory.exists():
                directory.chmod(0o755)
        reg.close()


def test_p2_sync_visibility_model_routes_keeps_instance_lan_override_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan"], lanNetworks=["192.168.1.0/24"]
            ),
        )
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22600, end=22620),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["10.9.0.0/24"],
                applicationDefault={"private": []},
            ),
        )
        evidence = [_candidate()]
        # 工作区级 10.9.0.0/24 与本机网卡不匹配，但实例级覆盖 192.168.1.0/24 匹配。
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: evidence)
        monkeypatch.setattr(
            "local_webpage_access.tailscale_network.cached_tls_snapshot",
            lambda: {"available": False, "state": "Stopped", "reason": "offline"},
        )
        monkeypatch.setattr("local_webpage_access.config.load_config", lambda _ws: cfg)
        monkeypatch.setattr(
            routes_mod, "is_port_in_use", lambda *_a, **_k: False
        )

        class _Static:
            def __init__(self, workspace: Any, config: Any) -> None:
                self.ws = workspace
                self.config = config

            def detect_backend(self) -> str:
                return "caddy"

            def _admin_alive(self) -> bool:
                return True

        monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _Static)
        captured: list[Any] = []
        monkeypatch.setattr(
            apply_mod,
            "apply_route_plan",
            lambda _gateway, plan: captured.append(plan)
            or {"ok": True, "status": "verified"},
        )
        reloaded, error = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert error is None
        assert reloaded is True
        assert captured, "应生成并应用包含合法实例 LAN 覆盖的路由清单"
        lan_routes = [
            route
            for route in captured[0].routes
            if route.scope == "private"
            and route.instance_id == "demo"
            and route.access_mode == "lan"
        ]
        assert lan_routes, captured[0].warnings
        assert lan_routes[0].allowed_sources == ("192.168.1.0/24",)
    finally:
        reg.close()
