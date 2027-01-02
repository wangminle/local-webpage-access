"""Agent 查询与能力映射测试（AGC-W07，M1）。

验收场景（设计 §9.2 W07）：
1. 能力缓存命中：不调用昂贵全量探测，observedAt 取缓存 checkedAt；
2. 无缓存：runtime 为 unknown，仍不触发全量探测；
3. list 分页：cursor 不透明、limit 生效、nextCursor 在末页为空；
4. 访问 URL：带 observedAt，clientReachability 默认 unknown，不发探活请求。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES, Principal
from local_webpage_access.agent.contracts import (
    AGENT_CONTRACT_VERSION,
    GetAccessUrlsInput,
    ListInstancesInput,
)
from local_webpage_access.capability import CapabilityReport, write_capability_cache
from local_webpage_access.config import Config
from local_webpage_access.models import NetworkConfig, Status
from local_webpage_access.paths import Workspace
from tests.scripts._helpers import make_static_manifest


def _principal() -> Principal:
    return Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES)


def _service(workspace: Workspace, registry, *, config: Config | None = None):
    from local_webpage_access.agent.service import AgentService

    return AgentService(workspace, config or Config(), registry, _principal())


def _seed_instance(workspace: Workspace, registry, instance_id: str, **overrides) -> None:
    workspace.app_dir(instance_id).mkdir(parents=True, exist_ok=True)
    defaults = dict(
        status=Status.STOPPED,
        network=NetworkConfig(
            hostPort=21001,
            lanUrl="http://192.168.1.8:21001/",
            healthUrl="http://127.0.0.1:21001/",
        ),
    )
    defaults.update(overrides)
    manifest = make_static_manifest(instance_id, **defaults)
    manifest.save(workspace.app_manifest_path(instance_id))
    registry.upsert_from_manifest(manifest)


# ---- 1. 能力缓存 / 未知态，禁止全量探测 ----------------------------------------


def test_get_capabilities_uses_cache_without_probe(
    workspace: Workspace, registry, monkeypatch
) -> None:
    from local_webpage_access import capability as capability_mod

    def _boom(*_a, **_k):
        raise AssertionError("不得调用 collect_capability_report")

    monkeypatch.setattr(capability_mod, "collect_capability_report", _boom)

    checked = "2026-09-15T11:00:00Z"
    write_capability_cache(
        workspace.root,
        "manager",
        CapabilityReport(overall="ready", docker_engine="ready", checked_at=checked),
    )
    result = _service(workspace, registry).get_capabilities()
    assert result.workspaceId
    assert result.contractVersion == AGENT_CONTRACT_VERSION
    assert result.inputTypes == ["server_directory", "git"]
    assert "artifact" not in result.inputTypes
    assert result.runtime.get("overall") == "ready"
    assert result.observedAt == checked


def test_get_capabilities_unknown_without_cache_does_not_probe(
    workspace: Workspace, registry, monkeypatch
) -> None:
    from local_webpage_access import capability as capability_mod

    monkeypatch.setattr(
        capability_mod,
        "collect_capability_report",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不得全量探测")),
    )
    result = _service(workspace, registry).get_capabilities()
    assert result.runtime.get("overall") == "unknown"
    assert result.observedAt


# ---- 2. 分页 -------------------------------------------------------------------


def test_list_instances_pagination(workspace: Workspace, registry) -> None:
    for iid in ("alpha", "bravo", "charlie"):
        _seed_instance(workspace, registry, iid)
    svc = _service(workspace, registry)
    page1 = svc.list_instances(ListInstancesInput(limit=2))
    assert [item.instanceId for item in page1.instances] == ["alpha", "bravo"]
    assert all(item.revision == 1 for item in page1.instances)
    assert page1.nextCursor
    page2 = svc.list_instances(ListInstancesInput(cursor=page1.nextCursor, limit=2))
    assert [item.instanceId for item in page2.instances] == ["charlie"]
    assert page2.nextCursor is None


def test_get_instance_includes_revision_and_missing_is_needs_input(
    workspace: Workspace, registry
) -> None:
    from local_webpage_access.agent.service import AgentServiceError

    _seed_instance(workspace, registry, "demo")
    svc = _service(workspace, registry)
    detail = svc.get_instance("demo")
    assert detail.instanceId == "demo"
    assert detail.revision == 1
    assert detail.desiredState == "stopped"
    with pytest.raises(AgentServiceError) as exc:
        svc.get_instance("missing")
    assert exc.value.code == "needs_input"


def test_get_access_urls_orders_https_first_and_hides_unshared_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 端口号更小时仍须 HTTPS 在前；未授权分享的 HTTP 路由不返回。"""
    import local_webpage_access.visibility_store as store
    from local_webpage_access.visibility_apply import _write_state, record_restart_sync
    from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
    from local_webpage_access.visibility_routes import compile_workspace_routes_from_state
    from tests.scripts.test_visibility_http_share_p04_p05 import _alias_ws

    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch)
    try:
        cfg = cfg.model_copy(update={"staticGatewayPort": 80})
        store.set_instance_policy(
            reg, "demo", InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"])
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        record_restart_sync(ws, plan)
        _write_state(ws, {"status": "verified", "applied_digest": plan.digest()})
        service = _service(ws, reg, config=cfg)

        def lan_protocols() -> list[str]:
            result = service.get_access_urls(GetAccessUrlsInput(instanceId="demo"))
            return [e.protocol for e in result.urls if e.audience == "lan"]

        assert lan_protocols() == ["https", "http"]
        detail = service.get_instance("demo")
        assert detail.visibility["authorized"]["httpShareScopes"] == ["lan"]
        assert detail.visibility["httpShare"]["authorizedScopes"] == ["lan"]

        # 清单滞后于分享撤销（修订号仍匹配）时，明文入口不得再当作可用地址。
        real_state = store.get_instance_state

        def revoked(registry, instance_id):
            state = dict(real_state(registry, instance_id))
            state["http_share_scopes"] = []
            return state

        monkeypatch.setattr(store, "get_instance_state", revoked)
        assert lan_protocols() == ["https"]
    finally:
        reg.close()


# ---- 3. 访问 URL 观测时间，不探活 ----------------------------------------------


def test_get_access_urls_observed_at_without_live_probe(
    workspace: Workspace, registry, monkeypatch
) -> None:
    import urllib.request

    def _boom(*_a, **_k):
        raise AssertionError("get_access_urls 不得发 HTTP 探活")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    _seed_instance(workspace, registry, "demo")
    result = _service(workspace, registry).get_access_urls(GetAccessUrlsInput(instanceId="demo"))
    assert result.instanceId == "demo"
    audiences = {entry.audience for entry in result.urls}
    assert audiences == {"localhost", "lan"}
    for entry in result.urls:
        assert entry.observedAt
        assert entry.clientReachability == "unknown"
        assert entry.serverProbe in (None, "unknown")
    lan = next(e for e in result.urls if e.audience == "lan")
    assert lan.url == "http://192.168.1.8:21001/"
    local = next(e for e in result.urls if e.audience == "localhost")
    assert "127.0.0.1:21001" in local.url


# ---- W03/H2 Agent 快照受限复制、失败零残留与应用期复核 ------------------------


def _h2_config(allowed: Path) -> Config:
    from local_webpage_access.config import AgentConfig

    return Config(
        staticGateway="builtin",
        agent=AgentConfig(allowedSourceRoots=[allowed]),
    )


def _h2_outside(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "secret.txt").write_text("OUTSIDE-MARKER-H2", encoding="utf-8")
    return outside


def _h2_plan_dirs(workspace: Workspace) -> list[Path]:
    root = workspace.root / "run" / "agent-plans"
    if not root.exists():
        return []
    return sorted(root.rglob("*"))


def test_w03_2_h2_directory_source_escaping_symlink_rejected_no_plan_or_residue(
    workspace: Workspace, registry, tmp_path: Path
) -> None:
    from local_webpage_access.agent.contracts import PlanDeploymentInput, ServerDirectorySource
    from local_webpage_access.agent.service import AgentServiceError

    allowed = tmp_path / "approved"
    src = allowed / "site"
    src.mkdir(parents=True)
    (src / "index.html").write_text("ok", encoding="utf-8")
    outside = _h2_outside(tmp_path)
    (src / "leak.txt").symlink_to(outside / "secret.txt")
    config = _h2_config(allowed)
    svc = _service(workspace, registry, config=config)
    with pytest.raises(AgentServiceError) as exc:
        svc.plan_deployment(
            PlanDeploymentInput(
                source=ServerDirectorySource(type="server_directory", path=str(src)),
                intent="create",
            )
        )
    assert exc.value.code == "source_not_allowed"
    assert registry._fetchall("SELECT plan_id FROM agent_plans") == []
    residue = _h2_plan_dirs(workspace)
    assert residue == [], f"失败后不应残留快照/计划目录：{residue}"


def test_w03_2_h2_git_source_escaping_symlink_rejected_no_plan_or_residue(
    workspace: Workspace, registry, tmp_path: Path, monkeypatch
) -> None:
    from contextlib import contextmanager

    from local_webpage_access.agent.contracts import GitSource, PlanDeploymentInput
    from local_webpage_access.agent.service import AgentServiceError
    from local_webpage_access.git_source import CloneResult

    allowed = tmp_path / "approved"
    allowed.mkdir()
    staged = tmp_path / "clone"
    staged.mkdir()
    (staged / "index.html").write_text("from git", encoding="utf-8")
    outside = _h2_outside(tmp_path)
    (staged / "leak.txt").symlink_to(outside / "secret.txt")

    @contextmanager
    def fake_clone(*_a, **_k):
        yield CloneResult(
            commit="a" * 40, ref="main", ref_kind="branch", directory=staged
        )

    monkeypatch.setattr("local_webpage_access.git_source.stage_git_clone", fake_clone)
    config = _h2_config(allowed)
    svc = _service(workspace, registry, config=config)
    with pytest.raises(AgentServiceError) as exc:
        svc.plan_deployment(
            PlanDeploymentInput(
                source=GitSource(
                    type="git", url="https://github.com/example/repo"
                ),
                intent="create",
            )
        )
    assert exc.value.code == "source_not_allowed"
    assert registry._fetchall("SELECT plan_id FROM agent_plans") == []
    assert _h2_plan_dirs(workspace) == []


def test_w03_2_h2_normal_snapshots_have_stable_digest_and_apply_rechecks(
    workspace: Workspace, registry, tmp_path: Path, monkeypatch
) -> None:
    from local_webpage_access.agent.contracts import (
        ApplyDeploymentInput,
        PlanDeploymentInput,
        ServerDirectorySource,
    )
    from local_webpage_access.agent.operations import (
        AgentOperationService,
        AgentWorker,
    )

    allowed = tmp_path / "approved"
    src = allowed / "site"
    src.mkdir(parents=True)
    (src / "index.html").write_text("stable site", encoding="utf-8")
    (src / "app.js").write_text("console.log(1)", encoding="utf-8")
    config = _h2_config(allowed)
    svc = _service(workspace, registry, config=config)
    plan_a = svc.plan_deployment(
        PlanDeploymentInput(
            source=ServerDirectorySource(type="server_directory", path=str(src)),
            intent="create",
        )
    )
    plan_b = svc.plan_deployment(
        PlanDeploymentInput(
            source=ServerDirectorySource(type="server_directory", path=str(src)),
            intent="create",
        )
    )
    assert plan_a.sourceDigest == plan_b.sourceDigest
    snapshot_a = svc.plan_snapshot_path(plan_a.planId)
    assert snapshot_a.is_dir()
    assert (snapshot_a / "index.html").read_text(encoding="utf-8") == "stable site"

    # 篡改应用期快照：计划摘要与快照内容不一致必须拒绝部署，不创建实例
    (snapshot_a / "index.html").write_text("tampered", encoding="utf-8")
    ops = AgentOperationService(
        workspace, config, registry, _principal()
    )
    accepted = ops.apply_deployment(
        ApplyDeploymentInput(planId=plan_a.planId, idempotencyKey="h2-tamper")
    )
    worker = AgentWorker(workspace, config, registry)
    record = worker.claim_next()
    assert record is not None
    worker._execute(record)
    view = ops.get_operation(accepted.operationId)
    assert view.status.value in ("failed", "needs_input")
    assert view.error is not None
    assert "快照标识" in view.error.message or "不可信" in view.error.message
    assert not workspace.app_manifest_path("site").exists()


def test_w03_2_h2_normal_git_snapshot_digest_stable(
    workspace: Workspace, registry, tmp_path: Path, monkeypatch
) -> None:
    """Git 正常来源：两次计划摘要稳定（commit:hash），快照内容一致且不含链接。"""
    from contextlib import contextmanager

    from local_webpage_access.agent.contracts import GitSource, PlanDeploymentInput
    from local_webpage_access.git_source import CloneResult

    staged = tmp_path / "clone"
    staged.mkdir()
    (staged / "index.html").write_text("stable git site", encoding="utf-8")
    (staged / ".git").mkdir()
    (staged / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    commit = "c" * 40

    @contextmanager
    def fake_clone(*_a, **_k):
        yield CloneResult(
            commit=commit, ref="main", ref_kind="branch", directory=staged
        )

    monkeypatch.setattr("local_webpage_access.git_source.stage_git_clone", fake_clone)
    config = _h2_config(tmp_path)
    svc = _service(workspace, registry, config=config)
    request = PlanDeploymentInput(
        source=GitSource(type="git", url="https://github.com/example/repo"),
        intent="create",
    )
    plan_a = svc.plan_deployment(request)
    plan_b = svc.plan_deployment(request)
    assert plan_a.sourceDigest == plan_b.sourceDigest
    assert plan_a.sourceDigest.startswith(f"{commit}:")
    for plan in (plan_a, plan_b):
        snap = svc.plan_snapshot_path(plan.planId)
        assert (snap / "index.html").read_text(encoding="utf-8") == "stable git site"
        assert not (snap / ".git").exists()
        assert not any(p.is_symlink() for p in snap.rglob("*"))
