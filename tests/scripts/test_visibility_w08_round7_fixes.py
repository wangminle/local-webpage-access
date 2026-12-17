"""W08 定时修复：跨阶段监听、状态边界、平台探针与诊断回归。"""

from __future__ import annotations

import contextlib
import socket
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from local_webpage_access import access as access_mod
from local_webpage_access import visibility_status as status_mod
from local_webpage_access.access import UrlProbe, _review_instance, review_access
from local_webpage_access.cli.access import access_show
from local_webpage_access.config import Config, load_config
from local_webpage_access.doctor import check_gateway_tls, format_report, DoctorReport, CheckResult
from local_webpage_access.manager_visibility_routes import register_visibility_routes
from local_webpage_access.models import DesiredState, Status
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_agent import redacted_visibility_snapshot
from local_webpage_access.visibility_apply import (
    _check_loopback_listeners,
    _listener_routes_mismatch,
    apply_route_plan,
)
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    ManagementPolicy,
    WorkspaceVisibilityPolicy,
)
from local_webpage_access.visibility_routes import (
    RouteEntry,
    compile_route_plan,
    load_route_manifest,
    write_route_manifest,
)
from local_webpage_access.visibility_status import (
    _normalize_listener_result,
    _parse_endpoint_token,
    _recommended_urls,
    _redact_text,
    _scope_required_listener_evidence,
    collect_visibility_snapshot,
)
from local_webpage_access.visibility_store import (
    create_operation,
    retire_instance_identity,
    set_instance_policy,
)
from tests.scripts import test_visibility_w08_round3_fixes as helpers


@pytest.fixture(autouse=True)
def host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host"))


@pytest.fixture()
def env(tmp_path: Path):
    ws = helpers._workspace(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    helpers._seed(reg, ws)
    yield ws, reg, load_config(ws)
    reg.close()


def _identity(reg: Registry, iid: str = "demo") -> str:
    return helpers._identity(reg, iid)


def _publish(reg: Registry, identity: str, port: int = 42000) -> None:
    helpers._publish(reg, "demo", identity, port)


def test_listener_unknown_ownership_allowed_and_ipv6_label(monkeypatch, env) -> None:
    ws, reg, _config = env
    del reg
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo:v6",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv6",
                "listen_host": "::1",
                "listen_port": 42000,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": (),
            }
        ],
    )
    monkeypatch.setattr(
        socket, "create_connection", lambda *_a, **_k: contextlib.nullcontext()
    )
    monkeypatch.setattr(
        "local_webpage_access.visibility_apply.gateway_listener_owned",
        lambda *_a, **_k: None,
    )
    assert _check_loopback_listeners(plan, workspace=ws) == []
    monkeypatch.setattr(
        "local_webpage_access.visibility_apply.gateway_listener_owned",
        lambda *_a, **_k: False,
    )
    assert _check_loopback_listeners(plan, workspace=ws) == ["[::1]:42000"]


def test_tailscale_prune_converges_across_listener_and_probe_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = helpers._workspace(tmp_path)
    host = "fd7a:115c:a1e0::8"
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "management:tailscale:v6",
                "workspace_id": "ws",
                "scope": "management",
                "access_mode": "tailscale",
                "address_family": "ipv6",
                "listen_host": host,
                "listen_port": 9443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": (host,),
                "allowed_sources": ("fd7a:115c:a1e0::/48",),
                "upstream_port": 17800,
            },
            {
                "entry_id": "private:tailscale:v6",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv6",
                "listen_host": host,
                "listen_port": 19116,
                "protocol": "https",
                "tls": "internal",
                "tls_names": (host,),
                "allowed_sources": ("fd7a:115c:a1e0::/48",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": (),
            },
        ],
    )
    config = Config(
        staticGateway="caddy",
        gatewayTls="internal",
        visibility=WorkspaceVisibilityPolicy(
            management=ManagementPolicy(scope="tailscale")
        ),
    )
    gateway = StaticVisibilityGateway(ws, config)
    monkeypatch.setattr(gateway.static, "inspect_caddy_owner", lambda: {"owner": "none"})
    monkeypatch.setattr(gateway.static, "detect_backend", lambda: "caddy")
    monkeypatch.setattr(
        socket, "create_connection", lambda *_a, **_k: contextlib.nullcontext()
    )
    monkeypatch.setattr(
        "local_webpage_access.visibility_apply.gateway_listener_owned",
        lambda route_host, port, **_kwargs: False if int(port) == 9443 else None,
    )

    def runtime() -> dict[str, str]:
        text = gateway.static.main_config_path().read_text(encoding="utf-8")
        digest = next(
            line.split(":", 1)[1].strip()
            for line in text.splitlines()
            if line.startswith("# visibility-plan:")
        )
        return {"_lwa_plan_digest": digest}

    result = apply_route_plan(
        gateway.static,
        plan,
        validator=lambda *_: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=runtime,
        target_probes=gateway._target_probes(plan, include_management=True),
        probe_runner=lambda probe: ":19116/" not in probe["url"],
    )
    assert result["ok"] is True
    applied = load_route_manifest(ws)
    assert applied is not None
    assert applied.routes == ()
    assert len(applied.warnings) >= 2


def test_empty_required_listeners_preserve_unattributable_failures() -> None:
    empty = compile_route_plan("ws", [])
    cases = [
        (False, "missing"),
        ({}, "unknown"),
        ({"status": "unknown"}, "unknown"),
        (["unparseable"], "unknown"),
        (["127.0.0.1:42000"], "ok"),
    ]
    for raw, expected in cases:
        evidence = _normalize_listener_result(raw, empty)
        scoped = _scope_required_listener_evidence(evidence, empty)
        assert scoped["status"] == expected, (raw, scoped)


def test_deleted_local_only_instance_has_no_public_risk(env) -> None:
    ws, reg, config = env
    retire_instance_identity(reg, "demo", state="deleted")
    plan = compile_route_plan("ws", [])
    write_route_manifest(ws, plan)
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "not_published"
    assert entry["possiblyPublic"] is False


def test_revoke_failure_without_apply_timestamp_is_not_superseded(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, identity)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    create_operation(
        reg,
        operation_id="old-success",
        kind="revoke",
        payload={},
        instance_id="demo",
        instance_identity=identity,
        status="succeeded",
    )
    from local_webpage_access.visibility_apply import _write_state

    _write_state(ws, {"status": "failed", "stage": "retract_failed", "error": "current"})
    plan = compile_route_plan("ws", [])
    write_route_manifest(ws, plan)
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert snap["instances"]["demo"]["status"] == "retract_failed"


def test_merged_operation_history_uses_update_order(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, identity)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    create_operation(
        reg,
        operation_id="newer-failure",
        kind="revoke",
        payload={},
        instance_id="demo",
        instance_identity=identity,
        stage="withdraw_failed",
        status="failed",
    )
    create_operation(
        reg,
        operation_id="older-success",
        kind="revoke",
        payload={},
        instance_id="demo",
        instance_identity=identity,
        status="succeeded",
    )
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_operations SET updated_at=? WHERE operation_id='newer-failure'",
            ("2026-12-18T02:00:00+08:00",),
        )
        tx.execute(
            "UPDATE visibility_operations SET updated_at=? WHERE operation_id='older-success'",
            ("2026-12-18T01:00:00+08:00",),
        )
    snap = collect_visibility_snapshot(ws, config=config, registry=reg)
    assert snap["instances"]["demo"]["status"] == "retract_failed"


def test_static_alias_without_static_branch_fails_closed() -> None:
    route = RouteEntry(
        entry_id="local:demo:static",
        workspace_id="ws",
        scope="local",
        access_mode="local",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=8080,
        protocol="http",
        instance_id="demo",
        instance_identity="id-demo",
        aliases=("demo",),
        serve="static",
        root="/tmp/site",
    )
    server = {
        "routes": [
            {
                "match": [{"path": ["/demo", "/demo/*"]}],
                "handle": [
                    {
                        "handler": "vars",
                        "root": "/tmp/site",
                        "lwa_instance_id": "demo",
                        "lwa_instance_identity": "id-demo",
                    },
                    {"handler": "static_response", "status_code": 308},
                ],
            },
            {"handle": [{"handler": "file_server"}]},
        ]
    }
    mismatch = _listener_routes_mismatch(
        server, [route], "127.0.0.1:8080", {"demo"}
    )
    assert mismatch is not None
    assert "缺少静态别名分支" in mismatch


def test_stopped_visibility_warning_and_reservation_host_are_preserved(env) -> None:
    ws, reg, config = env
    row = reg.get_instance("demo")
    stopped = _review_instance(
        ws,
        config,
        reg,
        row,
        None,
        None,
        "caddy",
        visibility_model=True,
        visibility_entry={
            "status": "retracted_pending",
            "possiblyPublic": True,
            "reason": "old listener",
        },
        visibility_snapshot={},
    )
    assert stopped.status == "warn"

    warning = _review_instance(
        ws,
        config,
        reg,
        row,
        None,
        None,
        "caddy",
        visibility_model=True,
        visibility_entry={
            "status": "effective",
            "authorized": {
                "public": {"listenHost": "127.0.0.1", "listenPort": 42000}
            },
            "reservations": [
                {
                    "purpose": "public",
                    "listenHost": "127.0.0.2",
                    "port": 42000,
                }
            ],
        },
        visibility_snapshot={},
    )
    assert warning.status == "warn"
    assert any("42000" in finding for finding in warning.findings)


def test_duplicate_private_alias_url_is_probed_once(env, monkeypatch) -> None:
    ws, reg, config = env
    manifest_path = ws.app_manifest_path("demo")
    from local_webpage_access.models import InstanceManifest

    manifest = InstanceManifest.load(manifest_path)
    manifest.desiredState = DesiredState.RUNNING
    manifest.status = Status.RUNNING
    manifest.save(manifest_path)
    row = reg.get_instance("demo")
    calls: list[str] = []

    def fake_get(url: str, **_kwargs) -> UrlProbe:
        calls.append(url)
        return UrlProbe(url=url, status_code=200, content_length=1, ok=True)

    monkeypatch.setattr(access_mod, "_http_get", fake_get)
    monkeypatch.setattr(access_mod, "_fill_port_listener", lambda *_a: None)
    url = "http://192.168.1.10:8443/demo/"
    _review_instance(
        ws,
        config,
        reg,
        row,
        None,
        None,
        "caddy",
        visibility_model=True,
        visibility_entry={
            "recommendedUrls": [
                {
                    "kind": "private-lan",
                    "url": url,
                    "note": "仅别名路径 /demo/ 可用",
                }
            ]
        },
        visibility_snapshot={},
    )
    assert calls.count(url) == 1


def test_redaction_covers_external_paths_without_damaging_urls() -> None:
    url = "https://127.0.0.1:9443/api/health?token=W08querySecret"
    value = (
        "Bearer W08fakeToken123 /private/example/.env "
        r"C:\Users\example\secret.txt " + url
    )
    cleaned = _redact_text(value)
    assert "W08fakeToken123" not in cleaned
    assert "W08querySecret" not in cleaned
    assert "/private/example/.env" not in cleaned
    assert r"C:\Users\example\secret.txt" not in cleaned
    assert "https://127.0.0.1:9443/api/health?token=***" in cleaned
    assert _parse_endpoint_token("tcp6/[::1]:8443") == ("::1", 8443)
    recommended = _recommended_urls(
        {
            "routes": [
                {
                    "scope": "public",
                    "accessMode": "direct",
                    "listenHost": "127.0.0.1",
                    "listenPort": 42000,
                    "protocol": "HTTPS",
                    "aliases": (),
                }
            ]
        }
    )
    assert recommended[0]["url"].startswith("https://")


def test_all_snapshot_consumers_forward_platform_checkers(env, monkeypatch) -> None:
    ws, reg, config = env
    docker = object()
    wsl = object()
    sentinel = {
        "runtime_loader": None,
        "listener_checker": None,
        "host_ports": {"demo": 21001},
        "host_port_checker": None,
        "gateway_running": False,
        "docker_checker": docker,
        "wsl_checker": wsl,
    }
    calls: list[dict] = []

    def fake_collect(*_args, **kwargs):
        calls.append(kwargs)
        return {
            "model": "visibility-v1",
            "gateway": {},
            "runtime": {},
            "outlet": None,
            "instances": {},
            "notes": [],
            "recentOperations": [],
            "recentOperationsStatus": {"status": "ok"},
            "platformChecks": {"docker": {"status": "fail"}},
        }

    monkeypatch.setattr(status_mod, "build_visibility_probes", lambda *_a, **_k: sentinel)
    monkeypatch.setattr(status_mod, "collect_visibility_snapshot", fake_collect)

    app = FastAPI()
    app.state.workspace = ws
    app.state.config = config
    app.state.registry = reg
    register_visibility_routes(app, Depends(lambda: None))
    response = TestClient(app).get("/api/visibility")
    assert response.status_code == 200
    assert response.json()["platformChecks"]["docker"]["status"] == "fail"

    redacted_visibility_snapshot(ws, config, reg)
    review_access(ws, config, reg)
    monkeypatch.setattr(
        "local_webpage_access.cli.access.open_workspace_registry_readonly",
        lambda: (ws, config, reg),
    )
    access_show(None, True)
    assert len(calls) == 4
    assert all(call.get("docker_checker") is docker for call in calls)
    assert all(call.get("wsl_checker") is wsl for call in calls)


def test_doctor_reports_application_and_deduplicates_local_management(
    env, monkeypatch
) -> None:
    ws, _reg, config = env
    config = config.model_copy(update={"gatewayTls": "internal"})
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.caddy_root_cert_fingerprint",
        lambda _ws: "a" * 64,
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.verify_tls_entries_report",
        lambda *_a, **_k: {
            "legacy": False,
            "management": {"status": "skipped", "targets": [], "errors": []},
            "application": {
                "status": "ok",
                "targets": [{"url": "https://192.168.1.10:8443/demo/"}],
                "errors": [],
            },
            "localManagement": {"status": "ok", "targets": [], "errors": []},
        },
    )
    result = check_gateway_tls(ws, config)
    assert "应用 HTTPS 入口验证通过" in result.message

    monkeypatch.setattr(
        "local_webpage_access.gateway_service.verify_tls_entries_report",
        lambda *_a, **_k: {
            "legacy": False,
            "errors": ["backend down", "application down"],
            "management": {
                "status": "fail",
                "targets": [],
                "errors": ["backend down"],
            },
            "application": {
                "status": "fail",
                "targets": [],
                "errors": ["application down"],
            },
            "localManagement": {
                "status": "fail",
                "targets": [],
                "errors": ["backend down"],
            },
        },
    )
    failed = check_gateway_tls(ws, config)
    assert failed.message.count("backend down") == 1
    assert failed.message.count("application down") == 1


def test_doctor_text_counts_unknown() -> None:
    report = DoctorReport(checks=[CheckResult("x", "unknown", "cannot tell")])
    assert "1 未知" in format_report(report)


def test_gateway_listener_owned_wildcard_star_and_windows_cmdline(monkeypatch) -> None:
    from local_webpage_access import visibility_apply

    monkeypatch.setattr(
        visibility_apply,
        "_lsof_listeners_for_port",
        lambda _port: [
            {
                "pid": "4321",
                "command": "caddy",
                "host": "*",
                "port": 8443,
                "addressType": "",
                "family": 0,
            }
        ],
    )
    # n*:8443 没有 tIPv6 时无法确认这个监听覆盖 Tailscale IPv6 地址。
    target = "fd7a:115c:a1e0::8"
    assert visibility_apply.gateway_listener_owned(target, 8443) is None
    assert visibility_apply.gateway_listener_owned(target, 8443, expected_pid=4321) is None
    monkeypatch.setattr(
        visibility_apply,
        "_lsof_listeners_for_port",
        lambda _port: [
            {"pid": "4321", "command": "caddy", "host": "::", "family": 6, "port": 8443}
        ],
    )
    assert visibility_apply.gateway_listener_owned(target, 8443) is True
    assert visibility_apply._socket_connect_host("0:0:0:0:0:0:0:0") == "::1"

    monkeypatch.setattr(visibility_apply.sys, "platform", "win32")
    assert (
        visibility_apply._cmdline_matches_workspace(
            r'caddy.exe run --config "c:/Users/Dev/Workspace/static-gateway/Caddyfile"',
            r"C:\Users\Dev\Workspace",
        )
        is True
    )


def test_withdrawn_listeners_ipv6_brackets_and_dual_stack_docker_proxy(monkeypatch) -> None:
    from local_webpage_access import visibility_apply
    from local_webpage_access.visibility_routes import RoutePlan

    v6_route = RouteEntry(
        entry_id="private:demo:ts6",
        workspace_id="ws",
        scope="private",
        access_mode="tailscale",
        address_family="ipv6",
        listen_host="fd7a:115c:a1e0::8",
        listen_port=8443,
        protocol="https",
        instance_id="demo",
        instance_identity="id-demo",
        upstream_port=21000,
    )
    v4_route = RouteEntry(
        entry_id="public:demo:v4",
        workspace_id="ws",
        scope="public",
        access_mode="direct",
        address_family="ipv4",
        listen_host="192.168.1.10",
        listen_port=18080,
        protocol="http",
        instance_id="demo",
        instance_identity="id-demo",
        upstream_port=21000,
    )
    prev = RoutePlan(workspace_id="ws", routes=(v6_route, v4_route), policy_revision=1)
    empty = RoutePlan(workspace_id="ws", routes=(), policy_revision=2)

    monkeypatch.setattr(
        visibility_apply,
        "_lsof_listeners_for_port",
        lambda port: (
            [
                {
                    "pid": "99",
                    "command": "docker-proxy",
                    "host": "::",
                    "port": 18080,
                    "addressType": "IPv6",
                    "family": 6,
                }
            ]
            if port == 18080
            else []
        ),
    )
    monkeypatch.setattr(
        visibility_apply,
        "listener_socket_state",
        lambda host, port, timeout=0.4: "open" if port == 8443 else "closed",
    )
    still_open = visibility_apply._withdrawn_listeners_still_open(prev, empty, empty)
    assert "[fd7a:115c:a1e0::8]:8443" in still_open
    assert "[::]:18080 (docker-proxy)" in still_open


def test_public_revoke_failed_sorts_out_of_order_operations() -> None:
    from local_webpage_access.visibility_status import _public_revoke_failed

    failed, _detail = _public_revoke_failed(
        {
            "identityOperations": [
                {
                    "operation_id": "op-old-fail",
                    "status": "failed",
                    "stage": "withdraw_failed",
                    "updated_at": "2026-12-18T01:00:00+08:00",
                },
                {
                    "operation_id": "op-new-ok",
                    "status": "succeeded",
                    "stage": "verified",
                    "updated_at": "2026-12-18T02:00:00+08:00",
                },
            ]
        },
        None,
    )
    assert failed is False
