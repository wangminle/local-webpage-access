"""W08：只读状态快照、地址消费者与诊断测试。"""

from __future__ import annotations

from pathlib import Path

import ssl

import pytest

from local_webpage_access.config import load_config, new_workspace_config_text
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
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_agent import redacted_visibility_snapshot
from local_webpage_access.visibility_apply import _write_state
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy, PublicGrant
from local_webpage_access.visibility_routes import (
    compile_route_plan,
    compile_workspace_plan,
    write_route_manifest,
)
from local_webpage_access.visibility_status import (
    collect_visibility_snapshot,
    format_visibility_snapshot_text,
    instance_visibility_snapshot,
    visibility_doctor_checks,
)
from local_webpage_access.visibility_store import (
    create_operation,
    ensure_instance_identity,
    get_instance_state,
    release_reservation,
    reserve_resource,
    set_instance_policy,
)

# ---- merged imports ----
from local_webpage_access.ports import build_network_entry
from local_webpage_access import access as access_mod
from local_webpage_access.access import UrlProbe
from local_webpage_access.access import _review_instance
from local_webpage_access.visibility_status import _normalize_listener_result
from local_webpage_access.visibility_status import _scope_required_listener_evidence
import sqlite3
import subprocess
from local_webpage_access.models import NetworkConfig
from local_webpage_access.status import instance_status
from local_webpage_access.visibility_apply import _check_loopback_listeners
from local_webpage_access.visibility_apply import _withdrawn_listeners_still_open
from local_webpage_access.visibility_apply import gateway_listener_owned
from local_webpage_access.visibility_apply import runtime_config_diagnostics
from local_webpage_access.visibility_apply import _norm_addr
from local_webpage_access.visibility_apply import _parse_listen
from local_webpage_access.visibility_status import _recommended_urls
import json
import threading
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from local_webpage_access.visibility_store import retire_instance_identity
import types
from local_webpage_access.models import ContainerConfig
from local_webpage_access.visibility_status import _make_socket_listener_checker
from local_webpage_access.access import InstanceAccessReport
from local_webpage_access.access import _apply_visibility_review
from local_webpage_access.access import refresh_network_entries
from local_webpage_access.doctor import CheckResult
from local_webpage_access.doctor import DoctorReport
from local_webpage_access.status import _resolve_visibility_network_urls
from local_webpage_access.visibility_status import _socket_probe_host
from local_webpage_access.visibility_status import _make_docker_visibility_checker
from local_webpage_access.visibility_status import _scope_runtime_evidence_to_routes
import contextlib
import socket
from fastapi import Depends
from fastapi import FastAPI
from fastapi.testclient import TestClient
from local_webpage_access import visibility_status as status_mod
from local_webpage_access.access import review_access
from local_webpage_access.cli.access import access_show
from local_webpage_access.config import Config
from local_webpage_access.doctor import check_gateway_tls
from local_webpage_access.doctor import format_report
from local_webpage_access.manager_visibility_routes import register_visibility_routes
from local_webpage_access.visibility_apply import _listener_routes_mismatch
from local_webpage_access.visibility_apply import apply_route_plan
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import ManagementPolicy
from local_webpage_access.visibility_policy import WorkspaceVisibilityPolicy
from local_webpage_access.visibility_routes import RouteEntry
from local_webpage_access.visibility_routes import load_route_manifest
from local_webpage_access.visibility_status import _parse_endpoint_token
from local_webpage_access.visibility_status import _redact_text

# ---- merged imports ----
import ipaddress
import re
import shutil
import sys
from types import SimpleNamespace
import yaml
from typer.testing import CliRunner
from local_webpage_access.config import PortPool
from local_webpage_access.config import example_config_text
from local_webpage_access.registry.connection import CURRENT_SCHEMA_VERSION
from local_webpage_access.registry.connection import get_schema_version
import os



def _seed(reg: Registry, iid: str = "demo", port: int = 21001) -> None:
    manifest = InstanceManifest(
        id=iid,
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=port),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=["lan"])


@pytest.fixture()
def env(tmp_path: Path):
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg)
    yield ws, reg, load_config(ws)
    reg.close()


def _public_route_plan(identity: str, audit: str = "audit") -> object:
    return compile_route_plan(
        "ws",
        [
            {
                "entry_id": f"public:demo:{audit}",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42000,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": (),
            }
        ],
    )


def _publish_saved(reg: Registry, identity: str) -> None:
    reserve_resource(
        reg,
        port=42000,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id="demo",
        instance_identity=identity,
        purpose="public",
        reason="test active",
    )
    set_instance_policy(
        reg,
        "demo",
        InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
        ),
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 42000,
        },
    )


def test_snapshot_distinguishes_effective_saved_unknown_retracted(env) -> None:
    ws, reg, config = env
    state = reg._fetchone("SELECT identity FROM visibility_identities WHERE instance_id='demo'")
    identity = state["identity"]
    _publish_saved(reg, identity)
    plan = _public_route_plan(identity)
    write_route_manifest(ws, plan)

    # 无运行配置/监听核实：未知，不能凭本机 200 判定已生效
    snap = collect_visibility_snapshot(ws, config=config, registry=reg, host_ports={"demo": 21001})
    entry = snap["instances"]["demo"]
    assert entry["status"] == "unknown"
    assert entry["authorized"]["public"]["mode"] == "loopback"
    assert all(u["kind"] == "loopback" for u in entry["recommendedUrls"])
    assert snap["readOnly"] is True
    # 只读：snapshot 不修改配置
    before = ws.config_path.read_bytes()
    collect_visibility_snapshot(ws, config=config, registry=reg)
    assert ws.config_path.read_bytes() == before

    # 运行配置匹配 + 监听核实通过 → 已生效；回环地址不标为互联网链接
    snap_ok = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda p: True,
        host_ports={"demo": 21001},
    )
    entry_ok = snap_ok["instances"]["demo"]
    assert entry_ok["status"] == "effective"
    kinds = {u["kind"]: u for u in entry_ok["recommendedUrls"]}
    assert "public-loopback" in kinds
    assert kinds["public-loopback"]["internet"] is False
    assert "互联网链接" in kinds["public-loopback"]["note"]

    # 运行配置不匹配 → 已保存但未生效，可能仍公开
    snap_bad = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": "wrong"},
        listener_checker=lambda p: True,
    )
    entry_bad = snap_bad["instances"]["demo"]
    assert entry_bad["status"] == "saved_not_effective"
    assert entry_bad["possiblyPublic"] is True
    assert "不匹配" in entry_bad["reason"]

    # 重载失败保存状态：运行核实不通过时显示未生效
    _write_state(
        ws,
        {
            "status": "rolled_back",
            "stage": "rolled_back",
            "error": "simulated reload failure",
            "applied_digest": "old",
            "block_reuse": False,
        },
    )
    snap_failed = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda p: False,
    )
    assert snap_failed["instances"]["demo"]["status"] == "saved_not_effective"
    assert snap_failed["applyState"]["status"] == "rolled_back"

    # 状态未知时阻止复用
    _write_state(ws, {"status": "unknown", "stage": "rollback_failed", "block_reuse": True})
    snap_unknown = collect_visibility_snapshot(ws, config=config, registry=reg)
    assert snap_unknown["instances"]["demo"]["status"] == "unknown"
    assert snap_unknown["instances"]["demo"]["possiblyPublic"] is True
    assert snap_unknown["applyState"]["blockReuse"] is True

    # 授权已撤回但路由清单残留旧公网路由 → 撤回未完成/可能仍公开
    set_instance_policy(
        reg,
        "demo",
        InstanceVisibilityPolicy(private=["lan"], public=None),
    )
    snap_retracted = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda p: True,
        host_ports={"demo": 21001},
    )
    entry_r = snap_retracted["instances"]["demo"]
    assert entry_r["status"] == "retracted_pending"
    assert entry_r["possiblyPublic"] is True
    assert entry_r["recommendedUrls"] == [
        {"kind": "loopback", "url": "http://127.0.0.1:21001/", "authorized": True, "internet": False}
    ]
    assert entry_r["addressWarnings"]
    text = format_visibility_snapshot_text(snap_retracted)
    assert "撤回未完成" in text
    assert "可能仍未清理" in text
    assert "42000" not in "\n".join(
        u["url"] for u in entry_r["recommendedUrls"]
    )
    # 保留记录仍在
    assert any(r["port"] == 42000 for r in snap_retracted["reservations"])


def test_legacy_snapshot_does_not_auto_migrate_and_doctor_is_unknown(tmp_path: Path) -> None:
    from local_webpage_access.config import example_config_text

    ws = Workspace(tmp_path / "legacy")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    # 旧模型 Registry.open 不再自动建表/迁移；测试显式迁移以构造快照读取场景。
    reg.open(migrate_schema=True)
    try:
        _seed(reg)
        snap = collect_visibility_snapshot(ws, config=config, registry=reg)
        assert snap["model"] == "legacy"
        assert snap["instances"]["demo"]["managed"] is False
        assert any("不自动迁移" in note for note in snap["notes"])
        assert "0.0.0.0" in ws.config_path.read_text(encoding="utf-8")
    finally:
        reg.close()


def test_doctor_reports_unknown_without_tooling_and_never_modifies_network(env) -> None:
    ws, reg, config = env
    # 新工作区需写模型标记；未标记且含旧实例属于 recovery_required 冲突态（另有测试）。
    from local_webpage_access.visibility_store import mark_workspace_model_ready

    mark_workspace_model_ready(reg)
    before = ws.config_path.read_bytes()
    report = visibility_doctor_checks(ws, config=config, registry=reg)
    assert report["readOnly"] is True
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["external_reachability"]["status"] == "unknown"
    assert "不探测上层代理" in by_name["external_reachability"]["detail"]
    assert "不修改系统网络" in by_name["external_reachability"]["hint"]
    assert by_name["route_apply"]["status"] == "unknown"
    assert by_name["route_apply"].get("advisory") is True
    assert by_name["route_plan"]["status"] == "unknown"
    assert by_name["route_plan"].get("advisory") is True
    assert by_name["ca_root"]["status"] == "unknown"
    assert by_name["ca_root"].get("advisory") is True
    assert ws.config_path.read_bytes() == before
    # 新工作区尚未生成 CA/路由记录属于正常初始态，均作为 advisory unknown，不阻断 overall。
    assert report["overall"] == "ok"

    # 运行配置不匹配报告为 fail，并提示网络排障；不宣称外部可达
    state = reg._fetchone("SELECT identity FROM visibility_identities WHERE instance_id='demo'")
    plan = _public_route_plan(state["identity"])
    write_route_manifest(ws, plan)
    report2 = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": "wrong"},
        listener_checker=lambda p: ["127.0.0.1:42000"],
        docker_checker=lambda: "docker unavailable",
        wsl_checker=lambda: "wsl unavailable",
    )
    by2 = {c["name"]: c for c in report2["checks"]}
    assert by2["runtime_config"]["status"] == "fail"
    assert by2["listeners"]["status"] == "fail"
    assert by2["docker_publish"]["status"] == "unknown"
    assert by2["external_reachability"]["status"] == "unknown"
    assert report2["overall"] == "fail"


@pytest.fixture()
def withdrawn_demo(env):
    ws, reg, config = env
    identity = get_instance_state(reg, "demo")["identity"]
    _publish_saved(reg, identity)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"]))
    release_reservation(
        reg,
        port=42000,
        listen_host="127.0.0.1",
        verified_clear=True,
        confirmed_by="test",
        release_reason="withdrawn",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "removed",
        },
    )
    return ws, reg, config, identity


def _two_app_plan(ws, reg, *, shared=False):
    _seed(reg, "other", 21002)
    plan = compile_workspace_plan(
        "ws",
        apps=[
            {
                "instance_id": iid,
                "instance_identity": get_instance_state(reg, iid)["identity"],
                "host_port": 21001 + i,
                "local_static": {"root": str(ws.app_public(iid))},
                "alias": iid,
                "private_routes": [
                    {
                        "scope": "lan",
                        "listenHost": "192.168.5.11",
                        "listenPort": 18443 if shared else 18443 + i,
                        "allowed_sources": ["192.168.5.0/24"],
                    }
                ],
            }
            for i, iid in enumerate(("demo", "other"))
        ],
    )
    write_route_manifest(ws, plan)
    return plan


@pytest.mark.parametrize("failed", ["192.168.5.11:18443", "127.0.0.1:21001"])
@pytest.mark.parametrize("failure", ["missing", "unknown", "foreign"])
def test_unrelated_listener_failure_stays_out_of_other_instance(
    withdrawn_demo, monkeypatch, failed, failure
):
    ws, reg, cfg, _ = withdrawn_demo
    plan = _two_app_plan(ws, reg)

    def check(verification):
        endpoints = {f"{r.listen_host}:{r.listen_port}": "ok" for r in verification.routes}
        endpoints[failed] = failure
        endpoints["127.0.0.1:42000"] = "missing"
        return {"results": endpoints}

    probes = {
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": check,
        "gateway_running": True,
        "host_ports": {"demo": 21001, "other": 21002},
    }
    monkeypatch.setattr(
        "local_webpage_access.visibility_status.build_visibility_probes",
        lambda *_a, **_kw: probes,
    )
    snap = redacted_visibility_snapshot(ws, cfg, reg)
    report = visibility_doctor_checks(ws, cfg, reg)
    checks = {c["name"]: c["status"] for c in report["checks"]}
    assert checks["listeners"] == ("unknown" if failure == "unknown" else "fail")
    assert checks["visibility_instance:other"] == "ok"
    direct = instance_visibility_snapshot(
        reg,
        "other",
        manifest_plan=plan,
        runtime_loader=probes["runtime_loader"],
        listener_checker=check,
        gateway_running=True,
    )
    for entry in (snap["instances"]["other"], direct):
        assert entry["status"] == "not_published"
        assert entry["possiblyPublic"] is False
        assert entry["runtimeConfig"]["status"] == "matched"


def test_shared_listener_failure_is_visible_to_both_owners(env):
    ws, reg, cfg = env
    plan = _two_app_plan(ws, reg, shared=True)
    snap = collect_visibility_snapshot(
        ws,
        cfg,
        reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _: ["192.168.5.11:18443"],
        gateway_running=True,
    )
    for iid in ("demo", "other"):
        assert snap["instances"][iid]["status"] == "unknown"
        assert snap["instances"][iid]["possiblyPublic"] is True


@pytest.mark.parametrize("incomplete", ["pending", "running"])
def test_unfinished_history_beyond_500_preserved_in_both_snapshots(withdrawn_demo, incomplete):
    ws, reg, cfg, identity = withdrawn_demo
    plan = compile_route_plan("ws", [])
    write_route_manifest(ws, plan)
    with reg.txn():
        for index in range(502):
            create_operation(
                reg,
                operation_id=f"op-{index}",
                kind="visibility.set",
                payload={},
                instance_id="demo",
                instance_identity=identity,
                status="succeeded" if index else incomplete,
            )
    probes = {
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": lambda _: ["127.0.0.1:42000"],
        "gateway_running": True,
    }
    snapshot = collect_visibility_snapshot(ws, cfg, reg, instance_id="demo", **probes)
    direct = instance_visibility_snapshot(reg, "demo", manifest_plan=plan, **probes)
    for entry in (snapshot["instances"]["demo"], direct):
        assert entry["unfinishedOperations"] == ["op-0"]
        assert entry["status"] == "retracted_pending"
        assert entry["possiblyPublic"] is True


def test_unavailable_unfinished_history_does_not_confirm_cleanup(withdrawn_demo, monkeypatch):
    ws, reg, cfg, _ = withdrawn_demo
    plan = compile_route_plan("ws", [])
    write_route_manifest(ws, plan)

    def unavailable(*args, **kwargs):
        raise RuntimeError("无法核实未完成操作")

    monkeypatch.setattr(
        "local_webpage_access.visibility_status.list_unfinished_operations", unavailable
    )
    probes = {
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": lambda _: ["127.0.0.1:42000"],
        "gateway_running": True,
    }
    snapshot = collect_visibility_snapshot(ws, cfg, reg, **probes)
    direct = instance_visibility_snapshot(reg, "demo", manifest_plan=plan, **probes)
    for entry in (snapshot["instances"]["demo"], direct):
        assert entry["status"] == "retracted_pending"
        assert entry["possiblyPublic"] is True


# ---- merged from test_visibility_w08_fixes.py ----

def _seed__visibility_w08_fixes(reg: Registry, iid: str = "demo", host_port: int = 21001) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=host_port),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=["lan"])


def _workspace(tmp_path: Path, *, config_text: str | None = None) -> Workspace:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(config_text or new_workspace_config_text(), encoding="utf-8")
    return ws


@pytest.fixture()
def env__visibility_w08_fixes(tmp_path: Path):
    ws = _workspace(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_w08_fixes(reg)
    yield ws, reg, load_config(ws)
    reg.close()


def _identity(reg: Registry, iid: str = "demo") -> str:
    row = reg._fetchone(
        "SELECT identity FROM visibility_identities WHERE instance_id = ?", (iid,)
    )
    return str(row["identity"])


def _publish(reg: Registry, iid: str, identity: str, port: int) -> None:
    reserve_resource(
        reg,
        port=port,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id=iid,
        instance_identity=identity,
        purpose="public",
        reason="test",
    )
    set_instance_policy(
        reg,
        iid,
        InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
        ),
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": port,
        },
    )


def _public_plan(entries: list[tuple[str, str, int]]) -> object:
    routes = []
    for iid, identity, port in entries:
        routes.append(
            {
                "entry_id": f"public:{iid}:{port}",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": port,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": iid,
                "instance_identity": identity,
                "aliases": (),
            }
        )
    return compile_route_plan("ws", routes)


# ---- B01 --------------------------------------------------------------------


def test_b01_missing_runtime_verification_never_effective_and_outlet_needs_evidence(tmp_path) -> None:
    text = new_workspace_config_text().replace(
        "outlet:\n    enabled: false", "outlet:\n    enabled: true"
    )
    ws = _workspace(tmp_path, config_text=text)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_w08_fixes(reg)
        config = load_config(ws)
        identity = _identity(reg)
        _publish(reg, "demo", identity, 42000)
        plan = _public_plan([("demo", identity, 42000)])
        write_route_manifest(ws, plan)

        # 仅 listener 通过，缺少运行配置核实 → 不能生效
        snap = collect_visibility_snapshot(
            ws, config=config, registry=reg
        )
        entry = snap["instances"]["demo"]
        assert entry["status"] == "unknown"
        assert entry["runtimeConfig"]["verified"] is False
        assert entry["publicListening"] is False
        assert snap["outlet"]["publicListening"] is False
        assert snap["outlet"]["publicListeningStatus"] == "unknown"

        # 网关进程未运行 → 未运行，不能生效
        snap_down = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=lambda _p: True,
            gateway_running=False,
        )
        assert snap_down["instances"]["demo"]["status"] == "gateway_not_running"
        assert snap_down["outlet"]["publicListening"] is False
        assert snap_down["outlet"]["publicListeningStatus"] == "not_running"

        # 有监听证据才允许 outlet.publicListening=true
        snap_ok = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=lambda _p: True,
            gateway_running=True,
        )
        assert snap_ok["instances"]["demo"]["status"] == "effective"
        assert snap_ok["outlet"]["publicListening"] is True
        assert snap_ok["outlet"]["publicListeningStatus"] == "listening"
    finally:
        reg.close()


# ---- B02 --------------------------------------------------------------------


def test_b02_block_reuse_without_grant_is_not_not_published(env__visibility_w08_fixes) -> None:
    ws, reg, config = env__visibility_w08_fixes
    _write_state(ws, {"status": "unknown", "stage": "rollback_failed", "block_reuse": True})
    snap = collect_visibility_snapshot(ws, config=config, registry=reg)
    entry = snap["instances"]["demo"]
    assert entry["status"] != "not_published"
    assert entry["possiblyPublic"] is True


def test_b02_listener_check_exception_with_grant_is_not_effective(env__visibility_w08_fixes) -> None:
    ws, reg, config = env__visibility_w08_fixes
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _public_plan([("demo", identity, 42000)])
    write_route_manifest(ws, plan)

    def broken_listener(_plan):
        raise RuntimeError("socket probe denied")

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=broken_listener,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "unknown"
    assert entry["possiblyPublic"] is True
    assert "socket probe denied" in entry["reason"]


def test_b02_doctor_treats_explicit_false_listener_as_fail(env__visibility_w08_fixes) -> None:
    ws, reg, config = env__visibility_w08_fixes
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _public_plan([("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    report = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: False,
        docker_checker=lambda: "docker unavailable",
        wsl_checker=lambda: "wsl unavailable",
    )
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["listeners"]["status"] == "fail"
    assert report["overall"] == "fail"


# ---- B04 --------------------------------------------------------------------


def test_b04_recent_operations_query_filter_redaction_and_error(env__visibility_w08_fixes, monkeypatch) -> None:
    ws, reg, config = env__visibility_w08_fixes
    identity = _identity(reg)
    create_operation(
        reg,
        operation_id="op-a",
        kind="visibility.set",
        payload={"x": 1},
        instance_id="demo",
        instance_identity=identity,
        stage="previewed",
        status="succeeded",
    )
    create_operation(
        reg,
        operation_id="op-b",
        kind="visibility.set",
        payload={"x": 2},
        instance_id="demo",
        instance_identity=identity,
        stage="failed",
        status="failed",
    )
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_operations SET error_json = ? WHERE operation_id = 'op-b'",
            ('{"message": "failed Bearer abcdefghijklmnop token=secret"}',),
        )
    snap = collect_visibility_snapshot(
        ws, config=config, registry=reg, instance_id="demo", recent_operations_limit=1
    )
    assert snap["recentOperationsStatus"]["status"] == "ok"
    assert len(snap["recentOperations"]) == 1
    assert snap["recentOperations"][0]["operationId"] == "op-b"
    error_text = str(snap["recentOperations"][0]["error"])
    assert "abcdefghijklmnop" not in error_text
    assert "secret" not in error_text

    # 其他实例过滤为空，且不落入 N+1 误判
    other = collect_visibility_snapshot(
        ws, config=config, registry=reg, instance_id="other"
    )
    assert other["recentOperations"] == []
    assert other["recentOperationsStatus"]["status"] == "ok"

    # 查询失败必须明确 unavailable，而非静默空列表
    import local_webpage_access.visibility_status as status_mod

    monkeypatch.setattr(
        status_mod,
        "list_operations",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")),
    )
    failed = collect_visibility_snapshot(ws, config=config, registry=reg)
    assert failed["recentOperations"] == []
    assert failed["recentOperationsStatus"]["status"] == "unavailable"
    assert "db locked" in failed["recentOperationsError"]


# ---- B05 --------------------------------------------------------------------


def test_b05_loopback_backend_has_no_lan_direct_url_and_revoked_links_hidden(env__visibility_w08_fixes) -> None:
    ws, reg, config = env__visibility_w08_fixes
    assert config.instanceBindHost == "127.0.0.1"
    assert config.visibility is not None
    entry = build_network_entry(
        config, 21001, path_alias="demo", lan_ip="192.168.1.10"
    )
    assert entry["lanUrl"] is None
    assert entry["routeUrl"] == f"https://192.168.1.10:{config.gatewayTlsPort}/demo/"
    no_alias = build_network_entry(config, 21001, lan_ip="192.168.1.10")
    assert no_alias["lanUrl"] is None

    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _public_plan([("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    # 无活动公网授权后，即使旧公开路由仍在清单，也不得推荐公开链接
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        host_ports={"demo": 21001},
    )
    urls = snap["instances"]["demo"]["recommendedUrls"]
    assert [u["kind"] for u in urls] == ["loopback"]
    assert all("42000" not in u["url"] for u in urls)


# ---- B06 --------------------------------------------------------------------


def _tls_workspace(tmp_path: Path, *, management_scope: str = "local") -> Workspace:
    text = new_workspace_config_text()
    text = text.replace("gatewayTls: off", "gatewayTls: internal")
    if management_scope == "lan":
        text = text.replace(
            "    scope: local\n",
            "    scope: lan\n    networks:\n      - 192.168.1.0/24\n",
        )
    else:
        text = text.replace("scope: local", f"scope: {management_scope}")
    return _workspace(tmp_path, config_text=text)


def _with_default_private_sources(routes: list[dict]) -> list[dict]:
    """旧夹具未显式声明 private allowed_sources 时补齐合法默认网段。

    生产编译链严格拒绝缺失授权来源的私网路由（M10）；这些历史用例只验证
    状态/证书/监听行为，使用对应接入方式的合法来源网段补齐即可。
    """
    prepared: list[dict] = []
    for route in routes:
        if (
            isinstance(route, dict)
            and route.get("scope") == "private"
            and not route.get("allowed_sources")
        ):
            route = dict(route)
            if route.get("access_mode") == "tailscale":
                route["allowed_sources"] = (
                    ("fd7a:115c:a1e0::/48",)
                    if route.get("address_family") == "ipv6"
                    else ("100.64.0.0/10",)
                )
            else:
                route["allowed_sources"] = ("192.168.1.0/24",)
        prepared.append(route)
    return prepared


def _route_plan_from_raw(routes: list[dict]) -> object:
    return compile_route_plan("ws", _with_default_private_sources(routes))


def test_b06_local_management_checks_local_backend_not_9443(tmp_path, monkeypatch) -> None:
    import local_webpage_access.probe as probe_mod
    from local_webpage_access.gateway_service import verify_tls_entries_report

    ws = _tls_workspace(tmp_path, management_scope="local")
    config = load_config(ws)
    plan = _route_plan_from_raw(
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "10.0.0.5",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("10.0.0.5",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "aliases": ("demo",),
            }
        ]
    )
    write_route_manifest(ws, plan)
    calls: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(url, *args, **kwargs):
        calls.append(url)
        return _Resp()

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    report = verify_tls_entries_report(ws, config, attempts=1, timeout=0.1, retry_delay=0)
    assert report["management"]["status"] == "ok"
    assert report["application"]["status"] == "ok"
    assert all(":9443" not in url for url in calls)
    assert any("127.0.0.1:17800" in url for url in calls)
    assert any("https://10.0.0.5:8443/demo/" in url for url in calls)
    assert report["errors"] == []


def test_bug1509_tailscale_ipv6_tls_probe_unreachable_is_non_blocking_warning(
    tmp_path, monkeypatch
) -> None:
    import urllib.error

    import local_webpage_access.probe as probe_mod
    from local_webpage_access.gateway_service import (
        verify_tls_entries,
        verify_tls_entries_report,
    )

    ws = _tls_workspace(tmp_path, management_scope="local")
    config = load_config(ws)
    plan = _route_plan_from_raw(
        [
            {
                "entry_id": "private:demo:ts-v6",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv6",
                "listen_host": "fd7a:115c:a1e0::8",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("fd7a:115c:a1e0::8",),
                "allowed_sources": ("fd7a:115c:a1e0::/48",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            },
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("192.168.1.10",),
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            },
        ]
    )
    write_route_manifest(ws, plan)

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    calls: list[str] = []

    def fake_urlopen(url, *args, **kwargs):
        calls.append(url)
        if "fd7a:115c:a1e0::8" in url:
            raise urllib.error.URLError(TimeoutError("timed out"))
        return _Resp()

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    assert verify_tls_entries(ws, config, attempts=1, timeout=0.1, retry_delay=0) is None
    report = verify_tls_entries_report(
        ws, config, attempts=1, timeout=0.1, retry_delay=0
    )
    assert report["application"]["status"] == "warning"
    assert report["application"]["errors"] == []
    assert report["gateErrors"] == []
    assert any("Tailscale IPv6" in warning for warning in report["warnings"])
    v6_targets = [t for t in report["application"]["targets"] if "fd7a" in t["url"]]
    assert len(v6_targets) == 1
    assert v6_targets[0]["ok"] is False
    assert v6_targets[0].get("advisory") == "tailscale_ipv6_self_connect_unverified"
    assert any("192.168.1.10:8443" in url for url in calls)


def test_b06_management_and_app_https_separate_and_cert_name_checked(tmp_path, monkeypatch) -> None:
    import local_webpage_access.probe as probe_mod
    from local_webpage_access.gateway_service import verify_tls_entries_report

    ws = _tls_workspace(tmp_path, management_scope="lan")
    config = load_config(ws)
    plan = _route_plan_from_raw(
        [
            {
                "entry_id": "management:lan:192.168.1.10",
                "workspace_id": "ws",
                "scope": "management",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 9443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("192.168.1.10",),
                "hosts": ("192.168.1.10",),
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 17800,
                "source": "workspace.management",
            },
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "10.0.0.5",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("wrong.example",),
                "upstream_port": 21001,
                "instance_id": "demo",
            },
        ]
    )
    write_route_manifest(ws, plan)
    calls: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        probe_mod, "urlopen_direct", lambda url, *a, **k: (calls.append(url) or _Resp())
    )
    report = verify_tls_entries_report(ws, config, attempts=1, timeout=0.1, retry_delay=0)
    assert report["management"]["status"] == "ok"
    assert any("https://192.168.1.10:9443/api/health" == url for url in calls)
    # 应用入口证书名称不覆盖地址 → 应用分组失败，不影响管理面分组结论
    assert report["application"]["status"] == "fail"
    assert any("证书名称" in e for e in report["application"]["errors"])
    assert any("证书名称" in e for e in report["errors"])


# ---- B07 --------------------------------------------------------------------


def test_b07_shared_single_probe_and_per_instance_fault_isolation(env__visibility_w08_fixes, monkeypatch) -> None:
    ws, reg, config = env__visibility_w08_fixes
    _seed__visibility_w08_fixes(reg, "other", host_port=21002)
    identity = _identity(reg, "demo")
    other_identity = _identity(reg, "other")
    _publish(reg, "demo", identity, 42001)
    _publish(reg, "other", other_identity, 42002)
    plan = _public_plan(
        [
            ("demo", identity, 42001),
            ("other", other_identity, 42002),
        ]
    )
    write_route_manifest(ws, plan)

    loader_calls = 0
    listener_calls = 0
    list_op_calls = 0
    import local_webpage_access.visibility_status as status_mod

    original_list_operations = status_mod.list_operations

    def counting_list_ops(*args, **kwargs):
        nonlocal list_op_calls
        list_op_calls += 1
        return original_list_operations(*args, **kwargs)

    monkeypatch.setattr(status_mod, "list_operations", counting_list_ops)

    def loader():
        nonlocal loader_calls
        loader_calls += 1
        return {"digest": plan.digest()}

    def listener(_plan):
        nonlocal listener_calls
        listener_calls += 1
        # 仅 other 实例监听缺失；demo 仍应核实生效
        return ["127.0.0.1:42002"]

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=loader,
        listener_checker=listener,
        host_ports={"demo": 21001, "other": 21002},
    )
    assert loader_calls == 1
    assert listener_calls == 1
    # W08-B04.1：按实例过滤查询 + 独立未完成操作查询，不再全局一次截断 500。
    assert list_op_calls >= 1
    assert snap["instances"]["demo"]["status"] == "effective"
    assert snap["instances"]["other"]["status"] == "saved_not_effective"
    assert snap["instances"]["other"]["listeners"]["missing"] == ["127.0.0.1:42002"]


# ---- merged from test_visibility_w08_independent_fixes.py ----

def _scope(raw_result, plan):
    evidence = _normalize_listener_result(raw_result, plan)
    return _scope_required_listener_evidence(evidence, plan)


def test_empty_required_missing_with_text_token_stays_missing() -> None:
    """核验器明确报 missing 却只给出文字说明时，不能当作“缺的都是残留端点”。"""
    empty = compile_route_plan("ws", [])
    scoped = _scope({"status": "missing"}, empty)
    assert scoped["status"] == "missing"
    assert scoped["missing"]


def test_empty_required_residual_endpoint_missing_is_ok() -> None:
    """缺失项是可解析的非必需端点（应关闭的残留入口）时，全局监听仍算健康。"""
    empty = compile_route_plan("ws", [])
    scoped = _scope(["127.0.0.1:42000"], empty)
    assert scoped["status"] == "ok"
    assert scoped["missing"] == []


@pytest.mark.parametrize("raw_status", ["weird", False, ""])
def test_empty_required_unrecognized_status_is_unknown(raw_status) -> None:
    """未识别的状态值只能落到 unknown，绝不能落成 ok。"""
    empty = compile_route_plan("ws", [])
    evidence = {
        "available": True,
        "status": raw_status,
        "missing": [],
        "error": "",
        "endpoints": {},
    }
    scoped = _scope_required_listener_evidence(evidence, empty)
    assert scoped["status"] == "unknown"


def _seed_alias_instance(reg: Registry, ws: Workspace, iid: str, *, host_port: int, alias: str) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(
            hostPort=host_port,
            enabled=True,
            routeMode="name",
            routeHost=alias,
        ),
        desiredState=DesiredState.RUNNING,
        status=Status.RUNNING,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=["lan"])


def test_alias_private_entry_probed_once_with_alias_manifest(tmp_path: Path, monkeypatch) -> None:
    """清单里确有别名时，LAN 探测与别名入口探测指向同一地址，只应请求一次。"""
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed_alias_instance(reg, ws, "demo", host_port=21001, alias="demo")
        row = reg.get_instance("demo")
        calls: list[str] = []

        def fake_get(url: str, **_kwargs) -> UrlProbe:
            calls.append(url)
            return UrlProbe(url=url, status_code=200, content_length=1, ok=True)

        monkeypatch.setattr(access_mod, "_http_get", fake_get)
        monkeypatch.setattr(access_mod, "_fetch_text", lambda *_a, **_k: None)
        monkeypatch.setattr(access_mod, "_fill_port_listener", lambda *_a: None)
        url = "http://192.168.1.10:8080/demo/"
        report = _review_instance(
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
                        "note": "仅别名路径 /demo/ 可用，根路径 / 返回 404",
                    }
                ]
            },
            visibility_snapshot={},
        )
        assert report.lan_url == url and report.route_url == url
        assert calls.count(url) == 1, calls
        # LAN 探测结果复用别名入口那一次，报告字段不缺。
        assert report.lan_probe is report.route_probe
        assert report.lan_probe is not None and report.lan_probe.ok
    finally:
        reg.close()


# ---- merged from test_visibility_w08_round2_fixes.py ----

def _workspace__visibility_w08_round2_fixes(tmp_path: Path) -> Workspace:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    return ws


def _seed__visibility_w08_round2_fixes(
    reg: Registry,
    ws: Workspace,
    iid: str = "demo",
    host_port: int = 21001,
    *,
    lan_url: str | None = None,
    route_url: str | None = None,
    desired: DesiredState = DesiredState.STOPPED,
) -> None:
    net = NetworkConfig(hostPort=host_port)
    if lan_url:
        net.lanUrl = lan_url
    if route_url:
        net.routeUrl = route_url
        net.routeMode = "name"
        net.routeHost = "demo"
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=host_port, enabled=True),
        desiredState=desired,
        status=Status.RUNNING if desired == DesiredState.RUNNING else Status.STOPPED,
        network=net,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    reg.set_static_enabled(iid, True)
    ensure_instance_identity(reg, iid, default_private=["lan"])


@pytest.fixture()
def env__visibility_w08_round2_fixes(tmp_path: Path):
    ws = _workspace__visibility_w08_round2_fixes(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_w08_round2_fixes(reg, ws)
    yield ws, reg, load_config(ws)
    reg.close()


def _identity__visibility_w08_round2_fixes(reg: Registry, iid: str = "demo") -> str:
    row = reg._fetchone(
        "SELECT identity FROM visibility_identities WHERE instance_id = ?", (iid,)
    )
    return str(row["identity"])


def _publish__visibility_w08_round2_fixes(
    reg: Registry, iid: str, identity: str, port: int, *, mode: str = "loopback"
) -> None:
    reserve_resource(
        reg,
        port=port,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id=iid,
        instance_identity=identity,
        purpose="public",
        reason="test",
    )
    set_instance_policy(
        reg,
        iid,
        InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode=mode, protocol="http")
        ),
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": port,
        },
    )


def _plan(routes: list[dict]) -> object:
    return compile_route_plan("ws", _with_default_private_sources(routes))


def _public_route(
    iid: str, identity: str, port: int, *, upstream: int = 21001, protocol: str = "http"
) -> dict:
    return {
        "entry_id": f"public:{iid}:{port}",
        "workspace_id": "ws",
        "scope": "public",
        "access_mode": "loopback",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": port,
        "protocol": protocol,
        "upstream_port": upstream,
        "instance_id": iid,
        "instance_identity": identity,
        "aliases": (),
    }


# ---- W08-1 ------------------------------------------------------------------


def test_w08_1_status_hides_stale_manifest_urls_and_derives_private_route(
    env__visibility_w08_round2_fixes, monkeypatch
) -> None:
    ws, reg, config = env__visibility_w08_round2_fixes
    _seed__visibility_w08_round2_fixes(
        reg,
        ws,
        lan_url="http://192.168.99.99:21001",
        route_url="http://192.168.99.99:8080/demo/",
    )
    st = instance_status(ws, config, reg, "demo")
    assert st.lan_url is None
    assert st.route_url is None

    identity = _identity__visibility_w08_round2_fixes(reg)
    set_instance_policy(
        reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None)
    )
    plan = _plan(
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "10.0.0.5",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("10.0.0.5",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": ("demo",),
            }
        ]
    )
    write_route_manifest(ws, plan)
    import local_webpage_access.status as status_mod

    monkeypatch.setattr(
        status_mod,
        "_load_visibility_snapshot_entries",
        lambda *_a, **_k: {
            "demo": {
                "managed": True,
                "recommendedUrls": [
                    {
                        "kind": "private-lan",
                        "url": "https://10.0.0.5:8443/demo/",
                    }
                ],
            }
        },
    )
    st2 = instance_status(ws, config, reg, "demo")
    assert st2.lan_url is not None and st2.lan_url.startswith("https://10.0.0.5:8443/")
    assert st2.route_url == st2.lan_url
    assert "192.168.99.99" not in st2.route_url


def test_w08_1_review_access_ignores_stale_urls_and_reports_retraction(env__visibility_w08_round2_fixes, monkeypatch) -> None:
    import local_webpage_access.access as access_mod
    from local_webpage_access.access import UrlProbe, review_access

    ws, reg, config = env__visibility_w08_round2_fixes
    _seed__visibility_w08_round2_fixes(
        reg,
        ws,
        desired=DesiredState.RUNNING,
        lan_url="http://192.168.99.99:21001",
        route_url="http://192.168.99.99:8080/demo/",
    )
    identity = _identity__visibility_w08_round2_fixes(reg)
    # 清单残留公开路由但授权已撤销 → 未授权残留，必须提示撤回未完成
    plan = _plan([_public_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)

    probed: list[str] = []

    def fake_get(url: str, **kwargs):
        probed.append(url)
        return UrlProbe(url=url, status_code=200, content_length=10, ok=True)

    monkeypatch.setattr(access_mod, "_http_get", fake_get)
    report = review_access(ws, config, reg)
    rep = report.instances[0]
    assert rep.lan_url is None
    assert rep.route_url is None
    assert all("192.168.99.99" not in url for url in probed)
    assert any("retracted_pending" in f for f in rep.findings)


def test_w08_1_doctor_runs_visibility_checks(env__visibility_w08_round2_fixes) -> None:
    from local_webpage_access.doctor import run_doctor

    ws, reg, config = env__visibility_w08_round2_fixes
    report = run_doctor(ws, config)
    names = {c.name for c in report.checks}
    assert "visibility_model" in names
    assert "management_tls" in names
    assert "reservations" in names
    assert "visibility_instance:demo" in names


# ---- W08-2 ------------------------------------------------------------------


def test_w08_2_pending_and_revoking_public_grants_are_not_effective(env__visibility_w08_round2_fixes) -> None:
    ws, reg, config = env__visibility_w08_round2_fixes
    identity = _identity__visibility_w08_round2_fixes(reg)
    _publish__visibility_w08_round2_fixes(reg, "demo", identity, 42000)
    plan = _plan([_public_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'pending' WHERE scope = 'public'"
        )
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] != "effective"
    assert all(u["kind"] == "loopback" for u in entry["recommendedUrls"])
    assert entry["possiblyPublic"] is True

    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoking' WHERE scope = 'public'"
        )
    snap2 = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    entry2 = snap2["instances"]["demo"]
    assert entry2["status"] != "effective"
    assert entry2["status"] in ("retracted_pending", "residual_public", "unknown")
    assert all(u["kind"] == "loopback" for u in entry2["recommendedUrls"])


def test_w08_2_deleted_identity_and_failed_revoke_are_risky(env__visibility_w08_round2_fixes) -> None:
    ws, reg, config = env__visibility_w08_round2_fixes
    identity = _identity__visibility_w08_round2_fixes(reg)
    _publish__visibility_w08_round2_fixes(reg, "demo", identity, 42000)
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_identities SET state = 'deleted' WHERE instance_id = 'demo'"
        )
    plan = _plan([_public_route("demo", identity, 42000)])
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
    assert entry["status"] != "effective"
    assert entry["possiblyPublic"] is True
    assert all(u["kind"] != "public-loopback" for u in entry["recommendedUrls"])

    # 失败撤回操作：即使无活动授权也不得判为未发布
    ws2 = _workspace__visibility_w08_round2_fixes(env__visibility_w08_round2_fixes[0].root.parent / "ws2")
    reg2 = Registry(ws2.db_path)
    reg2.open()
    try:
        _seed__visibility_w08_round2_fixes(reg2, ws2)
        iid2 = _identity__visibility_w08_round2_fixes(reg2)
        create_operation(
            reg2,
            operation_id="op-fail",
            kind="visibility.set",
            payload={
                "requested": {"public": {"mode": "loopback", "protocol": "http"}},
                "public_binding": {
                    "listen_host": "127.0.0.1",
                    "listen_port": 42000,
                },
            },
            instance_id="demo",
            instance_identity=iid2,
            stage="withdraw_failed",
            status="failed",
        )
        snap2 = collect_visibility_snapshot(
            ws2, config=load_config(ws2), registry=reg2
        )
        e2 = snap2["instances"]["demo"]
        assert e2["status"] != "not_published"
        assert e2["status"] == "retract_failed"
        assert e2["possiblyPublic"] is True
    finally:
        reg2.close()


# ---- W08-3 ------------------------------------------------------------------


@pytest.mark.parametrize("verifier", [None, False, {"status": "unknown"}, "unknown"])
def test_w08_3_uncertain_listener_evidence_never_effective(env__visibility_w08_round2_fixes, verifier) -> None:
    ws, reg, config = env__visibility_w08_round2_fixes
    identity = _identity__visibility_w08_round2_fixes(reg)
    _publish__visibility_w08_round2_fixes(reg, "demo", identity, 42000)
    plan = _plan([_public_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: verifier,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] != "effective"
    assert entry["publicListening"] is False


# ---- W08-5 ------------------------------------------------------------------


def test_w08_5_listen_parsing_ipv6_and_remote_range_per_branch() -> None:
    assert _parse_listen("tcp/127.0.0.1:80") == "127.0.0.1:80"
    assert _parse_listen("tcp6/[0:0:0:0:0:0:0:1]:80") == "[::1]:80"
    assert _parse_listen("tcp4/0.0.0.0:443") == "0.0.0.0:443"
    assert _norm_addr("0:0:0:0:0:0:0:1", 80) == "[::1]:80"

    plan = _plan(
        [
            {
                "entry_id": "private:demo",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv6",
                "listen_host": "::1",
                "listen_port": 8443,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("a", "b"),
                "allowed_sources": ("192.168.1.0/24",),
            }
        ]
    )
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": {
                        "listen": ["tcp6/[0:0:0:0:0:0:0:1]:8443"],
                        "routes": [
                            {
                                "match": [{"remote_ip": {"ranges": ["192.168.1.0/24"]}}],
                                "handle": [
                                    {"match": [{"path": ["/a/*"]}], "handle": [
                                        {"handler": "vars", "lwa_instance_id": "demo", "lwa_instance_identity": "id-demo"},
                                        {"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:21001"}]},
                                    ]},
                                    {"match": [{"path": ["/a"]}], "handle": [{"handler": "static_response", "status_code": 308}]},
                                ],
                            },
                            {
                                "handle": [
                                    {"match": [{"path": ["/b/*"]}], "handle": [
                                        {"handler": "vars", "lwa_instance_id": "demo", "lwa_instance_identity": "id-demo"},
                                        {"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:21001"}]},
                                    ]},
                                    {"match": [{"path": ["/b"]}], "handle": [{"handler": "static_response", "status_code": 308}]},
                                ],
                            },
                        ],
                    }
                }
            }
        }
    }
    diag = runtime_config_diagnostics(actual, plan)
    assert diag["matched"] is False
    assert "来源限制" in diag["detail"]


def test_w08_5_listener_ownership_and_residual_wildcard(monkeypatch) -> None:
    import local_webpage_access.visibility_apply as apply_mod

    def fake_lsof(stdout: str):
        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")

        monkeypatch.setattr(apply_mod.shutil, "which", lambda name: "/usr/sbin/lsof")
        monkeypatch.setattr(apply_mod.subprocess, "run", fake_run)

    fake_lsof("p10\ncnginx\nn127.0.0.1:42000\n")
    assert gateway_listener_owned("127.0.0.1", 42000) is False
    fake_lsof("p11\nccaddy\nn127.0.0.1:42000\n")
    assert gateway_listener_owned("127.0.0.1", 42000) is True

    plan = _plan(
        [
            {
                "entry_id": "public:demo:42000",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42000,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": (),
            }
        ]
    )

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(apply_mod.socket, "create_connection", lambda *a, **k: _Conn())
    monkeypatch.setattr(apply_mod, "gateway_listener_owned", lambda h, p: False)
    assert _check_loopback_listeners(plan) == ["127.0.0.1:42000"]

    monkeypatch.setattr(
        apply_mod,
        "_lsof_listeners_for_port",
        lambda port: [
            {"pid": "1", "command": "docker-proxy", "host": "0.0.0.0", "port": port}
        ],
    )
    residual = _withdrawn_listeners_still_open(plan, plan, _plan([]))
    assert any("docker-proxy" in item for item in residual)


# ---- W08-7 ------------------------------------------------------------------


def test_w08_7_public_recommended_url_uses_route_protocol() -> None:
    urls = _recommended_urls(
        {
            "loopbackUrl": None,
            "routes": [
                {
                    "scope": "public",
                    "listenHost": "127.0.0.1",
                    "listenPort": 42000,
                    "protocol": "https",
                    "accessMode": "public",
                }
            ],
        }
    )
    assert urls[0]["url"].startswith("https://")
    assert urls[0]["note"].endswith("实际协议 https")
    assert not urls[0]["note"].endswith("实际协议 http")


def test_w08_7_failed_apply_with_mismatched_public_route_flags_possible_public(env__visibility_w08_round2_fixes) -> None:
    ws, reg, config = env__visibility_w08_round2_fixes
    identity = _identity__visibility_w08_round2_fixes(reg)
    _publish__visibility_w08_round2_fixes(reg, "demo", identity, 42000)
    # 清单中的公开路由与授权绑定端口不一致 → matching_route=False 但仍有公开路由
    plan = _plan([_public_route("demo", identity, 42001)])
    write_route_manifest(ws, plan)
    _write_state(ws, {"status": "rolled_back", "stage": "rolled_back", "error": "x"})
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
        host_port_checker=lambda *a, **k: True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "saved_not_effective"
    assert entry["possiblyPublic"] is True


def test_w08_7_doctor_false_platform_checkers_are_fail(env__visibility_w08_round2_fixes) -> None:
    ws, reg, config = env__visibility_w08_round2_fixes
    report = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        docker_checker=lambda: False,
        wsl_checker=lambda: False,
    )
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["docker_publish"]["status"] == "fail"
    assert checks["wsl_publish"]["status"] == "fail"


# ---- W08-6 ------------------------------------------------------------------


def test_w08_6_readonly_open_does_not_migrate_or_create_wal(tmp_path) -> None:
    ws = _workspace__visibility_w08_round2_fixes(tmp_path)
    ws.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ws.db_path))
    try:
        conn.execute(
            "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (1, 'seed')")
        conn.commit()
    finally:
        conn.close()
    reg = Registry(ws.db_path)
    reg.open_readonly(immutable=True)
    try:
        version = reg._fetchone("SELECT MAX(version) AS v FROM schema_version")["v"]
    finally:
        reg.close()
    assert version == 1
    assert not ws.db_path.with_name(ws.db_path.name + "-wal").exists()
    assert not ws.db_path.with_name(ws.db_path.name + "-shm").exists()


def test_w08_6_status_cli_new_model_does_not_sync_or_refresh_names(env__visibility_w08_round2_fixes, monkeypatch) -> None:
    from typer.testing import CliRunner

    import local_webpage_access.cli.status as status_cli
    import local_webpage_access.importer as importer
    import local_webpage_access.status as status_mod

    ws, reg, config = env__visibility_w08_round2_fixes
    reg.close()
    monkeypatch.setenv("LWA_WORKSPACE", str(ws.root))
    monkeypatch.setattr(
        status_mod, "sync_status", lambda *a, **k: pytest.fail("只读 status 不得 sync_status")
    )
    monkeypatch.setattr(
        importer,
        "refresh_display_name_from_homepage",
        lambda *a, **k: pytest.fail("只读 status 不得回写 manifest 名称"),
    )
    monkeypatch.setattr(status_cli, "open_workspace_registry", lambda: pytest.fail("不得写打开"))
    from local_webpage_access.cli import app

    result = CliRunner().invoke(app, ["--workspace", str(ws.root), "status"])
    assert result.exit_code == 0, result.output


# ---- merged from test_visibility_w08_round3_fixes.py ----

def _workspace__visibility_w08_round3_fixes(tmp_path: Path) -> Workspace:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    config_text = new_workspace_config_text().replace(
        "  version: 1\n",
        "  version: 1\n  lanNetworks:\n    - 192.168.1.0/24\n",
        1,
    )
    ws.config_path.write_text(config_text, encoding="utf-8")
    return ws


def _seed__visibility_w08_round3_fixes(reg: Registry, ws: Workspace, iid: str = "demo", port: int = 21001) -> None:
    m = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=port, enabled=True),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    m.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(m)
    ensure_instance_identity(reg, iid, default_private=["lan"])


@pytest.fixture()
def env__visibility_w08_round3_fixes(tmp_path: Path):
    ws = _workspace__visibility_w08_round3_fixes(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_w08_round3_fixes(reg, ws)
    yield ws, reg, load_config(ws)
    reg.close()


def _identity__visibility_w08_round3_fixes(reg: Registry, iid: str = "demo") -> str:
    return str(
        reg._fetchone(
            "SELECT identity FROM visibility_identities WHERE instance_id = ?", (iid,)
        )["identity"]
    )


def _publish__visibility_w08_round3_fixes(reg: Registry, iid: str, identity: str, port: int = 42000) -> None:
    reserve_resource(
        reg,
        port=port,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id=iid,
        instance_identity=identity,
        purpose="public",
        reason="test",
    )
    set_instance_policy(
        reg,
        iid,
        InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
        ),
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": port,
        },
    )


def _public_plan__visibility_w08_round3_fixes(identity: str, port: int = 42000, *, aliases: tuple[str, ...] = ()) -> object:
    return compile_route_plan(
        "ws",
        [
            {
                "entry_id": f"public:demo:{port}",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": port,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": aliases,
            }
        ],
    )


def _private_plan(identity: str) -> object:
    return compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": ("demo",),
                "allowed_sources": ("192.168.1.0/24",),
            }
        ],
    )


# ---- 1 ----------------------------------------------------------------------


def test_round3_revoking_public_and_private_not_effective_or_recommended(env__visibility_w08_round3_fixes) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    identity = _identity__visibility_w08_round3_fixes(reg)
    _publish__visibility_w08_round3_fixes(reg, "demo", identity)
    plan = _public_plan__visibility_w08_round3_fixes(identity)
    write_route_manifest(ws, plan)
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoking' WHERE scope = 'public'"
        )
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] != "effective"
    assert entry["status"] == "retracted_pending"
    assert entry["possiblyPublic"] is True
    assert all(not u["kind"].startswith("public") for u in entry["recommendedUrls"])

    # 私网 revoking：不得出现在 authorized.private 或推荐地址
    ws2 = _workspace__visibility_w08_round3_fixes(ws.root.parent / "ws-private")
    reg2 = Registry(ws2.db_path)
    reg2.open()
    try:
        _seed__visibility_w08_round3_fixes(reg2, ws2)
        ident2 = _identity__visibility_w08_round3_fixes(reg2)
        plan2 = _private_plan(ident2)
        write_route_manifest(ws2, plan2)
        with reg2.txn() as tx:
            tx.execute(
                "UPDATE visibility_grants SET status = 'revoking' WHERE scope = 'lan'"
            )
        snap2 = collect_visibility_snapshot(
            ws2,
            config=load_config(ws2),
            registry=reg2,
            runtime_loader=lambda: {"digest": plan2.digest()},
            listener_checker=lambda _p: True,
            gateway_running=True,
        )
        e2 = snap2["instances"]["demo"]
        assert e2["authorized"]["private"] == []
        assert all(u["kind"] == "loopback" for u in e2["recommendedUrls"])
    finally:
        reg2.close()


# ---- 2 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario",
    ["apply_unknown", "runtime_mismatch", "listener_missing"],
)
def test_round3_no_public_grant_anomalies_never_not_published(env__visibility_w08_round3_fixes, scenario) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    identity = _identity__visibility_w08_round3_fixes(reg)
    plan = _private_plan(identity)
    write_route_manifest(ws, plan)
    if scenario == "apply_unknown":
        _write_state(ws, {"status": "unknown", "stage": "rollback_failed", "block_reuse": True})
    def loader():
        return {"digest": "wrong" if scenario == "runtime_mismatch" else plan.digest()}

    def listener(_p):
        return scenario != "listener_missing"
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=loader,
        listener_checker=listener,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] != "not_published"
    assert entry["status"] == "unknown"
    assert entry["possiblyPublic"] is True


def test_round3_revoked_with_apply_unknown_is_unknown(env__visibility_w08_round3_fixes) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    identity = _identity__visibility_w08_round3_fixes(reg)
    _publish__visibility_w08_round3_fixes(reg, "demo", identity)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    _write_state(ws, {"status": "unknown", "stage": "rollback_failed", "block_reuse": True})
    snap = collect_visibility_snapshot(
        ws, config=config, registry=reg, runtime_loader=lambda: {"digest": "x"}
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "unknown"
    assert entry["possiblyPublic"] is True


# ---- 3 ----------------------------------------------------------------------


def test_round3_deleted_instance_and_recreated_orphan_routes_stay_visible(env__visibility_w08_round3_fixes) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    identity = _identity__visibility_w08_round3_fixes(reg)
    _publish__visibility_w08_round3_fixes(reg, "demo", identity)
    plan = _public_plan__visibility_w08_round3_fixes(identity)
    write_route_manifest(ws, plan)
    reg.delete_instance("demo")
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert snap["routePlan"]["routeCount"] == 1
    assert "demo" in snap["instances"]
    entry = snap["instances"]["demo"]
    assert entry["status"] != "not_published"
    assert entry["possiblyPublic"] is True
    assert any(r["port"] == 42000 for r in snap["reservations"])

    # 同名重建：旧身份路由与旧保留不得从快照消失
    ws2 = _workspace__visibility_w08_round3_fixes(ws.root.parent / "ws-recreate")
    reg2 = Registry(ws2.db_path)
    reg2.open()
    try:
        _seed__visibility_w08_round3_fixes(reg2, ws2)
        old_identity = _identity__visibility_w08_round3_fixes(reg2)
        _publish__visibility_w08_round3_fixes(reg2, "demo", old_identity, 42100)
        plan2 = _public_plan__visibility_w08_round3_fixes(old_identity, 42100)
        write_route_manifest(ws2, plan2)
        retire_instance_identity(reg2, "demo", state="deleted")
        # 模拟同名重建：identity 行被新身份替换
        with reg2.txn() as tx:
            tx.execute("DELETE FROM visibility_identities WHERE instance_id = 'demo'")
        new_identity = ensure_instance_identity(reg2, "demo", default_private=["lan"])["identity"]
        assert new_identity != old_identity
        snap2 = collect_visibility_snapshot(
            ws2,
            config=load_config(ws2),
            registry=reg2,
            runtime_loader=lambda: {"digest": plan2.digest()},
            listener_checker=lambda _p: True,
            gateway_running=True,
        )
        assert snap2["orphanRoutes"], snap2
        assert snap2["orphanReservations"], snap2
        orphans = [e for e in snap2["instances"].values() if e.get("orphan")]
        assert orphans and all(e["possiblyPublic"] for e in orphans)
    finally:
        reg2.close()


# ---- 4 ----------------------------------------------------------------------


def test_round3_manager_and_agent_share_probes(env__visibility_w08_round3_fixes, monkeypatch) -> None:
    import local_webpage_access.manager_visibility_routes as mgr_routes
    import local_webpage_access.visibility_agent as agent_mod
    import local_webpage_access.visibility_status as status_mod

    ws, reg, config = env__visibility_w08_round3_fixes
    sentinel = {"runtime_loader": object(), "listener_checker": object(), "host_ports": {"demo": 21001}, "host_port_checker": object(), "gateway_running": True}
    monkeypatch.setattr(status_mod, "build_visibility_probes", lambda *a, **k: sentinel)
    captured: list[dict] = []

    def fake_collect(*args, **kwargs):
        captured.append(kwargs)
        return {"instances": {}, "notes": []}

    monkeypatch.setattr(status_mod, "collect_visibility_snapshot", fake_collect)

    agent_mod.redacted_visibility_snapshot(ws, config, reg)
    assert captured[-1]["runtime_loader"] is sentinel["runtime_loader"]
    assert captured[-1]["listener_checker"] is sentinel["listener_checker"]
    assert captured[-1]["host_ports"] == {"demo": 21001}

    assert callable(mgr_routes.register_visibility_routes)
    assert "build_visibility_probes" in open(mgr_routes.__file__, encoding="utf-8").read()


# ---- 5 ----------------------------------------------------------------------


def test_round3_load_runtime_config_bypasses_env_proxy(env__visibility_w08_round3_fixes, monkeypatch) -> None:
    from local_webpage_access.visibility_apply import _load_runtime_config

    ws, reg, config = env__visibility_w08_round3_fixes
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = b'{"apps": {}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")

    class Gateway:
        def _admin_base_url(self):
            return f"http://127.0.0.1:{port}"

    try:
        data = _load_runtime_config(Gateway())
        assert data == {"apps": {}}
        assert hits == ["/config/"]
    finally:
        server.shutdown()
        server.server_close()


# ---- 6 ----------------------------------------------------------------------


def test_round3_snapshot_redacts_tokens_and_workspace_paths(env__visibility_w08_round3_fixes) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    identity = _identity__visibility_w08_round3_fixes(reg)
    _publish__visibility_w08_round3_fixes(reg, "demo", identity)
    plan = _public_plan__visibility_w08_round3_fixes(identity)
    write_route_manifest(ws, plan)
    secret = "Bearer abcdefghijklmnop123456"
    env_path = str(ws.root / ".env")
    _write_state(
        ws,
        {
            "status": "rolled_back",
            "stage": "rolled_back",
            "error": f"{secret} path={env_path}",
            "block_reuse": False,
        },
    )
    create_operation(
        reg,
        operation_id="op-secret",
        kind="visibility.set",
        payload={"requested": {"public": {"mode": "loopback"}}},
        instance_id="demo",
        instance_identity=identity,
        stage="failed",
        status="failed",
    )
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_operations SET error_json = ? WHERE operation_id = 'op-secret'",
            (json.dumps({"message": f"{secret} {env_path}"}),),
        )
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: (_ for _ in ()).throw(RuntimeError(f"boom {secret} {env_path}")),
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    text = json.dumps(snap, ensure_ascii=False)
    assert secret not in text
    assert env_path not in text
    assert str(ws.root) not in text
    inst_snap = instance_visibility_snapshot(
        reg, "demo", manifest_plan=plan, workspace=ws, config=config
    )
    assert secret not in json.dumps(inst_snap, ensure_ascii=False)
    report = visibility_doctor_checks(ws, config=config, registry=reg, runtime_loader=lambda: {"digest": plan.digest()}, listener_checker=lambda _p: True)
    assert secret not in json.dumps(report, ensure_ascii=False)
    assert env_path not in json.dumps(report, ensure_ascii=False)


# ---- 7 ----------------------------------------------------------------------


def test_round3_doctor_listener_result_normalization(env__visibility_w08_round3_fixes, monkeypatch) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    identity = _identity__visibility_w08_round3_fixes(reg)
    plan = _private_plan(identity)
    write_route_manifest(ws, plan)

    def doctor_with(checker):
        monkeypatch.setattr(
            "local_webpage_access.visibility_status.build_visibility_probes",
            lambda *a, **k: {
                "runtime_loader": lambda: {"digest": plan.digest()},
                "listener_checker": checker,
                "host_ports": {"demo": 21001},
                "host_port_checker": None,
                "gateway_running": True,
                "docker_checker": None,
                "wsl_checker": None,
            },
        )
        report = visibility_doctor_checks(ws, config=config, registry=reg)
        return {c["name"]: c for c in report["checks"]}["listeners"]["status"]

    assert doctor_with(lambda _p: False) == "fail"
    assert doctor_with(lambda _p: None) == "unknown"
    assert doctor_with(lambda _p: []) == "ok"
    assert doctor_with(lambda _p: ["192.168.1.10:8443"]) == "fail"
    assert doctor_with(lambda _p: 123) == "unknown"
    # 直接传入非可调用核验结果也必须按同样语义处理
    for direct, expected in ((False, "fail"), ([], "ok"), (["192.168.1.10:8443"], "fail")):
        report = visibility_doctor_checks(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=direct,
        )
        checks = {c["name"]: c for c in report["checks"]}
        assert checks["listeners"]["status"] == expected, (direct, checks["listeners"])


# ---- 8 ----------------------------------------------------------------------


def test_round3_private_url_only_when_runtime_and_listener_verified(env__visibility_w08_round3_fixes) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    identity = _identity__visibility_w08_round3_fixes(reg)
    plan = _private_plan(identity)
    write_route_manifest(ws, plan)

    # runtime mismatch → 不推荐私网地址
    snap_bad = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": "wrong"},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert all(
        not u["kind"].startswith("private") for u in snap_bad["instances"]["demo"]["recommendedUrls"]
    )

    # listener missing → 不推荐私网地址
    snap_missing = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: False,
        gateway_running=True,
    )
    assert all(
        not u["kind"].startswith("private")
        for u in snap_missing["instances"]["demo"]["recommendedUrls"]
    )

    # 两者核实 → 推荐私网地址
    snap_ok = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    kinds = [u["kind"] for u in snap_ok["instances"]["demo"]["recommendedUrls"]]
    assert "private-lan" in kinds


# ---- 9 ----------------------------------------------------------------------


def test_round3_public_alias_recommended_url_includes_alias_path(env__visibility_w08_round3_fixes) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    identity = _identity__visibility_w08_round3_fixes(reg)
    _publish__visibility_w08_round3_fixes(reg, "demo", identity)
    plan = _public_plan__visibility_w08_round3_fixes(identity, aliases=("demo",))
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
    assert entry["status"] == "effective", entry["reason"]
    pub = [u for u in entry["recommendedUrls"] if u["kind"] == "public-loopback"]
    assert pub and pub[0]["url"] == "http://127.0.0.1:42000/demo/"
    assert "根路径 / 返回 404" in pub[0]["note"]


# ---- 11 ---------------------------------------------------------------------


def test_round3_doctor_reservations_normal_active_vs_orphan(env__visibility_w08_round3_fixes) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    identity = _identity__visibility_w08_round3_fixes(reg)
    _publish__visibility_w08_round3_fixes(reg, "demo", identity)
    plan = _public_plan__visibility_w08_round3_fixes(identity)
    write_route_manifest(ws, plan)
    report = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
    )
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["reservations"]["status"] == "ok"

    # 授权撤销但保留未释放 → 异常保留 warn
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    report2 = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
    )
    checks2 = {c["name"]: c for c in report2["checks"]}
    assert checks2["reservations"]["status"] == "warn"


# ---- 12 ---------------------------------------------------------------------


def test_round3_runtime_and_listener_probed_once_for_multiple_instances(env__visibility_w08_round3_fixes) -> None:
    ws, reg, config = env__visibility_w08_round3_fixes
    _seed__visibility_w08_round3_fixes(reg, ws, "other", port=21002)
    i1 = _identity__visibility_w08_round3_fixes(reg, "demo")
    i2 = _identity__visibility_w08_round3_fixes(reg, "other")
    _publish__visibility_w08_round3_fixes(reg, "demo", i1, 42000)
    _publish__visibility_w08_round3_fixes(reg, "other", i2, 42001)
    # 直接用两条公开路由构造计划
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo:42000",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42000,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": i1,
                "aliases": (),
            },
            {
                "entry_id": "public:other:42001",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42001,
                "protocol": "http",
                "upstream_port": 21002,
                "instance_id": "other",
                "instance_identity": i2,
                "aliases": (),
            },
        ],
    )
    write_route_manifest(ws, plan)
    counts = {"runtime": 0, "listener": 0}

    def loader():
        counts["runtime"] += 1
        return {"digest": plan.digest()}

    def listener(_plan):
        counts["listener"] += 1
        return True

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=loader,
        listener_checker=listener,
        gateway_running=True,
    )
    assert counts == {"runtime": 1, "listener": 1}
    assert snap["instances"]["demo"]["status"] == "effective"
    assert snap["instances"]["other"]["status"] == "effective"


# ---- merged from test_visibility_w08_round4_fixes.py ----

def _workspace__visibility_w08_round4_fixes(tmp_path: Path, *, container: bool = False) -> Workspace:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    return ws


def _seed__visibility_w08_round4_fixes(
    reg: Registry,
    ws: Workspace,
    iid: str = "demo",
    port: int = 21001,
    *,
    container: bool = False,
) -> None:
    if container:
        m = InstanceManifest(
            id=iid,
            name=iid,
            version="1",
            kind=Kind.PYTHON,
            runtime=Runtime.DOCKER_COMPOSE,
            servingMode=ServingMode.CONTAINER,
            resourceProfile=ResourceProfile.TINY,
            container=ContainerConfig(
                projectName=f"lwa-{iid}",
                internalPort=8000,
                hostPort=port,
                composePath="docker/compose.yaml",
                dockerfilePath="docker/Dockerfile",
            ),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
    else:
        m = InstanceManifest(
            id=iid,
            name=iid,
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=port, enabled=True),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
    m.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(m)
    ensure_instance_identity(reg, iid, default_private=["lan"])


@pytest.fixture()
def env__visibility_w08_round4_fixes(tmp_path: Path):
    ws = _workspace__visibility_w08_round4_fixes(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_w08_round4_fixes(reg, ws)
    yield ws, reg, load_config(ws)
    reg.close()


def _identity__visibility_w08_round4_fixes(reg: Registry, iid: str = "demo") -> str:
    return str(
        reg._fetchone(
            "SELECT identity FROM visibility_identities WHERE instance_id = ?", (iid,)
        )["identity"]
    )


def _publish__visibility_w08_round4_fixes(reg: Registry, iid: str, identity: str, port: int = 42000) -> None:
    reserve_resource(
        reg,
        port=port,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id=iid,
        instance_identity=identity,
        purpose="public",
        reason="test",
    )
    set_instance_policy(
        reg,
        iid,
        InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
        ),
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": port,
        },
    )


def _route(iid: str, identity: str, port: int = 42000, **overrides) -> dict:
    route = {
        "entry_id": f"public:{iid}:{port}",
        "workspace_id": "ws",
        "scope": "public",
        "access_mode": "loopback",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": port,
        "protocol": "http",
        "upstream_port": 21001,
        "instance_id": iid,
        "instance_identity": identity,
        "aliases": (),
    }
    route.update(overrides)
    return route


def _plan__visibility_w08_round4_fixes(routes: list[dict]) -> object:
    return compile_route_plan("ws", _with_default_private_sources(routes))


def _revoke_public_grant(reg: Registry, identity: str) -> None:
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoked', updated_at = '2026-12-18T00:00:00Z' "
            "WHERE instance_identity = ? AND scope = 'public'",
            (identity,),
        )


def _release_port(reg: Registry, port: int) -> None:
    release_reservation(
        reg,
        port=port,
        address_family="ipv4",
        listen_host="127.0.0.1",
        verified_clear=True,
        confirmed_by="tester",
        release_reason="test retraction",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "confirmed_removed",
        },
    )


# ---- P1 1: W08-B01.1 --------------------------------------------------------


def test_round4_b01_structured_listener_unknown_is_not_effective(env__visibility_w08_round4_fixes) -> None:
    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    _publish__visibility_w08_round4_fixes(reg, "demo", identity, 42000)
    plan = _plan__visibility_w08_round4_fixes([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    for result in (
        {"status": "unknown", "missing": [], "results": {"42000": "unknown"}},
        {"status": "unknown", "missing": [], "results": {"127.0.0.1:42000": "unknown"}},
    ):
        snap = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=lambda _p, r=result: r,
            gateway_running=True,
        )
        entry = snap["instances"]["demo"]
        assert entry["status"] != "effective"
        assert entry["publicListening"] is False
        assert entry["listeners"]["status"] == "unknown"


# ---- P1 2/3: W08-B02.1 / B02.2 ----------------------------------------------


def test_round4_b02_listener_timeout_is_unknown_not_closed(env__visibility_w08_round4_fixes, monkeypatch) -> None:
    import socket

    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    _publish__visibility_w08_round4_fixes(reg, "demo", identity, 42000)
    plan = _plan__visibility_w08_round4_fixes([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)

    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    checker = _make_socket_listener_checker(timeout=0.01)
    result = checker(plan)
    assert result["status"] == "unknown"
    assert result["missing"] == []
    assert result["results"]["127.0.0.1:42000"] == "unknown"

    empty_plan = _plan__visibility_w08_round4_fixes([])
    write_route_manifest(ws, empty_plan)
    _revoke_public_grant(reg, identity)
    _release_port(reg, 42000)
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": empty_plan.digest()},
        listener_checker=result,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "retracted_pending"
    assert entry["possiblyPublic"] is True


def test_round4_b02_public_reservation_keeps_risk_until_released(env__visibility_w08_round4_fixes) -> None:
    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    _publish__visibility_w08_round4_fixes(reg, "demo", identity, 42000)
    empty_plan = _plan__visibility_w08_round4_fixes([])
    write_route_manifest(ws, empty_plan)
    _revoke_public_grant(reg, identity)

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": empty_plan.digest()},
        listener_checker=lambda _p: ["127.0.0.1:42000"],
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "retracted_reserved"
    assert entry["statusLabel"] == "已撤回，待释放保留"
    assert entry["possiblyPublic"] is False
    assert "资源保留" in entry["reason"]

    _release_port(reg, 42000)
    snap2 = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": empty_plan.digest()},
        listener_checker=lambda _p: ["127.0.0.1:42000"],
        gateway_running=True,
    )
    entry2 = snap2["instances"]["demo"]
    assert entry2["status"] == "retracted"
    assert entry2["possiblyPublic"] is False


# ---- P1 4: W08-B03.1 --------------------------------------------------------


def test_round4_b03_cli_access_status_uses_unified_probes(env__visibility_w08_round4_fixes, monkeypatch) -> None:
    from typer.testing import CliRunner

    import local_webpage_access.visibility_status as status_mod
    from local_webpage_access.cli import app

    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    _publish__visibility_w08_round4_fixes(reg, "demo", identity, 42000)
    plan = _plan__visibility_w08_round4_fixes([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    sentinel = {
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": lambda _p: True,
        "host_ports": {"demo": 21001},
        "host_port_checker": lambda _iid, _port: False,
        "gateway_running": True,
        "docker_checker": None,
        "wsl_checker": None,
    }
    monkeypatch.setattr(status_mod, "build_visibility_probes", lambda *a, **k: sentinel)
    monkeypatch.setattr(
        "local_webpage_access.paths.require_workspace", lambda *a, **k: ws
    )
    result = CliRunner().invoke(app, ["access", "show", "demo", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "saved_not_effective"
    assert payload["hostPort"]["status"] == "missing"
    assert payload["recommendedUrls"] == []


# ---- P1 5: W08-B06.1 --------------------------------------------------------


def test_round4_b06_local_management_backend_not_in_tls_startup_gate(
    tmp_path, monkeypatch
) -> None:
    import urllib.error

    import local_webpage_access.probe as probe_mod
    from local_webpage_access.gateway_service import (
        verify_tls_entries,
        verify_tls_entries_report,
    )

    text = new_workspace_config_text().replace("gatewayTls: off", "gatewayTls: internal")
    ws = _workspace__visibility_w08_round4_fixes(tmp_path)
    ws.config_path.write_text(text, encoding="utf-8")
    config = load_config(ws)
    plan = _plan__visibility_w08_round4_fixes(
        [
            _route(
                "demo",
                "id-demo",
                8443,
                scope="private",
                access_mode="lan",
                listen_host="10.0.0.5",
                protocol="https",
                tls="internal",
                tls_names=("10.0.0.5",),
                aliases=("demo",),
            )
        ]
    )
    write_route_manifest(ws, plan)

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    calls: list[str] = []

    def fake_urlopen(url, *args, **kwargs):
        calls.append(url)
        if url.startswith("http://127.0.0.1:17800"):
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        return _Resp()

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    assert verify_tls_entries(ws, config, attempts=1, timeout=0.1, retry_delay=0) is None
    assert all("127.0.0.1:17800" not in url for url in calls)
    report = verify_tls_entries_report(
        ws, config, attempts=1, timeout=0.1, retry_delay=0
    )
    assert report["application"]["status"] == "ok"
    assert report["localManagement"]["status"] == "fail"
    assert report["localManagement"]["errors"]
    assert any("127.0.0.1:17800" in url for url in calls)


# ---- P2 6: W08-B03.2 --------------------------------------------------------


def test_round4_b03_docker_all_mappings_and_missing_address_unknown(
    tmp_path, monkeypatch
) -> None:
    from local_webpage_access import docker_runtime as dr_mod
    from local_webpage_access.visibility_status import _make_docker_visibility_checker

    ws = _workspace__visibility_w08_round4_fixes(tmp_path, container=True)
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_w08_round4_fixes(reg, ws, container=True)
    config = load_config(ws)
    try:
        checker = _make_docker_visibility_checker(ws, config, reg)
        monkeypatch.setattr(dr_mod.DockerRuntime, "is_available", staticmethod(lambda: True))

        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={"Publishers": [{"URL": "", "PublishedPort": 18080, "TargetPort": 8000}]},
                ports=[],
            ),
        )
        result = checker()
        assert result["status"] == "unknown"
        assert "缺少" in result["detail"]

        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={},
                ports=["127.0.0.1:18080->8000/tcp, 0.0.0.0:18081->8001/tcp"],
            ),
        )
        result2 = checker()
        assert result2["status"] == "fail"
        assert any("18081" in issue for issue in result2["issues"])
    finally:
        reg.close()


# ---- P2 7: W08-B03.3 --------------------------------------------------------


def test_round4_b03_wsl_portproxy_unknown_returns_unknown(env__visibility_w08_round4_fixes, monkeypatch) -> None:
    import local_webpage_access.wsl_network as wsl_mod
    from local_webpage_access.visibility_status import _make_wsl_visibility_checker

    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    plan = _plan__visibility_w08_round4_fixes([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    fake_snapshot = types.SimpleNamespace(
        portproxy_rules=[],
        networking_mode="nat",
        capabilities={"portproxy": types.SimpleNamespace(status="unknown")},
    )
    monkeypatch.setattr(
        wsl_mod, "collect_wsl_network_snapshot", lambda: fake_snapshot
    )
    checker = _make_wsl_visibility_checker(ws, config, reg)
    result = checker()
    assert result["status"] == "unknown"
    assert "portproxy" in result["detail"]


# ---- P2 8: W08-B04.1 --------------------------------------------------------


def test_round4_b04_operations_filtered_per_instance_before_limit(env__visibility_w08_round4_fixes) -> None:
    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    _publish__visibility_w08_round4_fixes(reg, "demo", identity, 42000)
    plan = _plan__visibility_w08_round4_fixes([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    old_op = create_operation(
        reg,
        operation_id="op-demo-running-old",
        kind="visibility.set",
        payload={"requested": {}},
        instance_id="demo",
        instance_identity=identity,
        stage="applying",
        status="running",
    )
    for index in range(501):
        create_operation(
            reg,
            operation_id=f"op-other-{index:04d}",
            kind="visibility.set",
            payload={"requested": {}},
            instance_id="other",
            instance_identity=None,
            stage="done",
            status="succeeded",
        )
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
        instance_id="demo",
    )
    op_ids = {op.get("operationId") for op in snap["recentOperations"]}
    assert old_op.get("operation_id") in op_ids
    assert "op-demo-running-old" in snap["unfinishedOperations"]
    full = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert "op-demo-running-old" in full["unfinishedOperations"]


# ---- P2 9/10: W08-B05.1 / B05.2 ---------------------------------------------


def test_round4_b05_status_only_shows_verified_private_urls_and_tailscale_fallback(
    env__visibility_w08_round4_fixes, monkeypatch
) -> None:
    import local_webpage_access.status as status_mod
    import local_webpage_access.visibility_status as vis_mod
    from local_webpage_access.status import all_statuses, instance_status

    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["tailscale"], public=None))
    plan = _plan__visibility_w08_round4_fixes(
        [
            {
                "entry_id": "private:demo:ts",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv4",
                "listen_host": "100.64.0.5",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": (),
            }
        ]
    )
    write_route_manifest(ws, plan)

    stopped = {
        "runtime_loader": None,
        "listener_checker": None,
        "host_ports": {"demo": 21001},
        "host_port_checker": None,
        "gateway_running": False,
        "docker_checker": None,
        "wsl_checker": None,
    }
    monkeypatch.setattr(vis_mod, "build_visibility_probes", lambda *a, **k: stopped)
    st_stopped = instance_status(ws, config, reg, "demo")
    assert st_stopped.lan_url is None
    assert st_stopped.route_url is None

    verified = {
        **stopped,
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": lambda _p: True,
        "gateway_running": True,
        "host_port_checker": lambda *_a: True,
    }
    monkeypatch.setattr(vis_mod, "build_visibility_probes", lambda *a, **k: verified)
    st_ok = instance_status(ws, config, reg, "demo")
    assert st_ok.lan_url is None
    assert st_ok.route_url is not None
    assert "100.64.0.5:8443" in st_ok.route_url
    statuses = all_statuses(ws, config, reg, refresh_names=False)
    assert statuses[0].route_url == st_ok.route_url
    assert hasattr(status_mod, "instance_status")


def test_round4_b05_backend_down_removes_recommended_urls(env__visibility_w08_round4_fixes) -> None:
    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    _publish__visibility_w08_round4_fixes(reg, "demo", identity, 42000)
    plan = _plan__visibility_w08_round4_fixes([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        host_ports={"demo": 21001},
        host_port_checker=lambda _iid, _port: False,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["recommendedUrls"] == []
    assert entry["status"] == "saved_not_effective"
    assert "未监听" in entry["reason"]
    assert any("未监听" in w for w in entry["addressWarnings"])


# ---- P2 11: W08-B07.1 -------------------------------------------------------


def test_round4_b07_residual_closed_port_does_not_pollute_required_listeners(
    env__visibility_w08_round4_fixes, monkeypatch
) -> None:
    ws, reg, config = env__visibility_w08_round4_fixes
    _seed__visibility_w08_round4_fixes(reg, ws, "other", port=21002)
    demo_identity = _identity__visibility_w08_round4_fixes(reg, "demo")
    other_identity = _identity__visibility_w08_round4_fixes(reg, "other")
    _publish__visibility_w08_round4_fixes(reg, "demo", demo_identity, 42000)
    _publish__visibility_w08_round4_fixes(reg, "other", other_identity, 42001)
    _revoke_public_grant(reg, demo_identity)
    _release_port(reg, 42000)
    plan = _plan__visibility_w08_round4_fixes([_route("other", other_identity, 42001, upstream_port=21002)])
    write_route_manifest(ws, plan)

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: ["127.0.0.1:42000"],
        host_ports={"demo": 21001, "other": 21002},
        host_port_checker=lambda *_a: True,
        gateway_running=True,
    )
    assert snap["listeners"]["status"] == "ok"
    assert "127.0.0.1:42000" in snap["listeners"]["residualEndpoints"]
    assert snap["instances"]["other"]["status"] == "effective"
    assert snap["instances"]["demo"]["status"] == "retracted"

    monkeypatch.setattr(
        "local_webpage_access.visibility_status.build_visibility_probes",
        lambda *a, **k: {
            "runtime_loader": lambda: {"digest": plan.digest()},
            "listener_checker": lambda _p: ["127.0.0.1:42000"],
            "host_ports": {"demo": 21001, "other": 21002},
            "host_port_checker": lambda *_a: True,
            "gateway_running": True,
            "docker_checker": None,
            "wsl_checker": None,
        },
    )
    report = visibility_doctor_checks(ws, config=config, registry=reg)
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["listeners"]["status"] == "ok"
    assert checks["visibility_instance:other"]["status"] == "ok"


# ---- P2 12: W08-B07.2 -------------------------------------------------------


def test_round4_b07_reuses_listener_endpoint_evidence_for_host_port(env__visibility_w08_round4_fixes) -> None:
    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    plan = _plan__visibility_w08_round4_fixes(
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 21001,
                "protocol": "http",
                "upstream_port": 21009,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": (),
            }
        ]
    )
    write_route_manifest(ws, plan)
    host_port_calls = 0

    def host_checker(_iid, _port):
        nonlocal host_port_calls
        host_port_calls += 1
        return True

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        host_ports={"demo": 21001},
        host_port_checker=host_checker,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert host_port_calls == 0
    assert entry["hostPort"]["status"] == "ok"
    assert "复用" in entry["hostPort"]["detail"]


# ---- P2 13: W08-B07.3 -------------------------------------------------------


def test_round4_b07_missing_tls_subject_attributed_to_listener(env__visibility_w08_round4_fixes) -> None:
    from local_webpage_access.visibility_apply import (
        _structured_runtime_diagnostics,
        render_plan_config,
    )

    ws, reg, config = env__visibility_w08_round4_fixes
    identity = _identity__visibility_w08_round4_fixes(reg)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    plan = _plan__visibility_w08_round4_fixes(
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("192.168.1.10",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": ("demo",),
            }
        ]
    )
    write_route_manifest(ws, plan)
    rendered = render_plan_config(plan)
    if not rendered or ":" not in rendered:
        pytest.skip("无法渲染测试配置")
    # 构造结构化运行配置（Caddy adapt 若可用则使用真实结构）。
    caddy = subprocess.run
    _ = caddy
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": {
                        "listen": ["192.168.1.10:8443"],
                        "routes": [
                            {
                                "match": [{"path": ["/demo/*"]}],
                                "handle": [
                                    {
                                        "handler": "vars",
                                        "lwa_instance_id": "demo",
                                        "lwa_instance_identity": identity,
                                    },
                                    {
                                        "handler": "reverse_proxy",
                                        "upstreams": [{"dial": "127.0.0.1:21001"}],
                                    },
                                ],
                            }
                        ],
                    }
                }
            },
            "tls": {
                "automation": {
                    "policies": [
                        {
                            "subjects": ["wrong.example"],
                            "issuers": [{"module": "internal"}],
                        }
                    ]
                }
            },
        }
    }
    diag = _structured_runtime_diagnostics(actual, plan)
    assert diag["matched"] is False
    listener = diag["listeners"]["192.168.1.10:8443"]
    assert listener["matched"] is False
    assert "TLS internal" in listener["detail"]
    assert "192.168.1.10" in listener["detail"]

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: actual,
        listener_checker=lambda _p: True,
        host_ports={"demo": 21001},
        host_port_checker=lambda *_a: True,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["runtimeConfig"]["status"] == "mismatch"
    assert all("192.168.1.10" not in u["url"] for u in entry["recommendedUrls"])


# ---- P2 14: W08-B07.4 -------------------------------------------------------


def test_round4_b07_gateway_listener_owned_matches_address_family_and_wildcard(
    monkeypatch,
) -> None:
    import local_webpage_access.visibility_apply as apply_mod

    def fake_lsof(stdout: str):
        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")

        monkeypatch.setattr(apply_mod.shutil, "which", lambda name: "/usr/sbin/lsof")
        monkeypatch.setattr(apply_mod.subprocess, "run", fake_run)

    fake_lsof(
        "p10\nccaddy\nn127.0.0.1:8443\n"
        "p11\ncpython\nn192.168.1.10:8443\n"
    )
    assert apply_mod.gateway_listener_owned("127.0.0.1", 8443) is True
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is False
    assert apply_mod.gateway_listener_owned("10.0.0.1", 8443) is None

    # W08-B07.4：通配监听必须结合 lsof -Fpcnt 的 tIPv4/tIPv6 判定地址族。
    fake_lsof("p20\nccaddy\nf3\ntIPv4\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is True
    assert apply_mod.gateway_listener_owned("::1", 8443) is None

    fake_lsof("p25\nccaddy\nf3\ntIPv6\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("::1", 8443) is True
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is None

    # 缺少地址族类型时无法确认覆盖范围，必须返回未知。
    fake_lsof("p27\nccaddy\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is None
    assert apply_mod.gateway_listener_owned("::1", 8443) is None

    fake_lsof("p30\nccaddy\nn[::]:8443\n")
    assert apply_mod.gateway_listener_owned("::1", 8443) is True
    assert apply_mod.gateway_listener_owned("127.0.0.1", 8443) is None


# ---- merged from test_visibility_w08_round5_fixes.py ----

def _plan__visibility_w08_round5_fixes(host: str = "127.0.0.1", port: int = 42000):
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
    plan = _plan__visibility_w08_round5_fixes()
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
    attempted = _plan__visibility_w08_round5_fixes("127.0.0.1", 42000)
    rollback = _plan__visibility_w08_round5_fixes("127.0.0.1", 42001)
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
    assert result["visibility_private_urls"] == {"tailscale": "https://100.64.0.8:8443/demo/"}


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


def test_helpers_tailscale_rewrite_checks_visibility_scope() -> None:
    text = (
        Path(__file__).resolve().parents[2]
        / "src/local_webpage_access/manager_static/helpers.js"
    ).read_text(encoding="utf-8")
    assert "visibilityPrivateScopes" in text
    assert "visibilityPrivateUrls" in text


# ---- merged from test_visibility_w08_round6_fixes.py ----

def _seed__visibility_w08_round6_fixes(reg: Registry, ws: Workspace, iid: str, port: int) -> str:
    m = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=port, enabled=True),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    m.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(m)
    ensure_instance_identity(reg, iid, default_private=["lan"])
    return str(
        reg._fetchone(
            "SELECT identity FROM visibility_identities WHERE instance_id = ?", (iid,)
        )["identity"]
    )


def _private_route(
    iid: str,
    identity: str,
    port: int,
    *,
    protocol: str = "http",
    host: str = "192.168.1.10",
) -> dict:
    route = {
        "entry_id": f"private:{iid}:lan",
        "workspace_id": "ws",
        "scope": "private",
        "access_mode": "lan",
        "address_family": "ipv4",
        "listen_host": host,
        "listen_port": port,
        "protocol": protocol,
        "upstream_port": 21001,
        "instance_id": iid,
        "instance_identity": identity,
        "aliases": (iid,),
        "allowed_sources": ("192.168.1.0/24",),
    }
    if protocol == "https":
        route.update({"tls": "internal", "tls_names": (host,)})
    return route


def _server(
    host: str,
    port: int,
    iid: str,
    identity: str,
    *,
    tls: bool = False,
    allowed_sources: tuple[str, ...] = ("192.168.1.0/24",),
) -> dict:
    source_match = {"ranges": list(allowed_sources)} if allowed_sources else None
    first_match: dict = {"path": [f"/{iid}"]}
    proxy_match: dict = {"path": [f"/{iid}/*"]}
    if source_match is not None:
        first_match["remote_ip"] = dict(source_match)
        proxy_match["remote_ip"] = dict(source_match)
    server = {
        "listen": [f"{host}:{port}"],
        "routes": [
            {
                "match": [first_match],
                "handle": [{"handler": "static_response", "status_code": 308}],
            },
            {
                "match": [proxy_match],
                "handle": [
                    {
                        "handler": "vars",
                        "lwa_instance_id": iid,
                        "lwa_instance_identity": identity,
                    },
                    {
                        "handler": "reverse_proxy",
                        "upstreams": [{"dial": "127.0.0.1:21001"}],
                    },
                ],
            },
        ],
    }
    if tls:
        server["tls_connection_policies"] = [{}]
    return server


def test_w08_b07_history_retracted_port_does_not_pollute_other_instance(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        demo_id = _seed__visibility_w08_round6_fixes(reg, ws, "demo", 21001)
        other_id = _seed__visibility_w08_round6_fixes(reg, ws, "other", 21002)
        # demo 曾发布公网 42000，随后撤回授权并释放端口，且端口已关闭。
        reserve_resource(
            reg,
            port=42000,
            address_family="ipv4",
            listen_host="127.0.0.1",
            instance_id="demo",
            instance_identity=demo_id,
            purpose="public",
            reason="test",
        )
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
            ),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42000,
            },
        )
        with reg.txn() as tx:
            tx.execute(
                "UPDATE visibility_grants SET status = 'revoked', updated_at = '2026-12-18T00:00:00Z' "
                "WHERE instance_identity = ? AND scope = 'public'",
                (demo_id,),
            )
        release_reservation(
            reg,
            port=42000,
            address_family="ipv4",
            listen_host="127.0.0.1",
            verified_clear=True,
            confirmed_by="tester",
            release_reason="test retraction",
            release_evidence={
                "active_connections": 0,
                "backend_clear": True,
                "external_mapping": "confirmed_removed",
            },
        )
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
        set_instance_policy(reg, "other", InstanceVisibilityPolicy(private=["lan"], public=None))
        plan = compile_route_plan(
            "ws",
            [
                _private_route("demo", demo_id, 18080),
                _private_route("other", other_id, 18081),
            ],
        )
        write_route_manifest(ws, plan)
        actual = {
            "apps": {
                "http": {
                    "servers": {
                        "srv0": _server("192.168.1.10", 18080, "demo", demo_id),
                        "srv1": _server("192.168.1.10", 18081, "other", other_id),
                    }
                }
            }
        }
        listener_result = {
            "192.168.1.10:18080": "ok",
            "192.168.1.10:18081": "ok",
            "127.0.0.1:42000": "missing",
        }
        snap = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: actual,
            listener_checker=lambda _plan: listener_result,
            host_ports={"demo": 21001, "other": 21002},
            host_port_checker=lambda *_a: True,
            gateway_running=True,
        )
        assert snap["instances"]["demo"]["status"] == "retracted"
        assert snap["instances"]["demo"]["possiblyPublic"] is False
        assert snap["instances"]["other"]["status"] == "not_published"
        assert snap["instances"]["other"]["possiblyPublic"] is False
        assert snap["instances"]["other"]["runtimeConfig"]["status"] == "matched"
        assert snap["listeners"]["status"] == "ok"
    finally:
        reg.close()


def test_w08_b07_single_instance_tls_fault_does_not_pollute_healthy_instance(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        new_workspace_config_text().replace(
            "  version: 1\n",
            "  version: 1\n  lanNetworks:\n    - 192.168.1.0/24\n",
            1,
        ),
        encoding="utf-8",
    )
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        a_id = _seed__visibility_w08_round6_fixes(reg, ws, "app-a", 21001)
        b_id = _seed__visibility_w08_round6_fixes(reg, ws, "app-b", 21002)
        set_instance_policy(reg, "app-a", InstanceVisibilityPolicy(private=["lan"], public=None))
        set_instance_policy(reg, "app-b", InstanceVisibilityPolicy(private=["lan"], public=None))
        plan = compile_route_plan(
            "ws",
            [
                _private_route("app-a", a_id, 18443, protocol="https"),
                _private_route("app-b", b_id, 18444, protocol="https"),
            ],
        )
        write_route_manifest(ws, plan)
        actual = {
            "apps": {
                "http": {
                    "servers": {
                        "srv0": _server("192.168.1.10", 18443, "app-a", a_id, tls=True),
                        "srv1": _server("192.168.1.10", 18444, "app-b", b_id, tls=True),
                    }
                },
                "tls": {
                    "automation": {
                        "policies": [
                            {
                                # 故意缺少 app-a 的 192.168.1.10，仅覆盖 app-b 监听。
                                "subjects": ["192.168.1.10"],
                                "issuers": [{"module": "internal"}],
                            }
                        ]
                    }
                },
            }
        }
        # 两个监听使用同一 listen_host 时上面的 subjects 无法区分，改用不同 IP。
        actual["apps"]["http"]["servers"]["srv0"]["listen"] = ["192.168.1.11:18443"]
        actual["apps"]["http"]["servers"]["srv1"]["listen"] = ["192.168.1.12:18444"]
        plan = compile_route_plan(
            "ws",
            [
                _private_route("app-a", a_id, 18443, protocol="https", host="192.168.1.11"),
                _private_route("app-b", b_id, 18444, protocol="https", host="192.168.1.12"),
            ],
        )
        write_route_manifest(ws, plan)
        actual["apps"]["tls"]["automation"]["policies"][0]["subjects"] = ["192.168.1.12"]
        diag = runtime_config_diagnostics(actual, plan)
        assert diag["matched"] is False
        assert diag["unattributableIssues"] == []
        assert diag["listeners"]["192.168.1.11:18443"]["matched"] is False
        assert diag["listeners"]["192.168.1.12:18444"]["matched"] is True
        snap = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: actual,
            listener_checker=lambda _plan: True,
            host_ports={"app-a": 21001, "app-b": 21002},
            host_port_checker=lambda *_a: True,
            gateway_running=True,
        )
        a = snap["instances"]["app-a"]
        b = snap["instances"]["app-b"]
        assert a["runtimeConfig"]["status"] == "mismatch"
        assert all("192.168.1.11" not in u["url"] for u in a["recommendedUrls"])
        assert b["runtimeConfig"]["status"] == "matched"
        assert b["status"] == "not_published"
        assert b["possiblyPublic"] is False
        assert any("192.168.1.12" in u["url"] for u in b["recommendedUrls"])
    finally:
        reg.close()


def test_w08_b03_docker_empty_publishers_falls_back_to_raw_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import docker_runtime as dr_mod

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        from local_webpage_access.models import ContainerConfig

        container_manifest = InstanceManifest(
            id="demo",
            name="demo",
            version="1",
            kind=Kind.PYTHON,
            runtime=Runtime.DOCKER_COMPOSE,
            servingMode=ServingMode.CONTAINER,
            resourceProfile=ResourceProfile.TINY,
            container=ContainerConfig(
                projectName="lwa-demo",
                internalPort=8000,
                hostPort=21001,
                composePath="docker/compose.yaml",
                dockerfilePath="docker/Dockerfile",
            ),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        container_manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(container_manifest)
        monkeypatch.setattr(dr_mod.DockerRuntime, "is_available", staticmethod(lambda: True))
        checker = _make_docker_visibility_checker(ws, config, reg)
        mixed = "127.0.0.1:21001->80/tcp, 0.0.0.0:21002->81/tcp"
        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={"Publishers": [], "Ports": mixed},
                ports=[],
            ),
        )
        result = checker()
        assert result["status"] == "fail"
        assert any("21002" in issue for issue in result["issues"])
        assert not any("21001" in issue for issue in result["issues"])

        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={"Publishers": [], "Ports": "80/tcp, 127.0.0.1:21001->80/tcp"},
                ports=[],
            ),
        )
        assert checker()["status"] == "ok"

        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={"Publishers": [], "Ports": "garbage"},
                ports=[],
            ),
        )
        assert checker()["status"] == "unknown"
    finally:
        reg.close()


def test_w08_b03_extract_ports_does_not_mask_legacy_ports() -> None:
    from local_webpage_access.docker_runtime import _extract_ports

    mixed = "127.0.0.1:21001->80/tcp, 0.0.0.0:21002->81/tcp"
    assert _extract_ports({"Publishers": [], "Ports": mixed}) == [mixed]
    assert _extract_ports(
        {"Publishers": [{"URL": "127.0.0.1", "PublishedPort": 21001, "TargetPort": 80}]}
    ) == ["127.0.0.1"]


def test_w08_b07_lsof_wildcard_family_and_ambiguous_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import local_webpage_access.visibility_apply as apply_mod

    def fake_lsof(stdout: str) -> None:
        monkeypatch.setattr(apply_mod.shutil, "which", lambda _name: "/usr/sbin/lsof")
        monkeypatch.setattr(
            apply_mod.subprocess,
            "run",
            lambda *a, **k: types.SimpleNamespace(
                returncode=0, stdout=stdout, stderr=""
            ),
        )

    fake_lsof("p10\nccaddy\nf3\ntIPv4\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is True
    assert apply_mod.gateway_listener_owned("::1", 8443) is None

    fake_lsof("p11\nccaddy\nf3\ntIPv6\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("::1", 8443) is True
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is None

    fake_lsof("p12\nccaddy\nf3\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is None
    assert apply_mod.gateway_listener_owned("::1", 8443) is None

    # 撤回核验：通配监听地址族不明时无法确认已关闭，保持 fail-closed。
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo:8443",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": (),
            }
        ],
    )
    monkeypatch.setattr(
        apply_mod,
        "_lsof_listeners_for_port",
        lambda _port: [{"pid": "1", "command": "caddy", "host": "*", "family": 0}],
    )
    monkeypatch.setattr(apply_mod, "listener_socket_state", lambda *_a, **_k: "closed")
    assert apply_mod._withdrawn_listeners_still_open(None, plan, plan) == []  # keep=自身
    empty_plan = compile_route_plan("ws", [])
    residual = _withdrawn_listeners_still_open(None, plan, empty_plan)
    assert len(residual) == 1 and "8443" in residual[0]


def test_w08_b05_stopped_backend_hides_localhost_url(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access import status as status_mod

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_w08_round6_fixes(reg, ws, "demo", 21001)
        monkeypatch.setattr(
            status_mod,
            "_load_visibility_snapshot_entries",
            lambda *_a, **_k: {
                "demo": {
                    "hostPort": {"port": 21001, "status": "missing"},
                    "recommendedUrls": [],
                    "authorized": {"private": [], "public": None},
                }
            },
        )
        statuses = status_mod.all_statuses(ws, config, reg, refresh_names=False)
        data = statuses[0].to_dict()
        assert data["hostPort"] == 21001
        assert data["localhostUrl"] is None

        monkeypatch.setattr(
            status_mod,
            "_load_visibility_snapshot_entries",
            lambda *_a, **_k: {
                "demo": {
                    "hostPort": {"port": 21001, "status": "ok"},
                    "recommendedUrls": [],
                    "authorized": {"private": [], "public": None},
                }
            },
        )
        data_ok = status_mod.all_statuses(ws, config, reg, refresh_names=False)[0].to_dict()
        assert data_ok["localhostUrl"] == "http://127.0.0.1:21001/"
    finally:
        reg.close()


def test_scope_runtime_evidence_helper_isolates_other_listener() -> None:
    plan_a = compile_route_plan(
        "ws",
        [
            _private_route("app-a", "a", 18443, protocol="https", host="192.168.1.11"),
            _private_route("app-b", "b", 18444, protocol="https", host="192.168.1.12"),
        ],
    )
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": _server("192.168.1.11", 18443, "app-a", "a", tls=True),
                    "srv1": _server("192.168.1.12", 18444, "app-b", "b", tls=True),
                }
            },
            "tls": {
                "automation": {
                    "policies": [
                        {"subjects": ["192.168.1.12"], "issuers": [{"module": "internal"}]}
                    ]
                }
            },
        }
    }
    diag = runtime_config_diagnostics(actual, plan_a)
    evidence = {"status": "mismatch", "diagnostics": diag, "actual": actual, "detail": diag["detail"]}
    scoped_b = _scope_runtime_evidence_to_routes(evidence, [plan_a.routes[1]])
    assert scoped_b["status"] == "matched"


# ---- merged from test_visibility_w08_round7_fixes.py ----

@pytest.fixture()
def env__visibility_w08_round7_fixes(tmp_path: Path):
    ws = _workspace__visibility_w08_round3_fixes(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_w08_round3_fixes(reg, ws)
    yield ws, reg, load_config(ws)
    reg.close()


def _identity__visibility_w08_round7_fixes(reg: Registry, iid: str = "demo") -> str:
    return _identity__visibility_w08_round3_fixes(reg, iid)


def _publish__visibility_w08_round7_fixes(reg: Registry, identity: str, port: int = 42000) -> None:
    _publish__visibility_w08_round3_fixes(reg, "demo", identity, port)


def test_listener_unknown_ownership_allowed_and_ipv6_label(monkeypatch, env__visibility_w08_round7_fixes) -> None:
    ws, reg, _config = env__visibility_w08_round7_fixes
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
    ws = _workspace__visibility_w08_round3_fixes(tmp_path)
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


def test_deleted_retracted_instance_does_not_report_reused_port_as_residual(
    env__visibility_w08_round2_fixes,
) -> None:
    ws, reg, config = env__visibility_w08_round2_fixes
    identity = _identity__visibility_w08_round2_fixes(reg)
    _publish__visibility_w08_round2_fixes(reg, "demo", identity, 42000)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=[], public=None))
    release_reservation(
        reg,
        port=42000,
        address_family="ipv4",
        listen_host="127.0.0.1",
        verified_clear=True,
        confirmed_by="test",
        release_reason="port reused by another instance",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "confirmed_removed",
        },
    )
    retire_instance_identity(reg, "demo", state="deleted")
    # 另一实例身份在 registry 持有 active public grant 并在当前清单中正式拥有同一公网端口。
    other_identity = str(ensure_instance_identity(reg, "other", default_private=[])["identity"])
    _publish__visibility_w08_round2_fixes(reg, "other", other_identity, 42000)
    plan = _plan([_public_route("other", other_identity, 42000)])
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
    assert entry["status"] != "residual_public"
    assert "38290" not in entry["reason"] and "42000" not in entry["reason"]
    assert "旧公网监听仍然存在" not in entry["reason"]


def test_deleted_local_only_instance_has_no_public_risk(env__visibility_w08_round7_fixes) -> None:
    ws, reg, config = env__visibility_w08_round7_fixes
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


def test_revoke_failure_without_apply_timestamp_is_not_superseded(env__visibility_w08_round7_fixes) -> None:
    ws, reg, config = env__visibility_w08_round7_fixes
    identity = _identity__visibility_w08_round7_fixes(reg)
    _publish__visibility_w08_round7_fixes(reg, identity)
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


def test_merged_operation_history_uses_update_order(env__visibility_w08_round7_fixes) -> None:
    ws, reg, config = env__visibility_w08_round7_fixes
    identity = _identity__visibility_w08_round7_fixes(reg)
    _publish__visibility_w08_round7_fixes(reg, identity)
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


def test_stopped_visibility_warning_and_reservation_host_are_preserved(env__visibility_w08_round7_fixes) -> None:
    ws, reg, config = env__visibility_w08_round7_fixes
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


def test_duplicate_private_alias_url_is_probed_once(env__visibility_w08_round7_fixes, monkeypatch) -> None:
    ws, reg, config = env__visibility_w08_round7_fixes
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


def test_all_snapshot_consumers_forward_platform_checkers(env__visibility_w08_round7_fixes, monkeypatch) -> None:
    ws, reg, config = env__visibility_w08_round7_fixes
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
    env__visibility_w08_round7_fixes, monkeypatch
) -> None:
    ws, _reg, config = env__visibility_w08_round7_fixes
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


def test_withdrawn_tailscale_ipv6_unknown_tolerated_only_with_runtime_proof(monkeypatch) -> None:
    from local_webpage_access import visibility_apply
    from local_webpage_access.visibility_routes import RoutePlan

    v6_route = RouteEntry(
        entry_id="private:demo:ts6",
        workspace_id="ws",
        scope="private",
        access_mode="tailscale",
        address_family="ipv6",
        listen_host="fd7a:115c:a1e0::8",
        listen_port=28080,
        protocol="http",
        instance_id="demo",
        instance_identity="id-demo",
        upstream_port=21000,
    )
    v4_route = RouteEntry(
        entry_id="private:demo:ts4",
        workspace_id="ws",
        scope="private",
        access_mode="tailscale",
        address_family="ipv4",
        listen_host="100.64.0.8",
        listen_port=28080,
        protocol="http",
        instance_id="demo",
        instance_identity="id-demo",
        upstream_port=21000,
    )
    previous = RoutePlan(workspace_id="ws", routes=(v6_route, v4_route), policy_revision=1)
    pruned = RoutePlan(workspace_id="ws", routes=(v4_route,), policy_revision=2)
    runtime_without_v6 = {
        "apps": {"http": {"servers": {"srv0": {"listen": ["100.64.0.8:28080"]}}}}
    }
    monkeypatch.setattr(
        visibility_apply,
        "_lsof_listeners_for_port",
        lambda _port: [
            {
                "pid": "99",
                "command": "caddy",
                "host": "100.64.0.8",
                "port": 28080,
                "addressType": "IPv4",
                "family": 4,
            }
        ],
    )
    monkeypatch.setattr(
        visibility_apply,
        "listener_socket_state",
        lambda host, port, timeout=0.4: "unknown",
    )
    # 运行配置明确不含 IPv6 监听 + lsof 未发现覆盖监听：剪枝后按已关闭处理。
    assert (
        visibility_apply._withdrawn_listeners_still_open(
            previous, pruned, pruned, runtime_config=runtime_without_v6
        )
        == []
    )
    # 无运行配置佐证时必须继续 fail-closed。
    assert visibility_apply._withdrawn_listeners_still_open(previous, pruned, pruned) == [
        "[fd7a:115c:a1e0::8]:28080"
    ]
    # 运行配置仍含旧监听时必须报告。
    runtime_with_v6 = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": {"listen": ["100.64.0.8:28080"]},
                    "srv1": {"listen": ["[fd7a:115c:a1e0::8]:28080"]},
                }
            }
        }
    }
    assert visibility_apply._withdrawn_listeners_still_open(
        previous, pruned, pruned, runtime_config=runtime_with_v6
    ) == ["[fd7a:115c:a1e0::8]:28080"]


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


# ---- merged from test_visibility_baseline.py ----

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "visibility_baseline"
LEGACY_CONFIG = FIXTURES / "legacy-local-web.yml"
LEGACY_DB = FIXTURES / "legacy-registry-schema8.sqlite"


IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
ALLOWED_FIXTURE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)


def _assert_sanitized_fixture_text(value: str) -> None:
    lowered = value.lower()
    assert "/users/" not in lowered
    assert "/home/" not in lowered
    assert "c:\\users\\" not in lowered
    for match in IPV4_RE.finditer(value):
        address = ipaddress.ip_address(match.group())
        assert address == ipaddress.ip_address("127.0.0.1") or any(
            address in network for network in ALLOWED_FIXTURE_NETWORKS
        )


@pytest.fixture()
def fresh_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    """初始化隔离工作区，并阻止 init 拉起真实 manager。"""
    from local_webpage_access.init_workspace import init_workspace

    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager",
        lambda *a, **k: None,
    )
    root = tmp_path / "ws"
    init_workspace(root)
    return Workspace(root)


def test_init_chain_wildcard_config_and_spawn_without_host_arg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """init → 写配置 → 打开 registry → maybe_start_manager → 后台 spawn 参数。

    W03 起新工作区默认本机回环监听（旧通配默认移至显式 legacy 配置用例）。
    """
    from local_webpage_access import manager_service
    from local_webpage_access.init_workspace import init_workspace

    spawns: list[tuple[list[str], dict]] = []

    class FakePopen:
        def __init__(self, cmd: list[str], **kwargs) -> None:
            self.pid = 4242
            spawns.append((cmd, kwargs))

    monkeypatch.setattr(manager_service.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(manager_service, "is_running", lambda *a, **k: False)
    monkeypatch.setattr(manager_service, "health_matches_workspace", lambda *a, **k: False)
    monkeypatch.setattr(manager_service, "health_ok", lambda *a, **k: False)
    monkeypatch.setattr(manager_service, "_wait_for_health", lambda *a, **k: True)

    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)

    raw = ws.config_path.read_text(encoding="utf-8")
    assert "managerHost: 127.0.0.1" in raw
    config = load_config(ws)
    assert config.managerHost == "127.0.0.1"
    assert config.visibility is not None
    assert config.managerPort == 17800
    assert config.managerEnabled is True

    assert len(spawns) == 1
    cmd, kwargs = spawns[0]
    assert cmd == [
        sys.executable,
        "-m",
        "local_webpage_access.manager_service",
        "--workspace",
        str(root),
    ]
    assert "--host" not in cmd
    assert kwargs["start_new_session"] is True

    state = manager_service.read_state(ws)
    assert state is not None
    assert state.host == "127.0.0.1"
    assert state.port == 17800
    assert state.pid == 4242

    conn = sqlite3.connect(ws.db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION >= 9
    finally:
        conn.close()


def _install_fake_uvicorn(monkeypatch: pytest.MonkeyPatch) -> dict:
    from local_webpage_access import manager_api

    captured: dict = {}

    class FakeUvicornConfig:
        def __init__(self, app, **kwargs) -> None:
            captured.update(kwargs)

    class FakeServer:
        def __init__(self, config_obj) -> None:
            self.config_obj = config_obj

        def run(self) -> None:
            captured["ran"] = True

    monkeypatch.setitem(
        sys.modules,
        "uvicorn",
        SimpleNamespace(Config=FakeUvicornConfig, Server=FakeServer),
    )
    monkeypatch.setattr(manager_api, "ensure_token", lambda workspace: "test-token")
    monkeypatch.setattr(manager_api, "create_app", lambda *a, **k: object())
    return captured


@pytest.mark.parametrize(
    ("gateway_tls", "expected_host"),
    [("off", "0.0.0.0"), ("internal", "127.0.0.1")],
)
def test_background_service_main_binds_config_host_and_tls_forces_loopback(
    fresh_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    gateway_tls: str,
    expected_host: str,
) -> None:
    """后台真实子进程入口不传 host；最终 uvicorn 绑定由配置与 TLS 决定。"""
    from local_webpage_access import manager_service

    config = Config(
        managerHost="0.0.0.0",
        managerPort=17891,
        staticGateway="caddy",
        gatewayTls=gateway_tls,
        portPool=PortPool(start=21000, end=21050),
    )
    captured = _install_fake_uvicorn(monkeypatch)
    monkeypatch.setattr("local_webpage_access.config.load_config", lambda workspace: config)
    monkeypatch.setattr(
        sys,
        "argv",
        ["lwa-manager", "--workspace", str(fresh_workspace.root)],
    )

    assert manager_service.run_service_main() == 0
    assert captured["host"] == expected_host
    assert captured["port"] == 17891
    assert captured["ran"] is True


def _foreground_manager_start(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Workspace,
    config: Config,
    *,
    host: str | None,
) -> dict:
    from local_webpage_access import manager_api
    from local_webpage_access.cli import manager as manager_cli

    captured = _install_fake_uvicorn(monkeypatch)

    class FakeRegistry:
        def close(self) -> None:
            captured["registry_closed"] = True

    monkeypatch.setattr(
        manager_cli, "open_workspace_registry_readonly", lambda: (workspace, config, FakeRegistry())
    )
    monkeypatch.setattr(manager_api, "maybe_rotate_token", lambda *a, **k: None)
    monkeypatch.setattr(manager_api, "read_token", lambda workspace: "test-token")

    args = ["start"]
    if host is not None:
        args.extend(["--host", host])
    result = CliRunner().invoke(manager_cli.app, args)
    captured["exit_code"] = result.exit_code
    captured["output"] = result.output
    return captured


@pytest.mark.parametrize("host", [None, "0.0.0.0", "127.0.0.1", "192.0.2.20"])
def test_manager_start_cli_host_omitted_vs_explicit(
    fresh_workspace: Workspace, monkeypatch: pytest.MonkeyPatch, host: str | None
) -> None:
    """Typer 解析省略/显式 --host，真实 run_manager 最终绑定到对应地址。"""
    config = Config(
        managerHost="0.0.0.0",
        managerPort=17892,
        staticGateway="builtin",
        portPool=PortPool(start=21000, end=21050),
    )
    captured = _foreground_manager_start(monkeypatch, fresh_workspace, config, host=host)
    expected = config.managerHost if host is None else host
    assert captured["exit_code"] == 0, captured["output"]
    assert captured["host"] == expected
    assert captured["port"] == 17892
    assert captured["ran"] is True
    assert captured["registry_closed"] is True


def test_manager_start_cli_omitted_host_tls_gap_baseline(
    fresh_workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧版真实前台 TLS 链省略 --host 后，uvicorn 仍绑定 0.0.0.0。"""
    config = Config(
        managerHost="0.0.0.0",
        managerPort=17893,
        staticGateway="caddy",
        gatewayTls="internal",
        portPool=PortPool(start=21000, end=21050),
    )
    captured = _foreground_manager_start(monkeypatch, fresh_workspace, config, host=None)
    assert captured["exit_code"] == 0, captured["output"]
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 17893
    assert captured["ran"] is True


def test_manager_on_background_passes_config_without_host_override(
    fresh_workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后台 on 只传 workspace/config；监听地址由子进程读取配置决定。"""
    from local_webpage_access import manager_api, manager_service, ports
    from local_webpage_access.cli import manager as manager_cli

    config = load_config(fresh_workspace)
    captured: dict = {}

    class FakeRegistry:
        def close(self) -> None:
            pass

    def fake_start_manager(workspace, config, *, source="manual") -> int:
        captured["config_host"] = config.managerHost
        captured["workspace"] = workspace
        captured["source"] = source
        return 4321

    monkeypatch.setattr(
        manager_cli,
        "open_workspace_registry_readonly",
        lambda: (fresh_workspace, config, FakeRegistry()),
    )
    monkeypatch.setattr(manager_api, "maybe_rotate_token", lambda *a, **k: None)
    monkeypatch.setattr(manager_api, "read_token", lambda workspace: "tok")
    monkeypatch.setattr(manager_service, "start_manager", fake_start_manager)
    monkeypatch.setattr(ports, "resolve_lan_ip", lambda config: "192.0.2.10")
    monkeypatch.setattr(ports, "manager_entry_url", lambda config, lan_ip: None)

    manager_cli.manager_on()
    assert captured["config_host"] == "127.0.0.1"
    assert captured["workspace"] == fresh_workspace
    assert captured["source"] == "manual"


def test_default_config_visibility_baseline_fields() -> None:
    raw = example_config_text()
    parsed = yaml.safe_load(raw)
    assert parsed["managerHost"] == "0.0.0.0"
    assert parsed["managerPort"] == 17800
    assert parsed["staticGateway"] == "caddy"
    assert "gatewayTls: off" in raw
    assert parsed["instanceBindHost"] == "0.0.0.0"
    assert not any("visibility" in str(key).lower() for key in parsed)


def test_legacy_config_sample_loads_with_wildcard_defaults(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    shutil.copy2(LEGACY_CONFIG, ws.config_path)

    config = load_config(ws)
    assert config.managerHost == "0.0.0.0"
    assert config.managerPort == 17800
    assert config.staticGateway == "caddy"
    assert config.gatewayTls == "internal"
    assert config.gatewayTlsPort == 8443
    assert config.managerTlsPort == 9443
    assert config.gatewayPlainPort == 8080
    assert config.instanceBindHost == "0.0.0.0"
    assert config.serviceUser == "lwa-demo"
    assert config.nodeFallbackPaths == ["/opt/lwa/node/bin/node"]


def test_legacy_registry_sample_migrates_from_schema8_without_visibility_schema(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    shutil.copy2(LEGACY_DB, ws.db_path)

    raw = sqlite3.connect(ws.db_path)
    raw.row_factory = sqlite3.Row
    try:
        assert get_schema_version(raw) == 8
        raw_tables = {
            r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert not any("visibility" in name or "grant" in name for name in raw_tables)
    finally:
        raw.close()

    reg = Registry(ws.db_path)
    reg.open()
    reg.close()
    unchanged = sqlite3.connect(ws.db_path)
    unchanged.row_factory = sqlite3.Row
    try:
        assert get_schema_version(unchanged) == 8
    finally:
        unchanged.close()

    reg = Registry(ws.db_path)
    reg.open(migrate_schema=True)
    reg.close()

    conn = sqlite3.connect(ws.db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert CURRENT_SCHEMA_VERSION >= 9
        assert get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        ids = [r[0] for r in conn.execute("SELECT id FROM instances ORDER BY id")]
        assert ids == [
            "legacy-docker-a",
            "legacy-docker-b",
            "legacy-static-a",
            "legacy-static-b",
        ]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "visibility_identities",
            "visibility_grants",
            "visibility_operations",
            "visibility_reservations",
        } <= tables
        columns = {r[1] for r in conn.execute("PRAGMA table_info(instances)")}
        assert not {"visibility", "visibility_mode", "public_grants"} & columns
        for table in (
            "visibility_identities",
            "visibility_grants",
            "visibility_operations",
            "visibility_reservations",
        ):
            assert conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0
        static_rows = list(
            conn.execute(
                "SELECT instance_id, gateway, route_mode, route_host FROM static_sites "
                "ORDER BY instance_id"
            )
        )
        assert [tuple(r) for r in static_rows] == [
            ("legacy-static-a", "caddy", "name", "legacy-static-a"),
            ("legacy-static-b", "caddy", "name", "legacy-static-b"),
        ]
        for table in tables:
            if table in ("sqlite_sequence", "schema_version"):
                continue
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                for value in row:
                    if isinstance(value, str):
                        _assert_sanitized_fixture_text(value)
    finally:
        conn.close()


# ---- W00.04 混合可见范围样本 ------------------------------------------------


SAMPLES = Path(__file__).resolve().parents[1] / "fixtures" / "visibility_samples"


def test_visibility_samples_cover_mixed_scopes_and_unique_markers() -> None:
    import json

    manifest = json.loads((SAMPLES / "manifest.json").read_text(encoding="utf-8"))
    expected = {
        "scratch",
        "album",
        "ledger",
        "demo",
        "blog",
        "root-alpha",
        "root-beta",
    }
    assert set(manifest["sites"]) == expected
    markers: list[str] = []
    for name, meta in manifest["sites"].items():
        marker = meta["marker"]
        markers.append(marker)
        index = (SAMPLES / name / "index.html").read_text(encoding="utf-8")
        assert marker in index
        assert "LWA-SAMPLE-" in index
        _assert_sanitized_fixture_text(index)
        if meta["root_path_required"]:
            assert 'href="/style.css"' in index
            assert 'src="/app.js"' in index
            assert (SAMPLES / name / "style.css").is_file()
            assert (SAMPLES / name / "app.js").is_file()
            assert "LWA-SAMPLE-" in (SAMPLES / name / "app.js").read_text(encoding="utf-8")
    assert len(markers) == len(set(markers))
    # 每个可辨标记都包含实例名，便于 200 页面串站识别
    for name in expected:
        assert name in manifest["sites"][name]["marker"].lower() or name.replace(
            "-", ""
        ) in manifest["sites"][name]["marker"].lower().replace("-", "")
    legacy_names = {item["name"] for item in manifest["legacy_variants"]}
    assert legacy_names == {
        "legacy-alias",
        "legacy-no-alias",
        "legacy-docker",
        "legacy-builtin",
    }
    by_name = {item["name"]: item for item in manifest["legacy_variants"]}
    assert by_name["legacy-alias"]["alias"] == "legacy-alias"
    assert by_name["legacy-no-alias"]["alias"] is None
    assert by_name["legacy-docker"]["kind"] == "docker-compose"
    assert by_name["legacy-builtin"]["gateway"] == "builtin"
    repo_root = Path(__file__).resolve().parents[2]
    for item in manifest["legacy_variants"]:
        assert (repo_root / item["source"]).is_file()


# ---- W00.07 默认安装与回退基线（CHK-585）-----------------------------------


def _run_init_cli(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *args: str,
) -> tuple[object, dict]:
    from local_webpage_access import autostart as asm
    from local_webpage_access import host_bootstrap
    from local_webpage_access.cli import app as cli_app
    from local_webpage_access.host_bootstrap import DockerOfferResult

    captured: dict = {"docker": [], "full": []}

    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.existing_foreign_manager_hint",
        lambda *a, **k: None,
    )

    def fake_docker_offer(**kwargs):
        captured["docker"].append(kwargs)
        return DockerOfferResult(messages=[])

    monkeypatch.setattr(host_bootstrap, "maybe_offer_docker_install", fake_docker_offer)
    monkeypatch.setattr(
        asm,
        "maybe_offer_autostart_install",
        lambda *a, **k: SimpleNamespace(messages=[], attempted=False, ok=True),
    )

    def fake_full_bootstrap(**kwargs):
        from local_webpage_access.host_bootstrap import FullBootstrapResult

        captured["full"].append(kwargs)
        return FullBootstrapResult(ok=True, planned=[], ran=[], messages=[], exit_code=0)

    monkeypatch.setattr(host_bootstrap, "run_full_bootstrap", fake_full_bootstrap)
    result = CliRunner().invoke(cli_app, ["init", "--workspace", str(root), *args])
    return result, captured


def test_w00_07_init_default_writes_caddy_and_only_asks_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    result, captured = _run_init_cli(monkeypatch, root)
    assert result.exit_code == 0, result.output
    raw = (root / "local-web.yml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert parsed["staticGateway"] == "caddy"
    assert load_config(Workspace(root)).profile == "default"
    assert len(captured["docker"]) == 1
    assert captured["docker"][0].get("install_docker") is None
    assert captured["full"] == []


def test_w00_07_init_explicit_builtin_skips_caddy_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws-builtin"
    result, captured = _run_init_cli(monkeypatch, root, "--static-gateway", "builtin")
    assert result.exit_code == 0, result.output
    parsed = yaml.safe_load((root / "local-web.yml").read_text(encoding="utf-8"))
    assert parsed["staticGateway"] == "builtin"
    # 显式 builtin 仍走 default 档的 Docker 询问，但不隐式安装 Caddy
    assert len(captured["docker"]) == 1
    assert captured["full"] == []


def test_w00_07_init_full_keeps_complete_install_and_writes_caddy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws-full"
    result, captured = _run_init_cli(monkeypatch, root, "--full", "--yes")
    assert result.exit_code == 0, result.output
    parsed = yaml.safe_load((root / "local-web.yml").read_text(encoding="utf-8"))
    assert parsed["staticGateway"] == "caddy"
    assert len(captured["full"]) == 1
    assert captured["full"][0]["workspace_root"] == root.resolve()
    assert captured["full"][0]["yes"] is True
    assert captured["docker"] == []


def test_w00_07_default_profile_missing_caddy_falls_back_but_full_rejects(
    fresh_workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import static_gateway as sg
    from local_webpage_access.errors import GatewayError

    monkeypatch.setattr(sg.shutil, "which", lambda name: None)
    default_gw = sg.StaticGateway(
        fresh_workspace,
        Config(staticGateway="caddy", profile="default", portPool=PortPool(start=21000, end=21050)),
    )
    assert default_gw.detect_backend() == "builtin"

    full_gw = sg.StaticGateway(
        fresh_workspace,
        Config(staticGateway="caddy", profile="full", portPool=PortPool(start=21000, end=21050)),
    )
    with pytest.raises(GatewayError, match="禁止降级"):
        full_gw.detect_backend()

    # profile 字段仍是 default，但持久化 full/ready 状态后也按严格模式拒绝回退
    import local_webpage_access.capability as capability

    monkeypatch.setattr(
        capability,
        "load_profile_state",
        lambda root: {"profile": "full", "overall": "ready"},
    )
    strict_gw = sg.StaticGateway(
        fresh_workspace,
        Config(staticGateway="caddy", profile="default", portPool=PortPool(start=21000, end=21050)),
    )
    with pytest.raises(GatewayError, match="禁止降级"):
        strict_gw.detect_backend()


def test_w00_07_docker_offer_distinguishes_missing_outdated_daemon_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from local_webpage_access import host_bootstrap as hb
    from local_webpage_access.host_bootstrap import DockerEngineState

    script = tmp_path / "install-docker-macos.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(hb, "resolve_install_script", lambda kind, platform=None: script)
    monkeypatch.setattr(hb, "_stdin_is_interactive", lambda: False)

    monkeypatch.setattr(hb, "detect_docker_engine", lambda **_: DockerEngineState(status="missing"))
    missing = hb.maybe_offer_docker_install()
    assert missing.attempted is False
    assert any("非交互终端" in msg for msg in missing.messages)

    monkeypatch.setattr(
        hb,
        "detect_docker_engine",
        lambda **_: DockerEngineState(status="outdated", version="27.0.0"),
    )
    outdated = hb.maybe_offer_docker_install()
    assert outdated.attempted is False
    assert any("可手动升级" in msg for msg in outdated.messages)

    monkeypatch.setattr(
        hb,
        "detect_docker_engine",
        lambda **_: DockerEngineState(status="daemon_down", version="29.1.0"),
    )
    down = hb.maybe_offer_docker_install()
    assert down.attempted is False
    assert any("daemon 未运行" in msg for msg in down.messages)


def test_w00_07_install_scripts_side_effects_are_pinned_for_w03() -> None:
    """W00.07 固化旧脚本对宿主已有系统服务的影响，W03.06 需要改为不破坏外部服务。"""
    scripts = Path(__file__).resolve().parents[2] / "src" / "local_webpage_access" / "scripts"
    linux = (scripts / "install-caddy-linux.sh").read_text(encoding="utf-8")
    macos = (scripts / "install-caddy-macos.sh").read_text(encoding="utf-8")
    assert "systemctl disable --now caddy.service" in linux
    assert linux.count("disable_system_caddy_service") >= 4
    assert "brew install caddy" in macos
    assert "brew upgrade caddy" in macos
    assert "caddy.service" in (scripts / "install-caddy-linux.sh").read_text(encoding="utf-8")


# ---- merged from test_visibility_ui.py ----

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "local_webpage_access" / "manager_static"
APP_JS = STATIC / "app.js"
STYLE_CSS = STATIC / "style.css"
INDEX_HTML = STATIC / "index.html"


def _run_node(script: str) -> None:
    prelude = (
        "const fs = require('node:fs');\n"
        "const vm = require('node:vm');\n"
        "const assert = require('node:assert');\n"
    )
    subprocess.run(
        ["node", "-e", prelude + script],
        check=True,
        env={**os.environ},
    )


def test_template_has_five_sections_and_no_public_management_or_default_option() -> None:
    app_js = APP_JS.read_text(encoding="utf-8")
    for section in (
        "management",
        "defaults",
        "outlet",
        "instance-private",
        "instance-public",
    ):
        assert f'data-section="{section}"' in app_js
    # 管理面/默认值选择器无 public 选项；公网仅实例按 direct/loopback 显式二选一
    assert re.search(r'<option value="public"', app_js) is None
    assert "管理面与应用默认值不提供 public 选项" in app_js
    assert "仅私有、仅新实例、不追溯" in app_js
    assert 'value="loopback"' in app_js and 'value="direct"' in app_js
    assert "请选择接入方式" in app_js
    assert "不检测、不登记任何上层代理" in app_js or "不检测上层代理" in app_js
    assert "回源地址（仅回环，不是互联网链接）" in app_js
    assert "本机恢复通道" in app_js
    # 页面入口与样式存在
    assert "app.js" in INDEX_HTML.read_text(encoding="utf-8")
    css = STYLE_CSS.read_text(encoding="utf-8")
    assert ".visibility-panel" in css and ".visibility-fieldset" in css
    assert "@media (max-width: 720px)" in css
    # 挂载与 bootstrap 时读取状态，但不自动执行任何写操作
    assert "this.loadVisibility()" in app_js
    assert 'apiFetch(self, "/api/visibility",' in app_js


def test_visibility_ui_state_machine_preview_confirm_no_implicit_write() -> None:
    script = f"""
const appBody = fs.readFileSync({str(APP_JS)!r}, "utf8");
const copied = [];
const toasts = [];
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}} }},
  console,
  navigator: {{ clipboard: {{ writeText: (t) => {{ copied.push(t); return Promise.resolve(); }} }} }},
}};
vm.runInNewContext(appBody, context);
let root;
const calls = [];
const responses = [];
function nextResponse(path, opts) {{
  if (responses.length) return responses.shift();
  if (path === "/api/visibility") {{
    return {{ ok: true, json: () => Promise.resolve({{
      ok: true, readOnly: true, model: "visibility-v1",
      management: {{ scope: "lan", networks: ["192.168.1.0/24"] }},
      applicationDefault: {{ "private": ["lan"] }},
      outlet: {{ enabled: false }},
      gateway: {{ restricted: true, restrictions: ["builtin 模式不支持专用公网入口"] }},
      instances: {{
        demo: {{ instanceId: "demo", instanceIdentity: "id-demo", managed: true, identityState: "active", statusLabel: "未公开/仅本机或私网", reason: "仅本机",
          authorized: {{ "private": ["lan"], public: null }}, possiblyPublic: false }},
        legacy: {{ instanceId: "legacy", managed: false, statusLabel: "状态未知", reason: "旧模型", authorized: null }},
      }},
    }}) }};
  }}
  return {{ ok: true, json: () => Promise.resolve({{ ok: true }}) }};
}}
context.window.LWA.createManagerApp(
  {{ createApp: component => {{ root = component; return {{}}; }} }},
  {{ fetch: (path, opts) => {{
      calls.push({{ path, method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null }});
      return Promise.resolve(nextResponse(path, opts));
  }} }}
);
const state = root.data();
Object.assign(state, root.methods);
state.toast = (msg, kind) => toasts.push([msg, kind]);
// 状态字段齐全
assert.ok(state.visibility);
assert.strictEqual(state.visibility.outletEnabled, false);
for (const name of ["loadVisibility", "visibilityPreviewManagement", "visibilityApplyManagement",
  "visibilityPreviewDefaults", "visibilityApplyDefaults", "visibilityPreviewOutlet", "visibilityApplyOutlet",
  "visibilityPreviewInstancePrivate", "visibilityApplyInstancePrivate", "visibilityPreviewInstance",
  "visibilityApplyInstance", "visibilityPreviewRevoke", "visibilityApplyRevoke", "visibilityPreflight",
  "visibilityCopyLoopback"]) {{
  assert.strictEqual(typeof root.methods[name], "function", name);
}}
const tick = () => new Promise(r => setImmediate(r));
async function run() {{
  // 1) 加载快照：只有 GET，刷新不触发写/发布
  responses.push({{ ok: true, json: () => Promise.resolve({{
    ok: true, readOnly: true, model: "visibility-v1",
    management: {{ scope: "lan", networks: ["192.168.1.0/24"] }},
    applicationDefault: {{ "private": ["lan"] }},
    outlet: {{ enabled: false }},
    gateway: {{ restricted: true, restrictions: ["builtin 模式不支持专用公网入口"] }},
    instances: {{
      demo: {{ instanceId: "demo", instanceIdentity: "id-demo", managed: true, identityState: "active", statusLabel: "未公开/仅本机或私网", reason: "仅本机",
        authorized: {{ "private": ["lan"], public: null }}, possiblyPublic: false }},
      legacy: {{ instanceId: "legacy", managed: false, statusLabel: "状态未知", reason: "旧模型", authorized: null }},
    }},
  }}) }});
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].method, "GET");
  assert.strictEqual(state.visibility.management.scope, "lan");
  assert.strictEqual(state.visibility.management.networksText, "192.168.1.0/24");
  assert.strictEqual(state.visibility.outletEnabled, false);
  assert.ok(root.methods.visibilityGatewayText.call(state).includes("受限"));
  // 只允许受管实例出现在发布列表
  const list = root.methods.visibilityTargetInstances.call(state);
  assert.strictEqual(JSON.stringify(list.map(i => i.instanceId)), '["demo"]');
  assert.ok(state.visibilityRowOptions("legacy").privateReason);
  assert.ok(state.visibilityRowOptions("demo").publicReason);
  assert.strictEqual(state.visibilityRowOptions("demo").privateReason, "");
  state.visibilityDialog = {{ kind: "private", id: "demo", identity: "old" }};
  const selected = () => root.computed.visibilityEditorTargets.call(state);
  state.visibility.snapshot.instances.demo.instanceIdentity = "old";
  assert.strictEqual(selected()[0].instanceId, "demo");
  state.visibility.snapshot.instances.demo.instanceIdentity = "new";
  assert.strictEqual(selected().length, 0);
  state.visibilityDialog = null;
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(calls.length, 2);
  assert.ok(calls.every(c => c.method === "GET"));

  // 2) 管理范围：预览→确认，未预览不能应用
  calls.length = 0;
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(calls.length, 0);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmationDigest: "mgmt-digest", requiresConfirmation: true, losesSessionAccess: false,
    target: {{ scope: "tailscale", networks: [] }},
  }} }}) }});
  state.visibility.management.scope = "tailscale";
  state.visibility.management.networksText = "";
  await root.methods.visibilityPreviewManagement.call(state);
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].path, "/api/visibility/management/preview");
  assert.strictEqual(calls[0].method, "POST");
  assert.strictEqual(state.visibility.management.preview.confirmationDigest, "mgmt-digest");
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, changed: true }}) }});
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(calls[1].path, "/api/visibility/management/apply");
  assert.strictEqual(calls[1].body.previewDigest, "mgmt-digest");
  assert.strictEqual(calls[1].body.confirmed, true);
  assert.strictEqual(state.visibility.management.preview, null);
  await tick();

  // 3) 应用默认值：仅私有；预览摘要应用
  calls.length = 0;
  state.visibility.defaults["private"] = ["lan", "tailscale"];
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmationDigest: "def-digest", target: {{ "private": ["lan", "tailscale"] }}, retroactive: false,
  }} }}) }});
  await root.methods.visibilityPreviewDefaults.call(state);
  assert.strictEqual(calls[0].path, "/api/visibility/defaults/preview");
  assert.deepStrictEqual(calls[0].body["private"], ["lan", "tailscale"]);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, changed: true }}) }});
  await root.methods.visibilityApplyDefaults.call(state);
  assert.strictEqual(calls[1].path, "/api/visibility/defaults/apply");
  assert.strictEqual(calls[1].body.previewDigest, "def-digest");
  assert.deepStrictEqual(calls[1].body["private"], ["lan", "tailscale"]);
  await tick();

  // 4) 出口：预览后确认；缺预览不写
  calls.length = 0;
  await root.methods.visibilityApplyOutlet.call(state);
  assert.strictEqual(calls.length, 0);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmationDigest: "outlet-digest", dependencies: [], targetEnabled: true,
    reenableRule: "重新启用出口不会恢复任何旧公网授权",
  }} }}) }});
  await root.methods.visibilityPreviewOutlet.call(state, true);
  assert.strictEqual(calls[0].path, "/api/visibility/outlet/preview");
  assert.strictEqual(calls[0].body.enabled, true);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, enabled: true, possiblyPublic: false }}) }});
  await root.methods.visibilityApplyOutlet.call(state);
  assert.strictEqual(calls[1].path, "/api/visibility/outlet/apply");
  assert.strictEqual(calls[1].body.previewDigest, "outlet-digest");
  assert.strictEqual(calls[1].body.confirmed, true);
  await tick();

  // 5) 实例私网：预览→确认；独立于公网
  calls.length = 0;
  state.visibility.instancePrivate = {{ demo: ["lan", "tailscale"] }};
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmation_digest: "priv-digest", added: [{{scope: "tailscale"}}], removed: [], blocked: false,
  }} }}) }});
  await root.methods.visibilityPreviewInstancePrivate.call(state, "demo");
  assert.strictEqual(calls[0].path, "/api/visibility/instances/demo/preview");
  assert.deepStrictEqual(calls[0].body["private"], ["lan", "tailscale"]);
  assert.strictEqual(calls[0].body.mode, undefined);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true }}) }});
  await root.methods.visibilityApplyInstancePrivate.call(state, "demo");
  assert.strictEqual(calls[1].path, "/api/visibility/instances/demo/apply");
  assert.strictEqual(calls[1].body.previewDigest, "priv-digest");
  assert.deepStrictEqual(calls[1].body["private"], ["lan", "tailscale"]);
  assert.strictEqual(calls[1].body.mode, undefined);
  await tick();

  // 6) 实例公网：未选方式不发起预览/写入；必须显式 loopback/direct
  calls.length = 0;
  state.visibility.instanceMode = {{ demo: "" }};
  await root.methods.visibilityPreviewInstance.call(state, "demo");
  assert.strictEqual(calls.length, 0);
  assert.ok(state.visibility.instanceError.demo.includes("必须显式选择"));
  state.visibility.instanceMode = {{ demo: "loopback" }};
  state.visibility.instanceHost = {{ demo: "127.0.0.1" }};
  state.visibility.instancePort = {{ demo: 42000 }};
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmation_digest: "pub-digest", requires_confirmation: true, mode: "loopback",
    protocol: "http", listen_host: "127.0.0.1", listen_port: 42000,
    blocked: false, warnings: ["仅回环：代理缺失不会转为直接对外"],
    loopback_guide: {{ origin: "http://127.0.0.1:42000" }},
    security_checks: [{{ name: "port", status: "pass", message: "ok" }}],
  }} }}) }});
  await root.methods.visibilityPreviewInstance.call(state, "demo");
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].path, "/api/visibility/instances/demo/preview");
  assert.strictEqual(calls[0].body.mode, "loopback");
  assert.strictEqual(state.visibility.instancePreview.demo.confirmation_digest, "pub-digest");
  root.methods.visibilityCopyLoopback.call(state, "demo");
  await tick();
  assert.deepStrictEqual(copied, ["http://127.0.0.1:42000"]);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, mode: "loopback" }}) }});
  await root.methods.visibilityApplyInstance.call(state, "demo");
  assert.strictEqual(calls[1].path, "/api/visibility/instances/demo/apply");
  assert.strictEqual(calls[1].body.previewDigest, "pub-digest");
  assert.strictEqual(calls[1].body.confirmed, true);
  assert.strictEqual(calls[1].body.mode, "loopback");
  await tick();
  // 确认后预览清空，重复提交不会再次发布
  await root.methods.visibilityApplyInstance.call(state, "demo");
  assert.strictEqual(calls.filter(c => c.path.endsWith("/apply")).length, 1);

  // 7) 预检：必须已选接入方式；unknown 不通过
  calls.length = 0;
  state.visibility.instanceMode = {{ demo: "loopback" }};
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, allPassed: false, checks: [
    {{ name: "external_reachability", status: "unknown", message: "未探测" }},
  ] }}) }});
  await root.methods.visibilityPreflight.call(state, "demo");
  assert.strictEqual(calls[0].path, "/api/visibility/preflight");
  assert.strictEqual(state.visibility.preflight.demo.allPassed, false);

  // 8) 单独撤回：预览→确认，保留私网
  calls.length = 0;
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{ confirmation_digest: "rev-digest" }} }}) }});
  await root.methods.visibilityPreviewRevoke.call(state, "demo");
  assert.strictEqual(calls[0].path, "/api/visibility/instances/demo/revoke");
  assert.strictEqual(calls[0].body.preview, true);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, "public": false }}) }});
  await root.methods.visibilityApplyRevoke.call(state, "demo");
  assert.strictEqual(calls[1].body.previewDigest, "rev-digest");
  assert.strictEqual(calls[1].body.confirmed, true);
}}
run().catch(e => {{ console.error(e); process.exitCode = 1; }});
"""
    _run_node(script)



def test_w11_frontend_regression_contracts() -> None:
    script = (
        "const appPath = " + repr(str(APP_JS)) + ";\n"
        + r"""
const appBody = fs.readFileSync(appPath, "utf8");
const copied = [];
const toasts = [];
const focusLog = [];
let clearedTimers = 0;
const fakeDoc = {
  querySelectorAll: function () {
    return [
      { getAttribute: () => "instance-public:demo", focus: () => focusLog.push("public-error") },
      { getAttribute: () => "instance-private:demo", focus: () => focusLog.push("private-error") },
      { getAttribute: () => "management", focus: () => focusLog.push("management-error") },
    ];
  },
  querySelector: function (sel) { return { focus: () => focusLog.push("fallback:" + sel) }; },
};
const context = {
  window: { __LWA_TEST_HOOKS__: {}, LWA: { friendlyApiMessage: (x) => x } },
  console,
  navigator: { clipboard: { writeText: (t) => { copied.push(t); return Promise.resolve(); } } },
};
vm.runInNewContext(appBody, context);
let root;
const calls = [];
let responses = [];
let fetchImpl = function (path, opts) {
  calls.push({ path, method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null });
  if (responses.length) return Promise.resolve(responses.shift());
  return Promise.resolve(defaultResponse(path));
};
function jsonResponse(data, headers) {
  return { ok: true, status: 200, headers: { get: (k) => (headers && headers[k]) || null }, json: () => Promise.resolve(data) };
}
function errResponse(status, body) {
  return { ok: false, status: status, statusText: "Error", headers: { get: () => null }, json: () => Promise.resolve(body) };
}
function baseSnapshot(overrides) {
  return Object.assign({
    ok: true, model: "visibility-v1", readOnly: true,
    workspaceRevision: 11, revision: 11, visibilityRevision: 11,
    managerPort: 18888,
    localRecoveryUrl: "http://127.0.0.1:18888/",
    localRecoveryAvailable: false,
    localRecoveryHint: "本机回环恢复提示",
    managementTransport: {
      scope: "lan", requiresHttps: true, tlsMode: "internal", port: 9443, ready: true,
      reasons: [], rootFingerprint: "AA:BB:CC", exportCommand: "lwa ca export --out ca.crt",
    },
    gateway: {
      restricted: true, actualGateway: "builtin", expectedGateway: "caddy",
      reasons: ["需要 Caddy"], restrictions: ["builtin 受限"], steps: ["安装 Caddy 后切换"],
    },
    management: { scope: "local", networks: [] },
    applicationDefault: { "private": ["lan"] },
    outlet: {
      enabled: true,
      dependencies: [{ instance_id: "demo", mode: "loopback", listen_host: "127.0.0.1", listen_port: 42000 }],
      empty: false,
      capability: { ready: false, backend: "builtin", caddyAvailable: false, reasons: ["builtin 不支持出口"], restrictions: ["受限"], steps: ["安装 Caddy"] },
      publicListening: false, publicListeningStatus: "unknown",
    },
    instances: {
      demo: {
        instanceId: "demo", instanceIdentity: "id-demo", managed: true, identityState: "active", statusLabel: "已生效", reason: "", policyRevision: 3,
        authorized: { "private": ["lan"], public: { mode: "loopback", addressFamily: "ipv4", listenHost: "127.0.0.1", listenPort: 42000 } },
        lanNetworks: ["192.168.1.0/24"], availableAliases: ["demo"],
        recommendedUrls: [{ kind: "private-lan", url: "http://192.168.1.10:8080/demo/", note: "only alias" }],
        addressWarnings: ["地址提示示例"], noRouteReason: "", possiblyPublic: false,
        runtimeConfig: { status: "matched", detail: "ok" }, listeners: { status: "ok" },
      },
    },
  }, overrides || {});
}
function defaultResponse(path) {
  if (path === "/api/visibility") return jsonResponse(baseSnapshot(), { "X-LWA-API-Version": "1" });
  if (path === "/api/instances") return jsonResponse({ ok: true, instances: [] });
  if (path === "/api/network-context") return jsonResponse({ available: false });
  return jsonResponse({ ok: true });
}
context.window.LWA.createManagerApp(
  { createApp: component => { root = component; return {}; } },
  {
    fetch: (path, opts) => fetchImpl(path, opts),
    document: fakeDoc,
    location: { hostname: "127.0.0.1", search: "", pathname: "/" },
    sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    history: { replaceState: () => {} },
    setInterval: () => 0,
    setTimeout: (fn) => { fn(); return 0; },
    clearTimeout: () => {},
    clearInterval: () => { clearedTimers += 1; },
  }
);
const state = root.data();
Object.assign(state, root.methods);
state.toast = (msg, kind) => toasts.push([msg, kind]);
const tick = () => new Promise(r => setImmediate(r));
async function run() {
  // ---- 加载快照：恢复字段、网关步骤、路径/接收、实例字段 ----
  calls.length = 0;
  responses = [jsonResponse(baseSnapshot(), { "X-LWA-API-Version": "1" })];
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(state.visibility.managerPort, 18888);
  assert.strictEqual(state.visibility.localRecoveryUrl, "http://127.0.0.1:18888/");
  assert.strictEqual(state.visibility.localRecoveryAvailable, false);
  assert.ok(root.methods.visibilityRecoveryUrl.call(state).includes("18888"));
  assert.ok(root.methods.visibilityRecoveryHint.call(state).includes("本机回环恢复提示"));
  assert.ok(root.methods.visibilityTransportText.call(state).includes("HTTPS"));
  assert.ok(root.methods.visibilityTransportText.call(state).includes("AA:BB:CC"));
  assert.ok(root.methods.visibilityGatewayText.call(state).includes("实际网关受限"));
  assert.ok(root.methods.visibilityGatewayText.call(state).includes("builtin"));
  assert.ok(!root.methods.visibilityGatewayText.call(state).includes("安装 Caddy 后切换"));
  assert.strictEqual(root.methods.visibilityGatewaySteps.call(state).length, 1);
  assert.strictEqual(state.visibility.workspaceRevision, 11);
  assert.strictEqual(state.visibility.instanceLanNetworks.demo, "192.168.1.0/24");
  assert.strictEqual(root.methods.visibilityInstanceMeta.call(state, state.visibility.snapshot.instances.demo), "已生效");
  assert.ok(root.methods.visibilityPublicBindingText.call(state, state.visibility.snapshot.instances.demo).includes("loopback"));
  assert.ok(root.methods.visibilityRuntimeStateText.call(state, state.visibility.snapshot.instances.demo).includes("运行配置"));
  assert.strictEqual(root.methods.visibilityLoopbackOrigin.call(state, "demo"), "http://127.0.0.1:42000");
  assert.ok(state.visibility.gateway === undefined); // 网关保留在 snapshot

  // ---- 私网预览/应用：不发 public 草稿；带 expectedRevision/lanNetworks/operationId；成功后清草稿并刷新主列表 ----
  calls.length = 0;
  state.visibility.instancePrivate = { demo: ["lan", "tailscale"] };
  state.visibility.instanceLanNetworks = { demo: "10.0.0.0/8" };
  responses.push(jsonResponse({ ok: true, preview: {
    confirmation_digest: "priv-dig", blocked: false, requires_confirmation: false,
    target_policy: { "private": ["lan", "tailscale"], public: { mode: "loopback" } },
    current_public_binding: { mode: "loopback", listen_host: "127.0.0.1", listen_port: 42000 },
    added: [{ kind: "private", scope: "tailscale" }], removed: [],
    current_lan_networks: ["192.168.1.0/24"], target_lan_networks: ["10.0.0.0/8"],
  } }));
  await root.methods.visibilityPreviewInstancePrivate.call(state, "demo");
  assert.strictEqual(calls[0].path, "/api/visibility/instances/demo/preview");
  assert.deepStrictEqual(calls[0].body["private"], ["lan", "tailscale"]);
  assert.deepStrictEqual(calls[0].body.lanNetworks, ["10.0.0.0/8"]);
  assert.strictEqual(calls[0].body.expectedRevision, 3);
  assert.strictEqual(calls[0].body.public, undefined);
  assert.strictEqual(calls[0].body.mode, undefined);
  assert.ok(root.methods.visibilityEntryList.call(state, state.visibility.instancePrivatePreview.demo.added).includes("私网 tailscale"));
  responses.push(jsonResponse({ ok: true }));
  await root.methods.visibilityApplyInstancePrivate.call(state, "demo");
  const privApply = calls.filter(c => c.path.endsWith("/apply"))[0];
  assert.strictEqual(privApply.path, "/api/visibility/instances/demo/apply");
  assert.strictEqual(privApply.body.previewDigest, "priv-dig");
  assert.strictEqual(privApply.body.expectedRevision, 3);
  assert.ok(typeof privApply.body.operationId === "string" && privApply.body.operationId.length > 0);
  assert.strictEqual(privApply.body.public, undefined);
  assert.strictEqual(privApply.body.mode, undefined);
  assert.strictEqual(state.visibility.instancePrivate.demo, undefined);
  assert.strictEqual(state.visibility.instanceLanNetworks.demo, undefined);
  assert.ok(calls.some(c => c.path === "/api/visibility"));
  assert.ok(calls.some(c => c.path === "/api/stats"));
  await tick();

  // ---- 公网预览/切自检/应用：不夹带私网草稿；addressFamily 与所选方式；应用后保留回环来源可复制 ----
  calls.length = 0;
  state.visibility.instancePrivate = { demo: ["tailscale"] };
  state.visibility.instanceMode = { demo: "loopback" };
  state.visibility.instanceHost = { demo: "127.0.0.1" };
  state.visibility.instancePort = { demo: 42000 };
  state.visibility.instanceAddressFamily = { demo: "ipv6" };
  responses.push(jsonResponse({ ok: true, preview: {
    confirmation_digest: "pub-dig", requires_confirmation: true, mode: "loopback",
    protocol: "http", listen_host: "127.0.0.1", listen_port: 42000, address_family: "ipv6",
    blocked: false, warnings: [], loopback_guide: { origin: "http://127.0.0.1:42000" }, security_checks: [],
  } }));
  await root.methods.visibilityPreviewInstance.call(state, "demo");
  assert.strictEqual(calls[0].path, "/api/visibility/instances/demo/preview");
  assert.strictEqual(calls[0].body.mode, "loopback");
  assert.strictEqual(calls[0].body.addressFamily, "ipv6");
  assert.strictEqual(calls[0].body.expectedRevision, 3);
  assert.strictEqual(calls[0].body["private"], undefined);
  responses.push(jsonResponse({ ok: true, instanceId: "demo", mode: "loopback", checks: [], allPassed: true }));
  await root.methods.visibilityPreflight.call(state, "demo");
  const preflightCall = calls.filter(c => c.path === "/api/visibility/preflight")[0];
  assert.strictEqual(preflightCall.body.mode, "loopback");
  responses.push(jsonResponse({ ok: true, mode: "loopback", loopback_guide: { origin: "http://127.0.0.1:42000" } }));
  await root.methods.visibilityApplyInstance.call(state, "demo");
  const pubApply = calls.filter(c => c.path.endsWith("/apply"))[0];
  assert.strictEqual(pubApply.body.mode, "loopback");
  assert.strictEqual(pubApply.body.expectedRevision, 3);
  assert.ok(typeof pubApply.body.operationId === "string" && pubApply.body.operationId.length > 0);
  assert.strictEqual(pubApply.body["private"], undefined);
  assert.ok(!state.visibility.instancePreview.demo);
  await tick();
  assert.strictEqual(root.methods.visibilityLoopbackOrigin.call(state, "demo"), "http://127.0.0.1:42000");
  root.methods.visibilityCopyLoopback.call(state, "demo");
  await tick();
  assert.deepStrictEqual(copied, ["http://127.0.0.1:42000"]);

  // ---- 错误焦点与私网/公网错误分离 ----
  calls.length = 0;
  state.visibility.instanceMode.demo = "";
  const beforeFocus = focusLog.length;
  await root.methods.visibilityPreviewInstance.call(state, "demo");
  assert.strictEqual(calls.length, 0);
  assert.ok(state.visibility.instanceError.demo.includes("必须显式选择"));
  assert.ok(!state.visibility.instancePrivateError.demo);
  assert.ok(focusLog.length > beforeFocus);
  state.visibility.instanceError.demo = "";
  responses.push(errResponse(409, { ok: false, error: { code: "stale_preview", message: "预览过期" } }));
  await root.methods.visibilityPreviewInstancePrivate.call(state, "demo");
  assert.ok(state.visibility.instancePrivateError.demo.includes("409"));
  assert.ok(state.visibility.instancePrivateError.demo.includes("失败"));
  assert.ok(!state.visibility.instancePrivateError.demo.includes("加载失败"));
  assert.strictEqual(state.visibility.instanceError.demo, "");
  await tick();

  // ---- 表单变更使旧预览失效；管理面/默认值不会把旧目标落盘 ----
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, preview: {
    confirmationDigest: "mgmt-digest", target: { scope: "lan", networks: ["192.168.1.0/24"] },
    losesSessionAccess: false, requiresConfirmation: true, blocked: false,
  } }));
  state.visibility.management.scope = "lan";
  state.visibility.management.networksText = "192.168.1.0/24";
  await root.methods.visibilityPreviewManagement.call(state);
  assert.strictEqual(calls[0].body.expectedRevision, 11);
  state.visibility.management.scope = "tailscale";
  calls.length = 0;
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(calls.filter(c => c.path.endsWith("/apply")).length, 0);
  assert.strictEqual(state.visibility.management.preview, null);
  assert.ok(state.visibility.management.error.includes("重新预览"));
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, preview: {
    confirmationDigest: "def-digest", target: { "private": ["lan"] }, retroactive: false,
  } }));
  state.visibility.defaults["private"] = ["lan", "tailscale"];
  await root.methods.visibilityPreviewDefaults.call(state);
  assert.strictEqual(calls[0].body.expectedRevision, 11);
  state.visibility.defaults["private"] = ["tailscale"];
  calls.length = 0;
  await root.methods.visibilityApplyDefaults.call(state);
  assert.strictEqual(calls.filter(c => c.path.endsWith("/apply")).length, 0);
  assert.ok(state.visibility.defaults.error.includes("重新预览"));

  // ---- 幂等键、提交锁与 expectedRevision ----
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, preview: {
    confirmationDigest: "mgmt-lock", target: { scope: "local", networks: [] },
    losesSessionAccess: false, requiresConfirmation: true, blocked: false,
  } }));
  state.visibility.management.scope = "local";
  state.visibility.management.networksText = "";
  await root.methods.visibilityPreviewManagement.call(state);
  calls.length = 0;
  let releaseApply = null;
  fetchImpl = function (path, opts) {
    calls.push({ path, method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null });
    if (path.endsWith("/management/apply")) {
      return new Promise(resolve => { releaseApply = () => resolve(jsonResponse({ ok: true, changed: true })); });
    }
    return Promise.resolve(defaultResponse(path));
  };
  const p1 = root.methods.visibilityApplyManagement.call(state);
  const p2 = root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(calls.filter(c => c.path.endsWith("/apply")).length, 1);
  const lockBody = calls.filter(c => c.path.endsWith("/apply"))[0].body;
  assert.strictEqual(lockBody.expectedRevision, 11);
  assert.ok(typeof lockBody.operationId === "string" && lockBody.operationId.length > 0);
  releaseApply();
  await Promise.all([p1, p2]);
  await tick();
  fetchImpl = function (path, opts) {
    calls.push({ path, method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null });
    if (responses.length) return Promise.resolve(responses.shift());
    return Promise.resolve(defaultResponse(path));
  };

  // ---- 管理面会话失联：不立即重载必然 403 的快照，展示本机恢复提示 ----
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, preview: {
    confirmationDigest: "mgmt-lost", target: { scope: "tailscale", networks: [] },
    losesSessionAccess: true, localRecoveryUrl: "http://127.0.0.1:18888/", localRecoveryAvailable: true,
    blocked: false, requiresConfirmation: true,
  } }));
  state.visibility.management.scope = "tailscale";
  state.visibility.management.networksText = "";
  await root.methods.visibilityPreviewManagement.call(state);
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, sessionLost: true, localRecoveryUrl: "http://127.0.0.1:18888/", localRecoveryAvailable: true }));
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(state.visibility.management.lost, true);
  assert.ok(state.visibility.management.recoveryNotice.includes("18888"));
  assert.strictEqual(calls.filter(c => c.path === "/api/visibility" && c.method === "GET").length, 0);
  assert.ok(toasts.some(t => t[1] === "warn" && t[0].includes("18888")));

  // ---- 出口停用二次确认 + 409 部分失败仍提示可能公开并刷新 ----
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, preview: {
    confirmationDigest: "off-digest", currentEnabled: true, targetEnabled: false,
    needsRevocation: true, requiresConfirmation: true, blocked: false,
    dependencies: [{ instance_id: "demo", mode: "loopback" }], reenableRule: "不恢复旧授权",
  } }));
  await root.methods.visibilityPreviewOutlet.call(state, false);
  assert.strictEqual(calls[0].body.expectedRevision, 11);
  calls.length = 0;
  await root.methods.visibilityApplyOutlet.call(state);
  assert.strictEqual(calls.filter(c => c.path.endsWith("/apply")).length, 0);
  assert.ok(state.visibility.outletError.includes("二次确认"));
  state.visibility.outletConfirmStop = true;
  responses.push(errResponse(409, {
    ok: false, error: { code: "outlet_partial_failure", message: "部分失败" },
    possiblyPublic: true, failed: { demo: "仍公开" }, note: "部分实例仍公开",
  }));
  await root.methods.visibilityApplyOutlet.call(state);
  assert.strictEqual(state.visibility.outletPreview, null);
  assert.ok(state.visibility.outletError.includes("可能仍公开"));
  assert.ok(state.visibility.outletError.includes("重试"));
  assert.ok(calls.some(c => c.path === "/api/visibility"));
  assert.ok(calls.some(c => c.path === "/api/stats"));
  assert.ok(toasts.some(t => t[1] === "warn" && t[0].includes("可能仍公开")));
  await tick();

  // ---- 撤回：预览带 expectedRevision；失败清旧预览、刷新快照并提供重试入口 ----
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, preview: {
    confirmation_digest: "rev-dig", blocked: false,
    removed: [{ kind: "public", mode: "loopback", listen_host: "127.0.0.1", listen_port: 42000 }],
  } }));
  await root.methods.visibilityPreviewRevoke.call(state, "demo");
  assert.strictEqual(calls[0].body.preview, true);
  assert.strictEqual(calls[0].body.expectedRevision, 3);
  assert.strictEqual(state.visibility.revokePreview.demo.confirmation_digest, "rev-dig");
  calls.length = 0;
  responses.push(errResponse(409, { ok: false, error: { code: "stale_preview", message: "撤回未完成" } }));
  await root.methods.visibilityApplyRevoke.call(state, "demo");
  assert.ok(!state.visibility.revokePreview.demo);
  assert.ok(state.visibility.instanceError.demo.includes("409"));
  assert.ok(state.visibility.instanceError.demo.includes("撤回"));
  assert.ok(calls.some(c => c.path === "/api/visibility"));
  assert.ok(calls.some(c => c.path === "/api/stats"));
  await tick();

  // ---- 阻塞预览不能确认；取消预览恢复草稿 ----
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, preview: {
    confirmation_digest: "blocked-dig", mode: "loopback", listen_host: "127.0.0.1", listen_port: 42000,
    blocked: true, blocked_reasons: ["端口被占用"], requires_confirmation: true,
  } }));
  state.visibility.instanceMode.demo = "loopback";
  state.visibility.instanceHost.demo = "127.0.0.1";
  state.visibility.instancePort.demo = 42000;
  await root.methods.visibilityPreviewInstance.call(state, "demo");
  calls.length = 0;
  await root.methods.visibilityApplyInstance.call(state, "demo");
  assert.strictEqual(calls.filter(c => c.path.endsWith("/apply")).length, 0);
  assert.ok(state.visibility.instanceError.demo.includes("阻塞"));
  root.methods.visibilityCancelInstancePublic.call(state, "demo");
  assert.strictEqual(state.visibility.instancePreview.demo, null);
  // 取消公网预览应恢复快照中当前已保存的公网绑定（而非清空表单）。
  assert.strictEqual(state.visibility.instanceMode.demo, "loopback");
  assert.strictEqual(state.visibility.instanceHost.demo, "127.0.0.1");
  assert.strictEqual(state.visibility.instancePort.demo, 42000);
  assert.strictEqual(state.visibility.instanceAddressFamily.demo, "ipv4");
  state.visibility.management.scope = "lan";
  root.methods.visibilityCancelManagement.call(state);
  assert.strictEqual(state.visibility.management.scope, "local");
  root.methods.visibilityCancelOutlet.call(state);
  assert.strictEqual(state.visibility.outletPreview, null);
  assert.strictEqual(state.visibility.outletConfirmStop, false);

  // ---- API 版本不兼容提示与恢复；legacy 模型识别 ----
  responses.push(jsonResponse(baseSnapshot(), { "X-LWA-API-Version": "999" }));
  await root.methods.loadVisibility.call(state);
  assert.ok(state.visibility.apiVersionError.includes("不兼容"));
  assert.ok(state.visibility.apiVersionError.includes("999"));
  await state.refresh({skipVisibility:true});
  assert.ok(state.visibilityActionsBlocked()); // 普通状态轮询不能解除版本冲突
  responses.push(jsonResponse(baseSnapshot(), { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(state.visibility.apiVersionError, "");
  responses.push(jsonResponse({ ok: true, model: "legacy", instances: {} }, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(root.methods.visibilityIsLegacy.call(state), true);

  // ---- refresh 同步可见范围；skipVisibility 不重复拉取 ----
  calls.length = 0;
  responses = [jsonResponse(baseSnapshot(), { "X-LWA-API-Version": "1" })];
  await root.methods.refresh.call(state);
  const refreshCalls = calls.slice();
  assert.ok(refreshCalls.some(c => c.path === "/api/visibility"));
  calls.length = 0;
  await root.methods.refresh.call(state, { skipVisibility: true });
  assert.ok(!calls.some(c => c.path === "/api/visibility"));
  await tick();
}
run().catch(e => { console.error(e); process.exitCode = 1; });

// ---- mounted：远程无 token 不发起请求（避免 401 误报）----
const remoteCalls = [];
let remoteRoot = null;
const remoteContext = {
  window: { __LWA_TEST_HOOKS__: {}, LWA: { friendlyApiMessage: (x) => x } },
  console,
};
vm.runInNewContext(appBody, remoteContext);
remoteContext.window.LWA.createManagerApp(
  { createApp: component => { remoteRoot = component; return {}; } },
  {
    fetch: (path, opts) => { remoteCalls.push(path); return Promise.resolve(jsonResponse({ ok: true })); },
    document: { getElementById: () => ({ focus: () => {}, select: () => {}, addEventListener: () => {} }), addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [] },
    location: { hostname: "10.0.0.5", search: "", pathname: "/" },
    sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    history: { replaceState: () => {} },
    setInterval: () => 0,
    setTimeout: (fn) => { fn(); return 0; },
    clearTimeout: () => {},
    clearInterval: () => {},
  }
);
const remoteState = remoteRoot.data();
Object.assign(remoteState, remoteRoot.methods);
remoteRoot.mounted.call(remoteState);
assert.strictEqual(remoteState.needToken, true);
assert.strictEqual(remoteCalls.length, 0, "远程未登录挂载不得触发 /api/visibility 401");
"""
    )
    _run_node(script)

def test_two_instance_revoke_only_one_ui_contract() -> None:
    """W11 退出条件：两个公开实例只撤回一个，另一个授权与管理面保持。"""
    source = Path(__file__).resolve().parent / "test_visibility_public.py"
    text = source.read_text(encoding="utf-8")
    assert "revoke" in text and "private" in text
    # UI 方法按 instanceId 独立保存预览与确认，不提供批量撤回按钮；
    # 模板逐实例渲染撤回预览与确认按钮，另一个实例仍独立保留授权。
    app_js = APP_JS.read_text(encoding="utf-8")
    assert "visibilityApplyRevoke(inst.instanceId)" in app_js
    assert 'data-revoke-preview' in app_js
    assert "visibility.revokePreview[inst.instanceId]" in app_js
    assert "批量撤回" not in app_js


def test_real_browser_visibility_panel_preview_confirm_refresh(tmp_path, monkeypatch) -> None:
    """W11.05：真实浏览器（Playwright channel=chrome）验证 builtin 受限态禁用写控件并展示补装步骤。"""
    import socket
    import threading
    import time

    import pytest

    from tests.scripts._browser import launch_chrome, require_playwright_sync

    sync_api = require_playwright_sync()
    import uvicorn

    from local_webpage_access.config import load_config
    from local_webpage_access.init_workspace import init_workspace
    from local_webpage_access.manager_api import create_app, ensure_token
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
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_store import ensure_instance_identity

    root = tmp_path / "browser-ws"
    init_workspace(root, start_manager=False, static_gateway="builtin")
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    reg.upsert_from_manifest(
        InstanceManifest(
            id="demo",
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
    )
    ensure_instance_identity(reg, "demo", default_private=["lan"])
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)

    class _FakeGateway:
        is_test_double = True

        def apply_visibility(self, plan: dict) -> dict:
            return {"applied": True, "operation_id": plan.get("operation_id")}

        def verify_visibility(self, plan: dict, result: dict) -> dict:
            return {"ok": True}

        def rollback_visibility(self, plan: dict) -> None:
            return None

    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: _FakeGateway())

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    else:
        server.should_exit = True
        pytest.fail("uvicorn test server did not start")

    browser = None
    try:
            with sync_api.sync_playwright() as pw:
                browser = launch_chrome(pw)
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                requests: list[tuple[str, str]] = []
                page.on(
                    "request",
                    lambda req: requests.append((req.method, req.url)),
                )
                # 本机写请求必须携带 token（BUG-1363）；用一次性 ?token= 打开页面并保存。
                page.goto(
                    f"http://127.0.0.1:{port}/?token={token}",
                    wait_until="domcontentloaded",
                )
                page.wait_for_selector('[data-gateway-banner]', timeout=10000)
                assert not page.locator('[data-visibility-panel]').is_visible()
                page.locator('.topbar [data-network-settings]').click()
                page.wait_for_selector('[data-visibility-panel]', timeout=15000)
                panel = page.locator('[data-visibility-panel]')
                assert "网络可见范围" in panel.inner_text()
                for section in (
                    "management",
                    "defaults",
                    "outlet",
                ):
                    assert page.locator(f'[data-section="{section}"]').is_visible(), section
                page.locator(".visibility-support summary").click()
                assert page.locator('[data-section="support"]').is_visible()
                # builtin 受限：未核实到存活回环预览进程时不宣称已运行，仅提示可用本机预览
                page.wait_for_selector('[data-gateway-banner]', timeout=10000)
                banner = page.locator('[data-gateway-banner]').inner_text()
                assert "本机预览可用" in banner
                assert "未核实进程" in banner or "实际网关受限" in banner
                assert "builtin" in banner
                steps = page.locator('[aria-label="网关补装或切换指引"] li').all_inner_texts()
                assert any("Caddy" in line for line in steps)
                assert all(line not in banner for line in steps)
                # 管理面/默认值不提供 public 选项
                assert page.locator('[data-section="management"] option').all_inner_texts() == [
                    "local（仅本机）",
                    "lan（指定网段）",
                    "tailscale",
                ]
                defaults_text = page.locator('[data-section="defaults"]').inner_text().lower()
                assert "拒绝 public" in defaults_text
                # 受限模式禁用写操作控件（LAN/Tailscale/出口/实例私网/公网）
                assert page.locator('[data-section="management"] select').is_disabled()
                assert page.locator('[data-section="management"] option[value="lan"]').is_disabled()
                assert page.locator('[data-section="management"] option[value="tailscale"]').is_disabled()
                for box in page.locator('[data-section="defaults"] input[type="checkbox"]').all():
                    assert box.is_disabled()
                assert page.locator('[data-section="defaults"] button').first.is_disabled()
                assert page.locator('[data-section="outlet"] button').first.is_disabled()
                page.keyboard.press("Escape")
                assert page.locator('[data-op="network-public"][data-id="demo"]').is_disabled()
                page.locator('[data-op="network-private"][data-id="demo"]').click()
                private = page.locator('[data-section="instance-private"] [data-instance-id="demo"]')
                for box in private.locator('input[type="checkbox"]').all():
                    assert box.is_disabled()
                assert private.locator('input[type="text"]').is_disabled()
                for btn in private.locator("button").all():
                    assert btn.is_disabled()
                assert not page.locator('[data-section="instance-public"]').count()
                # 只读加载不产生自动写请求
                assert not any(
                    method == "POST" and "/api/visibility" in url for method, url in requests
                )
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        server.should_exit = True
        thread.join(timeout=5)
        reg.close()


def test_real_browser_visibility_non_restricted_preview_confirm_refresh(tmp_path, monkeypatch) -> None:
    """W11.02/06/10：非受限网关下真实浏览器验证预览摘要、表单失效、公网字段绑定与私网确认刷新。"""
    import json
    import socket
    import threading
    import time

    import pytest

    from tests.scripts._browser import launch_chrome, require_playwright_sync

    sync_api = require_playwright_sync()
    import uvicorn

    import local_webpage_access.manager_visibility_routes as routes_mod
    import local_webpage_access.visibility_publish as publish_mod
    import local_webpage_access.visibility_runtime as runtime_mod
    from local_webpage_access.config import load_config
    from local_webpage_access.init_workspace import init_workspace
    from local_webpage_access.manager_api import create_app, ensure_token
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
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_store import ensure_instance_identity, get_instance_state

    monkeypatch.setattr(runtime_mod, "caddy_available", lambda: True)
    monkeypatch.setattr(publish_mod, "caddy_available", lambda: True)

    class _FakeGateway:
        is_test_double = True

        def apply_visibility(self, plan: dict) -> dict:
            return {"applied": True, "operation_id": plan.get("operation_id")}

        def verify_visibility(self, plan: dict, result: dict) -> dict:
            return {"ok": True}

        def rollback_visibility(self, plan: dict) -> None:
            return None

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: _FakeGateway())

    root = tmp_path / "browser-ws-open"
    init_workspace(root, start_manager=False, static_gateway="caddy")
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    for iid, host_port, private in (
        ("demo", 21002, ["lan"]),
        ("other", 21003, ["lan"]),
    ):
        manifest = InstanceManifest(
            id=iid,
            name=iid.title(),
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=host_port),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        manifest.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(manifest)
        ensure_instance_identity(reg, iid, default_private=private)

    def _wait_public_mode(instance_id: str, expected: str | None) -> dict:
        limit = time.time() + 10
        current = None
        while time.time() < limit:
            check_reg = Registry(ws.db_path)
            check_reg.open()
            try:
                current = get_instance_state(check_reg, instance_id)
            finally:
                check_reg.close()
            if current and current.get("public_mode") == expected:
                return current
            time.sleep(0.1)
        raise AssertionError(
            f"{instance_id} public_mode 未变为 {expected!r}: {current!r}"
        )
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    else:
        server.should_exit = True
        pytest.fail("uvicorn test server did not start")

    browser = None
    try:
            with sync_api.sync_playwright() as pw:
                browser = launch_chrome(pw)
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                requests: list[tuple[str, str, str | None]] = []
                page.on(
                    "request",
                    lambda req: requests.append((req.method, req.url, req.post_data)),
                )
                # 本机写请求必须携带 token（BUG-1363）；用一次性 ?token= 打开页面并保存。
                page.goto(
                    f"http://127.0.0.1:{port}/?token={token}",
                    wait_until="domcontentloaded",
                )
                settings = page.locator(".topbar [data-network-settings]")
                demo_public = page.locator('[data-op="network-public"][data-id="demo"]')
                demo_private = page.locator('[data-op="network-private"][data-id="demo"]')
                other_publish = page.locator('[data-op="network-public"][data-id="other"]')
                page.wait_for_selector('[data-op="network-private"][data-id="demo"]:enabled')
                assert not page.locator("[data-visibility-panel]").is_visible()
                assert demo_public.is_disabled() and other_publish.is_disabled()
                assert "工作区公网出口" in demo_public.get_attribute("title")
                assert demo_public.bounding_box()["x"] < 1280
                assert page.locator(".cell-net .network-ops").count() == 2
                assert page.locator(".cell-name .network-ops").count() == 0
                assert page.locator(".th-address .address-modes").is_visible()
                assert page.locator('.th-address input[value="lan"]').is_checked()
                assert page.locator('.th-address input[value="public"]').count() == 1
                assert page.locator(".th-address .address-mode-explain").count() == 0
                assert page.locator(".table-wrap > .address-picker").count() == 0

                # 出口已停用，模拟仍有待核实的公网入口。只保留撤回路径。
                def _residual_risk(route) -> None:
                    resp = route.fetch()
                    data = resp.json()
                    data["instances"]["demo"]["possiblyPublic"] = True
                    route.fulfill(response=resp, json=data)

                page.route("**/api/visibility", _residual_risk)
                page.reload(wait_until="domcontentloaded")
                revoke = page.locator('[data-op="network-revoke"][data-id="demo"]')
                revoke.wait_for(timeout=10000)
                assert demo_public.is_disabled()
                assert not page.locator('[data-op="network-revoke"][data-id="other"]').count()
                revoke.click()
                public = page.locator('[data-instance-section="public"][data-instance-id="demo"]')
                assert public.get_by_role("button", name="重试/重新预览撤回公网").is_enabled()
                assert public.locator("select").count() == 0
                assert public.get_by_role("button", name="确认应用公网发布").count() == 0
                public.get_by_role("button", name="重试/重新预览撤回公网").click()
                public.locator("[data-revoke-preview]").wait_for(timeout=10000)
                assert public.get_by_role("button", name="确认只撤回公网").is_disabled()
                page.unroute("**/api/visibility", _residual_risk)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector('[data-op="network-private"][data-id="demo"]:enabled')
                assert not revoke.count()

                settings.click()
                assert page.locator('[data-instance-section]').count() == 0
                page.wait_for_selector('[data-visibility-panel]', timeout=15000)
                page.wait_for_selector('[data-gateway-status]', timeout=10000)
                assert page.locator('[data-gateway-banner]').count() == 0
                assert "实际网关" in page.locator('[data-gateway-status]').inner_text()

                # 管理面：预览展示摘要，不写配置；改表单使旧预览失效
                page.select_option('[data-section="management"] select', "lan")
                page.fill('[data-section="management"] input[type="text"]', "192.168.1.0/24")
                page.get_by_role("button", name="预览影响").click()
                page.wait_for_function(
                    "() => document.querySelector('[data-section=\"management\"]').innerText.includes('确认摘要：')",
                    timeout=10000,
                )
                assert any(
                    method == "POST" and url.endswith("/api/visibility/management/preview")
                    for method, url, _ in requests
                )
                assert not any(url.endswith("/api/visibility/management/apply") for _m, url, _ in requests)
                assert "scope: local" in ws.config_path.read_text(encoding="utf-8")
                page.select_option('[data-section="management"] select', "tailscale")
                assert page.locator('[data-section="management"] .visibility-preview').count() == 0

                # 默认值：预览展示，取消恢复
                defaults = page.locator('[data-section="defaults"]')
                defaults.locator('input[type="checkbox"]').nth(1).check()
                defaults.get_by_role("button", name="预览默认值").click()
                defaults.locator(".visibility-preview").wait_for(timeout=10000)
                defaults.get_by_role("button", name="取消预览").click()
                assert defaults.locator(".visibility-preview").count() == 0

                # 出口：激活预览可用且不自动应用
                outlet = page.locator('[data-section="outlet"]')
                outlet.get_by_role("button", name="预览激活出口").click()
                outlet.locator(".visibility-preview .visibility-digest").wait_for(timeout=10000)
                assert not any(url.endswith("/api/visibility/outlet/apply") for _m, url, _ in requests)
                assert demo_public.is_disabled() and other_publish.is_disabled()
                outlet.get_by_role("button", name="确认激活出口").click()
                deadline = time.time() + 10
                while time.time() < deadline:
                    if load_config(ws).visibility.outlet.enabled:
                        break
                    time.sleep(0.1)
                else:
                    pytest.fail("出口未激活")
                page.wait_for_function(
                    "() => document.querySelector('[data-section=\"outlet\"]').innerText.includes('已激活')",
                    timeout=10000,
                )

                assert not demo_public.is_disabled() and not other_publish.is_disabled()
                page.get_by_role("button", name="关闭网络设置").click()
                demo_public.click()
                assert page.locator("[data-instance-section]").count() == 1
                assert page.locator('[data-section="management"]').count() == 0
                # 公网：未选方式时预览被本地校验拦截，错误 alert 获得焦点且 aria-invalid
                public = page.locator(
                    '[data-section="instance-public"] [data-instance-id="demo"]'
                )
                public.get_by_role("button", name="预览公网发布/切换").click()
                page.wait_for_selector(
                    '[data-vis-error="instance-public:demo"]', timeout=10000
                )
                err = page.locator('[data-vis-error="instance-public:demo"]')
                assert err.get_attribute("role") == "alert"
                assert "必须显式选择" in err.inner_text()
                assert page.evaluate(
                    '() => document.activeElement && document.activeElement.getAttribute("data-vis-error")'
                ) == "instance-public:demo"
                assert public.locator("select").first.get_attribute("aria-invalid") == "true"
                # 选择 loopback + 地址族，预览请求只携带公网字段，不夹带私网草稿
                public.locator("select").first.select_option("loopback")
                public.locator('input[type="text"]').fill("127.0.0.1")
                public.locator('input[type="number"]').fill("42001")
                public.locator("select").nth(1).select_option("ipv4")
                requests.clear()
                public.get_by_role("button", name="预览公网发布/切换").click()
                public.locator(".visibility-preview .visibility-digest").wait_for(timeout=10000)
                preview_posts = [
                    json.loads(data)
                    for method, url, data in requests
                    if method == "POST"
                    and url.endswith("/api/visibility/instances/demo/preview")
                    and data
                ]
                assert preview_posts, requests
                body = preview_posts[-1]
                assert body["mode"] == "loopback"
                assert body["addressFamily"] == "ipv4"
                assert "private" not in body
                assert "private" not in body.get("requested", {})
                public.get_by_role("button", name="取消预览").click()

                page.keyboard.press("Escape")
                demo_private.click()
                assert page.locator('[data-instance-section]').count() == 1
                # 实例私网：预览→确认应用；公网授权保持为空；刷新后不再 POST
                private = page.locator(
                    '[data-section="instance-private"] [data-instance-id="demo"]'
                )
                # 此工作区默认仅本机，已有实例保留 LAN。套用默认只更新草稿，关闭后恢复。
                assert private.get_by_label("LAN", exact=True).is_checked()
                private.get_by_role("button", name="使用工作区默认值").click()
                assert not private.get_by_label("LAN", exact=True).is_checked()
                page.keyboard.press("Escape")
                demo_private.click()
                assert private.get_by_label("LAN", exact=True).is_checked()
                private.get_by_label("Tailscale", exact=True).check()
                private.get_by_role("button", name="预览私网变更").click()
                private.locator(".visibility-preview").wait_for(timeout=10000)
                assert not any(
                    url.endswith("/api/visibility/instances/demo/apply") for _m, url, _ in requests
                )
                # 挂起确认请求，验证真实 dialog 的关闭按钮和 Esc 均不能切走。
                pending_apply = []
                apply_path = "**/api/visibility/instances/demo/apply"
                page.route(apply_path, lambda route: pending_apply.append(route), times=1)
                with page.expect_request(apply_path):
                    private.get_by_role("button", name="确认应用私网变更").click()
                panel = page.locator("[data-visibility-panel]")
                panel.get_by_text("正在提交，请稍候…").wait_for(timeout=5000)
                assert panel.get_by_role("button", name="关闭网络设置").is_disabled()
                page.keyboard.press("Escape")
                assert private.is_visible()
                assert len(pending_apply) == 1
                pending_apply[0].continue_()
                panel.get_by_text("正在提交，请稍候…").wait_for(state="hidden", timeout=10000)
                assert panel.get_by_role("button", name="关闭网络设置").is_enabled()
                deadline = time.time() + 10
                state = None
                while time.time() < deadline:
                    reg2 = Registry(ws.db_path)
                    reg2.open()
                    try:
                        state = get_instance_state(reg2, "demo")
                    finally:
                        reg2.close()
                    if state and state.get("private_scope") == ["lan", "tailscale"]:
                        break
                    time.sleep(0.1)
                assert state is not None
                assert state["private_scope"] == ["lan", "tailscale"]
                assert state.get("public_mode") is None
                requests.clear()
                page.reload(wait_until="domcontentloaded")
                demo_private.click()
                page.wait_for_selector('[data-visibility-panel]', timeout=15000)
                page.wait_for_function(
                    "() => document.body.innerText.includes('已授权私网：lan, tailscale')",
                    timeout=10000,
                )
                assert not any(
                    method == "POST" and "/api/visibility" in url
                    for method, url, _ in requests
                )

                # 公网发布/切换：发布 demo loopback → 切换 direct → 发布 other
                page.keyboard.press("Escape")
                demo_public.click()
                public = page.locator(
                    '[data-section="instance-public"] [data-instance-id="demo"]'
                )
                public.locator("select").first.select_option("loopback")
                public.locator('input[type="text"]').fill("127.0.0.1")
                public.locator('input[type="number"]').fill("42010")
                public.locator("select").nth(1).select_option("ipv4")
                public.get_by_role("button", name="预览公网发布/切换").click()
                public.locator(".visibility-preview .visibility-digest").wait_for(timeout=10000)
                public.get_by_role("button", name="确认应用公网发布").click()
                _wait_public_mode("demo", "loopback")
                page.wait_for_function(
                    "() => document.querySelector('[data-section=\"instance-public\"] [data-instance-id=\"demo\"] [data-public-authorized]').innerText.includes('loopback')",
                    timeout=10000,
                )

                # 切换 loopback -> direct：预览确认后公网绑定更新
                public.locator("select").first.select_option("direct")
                public.locator('input[type="text"]').fill("203.0.113.10")
                public.locator('input[type="number"]').fill("42011")
                public.get_by_role("button", name="预览公网发布/切换").click()
                public.locator(".visibility-preview .visibility-digest").wait_for(timeout=10000)
                public.get_by_role("button", name="确认应用公网发布").click()
                _wait_public_mode("demo", "direct")
                page.wait_for_function(
                    "() => document.querySelector('[data-section=\"instance-public\"] [data-instance-id=\"demo\"] [data-public-authorized]').innerText.includes('direct')",
                    timeout=10000,
                )

                page.keyboard.press("Escape")
                other_publish.click()
                assert public.count() == 0
                other_public = page.locator(
                    '[data-section="instance-public"] [data-instance-id="other"]'
                )
                other_public.locator("select").first.select_option("loopback")
                other_public.locator('input[type="text"]').fill("127.0.0.1")
                other_public.locator('input[type="number"]').fill("42012")
                other_public.locator("select").nth(1).select_option("ipv4")
                other_public.get_by_role("button", name="预览公网发布/切换").click()
                other_public.locator(".visibility-preview .visibility-digest").wait_for(timeout=10000)
                other_public.get_by_role("button", name="确认应用公网发布").click()
                _wait_public_mode("other", "loopback")
                page.wait_for_function(
                    "() => document.querySelector('[data-section=\"instance-public\"] [data-instance-id=\"other\"] [data-public-authorized]').innerText.includes('loopback')",
                    timeout=10000,
                )

                # 两个公开实例只撤回 demo 一个，other 公网授权保持
                page.keyboard.press("Escape")
                demo_public.click()
                public.get_by_role("button", name="重试/重新预览撤回公网").click()
                public.locator('[data-revoke-preview]').wait_for(timeout=10000)
                assert other_public.locator('[data-revoke-preview]').count() == 0
                public.get_by_role("button", name="确认只撤回公网").click()
                _wait_public_mode("demo", None)
                _wait_public_mode("other", "loopback")
                page.wait_for_function(
                    "() => document.querySelector('[data-section=\"instance-public\"] [data-instance-id=\"demo\"] [data-public-authorized]').innerText.includes('无')",
                    timeout=10000,
                )

                # W11.06 双标签并发冲突：两标签基于同一修订预览 other 私网，标签 1 提交后标签 2 报 409 并刷新
                page2 = browser.new_page(viewport={"width": 1280, "height": 900})
                page2.goto(
                    f"http://127.0.0.1:{port}/?token={token}",
                    wait_until="domcontentloaded",
                )
                page.keyboard.press("Escape")
                for tab in (page, page2):
                    tab.locator('[data-op="network-private"][data-id="other"]').click()
                    assert tab.locator('[data-instance-section]').count() == 1
                priv_other_1 = page.locator(
                    '[data-section="instance-private"] [data-instance-id="other"]'
                )
                priv_other_2 = page2.locator(
                    '[data-section="instance-private"] [data-instance-id="other"]'
                )
                priv_other_1.get_by_label("Tailscale", exact=True).check()
                priv_other_1.get_by_role("button", name="预览私网变更").click()
                priv_other_1.locator(".visibility-preview").wait_for(timeout=10000)
                priv_other_2.get_by_label("Tailscale", exact=True).check()
                priv_other_2.get_by_role("button", name="预览私网变更").click()
                priv_other_2.locator(".visibility-preview").wait_for(timeout=10000)
                priv_other_1.get_by_role("button", name="确认应用私网变更").click()
                page.wait_for_function(
                    "() => document.querySelector('[data-section=\"instance-private\"] [data-instance-id=\"other\"]').innerText.includes('tailscale')",
                    timeout=10000,
                )
                priv_other_2.get_by_role("button", name="确认应用私网变更").click()
                priv_other_2.locator(".path-alias-error").wait_for(timeout=10000)
                assert priv_other_2.locator(".visibility-preview").count() == 0
                page2.wait_for_function(
                    "() => document.querySelector('[data-section=\"instance-private\"] [data-instance-id=\"other\"]').innerText.includes('tailscale')",
                    timeout=10000,
                )
                page2.close()

                # W11.06 撤回失败重试：注入 500 失败展示服务端真实报错并清旧预览，随后重新预览确认成功
                injected_500 = {"done": False}

                def _fail_revoke_once(route) -> None:
                    raw = route.request.post_data or ""
                    if (not injected_500["done"]) and '"confirmed":true' in raw.replace(" ", ""):
                        injected_500["done"] = True
                        route.fulfill(
                            status=500,
                            content_type="application/json",
                            body=json.dumps(
                                {
                                    "ok": False,
                                    "error": {
                                        "code": "gateway_apply_error",
                                        "message": "注入网关重载失败",
                                    },
                                }
                            ),
                        )
                        return
                    route.continue_()

                page.keyboard.press("Escape")
                other_publish.click()
                assert "loopback" in other_public.locator("[data-public-authorized]").inner_text()
                page.route("**/api/visibility/instances/other/revoke", _fail_revoke_once)
                other_public.get_by_role("button", name="重试/重新预览撤回公网").click()
                other_public.locator("[data-revoke-preview]").wait_for(timeout=10000)
                other_public.get_by_role("button", name="确认只撤回公网").click()
                other_public.locator(".path-alias-error").wait_for(timeout=10000)
                assert "注入网关重载失败" in other_public.locator(".path-alias-error").inner_text()
                assert other_public.locator("[data-revoke-preview]").count() == 0
                _wait_public_mode("other", "loopback")
                page.unroute("**/api/visibility/instances/other/revoke", _fail_revoke_once)
                other_public.get_by_role("button", name="重试/重新预览撤回公网").click()
                other_public.locator("[data-revoke-preview]").wait_for(timeout=10000)
                other_public.get_by_role("button", name="确认只撤回公网").click()
                _wait_public_mode("other", None)

                # W11.06 网络中断与恢复：中断 /api/visibility 阻断写操作，恢复后重新加载恢复可用
                def _abort_visibility(route) -> None:
                    route.abort("failed")

                page.keyboard.press("Escape")
                settings.click()
                page.route("**/api/visibility", _abort_visibility)
                page.locator('[data-visibility-panel]').get_by_role("button", name="刷新状态").click()
                page.locator('[data-visibility-panel] .remove-dialog-error').wait_for(timeout=10000)
                assert page.locator('[data-section="outlet"] button').first.is_disabled()
                assert demo_public.is_disabled() and demo_private.is_disabled()
                page.unroute("**/api/visibility", _abort_visibility)
                page.locator('[data-visibility-panel]').get_by_role("button", name="刷新状态").click()
                page.wait_for_function(
                    "() => !document.querySelector('[data-section=\"outlet\"] button').disabled",
                    timeout=10000,
                )

                # W11.06 API 版本不兼容阻断与恢复
                def _bad_api_version(route) -> None:
                    resp = route.fetch()
                    headers = dict(resp.headers)
                    headers["x-lwa-api-version"] = "999"
                    route.fulfill(response=resp, headers=headers)

                page.route("**/api/visibility", _bad_api_version)
                page.locator('[data-visibility-panel]').get_by_role("button", name="刷新状态").click()
                page.wait_for_function(
                    "() => { const el = document.querySelector('[data-visibility-panel] [data-vis-error=\"api-version\"]'); return !!el && el.innerText.includes('999') && document.querySelector('[data-section=\"outlet\"] button').disabled; }",
                    timeout=10000,
                )
                assert demo_public.is_disabled() and demo_private.is_disabled()
                page.unroute("**/api/visibility", _bad_api_version)
                page.locator('[data-visibility-panel]').get_by_role("button", name="刷新状态").click()
                page.wait_for_function(
                    "() => !document.querySelector('[data-section=\"outlet\"] button').disabled",
                    timeout=10000,
                )

                # 停用预览不改变可用性。提交并刷新后，两个公网按钮一起置灰。
                outlet.get_by_role("button", name="预览停用出口").click()
                outlet.get_by_role("checkbox").check()
                assert not demo_public.is_disabled()
                outlet.get_by_role("button", name="确认停用出口").click()
                outlet.get_by_role("button", name="预览激活出口").wait_for()
                assert demo_public.is_disabled() and other_publish.is_disabled()
                assert not demo_private.is_disabled()

                # 窄屏：可见范围输入不超出面板
                page.set_viewport_size({"width": 390, "height": 844})
                overflow = page.evaluate(
                    """() => {
                      const panel = document.querySelector('[data-visibility-panel]');
                      const inputs = Array.from(panel.querySelectorAll('input, select'));
                      return inputs.some(el => el.getBoundingClientRect().right > window.innerWidth + 1);
                    }"""
                )
                assert overflow is False
                page.keyboard.press("Escape")
                page.wait_for_selector(".address-picker-narrow", timeout=5000)
                page.wait_for_selector(".cell-name .network-ops", timeout=5000)
                assert page.locator(".th-address").count() == 0
                assert page.locator('.address-picker-narrow input[value="lan"]').is_checked()
                assert page.locator(".cell-name .network-ops").count() == 2
                assert page.locator(".cell-net").count() == 0
                assert demo_public.bounding_box()["x"] + demo_public.bounding_box()["width"] <= 390
                demo_private.click()
                assert private.evaluate("(el) => el.scrollWidth <= el.clientWidth")

    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        server.should_exit = True
        thread.join(timeout=5)
        reg.close()


def test_w11_frontend_remaining_defects_contracts() -> None:
    script = (
        "const appPath = " + repr(str(APP_JS)) + ";\n"
        + r"""
const appBody = fs.readFileSync(appPath, "utf8");
const copied = [];
const toasts = [];
const focusLog = [];
let clearedTimers = 0;
const fakeDoc = {
  querySelectorAll: function () {
    return [
      { getAttribute: () => "support", focus: () => focusLog.push("support-error") },
      { getAttribute: () => "instance-public:demo", focus: () => focusLog.push("public-error") },
      { getAttribute: () => "instance-private:demo", focus: () => focusLog.push("private-error") },
      { getAttribute: () => "management", focus: () => focusLog.push("management-error") },
    ];
  },
  querySelector: function (sel) { return { focus: () => focusLog.push("fallback:" + sel) }; },
};
const context = {
  window: { __LWA_TEST_HOOKS__: {}, LWA: { friendlyApiMessage: (x) => x } },
  console,
  navigator: { clipboard: { writeText: (t) => { copied.push(t); return Promise.resolve(); } } },
};
vm.runInNewContext(appBody, context);
let root;
const calls = [];
let responses = [];
let currentSnapshot = null;
let customFetch = null;
function defaultResponse(path) {
  if (path === "/api/visibility") return jsonResponse(currentSnapshot || baseSnapshot(), { "X-LWA-API-Version": "1" });
  if (path === "/api/instances") return jsonResponse({ ok: true, instances: [] });
  if (path === "/api/network-context") return jsonResponse({ available: false });
  return jsonResponse({ ok: true });
}
let fetchImpl = function (path, opts) {
  calls.push({ path, method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null });
  if (customFetch) return customFetch(path, opts);
  if (responses.length) return Promise.resolve(responses.shift());
  return Promise.resolve(defaultResponse(path));
};
function jsonResponse(data, headers) {
  return { ok: true, status: 200, headers: { get: (k) => (headers && headers[k]) || null }, json: () => Promise.resolve(data) };
}
function errResponse(status, body) {
  return { ok: false, status: status, statusText: "Error", headers: { get: () => null }, json: () => Promise.resolve(body) };
}
function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}
function baseSnapshot(overrides) {
  return Object.assign({
    ok: true, model: "visibility-v1", readOnly: true,
    workspaceRevision: 11, revision: 11, visibilityRevision: 11,
    managerPort: 18888,
    localRecoveryUrl: "http://127.0.0.1:18888/",
    localRecoveryAvailable: false,
    localRecoveryHint: "本机回环恢复提示",
    managementTransport: { scope: "lan", requiresHttps: true, tlsMode: "internal", port: 9443, ready: true, reasons: [] },
    gateway: { restricted: false, actualGateway: "caddy", expectedGateway: "caddy", reasons: [], restrictions: [], steps: [] },
    management: { scope: "local", networks: [] },
    applicationDefault: { "private": ["lan"] },
    outlet: {
      enabled: false, dependencies: [], empty: true,
      capability: { ready: true, backend: "caddy", caddyAvailable: true, reasons: [], restrictions: [], steps: [] },
      publicListening: false, publicListeningStatus: "not_enabled",
    },
    applyState: { status: "ok", stage: "applied", blockReuse: false },
    reservations: [],
    instances: {
      demo: {
        instanceId: "demo", instanceIdentity: "id-demo", managed: true, orphan: false, writable: true, identityState: "active",
        statusLabel: "已生效", reason: "", policyRevision: 3,
        privateScopeSource: "default", privateScopeSourceLabel: "应用默认值",
        authorized: { "private": ["lan"], public: { mode: "loopback", addressFamily: "ipv4", listenHost: "127.0.0.1", listenPort: 42000 } },
        lanNetworks: ["192.168.1.0/24"], availableAliases: ["demo"],
        recommendedUrls: [], addressWarnings: [], noRouteReason: "", possiblyPublic: false,
        runtimeConfig: { status: "matched", detail: "ok" }, listeners: { status: "ok" },
      },
      blog: {
        instanceId: "blog", instanceIdentity: "id-blog", managed: true, orphan: false, writable: true, identityState: "active",
        statusLabel: "未公开/仅本机或私网", reason: "", policyRevision: 1,
        privateScopeSource: "import", privateScopeSourceLabel: "导入参数",
        authorized: { "private": ["lan", "tailscale"], public: null },
        lanNetworks: [], availableAliases: [], recommendedUrls: [], addressWarnings: [],
        noRouteReason: "", possiblyPublic: false,
        runtimeConfig: { status: "matched", detail: "" }, listeners: { status: "ok" },
      },
    },
  }, overrides || {});
}
context.window.LWA.createManagerApp(
  { createApp: component => { root = component; return {}; } },
  {
    fetch: (path, opts) => fetchImpl(path, opts),
    document: fakeDoc,
    location: { hostname: "127.0.0.1", search: "", pathname: "/" },
    sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    history: { replaceState: () => {} },
    setInterval: () => 0,
    setTimeout: (fn) => { fn(); return 0; },
    clearTimeout: () => {},
    clearInterval: () => { clearedTimers += 1; },
  }
);
const state = root.data();
Object.assign(state, root.methods);
state.toast = (msg, kind) => toasts.push([msg, kind]);
const tick = () => new Promise(r => setImmediate(r));
const callsTo = (frag) => calls.filter(c => c.path.includes(frag));
const applyCalls = () => calls.filter(c => c.method === "POST" && c.path.endsWith("/apply"));
async function run() {
  // ---- 加载快照：预填公网绑定、取消恢复、私网来源文本 ----
  currentSnapshot = baseSnapshot();
  calls.length = 0;
  responses = [jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" })];
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(state.visibility.instanceMode.demo, "loopback");
  assert.strictEqual(state.visibility.instanceHost.demo, "127.0.0.1");
  assert.strictEqual(state.visibility.instancePort.demo, 42000);
  assert.strictEqual(state.visibility.instanceAddressFamily.demo, "ipv4");
  assert.strictEqual(state.visibility.instanceMode.blog, "");
  assert.ok(root.methods.visibilityInstanceSourceText.call(state, state.visibility.snapshot.instances.demo).includes("应用默认值"));
  assert.ok(root.methods.visibilityInstanceSourceText.call(state, state.visibility.snapshot.instances.blog).includes("导入参数"));
  state.visibility.instanceMode.demo = "direct";
  state.visibility.instanceHost.demo = "203.0.113.9";
  state.visibility.instancePort.demo = 45555;
  root.methods.visibilityCancelInstancePublic.call(state, "demo");
  assert.strictEqual(state.visibility.instanceMode.demo, "loopback");
  assert.strictEqual(state.visibility.instanceHost.demo, "127.0.0.1");
  assert.strictEqual(state.visibility.instancePort.demo, 42000);
  assert.strictEqual(state.visibility.instanceAddressFamily.demo, "ipv4");

  // BUG-1356/57/58/61：轮询应保留未过期的编辑，且晚到的结果不能恢复旧预览。
  state.visibility.instanceHost.demo = "127.0.0.2";
  await state.refresh({poll: true});
  assert.strictEqual(state.visibility.instanceHost.demo, "127.0.0.2");
  for (const key of ["management", "applicationDefault", "gateway", "outlet", "ok"]) {
    const incomplete = baseSnapshot();
    delete incomplete[key];
    responses.push(jsonResponse(incomplete));
    await state.loadVisibility();
    assert.ok(state.visibilityActionsBlocked(), key);
    await state.loadVisibility();
  }
  const late = deferred();
  customFetch = () => late.promise;
  const waitCheck = state.visibilityPreflight("demo");
  state.visibility.instanceMode.demo = "direct";
  state.visibilityInvalidateInstancePublic("demo");
  late.resolve(jsonResponse({ok:true,checks:[]}));
  await waitCheck;
  assert.ok(!state.visibility.preflight.demo);
  const latePreview = deferred();
  customFetch = () => latePreview.promise;
  const waitPreview = state.visibilityPreviewDefaults();
  state.visibilityDefaultsChanged();
  latePreview.resolve(jsonResponse({ok:true,preview:{confirmationDigest:"stale", target:{private:["lan"]}}}));
  await waitPreview;
  assert.ok(!state.visibility.defaults.preview);
  customFetch = null;
  await state.loadVisibility();

  // ---- 预览结构/ok=false/缺摘要校验并禁用确认；合法响应恢复 ----
  for (const bad of [
    {},
    { ok: false, preview: { confirmationDigest: "d", target: { scope: "local", networks: [] } } },
    { ok: true, preview: { target: { scope: "local", networks: [] } } },
  ]) {
    calls.length = 0;
    state.visibility.management.scope = "local";
    state.visibility.management.networksText = "";
    responses.push(jsonResponse(bad, { "X-LWA-API-Version": "1" }));
    await root.methods.visibilityPreviewManagement.call(state);
    assert.strictEqual(state.visibility.management.preview, null);
    assert.ok(state.visibility.management.error.includes("不兼容"), state.visibility.management.error);
    assert.ok(state.visibility.apiContractError);
    assert.strictEqual(root.methods.visibilityActionsBlocked.call(state), true);
    calls.length = 0;
    await root.methods.visibilityApplyManagement.call(state);
    assert.strictEqual(applyCalls().length, 0);
    state.visibility.apiContractError = "";
  }
  // 各分区结构校验：默认值缺 target / 出口缺 targetEnabled / 私网缺增删表 / 公网缺 mode / 撤回缺摘要
  state.visibility.defaults["private"] = ["lan"];
  responses.push(jsonResponse({ ok: true, preview: { confirmationDigest: "d" } }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewDefaults.call(state);
  assert.strictEqual(state.visibility.defaults.preview, null);
  assert.ok(state.visibility.defaults.error.includes("不兼容"));
  state.visibility.apiContractError = "";
  responses.push(jsonResponse({ ok: true, preview: { confirmationDigest: "o", targetEnabled: true } }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewOutlet.call(state, true);
  assert.strictEqual(state.visibility.outletPreview, null);
  assert.ok(state.visibility.outletError.includes("不兼容"));
  state.visibility.apiContractError = "";
  responses.push(jsonResponse({ ok: true, preview: { confirmation_digest: "p" } }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewInstancePrivate.call(state, "demo");
  assert.ok(!state.visibility.instancePrivatePreview.demo);
  assert.ok(state.visibility.instancePrivateError.demo.includes("不兼容"));
  state.visibility.apiContractError = "";
  state.visibility.instanceMode.demo = "loopback";
  state.visibility.instanceHost.demo = "127.0.0.1";
  state.visibility.instancePort.demo = 42000;
  responses.push(jsonResponse({ ok: true, preview: { confirmation_digest: "pub" } }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewInstance.call(state, "demo");
  assert.ok(!state.visibility.instancePreview.demo);
  assert.ok(state.visibility.instanceError.demo.includes("不兼容"));
  state.visibility.apiContractError = "";
  responses.push(jsonResponse({ ok: true, preview: {} }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewRevoke.call(state, "demo");
  assert.ok(!state.visibility.revokePreview.demo);
  assert.ok(state.visibility.instanceError.demo.includes("不兼容"));
  state.visibility.apiContractError = "";
  // 合法预览清除接口错误并恢复确认能力
  responses.push(jsonResponse({ ok: true, preview: {
    confirmationDigest: "mgmt-ok", target: { scope: "local", networks: [] },
    losesSessionAccess: false, requiresConfirmation: true, blocked: false, changed: true,
  } }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewManagement.call(state);
  assert.strictEqual(state.visibility.management.preview.confirmationDigest, "mgmt-ok");
  assert.strictEqual(state.visibility.apiContractError, "");

  // ---- 应用响应 ok=false 不得提示成功并标记接口错误 ----
  calls.length = 0;
  responses.push(jsonResponse({ ok: false, error: { message: "backend failed" } }, { "X-LWA-API-Version": "1" }));
  const toastBefore = toasts.length;
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(applyCalls().length, 1);
  assert.ok(state.visibility.management.error.includes("不兼容"));
  assert.ok(state.visibility.apiContractError);
  assert.strictEqual(toasts.slice(toastBefore).some(t => t[1] === "success"), false);

  // ---- 加载乱序保护与失败 stale 标记 ----
  currentSnapshot = baseSnapshot();
  responses.push(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(state.visibility.apiContractError, "");
  assert.strictEqual(state.visibility.stale, false);
  const d1 = deferred();
  const d2 = deferred();
  const pendingVis = [d1, d2];
  customFetch = function (path) {
    if (path === "/api/visibility") return pendingVis.shift().promise;
    return Promise.resolve(defaultResponse(path));
  };
  const p1 = root.methods.loadVisibility.call(state);
  const p2 = root.methods.loadVisibility.call(state);
  d2.resolve(jsonResponse(baseSnapshot({
    managerPort: 22222, localRecoveryUrl: "http://127.0.0.1:22222/",
    management: { scope: "tailscale", networks: [] },
  }), { "X-LWA-API-Version": "1" }));
  await tick();
  assert.strictEqual(state.visibility.managerPort, 22222);
  assert.strictEqual(state.visibility.management.scope, "tailscale");
  d1.resolve(jsonResponse(baseSnapshot({
    managerPort: 11111, localRecoveryUrl: "http://127.0.0.1:11111/",
    management: { scope: "local", networks: [] },
  }), { "X-LWA-API-Version": "1" }));
  await Promise.all([p1, p2]);
  assert.strictEqual(state.visibility.managerPort, 22222);
  assert.strictEqual(state.visibility.management.scope, "tailscale");
  assert.strictEqual(state.visibility.loading, false);
  // 加载失败：保留旧快照但标记 stale，禁用写操作；刷新成功后恢复
  const oldSnapshot = state.visibility.snapshot;
  customFetch = function (path) {
    if (path === "/api/visibility") return Promise.reject(new Error("network down"));
    return Promise.resolve(defaultResponse(path));
  };
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(state.visibility.stale, true);
  assert.ok(state.visibility.error.includes("加载失败"));
  assert.strictEqual(state.visibility.snapshot, oldSnapshot);
  assert.strictEqual(root.methods.visibilityActionsBlocked.call(state), true);
  calls.length = 0;
  customFetch = null;
  await root.methods.visibilityPreviewOutlet.call(state, true);
  assert.ok(state.visibility.outletError.includes("过期") || state.visibility.outletError.includes("刷新"));
  assert.strictEqual(calls.length, 0);
  // 未知 model 响应拒绝
  responses.push(jsonResponse({ ok: true, model: "visibility-v999", instances: {} }, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(state.visibility.stale, true);
  assert.ok(state.visibility.apiContractError.includes("model"));
  assert.strictEqual(state.visibility.snapshot, oldSnapshot);
  // 正常刷新恢复 stale / 接口错误
  responses.push(jsonResponse(baseSnapshot(), { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(state.visibility.stale, false);
  assert.strictEqual(state.visibility.apiContractError, "");
  assert.strictEqual(root.methods.visibilityActionsBlocked.call(state), false);

  // ---- 孤儿/删除只读不入目标；constructor 实例不白屏 ----
  currentSnapshot = baseSnapshot({
    instances: {
      "constructor": {
        instanceId: "constructor", instanceIdentity: "id-constructor", managed: true, orphan: false, writable: true,
        identityState: "active", statusLabel: "已生效", reason: "", policyRevision: 2,
        authorized: { "private": ["lan"], public: { mode: "loopback", addressFamily: "ipv4", listenHost: "127.0.0.1", listenPort: 42111 } },
        lanNetworks: [], availableAliases: [], recommendedUrls: [], addressWarnings: [],
        runtimeConfig: { status: "matched", detail: "" }, listeners: { status: "ok" },
      },
      "orphan:demo:old": {
        instanceId: "demo", managed: true, orphan: true, writable: false,
        identityState: "deleted", statusLabel: "撤回未完成", reason: "孤儿旧身份",
        authorized: { "private": [], public: null }, recommendedUrls: [], addressWarnings: [],
        possiblyPublic: true,
      },
      "deleted": {
        instanceId: "deleted", managed: true, orphan: false, writable: false,
        identityState: "deleted", statusLabel: "撤回未完成", reason: "已删除身份",
        authorized: { "private": [], public: null }, recommendedUrls: [], addressWarnings: [],
      },
      "demo": {
        instanceId: "demo", instanceIdentity: "id-demo", managed: true, orphan: false, writable: true, identityState: "active",
        statusLabel: "已生效", reason: "", policyRevision: 3,
        authorized: { "private": ["lan"], public: { mode: "loopback", addressFamily: "ipv4", listenHost: "127.0.0.1", listenPort: 42000 } },
        lanNetworks: [], availableAliases: [], recommendedUrls: [], addressWarnings: [],
        runtimeConfig: { status: "matched", detail: "" }, listeners: { status: "ok" },
      },
    },
  });
  responses.push(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(state.visibility.instanceMode["constructor"], "loopback");
  assert.ok(Array.isArray(root.methods.visibilityPrivateList.call(state, "constructor")));
  root.methods.visibilityToggleInstancePrivate.call(state, "constructor", "tailscale", true);
  assert.deepStrictEqual(Array.from(state.visibility.instancePrivate["constructor"]), ["lan", "tailscale"]);
  const targets = Array.from(root.methods.visibilityTargetInstances.call(state)).map(i => i.instanceId).sort();
  assert.strictEqual(JSON.stringify(targets), JSON.stringify(["constructor", "demo"]));
  const supportKeys = Array.from(root.methods.visibilitySupportEntries.call(state)).map(e => e.key).sort();
  assert.ok(supportKeys.includes("orphan:demo:old"));
  assert.ok(supportKeys.includes("deleted"));
  assert.strictEqual(root.methods.visibilityInstanceById.call(state, "toString"), null);
  assert.strictEqual(root.methods.visibilityInstanceById.call(state, "missing"), null);

  // ---- 出口依赖按实例聚合：保留记录不重复计数 ----
  currentSnapshot = baseSnapshot({
    outlet: {
      enabled: false,
      dependencies: [
        { instance_id: "blog", mode: "loopback", listen_host: "127.0.0.1", listen_port: 41447 },
        { instance_id: "blog", mode: "loopback", listen_host: "127.0.0.1", listen_port: 41444, residual: true, reason: "public_port_reservation" },
        { instance_id: "demo", mode: "direct", listen_host: "203.0.113.10", listen_port: 41000 },
      ],
      empty: false,
      capability: { ready: true, backend: "caddy", caddyAvailable: true, reasons: [], restrictions: [], steps: [] },
      publicListening: false, publicListeningStatus: "unknown",
    },
  });
  responses.push(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(root.methods.visibilityOutletDependencyCount.call(state), 2);
  assert.strictEqual(root.methods.visibilityOutletResidualCount.call(state), 1);
  const groups = root.methods.visibilityOutletDependencyGroups.call(state);
  const blogGroup = groups.find(g => g.instanceId === "blog");
  assert.strictEqual(blogGroup.entries.length, 2);
  const outletSummary = root.methods.visibilityDependencySummary.call(state, currentSnapshot.outlet.dependencies);
  assert.ok(outletSummary.includes("待核实保留"));
  assert.ok(outletSummary.includes("生效入口"));
  // 出口已停用但有残留依赖时仍可预览停用以清理
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, preview: {
    confirmationDigest: "retry-stop", targetEnabled: false, changed: true,
    dependencies: currentSnapshot.outlet.dependencies, blocked: false,
    requiresConfirmation: true, needsRevocation: true,
  } }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewOutlet.call(state, false);
  assert.strictEqual(calls[0].body.enabled, false);
  assert.strictEqual(state.visibility.outletPreview.targetEnabled, false);

  // ---- 无变化预览不可确认 ----
  async function assertNoChangeBlocked(preview, invoke, msgPart) {
    calls.length = 0;
    preview.changed = false;
    await invoke();
    assert.strictEqual(applyCalls().length, 0);
  }
  state.visibility.management.preview = { confirmationDigest: "x", target: { scope: "local", networks: [] }, changed: false };
  state.visibility.management.scope = "local";
  state.visibility.management.networksText = "";
  await assertNoChangeBlocked(state.visibility.management.preview, () => root.methods.visibilityApplyManagement.call(state));
  assert.ok(state.visibility.management.error.includes("没有变化"));
  state.visibility.defaults.preview = { confirmationDigest: "x", target: { "private": ["lan"] }, changed: false };
  await assertNoChangeBlocked(state.visibility.defaults.preview, () => root.methods.visibilityApplyDefaults.call(state));
  assert.ok(state.visibility.defaults.error.includes("没有变化"));
  state.visibility.outletPreview = { enabled: false, targetEnabled: false, preview: { confirmationDigest: "x", targetEnabled: false, dependencies: [], changed: false } };
  state.visibility.outletConfirmStop = true;
  await assertNoChangeBlocked(state.visibility.outletPreview.preview, () => root.methods.visibilityApplyOutlet.call(state));
  assert.ok(state.visibility.outletError.includes("没有变化"));
  state.visibility.instancePrivatePreview.demo = { confirmation_digest: "x", added: [], removed: [], changed: false };
  await assertNoChangeBlocked(state.visibility.instancePrivatePreview.demo, () => root.methods.visibilityApplyInstancePrivate.call(state, "demo"));
  assert.ok(state.visibility.instancePrivateError.demo.includes("没有变化"));
  state.visibility.instancePreview.demo = { confirmation_digest: "x", mode: "loopback", listen_host: "127.0.0.1", listen_port: 42000, changed: false };
  await assertNoChangeBlocked(state.visibility.instancePreview.demo, () => root.methods.visibilityApplyInstance.call(state, "demo"));
  assert.ok(state.visibility.instanceError.demo.includes("没有变化"));
  state.visibility.revokePreview.demo = { confirmation_digest: "x", changed: false };
  await assertNoChangeBlocked(state.visibility.revokePreview.demo, () => root.methods.visibilityApplyRevoke.call(state, "demo"));
  assert.ok(state.visibility.instanceError.demo.includes("没有可撤回"));

  // ---- 预检未选方式不发送请求，切换方式清除旧结果 ----
  currentSnapshot = baseSnapshot();
  responses.push(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  calls.length = 0;
  state.visibility.instanceMode.demo = "";
  await root.methods.visibilityPreflight.call(state, "demo");
  assert.strictEqual(calls.length, 0);
  assert.ok(state.visibility.instanceError.demo.includes("必须先选择"));
  state.visibility.instanceMode.demo = "loopback";
  state.visibility.preflight.demo = { ok: true, allPassed: true, checks: [] };
  root.methods.visibilityInvalidateInstancePublic.call(state, "demo");
  assert.ok(!state.visibility.preflight.demo);

  // ---- 写成功失效相关预览；撤回提示区分 changed / note；撤回响应丢失保留预览与 operationId 重放 ----
  state.visibility.instancePreview = { demo: { confirmation_digest: "a", mode: "loopback" }, blog: { confirmation_digest: "b", mode: "loopback" } };
  state.visibility.preflight = { demo: { checks: [] } };
  state.visibility.revokePreview = { demo: { confirmation_digest: "r" }, blog: { confirmation_digest: "rb" } };
  state.visibility.instancePrivatePreview.demo = { confirmation_digest: "p", added: [{ kind: "private", scope: "tailscale" }], removed: [], target_policy: { "private": ["lan", "tailscale"] } };
  state.visibility.instancePrivate = { demo: ["lan", "tailscale"] };
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, changed: true }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityApplyInstancePrivate.call(state, "demo");
  assert.ok(!state.visibility.instancePreview.demo);
  assert.ok(!state.visibility.preflight.demo);
  assert.ok(!state.visibility.revokePreview.demo);
  assert.ok(!state.visibility.revokePreview.blog);
  await tick();
  // 正常撤回带 note
  state.visibility.revokePreview.demo = { confirmation_digest: "rev-note", removed: [{ kind: "public", mode: "loopback" }] };
  calls.length = 0;
  const toastStart = toasts.length;
  responses.push(jsonResponse({ ok: true, changed: true, note: "旧对外端口已进入保留" }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityApplyRevoke.call(state, "demo");
  assert.ok(toasts.slice(toastStart).some(t => t[0].includes("旧对外端口已进入保留") && t[1] === "success"));
  // 未公开实例 changed=false 不谎报已撤回
  state.visibility.revokePreview.demo = { confirmation_digest: "rev-noop", removed: [] };
  calls.length = 0;
  const toastStart2 = toasts.length;
  responses.push(jsonResponse({ ok: true, changed: false, note: "实例当前未公开公网" }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityApplyRevoke.call(state, "demo");
  assert.ok(toasts.slice(toastStart2).some(t => t[0].includes("未修改")));
  assert.ok(!toasts.slice(toastStart2).some(t => t[0].includes("公网授权已撤回")));
  await tick();
  // 网络丢失：保留预览/operationId，第二次重试必须复用同一 operationId
  state.visibility.revokePreview.demo = { confirmation_digest: "rev-retry", removed: [{ kind: "public", mode: "loopback", listen_host: "127.0.0.1", listen_port: 42000 }] };
  let revokeAttempts = [];
  customFetch = function (path, opts) {
    if (path.endsWith("/revoke") && opts && opts.method === "POST") {
      const parsed = JSON.parse(opts.body);
      revokeAttempts.push(parsed);
      if (revokeAttempts.length === 1) return Promise.reject(new Error("socket hang up"));
      return Promise.resolve(jsonResponse({ ok: true, changed: true, note: "已撤回" }, { "X-LWA-API-Version": "1" }));
    }
    return Promise.resolve(defaultResponse(path));
  };
  await root.methods.visibilityApplyRevoke.call(state, "demo");
  assert.ok(state.visibility.revokePreview.demo, "network error must keep preview for idempotent retry");
  assert.ok(state.visibility.instanceError.demo.includes("未知"));
  assert.ok(state.visibility.instanceError.demo.includes("重试"));
  assert.strictEqual(revokeAttempts.length, 1);
  const retryOp = revokeAttempts[0].operationId;
  await root.methods.visibilityApplyRevoke.call(state, "demo");
  assert.strictEqual(revokeAttempts.length, 2);
  assert.strictEqual(revokeAttempts[1].operationId, retryOp);
  assert.ok(!state.visibility.revokePreview.demo);
  customFetch = null;
  await tick();

  // ---- 撤回并发提交锁 ----
  state.visibility.revokePreview.demo = { confirmation_digest: "rev-lock", removed: [{ kind: "public", mode: "loopback" }] };
  calls.length = 0;
  const revDeferred = deferred();
  let revokePosts = 0;
  customFetch = function (path, opts) {
    if (path.endsWith("/revoke") && opts && opts.method === "POST") {
      revokePosts += 1;
      return revDeferred.promise;
    }
    return Promise.resolve(defaultResponse(path));
  };
  const rp1 = root.methods.visibilityApplyRevoke.call(state, "demo");
  const rp2 = root.methods.visibilityApplyRevoke.call(state, "demo");
  assert.strictEqual(revokePosts, 1);
  revDeferred.resolve(jsonResponse({ ok: true, changed: true }, { "X-LWA-API-Version": "1" }));
  await Promise.all([rp1, rp2]);
  customFetch = null;
  await tick();

  // ---- 支持区：只读风险、复核、受保护恢复、保留释放 ----
  currentSnapshot = baseSnapshot({
    applyState: { status: "unknown", stage: "rollback_failed", blockReuse: true },
    reservations: [{
      port: 41444, addressFamily: "ipv4", listenHost: "127.0.0.1", alias: null,
      instanceId: "blog", instanceIdentity: "id-blog", purpose: "public", state: "reserved",
    }],
    instances: Object.assign({}, baseSnapshot().instances, {
      reviewme: {
        instanceId: "reviewme", instanceIdentity: "id-reviewme", managed: true, orphan: false, writable: true,
        identityState: "active", operationStage: "review_required", reviewRequired: true,
        statusLabel: "已保存但未生效", reason: "需要复核", policyRevision: 1,
        authorized: { "private": ["lan"], public: null },
        lanNetworks: [], availableAliases: [], recommendedUrls: [], addressWarnings: [],
        runtimeConfig: { status: "matched", detail: "" }, listeners: { status: "ok" },
      },
      "orphan:demo:old": {
        instanceId: "demo", managed: true, orphan: true, writable: false,
        identityState: "deleted", statusLabel: "撤回未完成", reason: "孤儿旧身份",
        authorized: { "private": [], public: null }, recommendedUrls: [], addressWarnings: [],
        possiblyPublic: true,
      },
    }),
  });
  responses.push(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(root.methods.visibilityReviewInstances.call(state).length, 1);
  assert.strictEqual(root.methods.visibilityHasBlockReuse.call(state), true);
  assert.ok(root.methods.visibilityRecoveryText.call(state).includes("受阻塞"));
  const reservations = root.methods.visibilityReservationsList.call(state);
  assert.strictEqual(reservations.length, 1);
  assert.strictEqual(reservations[0].addressFamily, "ipv4");
  assert.ok(reservations[0].key.includes("41444"));
  // 缺操作人不得发请求
  calls.length = 0;
  await root.methods.visibilityCompleteReview.call(state, "reviewme");
  assert.strictEqual(calls.length, 0);
  assert.ok(state.visibility.support.error.includes("操作人") || state.visibility.support.error.includes("复核人"));
  state.visibility.support.operator = "alice";
  state.visibility.support.reason = "已人工核对";
  responses.push(jsonResponse({ ok: true, reviewedBy: "alice" }, { "X-LWA-API-Version": "1" }));
  calls.length = 0;
  await root.methods.visibilityCompleteReview.call(state, "reviewme");
  const reviewCall = calls.find(c => c.path.endsWith("/complete-review"));
  assert.ok(reviewCall);
  assert.strictEqual(reviewCall.body.reviewedBy, "alice");
  assert.strictEqual(reviewCall.body.note, "已人工核对");
  // 受保护恢复必须勾选确认并填操作人/原因
  state.visibility.support.recoverConfirmed = false;
  calls.length = 0;
  await root.methods.visibilityRecoverBlocked.call(state);
  assert.strictEqual(calls.length, 0);
  state.visibility.support.recoverConfirmed = true;
  responses.push(jsonResponse({ ok: true, recovered: true }, { "X-LWA-API-Version": "1" }));
  calls.length = 0;
  await root.methods.visibilityRecoverBlocked.call(state);
  const recoverCall = calls.find(c => c.path === "/api/visibility/recover");
  assert.ok(recoverCall);
  assert.strictEqual(recoverCall.body.confirmed, true);
  assert.strictEqual(recoverCall.body.confirmedBy, "alice");
  assert.strictEqual(recoverCall.body.reason, "已人工核对");
  // 保留释放：缺勾选拒绝；勾选后提交完整证据
  const row = root.methods.visibilityReservationsList.call(state)[0];
  calls.length = 0;
  await root.methods.visibilityReleaseReservation.call(state, row);
  assert.strictEqual(calls.length, 0);
  assert.ok(state.visibility.support.error.includes("勾选"));
  root.methods.visibilityToggleReleaseConfirmed.call(state, row.key, true);
  responses.push(jsonResponse({ ok: true, reservation: { state: "released" } }, { "X-LWA-API-Version": "1" }));
  calls.length = 0;
  await root.methods.visibilityReleaseReservation.call(state, row);
  const releaseCall = calls.find(c => c.path === "/api/visibility/reservations/release");
  assert.ok(releaseCall);
  assert.strictEqual(releaseCall.body.port, 41444);
  assert.strictEqual(releaseCall.body.addressFamily, "ipv4");
  assert.strictEqual(releaseCall.body.listenHost, "127.0.0.1");
  assert.strictEqual(releaseCall.body.confirmed, true);
  assert.strictEqual(releaseCall.body.confirmedBy, "alice");
  assert.strictEqual(releaseCall.body.reason, "已人工核对");
  assert.deepStrictEqual(releaseCall.body.evidence, {
    activeConnections: 0, backendClear: true, externalMapping: "confirmed_removed",
  });
  await tick();

  // ---- 验收遗留 P1-5/P2-3：原始表单快照比对，IPv6/CIDR 规范化后仍可确认 ----
  currentSnapshot = baseSnapshot();
  state.visibility.management.scope = "lan";
  state.visibility.management.networksText = "[::1]";
  responses.push(jsonResponse({ ok: true, preview: {
    target: { scope: "lan", networks: ["::1"] }, confirmationDigest: "mgmt-norm",
    blocked: false, changed: true, losesSessionAccess: false,
  } }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewManagement.call(state);
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, changed: true, localRecoveryAvailable: true }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityApplyManagement.call(state);
  const mgmtNorm = calls.find(c => c.path.endsWith("/management/apply"));
  assert.ok(mgmtNorm, "规范化后管理面表单未变更，应允许提交");
  assert.deepStrictEqual(mgmtNorm.body.target.networks, ["[::1]"]);
  await tick();

  state.visibility.instanceMode.demo = "loopback";
  state.visibility.instanceHost.demo = "[::1]";
  state.visibility.instancePort.demo = 42011;
  state.visibility.instanceAddressFamily.demo = "ipv6";
  responses.push(jsonResponse({ ok: true, preview: {
    mode: "loopback", listen_host: "::1", listen_port: 42011, address_family: "ipv6",
    confirmation_digest: "pub-norm", blocked: false, changed: true,
  } }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewInstance.call(state, "demo");
  calls.length = 0;
  responses.push(jsonResponse({ ok: true, changed: true }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityApplyInstance.call(state, "demo");
  const pubNorm = calls.find(c => c.path.endsWith("/instances/demo/apply"));
  assert.ok(pubNorm, "规范化后公网表单未变更，应允许提交");
  assert.strictEqual(pubNorm.body.listenHost, "[::1]");
  await tick();

  state.visibility.instancePrivate.blog = ["lan", "tailscale"];
  state.visibility.instanceLanNetworks.blog = "10.0.0.0/8";
  responses.push(jsonResponse({ ok: true, preview: {
    confirmation_digest: "priv-lan-dig", blocked: false, changed: true,
    target_policy: { "private": ["lan", "tailscale"], public: null },
    target_lan_networks: ["10.0.0.0/8"], added: [], removed: [],
  } }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityPreviewInstancePrivate.call(state, "blog");
  state.visibility.instanceLanNetworks.blog = "10.1.0.0/16";
  calls.length = 0;
  await root.methods.visibilityApplyInstancePrivate.call(state, "blog");
  assert.strictEqual(calls.filter(c => c.path.endsWith("/apply")).length, 0);
  assert.ok(state.visibility.instancePrivateError.blog.includes("表单已变更"));

  // ---- 验收遗留 P1-4/P2-2：管理失联停轮询；回滚未确认刷新并高亮本机恢复 ----
  currentSnapshot = baseSnapshot();
  state.visibility.snapshot = currentSnapshot;
  state.visibility.management.lost = true;
  calls.length = 0;
  await state.refresh({ poll: true });
  assert.strictEqual(calls.length, 0, "管理失联后后台轮询必须停止");
  state.visibility.management.lost = false;

  state.visibility.management.scope = "local";
  state.visibility.management.networksText = "";
  state.visibility.management.preview = {
    target: { scope: "local", networks: [] }, confirmationDigest: "mgmt-lost",
    blocked: false, changed: true, losesSessionAccess: true,
  };
  state._timer = 101;
  const clearedBefore = clearedTimers;
  responses.push(jsonResponse({
    ok: true, changed: true, sessionLost: true,
    localRecoveryUrl: "http://127.0.0.1:19999/",
  }, { "X-LWA-API-Version": "1" }));
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(state.visibility.management.lost, true);
  assert.strictEqual(state._timer, null);
  assert.ok(clearedTimers > clearedBefore);

  state.visibility.management.lost = false;
  state.visibility.management.preview = {
    target: { scope: "local", networks: [] }, confirmationDigest: "mgmt-rb",
    blocked: false, changed: true, losesSessionAccess: false,
  };
  state._timer = 102;
  calls.length = 0;
  responses.push(errResponse(409, {
    ok: false, error: { code: "management_rollback_unconfirmed", message: "新管理入口核实失败，且回滚未完全确认" },
  }));
  await root.methods.visibilityApplyManagement.call(state);
  assert.ok(state.visibility.management.error.includes("回滚未完全确认"));
  assert.strictEqual(state.visibility.management.lost, true);
  assert.ok(state.visibility.management.recoveryNotice.includes("19999"));
  assert.strictEqual(state._timer, null);
  assert.ok(calls.some(c => c.method === "GET" && c.path === "/api/visibility"));
  await tick();

  // ---- 验收遗留 P1-1/P2-7：管理范围旧预览也需空操作保护；支持区失败刷新 ----
  state.visibility.management.lost = false;
  await root.methods.loadVisibility.call(state);
  state.visibility.support.operator = "alice";
  state.visibility.support.reason = "核对";
  calls.length = 0;
  responses.push(errResponse(409, { ok: false, error: { message: "复核冲突，请刷新" } }));
  await root.methods.visibilityCompleteReview.call(state, "reviewme");
  await tick();
  assert.ok(calls.some(c => c.method === "GET" && c.path === "/api/visibility"), "支持区 409 失败后应刷新快照");
  assert.ok(state.visibility.support.error.includes("复核冲突"));
  currentSnapshot = baseSnapshot();
  responses.push(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  state.visibility.support.recoverConfirmed = true;
  state.visibility.support.operator = "alice";
  state.visibility.support.reason = "核对";
  calls.length = 0;
  await root.methods.visibilityRecoverBlocked.call(state);
  assert.strictEqual(calls.length, 0);
  assert.ok(state.visibility.support.error.includes("没有受阻塞"));

  // 别名保留不渲染 0.0.0.0:
  assert.ok(!appBody.includes('{{ row.listenHost || "0.0.0.0" }}:{{ row.port || "" }}'));
  assert.ok(appBody.includes("不占用监听端口"));

  // ---- 验收遗留 P1-6：运维态变化使轮询重置旧预览；撤回 500 保留真实错误并清旧预览 ----
  currentSnapshot = baseSnapshot({ applyState: { status: "ok", stage: "applied", blockReuse: false } });
  responses.push(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state);
  state.visibility.revokePreview.demo = { confirmation_digest: "rev-op", blocked: false, changed: true };
  currentSnapshot = baseSnapshot({ applyState: { status: "unknown", stage: "verify_failed", blockReuse: true } });
  responses.push(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await state.refresh({ poll: true });
  assert.ok(!state.visibility.revokePreview.demo, "applyState 变化必须重置旧预览");

  state.visibility.revokePreview.demo = { confirmation_digest: "rev500", blocked: false, changed: true };
  responses.push(errResponse(500, { ok: false, error: { message: "网关应用失败详情" } }));
  await root.methods.visibilityApplyRevoke.call(state, "demo");
  await tick();
  assert.ok(state.visibility.instanceError.demo.includes("网关应用失败详情"));
  assert.ok(!state.visibility.revokePreview.demo, "500 失败后旧撤回预览必须清空");
  await root.methods.loadVisibility.call(state);

  // ---- 验收遗留 P2-5：轮询不清旧错误/不清预览契约错误；verifyWrite 不覆盖手动刷新 ----
  state.visibility.error = "上次加载错误";
  const pendingPoll = deferred();
  customFetch = (path) => path === "/api/visibility" ? pendingPoll.promise : Promise.resolve(defaultResponse(path));
  const pollPromise = root.methods.loadVisibility.call(state, { poll: true });
  await tick();
  assert.strictEqual(state.visibility.error, "上次加载错误");
  pendingPoll.resolve(jsonResponse(baseSnapshot(), { "X-LWA-API-Version": "1" }));
  await pollPromise;
  customFetch = null;
  state.visibility.apiContractError = "预览接口不兼容";
  state.visibility.apiContractErrorSource = "preview";
  currentSnapshot = baseSnapshot({ workspaceRevision: 12 });
  currentSnapshot.instances.demo.policyRevision = 9;
  responses.push(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await root.methods.loadVisibility.call(state, { poll: true });
  assert.strictEqual(state.visibility.apiContractError, "预览接口不兼容");
  state.visibility.apiContractError = "";
  state.visibility.apiContractErrorSource = "";

  currentSnapshot = baseSnapshot();
  state.visibility.snapshot = currentSnapshot;
  state.visibility.readSeq = {};
  const manualDeferred = deferred();
  let visibilityGets = 0;
  customFetch = (path) => {
    if (path === "/api/visibility") {
      visibilityGets += 1;
      return manualDeferred.promise;
    }
    return Promise.resolve(defaultResponse(path));
  };
  const manualPromise = root.methods.loadVisibility.call(state);
  const seqDuring = state.visibility.loadSeq;
  const verifyPromise = root.methods.loadVisibility.call(state, { poll: true, verifyWrite: true });
  assert.strictEqual(state.visibility.loadSeq, seqDuring, "verifyWrite 不得递增在途手动加载序号");
  assert.strictEqual(visibilityGets, 1);
  manualDeferred.resolve(jsonResponse(currentSnapshot, { "X-LWA-API-Version": "1" }));
  await Promise.all([manualPromise, verifyPromise]);
  customFetch = null;

  // ---- 验收遗留 P3-5：invalidate 同时使在途预览读取失效 ----
  const inFlight = deferred();
  customFetch = (path, opts) => {
    if (path.endsWith("/instances/demo/preview")) return inFlight.promise;
    return Promise.resolve(defaultResponse(path));
  };
  state.visibility.instanceMode.demo = "loopback";
  state.visibility.instanceHost.demo = "127.0.0.1";
  state.visibility.instancePort.demo = 42000;
  const previewPromise = root.methods.visibilityPreviewInstance.call(state, "demo");
  root.methods.visibilityInvalidateAllPreviews.call(state);
  inFlight.resolve(jsonResponse({ ok: true, preview: {
    mode: "loopback", listen_host: "127.0.0.1", listen_port: 42000,
    confirmation_digest: "late", blocked: false, changed: true,
  } }, { "X-LWA-API-Version": "1" }));
  await previewPromise;
  assert.ok(!state.visibility.instancePreview.demo, "invalidate 后迟到的预览响应必须忽略");
  customFetch = null;
}
run().catch(e => { console.error(e); process.exitCode = 1; });
"""
    )
    _run_node(script)
    app_js = APP_JS.read_text(encoding="utf-8")
    for needle in (
        'data-section="support"',
        "data-outlet-retry-stop",
        "data-support-reservations",
        "data-support-recover",
        "data-support-review",
        "visibilityCompleteReview",
        "visibilityRecoverBlocked",
        "visibilityReleaseReservation",
        "visibilityActionsBlocked",
        "data-vis-stale",
        "data-vis-error=\"api-contract\"",
    ):
        assert needle in app_js, needle
    assert app_js.count('@click="visibilityPreviewRevoke(inst.instanceId)"') == 1
    assert "留空沿用工作区默认" not in app_js
    assert "留空表示不使用 LAN 网段" in app_js
    style_css = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "local_webpage_access"
        / "manager_static"
        / "style.css"
    ).read_text(encoding="utf-8")
    assert '.visibility-instance-row input:not([type="checkbox"])' in style_css
    assert '.visibility-support-row input:not([type="checkbox"])' in style_css


@pytest.mark.parametrize(
    ("failure", "with_ipv4_sibling", "expected_status"),
    [
        (TimeoutError("timed out"), True, "warning"),
        (TimeoutError("timed out"), False, "fail"),
        (ConnectionRefusedError("refused"), True, "fail"),
        ((ConnectionRefusedError("refused"), TimeoutError("timeout")), True, "fail"),
        ((ssl.SSLCertVerificationError("bad CA"), TimeoutError("timeout")), True, "fail"),
        (ssl.SSLError("wrong version number"), True, "fail"),
        (ssl.SSLCertVerificationError("certificate verify failed"), True, "fail"),
    ],
)
def test_bug1509_tls_error_classification_stays_fail_closed(
    tmp_path, monkeypatch, failure, with_ipv4_sibling, expected_status
) -> None:
    import contextlib
    import urllib.error

    import local_webpage_access.probe as probe_mod
    from local_webpage_access.doctor import check_gateway_tls
    from local_webpage_access.gateway_service import verify_tls_entries_report

    ws = _tls_workspace(tmp_path, management_scope="local")
    config = load_config(ws)
    raw_routes = [
        {
            "entry_id": "private:demo:ts-v6",
            "workspace_id": "ws",
            "scope": "private",
            "access_mode": "tailscale",
            "address_family": "ipv6",
            "listen_host": "fd7a:115c:a1e0::8",
            "listen_port": 8443,
            "protocol": "https",
            "tls": "internal",
            "tls_names": ("fd7a:115c:a1e0::8",),
            "upstream_port": 21001,
            "instance_id": "demo",
            "instance_identity": "id-demo",
        }
    ]
    if with_ipv4_sibling:
        raw_routes.append(
            {
                "entry_id": "private:demo:ts-v4",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv4",
                "listen_host": "100.64.0.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("100.64.0.10",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            }
        )
    write_route_manifest(ws, _route_plan_from_raw(raw_routes))

    failures = failure if isinstance(failure, tuple) else (failure,)
    sequence = iter(failures)

    def fake_urlopen(url, *_args, **_kwargs):
        if "fd7a:115c:a1e0::8" not in str(url):
            return contextlib.nullcontext(object())
        raise urllib.error.URLError(next(sequence, failures[-1]))

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    report = verify_tls_entries_report(ws, config, attempts=len(failures), timeout=0.1, retry_delay=0)
    assert report["application"]["status"] == expected_status
    if with_ipv4_sibling:
        v4_targets = [
            item for item in report["application"]["targets"] if item.get("host") == "100.64.0.10"
        ]
        assert len(v4_targets) == 1 and v4_targets[0]["ok"] is True
    if expected_status == "warning":
        assert report["gateErrors"] == []
        assert report["application"]["errors"] == []
        doctor = check_gateway_tls(ws, config)
        assert "应用 HTTPS 入口验证通过" not in doctor.message
        assert "不记为验证通过" in doctor.message
        assert "100.64.0.10" in doctor.message
    else:
        assert report["gateErrors"]
        assert report["application"]["errors"]
        assert not any(item.get("advisory") for item in report["application"]["targets"])


def test_bug1510_tailscale_ipv6_open_socket_and_mixed_public_never_tolerated(monkeypatch) -> None:
    from local_webpage_access import visibility_apply
    from local_webpage_access.visibility_routes import RoutePlan

    ts_route = RouteEntry(
        entry_id="private:demo:ts6",
        workspace_id="ws",
        scope="private",
        access_mode="tailscale",
        address_family="ipv6",
        listen_host="fd7a:115c:a1e0::8",
        listen_port=28080,
        protocol="http",
        instance_id="demo",
        instance_identity="id-demo",
        upstream_port=21000,
    )
    previous = RoutePlan(workspace_id="ws", routes=(ts_route,), policy_revision=1)
    empty = RoutePlan(workspace_id="ws", routes=(), policy_revision=2)
    runtime_without_v6 = {"apps": {"http": {"servers": {}}}}
    calls: list[tuple[str, int]] = []

    def fake_open_state(host, port, timeout=0.4):
        calls.append((host, port))
        return "open"

    monkeypatch.setattr(visibility_apply, "_lsof_listeners_for_port", lambda _port: [])
    monkeypatch.setattr(visibility_apply, "listener_socket_state", fake_open_state)
    assert visibility_apply._withdrawn_listeners_still_open(
        previous, empty, empty, runtime_config=runtime_without_v6
    ) == ["[fd7a:115c:a1e0::8]:28080"]
    assert calls == [("fd7a:115c:a1e0::8", 28080)]

    # 同一 (host, port) 混有 public 路由时，必须按 and 聚合保持 fail-closed，不得因 tailscale 路由放行 unknown。
    pub_route = RouteEntry(
        entry_id="public:demo:v6",
        workspace_id="ws",
        scope="public",
        access_mode="direct",
        address_family="ipv6",
        listen_host="fd7a:115c:a1e0::8",
        listen_port=28080,
        protocol="http",
        instance_id="demo",
        instance_identity="id-demo",
        upstream_port=21000,
    )
    mixed_prev = RoutePlan(workspace_id="ws", routes=(ts_route, pub_route), policy_revision=1)
    monkeypatch.setattr(visibility_apply, "listener_socket_state", lambda *_a, **_k: "unknown")
    assert visibility_apply._withdrawn_listeners_still_open(
        mixed_prev, empty, empty, runtime_config=runtime_without_v6
    ) == ["[fd7a:115c:a1e0::8]:28080"]


def test_bug1508_default_probe_rejects_duplicate_route_marker_headers(monkeypatch) -> None:
    import email.message
    import http.client

    from local_webpage_access import visibility_apply

    class _FakeResp:
        status = 200

        def __init__(self, values: list[str]) -> None:
            msg = email.message.Message()
            for v in values:
                msg.add_header("X-LWA-Route-Marker", v)
            self.headers = msg

        def read(self, _n: int = -1) -> bytes:
            return b"ok"

    class _FakeConn:
        def __init__(self, values: list[str]) -> None:
            self._values = values

        def request(self, *_a, **_k) -> None:
            return None

        def getresponse(self):
            return _FakeResp(self._values)

        def close(self) -> None:
            return None

    probe = {
        "url": "http://127.0.0.1:28080/",
        "expected_headers": {"X-LWA-Route-Marker": "m-private"},
    }
    monkeypatch.setattr(
        http.client,
        "HTTPConnection",
        lambda *_a, **_k: _FakeConn(["m-private", "m-local"]),
    )
    assert visibility_apply._default_probe(probe, timeout=0.5) is False

    monkeypatch.setattr(
        http.client,
        "HTTPConnection",
        lambda *_a, **_k: _FakeConn(["m-private"]),
    )
    assert visibility_apply._default_probe(probe, timeout=0.5) is True


def test_deleted_retracted_instance_final_state_is_terminal_not_risk(
    env__visibility_w08_round2_fixes,
) -> None:
    ws, reg, config = env__visibility_w08_round2_fixes
    identity = _identity__visibility_w08_round2_fixes(reg)
    _publish__visibility_w08_round2_fixes(reg, "demo", identity, 42000)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=[], public=None))
    release_reservation(
        reg,
        port=42000,
        address_family="ipv4",
        listen_host="127.0.0.1",
        verified_clear=True,
        confirmed_by="test",
        release_reason="port reused by another instance",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "confirmed_removed",
        },
    )
    retire_instance_identity(reg, "demo", state="deleted")
    other_identity = str(ensure_instance_identity(reg, "other", default_private=[])["identity"])
    _publish__visibility_w08_round2_fixes(reg, "other", other_identity, 42000)
    plan = _plan([_public_route("other", other_identity, 42000)])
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
    assert entry["status"] == "retracted"
    assert entry["possiblyPublic"] is False
    doctor = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
    )
    instance_checks = [c for c in doctor["checks"] if c["name"] == "visibility_instance:demo"]
    assert instance_checks and instance_checks[0]["status"] == "ok"

    for digest, listening in (("stale", True), (plan.digest(), False)):
        snapshot = collect_visibility_snapshot(
            ws, config=config, registry=reg, gateway_running=True,
            runtime_loader=lambda d=digest: {"digest": d},
            listener_checker=lambda _p, ok=listening: ok,
        )
        assert snapshot["instances"]["demo"]["possiblyPublic"] is True
        assert snapshot["instances"]["demo"]["status"] != "retracted"


def test_bug1512_unreleased_reservation_and_unbacked_manifest_stay_fail_closed(
    env__visibility_w08_round2_fixes,
) -> None:
    ws, reg, config = env__visibility_w08_round2_fixes
    identity = _identity__visibility_w08_round2_fixes(reg)
    _publish__visibility_w08_round2_fixes(reg, "demo", identity, 42000)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=[], public=None))
    # 故意不释放 42000 的 public_reservation，且伪造 manifest_plan 声称 other 占用了 42000
    retire_instance_identity(reg, "demo", state="deleted")
    tampered_plan = _plan([_public_route("other", "id-tampered", 42000)])
    write_route_manifest(ws, tampered_plan)

    # 1) 端口仍开放时必须继续报 residual_public（possiblyPublic=True）
    snap_open = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": tampered_plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert snap_open["instances"]["demo"]["status"] == "residual_public"
    assert snap_open["instances"]["demo"]["possiblyPublic"] is True

    # 2) 端口已关闭但保留未释放时，即使 deleted 也必须报 retracted_reserved，不得误报为已释放 retracted
    snap_closed = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": tampered_plan.digest()},
        listener_checker=lambda _p: False,
        gateway_running=True,
    )
    assert snap_closed["instances"]["demo"]["status"] == "retracted_reserved"
    assert snap_closed["instances"]["demo"]["possiblyPublic"] is False

    # 3) 即使已释放保留，但 other 在 registry 中没有 active public grant（仅 manifest 篡改），端口开放时仍须报 residual_public
    release_reservation(
        reg,
        port=42000,
        address_family="ipv4",
        listen_host="127.0.0.1",
        verified_clear=True,
        confirmed_by="test",
        release_reason="clear",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "confirmed_removed",
        },
    )
    snap_unbacked = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": tampered_plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert snap_unbacked["instances"]["demo"]["status"] == "residual_public"
    assert snap_unbacked["instances"]["demo"]["possiblyPublic"] is True

def test_bug1510_real_ipv6_socket_blocks_release_when_lsof_misses_it(monkeypatch):
    import socket

    from local_webpage_access import visibility_apply as apply
    from local_webpage_access.visibility_routes import RoutePlan

    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as server:
        server.bind(("::1", 0))
        server.listen()
        port = server.getsockname()[1]
        route = RouteEntry(
            entry_id="private:demo:v6", workspace_id="ws", scope="private",
            access_mode="tailscale", address_family="ipv6", listen_host="::1",
            listen_port=port, protocol="http", instance_id="demo",
            instance_identity="id-demo", upstream_port=21000,
        )
        monkeypatch.setattr(apply, "_lsof_listeners_for_port", lambda _port: [])
        old = RoutePlan(workspace_id="ws", routes=(route,))
        empty = RoutePlan(workspace_id="ws", routes=())
        runtime = {"apps": {"http": {"servers": {"a": {"listen": ["127.0.0.1:8080"]}}}}}
        assert apply._withdrawn_listeners_still_open(
            None, old, empty, runtime_config=runtime
        ) == [f"[::1]:{port}"]


@pytest.mark.parametrize("message", ["reservations table locked", ""])
def test_reservation_read_failure_forbids_deleted_retracted_and_reuse_exemption(
    message,
    env__visibility_w08_round2_fixes,
    monkeypatch,
) -> None:
    """保留记录读取失败时，禁止将删除实例判定为 retracted 或豁免复用端点。"""
    import local_webpage_access.visibility_status as status_mod

    ws, reg, config = env__visibility_w08_round2_fixes
    identity = _identity__visibility_w08_round2_fixes(reg)
    _publish__visibility_w08_round2_fixes(reg, "demo", identity, 42000)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=[], public=None))
    retire_instance_identity(reg, "demo", state="deleted")

    empty_plan = _plan([])
    write_route_manifest(ws, empty_plan)

    def _boom(_registry):
        raise RuntimeError(message)

    monkeypatch.setattr(status_mod, "active_reservations", _boom)

    full = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": empty_plan.digest()},
        listener_checker=lambda _p: False,
        gateway_running=True,
    )
    assert full["instances"]["demo"]["status"] == "retracted_pending"
    assert full["instances"]["demo"]["possiblyPublic"] is True
    assert "保留记录读取失败" in full["instances"]["demo"]["reason"]
    assert full["reservationsStatus"]["status"] == "unavailable"

    single = instance_visibility_snapshot(
        reg,
        "demo",
        manifest_plan=empty_plan,
        runtime_loader=lambda: {"digest": empty_plan.digest()},
        listener_checker=lambda _p: False,
        config=config,
        workspace=ws,
        gateway_running=True,
    )
    assert single["status"] == "retracted_pending"
    assert single["possiblyPublic"] is True
    assert "保留记录读取失败" in single["reason"]

    doctor = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": empty_plan.digest()},
        listener_checker=lambda _p: False,
    )
    res_check = next(c for c in doctor["checks"] if c["name"] == "reservations")
    assert res_check["status"] == "unknown"

    # 若另一实例在 manifest 与 active grant 中复用了 42000，保留记录读取失败时仍不得豁免旧实例
    release_reservation(
        reg,
        port=42000,
        address_family="ipv4",
        listen_host="127.0.0.1",
        verified_clear=True,
        confirmed_by="test",
        release_reason="clear",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "confirmed_removed",
        },
    )
    other_id = ensure_instance_identity(reg, "other", default_private=[])["identity"]
    _publish__visibility_w08_round2_fixes(reg, "other", other_id, 42000)
    reused_plan = _plan([_public_route("other", other_id, 42000)])
    write_route_manifest(ws, reused_plan)
    single_reuse_fail = instance_visibility_snapshot(
        reg,
        "demo",
        manifest_plan=reused_plan,
        runtime_loader=lambda: {"digest": reused_plan.digest()},
        listener_checker=lambda _p: True,
        config=config,
        workspace=ws,
        gateway_running=True,
    )
    assert single_reuse_fail["status"] == "residual_public"
    assert single_reuse_fail["possiblyPublic"] is True


def test_single_instance_snapshot_verifies_foreign_active_grant_reuse(
    env__visibility_w08_round2_fixes,
) -> None:
    """删除旧实例、释放保留并由新实例合法复用 42000 后，单实例与全量快照均应为 retracted。"""
    ws, reg, config = env__visibility_w08_round2_fixes
    identity = _identity__visibility_w08_round2_fixes(reg)
    _publish__visibility_w08_round2_fixes(reg, "demo", identity, 42000)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=[], public=None))
    retire_instance_identity(reg, "demo", state="deleted")
    release_reservation(
        reg,
        port=42000,
        address_family="ipv4",
        listen_host="127.0.0.1",
        verified_clear=True,
        confirmed_by="test",
        release_reason="clear",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "confirmed_removed",
        },
    )
    other_id = ensure_instance_identity(reg, "other", default_private=[])["identity"]
    _publish__visibility_w08_round2_fixes(reg, "other", other_id, 42000)
    reused_plan = _plan([_public_route("other", other_id, 42000)])
    write_route_manifest(ws, reused_plan)

    full = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": reused_plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    single = instance_visibility_snapshot(
        reg,
        "demo",
        manifest_plan=reused_plan,
        runtime_loader=lambda: {"digest": reused_plan.digest()},
        listener_checker=lambda _p: True,
        config=config,
        workspace=ws,
        gateway_running=True,
    )
    assert full["instances"]["demo"]["status"] == "retracted"
    assert single["status"] == "retracted"
    assert single["possiblyPublic"] is False


def test_https_probe_retries_transient_connection_reset_and_never_downgrades_to_ipv6_warning(
    tmp_path, monkeypatch
) -> None:
    """HTTPS 启动探针遭遇瞬时连接重置须继续重试；耗尽后分类保持 other 不降级 IPv6 告警。"""
    import http.client
    import urllib.error

    import local_webpage_access.probe as probe_mod
    from local_webpage_access.gateway_service import verify_tls_entries, verify_tls_entries_report

    ws = _tls_workspace(tmp_path, management_scope="local")
    config = load_config(ws)
    plan = _route_plan_from_raw(
        [
            {
                "entry_id": "private:demo:v6",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv6",
                "listen_host": "fd7a:115c:a1e0::8",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("fd7a:115c:a1e0::8",),
                "allowed_sources": ("fd7a:115c:a1e0::/48",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            },
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("192.168.1.10",),
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            },
        ]
    )
    write_route_manifest(ws, plan)

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # 1) 第一次连接重置、第二次成功 -> 重试后通过
    attempts_seen: dict[str, int] = {}

    def flake_once(url, *args, **kwargs):
        attempts_seen[url] = attempts_seen.get(url, 0) + 1
        if "192.168.1.10" in url and attempts_seen[url] == 1:
            raise urllib.error.URLError(ConnectionResetError("connection reset by peer"))
        return _Resp()

    monkeypatch.setattr(probe_mod, "urlopen_direct", flake_once)
    assert verify_tls_entries(ws, config, attempts=2, timeout=0.1, retry_delay=0) is None
    assert attempts_seen["https://192.168.1.10:8443/"] == 2

    # 2) Tailscale IPv6 持续 RemoteDisconnected -> 仍重试耗尽，且不得降级为 IPv6 告警
    v6_attempts = 0

    def always_disconnect(url, *args, **kwargs):
        nonlocal v6_attempts
        if "fd7a:115c:a1e0::8" in url:
            v6_attempts += 1
            raise urllib.error.URLError(
                http.client.RemoteDisconnected("Remote end closed connection without response")
            )
        return _Resp()

    monkeypatch.setattr(probe_mod, "urlopen_direct", always_disconnect)
    report = verify_tls_entries_report(
        ws, config, attempts=2, timeout=0.1, retry_delay=0
    )
    assert v6_attempts == 2
    assert report["application"]["status"] == "fail"
    assert report["gateErrors"]
    assert not any("Tailscale IPv6" in w for w in report["warnings"])


@pytest.fixture()
def crowded_manager_page(env__visibility_w08_round2_fixes):
    """真实 Registry 的两条活动身份与一条同名旧身份，模拟三个未关闭的监听。"""
    from urllib.parse import urlsplit

    from tests.scripts._browser import launch_chrome, require_playwright_sync

    ws, reg, config = env__visibility_w08_round2_fixes
    _seed__visibility_w08_round2_fixes(reg, ws, "constructor", 21002)
    for iid, port in (("demo", 42000), ("constructor", 42001)):
        identity = _identity__visibility_w08_round2_fixes(reg, iid)
        _publish__visibility_w08_round2_fixes(reg, iid, identity, port)
        set_instance_policy(reg, iid, InstanceVisibilityPolicy(private=[], public=None))
    plan = _plan([_public_route("demo", "retired-id", 42002)])
    write_route_manifest(ws, plan)
    snapshot = collect_visibility_snapshot(
        ws, config=config, registry=reg, gateway_running=True,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _port: True,
    )
    risks = snapshot["instances"]
    assert set(risks) == {"demo", "constructor", "orphan:demo:retired-id"}
    assert all(i["possiblyPublic"] and i["status"] == "residual_public" for i in risks.values())
    assert risks["demo"]["writable"] and risks["constructor"]["writable"]
    assert risks["orphan:demo:retired-id"]["orphan"]

    # 加普通行撑满表体。能力降级、网关受限与公网风险均由页面自己渲染。
    snapshot["gateway"]["restricted"] = True
    ids = ["demo", "constructor", *(f"app-{n}" for n in range(15))]
    for iid in ids[2:]:
        risks[iid] = {
            "instanceId": iid, "instanceIdentity": "id-" + iid, "identityState": "active",
            "managed": True, "writable": True, "authorized": {"private": [], "public": None},
            "possiblyPublic": False, "status": "effective",
        }
    rows = [
        {"id": iid, "name": iid, "status": "running", "kind": "static", "stack": [],
         "runtime": "shared-static", "visibilityPrivateScopes": [], "visibilityPrivateUrls": {}}
        for iid in ids
    ]
    responses = {
        "/api/health": {"apiVersion": "1", "overall": "degraded"},
        "/api/stats": {"counts": {"total": len(rows), "running": len(rows)}},
        "/api/instances": {"instances": rows},
        "/api/visibility": snapshot,
    }

    def serve(route):
        path = urlsplit(route.request.url).path
        if path.startswith("/api/"):
            route.fulfill(json={"ok": True, **responses.get(path, {})}, headers={"X-LWA-API-Version": "1"})
            return
        asset = (STATIC / (path.lstrip("/") or "index.html")).resolve()
        if asset.is_relative_to(STATIC.resolve()) and asset.is_file():
            route.fulfill(path=asset)
        else:
            route.abort()

    sync_api = require_playwright_sync()
    with sync_api.sync_playwright() as pw:
        browser = launch_chrome(pw)
        try:
            page = browser.new_page(viewport={"width": 800, "height": 540})
            page.route("**/*", serve)
            page.goto("http://127.0.0.1/")
            page.wait_for_selector("[data-open-risks]", timeout=5000)
            page.wait_for_selector(".address-picker-narrow", timeout=5000)
            assert page.locator(".capability-banner").count() >= 3
            yield page
        finally:
            browser.close()


def test_real_browser_bug1540_last_row_reachable_by_wheel(crowded_manager_page):
    page = crowded_manager_page

    # 先滚动外层，再在表体上发送真实滚轮事件。中间的隐藏面板不得参与滚动。
    outer = page.locator("#app")
    assert outer.evaluate("el => { el.scrollTop = el.scrollHeight; return el.scrollTop; }") > 0
    box = page.locator(".table-wrap").bounding_box()
    assert box and box["height"] >= 200
    assert box["y"] + box["height"] <= page.viewport_size["height"] + 1, box
    # 等待外层滚动提交到合成器，再向可见的表体发滚轮事件。
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 60)
    page.mouse.wheel(0, 5000)
    page.wait_for_function(
        """() => {
            const e = document.querySelector('.table-wrap');
            return e.scrollTop > 0 && e.scrollTop + e.clientHeight >= e.scrollHeight - 1;
        }""",
        timeout=3000,
    )
    # locator.click() 会自动滚动 overflow:hidden 的父面板，无法证明用户能点到。
    hit = page.locator('tbody tr:last-child [data-op="network-private"]').evaluate(
        """btn => {
            const r = btn.getBoundingClientRect();
            const x = r.left + r.width / 2, y = r.top + r.height / 2;
            return {x, y, bottom: r.bottom, visible: btn.contains(document.elementFromPoint(x, y)),
                    panelScroll: btn.closest('.panel').scrollTop};
        }"""
    )
    assert hit["visible"] and hit["bottom"] <= 540 and hit["panelScroll"] == 0, hit
    page.mouse.click(hit["x"], hit["y"])
    page.wait_for_selector('dialog[open] [data-instance-section="private"][data-instance-id="app-14"]', timeout=3000)


def test_real_browser_bug1541_risks_by_identity(crowded_manager_page):
    page = crowded_manager_page
    page.locator("[data-open-risks]").click()
    support = page.locator(".visibility-support[open]")
    support.wait_for(timeout=3000)
    writable = support.locator("[data-support-public-risk]")
    readonly = support.locator("[data-support-instance]")
    assert writable.count() == 2, support.inner_text()
    assert readonly.count() == 1
    assert "42000" in support.locator('[data-support-public-risk="demo"]').inner_text()
    assert "42001" in support.locator('[data-support-public-risk="constructor"]').inner_text()
    assert "42002" in support.locator('[data-support-instance="orphan:demo:retired-id"]').inner_text()


def test_real_browser_address_views_badges_and_container_layout() -> None:
    """P0/P1 真实浏览器矩阵：地址视图只改前端、授权徽章、容器宽度布局与三类宿主提示。"""
    import functools
    import http.server
    import threading
    import urllib.parse

    from tests.scripts._browser import launch_chrome, require_playwright_sync

    sync_api = require_playwright_sync()
    static_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "local_webpage_access"
        / "manager_static"
    )

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: D401
            return

    handler = functools.partial(QuietHandler, directory=str(static_dir))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def mk_row(iid, name, scopes, urls, host_port, route_host="", **extra):
        row = {
            "id": iid,
            "name": name,
            "status": "running",
            "desiredState": "running",
            "kind": "static",
            "runtime": "shared-static",
            "servingMode": "shared-static",
            "stack": [],
            "redundant": False,
            "updatedAt": "2026-12-25T10:00:00+08:00",
            "hostPort": host_port,
            "routeHost": route_host,
            "localhostUrl": f"http://127.0.0.1:{host_port}/",
            "visibilityPrivateScopes": scopes,
            "visibilityPrivateUrls": urls,
            "lanUrl": "http://192.168.1.10:9999/legacy-bogus/",
            "routeUrl": "http://192.168.1.10:9999/legacy-bogus/",
        }
        row.update(extra)
        return row

    def mk_inst(iid, scopes, rec_urls, public=None, **extra):
        inst = {
            "instanceId": iid,
            "managed": True,
            "orphan": False,
            "writable": True,
            "identityState": "active",
            "status": "effective",
            "statusLabel": "已生效",
            "reason": "",
            "policyRevision": 1,
            "privateScopeSource": "manual",
            "privateScopeSourceLabel": "手动配置",
            "authorized": {"private": scopes, "public": public},
            "recommendedUrls": rec_urls,
            "lanNetworks": ["192.168.1.0/24"] if "lan" in scopes else [],
            "availableAliases": [],
            "addressWarnings": [],
            "noRouteReason": "",
            "possiblyPublic": False,
            "instanceIdentity": "id-" + iid,
        }
        inst.update(extra)
        return inst

    album_url = "http://192.168.1.10:18000/album/"
    notes_url = "http://100.64.0.2:9443/notes/"
    books_lan = "https://192.168.1.10:8443/books/"
    books_ts = "http://100.64.0.3:9443/books/"
    rows = [
        mk_row("album", "相册", ["lan"], {"lan": album_url}, 18000, "album"),
        mk_row("notes", "读书笔记", ["tailscale"], {"tailscale": notes_url}, 18001, "notes"),
        mk_row("books", "资料库", ["lan", "tailscale"], {"lan": books_lan, "tailscale": books_ts}, 18002, "books"),
        mk_row("draft", "本地草稿", [], {}, 18003),
        mk_row("showcase", "展示站", [], {}, 18004, localhostUrl=""),
        mk_row(
            "loop",
            "回环站",
            [],
            {},
            18005,
            localhostUrl="",
        ),
    ]
    snapshot = {
        "ok": True,
        "model": "visibility-v1",
        "readOnly": True,
        "workspaceRevision": 1,
        "management": {"scope": "local", "networks": []},
        "applicationDefault": {"private": ["lan"]},
        "outlet": {"enabled": True, "dependencies": [], "empty": False},
        "gateway": {
            "restricted": False,
            "actualGateway": "caddy",
            "expectedGateway": "caddy",
            "reasons": [],
            "restrictions": [],
            "steps": [],
        },
        "applyState": {"status": "ok", "stage": "applied", "blockReuse": False},
        "reservations": [],
        "instances": {
            "album": mk_inst("album", ["lan"], [{"kind": "private-lan", "url": album_url}]),
            "notes": mk_inst(
                "notes", ["tailscale"], [{"kind": "private-tailscale", "url": notes_url}]
            ),
            "books": mk_inst(
                "books",
                ["lan", "tailscale"],
                [
                    {"kind": "private-lan", "url": books_lan},
                    {"kind": "private-tailscale", "url": books_ts},
                ],
            ),
            "draft": mk_inst("draft", [], []),
            "showcase": mk_inst(
                "showcase",
                [],
                [{"kind": "public-direct", "url": "http://203.0.113.1:8080/"}],
                public={"mode": "direct", "listenHost": "203.0.113.1", "listenPort": 8080},
            ),
            "loop": mk_inst(
                "loop",
                [],
                [{"kind": "public-loopback", "url": "http://127.0.0.1:42000/"}],
                public={"mode": "loopback", "listenHost": "127.0.0.1", "listenPort": 42000},
            ),
        },
    }
    health = {
        "ok": True,
        "version": "test",
        "apiVersion": "1",
        "profile": "full",
        "overall": "ready",
        "capabilities": {},
    }
    network_ctx = {"available": True, "selectedIp": "100.64.0.1", "validForSeconds": 60}
    network_abort = False

    def api_handler(route) -> None:
        path = urllib.parse.urlsplit(route.request.url).path
        headers = {"X-LWA-API-Version": "1"} if path.startswith("/api/visibility") else {}
        if path == "/api/instances":
            payload = {"ok": True, "instances": rows}
        elif path.startswith("/api/instances/"):
            iid = urllib.parse.unquote(path.rsplit("/", 1)[-1])
            matched = next((r for r in rows if r["id"] == iid), None)
            payload = {"ok": True, "instance": matched or {}, "manifest": {}}
        elif path == "/api/visibility":
            payload = snapshot
        elif path == "/api/network-context":
            if network_abort:
                route.abort()
                return
            payload = network_ctx
        elif path == "/api/health":
            payload = health
        elif path == "/api/stats":
            payload = {
                "counts": {"total": len(rows), "running": len(rows)},
                "typeDistribution": {},
                "databaseCount": 0,
                "portPool": {"allocated": 0, "total": 0, "start": 0, "end": 0},
                "host": {},
            }
        elif path == "/api/pageviews":
            payload = {"ok": True, "instances": {}}
        elif path == "/api/build-proxy":
            payload = {"ok": True, "enabled": False, "url": "", "network": ""}
        else:
            payload = {"ok": True}
        route.fulfill(status=200, json=payload, headers=headers)

    browser = None
    try:
        with sync_api.sync_playwright() as pw:
            browser = launch_chrome(pw)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            requests: list[tuple[str, str]] = []
            page.on(
                "request",
                lambda req: requests.append((req.method, req.url)),
            )
            page.route("**/api/**", api_handler)

            def open_page() -> None:
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector(
                    'tr:has([data-detail="album"]) .network-badges .network-badge',
                    timeout=10000,
                )

            def row(iid: str):
                return page.locator(f'tr:has([data-detail="{iid}"])')

            def click_label(mode: str) -> None:
                picker = (
                    page.locator(".th-address .address-modes")
                    if page.locator(".th-address .address-modes").count()
                    else page.locator(".address-picker-narrow .address-modes")
                )
                idx = {"lan": 0, "tailscale": 1, "public": 2}[mode]
                picker.locator("label").nth(idx).click()

            def click_mode(mode: str) -> None:
                click_label(mode)
                page.wait_for_function(
                    "(m) => { const el = document.querySelector('input[name=address-mode][value=' + m + ']'); return el && el.checked; }",
                    arg=mode,
                )

            open_page()

            # 桌面宽屏：独立「网络范围」列，徽章与同一组按钮；地址选择器在表头
            assert page.locator(".cell-net .network-ops").count() == len(rows)
            assert page.locator(".cell-name .network-ops").count() == 0
            assert page.locator(".th-address .address-modes").is_visible()
            assert page.get_by_role("radiogroup", name="显示哪种访问地址").count() == 1
            assert page.locator('.th-address input[value="lan"]').is_checked()
            assert page.locator('.th-address input[value="public"]').count() == 1
            assert page.locator(".th-address .address-mode-explain").count() == 0
            table_width = page.locator(".table-wrap").evaluate("el => el.getBoundingClientRect().width")
            assert table_width >= 900
            head_metrics = page.locator(".th-address").evaluate(
                """el => {
                    const r = el.getBoundingClientRect();
                    return {height: r.height, width: r.width};
                }"""
            )
            assert head_metrics["height"] <= 56, head_metrics

            # 桌面端顶部冻结 + 表体在视口内独立滚动（横向滚动条直接在视口底部可见）
            page.set_viewport_size({"width": 1280, "height": 580})
            freeze_metrics = page.evaluate(
                """() => {
                    const wrap = document.querySelector('.table-wrap');
                    const stats = document.querySelector('.stats');
                    const head = document.querySelector('.panel > .panel-head');
                    const th = document.querySelector('table.instances thead th');
                    const before = {
                        statsTop: stats.getBoundingClientRect().top,
                        headTop: head.getBoundingClientRect().top,
                        thTop: th.getBoundingClientRect().top,
                        wrapBottom: wrap.getBoundingClientRect().bottom,
                        innerHeight: window.innerHeight,
                        scrollHeight: wrap.scrollHeight,
                        clientHeight: wrap.clientHeight,
                    };
                    wrap.scrollTop = 120;
                    const after = {
                        windowScrollY: window.scrollY,
                        wrapScrollTop: wrap.scrollTop,
                        statsTop: stats.getBoundingClientRect().top,
                        headTop: head.getBoundingClientRect().top,
                        thTop: th.getBoundingClientRect().top,
                    };
                    wrap.scrollTop = 0;
                    return {before, after};
                }"""
            )
            assert freeze_metrics["before"]["wrapBottom"] <= freeze_metrics["before"]["innerHeight"] + 1, freeze_metrics
            assert freeze_metrics["before"]["scrollHeight"] > freeze_metrics["before"]["clientHeight"], freeze_metrics
            assert freeze_metrics["after"]["wrapScrollTop"] > 0, freeze_metrics
            assert freeze_metrics["after"]["windowScrollY"] == 0, freeze_metrics
            assert abs(freeze_metrics["after"]["statsTop"] - freeze_metrics["before"]["statsTop"]) <= 1, freeze_metrics
            assert abs(freeze_metrics["after"]["headTop"] - freeze_metrics["before"]["headTop"]) <= 1, freeze_metrics
            assert abs(freeze_metrics["after"]["thTop"] - freeze_metrics["before"]["thTop"]) <= 1, freeze_metrics

            page.set_viewport_size({"width": 1280, "height": 900})

            # 鼠标悬停访问地址表头 3 秒以上弹出 Toast，移开即消失
            page.locator(".th-address").hover()
            page.wait_for_selector(".network-toast:not([hidden])", timeout=5000)
            assert "不修改实例访问权限" in page.locator(".network-toast").inner_text()
            page.locator("header.topbar").hover()
            page.wait_for_selector(".network-toast", state="hidden", timeout=3000)

            # 徽章：LAN / Tailscale / 公网直连 / 回环回源 / 仅本机
            assert "LAN" in row("album").locator(".network-badges").inner_text()
            assert "Tailscale" in row("notes").locator(".network-badges").inner_text()
            books_badges = row("books").locator(".network-badges").inner_text()
            assert "LAN" in books_badges and "Tailscale" in books_badges
            assert "仅本机" in row("draft").locator(".network-badges").inner_text()
            assert "公网直连" in row("showcase").locator(".network-badges").inner_text()
            assert "回环回源" in row("loop").locator(".network-badges").inner_text()
            assert page.locator('[data-op="network-public"]').count() == len(rows)
            assert page.locator('[data-op="network-revoke"]').count() == 0

            # 局域网视图：浅灰标签（本机 / LAN-HTTPS）+ 链接；未授权显示灰字
            assert row("album").locator(".cell-url a").count() == 2
            assert row("album").locator(f'.cell-url a[href="{album_url}"]').count() == 1
            assert row("album").locator(".cell-url .url-tag", has_text="本机").count() == 1
            assert "未授权局域网" in row("notes").locator(".cell-url").inner_text()
            assert row("notes").locator(".cell-url a").count() == 1  # 仅本机
            assert "未授权局域网" in row("draft").locator(".cell-url").inner_text()
            assert row("books").locator(f'.cell-url a[href="{books_lan}"]').count() == 1
            assert "LAN-HTTPS" in row("books").locator(".cell-url").inner_text()
            assert "/books/" in row("books").locator(".cell-url").inner_text()

            # 公网视图：展示公网直连链接、回环回源非链接说明与未授权公网
            click_mode("public")
            assert row("showcase").locator('.cell-url a[href="http://203.0.113.1:8080/"]').count() == 1
            assert "回环回源" in row("loop").locator(".cell-url").inner_text()
            assert row("loop").locator(".cell-url a").count() == 0
            assert "未授权公网" in row("album").locator(".cell-url").inner_text()
            click_mode("lan")

            # 原生单选组键盘切换：方向键移动选中项
            page.locator('.th-address input[value="lan"]').focus()
            page.keyboard.press("ArrowRight")
            page.wait_for_function(
                "() => document.querySelector('input[name=address-mode][value=tailscale]').checked"
            )
            page.keyboard.press("ArrowLeft")
            page.wait_for_function(
                "() => document.querySelector('input[name=address-mode][value=lan]').checked"
            )

            # 详情抽屉与列表共用同一判断，不展示原始陈旧地址
            page.locator('[data-detail="books"]').click()
            page.wait_for_selector(".drawer:not([hidden])", timeout=5000)
            assert page.locator('.drawer-body a[href="https://192.168.1.10:8443/books/"]').count() >= 1
            assert page.locator(".drawer-body a").evaluate_all(
                "els => els.every(e => ['https://192.168.1.10:8443/books/', 'http://127.0.0.1:18002/'].includes(e.getAttribute('href')))"
            )
            assert "legacy-bogus" not in page.locator(".drawer-body").inner_html()
            page.locator('.drawer-head button[aria-label="关闭详情"]').click()

            # 弹窗目标在布局宽窄切换时保留，关闭后按实例与操作恢复焦点
            page.locator('[data-op="network-private"][data-id="album"]').click()
            page.wait_for_selector("[data-visibility-panel]", timeout=5000)
            page.set_viewport_size({"width": 800, "height": 900})
            page.wait_for_selector(".address-picker-narrow", timeout=5000)
            assert page.locator('[data-instance-section="private"][data-instance-id="album"]').is_visible()
            page.set_viewport_size({"width": 1280, "height": 900})
            page.wait_for_selector(".cell-net .network-ops", timeout=5000)
            page.keyboard.press("Escape")
            page.wait_for_function(
                "() => { const a = document.activeElement; return a && a.getAttribute('data-op') === 'network-private' && a.getAttribute('data-id') === 'album'; }",
                timeout=5000,
            )

            lan_hrefs = page.locator(".cell-url a").evaluate_all(
                "els => els.map(e => e.getAttribute('href'))"
            )
            private_state = page.locator('[data-op="network-private"]').evaluate_all(
                "els => els.map(e => e.disabled)"
            )
            api_before = [r for r in requests if "/api/visibility" in r[1] or "/api/network-context" in r[1]]

            # 看 Tailscale：只切换前端地址，不发起探测/刷新/写入
            click_mode("tailscale")
            page.wait_for_timeout(300)
            api_after = [r for r in requests if "/api/visibility" in r[1] or "/api/network-context" in r[1]]
            assert api_after == api_before
            assert not any(method != "GET" for method, _ in requests)
            assert "未授权 Tailscale" in row("album").locator(".cell-url").inner_text()
            assert row("album").locator(".cell-url a").count() == 0
            assert row("notes").locator(f'.cell-url a[href="{notes_url}"]').count() == 1
            assert row("books").locator(f'.cell-url a[href="{books_ts}"]').count() == 1
            assert "TS-HTTP" in row("books").locator(".cell-url").inner_text()
            assert "/books/" in row("books").locator(".cell-url").inner_text()
            assert "192.168.1.10" not in row("books").locator(".cell-url").inner_text()
            assert "未授权 Tailscale" in row("draft").locator(".cell-url").inner_text()
            assert page.locator(".cell-url", has_text="本机").count() == 0
            assert page.locator('[data-op="network-private"]').evaluate_all(
                "els => els.map(e => e.disabled)"
            ) == private_state
            # 搜索条件与行顺序在切换后保持
            page.locator(".filter-input").fill("相册")
            assert page.locator("tbody tr").count() == 1
            click_mode("lan")
            assert page.locator("tbody tr").count() == 1
            assert page.locator(".filter-input").input_value() == "相册"
            page.locator(".filter-input").fill("")
            assert page.locator("tbody tr").count() == len(rows)
            # 切回 LAN 后原 URL 逐字一致
            assert (
                page.locator(".cell-url a").evaluate_all(
                    "els => els.map(e => e.getAttribute('href'))"
                )
                == lan_hrefs
            )

            # 宿主明确未连接：保持在局域网，提示 3 秒固定文案
            network_ctx = {
                "available": False,
                "state": "Stopped",
                "reason": "not_connected",
                "validForSeconds": 60,
            }
            open_page()
            click_label("tailscale")
            page.wait_for_selector(".network-toast:not([hidden])", timeout=5000)
            assert page.locator(".network-toast").inner_text() == "当前主机没有可用的 Tailscale 地址"
            assert page.locator(".network-toast").get_attribute("role") == "status"
            assert page.locator(".network-toast").get_attribute("aria-live") == "polite"
            assert page.locator(".th-address input[value='lan']").is_checked()
            assert not page.locator(".th-address input[value='tailscale']").is_checked()
            assert row("album").locator(f'.cell-url a[href="{album_url}"]').count() == 1

            # 状态过期/未知：提示待核实，不宣称断网，仍在局域网
            network_ctx = {"available": False, "state": "stale", "validForSeconds": 0}
            open_page()
            click_label("tailscale")
            page.wait_for_selector(".network-toast:not([hidden])", timeout=5000)
            assert page.locator(".network-toast").inner_text() == "Tailscale 状态待核实"
            assert page.locator(".th-address input[value='lan']").is_checked()
            assert not page.locator(".th-address input[value='tailscale']").is_checked()

            # 容器宽度响应布局：窄屏把徽章/按钮收回名称下方，选择器移到表格上方
            network_ctx = {"available": True, "selectedIp": "100.64.0.1", "validForSeconds": 60}
            open_page()
            for width in (899, 900):
                page.set_viewport_size({"width": width, "height": 900})
                table_width = page.locator(".table-wrap").evaluate(
                    "el => el.getBoundingClientRect().width"
                )
                expected_compact = table_width < 900
                if expected_compact:
                    page.wait_for_selector(".address-picker-narrow", timeout=5000)
                else:
                    page.wait_for_selector(".th-address .address-modes", timeout=5000)
                assert page.locator(".address-picker-narrow").count() == (1 if expected_compact else 0)
                assert page.locator(".cell-net").count() == (0 if expected_compact else len(rows))
                assert page.locator(".cell-name .network-ops").count() == (len(rows) if expected_compact else 0)
                assert page.get_by_role("radiogroup", name="显示哪种访问地址").count() == 1
                assert page.locator('.address-picker input[value="lan"]').is_checked()
            page.set_viewport_size({"width": 800, "height": 900})
            page.wait_for_selector(".address-picker-narrow", timeout=5000)
            page.wait_for_selector(".cell-name .network-ops", timeout=5000)
            assert page.locator(".cell-net").count() == 0
            click_mode("tailscale")
            assert "未授权 Tailscale" in row("album").locator(".cell-url").inner_text()
            assert row("notes").locator(f'.cell-url a[href="{notes_url}"]').count() == 1

            # command_failed 是探测不确定，不得误报无 Tailscale 地址并切回局域网
            network_ctx = {
                "available": False,
                "state": "unavailable",
                "reason": "command_failed",
                "validForSeconds": 60,
            }
            page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
            page.wait_for_function(
                "() => document.querySelector('.network-toast:not([hidden])')?.textContent.trim() === 'Tailscale 状态待核实'",
                timeout=5000,
            )
            assert page.locator('.address-picker input[value="tailscale"]').is_checked()
            assert row("notes").locator(f'.cell-url a[href="{notes_url}"]').count() == 0
            assert "地址待核实" in row("notes").locator(".cell-url").inner_text()

            # 缓存仍新鲜时最新请求失败，也要暂停旧链接；恢复后不抢占手动选择
            network_ctx = {"available": True, "selectedIp": "100.64.0.1", "validForSeconds": 60}
            page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
            page.wait_for_selector(f'.cell-url a[href="{notes_url}"]', timeout=5000)
            network_abort = True
            page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
            page.wait_for_function(
                "(href) => !Array.from(document.querySelectorAll('.cell-url a')).some(a => a.getAttribute('href') === href)",
                arg=notes_url,
                timeout=5000,
            )
            assert page.locator('.address-picker input[value="tailscale"]').is_checked()

            network_abort = False
            network_ctx = {
                "available": False,
                "state": "Stopped",
                "reason": "not_connected",
                "validForSeconds": 60,
            }
            page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
            page.wait_for_function(
                "() => document.querySelector('.network-toast:not([hidden])')?.textContent.trim() === '当前主机没有可用的 Tailscale 地址'",
                timeout=5000,
            )
            assert page.locator('.address-picker input[value="lan"]').is_checked()

            # 390px 窄屏：地址选择器与名称下方的两项设置在零横向滚动时可见
            page.set_viewport_size({"width": 390, "height": 900})
            page.wait_for_selector(".address-picker-narrow", timeout=5000)
            assert page.locator(".address-mode-explain").count() == 0
            narrow_metrics = page.evaluate(
                """() => {
                    const wrap = document.querySelector('.table-wrap');
                    const picker = document.querySelector('.address-picker-narrow');
                    const cell = document.querySelector('tbody tr .cell-name');
                    const w = wrap.getBoundingClientRect();
                    const p = picker.getBoundingClientRect();
                    const c = cell.getBoundingClientRect();
                    return {wrapLeft: w.left, wrapWidth: w.width, pickerLeft: p.left,
                        pickerRight: p.right, cellRight: c.right, viewport: window.innerWidth,
                        scrollX: window.scrollX};
                }"""
            )
            assert narrow_metrics["pickerLeft"] >= narrow_metrics["wrapLeft"] - 1
            assert narrow_metrics["pickerRight"] <= narrow_metrics["wrapLeft"] + narrow_metrics["wrapWidth"] + 1
            assert narrow_metrics["cellRight"] <= narrow_metrics["viewport"]
            assert narrow_metrics["scrollX"] == 0
            assert not errors, errors
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("public_history", [False, True])
def test_deleted_alias_only_excludes_unrelated_mismatch_but_keeps_public_history(
    env__visibility_w08_round7_fixes, public_history,
):
    from local_webpage_access.visibility_store import reserve_alias_retraction

    ws, reg, cfg = env__visibility_w08_round7_fixes
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=[], public=None))
    reserve_alias_retraction(reg, "demo", "old-demo")
    if public_history:
        _publish__visibility_w08_round7_fixes(reg, _identity__visibility_w08_round7_fixes(reg))
    retire_instance_identity(reg, "demo", state="deleted")
    reg.delete_instance("demo")
    ws.app_manifest_path("demo").unlink()
    write_route_manifest(ws, compile_route_plan("ws", []))
    snap = collect_visibility_snapshot(
        ws, config=cfg, registry=reg, runtime_loader=lambda: {"digest": "wrong"},
        listener_checker=lambda _p: True, gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert snap["runtime"]["status"] != "matched"
    assert any(r["purpose"] == "alias" for r in entry["reservations"])
    assert entry["possiblyPublic"] is public_history
    assert entry["deletedAliasOnly"] is not public_history
    report = visibility_doctor_checks(
        ws, config=cfg, registry=reg, runtime_loader=lambda: {"digest": "wrong"},
        listener_checker=lambda _p: True,
    )
    check = next(c for c in report["checks"] if c["name"] == "reservations")
    assert check["status"] == ("warn" if public_history else "ok")


def test_stopped_instance_http_share_is_inactive_not_missing_risk(
    env__visibility_w08_round7_fixes,
) -> None:
    """已停止实例开启了私网 HTTP 分享且网关已下线路由时，判为 inactive 而非 missing 风险；未授权残留仍判 risk。"""
    from local_webpage_access.visibility_routes import RouteEntry

    ws, reg, cfg = env__visibility_w08_round7_fixes
    set_instance_policy(
        reg,
        "demo",
        InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"], public=None),
    )
    # 1) 实例已停止，且无 HTTP 分享路由 → inactive（零风险）
    reg.update_status("demo", "stopped", desired_state="stopped")
    empty_plan = compile_route_plan("ws", [])
    write_route_manifest(ws, empty_plan)
    _write_state(ws, {
        "status": "verified", "block_reuse": False,
        "applied_plan": empty_plan.to_dict(), "applied_digest": empty_plan.digest(),
    })
    snap_stopped = collect_visibility_snapshot(
        ws,
        config=cfg,
        registry=reg,
        runtime_loader=lambda: {"apps": {}},
        listener_checker=lambda _p: False,
        host_ports={"demo": 21001}, host_port_checker=lambda *_: False,
        gateway_running=True,
    )
    share_stopped = snap_stopped["instances"]["demo"]["httpShare"]
    assert share_stopped["status"] == "inactive", share_stopped
    assert share_stopped["riskReasons"] == [], share_stopped
    assert len(share_stopped["entries"]) == 1
    assert share_stopped["entries"][0]["expected"] is False
    assert share_stopped["entries"][0]["actual"] is False
    assert share_stopped["entries"][0]["risk"] is None
    assert not any("HTTP 分享风险" in w for w in snap_stopped["instances"]["demo"]["addressWarnings"])

    # 2) 实例仍在运行但缺少 HTTP 分享路由 → 仍严格判 missing 风险
    reg.update_status("demo", "running", desired_state="running")
    snap_running = collect_visibility_snapshot(
        ws,
        config=cfg,
        registry=reg,
        runtime_loader=lambda: {"apps": {}},
        listener_checker=lambda _p: False,
        gateway_running=True,
    )
    share_running = snap_running["instances"]["demo"]["httpShare"]
    assert share_running["status"] == "missing", share_running
    assert share_running["riskReasons"], share_running

    # 3) 实例已停止但网关残留未授权范围（tailscale）的 HTTP 分享路由 → 仍严格判 risk
    reg.update_status("demo", "stopped", desired_state="stopped")
    ident = _identity__visibility_w08_round7_fixes(reg)
    leaked_route = RouteEntry(
        entry_id="private:demo:ts-http-leak",
        workspace_id="ws",
        instance_id="demo",
        instance_identity=ident,
        scope="private",
        access_mode="tailscale",
        protocol="http",
        address_family="ipv4",
        listen_host="100.64.0.1",
        listen_port=17880,
        path_prefix="/demo/",
        aliases=("demo",),
        serve="proxy",
        upstream_host="127.0.0.1",
        upstream_port=21001,
        allowed_sources=("100.64.0.0/10",),
    )
    write_route_manifest(ws, compile_route_plan("ws", [leaked_route]))
    snap_leaked = collect_visibility_snapshot(
        ws,
        config=cfg,
        registry=reg,
        runtime_loader=lambda: {"apps": {}},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert snap_leaked["instances"]["demo"]["httpShare"]["status"] == "risk"

    # 4) 实例登记为停服，但网关运行配置读取失败（runtime.status=unknown）→ 不得掩盖为 inactive
    write_route_manifest(ws, compile_route_plan("ws", []))
    snap_unknown_rt = collect_visibility_snapshot(
        ws,
        config=cfg,
        registry=reg,
        runtime_loader=lambda: (_ for _ in ()).throw(RuntimeError("caddy admin down")),
        listener_checker=lambda _p: False,
        gateway_running=True,
    )
    assert snap_unknown_rt["instances"]["demo"]["httpShare"]["status"] == "missing"

    # 5) 实例登记为停服，但后端主机端口仍存活 → 不得掩盖为 inactive
    snap_alive_backend = collect_visibility_snapshot(
        ws,
        config=cfg,
        registry=reg,
        runtime_loader=lambda: {"apps": {}},
        listener_checker=lambda _p: False,
        host_ports={"demo": 21001},
        host_port_checker=lambda *_a: True,
        gateway_running=True,
    )
    assert snap_alive_backend["instances"]["demo"]["httpShare"]["status"] == "missing"


def test_doctor_stopped_http_share_uses_visibility_probes_not_false_fail(
    env__visibility_w08_round7_fixes, monkeypatch
) -> None:
    """doctor 必须带上统一探针：停服实例已核实的 inactive 分享不得误报入口缺失。"""
    ws, reg, cfg = env__visibility_w08_round7_fixes
    cfg = cfg.model_copy(update={"gatewayTls": "internal"})
    set_instance_policy(
        reg, "demo", InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"], public=None)
    )
    reg.update_status("demo", "stopped", desired_state="stopped")
    plan = compile_route_plan("ws", [])
    write_route_manifest(ws, plan)
    _write_state(ws, {
        "status": "verified", "block_reuse": False,
        "applied_plan": plan.to_dict(), "applied_digest": plan.digest(),
    })
    probes = {
        "runtime_loader": lambda: {"apps": {}},
        "listener_checker": lambda _p: False,
        "host_ports": {"demo": 21001},
        "host_port_checker": lambda *_a: False,
        "gateway_running": True,
    }
    monkeypatch.setattr(status_mod, "build_visibility_probes", lambda *_a, **_k: probes)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.caddy_root_cert_fingerprint",
        lambda _ws: "a" * 64,
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.verify_tls_entries_report",
        lambda *_a, **_k: {
            "legacy": False,
            "management": {"status": "skipped", "targets": [], "errors": []},
            "application": {"status": "skipped", "targets": [], "errors": []},
            "localManagement": {"status": "skipped", "targets": [], "errors": []},
        },
    )
    result = check_gateway_tls(ws, cfg, registry=reg)
    assert "私网 HTTP 分享诊断失败" not in result.message, result.message
    assert result.status != "fail", result.message


@pytest.mark.parametrize("case", ["unknown_port", "offline", "failed", "reset", "invalid", "bad_digest"])
def test_chk681_inactive_requires_positive_evidence(env__visibility_w08_round7_fixes, case):
    from local_webpage_access.visibility_status import evaluate_http_share_doctor

    ws, reg, cfg = env__visibility_w08_round7_fixes
    set_instance_policy(
        reg, "demo", InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"]),
    )
    reg.update_status("demo", "failed" if case == "failed" else "stopped", desired_state="stopped")
    plan = compile_route_plan("ws", [])
    write_route_manifest(ws, plan)
    _write_state(ws, {
        "status": "verified", "block_reuse": False, "applied_plan": plan.to_dict(),
        "applied_digest": "wrong" if case == "bad_digest" else plan.digest(),
    })

    def loader():
        if case == "reset":
            raise ConnectionResetError("temporary disconnect")
        if case == "invalid":
            raise ValueError("corrupt config")
        return {"apps": {}}

    snap = collect_visibility_snapshot(
        ws, config=cfg, registry=reg, runtime_loader=loader, listener_checker=lambda _: False,
        gateway_running=case != "offline", host_ports={"demo": 21001},
        host_port_checker=lambda *_: None if case == "unknown_port" else False,
    )
    assert snap["instances"]["demo"]["httpShare"]["status"] != "inactive"
    assert evaluate_http_share_doctor(snap)["status"] != "ok"
    assert bool(snap["runtime"].get("retryable")) == (case == "reset")
