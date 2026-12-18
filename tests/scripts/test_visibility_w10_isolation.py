"""W10 跨工作区与故障重试边界。"""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from local_webpage_access import visibility_store as store
from local_webpage_access.config import load_config
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_agent import ConfirmationContext, validate_agent_confirmation
from local_webpage_access.visibility_manager import (
    apply_management_change,
    preview_management_change,
)
from local_webpage_access.visibility_policy import VisibilityBlockedError, VisibilityPolicyError


@contextmanager
def _workspace(root):
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    registry = Registry(ws.db_path)
    registry.open()
    try:
        yield ws, registry
    finally:
        registry.close()


def _release(ws, registry):
    return store.release_reservation(
        registry,
        workspace=ws,
        port=0,
        alias="album",
        verified_clear=True,
        confirmed_by="maintainer",
        release_reason="cleanup",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "confirmed_removed",
        },
    )


def _reserve(registry):
    store.reserve_resource(registry, port=0, alias="album", instance_id="demo", reason="retracted")


def _host_owner():
    conn = store._host_connect()
    try:
        row = conn.execute(
            "SELECT workspace_id FROM host_visibility_reservations "
            "WHERE alias='album' AND state='reserved'"
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


@pytest.mark.parametrize("replay", [False, True])
def test_release_never_clears_other_workspace(tmp_path, replay):
    with _workspace(tmp_path / "a") as (a, ra), _workspace(tmp_path / "b") as (_, rb):
        if replay:
            _reserve(ra)
            _release(a, ra)
        _reserve(rb)
        if replay:
            assert _release(a, ra)["state"] == "released"
        else:
            with pytest.raises(VisibilityBlockedError):
                _release(a, ra)
        assert _host_owner() == rb.get_or_create_workspace_id()


def test_release_local_failure_keeps_host_reservation(tmp_path):
    with _workspace(tmp_path / "a") as (ws, reg):
        _reserve(reg)
        with reg.txn() as tx:
            tx.execute(
                "CREATE TEMP TRIGGER fail_release BEFORE UPDATE ON visibility_reservations "
                "BEGIN SELECT RAISE(ABORT, 'local failure'); END"
            )
        from local_webpage_access.errors import RegistryError

        with pytest.raises(RegistryError, match="local failure"):
            _release(ws, reg)
        assert _host_owner() == reg.get_or_create_workspace_id()
        with reg.txn() as tx:
            tx.execute("DROP TRIGGER fail_release")
        assert _release(ws, reg)["state"] == "released"
        assert _host_owner() is None


def test_release_blocks_corrupt_manifest(tmp_path):
    with _workspace(tmp_path / "a") as (ws, reg):
        _reserve(reg)
        manifest = ws.root / "static-gateway" / "visibility-routes.json"
        manifest.parent.mkdir(exist_ok=True)
        manifest.write_text("{", encoding="utf-8")
        with pytest.raises(VisibilityBlockedError, match="清单"):
            _release(ws, reg)
        assert _host_owner() == reg.get_or_create_workspace_id()


def test_management_rejects_unscoped_preview(tmp_path):
    with _workspace(tmp_path / "a") as (ws, _):
        current = load_config(ws).visibility.management
        preview = preview_management_change(current, current)
        with pytest.raises(VisibilityPolicyError, match="过期"):
            apply_management_change(ws, current, preview_digest=preview["confirmationDigest"])


@pytest.mark.parametrize("source", ["127.0.0.1%bad", "[127.0.0.1", "[[::1]]", "::1%bad"])
def test_agent_requires_well_formed_loopback(source):
    ctx = ConfirmationContext(
        channel="local_trusted",
        trusted_local=True,
        operator_kind="maintainer",
        token_valid=True,
        request_source=source,
        loopback=True,
    )
    assert not validate_agent_confirmation(ctx)["allowed"]


@pytest.mark.parametrize("kind", ["management", "defaults", "outlet"])
def test_first_workspace_operation_replays_after_id_assignment(tmp_path, kind):
    from local_webpage_access.visibility_manager import (
        apply_application_default_change,
        preview_application_default_change,
    )
    from local_webpage_access.visibility_publish import apply_outlet_change, preview_outlet_change

    with _workspace(tmp_path / "a") as (ws, reg):
        if kind == "management":
            target = load_config(ws).visibility.management
            preview = preview_management_change(target, target, workspace=ws)
            fn, args = apply_management_change, (ws, target)
        elif kind == "defaults":
            preview = preview_application_default_change(ws, ["lan"])
            fn, args = apply_application_default_change, (ws, ["lan"])
        else:
            preview = preview_outlet_change(ws, reg, False)
            fn, args = apply_outlet_change, (ws, reg, False)
        kwargs = dict(operation_id="first", preview_digest=preview["confirmationDigest"])
        if kind == "outlet":
            kwargs["gateway"] = object()
        fn(*args, **kwargs)
        assert fn(*args, **kwargs)["idempotent"] is True
        assert len(store.list_operations(reg)) == 1
