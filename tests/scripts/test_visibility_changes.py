"""W02 可见范围变更、导入生命周期与资源保留测试。"""

from __future__ import annotations

import json
import threading
import zipfile
from pathlib import Path

import pytest

from local_webpage_access.config import Config, PortPool, new_workspace_config_text
from local_webpage_access.errors import PathError, ZipImportError
from local_webpage_access.importer import Importer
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
from local_webpage_access.ports import PortAllocator
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_policy import (
    ApplicationDefaultPolicy,
    InstanceVisibilityPolicy,
    PublicGrant,
    VisibilityBlockedError,
    VisibilityConflictError,
    VisibilityPolicyError,
    WorkspaceVisibilityPolicy,
)
from local_webpage_access.visibility_service import (
    VisibilityServiceCode,
    apply_policy_change,
    complete_visibility_callback,
    create_restored_authorization_context,
    preview_instance_policy,
    publish_public_visibility,
    revoke_public_visibility,
    suspend_public_for_review,
    verify_workspace_host,
    visibility_operation_lock,
)
from local_webpage_access.visibility_store import (
    bind_workspace_host,
    create_operation,
    ensure_instance_identity,
    get_instance_state,
    get_operation,
    list_grants,
    list_operations,
    release_reservation,
    reserve_alias_retraction,
    reserve_resource,
    reserved_aliases,
    reserved_ports,
    set_instance_policy,
    source_identity_for,
)


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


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
