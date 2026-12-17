"""W08 第五轮审计回归：只读边界、监听/路由 fail-closed 与状态展示。"""

from __future__ import annotations

from pathlib import Path

import pytest

from local_webpage_access.access import (
    InstanceAccessReport,
    _apply_visibility_review,
    refresh_network_entries,
)
from local_webpage_access.config import load_config, new_workspace_config_text
from local_webpage_access.doctor import (
    STATUS_WARN,
    CheckResult,
    DoctorReport,
)
from local_webpage_access.models import StaticConfig
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.status import _resolve_visibility_network_urls
from local_webpage_access.visibility_apply import (
    _withdrawn_listeners_still_open,
)
from local_webpage_access.visibility_routes import compile_route_plan
from local_webpage_access.visibility_status import (
    _normalize_listener_result,
    _socket_probe_host,
)


@pytest.fixture(autouse=True)
def host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host"))


def _plan(host: str = "127.0.0.1", port: int = 42000):
    return compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo:1",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "public-loopback",
                "address_family": "ipv4",
                "listen_host": host,
                "listen_port": port,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            }
        ],
    )


def test_invalid_listener_list_token_is_fail_closed() -> None:
    plan = _plan()
    result = _normalize_listener_result(["127.0.0.1:42000", "garbage-token"], plan)
    assert result["status"] in ("missing", "unknown")
    assert result["status"] != "ok"
    assert result["missing"], "unparseable token must not let unlisted endpoint count ok"
    endpoint_state = result["endpoints"].get("127.0.0.1:42000")
    assert endpoint_state in ("missing", "unknown")


def test_socket_probe_maps_wildcard_hosts() -> None:
    assert _socket_probe_host("0.0.0.0") == "127.0.0.1"
    assert _socket_probe_host("::") == "::1"
    assert _socket_probe_host("[::]") == "::1"


def test_withdrawn_listener_ignores_other_address_and_unknown_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted = _plan("127.0.0.1", 42000)
    rollback = _plan("127.0.0.1", 42001)
    monkeypatch.setattr(
        "local_webpage_access.visibility_apply._lsof_listeners_for_port",
        lambda _port: [{"host": "127.0.0.2", "address": "127.0.0.2:42000"}],
    )
    monkeypatch.setattr(
        "local_webpage_access.visibility_apply._host_wildcard",
        lambda _h: False,
    )
    monkeypatch.setattr(
        "local_webpage_access.visibility_apply.listener_socket_state",
        lambda _h, _p, _t=0.4: "closed",
    )
    assert _withdrawn_listeners_still_open(None, attempted, rollback) == []

    monkeypatch.setattr(
        "local_webpage_access.visibility_apply.listener_socket_state",
        lambda _h, _p, _t=0.4: "unknown",
    )
    assert _withdrawn_listeners_still_open(None, attempted, rollback) == [
        "127.0.0.1:42000"
    ]


def test_review_exempts_active_public_reservation_and_includes_orphan() -> None:
    rep = InstanceAccessReport(instance_id="demo")
    entry = {
        "status": "effective",
        "authorized": {"private": ["lan"], "public": {"listenPort": 42000}},
        "reservations": [
            {"purpose": "public", "port": 42000},
            {"purpose": "public", "port": 43000},
        ],
        "identityState": "active",
        "unfinishedOperations": [],
        "recommendedUrls": [],
    }
    _apply_visibility_review(rep, visibility_entry=entry, visibility_snapshot={})
    assert not any("42000" in item for item in rep.findings)
    assert any("43000" in item for item in rep.findings)
    assert rep.status == "warn"


def test_status_resolver_exposes_visible_private_scopes(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    entry = {
        "authorized": {"private": ["tailscale"], "public": None},
        "recommendedUrls": [
            {
                "kind": "private-tailscale",
                "url": "https://100.64.0.8:8443/demo/",
            }
        ],
    }
    result = _resolve_visibility_network_urls(
        ws, config, "demo", 21001, {"lan_url": None, "route_url": None},
        registry=object(),
        visibility_entry=entry,
        visibility_loaded=True,
    )
    assert result["route_url"] == "https://100.64.0.8:8443/demo/"
    assert result["visibility_private_scopes"] == ["tailscale"]


def test_refresh_network_entries_new_model_does_not_rewrite_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        from local_webpage_access.models import (
            DesiredState, InstanceManifest, Kind, ResourceProfile, Runtime,
            ServingMode, Status,
        )

        m = InstanceManifest(
            id="demo", name="demo", version="1", kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC, servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=21001, enabled=True),
            desiredState=DesiredState.STOPPED, status=Status.STOPPED,
        )
        m.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(m)
        before = ws.app_manifest_path("demo").read_text(encoding="utf-8")
        monkeypatch.setattr(
            "local_webpage_access.access.sync_visibility_model_routes",
            lambda *_a, **_k: (True, None),
        )
        report = refresh_network_entries(ws, config, reg)
        assert report.caddy_reloaded is True
        assert ws.app_manifest_path("demo").read_text(encoding="utf-8") == before
    finally:
        reg.close()


def test_doctor_unknown_is_not_ok() -> None:
    report = DoctorReport(checks=[CheckResult("x", "unknown", "cannot tell")])
    assert report.overall == "unknown"
    assert report.overall != "ok"
    warn = DoctorReport(checks=[CheckResult("x", STATUS_WARN, "w")])
    assert warn.overall == "warn"


def test_registry_readonly_uri_handles_spaces(tmp_path: Path) -> None:
    from local_webpage_access.registry.connection import init_db

    db_path = tmp_path / "space dir#1" / "local-web.db"
    db_path.parent.mkdir()
    conn = init_db(db_path)
    conn.close()
    reg = Registry(db_path)
    reg.open_readonly(immutable=True)
    try:
        assert reg.list_instances() == []
    finally:
        reg.close()


def test_helpers_tailscale_rewrite_checks_visibility_scope() -> None:
    text = (
        Path(__file__).resolve().parents[2]
        / "src/local_webpage_access/manager_static/helpers.js"
    ).read_text(encoding="utf-8")
    assert "visibilityPrivateScopes" in text
    assert "allowTailscale" in text
