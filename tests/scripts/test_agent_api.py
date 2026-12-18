"""Agent HTTP API 测试（AGC-W12，M1）。

验收场景（设计 §9.2 W12）：
1. 202 受理 / 401 无凭据 / 403 LAN 拒绝 / 409 冲突 / 422 契约校验；
2. 路径参数校验与旧 API 隔离（SPA catch-all 不吞新路由）；
3. worker 在 lifespan 内运行：apply 后轮询到 succeeded（端到端）。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from local_webpage_access.config import AgentConfig, Config, PortPool
from local_webpage_access.manager_api import create_app, ensure_token
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from tests.scripts._helpers import make_static_manifest
from tests.scripts.conftest import stop_workspace_test_builtins

# ---- merged imports ----
import zipfile
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone
from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES
from local_webpage_access.agent.auth import Principal
from local_webpage_access.agent.contracts import ApplyDeploymentInput
from local_webpage_access.agent.contracts import PlanDeploymentInput
from local_webpage_access.agent.contracts import ServerDirectorySource
from local_webpage_access.agent.operations import AgentOperationService
from local_webpage_access.agent.operations import AgentWorker
from local_webpage_access.agent.service import AgentService
from local_webpage_access.agent.service import AgentServiceError
from local_webpage_access.capability import CapabilityReport
from local_webpage_access.capability import write_capability_cache
from local_webpage_access.errors import ZipImportError
from local_webpage_access.importer import Importer
import json
from datetime import timedelta
from unittest.mock import MagicMock
from local_webpage_access import hosting
from local_webpage_access.hosting import _mirror_stage_to_global_log
from local_webpage_access.hosting import host_static
from local_webpage_access.models import Runtime
from local_webpage_access.models import ServingMode
from local_webpage_access.models import Status
from tests.scripts._helpers import make_container_manifest
import os
import subprocess
import threading
from types import SimpleNamespace
from local_webpage_access.build_queue import BuildQueue
from local_webpage_access.build_queue import BuildTask
from local_webpage_access.errors import LifecycleError
from local_webpage_access.models import InstanceManifest

BASE = "/api/agent/v1"


@pytest.fixture()
def agent_env(workspace_root: Path):
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    config = Config(
        staticGateway="builtin",
        portPool=PortPool(start=21000, end=21050),
        agent=AgentConfig(allowedSourceRoots=[workspace_root]),
    )
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    yield ws, config, reg, app, token
    stop_workspace_test_builtins(ws)
    reg.close()


def _client(app, *, client_addr=("127.0.0.1", 50000)) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:17800", client=client_addr)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _static_src(root: Path) -> Path:
    src = root / "mysite"
    src.mkdir(parents=True, exist_ok=True)
    (src / "index.html").write_text("<h1>api</h1>\n", encoding="utf-8")
    return src


def _seed_instance(ws: Workspace, reg: Registry, instance_id: str = "demo") -> None:
    ws.ensure_app_dirs(instance_id)
    manifest = make_static_manifest(instance_id)
    manifest.save(ws.app_manifest_path(instance_id))
    reg.upsert_from_manifest(manifest)


# ---- 鉴权门禁 ------------------------------------------------------------------


def test_capabilities_ok(agent_env) -> None:
    _ws, _config, reg, app, token = agent_env
    client = _client(app)
    resp = client.get(f"{BASE}/capabilities", headers=_auth(token))
    assert resp.status_code == 200
    body = resp.json()
    assert body["workspaceId"] == reg.get_or_create_workspace_id()
    assert body["contractVersion"] == "1"
    assert body["inputTypes"] == ["server_directory", "git"]
    assert body["observedAt"]


def test_unauthenticated_without_token(agent_env) -> None:
    _ws, _config, _reg, app, _token = agent_env
    client = _client(app)
    resp = client.get(f"{BASE}/capabilities")
    assert resp.status_code == 401
    err = resp.json()["error"]
    assert err["code"] == "unauthenticated"
    # CHK-345 P3：契约 message 不得再套一层 LwaError ``[code] `` 前缀
    assert not err["message"].startswith("["), err["message"]
    assert "凭据" in err["message"]


def test_lan_client_rejected_even_with_token(agent_env) -> None:
    _ws, _config, _reg, app, token = agent_env
    client = _client(app, client_addr=("10.0.0.8", 50000))
    resp = client.get(f"{BASE}/capabilities", headers=_auth(token))
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "permission_denied"


def test_bug983_untrusted_loopback_forwarded_request_rejected_with_token(
    agent_env,
) -> None:
    """BUG-983：WSL NAT 回环转发形态（peer 回环 + 伪造回环 Host + 有效 token）须 403。

    独立复核的 ASGI 复现：标记为 False 时同一请求在 manager 侧已判非本机，Agent
    通道却仍 200 且主体 local_owner。修复后读/写入口一致拒绝；无 token 同样属
    网络门禁 403（而非 401）；标记恢复可信后有效 token 正向路径不受影响。
    """
    _ws, _config, _reg, app, token = agent_env
    app.state.loopback_identity_trusted = False
    client = _client(app)
    forged = {"host": "127.0.0.1", **_auth(token)}
    for path in (f"{BASE}/capabilities", f"{BASE}/instances"):
        resp = client.get(path, headers=forged)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "permission_denied"
    plan = client.post(f"{BASE}/plans", headers=forged, json={})
    assert plan.status_code == 403
    assert plan.json()["error"]["code"] == "permission_denied"
    anon = client.get(f"{BASE}/capabilities", headers={"host": "127.0.0.1"})
    assert anon.status_code == 403
    assert anon.json()["error"]["code"] == "permission_denied"
    app.state.loopback_identity_trusted = True
    ok = client.get(f"{BASE}/capabilities", headers=forged)
    assert ok.status_code == 200


def test_query_token_not_accepted(agent_env) -> None:
    """Agent 通道只收 Header 凭据，?token= 一律不收（防 URL 泄漏）。"""
    _ws, _config, _reg, app, token = agent_env
    client = _client(app)
    resp = client.get(f"{BASE}/capabilities?token={token}")
    assert resp.status_code == 401


# ---- 计划与受理 ------------------------------------------------------------------


def test_plan_apply_flow_and_idempotency(agent_env) -> None:
    ws, _config, _reg, app, token = agent_env
    src = _static_src(ws.root)
    client = _client(app)
    headers = _auth(token)

    plan_resp = client.post(
        f"{BASE}/plans",
        headers=headers,
        json={
            "source": {"type": "server_directory", "path": str(src)},
            "intent": "create",
            "displayName": "api-site",
        },
    )
    assert plan_resp.status_code == 200, plan_resp.text
    plan = plan_resp.json()
    assert plan["planId"].startswith("plan_")
    assert plan["sourceDigest"]
    assert plan["policyVersion"] == "1"

    apply_resp = client.post(
        f"{BASE}/deployments",
        headers=headers,
        json={"planId": plan["planId"], "idempotencyKey": "api-key-1"},
    )
    assert apply_resp.status_code == 202, apply_resp.text
    accepted = apply_resp.json()
    assert accepted["operationId"].startswith("op_")
    assert accepted["status"] == "queued"

    # 同键重试 → 同一 operation
    replay = client.post(
        f"{BASE}/deployments",
        headers=headers,
        json={"planId": plan["planId"], "idempotencyKey": "api-key-1"},
    )
    assert replay.status_code == 202
    assert replay.json()["operationId"] == accepted["operationId"]

    # 同键不同载荷 → 409
    other_plan = client.post(
        f"{BASE}/plans",
        headers=headers,
        json={
            "source": {"type": "server_directory", "path": str(src)},
            "intent": "create",
            "displayName": "api-site-2",
        },
    ).json()
    conflict = client.post(
        f"{BASE}/deployments",
        headers=headers,
        json={"planId": other_plan["planId"], "idempotencyKey": "api-key-1"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"

    # 查询 operation（归属校验通过）
    view = client.get(f"{BASE}/operations/{accepted['operationId']}", headers=headers)
    assert view.status_code == 200
    assert view.json()["action"] == "deploy"


def test_lifecycle_revision_conflict_409(agent_env) -> None:
    ws, _config, _reg, app, token = agent_env
    _seed_instance(ws, _reg)
    client = _client(app)
    resp = client.post(
        f"{BASE}/instances/demo/start",
        headers=_auth(token),
        json={"instanceId": "demo", "expectedRevision": 99, "idempotencyKey": "k-1"},
    )
    assert resp.status_code == 409
    err = resp.json()["error"]
    assert err["code"] == "revision_conflict"
    assert not err["message"].startswith("["), err["message"]


def test_lifecycle_path_body_mismatch_422(agent_env) -> None:
    ws, _config, _reg, app, token = agent_env
    _seed_instance(ws, _reg)
    client = _client(app)
    resp = client.post(
        f"{BASE}/instances/demo/start",
        headers=_auth(token),
        json={"instanceId": "other", "expectedRevision": 1, "idempotencyKey": "k-1"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "needs_input"


def test_unknown_field_rejected_422(agent_env) -> None:
    _ws, _config, _reg, app, token = agent_env
    client = _client(app)
    resp = client.post(
        f"{BASE}/plans",
        headers=_auth(token),
        json={"source": {"type": "server_directory", "path": "/x"}, "intent": "create", "hack": 1},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "needs_input"


# ---- 与旧 API / SPA 的隔离 --------------------------------------------------------


def test_old_api_and_spa_isolation(agent_env) -> None:
    ws, _config, _reg, app, token = agent_env
    _seed_instance(ws, _reg)
    client = _client(app)

    # 旧 API 行为不变（回环 GET 免 token，IMP-003）
    old = client.get("/api/instances")
    assert old.status_code == 200

    # Agent 未知路径返回 JSON 404，不被 SPA catch-all 吞成 HTML
    missing = client.get(f"{BASE}/nope", headers=_auth(token))
    assert missing.status_code == 404
    assert "text/html" not in missing.headers.get("content-type", "")

    # 发现端点 apiBase 已指向新 API
    info = client.get("/agent-info.json")
    assert info.status_code == 200
    assert info.json()["apiBase"] == BASE


# ---- worker 端到端（lifespan 内） ---------------------------------------------------


def test_apply_to_succeeded_via_lifespan_worker(agent_env) -> None:
    ws, config, reg, app, token = agent_env
    src = _static_src(ws.root)
    headers = _auth(token)

    with TestClient(app, base_url="http://127.0.0.1:17800", client=("127.0.0.1", 50000)) as client:
        plan = client.post(
            f"{BASE}/plans",
            headers=headers,
            json={
                "source": {"type": "server_directory", "path": str(src)},
                "intent": "create",
                "displayName": "e2e-site",
            },
        ).json()
        accepted = client.post(
            f"{BASE}/deployments",
            headers=headers,
            json={"planId": plan["planId"], "idempotencyKey": "e2e-key"},
        )
        assert accepted.status_code == 202
        op_id = accepted.json()["operationId"]

        deadline = time.monotonic() + 30
        view = None
        while time.monotonic() < deadline:
            view = client.get(f"{BASE}/operations/{op_id}", headers=headers).json()
            if view["status"] not in ("queued", "running", "cancelling"):
                break
            time.sleep(0.2)
        assert view is not None and view["status"] == "succeeded", view
        assert view["instanceId"] == "e2e-site"
        assert (view["result"] or {}).get("access")

        # 实例出现在列表，URL 可查
        inst = client.get(f"{BASE}/instances/e2e-site", headers=headers)
        assert inst.status_code == 200
        assert inst.json()["revision"] == 1
        urls = client.get(f"{BASE}/instances/e2e-site/access-urls", headers=headers)
        assert urls.status_code == 200
        assert urls.json()["urls"], "应有 localhost 访问地址"


# ---- merged from test_bug704_chk349_agent_guards.py ----

def _principal() -> Principal:
    return Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES)


def _config(allowed: Path) -> Config:
    return Config(
        staticGateway="builtin",
        portPool=PortPool(start=21000, end=21050),
        agent=AgentConfig(allowedSourceRoots=[allowed]),
    )


def _service(workspace: Workspace, config: Config, registry) -> AgentService:
    return AgentService(workspace, config, registry, _principal())


def _ops(workspace: Workspace, config: Config, registry) -> AgentOperationService:
    return AgentOperationService(workspace, config, registry, _principal())


def _static_src__bug704_chk349_agent_guards(root: Path, marker: str) -> Path:
    src = root / f"site-{marker}"
    src.mkdir(parents=True)
    (src / "index.html").write_text(f"<h1>{marker}</h1>\n", encoding="utf-8")
    return src


def _zip_of(root: Path, name: str, marker: str) -> Path:
    path = root / f"{name}.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("index.html", f"<h1>{marker}</h1>\n")
    return path


def _cache_ready(workspace: Workspace) -> None:
    write_capability_cache(
        workspace.root,
        "manager",
        CapabilityReport(
            overall="ready",
            docker_engine="ready",
            docker_compose="ready",
            docker_access="ready",
            checked_at=datetime.now(timezone.utc).isoformat(),
        ),
    )


def _cache_no_docker(workspace: Workspace) -> None:
    write_capability_cache(
        workspace.root,
        "manager",
        CapabilityReport(
            overall="unready",
            docker_engine="unavailable",
            docker_compose="unavailable",
            docker_access="unavailable",
            checked_at=datetime.now(timezone.utc).isoformat(),
        ),
    )


@pytest.fixture(autouse=True)
def _stop_agent_operation_builtins(workspace: Workspace) -> None:
    yield
    stop_workspace_test_builtins(workspace)


# ---- BUG-704：锁内复核 expectedRevision ----------------------------------------


def test_update_zip_rejects_stale_expected_revision_inside_lock(
    workspace: Workspace, registry, tmp_path: Path, monkeypatch
) -> None:
    """BUG-704 核心：锁外预检后 CLI/daemon 的更新不得被旧期望值覆盖。

    用「进入实例锁时递增 revision」模拟竞态窗口内落地的外部更新：
    update_zip(expected_revision=r1) 必须在换入任何内容前拒绝。
    """
    config = _config(tmp_path)
    importer = Importer(workspace, config, registry)
    v1 = _zip_of(tmp_path, "v1", "v1")
    v2 = _zip_of(tmp_path, "v2", "v2-stale-plan")
    iid = importer.import_zip(str(v1)).instance_id
    assert registry.get_revision(iid) == 1

    import local_webpage_access.lifecycle as lifecycle

    real_lock = lifecycle.instance_lock

    @contextmanager
    def _bump_then_lock(ws, instance_id):
        current = registry.get_revision(instance_id)
        if current is not None:
            registry.cas_increment_revision(instance_id, current)
        with real_lock(ws, instance_id):
            yield

    monkeypatch.setattr(lifecycle, "instance_lock", _bump_then_lock)

    with pytest.raises(ZipImportError) as exc:
        importer.update_zip(v2, iid, restart=False, expected_revision=1)
    assert exc.value.code == "revision_conflict"
    # 旧计划内容未覆盖实例，外部更新的 revision（2）保持
    assert (workspace.app_current(iid) / "index.html").read_text(encoding="utf-8") == (
        "<h1>v1</h1>\n"
    )
    assert registry.get_revision(iid) == 2


def test_update_zip_expected_revision_match_proceeds(
    workspace: Workspace, registry, tmp_path: Path
) -> None:
    """BUG-704 对照：锁内 revision 与期望一致时正常更新并按期望值 CAS。"""
    config = _config(tmp_path)
    importer = Importer(workspace, config, registry)
    v1 = _zip_of(tmp_path, "b1", "b1")
    v2 = _zip_of(tmp_path, "b2", "b2")
    iid = importer.import_zip(str(v1)).instance_id

    result = importer.update_zip(v2, iid, restart=False, expected_revision=1)
    assert result.skipped is False
    assert (workspace.app_current(iid) / "index.html").read_text(encoding="utf-8") == (
        "<h1>b2</h1>\n"
    )
    assert registry.get_revision(iid) == 2


def test_worker_update_lock_conflict_reports_revision_conflict(
    workspace: Workspace, registry, tmp_path: Path, monkeypatch
) -> None:
    """BUG-704 端到端：锁内冲突以 revision_conflict（非 needs_input）上报。"""
    config = _config(tmp_path)
    importer = Importer(workspace, config, registry)
    v1 = _zip_of(tmp_path, "w1", "w1")
    iid = importer.import_zip(str(v1), name="update-race").instance_id

    src = _static_src__bug704_chk349_agent_guards(tmp_path, "w2-newer-plan")
    update_plan = _service(workspace, config, registry).plan_deployment(
        PlanDeploymentInput(
            source=ServerDirectorySource(type="server_directory", path=str(src)),
            intent="update",
            targetInstanceId=iid,
            expectedRevision=1,
        )
    )
    ops = _ops(workspace, config, registry)
    accepted = ops.apply_deployment(
        ApplyDeploymentInput(planId=update_plan.planId, idempotencyKey="k-1")
    )

    import local_webpage_access.lifecycle as lifecycle

    real_lock = lifecycle.instance_lock

    @contextmanager
    def _bump_then_lock(ws, instance_id):
        current = registry.get_revision(instance_id)
        if current is not None:
            registry.cas_increment_revision(instance_id, current)
        with real_lock(ws, instance_id):
            yield

    monkeypatch.setattr(lifecycle, "instance_lock", _bump_then_lock)

    worker = AgentWorker(workspace, config, registry)
    record = worker.claim_next()
    assert record is not None
    worker._execute(record)

    view = ops.get_operation(accepted.operationId)
    assert view.status.value == "failed", view.result
    assert view.error is not None and view.error.code.value == "revision_conflict"
    # 实例内容仍是 v1——旧计划未覆盖
    assert (workspace.app_current(iid) / "index.html").read_text(encoding="utf-8") == (
        "<h1>w1</h1>\n"
    )


# ---- CHK-349/350：apply 与 worker 复验能力缺口 ---------------------------------


def _flask_src(root: Path) -> Path:
    src = root / "api"
    src.mkdir(parents=True)
    (src / "requirements.txt").write_text("flask==3.0.0\n", encoding="utf-8")
    (src / "app.py").write_text(
        "from flask import Flask\napp = Flask(__name__)\n",
        encoding="utf-8",
    )
    return src


def test_apply_rejects_plan_with_capability_gap(
    workspace: Workspace, registry, tmp_path: Path
) -> None:
    """CHK-349/350：计划期已记录 Docker 缺口 → apply 受理即拒绝（§6.4）。"""
    _cache_no_docker(workspace)
    config = _config(tmp_path)
    src = _flask_src(tmp_path)
    plan = _service(workspace, config, registry).plan_deployment(
        PlanDeploymentInput(
            source=ServerDirectorySource(type="server_directory", path=str(src)),
            intent="create",
        )
    )
    assert "docker" in plan.risks.capabilityGaps, "前置：计划期确实记录了缺口"

    with pytest.raises(AgentServiceError) as exc:
        _ops(workspace, config, registry).apply_deployment(
            ApplyDeploymentInput(planId=plan.planId, idempotencyKey="k-1")
        )
    assert exc.value.code == "capability_unavailable"


def test_worker_aborts_before_import_when_capability_lost(
    workspace: Workspace, registry, tmp_path: Path
) -> None:
    """CHK-349/350：apply 与执行之间 Docker 失效 → 副作用前终止，无导入残留。"""
    _cache_ready(workspace)
    config = _config(tmp_path)
    src = _flask_src(tmp_path)
    plan = _service(workspace, config, registry).plan_deployment(
        PlanDeploymentInput(
            source=ServerDirectorySource(type="server_directory", path=str(src)),
            intent="create",
            displayName="cap-lost",
        )
    )
    assert plan.risks.capabilityGaps == [], "前置：计划期 Docker 可用"
    ops = _ops(workspace, config, registry)
    accepted = ops.apply_deployment(
        ApplyDeploymentInput(planId=plan.planId, idempotencyKey="k-1")
    )

    # 模拟 apply 与 worker 执行之间 Docker 掉线
    _cache_no_docker(workspace)

    worker = AgentWorker(workspace, config, registry)
    record = worker.claim_next()
    assert record is not None
    worker._execute(record)

    view = ops.get_operation(accepted.operationId)
    assert view.status.value == "failed", view.result
    assert view.error is not None and view.error.code.value == "capability_unavailable"
    assert registry.list_instances() == [], "缺口必须在导入副作用之前终止"


# ---- merged from test_bug706_709_agent_m1_guards.py ----

BASE__bug706_709_agent_m1_guards = "/api/agent/v1"


@pytest.fixture()
def agent_env__bug706_709_agent_m1_guards(workspace_root: Path):
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    config = Config(
        staticGateway="builtin",
        portPool=PortPool(start=21000, end=21050),
        agent=AgentConfig(allowedSourceRoots=[workspace_root]),
    )
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    yield ws, config, reg, app, token
    stop_workspace_test_builtins(ws)
    reg.close()


def _client__bug706_709_agent_m1_guards(app) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:17800", client=("127.0.0.1", 50000))


def _auth__bug706_709_agent_m1_guards(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _static_src__bug706_709_agent_m1_guards(root: Path) -> Path:
    src = root / "site"
    src.mkdir(parents=True, exist_ok=True)
    (src / "index.html").write_text("<h1>guards</h1>\n", encoding="utf-8")
    return src


def _seed_instance__bug706_709_agent_m1_guards(ws: Workspace, reg: Registry, instance_id: str = "demo") -> None:
    ws.ensure_app_dirs(instance_id)
    manifest = make_static_manifest(instance_id)
    manifest.save(ws.app_manifest_path(instance_id))
    reg.upsert_from_manifest(manifest)


# ---- BUG-706：生命周期锁内复验 expectedRevision ---------------------------------


def test_stop_rejects_stale_revision_inside_lock(
    agent_env__bug706_709_agent_m1_guards, monkeypatch
) -> None:
    """BUG-706：锁外预检通过后、取得实例锁前 revision 被外部更新 → 锁内拒绝。"""
    ws, config, reg, _app, _token = agent_env__bug706_709_agent_m1_guards
    _seed_instance__bug706_709_agent_m1_guards(ws, reg)
    assert reg.get_revision("demo") == 1

    import local_webpage_access.lifecycle as lifecycle
    from local_webpage_access.errors import LifecycleError

    real_lock = lifecycle.instance_lock

    class _BumpLock:
        """进入实例锁时模拟 CLI/daemon 在预检后完成一次更新（r1→r2）。"""

        def __init__(self, cm):
            self._cm = cm

        def __enter__(self):
            current = reg.get_revision("demo")
            reg.cas_increment_revision("demo", current)
            return self._cm.__enter__()

        def __exit__(self, *exc):
            return self._cm.__exit__(*exc)

    def fake_lock(workspace, instance_id, **kwargs):
        return _BumpLock(real_lock(workspace, instance_id, **kwargs))

    monkeypatch.setattr(lifecycle, "instance_lock", fake_lock)

    from local_webpage_access.lifecycle import stop_instance_op

    with pytest.raises(LifecycleError) as exc:
        stop_instance_op(ws, config, reg, "demo", expected_revision=1)
    assert exc.value.code == "revision_conflict"
    # 实例期望状态未被旧请求改动
    assert reg.get_instance("demo")["desired_state"] == make_static_manifest(
        "demo"
    ).desiredState.value


def test_stop_without_expected_revision_keeps_old_behavior(
    agent_env__bug706_709_agent_m1_guards, monkeypatch
) -> None:
    """BUG-706 对照：缺省 None 不复验——既有 CLI 调用行为不变。"""
    ws, config, reg, _app, _token = agent_env__bug706_709_agent_m1_guards
    _seed_instance__bug706_709_agent_m1_guards(ws, reg)

    called = []
    monkeypatch.setattr(
        "local_webpage_access.hosting.stop_instance",
        lambda *a, **k: called.append(True) or make_static_manifest("demo"),
    )
    from local_webpage_access.lifecycle import stop_instance_op

    manifest = stop_instance_op(ws, config, reg, "demo")
    assert called, "缺省 None 不做复验，直接执行既有停止路径"
    assert manifest.id == "demo"


def test_worker_lifecycle_conflict_during_phase_switch(agent_env__bug706_709_agent_m1_guards) -> None:
    """BUG-706 端到端：预检后、handler 执行前 revision 变化 → failed + revision_conflict。"""
    ws, config, reg, _app, _token = agent_env__bug706_709_agent_m1_guards
    _seed_instance__bug706_709_agent_m1_guards(ws, reg)

    from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES, Principal
    from local_webpage_access.agent.contracts import (
        LifecycleInput,
        OperationAction,
    )
    from local_webpage_access.agent.operations import AgentOperationService, AgentWorker

    ops = AgentOperationService(
        ws, config, reg, Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES)
    )
    accepted = ops.submit_lifecycle(
        OperationAction.stop,
        LifecycleInput(instanceId="demo", expectedRevision=1, idempotencyKey="k-1"),
    )

    worker = AgentWorker(ws, config, reg)
    original_advance = worker._advance
    bumped = {"done": False}

    def _advance_bump(op_id, phase):
        # 模拟预检通过后、生命周期 handler 取锁前，CLI/daemon 完成更新 r1→r2
        if not bumped["done"]:
            bumped["done"] = True
            current = reg.get_revision("demo")
            reg.cas_increment_revision("demo", current)
        return original_advance(op_id, phase)

    worker._advance = _advance_bump
    record = worker.claim_next()
    assert record is not None
    worker._execute(record)

    view = ops.get_operation(accepted.operationId)
    assert view.status.value == "failed", view.result
    assert view.error is not None and view.error.code.value == "revision_conflict"


# ---- BUG-707：幂等重放先于易变校验 ----------------------------------------------


def test_apply_replay_survives_plan_expiry(agent_env__bug706_709_agent_m1_guards) -> None:
    """BUG-707：同键同 plan 在计划过期后重试 → 取回原 operation（非 needs_input）。"""
    ws, config, reg, _app, _token = agent_env__bug706_709_agent_m1_guards
    src = _static_src__bug706_709_agent_m1_guards(ws.root)

    from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES, Principal
    from local_webpage_access.agent.contracts import (
        ApplyDeploymentInput,
        PlanDeploymentInput,
        ServerDirectorySource,
    )
    from local_webpage_access.agent.operations import AgentOperationService
    from local_webpage_access.agent.service import AgentService

    principal = Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES)
    created = datetime(2026, 9, 18, 0, 0, tzinfo=timezone.utc)
    svc = AgentService(ws, config, reg, principal, now=lambda: created)
    plan = svc.plan_deployment(
        PlanDeploymentInput(
            source=ServerDirectorySource(type="server_directory", path=str(src)),
            intent="create",
        )
    )
    ops = AgentOperationService(ws, config, reg, principal, now=lambda: created)
    first = ops.apply_deployment(
        ApplyDeploymentInput(planId=plan.planId, idempotencyKey="k-1")
    )

    # 1 小时后同键同 plan 重试：即使计划已过期也必须重放原 operation
    stale_ops = AgentOperationService(
        ws, config, reg, principal, now=lambda: created + timedelta(hours=1)
    )
    replay = stale_ops.apply_deployment(
        ApplyDeploymentInput(planId=plan.planId, idempotencyKey="k-1")
    )
    assert replay.operationId == first.operationId
    assert replay.status.value == first.status.value


def test_apply_replay_rejects_same_key_different_plan(agent_env__bug706_709_agent_m1_guards) -> None:
    """BUG-707 边界：重放等价性仍生效——同键不同 plan 报 idempotency_conflict。"""
    ws, config, reg, _app, _token = agent_env__bug706_709_agent_m1_guards
    src = _static_src__bug706_709_agent_m1_guards(ws.root)

    from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES, Principal
    from local_webpage_access.agent.contracts import (
        ApplyDeploymentInput,
        PlanDeploymentInput,
        ServerDirectorySource,
    )
    from local_webpage_access.agent.operations import AgentOperationService
    from local_webpage_access.agent.service import AgentService, AgentServiceError

    principal = Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES)
    svc = AgentService(ws, config, reg, principal)
    plan_a = svc.plan_deployment(
        PlanDeploymentInput(
            source=ServerDirectorySource(type="server_directory", path=str(src)),
            intent="create",
            displayName="a",
        )
    )
    plan_b = svc.plan_deployment(
        PlanDeploymentInput(
            source=ServerDirectorySource(type="server_directory", path=str(src)),
            intent="create",
            displayName="b",
        )
    )
    ops = AgentOperationService(ws, config, reg, principal)
    ops.apply_deployment(ApplyDeploymentInput(planId=plan_a.planId, idempotencyKey="k"))
    with pytest.raises(AgentServiceError) as exc:
        ops.apply_deployment(
            ApplyDeploymentInput(planId=plan_b.planId, idempotencyKey="k")
        )
    assert exc.value.code == "idempotency_conflict"


def test_lifecycle_replay_survives_revision_change(agent_env__bug706_709_agent_m1_guards) -> None:
    """BUG-707：同键同参数 lifecycle 在实例被其他通道更新后 → 取回原 operation。"""
    ws, config, reg, _app, _token = agent_env__bug706_709_agent_m1_guards
    _seed_instance__bug706_709_agent_m1_guards(ws, reg)

    from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES, Principal
    from local_webpage_access.agent.contracts import LifecycleInput, OperationAction
    from local_webpage_access.agent.operations import AgentOperationService
    from local_webpage_access.agent.service import AgentServiceError

    principal = Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES)
    ops = AgentOperationService(ws, config, reg, principal)
    first = ops.submit_lifecycle(
        OperationAction.stop,
        LifecycleInput(instanceId="demo", expectedRevision=1, idempotencyKey="k-1"),
    )
    # 其他通道把 revision 推进到 2
    reg.cas_increment_revision("demo", 1)

    replay = ops.submit_lifecycle(
        OperationAction.stop,
        LifecycleInput(instanceId="demo", expectedRevision=1, idempotencyKey="k-1"),
    )
    assert replay.operationId == first.operationId

    # 同键不同参数仍拒绝
    with pytest.raises(AgentServiceError) as exc:
        ops.submit_lifecycle(
            OperationAction.stop,
            LifecycleInput(instanceId="demo", expectedRevision=2, idempotencyKey="k-1"),
        )
    assert exc.value.code == "idempotency_conflict"


# ---- BUG-708：跨字段校验错误 JSON 安全 ------------------------------------------


def test_logs_missing_target_returns_422_not_500(agent_env__bug706_709_agent_m1_guards) -> None:
    """BUG-708：GET /logs 不带目标 → 422 needs_input，错误体可 JSON 解析。"""
    _ws, _config, _reg, app, token = agent_env__bug706_709_agent_m1_guards
    client = _client__bug706_709_agent_m1_guards(app)
    resp = client.get(f"{BASE__bug706_709_agent_m1_guards}/logs", headers=_auth__bug706_709_agent_m1_guards(token))
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["error"]["code"] == "needs_input"
    assert "issues" in (body["error"].get("detail") or {})
    # ctx.error 已降级为字符串，不再携带 ValueError 对象
    issues = body["error"]["detail"]["issues"]
    assert json.dumps(issues), "issues 必须可 JSON 序列化"


def test_plans_update_missing_target_returns_422_not_500(agent_env__bug706_709_agent_m1_guards) -> None:
    """BUG-708：POST /plans update 缺 targetInstanceId → 422（跨字段校验）。"""
    _ws, _config, _reg, app, token = agent_env__bug706_709_agent_m1_guards
    client = _client__bug706_709_agent_m1_guards(app)
    resp = client.post(
        f"{BASE__bug706_709_agent_m1_guards}/plans",
        headers=_auth__bug706_709_agent_m1_guards(token),
        json={"source": {"type": "server_directory", "path": "/tmp"}, "intent": "update"},
    )
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["error"]["code"] == "needs_input"
    assert json.dumps(body)


def test_mcp_get_logs_invalid_args_returns_json_safe_error(tmp_path: Path) -> None:
    """BUG-708（MCP 侧）：lwa_get_logs({}) 返回错误结果而非序列化崩溃。"""
    root = tmp_path / "mcp-ws"
    root.mkdir()
    (root / "local-web.yml").write_text("managerPort: 17899\n", encoding="utf-8")
    ws = Workspace(root)
    ws.ensure_workspace_dirs()

    from local_webpage_access.mcp.client_bridge import AgentBridge

    bridge = AgentBridge(ws)
    result, error = bridge.call_tool("lwa_get_logs", {})
    assert result is None
    assert error is not None
    assert error["code"] == "needs_input"
    assert json.dumps(error), "MCP 错误结果必须可 JSON 序列化（BUG-708）"


# ---- BUG-709：契约 schema 完整发布 --------------------------------------------


def test_openapi_publishes_request_body_and_response_models(agent_env__bug706_709_agent_m1_guards) -> None:
    """BUG-709：/plans、/deployments 与生命周期 POST 有 requestBody；响应有模型。"""
    _ws, _config, _reg, app, _token = agent_env__bug706_709_agent_m1_guards
    spec = app.openapi()

    plans = spec["paths"][f"{BASE__bug706_709_agent_m1_guards}/plans"]["post"]
    assert "requestBody" in plans, "POST /plans 必须发布请求体 schema"
    assert "application/json" in plans["requestBody"]["content"]
    assert plans["requestBody"]["content"]["application/json"]["schema"]
    plans_resp = plans["responses"]["200"]["content"]["application/json"]["schema"]
    assert plans_resp.get("$ref") or plans_resp.get("properties"), (
        "POST /plans 200 响应必须有模型（不再空 schema）"
    )

    deployments = spec["paths"][f"{BASE__bug706_709_agent_m1_guards}/deployments"]["post"]
    assert "requestBody" in deployments
    deploy_schema = deployments["responses"]["202"]["content"]["application/json"]["schema"]
    assert deploy_schema.get("$ref"), "202 响应应引用 OperationAccepted 组件"
    assert "OperationAccepted" in spec["components"]["schemas"]

    for action in ("start", "stop", "restart", "rebuild"):
        route = spec["paths"][f"{BASE__bug706_709_agent_m1_guards}/instances/{{instance_id}}/{action}"]["post"]
        assert "requestBody" in route, f"{action} 必须发布请求体 schema"

    logs = spec["paths"][f"{BASE__bug706_709_agent_m1_guards}/logs"]["get"]
    logs_schema = logs["responses"]["200"]["content"]["application/json"]["schema"]
    assert logs_schema.get("$ref") or logs_schema.get("properties")


def test_mcp_tools_publish_output_schema() -> None:
    """BUG-709（MCP 侧）：tool_to_mcp 发布与 TOOL_SPECS 共源的 output schema。"""
    from local_webpage_access.agent.contracts import TOOL_SPECS
    from local_webpage_access.mcp.server import tool_to_mcp

    published = 0
    for spec in TOOL_SPECS.values():
        tool = tool_to_mcp(spec)
        assert tool.input_schema, f"{spec.name} 必须有 input schema"
        assert tool.output_schema, f"{spec.name} 必须发布 output schema（BUG-709）"
        assert tool.output_schema == spec.output_model.model_json_schema(), (
            f"{spec.name} output schema 必须与契约 output_model 共源"
        )
        json.dumps(tool.output_schema)
        published += 1
    assert published == len(TOOL_SPECS)


# ---- merged from test_bug753_stage_observability.py ----

class _OkRuntime:
    """build/up 全成功 + 可观测身份的假 runtime（与 test_hosting 同款）。"""

    ensure_available = staticmethod(lambda: None)

    def __init__(self, *a, **kw):
        pass

    def is_running(self, iid):
        return False

    def down(self, iid, **kw):
        pass

    def build(self, iid, **kw):
        return None

    def up(self, iid, **kw):
        return None

    def container_id(self, iid, **kw):
        return "fake-cid"

    def image_id(self, iid, **kw):
        return "fake-iid"


def _seed_ok_container(workspace: Workspace, registry: Registry) -> None:
    workspace.ensure_app_dirs("api")
    m = make_container_manifest("api")
    m.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(m)


def _host_ok_container(workspace, config, registry, monkeypatch) -> None:
    _seed_ok_container(workspace, registry)
    monkeypatch.setattr(hosting, "DockerRuntime", _OkRuntime)
    monkeypatch.setattr(
        hosting,
        "_evaluate_container_verification",
        lambda *a, **k: {"overall_status": "passed"},
    )
    hosting.host_container(workspace, config, registry, "api")


# ---- 翻转：test_59 -------------------------------------------------------------


def test_59_mirror_by_source(workspace, monkeypatch) -> None:
    """翻转 repro::test_59：默认（cli）不镜像；manager/daemon 来源镜像且带 source=。"""
    append = MagicMock()
    monkeypatch.setattr("local_webpage_access.logging.append_global_log", append)
    monkeypatch.delenv("LWA_DAEMON_PROCESS", raising=False)
    monkeypatch.delenv("LWA_OP_SOURCE", raising=False)

    # CLI（默认来源）：本就把阶段写进 lwa.log，不重复镜像
    _mirror_stage_to_global_log(workspace, "demo", "compose_build_start")
    append.assert_not_called()

    # manager 来源：镜像一行，格式带 source=manager
    monkeypatch.setenv("LWA_OP_SOURCE", "manager")
    _mirror_stage_to_global_log(workspace, "demo", "compose_build_start")
    append.assert_called_once()
    message = append.call_args.args[1]
    assert message.startswith(
        "source=manager lifecycle_stage instance=demo stage=compose_build_start"
    )

    # daemon 旧标记兼容：未设 LWA_OP_SOURCE 时按 daemon 镜像
    monkeypatch.delenv("LWA_OP_SOURCE", raising=False)
    monkeypatch.setenv("LWA_DAEMON_PROCESS", "1")
    append.reset_mock()
    _mirror_stage_to_global_log(workspace, "demo", "compose_build_start")
    append.assert_called_once()
    assert append.call_args.args[1].startswith("source=daemon ")


def test_manager_source_stage_written_to_lwa_log(workspace, registry, config, monkeypatch) -> None:
    """S2-08 新增验收：manager 来源的容器重建把阶段写入 lwa.log 且带 source=manager。"""
    monkeypatch.setenv("LWA_OP_SOURCE", "manager")
    _host_ok_container(workspace, config, registry, monkeypatch)

    text = (workspace.logs / "lwa.log").read_text(encoding="utf-8")
    for stage in (
        "host_start",
        "dockerfile_ready",
        "compose_ready",
        "compose_build_start",
        "compose_build_done",
        "compose_up_start",
        "compose_up_done",
    ):
        assert f"source=manager lifecycle_stage instance=api stage={stage}" in text


def test_cli_source_does_not_duplicate_mirror(workspace, registry, config, monkeypatch) -> None:
    """S2-08 新增验收：CLI 来源不重复镜像（lwa.log 无 source= 阶段行）。"""
    monkeypatch.setenv("LWA_OP_SOURCE", "cli")
    monkeypatch.delenv("LWA_DAEMON_PROCESS", raising=False)
    _host_ok_container(workspace, config, registry, monkeypatch)

    log_path = workspace.logs / "lwa.log"
    assert not log_path.exists() or "lifecycle_stage" not in log_path.read_text(encoding="utf-8")


# ---- S2-08 新增：静态与前端部署路径的阶段记录 ------------------------------------


def _seed_static_instance(workspace: Workspace, registry: Registry, iid: str = "demo") -> None:
    """构造一个已导入的静态实例（current/ 含 index.html + manifest + registry 记录）。"""
    workspace.ensure_app_dirs(iid)
    current = workspace.app_current(iid)
    (current / "index.html").write_text("<html><body>hello</body></html>", encoding="utf-8")
    manifest = make_container_manifest(
        iid,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        container=None,
        status=Status.STOPPED,
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)


def _mock_gateway(monkeypatch, workspace: Workspace) -> MagicMock:
    """把 hosting.StaticGateway 换成假网关：caddy 后端、enable/reload 立即成功。"""
    gateway = MagicMock()
    gateway.detect_backend.return_value = "caddy"
    gateway.site_config_path.return_value = workspace.app_dir("demo") / "site.conf"
    gateway.health_check.return_value = True
    monkeypatch.setattr(hosting, "StaticGateway", lambda *a, **k: gateway)
    return gateway


def _stage_events(registry: Registry, iid: str) -> list[str]:
    return [
        row["message"]
        for row in registry.list_events(iid)
        if row["event_type"] == "lifecycle_stage"
    ]


def test_static_host_path_records_stages(workspace, registry, config, monkeypatch) -> None:
    """S2-08 新增验收：静态部署路径产生 host_start / sync_done / gateway_reload_done 阶段记录。"""
    monkeypatch.delenv("LWA_OP_SOURCE", raising=False)
    monkeypatch.delenv("LWA_DAEMON_PROCESS", raising=False)
    _seed_static_instance(workspace, registry, "demo")
    _mock_gateway(monkeypatch, workspace)

    manifest = host_static(workspace, config, registry, "demo")

    assert manifest.status == Status.RUNNING
    stages = _stage_events(registry, "demo")
    assert "stage=host_start" in stages
    assert "stage=sync_done" in stages
    assert "stage=gateway_reload_done" in stages


def test_frontend_build_path_records_stages(workspace, registry, config, monkeypatch) -> None:
    """S2-08 新增验收：前端构建部署路径补齐 install/build/sync/gateway 阶段记录。"""
    monkeypatch.delenv("LWA_OP_SOURCE", raising=False)
    monkeypatch.delenv("LWA_DAEMON_PROCESS", raising=False)
    workspace.ensure_app_dirs("spa")
    current = workspace.app_current("spa")
    (current / "package.json").write_text('{"scripts":{"build":"vite build"}}', encoding="utf-8")
    manifest = make_container_manifest(
        "spa",
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        container=None,
        status=Status.STOPPED,
    )
    manifest.entry.install = "npm ci"
    manifest.entry.build = "npm run build"
    manifest.save(workspace.app_manifest_path("spa"))
    registry.upsert_from_manifest(manifest)
    _mock_gateway(monkeypatch, workspace)

    def _fake_run_command(cmd, cwd=None, log_path=None, env=None, **_kwargs):
        (cwd / "dist").mkdir(exist_ok=True)
        (cwd / "dist" / "index.html").write_text("<html></html>", encoding="utf-8")

    monkeypatch.setattr(hosting, "run_command", _fake_run_command)

    result = hosting.build_and_host_frontend(workspace, config, registry, "spa")

    assert result.status == Status.RUNNING
    stages = _stage_events(registry, "spa")
    assert "stage=host_start" in stages
    assert "stage=install_done" in stages
    assert "stage=build_done" in stages
    assert "stage=sync_done" in stages
    assert "stage=gateway_reload_done" in stages


def test_frontend_build_failure_still_records_early_stages(
    workspace, registry, config, monkeypatch
) -> None:
    """构建失败时 host_start 等早期阶段仍可观测（静态/前端路径不再静默）。"""
    import pytest

    from local_webpage_access.errors import BuildError

    monkeypatch.delenv("LWA_OP_SOURCE", raising=False)
    monkeypatch.delenv("LWA_DAEMON_PROCESS", raising=False)
    workspace.ensure_app_dirs("spa")
    current = workspace.app_current("spa")
    (current / "package.json").write_text('{"scripts":{"build":"vite build"}}', encoding="utf-8")
    manifest = make_container_manifest(
        "spa",
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        container=None,
        status=Status.STOPPED,
    )
    manifest.entry.build = "npm run build"
    manifest.save(workspace.app_manifest_path("spa"))
    registry.upsert_from_manifest(manifest)

    def _failing_run_command(cmd, cwd=None, log_path=None, env=None, **_kwargs):
        raise BuildError("模拟构建失败", instance_id="spa")

    monkeypatch.setattr(hosting, "run_command", _failing_run_command)

    with pytest.raises(BuildError, match="模拟构建失败"):
        hosting.build_and_host_frontend(workspace, config, registry, "spa")

    stages = _stage_events(registry, "spa")
    assert "stage=host_start" in stages


# ---- merged from test_bug751_revision_concurrency.py ----

ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "src" / "local_webpage_access" / "manager_static" / "app.js"


# ---- 夹具 -------------------------------------------------------------------


def _write_config(ws: Workspace) -> None:
    from local_webpage_access.config import example_config_text

    if not ws.config_path.is_file():
        ws.config_path.write_text(example_config_text(), encoding="utf-8")


def _make_static_zip(path: Path, html: str = "<h1>hello</h1>") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("index.html", html)


@pytest.fixture()
def manager_env(workspace_root: Path):
    """带一个静态实例的管理页环境（同 test_manager_api.manager_env）。"""
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    _write_config(ws)
    config = Config(
        staticGateway="builtin",
        portPool=PortPool(start=21000, end=21050),
    )
    reg = Registry(ws.db_path)
    reg.open()

    from local_webpage_access.importer import Importer

    zip_path = ws.inbox / "static.zip"
    _make_static_zip(zip_path)
    importer = Importer(ws, config, reg)
    result = importer.import_zip(str(zip_path))

    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    with TestClient(app) as client:
        yield {
            "workspace": ws,
            "config": config,
            "registry": reg,
            "client": client,
            "token": token,
            "instance_id": result.instance_id,
        }


def _headers(env: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {env['token']}"}


# ---- revision 输出 ------------------------------------------------------------


def test_instances_api_outputs_revision(manager_env: dict) -> None:
    """S2-09：列表与详情 API 输出 registry revision（新实例默认为 1）。"""
    iid = manager_env["instance_id"]
    resp = manager_env["client"].get("/api/instances", headers=_headers(manager_env))
    assert resp.status_code == 200
    row = next(x for x in resp.json()["instances"] if x["id"] == iid)
    assert row["revision"] == 1

    resp = manager_env["client"].get(f"/api/instances/{iid}", headers=_headers(manager_env))
    assert resp.status_code == 200
    assert resp.json()["instance"]["revision"] == 1


def test_instance_status_snapshot_outputs_revision(manager_env: dict) -> None:
    """S2-09：status.instance_status 快照（CLI lwa status 同口径）输出 revision。"""
    from local_webpage_access.status import instance_status

    snap = instance_status(
        manager_env["workspace"],
        manager_env["config"],
        manager_env["registry"],
        manager_env["instance_id"],
    )
    assert snap.revision == 1
    assert snap.to_dict()["revision"] == 1
    # registry 递增后快照跟随
    manager_env["registry"].cas_increment_revision(manager_env["instance_id"], 1)
    snap = instance_status(
        manager_env["workspace"],
        manager_env["config"],
        manager_env["registry"],
        manager_env["instance_id"],
    )
    assert snap.to_dict()["revision"] == 2


# ---- 生命周期接口：expectedRevision -------------------------------------------


def test_stop_with_expected_revision_ok(manager_env: dict) -> None:
    """携带匹配 revision 的 stop 正常受理，且透传 expected_revision 到 lifecycle。"""
    iid = manager_env["instance_id"]
    seen: list[int | None] = []

    def fake_stop(ws, cfg, reg, iid, **kwargs):
        seen.append(kwargs.get("expected_revision"))
        from local_webpage_access.models import InstanceManifest

        return InstanceManifest.load(ws.app_manifest_path(iid))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("local_webpage_access.lifecycle.stop_instance_op", fake_stop)
        resp = manager_env["client"].post(
            f"/api/instances/{iid}/stop?expectedRevision=1",
            headers=_headers(manager_env),
        )
    assert resp.status_code == 200, resp.text
    assert seen == [1]


def test_stop_with_stale_expected_revision_409(manager_env: dict) -> None:
    """revision 已被其它通道递增后，携带旧 revision 的操作返回 409 revision_conflict。"""
    iid = manager_env["instance_id"]
    manager_env["registry"].cas_increment_revision(iid, 1)  # 模拟并发更新：1 -> 2

    resp = manager_env["client"].post(
        f"/api/instances/{iid}/stop?expectedRevision=1",
        headers=_headers(manager_env),
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["error"]["code"] == "revision_conflict"
    assert body["error"]["actual"] == 2


def test_stop_without_expected_revision_compatible(manager_env: dict) -> None:
    """不传 expectedRevision 保持兼容：原有调用（含旧前端/脚本）不受影响。"""
    iid = manager_env["instance_id"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "local_webpage_access.lifecycle.stop_instance_op",
            lambda ws, cfg, reg, iid: None,
        )
        resp = manager_env["client"].post(
            f"/api/instances/{iid}/stop",
            headers=_headers(manager_env),
        )
    assert resp.status_code == 200, resp.text


def test_start_accepts_expected_revision_query(manager_env: dict) -> None:
    """start 路由接受 expectedRevision 并透传（fallback_policy 共存）。"""
    iid = manager_env["instance_id"]
    seen: list[int | None] = []

    def fake_start(ws, cfg, reg, iid, **kwargs):
        seen.append(kwargs.get("expected_revision"))
        from local_webpage_access.models import InstanceManifest

        return InstanceManifest.load(ws.app_manifest_path(iid))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("local_webpage_access.lifecycle.start_instance", fake_start)
        resp = manager_env["client"].post(
            f"/api/instances/{iid}/start?fallback_policy=disabled&expectedRevision=1",
            headers=_headers(manager_env),
        )
    assert resp.status_code == 200, resp.text
    assert seen == [1]


def test_restart_rebuild_recover_routes_accept_expected_revision(manager_env: dict) -> None:
    """restart/rebuild/recover 三个路由同样接受 expectedRevision。"""
    iid = manager_env["instance_id"]
    from local_webpage_access.models import InstanceManifest

    def fake_manifest(ws, cfg, reg, iid, **kwargs):
        return InstanceManifest.load(ws.app_manifest_path(iid))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("local_webpage_access.lifecycle.restart_instance", fake_manifest)
        mp.setattr("local_webpage_access.lifecycle.rebuild_instance", fake_manifest)
        mp.setattr("local_webpage_access.lifecycle.recover_instance", fake_manifest)
        for op in ("restart", "rebuild", "recover"):
            resp = manager_env["client"].post(
                f"/api/instances/{iid}/{op}?expectedRevision=1",
                headers=_headers(manager_env),
            )
            assert resp.status_code == 200, f"{op}: {resp.text}"


def test_recover_stale_expected_revision_409(manager_env: dict) -> None:
    """recover 不接受 expected_revision 形参（lifecycle 属 S2-03 并行改动范围），
    但 _lifecycle_op 的锁外预检仍对其生效。"""
    iid = manager_env["instance_id"]
    manager_env["registry"].cas_increment_revision(iid, 1)
    resp = manager_env["client"].post(
        f"/api/instances/{iid}/recover?expectedRevision=1",
        headers=_headers(manager_env),
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "revision_conflict"


def test_lifecycle_revision_conflict_maps_409(manager_env: dict) -> None:
    """S2-09：锁内 LifecycleError(code=revision_conflict) 经全局处理器映射 409，
    不再被 LifecycleError→internal 吞成 500。"""
    from local_webpage_access.errors import LifecycleError

    iid = manager_env["instance_id"]

    def conflicting_rebuild(ws, cfg, reg, iid, **kwargs):
        raise LifecycleError(
            "实例 revision 与期望不符",
            code="revision_conflict",
            instance_id=iid,
            expected=1,
            actual=2,
        )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("local_webpage_access.lifecycle.rebuild_instance", conflicting_rebuild)
        resp = manager_env["client"].post(
            f"/api/instances/{iid}/rebuild?expectedRevision=1",
            headers=_headers(manager_env),
        )
    assert resp.status_code == 409
    body = resp.json()
    assert body["error"]["code"] == "revision_conflict"
    assert body["error"]["detail"]["actual"] == 2


# ---- 更新流程 ------------------------------------------------------------------


def test_update_endpoint_revision_conflict_and_success(manager_env: dict) -> None:
    """update（zip）携带 expectedRevision：旧值 409，匹配值 200 且 revision 递增。"""
    iid = manager_env["instance_id"]
    ws: Workspace = manager_env["workspace"]
    v2 = ws.inbox / "static-v2.zip"
    _make_static_zip(v2, html="<h1>v2</h1>")

    # 并发通道先更新（revision 1 -> 2），前端快照 revision=1 过期
    manager_env["registry"].cas_increment_revision(iid, 1)
    resp = manager_env["client"].post(
        f"/api/instances/{iid}/update",
        headers=_headers(manager_env),
        json={"zipPath": "static-v2.zip", "restart": False, "expectedRevision": 1},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "revision_conflict"

    # 用当前 revision 重试：成功且响应里 revision 已递增（import CAS 1 -> 2 是并发
    # 写入产生的；本次 update 收尾 CAS 在此基础上再 +1）
    resp = manager_env["client"].post(
        f"/api/instances/{iid}/update",
        headers=_headers(manager_env),
        json={"zipPath": "static-v2.zip", "restart": False, "expectedRevision": 2},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["skipped"] is False
    assert body["instance"]["revision"] > 2


def test_update_endpoint_without_expected_revision_compatible(manager_env: dict) -> None:
    """不传 expectedRevision 的 update 保持兼容（既有行为不变）。"""
    iid = manager_env["instance_id"]
    ws: Workspace = manager_env["workspace"]
    v2 = ws.inbox / "static-v2.zip"
    _make_static_zip(v2, html="<h1>v2</h1>")
    resp = manager_env["client"].post(
        f"/api/instances/{iid}/update",
        headers=_headers(manager_env),
        json={"zipPath": "static-v2.zip", "restart": False},
    )
    assert resp.status_code == 200, resp.text


def test_update_endpoint_bad_expected_revision_type_400(manager_env: dict) -> None:
    """expectedRevision 类型非法（字符串/布尔）直接 400，不静默忽略。"""
    iid = manager_env["instance_id"]
    ws: Workspace = manager_env["workspace"]
    v2 = ws.inbox / "static-v2.zip"
    _make_static_zip(v2, html="<h1>v2</h1>")
    for bad in ("1", True):
        resp = manager_env["client"].post(
            f"/api/instances/{iid}/update",
            headers=_headers(manager_env),
            json={"zipPath": "static-v2.zip", "restart": False, "expectedRevision": bad},
        )
        assert resp.status_code == 400, bad
        assert resp.json()["error"]["code"] == "bad_request"


def test_update_from_dir_skipped_path_honors_expected_revision(
    manager_env: dict, tmp_path: Path
) -> None:
    """S2-09：update_from_dir 的指纹未变 skipped 路径同样受 expected_revision
    约束（CHK-353 语义对齐），冲突抛 ZipImportError(revision_conflict)。"""
    from local_webpage_access.importer import Importer

    env = manager_env
    iid = env["instance_id"]
    ws: Workspace = env["workspace"]
    src = tmp_path / "src"
    src.mkdir()
    (src / "index.html").write_text("<h1>hello</h1>", encoding="utf-8")

    importer = Importer(ws, env["config"], env["registry"])
    # 先切为 folder 源（不带 revision 约束）
    result = importer.update_from_dir(iid, source_dir=src, restart=False)
    assert result.skipped is False

    env["registry"].cas_increment_revision(iid, env["registry"].get_revision(iid))
    stale = env["registry"].get_revision(iid) - 1
    from local_webpage_access.errors import ZipImportError

    with pytest.raises(ZipImportError) as excinfo:
        importer.update_from_dir(iid, restart=False, expected_revision=stale)
    assert excinfo.value.code == "revision_conflict"

    # 匹配当前 revision 时 skipped 路径正常返回
    result = importer.update_from_dir(
        iid, restart=False, expected_revision=env["registry"].get_revision(iid)
    )
    assert result.skipped is True


def test_update_from_git_accepts_expected_revision(
    manager_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S2-09：update_from_git 接受 expected_revision 并做锁外预检（skipped 路径）。"""
    from local_webpage_access import git_source
    from local_webpage_access.importer import Importer

    env = manager_env
    iid = env["instance_id"]
    reg: Registry = env["registry"]

    # 造一个 git 源实例：直接改写 manifest 身份字段
    from local_webpage_access.models import InstanceManifest

    mpath = env["workspace"].app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    manifest.sourceKind = "git"
    manifest.sourceGitUrl = "https://github.com/example/repo"
    manifest.sourceGitRef = "main"
    manifest.sourceGitRefKind = "branch"
    manifest.sourceGitCommit = "a" * 40
    manifest.save(mpath)

    # OID 未变 → skipped（零外网）
    monkeypatch.setattr(git_source, "probe_remote_commit", lambda *a, **k: "a" * 40)
    importer = Importer(env["workspace"], env["config"], reg)
    result = importer.update_from_git(iid, restart=False)
    assert result.skipped is True

    # 过期 revision → 冲突（即便会 skipped）
    current = reg.get_revision(iid)
    reg.cas_increment_revision(iid, current)
    from local_webpage_access.errors import ZipImportError

    with pytest.raises(ZipImportError) as excinfo:
        importer.update_from_git(iid, restart=False, expected_revision=current)
    assert excinfo.value.code == "revision_conflict"


# ---- 前端 ---------------------------------------------------------------------


def _run_node(script: str) -> None:
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    run_env = {**os.environ, **env}
    prelude = 'const fs = require("node:fs");\nconst vm = require("node:vm");\n'
    subprocess.run(["node", "-e", prelude + script], check=True, env=run_env)


def _hooks_prelude() -> str:
    """在 Node vm 中加载 app.js 并用桩构造 app（钩子随之注册到 __LWA_TEST_HOOKS__）。"""
    app_js = APP_JS.read_text(encoding="utf-8")
    return f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: {{}} }}, console: console,
  URLSearchParams: URLSearchParams }};
vm.runInNewContext({app_js!r}, context);
context.window.LWA.createManagerApp(
  {{ createApp: function (r) {{ return {{ mount: function () {{}} }}; }} }},
  {{
    document: null,
    fetch: function () {{ return Promise.resolve({{ ok: true, json: function () {{ return Promise.resolve({{}}); }} }}); }},
    location: {{ hostname: "127.0.0.1", search: "" }},
    sessionStorage: {{ getItem: function () {{ return null; }}, setItem: function () {{}}, removeItem: function () {{}} }},
    history: {{ replaceState: function () {{}} }},
    setInterval: function () {{ return 0; }},
    setTimeout: function (fn) {{ fn(); }},
    clearTimeout: function () {{}},
    clearInterval: function () {{}},
    URLSearchParams: URLSearchParams,
  }}
);
const h = context.window.__LWA_TEST_HOOKS__;
"""


def test_frontend_carries_revision_in_op_url() -> None:
    """S2-09：opUrlWithRevision 携带列表快照 revision；缺失时保持原 URL。"""
    _run_node(
        _hooks_prelude()
        + """
assert.strictEqual(
  h.opUrlWithRevision("demo", "stop", 3),
  "/api/instances/demo/stop?expectedRevision=3"
);
assert.strictEqual(
  h.opUrlWithRevision("demo", "rebuild", 1),
  "/api/instances/demo/rebuild?expectedRevision=1"
);
// revision 缺失/非数字：不带参数（兼容旧后端）
assert.strictEqual(h.opUrlWithRevision("demo", "stop", undefined), "/api/instances/demo/stop");
assert.strictEqual(h.opUrlWithRevision("demo", "stop", null), "/api/instances/demo/stop");
assert.strictEqual(h.opUrlWithRevision("demo", "stop", "3"), "/api/instances/demo/stop");
// id 需要 URL 编码
assert.ok(h.opUrlWithRevision("a/b", "stop", 2).indexOf("a%2Fb") !== -1);
"""
    )


def test_frontend_body_with_revision() -> None:
    """S2-09：bodyWithRevision 注入 expectedRevision 且保留原字段；无 revision 原样。"""
    _run_node(
        _hooks_prelude()
        + """
const body = h.bodyWithRevision({ restart: true, keepData: true }, 7);
// 跨 vm realm 的对象 deepStrictEqual 原型不同，改比 JSON
assert.strictEqual(JSON.stringify(body), JSON.stringify({ restart: true, keepData: true, expectedRevision: 7 }));
assert.strictEqual(JSON.stringify(h.bodyWithRevision({ restart: true }, undefined)), JSON.stringify({ restart: true }));
assert.strictEqual(JSON.stringify(h.bodyWithRevision(null, 7)), JSON.stringify({ expectedRevision: 7 }));
"""
    )


def test_frontend_revision_conflict_detection_and_prompt() -> None:
    """S2-09：isRevisionConflict 识别 error.code；提示文案为「请刷新后重试」。"""
    app_js = APP_JS.read_text(encoding="utf-8")
    assert "实例已被其他操作更新，请刷新后重试" in app_js
    _run_node(
        _hooks_prelude()
        + """
assert.strictEqual(h.isRevisionConflict({ code: "revision_conflict" }), true);
assert.strictEqual(h.isRevisionConflict({ code: "cancelling" }), false);
assert.strictEqual(h.isRevisionConflict(null), false);
assert.strictEqual(h.isRevisionConflict(new Error("x")), false);
"""
    )


def test_frontend_lifecycle_ops_attach_revision() -> None:
    """S2-09：doOperation 为生命周期操作拼 expectedRevision；cancel-build 不携带。"""
    app_js = APP_JS.read_text(encoding="utf-8")
    assert "opUrlWithRevision(id, op, revInst && revInst.revision)" in app_js
    assert 'if (op !== "cancel-build")' in app_js
    # 三个更新/降级入口也携带
    assert app_js.count("bodyWithRevision(") >= 2
    assert 'opUrlWithRevision(id, "confirm-fallback", fbInst && fbInst.revision)' in app_js


# ---- merged from test_bug750_759_operation_state.py ----

def _seed_running_instance(ws: Workspace, reg: Registry, iid: str = "demo") -> None:
    """登记一个「旧容器仍在服务」的运行中实例（manifest + registry 一致）。"""
    ws.ensure_app_dirs(iid)
    manifest = make_container_manifest(iid, status=Status.RUNNING)
    manifest.appPath = str(ws.app_current(iid))
    manifest.container.containerId = "old-container"
    manifest.container.imageId = "old-image"
    manifest.container.hostPort = 21001
    manifest.container.composePath = str(ws.app_compose_path(iid))
    manifest.container.dockerfilePath = str(ws.app_dockerfile_path(iid))
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)


def _last_operation(reg: Registry, iid: str) -> dict:
    row = reg.get_instance(iid)
    raw = row.get("last_operation_json")
    return json.loads(raw) if raw else {}


# ---- 翻转：#57-2 -------------------------------------------------------------


def test_57_queue_status_only_updates_registry(workspace, registry) -> None:
    """排队与排队超时只写操作态：实例 status 与 manifest 均不被改写。"""
    _seed_running_instance(workspace, registry, "demo")
    q = object.__new__(BuildQueue)
    q.registry, q._guard = registry, threading.Lock()
    q._persist_task = lambda *a, **k: None
    task = BuildTask(instance_id="demo")

    q._mark_queued("demo", task)
    row = registry.get_instance("demo")
    # S2-02 / D4：status 保持观测值 running，操作态记录 queued
    assert row["status"] == Status.RUNNING.value
    op = _last_operation(registry, "demo")
    assert op["status"] == "queued"
    assert op["kind"] == "build"
    assert op["buildId"] == task.build_token
    assert InstanceManifest.load(workspace.app_manifest_path("demo")).status == Status.RUNNING

    q._mark_timeout("demo", task, 0.1)
    row = registry.get_instance("demo")
    # 排队超时（BUG-759 / N6）：仍在服务的实例不得被标 FAILED
    assert row["status"] == Status.RUNNING.value
    assert row["last_error"] and "排队超时" in row["last_error"]
    op = _last_operation(registry, "demo")
    assert op["status"] == "failed"
    assert "排队超时" in op["error"]
    assert op["finishedAt"]
    assert InstanceManifest.load(workspace.app_manifest_path("demo")).status == Status.RUNNING


def test_queue_timeout_keeps_running_instance_serving(workspace, registry, config) -> None:
    """排队超时后状态仍为 running 且 lastOperation=failed（S2-02 新增验收用例）。"""
    _seed_running_instance(workspace, registry, "api")
    _seed_running_instance(workspace, registry, "api2")
    q = BuildQueue(config, registry, concurrency=1)

    release = threading.Event()
    started = threading.Event()
    errors: list[BaseException] = []

    def blocking_builder(iid):
        started.set()
        release.wait(2.0)
        return iid

    def queued_builder(iid):
        return iid

    def run_api() -> None:
        try:
            q.run("api", blocking_builder)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=run_api)
    t1.start()
    assert started.wait(timeout=2.0)

    with pytest.raises(LifecycleError, match="排队超时"):
        q.run("api2", queued_builder, wait_timeout=0.2)

    release.set()
    t1.join()
    assert not errors

    row = registry.get_instance("api2")
    assert row["status"] == Status.RUNNING.value  # 观测态未被操作污染
    op = _last_operation(registry, "api2")
    assert op["status"] == "failed"
    assert op["kind"] == "build"
    assert "排队超时" in op["error"]
    # manifest 侧同样保持 running（不被排队超时改写）
    assert InstanceManifest.load(workspace.app_manifest_path("api2")).status == Status.RUNNING


# ---- registry 序列化 ---------------------------------------------------------


def test_update_last_operation_roundtrip(registry) -> None:
    """update_last_operation 写入/读取/清空；updated_at 不被 status 污染。"""
    from local_webpage_access.logging import now_iso

    registry.upsert_instance(
        {
            "id": "demo",
            "name": "demo",
            "version": "1",
            "kind": "python",
            "runtime": "docker-compose",
            "serving_mode": "container",
            "status": "running",
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
    )
    op = {
        "kind": "rebuild",
        "status": "failed",
        "buildId": 7,
        "startedAt": "2026-10-13T10:00:00+08:00",
        "finishedAt": "2026-10-13T10:05:00+08:00",
        "error": "boom",
        "source": "host_container",
    }
    registry.update_last_operation("demo", op)
    row = registry.get_instance("demo")
    assert row["status"] == "running"  # 写操作态不动实例 status
    assert json.loads(row["last_operation_json"]) == op
    # 清空
    registry.update_last_operation("demo", None)
    assert registry.get_instance("demo")["last_operation_json"] is None


def test_upsert_from_manifest_syncs_last_operation(workspace, registry) -> None:
    """manifest.lastOperation 经 upsert_from_manifest 同步进 registry 列。"""
    _seed_running_instance(workspace, registry, "demo")
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    manifest.lastOperation = {
        "kind": "rebuild",
        "status": "failed",
        "buildId": 3,
        "finishedAt": "2026-10-13T11:00:00+08:00",
        "error": "构建炸了",
        "source": "host_container",
    }
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    assert _last_operation(registry, "demo") == manifest.lastOperation


# ---- 快照 / API / CLI 输出 ----------------------------------------------------


def test_instance_status_snapshot_exposes_last_operation(workspace, registry, config, monkeypatch) -> None:
    """status.py 快照与 to_dict() 暴露 lastOperation（manager API 经 to_dict 输出）。"""
    from local_webpage_access import status as status_mod

    _seed_running_instance(workspace, registry, "demo")
    op = {
        "kind": "rebuild",
        "status": "failed",
        "buildId": 9,
        "finishedAt": "2026-10-13T12:00:00+08:00",
        "error": "npm run build 失败",
        "source": "host_container",
    }
    registry.update_last_operation("demo", op)
    monkeypatch.setattr(
        status_mod,
        "_resolve_network_urls",
        lambda *a, **k: dict(
            lan_url=None,
            route_host=None,
            route_url=None,
            current_lan_ip=None,
            persisted_lan_ip=None,
            lan_address_stale=False,
            lan_url_source="test",
        ),
    )
    snap = status_mod.instance_status(workspace, config, registry, "demo")
    assert snap.status == Status.RUNNING.value  # 观测态独立
    assert snap.last_operation == op
    assert snap.to_dict()["lastOperation"] == op


def test_operation_note_cli_rendering() -> None:
    """CLI status 的「最近操作」行：failed/cancelled 渲染，succeeded/缺失不渲染。"""
    from local_webpage_access.cli.status import operation_note

    failed = SimpleNamespace(
        last_operation={
            "kind": "rebuild",
            "status": "failed",
            "finishedAt": "2026-10-13T12:00:00+08:00",
            "error": "npm run build 失败",
        }
    )
    assert operation_note(failed) == "最近一次重建失败（2026-10-13T12:00:00+08:00）：npm run build 失败"

    cancelled = SimpleNamespace(
        last_operation={"kind": "build", "status": "cancelled", "error": "构建已取消"}
    )
    assert operation_note(cancelled) == "最近一次构建已取消：构建已取消"

    assert operation_note(SimpleNamespace(last_operation={"kind": "build", "status": "succeeded"})) is None
    assert operation_note(SimpleNamespace(last_operation=None)) is None


# ---- hosting 操作态 ----------------------------------------------------------


def test_mark_failed_records_last_operation(workspace, registry) -> None:
    """hosting._mark_failed：failed 仍是诚实观测（未在服务），同时记录操作态。"""
    _seed_running_instance(workspace, registry, "demo")
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    hosting._mark_failed(
        workspace,
        registry,
        "demo",
        manifest,
        RuntimeError("npm run build 失败"),
        operation_kind="rebuild",
        operation_source="host_container",
        build_id=11,
    )
    row = registry.get_instance("demo")
    assert row["status"] == Status.FAILED.value
    assert row["last_error"]
    op = _last_operation(registry, "demo")
    assert op["kind"] == "rebuild"
    assert op["status"] == "failed"
    assert op["buildId"] == 11
    assert op["source"] == "host_container"
    # manifest 镜像同步
    reloaded = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert reloaded.lastOperation["status"] == "failed"
    assert reloaded.status == Status.FAILED


def test_host_container_cancel_keeps_observed_status(
    workspace, registry, config, monkeypatch
) -> None:
    """BuildCancelled 是操作态：实例 status 保留观测值，不写 CANCELLED。"""
    from local_webpage_access.errors import BuildCancelled

    _seed_running_instance(workspace, registry, "demo")

    class _Runtime:
        def __init__(self, *a, **k):
            pass

        @staticmethod
        def ensure_available() -> None:  # pragma: no cover - 占位
            return None

        @staticmethod
        def rescue_container_data(*a, **k) -> int:
            return 0

        def build(self, *a, **k):
            raise BuildCancelled("构建已取消")

        def up(self, *a, **k) -> None:
            return None

    monkeypatch.setattr(hosting, "DockerRuntime", _Runtime)
    # 注意：该函数在 host_container 内做局部 import，须补丁来源模块
    monkeypatch.setattr(
        "local_webpage_access.container_identity.ensure_non_root_identity_ready",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(hosting, "_rescue_container_data_before_rebuild", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "stop_or_abort", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_dockerfile", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "_ensure_container_port", lambda *a, **k: (21001, False))
    monkeypatch.setattr(hosting, "generate_compose", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_env", lambda *a, **k: None)

    with pytest.raises(BuildCancelled):
        hosting.host_container(workspace, config, registry, "demo")

    row = registry.get_instance("demo")
    # 取消是操作态：实例 status 保留操作前观测值（build 进行中），不写 CANCELLED
    assert row["status"] == Status.BUILDING.value
    assert row["status"] != Status.CANCELLED.value
    op = _last_operation(registry, "demo")
    assert op["status"] == "cancelled"
    assert op["kind"] == "rebuild"  # 有旧容器 → 重建
