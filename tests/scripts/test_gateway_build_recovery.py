"""网关待撤回记录和队列终态在错误、换代、交错写入时的回归。"""

import json
import os
import sqlite3
import threading

import pytest

from local_webpage_access import hosting, status
from local_webpage_access import visibility_apply as apply
from local_webpage_access.build_queue import BuildQueue
from local_webpage_access.config import Config, new_workspace_config_text
from local_webpage_access.models import StaticConfig
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_routes import RoutePlan
from tests.scripts._helpers import make_static_manifest


@pytest.fixture
def site(tmp_path):
    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = make_static_manifest("demo", static=StaticConfig(enabled=False, hostPort=18900))
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        yield ws, reg
    finally:
        reg.close()


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff",
        b'{"pending_route_withdrawals":{}}',
        b'{"pending_route_withdrawals":[{}]}',
        b'{"block_reuse":"false"}',
    ],
)
def test_invalid_protection_state_stops_compilation(site, raw):
    ws, _ = site
    apply.state_path(ws).parent.mkdir(exist_ok=True, parents=True)
    apply.state_path(ws).write_bytes(raw)
    with pytest.raises(apply.GatewayApplyError) as err:
        apply.read_apply_state_strict(ws)
    assert err.value.stage == "state_unreadable"


def test_mark_pending_retries_transient_state_read_without_erasing_prior_entry(site, monkeypatch):
    ws, reg = site
    path = apply.state_path(ws)
    apply._write_state(
        ws, {"pending_route_withdrawals": [{"instance_id": "first", "host_port": 18100}]}
    )
    read = type(path).read_text
    failures = []

    def flaky(p, *args, **kwargs):
        if p == path and not failures:
            failures.append(1)
            raise OSError("busy")
        return read(p, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", flaky)
    hosting._mark_route_withdraw_pending(
        ws, reg, "demo", "rollback", pending_details={"host_port": 18900}
    )
    state = apply.read_apply_state(ws)
    assert failures and state["block_reuse"]
    assert {r["instance_id"] for r in state["pending_route_withdrawals"]} == {"first", "demo"}


@pytest.mark.parametrize("blocked", [True, False])
def test_recovery_must_not_clear_new_block_or_mismatched_digest(site, blocked):
    ws, reg = site
    plan = RoutePlan(workspace_id=reg.get_or_create_workspace_id(), routes=())
    apply._write_state(
        ws,
        {
            "block_reuse": blocked,
            "status": "unknown" if blocked else "verified",
            "applied_plan": plan.to_dict(),
            "applied_digest": plan.digest() if blocked else "bad",
            "pending_route_withdrawals": [{"instance_id": "demo", "host_port": 18900}],
        },
    )
    StaticVisibilityGateway(ws)._reconcile_resolved_pending_withdrawals(plan)
    assert apply.read_apply_state(ws)["pending_route_withdrawals"]


def test_cancel_after_commit_before_memory_publish_observes_success(site, monkeypatch):
    _, reg = site
    queue = BuildQueue(Config(), reg, concurrency=1)
    persisted, resume = threading.Event(), threading.Event()
    original = queue._persist_terminal_with_retry

    def pause(task, target_status, **kw):
        ok = original(task, target_status, **kw)
        if target_status == "success":
            persisted.set()
            assert resume.wait(5)
        return ok

    monkeypatch.setattr(queue, "_persist_terminal_with_retry", pause)
    worker = threading.Thread(target=queue.run, args=("demo", lambda _: True))
    worker.start()
    try:
        assert persisted.wait(3)
        result = queue.cancel("demo", wait_timeout=0)
    finally:
        resume.set()
        worker.join(5)
    assert result.outcome == "already_done"
    assert result.previous_status == "success"
    assert json.loads(reg.get_instance("demo")["last_operation_json"])["status"] == "succeeded"


def test_new_token_visible_even_when_old_terminal_is_cached(site):
    _, reg = site
    queue = BuildQueue(Config(), reg, concurrency=1)
    queue.run("demo", lambda _: True)
    queue._gate.upsert_build_task(
        instance_id="demo",
        build_token="next",
        status="building",
        owner_pid=os.getpid(),
        owner_identity="other",
        replace_generation=True,
    )
    assert queue.current_build_token("demo") == "next"


def test_success_recovery_uses_one_task_snapshot(site, monkeypatch):
    ws, reg = site
    reg.update_last_operation(
        "demo", {"source": "build_queue", "status": "building", "buildId": "abc"}
    )
    reads = []

    def snapshot(*args):
        reads.append(1)
        return {"build_token": "abc", "status": "success"} if len(reads) == 1 else None

    monkeypatch.setattr(status, "_read_build_task_readonly", snapshot)
    assert status._recover_stale_last_operation(ws, reg, "demo")
    assert json.loads(reg.get_instance("demo")["last_operation_json"])["status"] == "succeeded"
    assert len(reads) == 1


def test_same_process_cancel_repairs_failed_terminal_after_host_takeover(site, monkeypatch):
    _, reg = site
    queue = BuildQueue(Config(), reg, concurrency=1)
    original = queue._gate.upsert_build_task

    def locked(**kw):
        if kw["status"] == "failed":
            raise sqlite3.OperationalError("locked")
        return original(**kw)

    def host(iid):
        reg.update_last_operation(
            iid, {"source": "hosting", "status": "failed", "error": "no html"}
        )
        raise RuntimeError("no html")

    monkeypatch.setattr(queue._gate, "upsert_build_task", locked)
    with pytest.raises(RuntimeError, match="no html"):
        queue.run("demo", host)
    monkeypatch.setattr(queue._gate, "upsert_build_task", original)
    assert queue.cancel("demo", wait_timeout=0).previous_status == "failed"
    assert queue._gate.get_build_task("demo")["status"] == "failed"
    assert json.loads(reg.get_instance("demo")["last_operation_json"])["source"] == "hosting"


def test_cancelled_operation_retries_transient_registry_lock(site, monkeypatch):
    from local_webpage_access.errors import BuildCancelled, LifecycleError

    _, reg = site
    queue = BuildQueue(Config(), reg, concurrency=1)
    original = reg.cas_update_last_operation
    attempts = []

    def flaky(iid, raw, record, **kwargs):
        if record["status"] == "cancelled":
            attempts.append(1)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("busy")
        return original(iid, raw, record, **kwargs)

    def cancelled(iid):
        raise BuildCancelled("用户停止构建")

    monkeypatch.setattr(reg, "cas_update_last_operation", flaky)
    with pytest.raises(LifecycleError):
        queue.run("demo", cancelled)
    row = reg.get_instance("demo")
    assert json.loads(row["last_operation_json"])["status"] == "cancelled"
    assert "用户停止构建" in row["last_error"]


@pytest.mark.parametrize("action", ["cancel", "timeout"])
def test_old_queued_completion_does_not_overwrite_next_host(site, monkeypatch, action):
    _, reg = site
    queue = BuildQueue(Config(), reg, concurrency=1)
    old = queue._register_task("demo")
    queue._mark_queued("demo", old)
    original = queue._persist_task
    next_operation = {"source": "host_container", "status": "building", "buildId": 7}

    def switch(task, **kw):
        assert original(task, **kw)
        assert queue._gate.upsert_build_task(
            instance_id="demo", build_token="next", status="building",
            owner_pid=os.getpid(), owner_identity="other", replace_generation=True,
        )
        reg.update_last_operation("demo", next_operation)
        reg.update_last_error("demo", "新任务诊断")
        return True

    monkeypatch.setattr(queue, "_persist_task", switch)
    if action == "cancel":
        assert queue.cancel("demo").outcome == "cancelled"
    else:
        queue._mark_timeout("demo", old, 1)
    row = reg.get_instance("demo")
    assert json.loads(row["last_operation_json"]) == next_operation
    assert row["last_error"] == "新任务诊断"
