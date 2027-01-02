"""W04.01–W04.06：确定性路由清单、分面渲染、应用核实与回滚测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from local_webpage_access.config import Config, PortPool, new_workspace_config_text
from local_webpage_access.paths import Workspace
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.visibility_apply import (
    GatewayApplyError,
    apply_route_plan,
    read_apply_state,
    runtime_config_matches,
)
from local_webpage_access.visibility_policy import default_workspace_visibility
from local_webpage_access.visibility_routes import (
    RouteConflictError,
    RoutePlan,
    compile_route_plan,
    compile_workspace_plan,
    load_route_manifest,
    render_management_routes,
    render_plan_config,
    render_private_routes,
    render_public_routes,
    write_route_manifest,
)

# ---- merged imports ----
import json
import subprocess
from typer.testing import CliRunner
from local_webpage_access import host_bootstrap
from local_webpage_access.host_bootstrap import CaddyOfferResult
from local_webpage_access.host_bootstrap import ComponentNeed
from local_webpage_access.host_bootstrap import DockerOfferResult
from local_webpage_access.host_bootstrap import maybe_offer_caddy_install
from local_webpage_access.version_requirements import MIN_CADDY_VERSION
import os
import shutil
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from typing import Any
from tests.scripts._helpers import free_loopback_ports
from tests.scripts._caddy import caddy_binary, isolated_adapter_binary, requires_caddy
from local_webpage_access.config import load_config
from local_webpage_access.config_edit import save_workspace_visibility
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.lifecycle import remove_instance
from local_webpage_access.models import DesiredState
from local_webpage_access.models import InstanceManifest
from local_webpage_access.models import Kind
from local_webpage_access.models import ResourceProfile
from local_webpage_access.models import Runtime
from local_webpage_access.models import ServingMode
from local_webpage_access.models import StaticConfig
from local_webpage_access.models import Status
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_manager import apply_management_change
from local_webpage_access.visibility_manager import preview_management_change
from local_webpage_access.visibility_policy import ApplicationDefaultPolicy
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
from local_webpage_access.visibility_policy import ManagementPolicy
from local_webpage_access.visibility_policy import VisibilityBlockedError
from local_webpage_access.visibility_policy import VisibilityPolicyError
from local_webpage_access.visibility_policy import WorkspaceVisibilityPolicy
from local_webpage_access.visibility_publish import outlet_capability
from local_webpage_access.visibility_routes import compile_workspace_routes_from_state
from local_webpage_access.visibility_service import VisibilityServiceCode
from local_webpage_access.visibility_service import precheck_update_visibility
from local_webpage_access.visibility_store import ensure_instance_identity
from local_webpage_access.visibility_store import get_instance_state
from local_webpage_access.visibility_store import list_operations
from local_webpage_access.visibility_store import set_instance_policy
from local_webpage_access.visibility_store import source_identity_for
import sqlite3
import yaml
from local_webpage_access.registry.connection import CURRENT_SCHEMA_VERSION, get_schema_version
from local_webpage_access.visibility_policy import PublicGrant
from local_webpage_access.visibility_policy import VisibilityConflictError
from local_webpage_access.visibility_store import list_grants
from local_webpage_access.visibility_store import release_reservation
from local_webpage_access.visibility_store import reserve_resource
from local_webpage_access.visibility_store import reserved_aliases
from local_webpage_access.visibility_store import reserved_ports
from local_webpage_access.visibility_store import update_public_binding
import copy
from local_webpage_access.visibility_apply import _withdrawn_listeners_still_open
from local_webpage_access.visibility_manager import ManagerRequestContext
from local_webpage_access.visibility_manager import evaluate_manager_request
from local_webpage_access.visibility_publish import apply_outlet_change
from local_webpage_access.visibility_publish import apply_publish
from local_webpage_access.visibility_publish import preview_outlet_change
from local_webpage_access.visibility_publish import preview_publish
from local_webpage_access.visibility_service import apply_policy_change
from local_webpage_access.visibility_sources import source_interfaces_for_networks
from local_webpage_access.visibility_sources import tailscale_path_evidence
from local_webpage_access.visibility_apply import state_path
from unittest.mock import MagicMock
from local_webpage_access.visibility_apply import _probes_for_plan
from tests.scripts._helpers import make_container_manifest
from local_webpage_access import visibility_apply as apply_mod
from local_webpage_access import visibility_gateway_adapter as adapter_mod
from local_webpage_access.cli import app
from local_webpage_access.visibility_apply import recover_blocked_plan
from local_webpage_access.visibility_policy import validate_lan_cidr
from local_webpage_access.visibility_store import active_reservations
from local_webpage_access.visibility_store import create_operation
import contextlib
import dataclasses
from local_webpage_access import config as config__visibility_round10_bugfixes
from local_webpage_access import visibility_apply
from local_webpage_access import visibility_gateway_adapter
from local_webpage_access import visibility_routes as routes
from local_webpage_access import visibility_store
from local_webpage_access.errors import RegistryError
from tests.scripts.test_visibility_policy import _candidate as _candidate__visibility_round10_bugfixes
from tests.scripts.test_visibility_policy import _dual_stack_snapshot
from tests.scripts.test_visibility_policy import _seed as _seed__visibility_round10_bugfixes
from tests.scripts.test_visibility_policy import _workspace as _workspace__visibility_round10_bugfixes


def _entry(entry_id: str, **overrides) -> dict:
    base = dict(
        entry_id=entry_id,
        workspace_id="ws-1",
        scope="private",
        access_mode="lan",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=8080,
        protocol="http",
        upstream_host="127.0.0.1",
        upstream_port=21001,
        instance_id="app-a",
        instance_identity="id-a",
        policy_revision=1,
        route_version=1,
        aliases=("one",),
    )
    base.update(overrides)
    if base.get("scope") == "private" and "allowed_sources" not in overrides:
        base["allowed_sources"] = ("192.168.1.0/24",)
    return base


class FakeGateway:
    def __init__(self, root: Path, *, owner: str | None = None) -> None:
        self.ws = Workspace(root)
        self.owner = owner or {
            "owner": "lwa_service_user",
            "workspace_match": True,
            "admin_alive": True,
            "pid": None,
            "process_user": "tester",
        }
        self.config = Config(
            staticGateway="caddy",
            portPool=PortPool(start=22000, end=22050),
            visibility=default_workspace_visibility(),
        )
        self.main_config_path = lambda: self.ws.static_gateway / "Caddyfile"
        self._main = self.main_config_path()
        self.reloads: list[str] = []

    def detect_backend(self) -> str:
        return "caddy"

    def inspect_caddy_owner(self) -> dict:
        return dict(self.owner)

    def _admin_base_url(self) -> str:
        return "http://127.0.0.1:19999"


def _current_runtime(gw: FakeGateway) -> dict[str, str]:
    text = gw._main.read_text(encoding="utf-8")
    marker = "# visibility-plan:"
    for line in text.splitlines():
        if line.startswith(marker):
            return {"digest": line.removeprefix(marker).strip()}
    return {}


def _runtime_with_first(gw: FakeGateway, first: dict[str, str]):
    calls = {"n": 0}

    def load() -> dict[str, str]:
        calls["n"] += 1
        if calls["n"] == 1:
            return first
        return _current_runtime(gw)

    return load


def _plan_with(entries: list[dict]) -> RoutePlan:
    return compile_route_plan("ws-1", entries)


def test_route_plan_is_deterministic_and_order_independent() -> None:
    a = _entry("app-a", aliases=("alpha", "beta"))
    b = _entry(
        "app-b",
        instance_id="app-b",
        instance_identity="id-b",
        upstream_port=21002,
        aliases=("gamma",),
        route_version=2,
    )
    plan1 = compile_route_plan("ws-1", [a, b])
    plan2 = compile_route_plan("ws-1", [b, a])
    assert plan1.digest() == plan2.digest()
    assert [r.entry_id for r in plan1.routes] == [r.entry_id for r in plan2.routes]
    assert plan1.to_dict() == plan2.to_dict()
    assert RoutePlan.from_dict(plan1.to_dict()).digest() == plan1.digest()


def test_route_conflicts_and_scope_isolation_render() -> None:
    private = _entry("app-a", aliases=("foo",))
    public = _entry(
        "public-a",
        scope="public",
        access_mode="loopback",
        listen_host="127.0.0.1",
        listen_port=41000,
        aliases=(),
        instance_id="app-a",
    )
    plan = _plan_with([private, public])
    assert render_private_routes(plan) == render_private_routes(plan)
    private_text = "\n".join(render_private_routes(plan))
    public_text = "\n".join(render_public_routes(plan))
    management_text = "\n".join(
        render_management_routes(
            _plan_with(
                [
                    _entry(
                        "management",
                        scope="management",
                        access_mode="lan",
                        listen_host="192.168.1.10",
                        listen_port=9443,
                        upstream_port=17800,
                        allowed_sources=("192.168.1.0/24",),
                        instance_id=None,
                        instance_identity=None,
                        aliases=(),
                    )
                ]
            )
        )
    )
    assert "handle_path /foo/*" in private_text
    assert "/foo/*" not in public_text
    assert "17800" in management_text
    assert "/foo/*" not in management_text
    assert "/assets/*" not in private_text + public_text
    # 私有别名混入公开入口必须被拒绝渲染
    with pytest.raises(RouteConflictError, match="复用别名"):
        _plan_with(
            [
                private,
                _entry(
                    "public-a",
                    scope="public",
                    access_mode="loopback",
                    listen_host="127.0.0.1",
                    listen_port=41000,
                    aliases=("foo",),
                    instance_id="app-b",
                    instance_identity="id-b",
                ),
            ]
        )

    # 前缀相似别名禁止同时发布
    with pytest.raises(RouteConflictError, match="前缀相似"):
        _plan_with(
            [
                _entry("app-a", aliases=("foo",)),
                _entry(
                    "app-b",
                    instance_id="app-b",
                    instance_identity="id-b",
                    upstream_port=21002,
                    aliases=("foo-bar",),
                ),
            ]
        )
    # 公网缺少实例身份拒绝
    with pytest.raises(RouteConflictError, match="实例身份"):
        _plan_with(
            [
                _entry(
                    "public",
                    scope="public",
                    access_mode="direct",
                    listen_host="203.0.113.10",
                    listen_port=41000,
                    aliases=(),
                    instance_identity=None,
                )
            ]
        )
    # 管理端口不能与应用共享
    with pytest.raises(RouteConflictError, match="管理端口"):
        _plan_with(
            [
                _entry(
                    "management",
                    scope="management",
                    access_mode="lan",
                    listen_host="192.168.1.10",
                    listen_port=17800,
                    upstream_port=17800,
                    allowed_sources=("192.168.1.0/24",),
                    instance_id=None,
                    instance_identity=None,
                    aliases=(),
                ),
                _entry("app-a", listen_port=17800),
            ]
        )


def test_workspace_plan_compiles_private_and_public_entries() -> None:
    plan = compile_workspace_plan(
        "ws-1",
        management={
            "scope": "local",
            "listenHost": "127.0.0.1",
            "listenPort": 17800,
            "upstreamPort": 17800,
        },
        apps=[
            {
                "instance_id": "app-a",
                "instance_identity": "id-a",
                "policy_revision": 2,
                "route_version": 3,
                "host_port": 21001,
                "alias": "alpha",
                "private": ["lan"],
                "private_bind": {
                    "listenHost": "127.0.0.1",
                    "listenPort": 8080,
                    "allowed_sources": ("192.168.1.0/24",),
                },
                "public": {
                    "mode": "loopback",
                    "protocol": "http",
                    "addressFamily": "ipv4",
                    "listenHost": "127.0.0.1",
                    "listenPort": 42000,
                },
            }
        ],
    )
    scopes = [route.scope for route in plan.routes]
    assert scopes == ["private", "public"]
    assert plan.by_scope("management") == []  # local 管理保留回环直连，不生成自反代路由
    public = plan.by_scope("public")[0]
    assert public.instance_identity == "id-a"
    assert public.listen_port == 42000


def test_new_model_main_config_ignores_residual_conf_and_stale_manifest(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    from local_webpage_access.config import load_config

    config = load_config(ws)
    gw = StaticGateway(ws, config)
    # 残留旧站点/别名片段与旧 visibility-routes.json 均不得成为冷启动真源。
    ws.static_sites.mkdir(parents=True, exist_ok=True)
    ws.static_aliases.mkdir(parents=True, exist_ok=True)
    (ws.static_sites / "stale.conf").write_text(
        ":29999 { respond `STALE_SITE` }\n", encoding="utf-8"
    )
    (ws.static_aliases / "stale.conf").write_text(
        "handle_path /stale/* { respond `STALE_ALIAS` }\n", encoding="utf-8"
    )
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    write_route_manifest(ws, plan)
    text = gw._assemble_main_config()
    assert plan.digest_marker() not in text
    assert "STALE_SITE" not in text
    assert "STALE_ALIAS" not in text
    assert "/alpha/" not in text
    # 重复组装完全一致
    assert gw._assemble_main_config() == text


def test_apply_verifies_runtime_listeners_and_targets_then_records_state(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    calls: list[str] = []

    result = apply_route_plan(
        gw,
        plan,
        validator=lambda path, text: calls.append("validate") or True,
        reloader=lambda: calls.append("reload") or (True, ""),
        runtime_config_loader=lambda: {"_lwa_plan_digest": plan.digest()},
        listener_verifier=lambda p: calls.append("listener") or True,
        target_probes=[{"url": "http://127.0.0.1:8080/alpha/"}],
        probe_runner=lambda probe: calls.append("probe") or True,
    )
    assert result["ok"] is True
    assert result["status"] == "verified"
    assert calls == ["validate", "reload", "listener", "probe"]
    state = read_apply_state(gw.ws)
    assert state["status"] == "verified"
    assert state["applied_digest"] == plan.digest()
    assert "handle_path /alpha/*" in gw._main.read_text(encoding="utf-8")
    assert load_route_manifest(gw.ws).digest() == plan.digest()
    assert gw._main.with_name("Caddyfile.prev").exists() is False


def test_runtime_config_mismatch_rejects_wrong_digest_and_missing_routes() -> None:
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    ok, detail = runtime_config_matches({"digest": "wrong"}, plan)
    assert ok is False and "摘要不匹配" in detail
    ok, detail = runtime_config_matches({"routes": []}, plan)
    assert ok is False and "缺少" in detail
    ok, _ = runtime_config_matches({"digest": plan.digest()}, plan)
    assert ok is True


def test_candidate_validation_failure_leaves_main_untouched(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    gw._main.parent.mkdir(parents=True, exist_ok=True)
    gw._main.write_text("old-config\n", encoding="utf-8")
    plan = _plan_with([_entry("app-a")])
    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            plan,
            validator=lambda path, text: "bad syntax",
            reloader=lambda: (True, ""),
        )
    assert exc_info.value.stage == "validate"
    assert gw._main.read_text(encoding="utf-8") == "old-config\n"
    assert read_apply_state(gw.ws)["status"] == "failed"
    # 旧备份仍可恢复定位
    assert gw._main.with_name("Caddyfile.prev").read_text(encoding="utf-8") == "old-config\n"


def test_reload_failure_rolls_back_without_restoring_revoked_route(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    prev_plan = _plan_with(
        [
            _entry("app-a", aliases=("keepa",)),
            _entry(
                "app-b",
                instance_id="app-b",
                instance_identity="id-b",
                upstream_port=21002,
                aliases=("revoked",),
            ),
        ]
    )
    apply_route_plan(
        gw,
        prev_plan,
        validator=lambda path, text: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"digest": prev_plan.digest()},
        listener_verifier=lambda p: True,
    )
    # 收紧：撤回 app-b，同时新增 app-c；新配置首次 reload 失败，回滚不得恢复 revoked
    new_plan = _plan_with(
        [
            _entry("app-a", aliases=("keepa",)),
            _entry(
                "app-c",
                instance_id="app-c",
                instance_identity="id-c",
                upstream_port=21003,
                aliases=("newc",),
            ),
        ]
    )
    reload_calls = {"n": 0}

    def flaky_reload() -> tuple[bool, str]:
        reload_calls["n"] += 1
        if reload_calls["n"] == 1:
            return False, "simulated reload failure"
        return True, ""

    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            new_plan,
            validator=lambda path, text: True,
            reloader=flaky_reload,
            runtime_config_loader=lambda: _current_runtime(gw),
            listener_verifier=lambda p: True,
        )
    assert exc_info.value.rolled_back is True
    assert exc_info.value.stage == "reload"
    text = gw._main.read_text(encoding="utf-8")
    assert "handle_path /keepa/*" in text
    assert "/revoked/" not in text
    assert "/newc/" not in text
    state = read_apply_state(gw.ws)
    assert state["status"] == "rolled_back"
    assert state["block_reuse"] is False


def test_runtime_mismatch_and_probe_failure_rollback(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            plan,
            validator=lambda path, text: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=_runtime_with_first(gw, {"digest": "other"}),
            listener_verifier=lambda p: True,
        )
    assert exc_info.value.stage == "runtime_mismatch"
    assert exc_info.value.rolled_back is True

    probe_calls = {"n": 0}

    def fail_first_probe(probe: dict) -> bool:
        probe_calls["n"] += 1
        return probe_calls["n"] > 1

    gw2 = FakeGateway(tmp_path / "ws2")
    gw2.ws.ensure_workspace_dirs()
    with pytest.raises(GatewayApplyError) as exc_probe:
        apply_route_plan(
            gw2,
            plan,
            validator=lambda path, text: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=_runtime_with_first(gw2, {"digest": plan.digest()}),
            listener_verifier=lambda p: True,
            target_probes=[{"url": "http://example.invalid/"}],
            probe_runner=fail_first_probe,
        )
    assert exc_probe.value.stage == "probe"
    assert exc_probe.value.rolled_back is True


def test_rollback_failure_marks_unknown_and_blocks_reuse(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            plan,
            validator=lambda path, text: True,
            reloader=lambda: (False, "always fail"),
            runtime_config_loader=lambda: {"digest": plan.digest()},
            listener_verifier=lambda p: True,
        )
    assert exc_info.value.stage == "rollback_failed"
    state = read_apply_state(gw.ws)
    assert state["status"] == "unknown"
    assert state["block_reuse"] is True
    with pytest.raises(GatewayApplyError, match="阻止复用"):
        apply_route_plan(
            gw,
            plan,
            validator=lambda path, text: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"digest": plan.digest()},
            listener_verifier=lambda p: True,
        )


def test_stale_plan_is_rejected_before_write(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    gw._main.parent.mkdir(parents=True, exist_ok=True)
    gw._main.write_text("old\n", encoding="utf-8")
    plan = _plan_with([_entry("app-a")])
    newer = _plan_with([_entry("app-a", route_version=2)])
    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            plan,
            reload_plan=lambda: newer,
            validator=lambda path, text: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"digest": plan.digest()},
            listener_verifier=lambda p: True,
        )
    assert exc_info.value.stage == "stale_plan"
    assert gw._main.read_text(encoding="utf-8") == "old\n"


def test_rendered_config_is_stable_and_contains_digest_marker() -> None:
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    first = render_plan_config(plan, admin_port=18999)
    second = render_plan_config(plan, admin_port=18999)
    assert first == second
    assert plan.digest_marker() in first
    assert "admin 127.0.0.1:18999" in first
    assert "bind 127.0.0.1" in first


# ---- merged from test_visibility_gateway_install.py ----

def _proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_caddy_ok_skips_install_and_reports_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        host_bootstrap,
        "detect_caddy",
        lambda **_: ComponentNeed(name="caddy", status="ok", version="2.11.4"),
    )
    monkeypatch.setattr(
        host_bootstrap.shutil, "which", lambda name: "/opt/caddy" if name == "caddy" else None
    )
    called: list = []
    result = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=None,
        confirm=lambda prompt: called.append(prompt) or True,
        runner=lambda cmd: called.append(cmd),
    )
    assert result.status == "ok"
    assert result.attempted is False
    assert result.binary == "/opt/caddy"
    assert called == []


def test_caddy_missing_noninteractive_default_no_prompt_no_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        host_bootstrap, "detect_caddy", lambda **_: ComponentNeed(name="caddy", status="missing")
    )
    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: False)
    monkeypatch.setattr(host_bootstrap.shutil, "which", lambda name: None)
    called: list = []
    result = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=None,
        confirm=lambda prompt: called.append(prompt) or True,
        runner=lambda cmd: called.append(cmd),
    )
    assert result.status == "skipped"
    assert result.attempted is False
    assert result.restricted is True
    assert called == []
    assert any("非交互" in msg for msg in result.messages)


def test_caddy_missing_interactive_prompt_defaults_yes_and_rechecks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = [
        ComponentNeed(name="caddy", status="missing"),
        ComponentNeed(name="caddy", status="ok", version=MIN_CADDY_VERSION),
    ]
    monkeypatch.setattr(host_bootstrap, "detect_caddy", lambda **_: states.pop(0))
    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(host_bootstrap, "_system_caddy_service_active", lambda *a, **k: None)
    monkeypatch.setattr(
        host_bootstrap.shutil,
        "which",
        lambda name: "/usr/local/bin/caddy" if name == "caddy" else None,
    )
    prompts: list[str] = []
    commands: list[list[str]] = []

    def confirm(prompt: str) -> bool:
        prompts.append(prompt)
        return True

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        return _proc(0)

    result = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=None,
        confirm=confirm,
        runner=fake_run,
    )
    assert prompts == [
        "强烈推荐安装 Caddy，以使用路径别名、HTTPS 和远程访问控制。现在安装吗？[Y/n] "
    ]
    assert len(commands) == 1
    assert commands[0][0] == "bash"
    assert result.status == "installed"
    assert result.attempted is True
    assert result.script_ok is True
    assert result.recheck_ok is True


def test_caddy_prompt_enter_accepts_and_explicit_flags_skip_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = [
        ComponentNeed(name="caddy", status="missing"),
        ComponentNeed(name="caddy", status="ok", version="2.11.4"),
    ]
    monkeypatch.setattr(
        host_bootstrap,
        "detect_caddy",
        lambda **_: (
            states.pop(0) if states else ComponentNeed(name="caddy", status="ok", version="2.11.4")
        ),
    )
    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(host_bootstrap, "_system_caddy_service_active", lambda *a, **k: None)
    monkeypatch.setattr(
        host_bootstrap.shutil,
        "which",
        lambda name: "/usr/local/bin/caddy" if name == "caddy" else None,
    )
    calls: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: calls.append(prompt) or "")
    result = maybe_offer_caddy_install(platform="macos", runner=lambda cmd: _proc(0))
    assert result.status == "installed"
    assert len(calls) == 1

    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(
        host_bootstrap, "detect_caddy", lambda **_: ComponentNeed(name="caddy", status="missing")
    )
    prompts: list[str] = []
    skipped = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=False,
        confirm=lambda p: prompts.append(p) or True,
    )
    assert skipped.status == "skipped"
    assert prompts == []

    states[:] = [
        ComponentNeed(name="caddy", status="missing"),
        ComponentNeed(name="caddy", status="ok", version="2.11.4"),
    ]
    monkeypatch.setattr(host_bootstrap, "detect_caddy", lambda **_: states.pop(0))
    installed = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=True,
        confirm=lambda p: prompts.append(p) or False,
        runner=lambda cmd: _proc(0),
    )
    assert installed.status == "installed"
    assert prompts == []


def test_caddy_outdated_separate_confirmation_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        host_bootstrap,
        "detect_caddy",
        lambda **_: ComponentNeed(name="caddy", status="outdated", version="2.6.0"),
    )
    monkeypatch.setattr(
        host_bootstrap.shutil, "which", lambda name: "/usr/bin/caddy" if name == "caddy" else None
    )
    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: True)
    prompts: list[str] = []
    skipped = maybe_offer_caddy_install(
        platform="macos",
        confirm=lambda prompt: prompts.append(prompt) or False,
    )
    assert skipped.status == "skipped"
    assert len(prompts) == 1
    assert "升级可能影响" in prompts[0]
    assert "[y/N]" in prompts[0]

    states = [
        ComponentNeed(name="caddy", status="missing"),
        ComponentNeed(name="caddy", status="missing"),
    ]
    monkeypatch.setattr(host_bootstrap, "detect_caddy", lambda **_: states.pop(0))
    monkeypatch.setattr(host_bootstrap, "_system_caddy_service_active", lambda *a, **k: None)
    failed = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=True,
        runner=lambda cmd: _proc(1, stderr="brew failed"),
    )
    assert failed.status == "failed"
    assert failed.script_ok is False
    assert failed.recheck_ok is False
    assert any("brew failed" in msg for msg in failed.messages)

    # 安装后复检失败与脚本失败可区分
    monkeypatch.setattr(
        host_bootstrap, "detect_caddy", lambda **_: ComponentNeed(name="caddy", status="missing")
    )
    recheck_failed = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=True,
        runner=lambda cmd: _proc(0),
    )
    assert recheck_failed.status == "failed"
    assert recheck_failed.script_ok is True
    assert recheck_failed.recheck_ok is False


def test_caddy_install_stops_when_system_service_exists_and_preserve_script_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        host_bootstrap, "detect_caddy", lambda **_: ComponentNeed(name="caddy", status="missing")
    )
    monkeypatch.setattr(
        host_bootstrap.shutil, "which", lambda name: "/usr/bin/caddy" if name == "caddy" else None
    )
    commands: list[list[str]] = []
    monkeypatch.setattr(
        host_bootstrap,
        "_system_caddy_service_active",
        lambda *a, **k: "检测到已有系统 caddy.service（is-active=active）",
    )
    result = maybe_offer_caddy_install(
        platform="linux",
        install_caddy=True,
        runner=lambda cmd: commands.append(cmd),
    )
    assert result.status == "failed"
    assert result.attempted is False
    assert commands == []
    assert any("系统 caddy.service" in msg for msg in result.messages)

    scripts = Path(__file__).resolve().parents[2] / "src/local_webpage_access/scripts"
    linux = (scripts / "install-caddy-linux.sh").read_text(encoding="utf-8")
    assert "LWA_CADDY_PRESERVE_SYSTEM_SERVICE" in linux
    assert "默认推荐流程不接管/停止已有服务" in linux
    mac = (scripts / "install-caddy-macos.sh").read_text(encoding="utf-8")
    assert "LWA_CADDY_PRESERVE_SYSTEM_SERVICE" in mac


def _stub_init_cli(monkeypatch: pytest.MonkeyPatch) -> dict:
    from local_webpage_access import autostart as asm

    captured: dict = {"caddy": [], "docker": []}
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.existing_foreign_manager_hint", lambda *a, **k: None
    )
    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_caddy_install",
        lambda **kwargs: (
            captured["caddy"].append(kwargs)
            or CaddyOfferResult(messages=["caddy-offer"], status="ok")
        ),
    )
    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_docker_install",
        lambda **kwargs: captured["docker"].append(kwargs) or DockerOfferResult(messages=[]),
    )
    monkeypatch.setattr(
        asm,
        "maybe_offer_autostart_install",
        lambda *a, **k: type("R", (), {"messages": [], "attempted": False, "ok": True})(),
    )
    return captured


def test_init_cli_caddy_flags_and_gateway_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.cli import app

    captured = _stub_init_cli(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(app, ["init", "--workspace", str(tmp_path / "a")])
    assert result.exit_code == 0, result.output
    assert len(captured["caddy"]) == 1
    assert captured["caddy"][0]["install_caddy"] is None
    assert len(captured["docker"]) == 1

    captured = _stub_init_cli(monkeypatch)
    result = runner.invoke(
        app, ["init", "--workspace", str(tmp_path / "b"), "--install-caddy", "--no-install-docker"]
    )
    assert result.exit_code == 0, result.output
    assert captured["caddy"][0]["install_caddy"] is True

    captured = _stub_init_cli(monkeypatch)
    result = runner.invoke(
        app,
        [
            "init",
            "--workspace",
            str(tmp_path / "c"),
            "--static-gateway",
            "builtin",
            "--no-install-docker",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["caddy"] == []

    result = runner.invoke(
        app, ["init", "--workspace", str(tmp_path / "d"), "--install-caddy", "--no-install-caddy"]
    )
    assert result.exit_code == 2
    assert "互斥" in result.output

    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_caddy_install",
        lambda **kwargs: CaddyOfferResult(
            messages=["failed"], status="failed", attempted=True, script_ok=False, recheck_ok=False
        ),
    )
    result = runner.invoke(app, ["init", "--workspace", str(tmp_path / "e"), "--no-install-docker"])
    assert result.exit_code == 1


def test_setup_cli_caddy_offer_json_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_webpage_access.cli import app
    from local_webpage_access.setup import SetupReport

    calls: list[dict] = []
    monkeypatch.setattr(
        "local_webpage_access.setup.run_setup",
        lambda **kwargs: SetupReport(platform="macos", items=[]),
    )
    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_docker_install",
        lambda **kwargs: DockerOfferResult(messages=[]),
    )

    def fake_caddy(**kwargs):
        calls.append(kwargs)
        return CaddyOfferResult(messages=["caddy-msg"], status="skipped", restricted=True)

    monkeypatch.setattr(host_bootstrap, "maybe_offer_caddy_install", fake_caddy)
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["caddy_offer"]["status"] == "skipped"
    assert data["caddy_offer"]["restricted"] is True
    assert calls[0]["install_caddy"] is False  # JSON 默认不安装

    calls.clear()
    result = runner.invoke(app, ["setup", "--no-install-caddy"])
    assert result.exit_code == 0, result.output
    assert calls[0]["install_caddy"] is False

    result = runner.invoke(app, ["setup", "--install-caddy", "--no-install-caddy"])
    assert result.exit_code == 2
    assert "互斥" in result.output

    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_caddy_install",
        lambda **kwargs: CaddyOfferResult(
            messages=["failed"], status="failed", attempted=True, script_ok=False, recheck_ok=False
        ),
    )
    result = runner.invoke(app, ["setup", "--install-caddy"])
    assert result.exit_code == 1


def test_linux_preserve_mode_disables_only_newly_enabled_service(tmp_path: Path) -> None:
    script = (
        Path(__file__).resolve().parents[2]
        / "src/local_webpage_access/scripts/install-caddy-linux.sh"
    ).read_text(encoding="utf-8")
    script = script.rsplit('\nmain "$@"', 1)[0]
    sourced = tmp_path / "install-functions.sh"
    sourced.write_text(script, encoding="utf-8")
    state = tmp_path / "service-state"
    harness = r'''
set -euo pipefail
source "$1"
STATE="$2"
systemctl() {
  local action="$1"
  if [[ "$action" == "disable" ]]; then
    printf 'active=inactive\nenabled=disabled\n' > "$STATE"
    return 0
  fi
  active="inactive"
  enabled="disabled"
  if [[ -f "$STATE" ]]; then
    source "$STATE"
  fi
  if [[ "$action" == "is-active" ]]; then
    printf '%s\n' "$active"
    [[ "$active" == "active" ]]
    return
  fi
  if [[ "$action" == "is-enabled" ]]; then
    printf '%s\n' "$enabled"
    [[ "$enabled" == "enabled" || "$enabled" == "enabled-runtime" ]]
    return
  fi
  return 0
}
run_sudo() { "$@"; }
export LWA_CADDY_PRESERVE_SYSTEM_SERVICE=1
printf 'active=inactive\nenabled=disabled\n' > "$STATE"
preserve_preexisting_service_state
printf 'active=active\nenabled=enabled\n' > "$STATE"
disable_system_caddy_service
grep -q 'active=inactive' "$STATE"
grep -q 'enabled=disabled' "$STATE"
printf 'active=active\nenabled=enabled\n' > "$STATE"
if (preserve_preexisting_service_state); then
  echo 'preexisting service was not rejected' >&2
  exit 9
fi
'''
    result = subprocess.run(
        ["bash", "-c", harness, "bash", str(sourced), str(state)],
        capture_output=True,
        check=False,
    )
    output = result.stdout.decode("utf-8", "replace") + result.stderr.decode(
        "utf-8", "replace"
    )
    assert result.returncode == 0, output
    assert "停用本次安装新启用" in output
    assert "默认推荐流程不接管/停止已有服务" in output


# ---- merged from test_visibility_bugfixes.py ----

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed(
    reg: Registry,
    ws: Workspace,
    iid: str,
    *,
    host_port: int,
    source_identity: str | None = "src",
    private: list[str] | None = None,
) -> InstanceManifest:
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
    ensure_instance_identity(
        reg, iid, source_identity=source_identity, default_private=list(private or [])
    )
    return manifest


# ---- BUG-03 / BUG-06 / BUG-07：路由编译与渲染 --------------------------------


def test_bug03_local_management_not_self_proxy_and_remote_is_distinct(tmp_path: Path) -> None:
    plan = compile_workspace_plan(
        "ws",
        management={
            "scope": "local",
            "listenHost": "127.0.0.1",
            "listenPort": 17800,
            "upstreamPort": 17800,
        },
        apps=[],
    )
    assert plan.by_scope("management") == []
    with pytest.raises(RouteConflictError, match="自反代"):
        compile_route_plan(
            "ws",
            [
                {
                    "entry_id": "management",
                    "workspace_id": "ws",
                    "scope": "management",
                    "access_mode": "local",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 17800,
                    "protocol": "http",
                    "upstream_port": 17800,
                }
            ],
        )
    remote = compile_workspace_plan(
        "ws",
        management=[
            {
                "scope": "lan",
                "listenHost": "192.168.1.10",
                "listenPort": 9443,
                "protocol": "https",
                "tls": "internal",
                "hosts": ("192.168.1.10",),
                "tls_names": ("192.168.1.10",),
                "allowed_sources": ("192.168.1.0/24",),
                "upstreamPort": 17800,
            }
        ],
        apps=[],
    )
    entry = remote.by_scope("management")[0]
    assert entry.listen_host == "192.168.1.10" and entry.listen_port == 9443
    assert entry.upstream_port == 17800
    text = render_plan_config(remote)
    assert "https://192.168.1.10:9443" in text
    assert "reverse_proxy 127.0.0.1:17800" in text
    assert "192.168.1.0/24" in text
    assert text.count("skip_install_trust") == 1
    assert text.count("auto_https disable_redirects") == 1
    deduplicated = render_plan_config(
        remote,
        global_options=["skip_install_trust", "auto_https disable_redirects"],
    )
    assert deduplicated.count("skip_install_trust") == 1
    assert deduplicated.count("auto_https disable_redirects") == 1


def _install_network_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    from local_webpage_access import visibility_sources

    class _Cand:
        def evidence(self) -> dict[str, Any]:
            return {
                "interface": "eth0",
                "address": "192.168.1.10",
                "medium": "ethernet",
                "prefixlen": 24,
                "network": "192.168.1.0/24",
                "source": "test",
                "trusted": True,
                "unavailableReason": None,
            }

    monkeypatch.setattr(visibility_sources, "lan_candidate_evidence", lambda candidates=None: [_Cand().evidence()])
    monkeypatch.setattr(
        visibility_sources,
        "source_interfaces_for_networks",
        lambda networks, candidates=None: {
            "authorizedNetworks": list(networks),
            "trustedInterfaces": ["192.168.1.0/24"],
            "matchingInterfaces": [
                {
                    "interface": "eth0",
                    "address": "192.168.1.10",
                    "network": "192.168.1.0/24",
                    "trusted": True,
                }
            ],
            "hasTrustedPath": True,
            "evidence": [],
            "unavailableReasons": [],
        },
    )
    monkeypatch.setattr(
        visibility_sources,
        "tailscale_path_evidence",
        lambda snapshot=None, **kw: visibility_sources.SourceDecision(
            allowed=True,
            scope="tailscale",
            reason="test",
            code="ok",
            evidence_source="test",
        ),
    )


def _tls_workspace(tmp_path: Path, scope: str = "lan") -> tuple[Workspace, Registry, Config]:
    root = tmp_path / f"ws-{scope}"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    policy = WorkspaceVisibilityPolicy(
        management=ManagementPolicy(scope=scope, networks=["192.168.1.0/24"] if scope == "lan" else []),
        applicationDefault=ApplicationDefaultPolicy(private=[]),
    )
    cfg = Config(
        staticGateway="caddy",
        gatewayTls="internal",
        portPool=PortPool(start=21000, end=21050),
        visibility=policy,
    )
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg, cfg


def test_bug06_private_routes_use_real_interface_source_restriction_and_dedicated_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_network_evidence(monkeypatch)
    from local_webpage_access.visibility_policy import ManagementPolicy as MP

    ws, reg, _cfg = _tls_workspace(tmp_path, "local")
    try:
        _seed(reg, ws, "alpha", host_port=21001, private=["lan", "tailscale"])
        _seed(reg, ws, "plain", host_port=21002, private=["lan"])
        # 同一实例同一别名同时授权 LAN+Tailscale，不得自身冲突
        policy = InstanceVisibilityPolicy(private=["lan", "tailscale"])
        reg_manifest = ws.app_manifest_path("alpha")
        manifest = InstanceManifest.load(reg_manifest)
        manifest.static.routeMode = "name"
        manifest.static.routeHost = "alpha"
        manifest.save(reg_manifest)
        reg.upsert_from_manifest(manifest)
        set_instance_policy(reg, "alpha", policy, expected_revision=1)
        set_instance_policy(
            reg, "plain", InstanceVisibilityPolicy(private=["lan"]), expected_revision=1
        )
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=21100, end=21150),
            visibility=WorkspaceVisibilityPolicy(
                management=MP(scope="lan", networks=["192.168.1.0/24"]),
                applicationDefault=ApplicationDefaultPolicy(private=[]),
            ),
        )
        plan = compile_workspace_routes_from_state(
            ws,
            cfg,
            reg,
            tailscale_snapshot={"available": True, "state": "Running", "ipv4": "100.64.0.8"},
        )
        private = plan.by_scope("private")
        alpha = [r for r in private if r.instance_id == "alpha" and r.access_mode == "lan"][0]
        alpha_ts = [r for r in private if r.instance_id == "alpha" and r.access_mode == "tailscale"][0]
        assert alpha.listen_host == "192.168.1.10"
        assert alpha_ts.listen_host == "100.64.0.8"
        assert alpha.allowed_sources == ("192.168.1.0/24",)
        assert "100.64.0.0/10" in alpha_ts.allowed_sources
        plain = [r for r in private if r.instance_id == "plain"][0]
        assert plain.listen_host == "192.168.1.10"
        assert plain.listen_port != 21002
        assert plain.listen_port != alpha.listen_port
        assert plain.allowed_sources == ("192.168.1.0/24",)
        rendered = "\n".join(render_private_routes(plan))
        assert "remote_ip 192.168.1.0/24" in rendered
        assert "remote_ip 100.64.0.0/10" in rendered
        assert "reverse_proxy 127.0.0.1:21002" in rendered
        # 无别名私网入口不应只有 404 兜底
        plain_text = "\n".join(
            render_private_routes(
                compile_route_plan(plan.workspace_id, [plain])
            )
        )
        assert "reverse_proxy 127.0.0.1:21002" in plain_text
        assert "respond 403" in plain_text
    finally:
        reg.close()


def test_bug07_remote_management_uses_interface_ip_not_cidr_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_network_evidence(monkeypatch)
    ws, reg, cfg = _tls_workspace(tmp_path, "lan")
    try:
        plan = compile_workspace_routes_from_state(ws, cfg, reg)
        entries = plan.by_scope("management")
        assert len(entries) == 1
        entry = entries[0]
        assert entry.listen_host == "192.168.1.10"
        assert entry.listen_port == cfg.managerTlsPort
        assert entry.upstream_port == cfg.managerPort
        assert entry.protocol == "https" and entry.tls == "internal"
        assert entry.allowed_sources == ("192.168.1.0/24",)
        assert entry.hosts == ("192.168.1.10",)
        assert "192.168.1.0/24" not in entry.hosts
        text = render_plan_config(plan)
        assert "https://192.168.1.10:9443" in text
        assert "bind 192.168.1.10" in text
        assert "remote_ip 192.168.1.0/24" in text
        assert "respond 403" in text
        # 明文远程管理被拒绝生成
        plain_cfg = cfg.model_copy(update={"gatewayTls": "off"})
        plain_plan = compile_workspace_routes_from_state(ws, plain_cfg, reg)
        assert plain_plan.by_scope("management") == []
        assert any("gatewayTls=internal" in warn for warn in plain_plan.warnings)
    finally:
        reg.close()


def test_bug04_public_render_uses_exclusive_handles_no_404_shadowing() -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo",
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
            }
        ],
    )
    text = "\n".join(render_public_routes(plan))
    assert "http://:42000" in text
    assert "bind 127.0.0.1" in text
    # 反代必须在 handle 互斥块内，不能是顶层指令后跟无条件 handle 404
    assert "handle {\n\t\tvars lwa_instance_id `demo`\n\t\tvars lwa_instance_identity `id-demo`\n" in text
    handle_idx = text.index("handle {\n\t\tvars lwa_instance_id `demo`")
    assert "reverse_proxy 127.0.0.1:21001" in text[handle_idx:]
    # BUG-1508：反代上游（例如本机静态路由）也会返回路由标记，必须用覆盖操作
    # 删除上游值后再写入当前路由标记，否则响应中可能出现两个标记并误判探针。
    assert "header >X-LWA-Route-Marker" in text[handle_idx:]
    assert "\n\treverse_proxy" not in text
    assert "respond 404" in text


def test_bug05_explicit_public_revoke_is_not_treated_as_keep(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(static_gateway="builtin"), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], public={"mode": "loopback", "protocol": "http"}),
            expected_revision=1,
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42000},
        )
        cfg = load_config(ws)
        cfg.visibility.outlet.enabled = True
        cfg.save(ws.config_path)
        cfg = load_config(ws)
        kept = compile_workspace_routes_from_state(ws, cfg, reg)
        assert len(kept.by_scope("public")) == 1
        cleared = compile_workspace_routes_from_state(
            ws,
            cfg,
            reg,
            override_instance_id="demo",
            override_private=[],
            override_public=None,
            override_route_version=2,
        )
        assert cleared.by_scope("public") == []
        # 适配器目标策略无 public 也必须清空旧公网授权
        adapter = StaticVisibilityGateway(ws, cfg)
        route_plan = adapter._build_plan(
            {
                "operation_id": "op",
                "instance_id": "demo",
                "route_version": 3,
                "target_policy": {"version": 1, "private": [], "public": None},
                "target_binding": None,
            }
        )
        assert route_plan.by_scope("public") == []
    finally:
        reg.close()


# ---- BUG-08 / BUG-09：静态站点与冷启动重算 ----------------------------------


def test_bug08_and_bug09_static_file_service_included_and_stale_manifest_ignored(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    public = ws.app_public("demo")
    public.mkdir(parents=True, exist_ok=True)
    (public / "index.html").write_text("<h1>static-ok</h1>", encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        cfg = load_config(ws)
        from local_webpage_access.static_gateway import StaticGateway

        gw = StaticGateway(ws, cfg)
        # 旧残留清单声称存在别的公开/私有路由
        stale = compile_route_plan(
            "stale",
            [
                {
                    "entry_id": "private:lan:demo:stale",
                    "workspace_id": "stale",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 8080,
                    "protocol": "http",
                    "upstream_port": 21001,
                    "instance_id": "demo",
                    "instance_identity": "x",
                    "aliases": ("stale",),
                    "allowed_sources": ("192.168.1.0/24",),
                }
            ],
        )
        write_route_manifest(ws, stale)
        text = gw._assemble_main_config()
        assert "file_server" in text
        assert str(public) in text
        # 无显式 Host 的 local 静态站也使用无主机名站点地址，localhost 与
        # 127.0.0.1 均可命中；socket 仍由 bind 收敛到回环地址。
        assert "http://:21001" in text
        assert "bind 127.0.0.1" in text
        assert "/stale/" not in text
        assert "127.0.0.1:8080" not in text
        assert stale.digest_marker() not in text
    finally:
        reg.close()


# ---- 新模型别名与静态停用收敛 ------------------------------------------------


def test_visibility_alias_saves_before_apply_and_restores_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.path_alias import set_instance_path_alias

    root = tmp_path / "alias-ws"
    init_workspace(root, start_manager=False, static_gateway="caddy")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = _seed(reg, ws, "demo", host_port=21001)
        manifest.static.routeMode = "name"
        manifest.static.routeHost = "old"
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        ws.app_gateway_config("demo").write_text("old\n", encoding="utf-8")
        observed: list[str | None] = []

        def apply_latest(self: Any) -> dict[str, Any]:
            current = InstanceManifest.load(ws.app_manifest_path("demo"))
            observed.append(current.static.routeHost if current.static else None)
            return {"applied": True}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", apply_latest)
        result = set_instance_path_alias(
            ws, load_config(ws), reg, "demo", "new", skip_compat_check=True
        )
        assert result.alias == "new" and result.gateway_reloaded is True
        assert observed == ["new"]

        def fail_new_then_restore(self: Any) -> dict[str, Any]:
            current = InstanceManifest.load(ws.app_manifest_path("demo"))
            value = current.static.routeHost if current.static else None
            observed.append(value)
            if value == "next":
                raise RuntimeError("injected alias apply failure")
            return {"applied": True}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", fail_new_then_restore)
        with pytest.raises(RuntimeError, match="injected alias apply failure"):
            set_instance_path_alias(
                ws, load_config(ws), reg, "demo", "next", skip_compat_check=True
            )
        restored = InstanceManifest.load(ws.app_manifest_path("demo"))
        assert restored.static is not None and restored.static.routeHost == "new"
        assert reg.get_static_site("demo")["route_host"] == "new"  # type: ignore[index]
        assert observed[-2:] == ["next", "new"]

        from local_webpage_access.errors import RecognitionError
        import local_webpage_access.path_alias as alias_mod

        def fail_live(*args: Any, **kwargs: Any) -> Any:
            raise RecognitionError("injected live verification failure", kind="content")

        monkeypatch.setattr(alias_mod, "verify_alias_live", fail_live)
        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", apply_latest)
        with pytest.raises(RecognitionError, match="injected live verification failure"):
            set_instance_path_alias(ws, load_config(ws), reg, "demo", "live-fail")
        restored_live = InstanceManifest.load(ws.app_manifest_path("demo"))
        assert restored_live.static is not None and restored_live.static.routeHost == "new"
        assert restored_live.desiredAlias == "live-fail"
        assert reg.get_static_site("demo")["route_host"] == "new"  # type: ignore[index]
        assert observed[-2:] == ["live-fail", "new"]
    finally:
        reg.close()


def test_disabled_static_instance_is_not_compiled_back_into_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(tmp_path / "disabled-ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = _seed(reg, ws, "demo", host_port=21001)
        manifest.static.enabled = False
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        plan = compile_workspace_routes_from_state(ws, load_config(ws), reg)
        assert plan.by_scope("local") == []
        assert "21001" not in render_plan_config(plan)

        from local_webpage_access.static_gateway import StaticGateway

        gateway = StaticGateway(ws, load_config(ws))
        gateway.generate_site_config("demo", 21001, ws.app_public("demo"))

        def sync_without_disabled(self: Any) -> dict[str, Any]:
            latest = compile_workspace_routes_from_state(ws, load_config(ws), reg)
            assert latest.by_scope("local") == []
            write_route_manifest(ws, latest)
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", sync_without_disabled)
        gateway.disable("demo")
        assert load_route_manifest(ws).by_scope("local") == []  # type: ignore[union-attr]
    finally:
        reg.close()


# ---- BUG-10 / BUG-11：回滚交集与运行配置核实 ---------------------------------


class _FakeStatic:
    def __init__(self, root: Path) -> None:
        self.ws = Workspace(root)
        self.config = Config(
            staticGateway="caddy",
            portPool=PortPool(start=22000, end=22050),
            visibility=default_workspace_visibility(),
        )
        self.main_config_path = lambda: self.ws.static_gateway / "Caddyfile"
        self._main = self.main_config_path()
        self.reloads = 0

    def detect_backend(self) -> str:
        return "caddy"

    def inspect_caddy_owner(self) -> dict:
        return {
            "owner": "lwa_service_user",
            "workspace_match": True,
            "admin_alive": True,
            "pid": None,
        }

    def _admin_base_url(self) -> str:
        return "http://127.0.0.1:19999"


def _current_runtime__visibility_bugfixes(gw: Any) -> dict[str, str]:
    text = gw._main.read_text(encoding="utf-8")
    marker = "# visibility-plan:"
    for line in text.splitlines():
        if line.startswith(marker):
            return {"digest": line.removeprefix(marker).strip()}
    return {}


def _route_plan(entries: list[dict[str, Any]]) -> RoutePlan:
    return compile_route_plan("ws", entries)


def _private_entry(entry_id: str, alias: str, upstream: int = 21001, **kw: Any) -> dict[str, Any]:
    return {
        "entry_id": entry_id,
        "workspace_id": "ws",
        "scope": "private",
        "access_mode": "lan",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": 8080,
        "protocol": "http",
        "upstream_port": upstream,
        "instance_id": entry_id,
        "instance_identity": f"id-{entry_id}",
        "aliases": (alias,),
        "allowed_sources": ("192.168.1.0/24",),
        **kw,
    }


def test_bug10_validation_failure_removes_revoked_route_and_adapter_rollback_never_resurrects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = _FakeStatic(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    prev = _route_plan(
        [_private_entry("keep", "keepa"), _private_entry("old", "revoked", upstream=21002)]
    )
    apply_route_plan(
        gw,
        prev,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"_lwa_plan_digest": prev.digest()},
        listener_verifier=lambda p: True,
    )
    new = _route_plan([_private_entry("keep", "keepa")])

    calls = {"n": 0}

    def validator(path: Path, text: str) -> bool:
        calls["n"] += 1
        return calls["n"] != 1  # 仅让新候选校验失败；回滚子集应可通过并移除旧授权路由

    with pytest.raises(GatewayApplyError) as exc:
        apply_route_plan(
            gw,
            new,
            validator=validator,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: _current_runtime__visibility_bugfixes(gw),
            listener_verifier=lambda p: True,
        )
    assert exc.value.stage == "validate" and exc.value.rolled_back is True
    text = gw._main.read_text(encoding="utf-8")
    assert "/keepa/" in text and "/revoked/" not in text
    state = read_apply_state(gw.ws)
    assert state["status"] == "rolled_back"
    assert "/revoked/" not in json.dumps(state.get("applied_plan") or {})

    # 适配器 rollback 只应回滚授权交集，不能整份重放旧清单
    import local_webpage_access.visibility_gateway_adapter as adapter_mod

    applied: list[RoutePlan] = []
    monkeypatch.setattr(
        adapter_mod,
        "apply_route_plan",
        lambda static, plan, **kw: applied.append(plan) or {"ok": True},
    )
    adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
    adapter.ws = gw.ws
    adapter.static = gw
    adapter.config = gw.config
    adapter._previous = {"op": prev}
    adapter._applied = {"op": new}
    # 合成路由测试替身：在测试层提供当前权威清单，不依赖生产回滚豁免缺失 manifest。
    monkeypatch.setattr(adapter, "_compile_latest_workspace", lambda **_kw: new)
    adapter.rollback_visibility({"operation_id": "op"})
    assert len(applied) == 1
    assert [r.entry_id for r in applied[-1].routes] == ["keep"]
    assert "/revoked/" not in render_plan_config(applied[-1])


def test_bug11_structured_runtime_verification_rejects_extra_listener_and_reports_probe_truth(
    tmp_path: Path,
) -> None:
    gw = _FakeStatic(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    plan = _route_plan([_private_entry("app", "alpha")])
    result = apply_route_plan(
        gw,
        plan,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"_lwa_plan_digest": plan.digest()},
        listener_verifier=lambda p: True,
    )
    assert result["targetsVerified"] is False
    assert result["probesRun"] == 0

    result2 = apply_route_plan(
        _FakeStatic(tmp_path / "ws2"),
        plan,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"_lwa_plan_digest": plan.digest()},
        listener_verifier=lambda p: True,
        target_probes=[{"url": "http://127.0.0.1:8080/other/"}],
        probe_runner=lambda probe: True,
    )
    assert result2["targetsVerified"] is False
    assert result2["unverifiedRoutes"]

    # 真实 Caddy JSON 结构：额外监听/错误上游/缺失别名都必须拒绝
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": {
                        "listen": ["127.0.0.1:8080", "127.0.0.1:22123"],
                        "routes": [
                            {
                                "match": [
                                    {
                                        "path": ["/alpha/*"],
                                        "remote_ip": {"ranges": ["192.168.1.0/24"]},
                                    },
                                    {
                                        "path": ["/alpha"],
                                        "remote_ip": {"ranges": ["192.168.1.0/24"]},
                                    },
                                ],
                                "handle": [
                                    {
                                        "handler": "vars",
                                        "lwa_instance_id": "app",
                                        "lwa_instance_identity": "id-app",
                                    },
                                    {
                                        "handler": "reverse_proxy",
                                        "upstreams": [{"dial": "127.0.0.1:21001"}],
                                    }
                                ],
                            }
                        ],
                    }
                }
            }
        }
    }
    ok, detail = runtime_config_matches(actual, plan)
    assert ok is False and "多余监听" in detail
    bad_upstream = json.loads(json.dumps(actual))
    bad_upstream["apps"]["http"]["servers"]["srv0"]["listen"] = ["127.0.0.1:8080"]
    bad_upstream["apps"]["http"]["servers"]["srv0"]["routes"][0]["handle"][1]["upstreams"][0]["dial"] = "127.0.0.1:9999"
    ok, detail = runtime_config_matches(bad_upstream, plan)
    assert ok is False and "上游不匹配" in detail
    # 摘要匹配但结构化内容错误不得走捷径
    bad_upstream["_lwa_plan_digest"] = plan.digest()
    ok, _ = runtime_config_matches(bad_upstream, plan)
    assert ok is False


# ---- BUG-12：builtin 能力误判 ------------------------------------------------


def test_bug12_builtin_and_production_gateway_capability_fail_closed() -> None:
    vis = default_workspace_visibility()
    builtin = Config(staticGateway="builtin", visibility=vis)
    prod_gw = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
    cap = outlet_capability(builtin, gateway=prod_gw, caddy_bin=False)
    assert cap["ready"] is False
    assert cap["caddyAvailable"] is False
    assert cap["restricted"] is True
    assert any("gateway switch caddy" in reason for reason in cap["reasons"])
    assert cap["steps"]
    caddy_cfg = Config(staticGateway="caddy", visibility=vis)
    cap2 = outlet_capability(caddy_cfg, gateway=prod_gw, caddy_bin=False)
    assert cap2["ready"] is False and cap2["caddyAvailable"] is False

    class Fake:
        def apply_visibility(self, plan: dict) -> dict:
            return {"applied": True}

    cap3 = outlet_capability(caddy_cfg, gateway=Fake(), caddy_bin=False)
    assert cap3["ready"] is True


# ---- BUG-01：daemon 每次导入读取最新可见范围策略 ------------------------------


def test_bug01_daemon_reloads_latest_policy_and_fails_closed_on_bad_config(tmp_path: Path) -> None:
    from local_webpage_access import daemon as daemon_mod

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    base_text = new_workspace_config_text(static_gateway="builtin")
    ws.config_path.write_text(base_text, encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        stale_cfg = load_config(ws)
        z1 = tmp_path / "one.zip"
        with zipfile.ZipFile(z1, "w") as zf:
            zf.writestr("readme.txt", "unknown1")
        s1 = daemon_mod.process_zip(ws, stale_cfg, reg, z1)
        assert s1["instance_id"]
        assert get_instance_state(reg, s1["instance_id"])["private_scope"] == []
        # 修改磁盘配置为默认私网 lan；继续用旧 config 对象调用也必须读到新策略
        new_text = base_text.replace(
            "  applicationDefault:\n    private: []",
            "  applicationDefault:\n    private:\n      - lan",
        )
        ws.config_path.write_text(new_text, encoding="utf-8")
        z2 = tmp_path / "two.zip"
        with zipfile.ZipFile(z2, "w") as zf:
            zf.writestr("readme.txt", "unknown2")
        s2 = daemon_mod.process_zip(ws, stale_cfg, reg, z2)
        assert s2["instance_id"]
        assert get_instance_state(reg, s2["instance_id"])["private_scope"] == ["lan"]
        # 配置损坏 fail-closed：拒绝导入、不新增实例
        ws.config_path.write_text("visibility: [unclosed\n", encoding="utf-8")
        before = len(reg.list_instances())
        z3 = tmp_path / "three.zip"
        with zipfile.ZipFile(z3, "w") as zf:
            zf.writestr("readme.txt", "unknown3")
        s3 = daemon_mod.process_zip(ws, stale_cfg, reg, z3)
        assert s3["action"] == "failed" and s3["instance_id"] is None
        assert len(reg.list_instances()) == before
    finally:
        reg.close()


def test_daemon_caddy_import_applies_routes_and_surfaces_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access.static_gateway import StaticGateway

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    calls = 0

    def sync(self: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": True, "status": "verified"}

    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", sync)
    archive = tmp_path / "pending.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("readme.txt", "unknown")
    try:
        summary = daemon_mod.process_zip(ws, load_config(ws), reg, archive)
        assert summary["action"] == "pending"
        assert calls == 1

        monkeypatch.setattr(
            StaticVisibilityGateway,
            "sync_workspace_routes",
            lambda self: (_ for _ in ()).throw(RuntimeError("injected inbox sync failure")),
        )
        second = tmp_path / "pending-2.zip"
        with zipfile.ZipFile(second, "w") as zf:
            zf.writestr("readme.txt", "unknown-2")
        failed = daemon_mod.process_zip(ws, load_config(ws), reg, second)
        assert failed["action"] == "imported"
        assert "路由应用失败" in failed["note"]
    finally:
        reg.close()


# ---- BUG-02：迁移记录来源身份，缺身份暂停公开复核 ---------------------------


def test_bug02_migration_records_source_identity_and_missing_source_requires_review(
    tmp_path: Path,
) -> None:
    from local_webpage_access.visibility_migration import execute_migration, preview_migration

    ws = Workspace(tmp_path / "legacy")
    ws.ensure_workspace_dirs()
    album_port, mystery_port, manager_port = free_loopback_ports(3)
    ws.config_path.write_text(
        "staticGateway: builtin\n"
        f"managerPort: {manager_port}\n"
        "managerHost: 0.0.0.0\n"
        "instanceBindHost: 0.0.0.0\n",
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        original = ws.app_original_zip("album")
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(b"zipdata")
        known = InstanceManifest(
            id="album",
            name="Album",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=album_port),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
            sourceKind="zip",
            sourceZipPath=str(original),
        )
        known.save(ws.app_manifest_path("album"))
        reg.upsert_from_manifest(known)
        unknown = InstanceManifest(
            id="mystery",
            name="Mystery",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=mystery_port),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
            sourceKind="zip",
        )
        unknown.save(ws.app_manifest_path("mystery"))
        reg.upsert_from_manifest(unknown)
    finally:
        reg.close()
    preview = preview_migration(ws)
    by_id = {p["instanceId"]: p for p in preview["projects"]}
    assert by_id["album"]["sourceIdentityKnown"] is True
    assert by_id["mystery"]["sourceIdentityKnown"] is False
    execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        stop_old=lambda info: True,
        migrate_project=lambda project: None,
        rebuild_project=lambda project: None,
        start_new=lambda info: True,
        verify_project=lambda project: True,
        confirm_source_review=True,
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        expected = source_identity_for("zip", path=str(original))
        album_state = get_instance_state(reg, "album")
        assert album_state["source_identity"] == expected
        assert album_state["public_mode"] is None
        mystery_state = get_instance_state(reg, "mystery")
        assert mystery_state["source_identity"] is None
        assert mystery_state["operation_stage"] == "review_required"
        assert any(
            op["kind"] == "visibility.review" and op["instance_id"] == "mystery"
            for op in list_operations(reg, instance_id="mystery")
        )
        # 迁移后首次换源仍需两次确认；同源更新不触发换源确认
        set_instance_policy(
            reg,
            "album",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            expected_revision=1,
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 20050},
        )
        same = precheck_update_visibility(reg, "album", expected)
        assert same["public"] is True and same["source_changed"] is False
        with pytest.raises(VisibilityBlockedError) as exc:
            precheck_update_visibility(reg, "album", "new-source")
        assert exc.value.code == VisibilityServiceCode.SOURCE_CHANGE_CONFIRM
        changed = precheck_update_visibility(
            reg,
            "album",
            "new-source",
            source_change_confirmed=True,
            continue_public_confirmed=True,
        )
        assert changed["source_changed"] is True
        # 缺少来源身份的公开实例：更新时暂停公网并要求复核
        set_instance_policy(
            reg,
            "mystery",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            expected_revision=1,
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 20051},
        )
        with pytest.raises(VisibilityBlockedError) as exc2:
            precheck_update_visibility(reg, "mystery", "new-source")
        assert exc2.value.code == VisibilityServiceCode.REVIEW_REQUIRED
        assert get_instance_state(reg, "mystery")["public_mode"] is None
    finally:
        reg.close()


# ---- BUG-13：管理面实际应用/核实/回滚 ---------------------------------------


def test_bug13_management_apply_uses_gateway_and_rolls_back_config_on_failure(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    cfg = load_config(ws)
    cfg.gatewayTls = "internal"
    cfg.staticGateway = "caddy"
    cfg.save(ws.config_path)
    from local_webpage_access.static_gateway import caddy_root_cert_path

    root_cert = caddy_root_cert_path(ws)
    root_cert.parent.mkdir(parents=True, exist_ok=True)
    root_cert.write_text("test CA presence marker", encoding="utf-8")
    cfg = load_config(ws)
    target = {"scope": "lan", "networks": ["192.168.1.0/24"]}
    digest = preview_management_change(cfg.visibility.management, target, workspace=ws)["confirmationDigest"]

    class GoodGateway:
        calls: list[Any]

        def __init__(self) -> None:
            self.calls = []

        def apply_management_route(self, *, target_policy=None) -> dict:
            self.calls.append(target_policy)
            return {
                "applied": True,
                "newEntryVerified": True,
                "oldEntryCleanup": "verified_removed",
                "planDigest": "digest",
            }

    good = GoodGateway()
    result = apply_management_change(
        ws, target, preview_digest=digest, confirmed=True, gateway=good
    )
    assert result["newEntryVerified"] is True and result["gatewayApplied"] is True
    assert result["oldEntryCleanup"] == "verified_removed"
    assert load_config(ws).visibility.management.scope == "lan"
    assert len(good.calls) == 1

    # 失败：回滚配置并尽力恢复旧路由
    digest2 = preview_management_change(
        load_config(ws).visibility.management, {"scope": "local"}, workspace=ws
    )["confirmationDigest"]

    class BadGateway:
        def __init__(self) -> None:
            self.calls = 0

        def apply_management_route(self, *, target_policy=None) -> dict:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("simulated apply failure")
            return {"applied": True, "newEntryVerified": True}

    bad = BadGateway()
    with pytest.raises(VisibilityPolicyError, match="回滚"):
        apply_management_change(
            ws, {"scope": "local"}, preview_digest=digest2, confirmed=True, gateway=bad
        )
    assert load_config(ws).visibility.management.scope == "lan"
    assert bad.calls == 2  # 新应用失败后尝试恢复旧管理路由
    # 低层无网关调用仍不得谎报已核实
    direct = apply_management_change(
        ws,
        {"scope": "local"},
        preview_digest=digest2,
        confirmed=True,
    )
    assert direct["newEntryVerified"] is False
    assert direct["gatewayApplied"] is False


# ---- BUG-14：服务端核验会话与前端不自报身份 --------------------------------


def test_bug14_ui_payload_has_no_self_declared_session_and_remote_apply_uses_server_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 前端：预览与确认请求体不得携带 sessionSource/sessionKind
    node_script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert');
const appBody = fs.readFileSync(process.argv[1], 'utf8');
const calls = [];
const context = { window: { __LWA_TEST_HOOKS__: {} }, console, navigator: {} };
vm.runInNewContext(appBody, context);
let root;
context.window.LWA.createManagerApp(
  { createApp: c => { root = c; return {}; } },
  { fetch: (path, opts) => {
      calls.push({ path, body: opts && opts.body ? JSON.parse(opts.body) : null });
      if (path.endsWith('/preview')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, preview: {
          confirmationDigest: 'd', target: { scope: 'lan', networks: ['192.168.1.0/24'] },
          losesSessionAccess: true, requiresConfirmation: true,
        }})});
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, sessionLost: true }) });
  }}
);
const state = root.data();
Object.assign(state, root.methods);
state.toast = () => {};
state.loadVisibility = () => Promise.resolve();
(async () => {
  state.visibility.management.scope = 'lan';
  state.visibility.management.networksText = '192.168.1.0/24';
  await root.methods.visibilityPreviewManagement.call(state);
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(calls.length, 2);
  for (const c of calls) {
    assert.ok(c.body);
    assert.strictEqual(c.body.sessionSource, undefined);
    assert.strictEqual(c.body.sessionKind, undefined);
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    app_js = Path(__file__).resolve().parents[2] / "src" / "local_webpage_access" / "manager_static" / "app.js"
    subprocess.run(["node", "-e", node_script, str(app_js)], check=True)

    # 后端：远程会话请求体自报 local 无效，预览/确认使用同一服务端身份
    from fastapi.testclient import TestClient

    from local_webpage_access.manager_api import create_app, ensure_token

    root = tmp_path / "remote-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    cfg = load_config(ws)
    save_workspace_visibility(
        ws,
        cfg.visibility.model_copy(
            update={"management": ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])}
        ),
    )
    cfg = load_config(ws)
    ready_plan = compile_workspace_plan(
        "ws",
        apps=[],
        management={
            "scope": "lan",
            "listenHost": "192.168.1.10",
            "listenPort": cfg.managerTlsPort,
            "protocol": "https",
            "tls": "internal",
            "hosts": ("192.168.1.10",),
            "allowed_sources": ("192.168.1.0/24",),
            "upstreamPort": cfg.managerPort,
        },
    )
    write_route_manifest(ws, ready_plan)
    from local_webpage_access.visibility_apply import state_path

    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_digest": ready_plan.digest()}),
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, cfg, reg, token=token)

    class _Fake:
        def __init__(self) -> None:
            self.calls = 0

        def apply_management_route(self, *, target_policy=None) -> dict:
            self.calls += 1
            return {
                "applied": True,
                "newEntryVerified": True,
                "oldEntryCleanup": "verified_removed",
            }

    fake = _Fake()
    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: fake)
    headers = {
        "X-Forwarded-For": "192.168.1.50",
        "X-Forwarded-Proto": "https",
        "Authorization": f"Bearer {token}",
    }
    try:
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url=f"https://192.168.1.10:{cfg.managerTlsPort}",
        ) as client:
            res = client.post(
                "/api/visibility/management/preview",
                headers=headers,
                json={
                    "target": {"scope": "local"},
                    "sessionSource": "127.0.0.1",
                    "sessionKind": "local",
                },
            )
            assert res.status_code == 200, res.text
            preview = res.json()["preview"]
            assert preview["losesSessionAccess"] is True
            res2 = client.post(
                "/api/visibility/management/apply",
                headers=headers,
                json={
                    "target": {"scope": "local"},
                    "previewDigest": preview["confirmationDigest"],
                    "confirmed": True,
                    "sessionSource": "127.0.0.1",
                    "sessionKind": "local",
                },
            )
            assert res2.status_code == 200, res2.text
            body = res2.json()
            assert body["sessionLost"] is True and body["gatewayApplied"] is True
            assert fake.calls == 1
    finally:
        reg.close()


# ---- 真实隔离 Caddy：公网/静态/管理 HTTPS 渲染与结构化核实 ------------------


class _Handler(BaseHTTPRequestHandler):
    marker = "UPSTREAM_OK"

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/health":
            body = b'{"ok": true}'
        else:
            body = f"{self.marker}:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        return


def _start_upstream() -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def _get(url: str, *, insecure: bool = False) -> tuple[int, str]:
    ctx = None
    if insecure:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(url, timeout=3, context=ctx) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _distinct_free_ports__visibility_isolated(count: int, max_attempts: int = 50) -> list[int]:
    ports: list[int] = []
    for _ in range(max_attempts):
        candidate = _free_port()
        if candidate not in ports:
            ports.append(candidate)
        if len(ports) == count:
            return ports
    raise AssertionError(f"无法在 {max_attempts} 次尝试内分配 {count} 个互异端口：{ports}")


@requires_caddy
def test_real_isolated_caddy_public_static_and_management_tls(tmp_path: Path, monkeypatch) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    binary = isolated_adapter_binary(monkeypatch)
    upstream, upstream_port = _start_upstream()
    proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port, static_port, pub_port, mgmt_port = _distinct_free_ports__visibility_isolated(4)
        root = tmp_path / "site"
        root.mkdir()
        (root / "index.html").write_text("STATIC_FILE_OK", encoding="utf-8")
        ws = Workspace(tmp_path / "caddy-ws")
        ws.ensure_workspace_dirs()
        plan = compile_route_plan(
            "ws-real",
            [
                {
                    "entry_id": "local:demo",
                    "workspace_id": "ws-real",
                    "scope": "local",
                    "access_mode": "local",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": static_port,
                    "protocol": "http",
                    "upstream_port": None,
                    "instance_id": "demo",
                    "instance_identity": "id",
                    "serve": "static",
                    "root": str(root),
                },
                {
                    "entry_id": "public:demo",
                    "workspace_id": "ws-real",
                    "scope": "public",
                    "access_mode": "loopback",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": pub_port,
                    "protocol": "http",
                    "upstream_port": upstream_port,
                    "instance_id": "demo",
                    "instance_identity": "id",
                },
                {
                    "entry_id": "management",
                    "workspace_id": "ws-real",
                    "scope": "management",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": mgmt_port,
                    "protocol": "https",
                    "tls": "internal",
                    "upstream_port": upstream_port,
                    "allowed_sources": ("127.0.0.0/8",),
                    "tls_names": ("127.0.0.1",),
                },
            ],
        )
        main = ws.static_gateway / "Caddyfile"
        main.parent.mkdir(parents=True, exist_ok=True)
        main.write_text(
            render_plan_config(plan, admin_port=admin_port),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env.update(
            {
                "HOME": str(tmp_path),
                "XDG_DATA_HOME": str(ws.run / "caddy-data"),
                "XDG_CONFIG_HOME": str(ws.run / "caddy-config"),
            }
        )
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=0.5).read()
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        else:
            pytest.fail("isolated caddy admin did not start")
        loaded = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2).read()
        )
        class AdapterStatic:
            def __init__(self) -> None:
                self.ws = ws
                self.config = load_config(ws)

            def detect_backend(self) -> str:
                return "caddy"

            def main_config_path(self) -> Path:
                return main

            def _admin_base_url(self) -> str:
                return f"http://127.0.0.1:{admin_port}"

            def inspect_caddy_owner(self) -> dict:
                return {
                    "owner": "lwa_service_user",
                    "workspace_match": True,
                    "admin_alive": True,
                    "pid": proc.pid,
                }

            def _reload_with_self_heal(self) -> tuple[bool, str]:
                result = subprocess.run(
                    [
                        binary,
                        "reload",
                        "--config",
                        str(main),
                        "--adapter",
                        "caddyfile",
                        "--address",
                        f"127.0.0.1:{admin_port}",
                    ],
                    capture_output=True,
                    env=env,
                    timeout=15,
                    check=False,
                )
                return result.returncode == 0, result.stderr.decode("utf-8", "replace")

        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        ws.run.mkdir(parents=True, exist_ok=True)
        (ws.run / "admin-port").write_text(f"{admin_port}\n", encoding="utf-8")
        adapter.ws = ws
        adapter.config = load_config(ws)
        adapter.config.gatewayTls = "internal"
        adapter.static = AdapterStatic()
        adapter.static.config.gatewayTls = "internal"
        applied = adapter._apply_with_probes(plan)
        assert applied["ok"] is True
        assert applied["probesRun"] == 3, applied["probesRun"]
        assert applied["unverifiedRoutes"] == [], applied["unverifiedRoutes"]
        assert applied["targetsVerified"] is True, applied["targetsVerified"]
        ok, detail = runtime_config_matches(loaded, plan)
        assert ok is True, detail
        status, body = _get(f"http://127.0.0.1:{static_port}/")
        assert status == 200 and "STATIC_FILE_OK" in body
        status, body = _get(f"http://127.0.0.1:{pub_port}/anything")
        assert status == 200 and "UPSTREAM_OK" in body
        request = urllib.request.Request(
            f"http://127.0.0.1:{pub_port}/anything",
            headers={"Host": "public.example"},
        )
        with urllib.request.urlopen(request, timeout=3) as public_response:
            public_body = public_response.read().decode("utf-8", "replace")
            assert public_response.status == 200
        assert "UPSTREAM_OK" in public_body
        # 管理入口 HTTPS + 来源限制 + 证书 SAN 含监听 IP（内部证书签发需短暂等待）
        deadline = time.monotonic() + 5
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                status, body = _get(f"https://127.0.0.1:{mgmt_port}/", insecure=True)
                break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                time.sleep(0.15)
        else:
            pytest.fail(f"management TLS endpoint not ready: {last_error}")
        assert status == 200 and "UPSTREAM_OK" in body
        cert = StaticVisibilityGateway._probe_tls_certificate("127.0.0.1", mgmt_port)
        assert cert["ok"] is True, cert
        assert "127.0.0.1" in cert["sans"]
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        upstream.shutdown()
        upstream.server_close()


# ---- 定时审查补漏：核实失败、回滚与真实入口守卫 -----------------------------


def test_apply_policy_fails_closed_when_gateway_has_no_verify_capability(tmp_path: Path) -> None:
    from local_webpage_access.visibility_service import apply_policy_change, preview_instance_policy

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        cfg = load_config(ws)

        class ApplyOnlyGateway:
            def apply_visibility(self, plan: dict) -> dict:
                return {"ok": True, "applied": True}

        gateway = ApplyOnlyGateway()
        target = InstanceVisibilityPolicy(private=["lan"])
        preview = preview_instance_policy(reg, "demo", target, config=cfg, gateway=gateway)
        with pytest.raises(VisibilityBlockedError, match="核实"):
            apply_policy_change(
                reg,
                "demo",
                target,
                gateway=gateway,
                config=cfg,
                preview_digest=preview["confirmation_digest"],
                operation_id="op-no-verify",
            )
        assert get_instance_state(reg, "demo")["private_scope"] == []
        operations = list_operations(reg, instance_id="demo")
        operation = next(op for op in operations if op["operation_id"] == "op-no-verify")
        assert operation["status"] in {"failed", "rejected", "rolled_back"}
    finally:
        reg.close()


def test_runtime_generic_and_text_configs_fail_closed_for_empty_plan() -> None:
    empty = RoutePlan(workspace_id="ws", routes=())
    ok, _ = runtime_config_matches({"stale": {"listen": ["127.0.0.1:41000"]}}, empty)
    assert ok is False
    ok, _ = runtime_config_matches(f"# {empty.digest_marker()}\n:41000 {{ respond `old` }}", empty)
    assert ok is False
    ok, detail = runtime_config_matches({"apps": {"http": {"servers": {}}}}, empty)
    assert ok is True, detail


def test_real_adapter_builds_target_probes_and_requires_target_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.visibility_gateway_adapter as adapter_mod

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        cfg = load_config(ws)
        adapter = StaticVisibilityGateway(ws, cfg)
        captured: dict[str, Any] = {}

        def fake_apply(static: Any, route_plan: RoutePlan, **kwargs: Any) -> dict:
            probes = list(kwargs.get("target_probes") or [])
            captured["probes"] = probes
            from local_webpage_access.visibility_apply import state_path

            state_path(ws).write_text(
                json.dumps({"status": "verified", "applied_digest": route_plan.digest()}),
                encoding="utf-8",
            )
            return {"ok": True, "targetsVerified": bool(probes)}

        monkeypatch.setattr(adapter_mod, "apply_route_plan", fake_apply)
        result = adapter.apply_visibility(
            {
                "operation_id": "op-probes",
                "instance_id": "demo",
                "route_version": 2,
                "target_policy": {
                    "version": 1,
                    "private": [],
                    "public": {"mode": "loopback", "protocol": "http"},
                },
                "target_binding": {
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 42000,
                },
            }
        )
        assert captured["probes"]
        assert all(probe.get("url") for probe in captured["probes"])
        result["targetsVerified"] = False
        assert adapter.verify_visibility({"operation_id": "op-probes"}, result)["ok"] is False
        result["targetsVerified"] = True
        assert adapter.verify_visibility({"operation_id": "op-probes"}, result)["ok"] is True
    finally:
        reg.close()


def test_rollback_rechecks_runtime_and_marks_unknown_on_mismatch(tmp_path: Path) -> None:
    gw = _FakeStatic(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    previous = _route_plan([_private_entry("app", "alpha")])
    apply_route_plan(
        gw,
        previous,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"digest": previous.digest()},
        listener_verifier=lambda p: True,
    )
    target = _route_plan([_private_entry("app", "beta")])
    with pytest.raises(GatewayApplyError) as exc:
        apply_route_plan(
            gw,
            target,
            validator=lambda p, t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"digest": "stale-runtime"},
            listener_verifier=lambda p: True,
        )
    assert exc.value.stage == "rollback_failed"
    state = read_apply_state(gw.ws)
    assert state is not None
    assert state["status"] == "unknown"
    assert state["block_reuse"] is True


def test_management_change_requires_tls_readiness_before_writing(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    cfg = load_config(ws)
    target = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    digest = preview_management_change(cfg.visibility.management, target, workspace=ws)["confirmationDigest"]

    class Gateway:
        calls = 0

        def apply_management_route(self, *, target_policy=None) -> dict:
            self.calls += 1
            return {"applied": True, "newEntryVerified": True}

    gateway = Gateway()
    with pytest.raises(VisibilityPolicyError, match="HTTPS|TLS|内部 CA"):
        apply_management_change(
            ws, target, preview_digest=digest, confirmed=True, gateway=gateway
        )
    assert load_config(ws).visibility.management.scope == "local"
    assert gateway.calls == 0


def test_remote_manager_guard_requires_ready_route_and_authorized_host(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from local_webpage_access.manager_api import create_app, ensure_token
    from local_webpage_access.visibility_apply import state_path

    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    cfg = load_config(ws)
    cfg.visibility = cfg.visibility.model_copy(
        update={"management": ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])}
    )
    cfg.gatewayTls = "internal"
    cfg.save(ws.config_path)
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, cfg, reg, token=token)
    headers = {
        "X-Forwarded-For": "192.168.1.50",
        "X-Forwarded-Proto": "https",
        "Authorization": f"Bearer {token}",
    }
    try:
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url=f"https://192.168.1.10:{cfg.managerTlsPort}",
        ) as client:
            response = client.get("/api/visibility", headers=headers)
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "management_route_not_ready"

            plan = compile_workspace_plan(
                "ws",
                apps=[],
                management={
                    "scope": "lan",
                    "listenHost": "192.168.1.10",
                    "listenPort": cfg.managerTlsPort,
                    "protocol": "https",
                    "tls": "internal",
                    "hosts": ("192.168.1.10",),
                    "allowed_sources": ("192.168.1.0/24",),
                    "upstreamPort": cfg.managerPort,
                },
            )
            write_route_manifest(ws, plan)
            state_path(ws).write_text(
                json.dumps({"status": "verified", "applied_digest": plan.digest()}),
                encoding="utf-8",
            )
            response = client.get("/api/visibility", headers=headers)
            assert response.status_code == 200, response.text
            response = client.get(
                "/api/visibility",
                headers={**headers, "Host": f"evil.example:{cfg.managerTlsPort}"},
            )
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "host_mismatch"
    finally:
        reg.close()


def test_host_change_withdraw_failure_marks_unknown_and_blocks_reuse(tmp_path: Path) -> None:
    from local_webpage_access.visibility_service import verify_workspace_host
    from local_webpage_access.visibility_store import bind_workspace_host

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42000},
        )
        bind_workspace_host(reg, "host-a")

        class FailingGateway:
            def __init__(self) -> None:
                self.calls = 0

            def sync_workspace_routes(self) -> dict:
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("simulated withdraw failure")
                return {"applied": True}

        gateway = FailingGateway()
        result = verify_workspace_host(
            reg,
            host_identity="host-b",
            workspace=ws,
            config=load_config(ws),
            gateway=gateway,
        )
        assert result["restored"] is True
        assert result["routesWithdrawn"] is False
        state = read_apply_state(ws)
        assert state is not None
        assert state["status"] == "unknown"
        assert state["block_reuse"] is True

        retried = verify_workspace_host(
            reg,
            host_identity="host-b",
            workspace=ws,
            config=load_config(ws),
            gateway=gateway,
        )
        assert gateway.calls == 2
        assert retried["withdrawRetried"] is True
        assert retried["routesWithdrawn"] is True
        assert read_apply_state(ws)["stage"] == "withdraw_retry"  # type: ignore[index]
    finally:
        reg.close()


def test_workspace_restore_replaces_identity_and_discards_public_on_host_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.workspace_migrate import MigrateSnapshot, restore_instances

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(static_gateway="builtin"), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        old = set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], public={"mode": "loopback", "protocol": "http"}),
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42000},
        )
        bind = reg.get_or_create_workspace_id()
        assert bind
        from local_webpage_access.visibility_store import WORKSPACE_HOST_KEY

        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (WORKSPACE_HOST_KEY, "host-a"),
            )
        monkeypatch.setattr(
            "local_webpage_access.visibility_store.current_host_identity", lambda: "host-b"
        )
        started = restore_instances(ws, load_config(ws), reg, MigrateSnapshot())
        assert started == []
        current = get_instance_state(reg, "demo")
        assert current is not None
        assert current["identity"] != old["identity"]
        assert current["public_mode"] is None
        assert current["operation_stage"] == "review_required"
        assert [g["scope"] for g in __import__(
            "local_webpage_access.visibility_store", fromlist=["list_grants"]
        ).list_grants(reg, instance_id="demo")] == ["lan"]
    finally:
        reg.close()


@requires_caddy
def test_runtime_verification_detects_instance_identity_mismatch(tmp_path: Path) -> None:
    binary = caddy_binary()
    assert binary is not None
    plan = _route_plan([_private_entry("app", "alpha")])
    config = tmp_path / "Caddyfile"
    config.write_text(render_plan_config(plan, admin_port=48765), encoding="utf-8")
    adapted = subprocess.run(
        [binary, "adapt", "--config", str(config), "--adapter", "caddyfile"],
        check=True,
        capture_output=True,
        text=True,
    )
    actual = json.loads(adapted.stdout)
    ok, detail = runtime_config_matches(actual, plan)
    assert ok is True, detail
    other = _route_plan(
        [
            _private_entry(
                "app",
                "alpha",
                instance_identity="different-instance-identity",
            )
        ]
    )
    ok, detail = runtime_config_matches(actual, other)
    assert ok is False
    assert "身份" in detail


@requires_caddy
def test_real_default_manager_and_caddy_coexist_without_port_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    binary = isolated_adapter_binary(monkeypatch)
    manager, manager_port = _start_upstream()
    proc: subprocess.Popen[bytes] | None = None
    try:
        root = tmp_path / "ws"
        init_workspace(root, start_manager=False)
        ws = Workspace(root)
        static_port, admin_port = free_loopback_ports(2)
        public = ws.app_public("demo")
        public.mkdir(parents=True, exist_ok=True)
        (public / "index.html").write_text("DEFAULT_STATIC_OK", encoding="utf-8")
        reg = Registry(ws.db_path)
        reg.open()
        try:
            _seed(reg, ws, "demo", host_port=static_port)
            cfg = load_config(ws)
            cfg.managerPort = manager_port
            plan = compile_workspace_routes_from_state(ws, cfg, reg)
        finally:
            reg.close()
        assert plan.by_scope("management") == []
        main = ws.static_gateway / "Caddyfile"
        main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")
        env = dict(
            os.environ,
            HOME=str(tmp_path),
            XDG_DATA_HOME=str(tmp_path / "caddy-data"),
            XDG_CONFIG_HOME=str(tmp_path / "caddy-config"),
        )
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=0.5).read()
                break
            except Exception:  # noqa: BLE001
                if proc.poll() is not None:
                    pytest.fail("default isolated Caddy exited while manager was listening")
                time.sleep(0.1)
        else:
            pytest.fail("default isolated Caddy admin did not start")
        status, body = _get(f"http://127.0.0.1:{manager_port}/")
        assert status == 200 and "UPSTREAM_OK" in body
        status, body = _get(f"http://127.0.0.1:{static_port}/")
        assert status == 200 and "DEFAULT_STATIC_OK" in body
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        manager.shutdown()
        manager.server_close()


@requires_caddy
def test_real_private_root_routes_enforce_allowed_and_denied_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    binary = isolated_adapter_binary(monkeypatch)
    allowed_upstream, allowed_upstream_port = _start_upstream()
    denied_upstream, denied_upstream_port = _start_upstream()
    proc: subprocess.Popen[bytes] | None = None
    try:
        allowed_port, denied_port, admin_port = free_loopback_ports(3)
        plan = compile_route_plan(
            "ws",
            [
                {
                    "entry_id": "private:lan:allowed:entry",
                    "workspace_id": "ws",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": allowed_port,
                    "protocol": "http",
                    "upstream_port": allowed_upstream_port,
                    "instance_id": "allowed",
                    "instance_identity": "id-allowed",
                    "allowed_sources": ("127.0.0.0/8",),
                },
                {
                    "entry_id": "private:lan:denied:entry",
                    "workspace_id": "ws",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": denied_port,
                    "protocol": "http",
                    "upstream_port": denied_upstream_port,
                    "instance_id": "denied",
                    "instance_identity": "id-denied",
                    "allowed_sources": ("10.0.0.0/8",),
                },
            ],
        )
        ws = Workspace(tmp_path / "ws")
        ws.ensure_workspace_dirs()
        main = ws.static_gateway / "Caddyfile"
        main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")
        env = dict(
            os.environ,
            HOME=str(tmp_path),
            XDG_DATA_HOME=str(tmp_path / "caddy-data"),
            XDG_CONFIG_HOME=str(tmp_path / "caddy-config"),
        )
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=0.5).read()
                break
            except Exception:  # noqa: BLE001
                if proc.poll() is not None:
                    pytest.fail("private-route isolated Caddy exited")
                time.sleep(0.1)
        else:
            pytest.fail("private-route isolated Caddy admin did not start")
        status, body = _get(f"http://127.0.0.1:{allowed_port}/")
        assert status == 200 and "UPSTREAM_OK" in body
        status, _ = _get(f"http://127.0.0.1:{denied_port}/")
        assert status == 403
        adapter = StaticVisibilityGateway(ws, Config())
        probes = adapter._target_probes(plan)
        assert sorted(probe["expected_status"] for probe in probes) == [200, 403]
        assert all(adapter._run_target_probe(probe) for probe in probes)
        loaded = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2).read()
        )
        ok, detail = runtime_config_matches(loaded, plan)
        assert ok is True, detail
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        allowed_upstream.shutdown()
        allowed_upstream.server_close()
        denied_upstream.shutdown()
        denied_upstream.server_close()


def test_delete_success_closes_retraction_and_same_name_recreate_is_clean(tmp_path: Path) -> None:
    from local_webpage_access.lifecycle import remove_instance
    from local_webpage_access.visibility_status import instance_visibility_snapshot

    root = tmp_path / "ws"
    init_workspace(root, start_manager=False, static_gateway="builtin")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = _seed(reg, ws, "demo", host_port=21001)
        old = set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42000},
        )
        remove_instance(ws, load_config(ws), reg, "demo")
        operations = [
            op
            for op in list_operations(reg, instance_id="demo")
            if op.get("kind") == "visibility.retract_on_delete"
            and op.get("instance_identity") == old["identity"]
        ]
        assert len(operations) == 1
        assert operations[0]["status"] == "succeeded"
        assert operations[0]["stage"] == "retracted_verified"

        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        new = ensure_instance_identity(reg, "demo", default_private=[])
        assert new["identity"] != old["identity"]
        snapshot = instance_visibility_snapshot(reg, "demo")
        assert snapshot["status"] == "not_published"
        assert snapshot["unfinishedOperations"] == []
        assert snapshot["possiblyPublic"] is False
    finally:
        reg.close()


def test_private_only_delete_has_no_pending_retraction(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False, static_gateway="builtin")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        remove_instance(ws, load_config(ws), reg, "demo")
        assert get_instance_state(reg, "demo")["state"] == "deleted"  # type: ignore[index]
        assert [
            op for op in list_operations(reg, instance_id="demo")
            if op.get("kind") == "visibility.retract_on_delete"
        ] == []
    finally:
        reg.close()


def test_delete_route_failure_stays_pending_and_reports_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False, static_gateway="caddy")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42000,
            },
        )
        from local_webpage_access.errors import GatewayError, LifecycleError
        from local_webpage_access.static_gateway import StaticGateway

        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(
            StaticVisibilityGateway,
            "sync_workspace_routes",
            lambda self: (_ for _ in ()).throw(GatewayError("injected remove sync failure")),
        )
        with pytest.raises(LifecycleError, match="路由撤回未能核实"):
            remove_instance(ws, load_config(ws), reg, "demo")
        pending = [
            op for op in list_operations(reg, instance_id="demo")
            if op.get("kind") == "visibility.retract_on_delete"
        ]
        assert len(pending) == 1 and pending[0]["status"] == "pending"
        state = read_apply_state(ws)
        assert state is not None
        assert state["status"] == "unknown"
        assert state["stage"] == "remove_route_failed"
        assert state["block_reuse"] is True
    finally:
        reg.close()


# ---- merged from test_visibility_bugfixes_w1_w5.py ----

def _seed__visibility_bugfixes_w1_w5(reg: Registry, ws: Workspace, iid: str, *, host_port: int = 21001, private=("lan",)):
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
    ensure_instance_identity(reg, iid, source_identity="src", default_private=list(private))
    return manifest


def _new_ws(tmp_path: Path, name: str = "ws") -> tuple[Workspace, Registry]:
    root = tmp_path / name
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


# ---- W01 --------------------------------------------------------------------


def test_w01_legacy_registry_open_caps_schema8_no_wal_and_init_force_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.config import example_config_text
    from local_webpage_access.visibility_migration import preview_migration

    ws = Workspace(tmp_path / "legacy")
    ws.ensure_workspace_dirs()
    original = example_config_text() + "\n# legacy marker\n"
    ws.config_path.write_text(original, encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert get_schema_version(reg.conn) == 8
        tables = {
            row[0]
            for row in reg.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "instances" in tables
        assert "visibility_identities" not in tables
        assert str(reg.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal"
    finally:
        reg.close()
    assert not ws.db_path.with_name(ws.db_path.name + "-wal").exists()
    preview = preview_migration(ws)
    assert preview["canPreview"] is True
    assert preview["schemaVersion"] == 8
    assert preview["classification"] == "legacy"
    # init --force 不得覆盖旧工作区配置或直接标记新模型
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager", lambda *a, **k: None
    )
    with pytest.raises(ValueError, match="禁止使用 init --force"):
        init_workspace(ws.root, force=True, start_manager=False)
    assert ws.config_path.read_text(encoding="utf-8") == original


def test_w01_missing_or_corrupt_config_never_auto_upgrades_existing_workspace(
    tmp_path: Path,
) -> None:
    from local_webpage_access.config import example_config_text

    ws = Workspace(tmp_path / "legacy-missing")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    reg.close()
    ws.config_path.unlink()

    reopened = Registry(ws.db_path)
    reopened.open()
    try:
        assert get_schema_version(reopened.conn) == 8
        assert str(reopened.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal"
    finally:
        reopened.close()
    with pytest.raises(ValueError, match="禁止使用 init"):
        init_workspace(ws.root, start_manager=False)
    assert not ws.config_path.exists()

    ws.config_path.write_text("visibility: [broken\n", encoding="utf-8")
    corrupted = Registry(ws.db_path)
    corrupted.open()
    try:
        assert get_schema_version(corrupted.conn) == 8
    finally:
        corrupted.close()

    # 没有工作区目录证据的独立 SQLite 文件仍可用于独立 schema 迁移。
    standalone_path = tmp_path / "standalone.db"
    sqlite3.connect(standalone_path).close()
    standalone = Registry(standalone_path)
    standalone.open()
    try:
        assert get_schema_version(standalone.conn) == CURRENT_SCHEMA_VERSION
    finally:
        standalone.close()


def test_w01_dynamic_admin_port_and_existing_instance_ports_block_preview(tmp_path: Path) -> None:
    ws, reg = _new_ws(tmp_path)
    try:
        _seed__visibility_bugfixes_w1_w5(reg, ws, "demo", host_port=21001)
        cfg = load_config(ws)
        (ws.run / "admin-port").write_text("20444\n", encoding="utf-8")
        gw = StaticVisibilityGateway(ws, cfg)
        target = InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
        )

        def _preview(port: int, existing=()) -> dict[str, Any]:
            from local_webpage_access.visibility_service import preview_instance_policy

            return preview_instance_policy(
                reg,
                "demo",
                target,
                config=cfg,
                gateway=gw,
                existing_instance_ports=existing,
                public_binding={
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": port,
                },
            )

        admin_block = _preview(20444)
        assert admin_block["blocked"] is True
        assert any("网关管理接口" in reason for reason in admin_block["blocked_reasons"])
        backend_block = _preview(21001)
        assert backend_block["blocked"] is True
        assert any("已被实例后端占用" in reason for reason in backend_block["blocked_reasons"])
        explicit_block = _preview(20999, existing=[20999])
        assert explicit_block["blocked"] is True
        assert any("已被实例后端占用" in reason for reason in explicit_block["blocked_reasons"])
    finally:
        reg.close()


def test_w01_flow_yaml_insert_preserves_comma_comment_and_syntax(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "flow")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "{staticGateway: builtin, managerPort: 17800,} # keep trailing comment\n",
        encoding="utf-8",
    )
    save_workspace_visibility(ws, default_workspace_visibility())
    text = ws.config_path.read_text(encoding="utf-8")
    assert "# keep trailing comment" in text
    assert ",," not in text
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    assert data["managerPort"] == 17800
    assert data["visibility"]["version"] == 1
    assert load_config(ws).visibility is not None


def test_w01_store_revoked_history_host_ledger_and_uri_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.visibility_store import classify_workspace

    ws, reg = _new_ws(tmp_path, "store")
    try:
        _seed__visibility_bugfixes_w1_w5(reg, ws, "demo")
        state = ensure_instance_identity(reg, "demo", default_private=["lan"])
        identity = state["identity"]
        update_public_binding(
            reg,
            "demo",
            mode="loopback",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=42001,
            status="active",
        )
        update_public_binding(
            reg,
            "demo",
            mode="loopback",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=42002,
            status="revoked",
        )
        rows = list_grants(reg, instance_id="demo", include_revoked=True)
        public_rows = [row for row in rows if row["scope"] == "public"]
        assert len(public_rows) == 1 and public_rows[0]["status"] == "revoked"
        assert int(public_rows[0]["listen_port"]) == 42001
        assert get_instance_state(reg, "demo")["public_mode"] is None  # type: ignore[index]
        # 再次 revoked 不得改写历史审计行
        update_public_binding(
            reg,
            "demo",
            mode="loopback",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=42003,
            status="revoked",
        )
        still = [row for row in list_grants(reg, instance_id="demo", include_revoked=True) if row["scope"] == "public"]
        assert len(still) == 1 and int(still[0]["listen_port"]) == 42001

        # 同实例同端口 IPv4+IPv6 两条主机账本行都要存在
        reserve_resource(
            reg, port=43000, address_family="ipv4", listen_host="127.0.0.1",
            instance_id="demo", instance_identity=identity, reason="dual v4",
        )
        reserve_resource(
            reg, port=43000, address_family="ipv6", listen_host="::1",
            instance_id="demo", instance_identity=identity, reason="dual v6",
        )
        hpath = Path(os.environ["LWA_HOST_STATE_DIR"]) / "visibility-reservations.sqlite"
        hconn = sqlite3.connect(hpath)
        try:
            host_rows = hconn.execute(
                "SELECT address_family FROM host_visibility_reservations "
                "WHERE port = 43000 AND state = 'reserved' ORDER BY address_family"
            ).fetchall()
        finally:
            hconn.close()
        assert [row[0] for row in host_rows] == ["ipv4", "ipv6"]

        import local_webpage_access.visibility_store as store_mod

        original_host_connect = store_mod._host_connect
        monkeypatch.setattr(
            store_mod,
            "_host_connect",
            lambda: (_ for _ in ()).throw(OSError("injected host ledger failure")),
        )
        with pytest.raises(OSError, match="injected host ledger failure"):
            reserve_resource(
                reg,
                port=43002,
                instance_id="demo",
                instance_identity=identity,
                reason="host ledger unavailable",
            )
        assert 43002 not in reserved_ports(reg, include_host_ledger=False)
        monkeypatch.setattr(store_mod, "_host_connect", original_host_connect)
    finally:
        reg.close()

    # 跨工作区冲突回滚不得删除本工作区历史 released 审计行
    ws_a, reg_a = _new_ws(tmp_path, "ws-a")
    ws_b, reg_b = _new_ws(tmp_path, "ws-b")
    try:
        _seed__visibility_bugfixes_w1_w5(reg_a, ws_a, "a1")
        _seed__visibility_bugfixes_w1_w5(reg_b, ws_b, "b1")
        reserve_resource(
            reg_a, port=43001, instance_id="a1", reason="first", workspace_id=reg_a.get_or_create_workspace_id()
        )
        release_reservation(
            reg_a, port=43001, verified_clear=True, confirmed_by="test", release_reason="done",
            release_evidence={"active_connections": 0, "backend_clear": True, "external_mapping": "confirmed_removed"},
        )
        reserve_resource(
            reg_b, port=43001, instance_id="b1", reason="other ws", workspace_id=reg_b.get_or_create_workspace_id()
        )
        with pytest.raises(VisibilityConflictError):
            reserve_resource(
                reg_a, port=43001, instance_id="a1", reason="conflict", workspace_id=reg_a.get_or_create_workspace_id()
            )
        hist = reg_a._fetchone(
            "SELECT state, release_reason FROM visibility_reservations WHERE port = 43001"
        )
        assert hist is not None and hist["state"] == "released"
        assert hist["release_reason"] == "done"
        # 主机账本中的别名保留对其它工作区可见
        reserve_resource(
            reg_b, port=0, alias="host-alias", instance_id="b1", reason="alias", workspace_id=reg_b.get_or_create_workspace_id()
        )
        assert "host-alias" in reserved_aliases(reg_a)
    finally:
        reg_a.close()
        reg_b.close()

    # 含 #/?/% 的工作区路径必须正确分类（SQLite URI 已转义）
    special_root = tmp_path / "special#1?x%2"
    special_root.mkdir()
    ws_s = Workspace(special_root)
    ws_s.ensure_workspace_dirs()
    ws_s.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg_s = Registry(ws_s.db_path)
    reg_s.open()
    reg_s.close()
    assert classify_workspace(special_root) == "current"


# ---- W02 --------------------------------------------------------------------


def test_w02_operation_lock_reentrant_and_config_field_preserved(tmp_path: Path) -> None:
    from local_webpage_access.visibility_policy import ApplicationDefaultPolicy
    from local_webpage_access.visibility_publish import apply_outlet_change, preview_outlet_change
    from local_webpage_access.visibility_service import operation_locked, visibility_operation_lock

    ws, reg = _new_ws(tmp_path, "lock")
    try:
        state = {"active": 0, "max": 0}

        @operation_locked
        def work(*, workspace: Any) -> None:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            time.sleep(0.08)
            state["active"] -= 1

        threads = [
            threading.Thread(target=work, kwargs={"workspace": ws}) for _ in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert state["max"] == 1
        with visibility_operation_lock(ws):
            with visibility_operation_lock(ws):
                pass

        # 预览后并发修改其它 visibility 字段：锁内重读配置，写入不得丢字段
        cfg = load_config(ws)
        preview = preview_outlet_change(
            ws, reg, True, config=cfg, gateway=StaticVisibilityGateway(ws, cfg)
        )
        changed_default = cfg.visibility.model_copy(
            update={"applicationDefault": ApplicationDefaultPolicy(private=["lan"])}
        )
        save_workspace_visibility(ws, changed_default)
        apply_outlet_change(
            ws,
            reg,
            True,
            preview_digest=preview["confirmationDigest"],
            config=cfg,
            gateway=StaticVisibilityGateway(ws, cfg),
        )
        fresh = load_config(ws).visibility
        assert fresh.outlet.enabled is True
        assert fresh.applicationDefault.private == ["lan"]
        # 显式 CAS 摘要过期拒绝写入
        with pytest.raises(VisibilityConflictError):
            save_workspace_visibility(ws, changed_default, expected_digest="stale-digest")
    finally:
        reg.close()


def test_w02_zip_update_detects_source_change_and_requires_both_confirmations(
    tmp_path: Path,
) -> None:
    from local_webpage_access.errors import ZipImportError
    from local_webpage_access.importer import Importer
    from local_webpage_access.visibility_service import VisibilityServiceCode

    ws, reg = _new_ws(tmp_path, "zip")
    try:
        cfg = load_config(ws)
        importer = Importer(ws, cfg, reg)
        z1 = tmp_path / "site-v1.zip"
        with zipfile.ZipFile(z1, "w") as zf:
            zf.writestr("index.html", "<h1>v1</h1>")
        imported = importer.import_zip(z1, visibility="lan")
        iid = imported.instance_id
        state = ensure_instance_identity(reg, iid)
        from local_webpage_access.visibility_store import source_identity_for

        assert state["source_identity"] == source_identity_for("zip", path=str(z1.resolve()))
        set_instance_policy(
            reg,
            iid,
            InstanceVisibilityPolicy(private=["lan"], public=PublicGrant(mode="loopback")),
            expected_revision=int(state["policy_revision"]),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42010,
            },
        )
        z2 = tmp_path / "site-v2.zip"
        with zipfile.ZipFile(z2, "w") as zf:
            zf.writestr("index.html", "<h1>v2</h1>")
        with pytest.raises(ZipImportError) as exc:
            importer.update_zip(z2, iid, restart=False)
        assert exc.value.code == VisibilityServiceCode.SOURCE_CHANGE_CONFIRM
        with pytest.raises(ZipImportError) as exc2:
            importer.update_zip(z2, iid, restart=False, allow_source_change=True)
        assert exc2.value.code == VisibilityServiceCode.CONTINUE_PUBLIC_CONFIRM
        updated = importer.update_zip(
            z2,
            iid,
            restart=False,
            allow_source_change=True,
            confirm_continue_public=True,
        )
        assert updated.visibility_public is True
        assert get_instance_state(reg, iid)["source_identity"] == source_identity_for(
            "zip", path=str(z2.resolve())
        )
    finally:
        reg.close()


# ---- W03 --------------------------------------------------------------------


def test_w03_gateway_switch_blocks_builtin_with_active_public_grants(tmp_path: Path) -> None:
    from local_webpage_access.errors import LwaError
    from local_webpage_access.gateway_switch import plan_switch

    ws, reg = _new_ws(tmp_path, "gw")
    try:
        _seed__visibility_bugfixes_w1_w5(reg, ws, "demo")
        state = ensure_instance_identity(reg, "demo")
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], public=PublicGrant(mode="loopback")),
            expected_revision=int(state["policy_revision"]),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42020,
            },
        )
        cfg = load_config(ws).model_copy(update={"staticGateway": "caddy"})
        with pytest.raises(LwaError) as exc:
            plan_switch(ws, cfg, reg, "builtin")
        assert exc.value.code == "GATEWAY_PUBLIC_GRANTS_ACTIVE"
    finally:
        reg.close()


# ---- W04 --------------------------------------------------------------------


def test_w04_route_validation_hosts_listeners_and_runtime_bind_identity(tmp_path: Path) -> None:
    base = {
        "workspace_id": "ws",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": 18080,
        "upstream_port": 21001,
        "allowed_sources": ("192.168.1.0/24",),
    }
    for bad_host in ("evil.example\n", "a b", "a{b}", "a/b"):
        with pytest.raises(RouteConflictError):
            compile_route_plan(
                "ws",
                [
                    {
                        **base,
                        "entry_id": "management",
                        "scope": "management",
                        "access_mode": "lan",
                        "hosts": (bad_host,),
                        "allowed_sources": ("192.168.1.0/24",),
                    }
                ],
            )
    # lan 与 tailscale 同实际地址/端口但接入方式不同 → 拒绝（避免 ambiguous site）
    with pytest.raises(RouteConflictError):
        compile_route_plan(
            "ws",
            [
                {**base, "entry_id": "a-lan", "scope": "private", "access_mode": "lan", "aliases": ("a",)},
                {**base, "entry_id": "a-ts", "scope": "private", "access_mode": "tailscale", "aliases": ("a",)},
            ],
        )
    # 带别名的私网入口与公网同地址端口冲突
    with pytest.raises(RouteConflictError):
        compile_route_plan(
            "ws",
            [
                {**base, "entry_id": "priv", "scope": "private", "access_mode": "lan", "aliases": ("a",)},
                {
                    **base,
                    "entry_id": "pub",
                    "scope": "public",
                    "access_mode": "loopback",
                    "instance_id": "demo",
                    "instance_identity": "id-demo",
                    "upstream_port": 21002,
                },
            ],
        )
    # 运行配置绑定 IP 不匹配不得通过
    plan = compile_route_plan(
        "ws",
        [
            {
                **base,
                "entry_id": "priv",
                "scope": "private",
                "access_mode": "lan",
                "aliases": ("a",),
                "allowed_sources": ("192.168.1.0/24",),
            }
        ],
    )
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": {
                        "listen": ["127.0.0.2:18080"],
                        "routes": [
                            {
                                "match": [{"remote_ip": {"ranges": ["192.168.1.0/24"]}}],
                                "handle": [
                                    {"match": [{"path": ["/a/*"]}], "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:21001"}]}]},
                                    {"match": [{"path": ["/a"]}], "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:21001"}]}]},
                                ],
                            }
                        ],
                    }
                }
            }
        }
    }
    ok, detail = runtime_config_matches(actual, plan)
    assert ok is False and "缺少监听" in detail


# ---- W05 --------------------------------------------------------------------


def test_w05_manager_proxy_headers_origin_and_local_scope_fallthrough() -> None:
    from local_webpage_access.visibility_manager import (
        ManagerRequestContext,
        evaluate_manager_request,
    )
    from local_webpage_access.visibility_policy import ManagementPolicy

    local_policy = ManagementPolicy(scope="local")
    for ctx in (
        ManagerRequestContext(client_host="127.0.0.1", real_ip="192.168.1.50"),
        ManagerRequestContext(client_host="127.0.0.1", forwarded_host="192.168.1.10"),
        ManagerRequestContext(client_host="127.0.0.1", forwarded="for=192.168.1.50"),
    ):
        decision = evaluate_manager_request(local_policy, ctx)
        assert decision.allowed is False and decision.local_session is False
    # 同时提供 allowed_hosts 时 local 范围也不能漏进 tailscale 分支
    fallthrough = evaluate_manager_request(
        local_policy,
        ManagerRequestContext(
            client_host="127.0.0.1",
            host_header="100.64.0.8:17800",
            forwarded_for="100.64.0.9",
            token_valid=True,
        ),
        allowed_hosts=["100.64.0.8"],
        tailscale_evidence_verified=True,
    )
    assert fallthrough.allowed is False and fallthrough.code == "scope_denied"

    lan_policy = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    # XFF 必须取最右侧可信网关追加地址，最左跳伪造不得通过
    spoof = evaluate_manager_request(
        lan_policy,
        ManagerRequestContext(
            client_host="127.0.0.1",
            host_header="192.168.1.10:9443",
            forwarded_for="192.168.1.50, 10.0.0.9",
            forwarded_proto="https",
            scheme="https",
            token_valid=True,
        ),
        allowed_hosts=["192.168.1.10"],
    )
    assert spoof.allowed is False and spoof.source_ip == "10.0.0.9"
    # Origin 必须同时匹配 scheme/host/port
    for origin in ("http://192.168.1.10:9443", "https://192.168.1.10:17800", "https://evil:9443"):
        denied = evaluate_manager_request(
            lan_policy,
            ManagerRequestContext(
                client_host="127.0.0.1",
                host_header="192.168.1.10:9443",
                origin=origin,
                scheme="https",
                forwarded_for="192.168.1.50",
                forwarded_proto="https",
                token_valid=True,
            ),
            allowed_hosts=["192.168.1.10"],
        )
        assert denied.allowed is False and denied.code == "origin_mismatch"
    ok = evaluate_manager_request(
        lan_policy,
        ManagerRequestContext(
            client_host="127.0.0.1",
            host_header="192.168.1.10:9443",
            origin="https://192.168.1.10:9443",
            scheme="https",
            forwarded_for="192.168.1.50",
            forwarded_proto="https",
            token_valid=True,
        ),
        allowed_hosts=["192.168.1.10"],
    )
    assert ok.allowed is True
    # allowed_hosts 缺失且带 Origin：fail-closed
    missing = evaluate_manager_request(
        lan_policy,
        ManagerRequestContext(
            client_host="127.0.0.1",
            host_header="192.168.1.10:9443",
            origin="https://192.168.1.10:9443",
            scheme="https",
            forwarded_for="192.168.1.50",
            token_valid=True,
        ),
    )
    assert missing.allowed is False and missing.code == "origin_mismatch"


def test_w05_hot_migration_loads_guard_and_remote_proxy_token_cannot_be_local_agent(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    from local_webpage_access.config import example_config_text
    from local_webpage_access.manager_api import create_app, ensure_token
    from local_webpage_access.visibility_policy import ManagementPolicy

    ws = Workspace(tmp_path / "hot")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        token = ensure_token(ws)
        cfg = load_config(ws)
        assert cfg.visibility is None
        app = create_app(ws, cfg, reg, token=token)
        with TestClient(app, base_url="http://127.0.0.1:17800", client=("127.0.0.1", 45678)) as c:
            # 热迁移前旧模型无守卫
            assert c.get("/api/health", headers={"X-Forwarded-For": "192.168.1.50"}).status_code == 200
            new_policy = default_workspace_visibility().model_copy(
                update={"management": ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])}
            )
            save_workspace_visibility(ws, new_policy)
            # 热迁移后中间件立即生效；管理路由尚未应用核实时拒绝远程访问。
            not_ready = c.get(
                "/api/instances",
                headers={
                    "X-Forwarded-For": "192.168.1.50",
                    "X-Forwarded-Proto": "https",
                    "Host": "192.168.1.10:9443",
                },
            )
            assert not_ready.status_code == 403
            assert not_ready.json()["error"]["code"] == "management_route_not_ready"
            # 写入已核实的远程管理路由清单后，来源/令牌/Agent 本机边界各自生效。
            from local_webpage_access.visibility_apply import state_path
            from local_webpage_access.visibility_routes import compile_workspace_plan, write_route_manifest

            ready_plan = compile_workspace_plan(
                "ws",
                apps=[],
                management={
                    "scope": "lan",
                    "listenHost": "192.168.1.10",
                    "listenPort": cfg.managerTlsPort,
                    "protocol": "https",
                    "tls": "internal",
                    "hosts": ("192.168.1.10",),
                    "allowed_sources": ("192.168.1.0/24",),
                    "upstreamPort": cfg.managerPort,
                },
            )
            write_route_manifest(ws, ready_plan)
            state_path(ws).write_text(
                json.dumps({"status": "verified", "applied_digest": ready_plan.digest()}),
                encoding="utf-8",
            )
            denied = c.get(
                "/api/instances",
                headers={
                    "X-Forwarded-For": "192.168.1.50",
                    "X-Forwarded-Proto": "https",
                    "Host": "192.168.1.10:9443",
                },
            )
            assert denied.status_code == 401
            assert denied.json()["error"]["code"] == "unauthorized"
            outside = c.get(
                "/api/health",
                headers={
                    "X-Forwarded-For": "10.9.9.9",
                    "X-Forwarded-Proto": "https",
                    "Host": "192.168.1.10:9443",
                },
            )
            assert outside.status_code == 403
            assert outside.json()["error"]["code"] == "source_denied"
            # 远程经同机反代携带有效 token 访问 Agent M1：不得升级为本机 owner
            remote = c.get(
                "/api/agent/v1/capabilities",
                headers={
                    "X-Forwarded-For": "192.168.1.50",
                    "X-Forwarded-Proto": "https",
                    "Host": "192.168.1.10:9443",
                    "Authorization": f"Bearer {token}",
                },
            )
            assert remote.status_code == 403
            assert remote.json()["error"]["code"] == "permission_denied"
    finally:
        reg.close()


def test_w05_wsl2_tailscale_path_and_corrupt_key_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import platform_detect, visibility_sources
    from local_webpage_access.visibility_manager import validate_management_certificate

    monkeypatch.setattr(platform_detect, "detect_platform", lambda: platform_detect.PLATFORM_WSL)
    decision = visibility_sources.tailscale_path_evidence(
        {"available": True, "state": "Running", "ipv4": "100.64.0.8"}
    )
    assert decision.allowed is False
    assert decision.code == "tailscale_path_unverified"

    # 生成有效证书后用损坏私钥验证必须 fail-closed
    cert = tmp_path / "leaf.crt"
    key = tmp_path / "leaf.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    ok = validate_management_certificate(cert, key, ["127.0.0.1"])
    assert ok["ok"] is True
    bad_key = tmp_path / "bad.key"
    bad_key.write_text("not a private key\n", encoding="utf-8")
    bad = validate_management_certificate(cert, bad_key, ["127.0.0.1"])
    assert bad["ok"] is False
    assert any("私钥" in reason for reason in bad["reasons"])


# ---- W04 真实隔离 Caddy 端到端：无别名公网 + 撤回后旧端口关闭 -----------------


def _free_port__visibility_bugfixes_w1_w5() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


class _Upstream(BaseHTTPRequestHandler):
    marker = "UPSTREAM_OK"

    def do_GET(self) -> None:  # noqa: N802
        body = f"{self.marker}:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        return


@requires_caddy
def test_w04_real_isolated_caddy_no_alias_public_and_revoke_closes_old_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    binary = isolated_adapter_binary(monkeypatch)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    upstream_port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port, static_port, pub_port = free_loopback_ports(3)
        site = tmp_path / "site"
        site.mkdir()
        (site / "index.html").write_text("STATIC_OK", encoding="utf-8")
        ws = Workspace(tmp_path / "caddy-ws")
        ws.ensure_workspace_dirs()
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        main = ws.static_gateway / "Caddyfile"
        main.parent.mkdir(parents=True, exist_ok=True)
        public_entry = {
            "entry_id": "public:demo",
            "workspace_id": "ws-real",
            "scope": "public",
            "access_mode": "loopback",
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": pub_port,
            "protocol": "http",
            "upstream_port": upstream_port,
            "instance_id": "demo",
            "instance_identity": "id-demo",
        }
        static_entry = {
            "entry_id": "local:demo",
            "workspace_id": "ws-real",
            "scope": "local",
            "access_mode": "local",
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": static_port,
            "protocol": "http",
            "upstream_port": None,
            "instance_id": "demo",
            "instance_identity": "id-demo",
            "serve": "static",
            "root": str(site),
        }
        plan_with_public = compile_route_plan("ws-real", [static_entry, public_entry])
        main.write_text(
            render_plan_config(plan_with_public, admin_port=admin_port), encoding="utf-8"
        )
        env = dict(os.environ)
        env.update(
            {
                "HOME": str(tmp_path),
                "XDG_DATA_HOME": str(tmp_path / "caddy-data"),
                "XDG_CONFIG_HOME": str(tmp_path / "caddy-config"),
            }
        )
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{admin_port}/config/", timeout=0.5
                ).read()
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        else:
            pytest.fail("isolated caddy admin did not start")
        loaded = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2).read()
        )
        assert runtime_config_matches(loaded, plan_with_public)[0] is True
        status, body = _http_get(f"http://127.0.0.1:{pub_port}/anything")
        assert status == 200 and "UPSTREAM_OK" in body

        class RealGateway:
            def __init__(self) -> None:
                self.ws = ws
                self.config = load_config(ws)
                self.main_config_path = lambda: main

            def detect_backend(self) -> str:
                return "caddy"

            def inspect_caddy_owner(self) -> dict[str, Any]:
                return {
                    "owner": "lwa_service_user",
                    "workspace_match": True,
                    "admin_alive": True,
                    "pid": proc.pid,
                }

            def _admin_base_url(self) -> str:
                return f"http://127.0.0.1:{admin_port}"

            def _reload_with_self_heal(self) -> tuple[bool, str]:
                result = subprocess.run(
                    [
                        "caddy", "reload", "--config", str(main),
                        "--adapter", "caddyfile", "--address", f"127.0.0.1:{admin_port}",
                    ],
                    capture_output=True,
                    env=env,
                    timeout=15,
                    check=False,
                )
                return result.returncode == 0, result.stderr.decode("utf-8", "replace")

        revoked_plan = compile_route_plan("ws-real", [static_entry])
        applied = apply_route_plan(
            RealGateway(),
            revoked_plan,
            admin_port=admin_port,
            access_log=ws.logs / "static-access.log",
            runtime_config_loader=lambda: json.loads(
                urllib.request.urlopen(
                    f"http://127.0.0.1:{admin_port}/config/", timeout=2
                ).read()
            ),
        )
        assert applied["ok"] is True and applied["runtimeVerified"] is True
        assert load_route_manifest(ws).digest() == revoked_plan.digest()  # type: ignore[union-attr]
        # 撤回后旧公网端口必须真实关闭（连接失败），本机静态入口仍可用
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", pub_port), timeout=0.5)
        status, body = _http_get(f"http://127.0.0.1:{static_port}/")
        assert status == 200 and "STATIC_OK" in body
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        server.shutdown()
        server.server_close()


def test_workspace_uri_and_pending_operation_identity(tmp_path):
    from local_webpage_access.visibility_policy import VisibilityBlockedError
    from local_webpage_access.visibility_service import preview_instance_policy
    from local_webpage_access.visibility_store import (
        classify_workspace, create_operation, has_unfinished_operations,
    )

    ws, reg = _new_ws(tmp_path, "路径 #1%20")
    try:
        assert classify_workspace(ws.root) == "current"
        with pytest.raises(VisibilityBlockedError, match="不存在") as missing:
            preview_instance_policy(reg, "missing", {"private": []})
        assert getattr(missing.value, "code", None) == "not_found"
        _seed__visibility_bugfixes_w1_w5(reg, ws, "demo")
        old = get_instance_state(reg, "demo")["identity"]
        create_operation(reg, operation_id="stale", kind="change", payload={},
                         instance_id="demo", instance_identity=old)
        assert has_unfinished_operations(reg, instance_id="demo")
        new = ensure_instance_identity(reg, "demo", force_new=True)
        assert old != new["identity"]
        assert not has_unfinished_operations(reg, instance_id="demo")
    finally:
        reg.close()


def test_agent_auth_never_elevates_forwarded_or_denied_session(tmp_path):
    from types import SimpleNamespace

    from starlette.requests import Request
    from local_webpage_access.agent.auth import AgentAuthError, authenticate_local_owner
    from local_webpage_access.manager_api import ensure_token

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    token = ensure_token(ws)
    headers = [(b"host", b"localhost:17800"), (b"authorization", f"Bearer {token}".encode())]
    scope = {"type": "http", "client": ("127.0.0.1", 12345), "headers": headers}
    assert authenticate_local_owner(Request(scope), ws).kind == "local_owner"
    denied = SimpleNamespace(allowed=True, local_agent_allowed=False)
    with pytest.raises(AgentAuthError, match="本机直连"):
        authenticate_local_owner(Request({**scope, "state": {"manager_decision": denied}}), ws)
    for header in (b"forwarded", b"x-forwarded-for", b"x-real-ip", b"x-forwarded-host"):
        with pytest.raises(AgentAuthError, match="反代头"):
            authenticate_local_owner(Request({**scope, "headers": [*headers, (header, b"127.0.0.1")]}), ws)


def test_no_gateway_cannot_attest_and_empty_process_info_blocks_reload(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from local_webpage_access import visibility_apply
    from local_webpage_access.visibility_manager import (
        apply_management_change, preview_management_change,
    )

    ws, reg = _new_ws(tmp_path)
    reg.close()
    gateway = SimpleNamespace(
        ws=ws, detect_backend=lambda: "caddy",
        inspect_caddy_owner=lambda: dict(
            owner="lwa_service_user", workspace_match=True, admin_alive=True, pid=12345,
        ),
    )
    monkeypatch.setattr(visibility_apply, "_pid_cmdline", lambda _: "")
    with pytest.raises(visibility_apply.GatewayIsolationError, match="命令行"):
        visibility_apply.assert_workspace_gateway_owned(gateway)

    config = load_config(ws)
    policy = config.visibility
    current = policy.management.model_copy(update={"scope": "lan", "networks": ["192.168.1.0/24"]})
    save_workspace_visibility(ws, policy.model_copy(update={"management": current}))
    target = {"scope": "local"}
    preview = preview_management_change(current, target, workspace=ws)
    result = apply_management_change(ws, target, preview_digest=preview["confirmationDigest"], confirmed=True)
    assert result["newEntryVerified"] is False
    assert result["oldEntryCleanup"] == "not_checked"


# ---- merged from test_visibility_round3_bugfixes.py ----

def _free_port__visibility_round3_bugfixes() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed__visibility_round3_bugfixes(
    reg: Registry,
    _ws: Workspace,
    iid: str,
    *,
    host_port: int = 21001,
    private: list[str] | None = None,
) -> None:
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
    manifest.save(_ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=list(private or ["lan"]))


class _RecordingGateway:
    """可控制失败/回滚结果/旧监听关闭核实的网关替身。"""

    def __init__(
        self,
        *,
        fail_on: Any = None,
        rollback_result: Any = None,
        listener_closed: bool = True,
    ) -> None:
        self.fail_on = fail_on
        self.rollback_result = rollback_result
        self.listener_closed = listener_closed
        self.calls: list[dict[str, Any]] = []
        self.rolled_back: list[dict[str, Any]] = []

    def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(dict(plan))
        if self.fail_on is not None and self.fail_on(plan):
            raise RuntimeError("injected gateway failure")
        return {"applied": True, "operation_id": plan.get("operation_id")}

    def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    def rollback_visibility(self, plan: dict[str, Any]) -> Any:
        self.rolled_back.append(dict(plan))
        return self.rollback_result

    def verify_retracted_listener(self, binding: dict[str, Any]) -> bool:
        return self.listener_closed


def _enable_outlet(ws: Workspace, reg: Registry, gateway: Any) -> None:
    cfg = load_config(ws)
    preview = preview_outlet_change(ws, reg, True, config=cfg, gateway=gateway)
    apply_outlet_change(
        ws,
        reg,
        True,
        preview_digest=preview["confirmationDigest"],
        config=cfg,
        gateway=gateway,
    )


# ---- W03 --------------------------------------------------------------------


def test_round3_bug04_public_site_is_hostless_but_bind_stays_specific() -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "direct",
                "address_family": "ipv4",
                "listen_host": "192.0.2.10",
                "listen_port": 42000,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            }
        ],
    )
    text = "\n".join(render_public_routes(plan))
    # 外部域名 Host 必须命中站点，因此不能再把监听 IP 写成 Host 匹配器。
    assert "http://:42000 {" in text
    assert "http://192.0.2.10:42000" not in text
    assert "bind 192.0.2.10" in text


def test_round3_bug06_macos_platform_and_dual_stack_tailscale_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import local_webpage_access.platform_detect as pd

    monkeypatch.setattr(pd, "detect_platform", lambda: "macos")
    online = {"available": True, "state": "Running", "ipv4": "100.64.0.8", "ipv6": "fd7a:115c:a1e0::8", "interfaceVerified": True}
    decision = tailscale_path_evidence(online)
    assert decision.allowed is True and decision.code == "ok"
    assert tailscale_path_evidence(online, platform="wsl").allowed is False

    plan = compile_workspace_plan(
        "ws",
        apps=[
            {
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "policy_revision": 1,
                "route_version": 1,
                "host_port": 21001,
                "alias": "demo",
                "private_routes": [
                    {
                        "scope": "tailscale",
                        "listenHost": "100.64.0.8",
                        "listenPort": 8443,
                        "addressFamily": "ipv4",
                        "protocol": "http",
                        "allowed_sources": ("100.64.0.0/10",),
                        "alias": "demo",
                    },
                    {
                        "scope": "tailscale",
                        "listenHost": "fd7a:115c:a1e0::8",
                        "listenPort": 8443,
                        "addressFamily": "ipv6",
                        "protocol": "http",
                        "allowed_sources": ("fd7a:115c:a1e0::/48",),
                        "alias": "demo",
                    },
                ],
            }
        ],
    )
    ids = [route.entry_id for route in plan.by_scope("private")]
    assert len(ids) == 2 and len(set(ids)) == 2


def test_round3_bug07_single_client_cidr_matches_interface_but_keeps_source_restriction(
    tmp_path: Path,
) -> None:
    candidate = {
        "interface": "eth0",
        "address": "192.168.1.10",
        "prefixlen": 24,
        "network": "192.168.1.0/24",
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }
    info = source_interfaces_for_networks(["192.168.1.50/32"], [candidate])
    assert info["hasTrustedPath"] is True
    assert info["matchingInterfaces"]
    disjoint = source_interfaces_for_networks(["10.0.0.5/32"], [candidate])
    assert disjoint["hasTrustedPath"] is False

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round3_bugfixes(reg, ws, "demo", host_port=21001, private=["lan"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22000, end=22020),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="lan", networks=["192.168.1.50/32"]),
                applicationDefault={"private": []},
            ),
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[candidate])
        entry = [r for r in plan.by_scope("private") if r.instance_id == "demo"][0]
        assert entry.listen_host == "192.168.1.10"
        # 来源许可仍严格限制为单个客户端 /32，不能扩成 /24。
        assert entry.allowed_sources == ("192.168.1.50/32",)
    finally:
        reg.close()


# ---- W04 --------------------------------------------------------------------


def test_round3_bug09_outlet_disabled_compiler_suppresses_and_retry_revokes(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round3_bugfixes(reg, ws, "demo", host_port=21001, private=["lan"])
        gateway = _RecordingGateway()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        preview = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42000,
            config=cfg,
            gateway=gateway,
        )
        apply_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42000,
            preview_digest=preview["confirmation_digest"],
            confirmed=True,
            gateway=gateway,
            config=cfg,
        )
        stale_cfg = load_config(ws)
        assert len(compile_workspace_routes_from_state(ws, stale_cfg, reg).by_scope("public")) == 1

        # 停用写盘后故障注入导致逐实例撤回失败：库中仍有活动公网授权。
        off = preview_outlet_change(ws, reg, False, config=stale_cfg, gateway=gateway)
        failing = _RecordingGateway(fail_on=lambda plan: True)
        result = apply_outlet_change(
            ws,
            reg,
            False,
            preview_digest=off["confirmationDigest"],
            confirmed=True,
            config=stale_cfg,
            gateway=failing,
        )
        assert result["enabled"] is False and result["possiblyPublic"] is True
        assert load_config(ws).visibility.outlet.enabled is False
        assert any(
            g["scope"] == "public" and g["status"] == "revoking"
            for g in list_grants(reg, instance_id="demo")
        )
        # 即使拿着旧 config（outlet=true），按磁盘新配置编译也不得再出现 42000。
        stale_plan = compile_workspace_routes_from_state(ws, stale_cfg, reg)
        assert stale_plan.by_scope("public") == []
        assert "42000" not in render_plan_config(stale_plan)

        reopen = preview_outlet_change(ws, reg, True, gateway=gateway)
        assert reopen["blocked"] and reopen["dependencies"]
        with pytest.raises(VisibilityBlockedError):
            apply_outlet_change(ws, reg, True, preview_digest=reopen["confirmationDigest"],
                                confirmed=True, gateway=gateway)
        # B06：先完成人工受保护恢复，再重试停用清理残留授权。
        recovered = apply_mod.read_apply_state_strict(ws) or {}
        recovered.update({"status": "verified", "stage": "verified", "block_reuse": False, "error": None})
        apply_mod._write_state(ws, recovered)
        # 重试停用必须发现并清理残留授权，而不是因 current==target 提前 no-op。
        retry_preview = preview_outlet_change(
            ws, reg, False, config=load_config(ws), gateway=gateway
        )
        assert retry_preview["changed"] is True
        assert retry_preview["needsRevocation"] is True
        assert retry_preview["requiresConfirmation"] is True
        assert [d["instance_id"] for d in retry_preview["dependencies"]] == ["demo"]
        retry = apply_outlet_change(
            ws,
            reg,
            False,
            preview_digest=retry_preview["confirmationDigest"],
            confirmed=True,
            config=load_config(ws),
            gateway=gateway,
        )
        assert retry["revoked"] == ["demo"] and retry["possiblyPublic"] is False
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert not [
            g
            for g in list_grants(reg, instance_id="demo")
            if g["scope"] == "public" and g["status"] in ("pending", "active", "revoking")
        ]
    finally:
        reg.close()


def test_round3_bug10_switch_retracts_first_and_unknown_rollback_keeps_new_reservation(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round3_bugfixes(reg, ws, "demo", host_port=21001, private=["lan"])
        gateway = _RecordingGateway(rollback_result={"ok": True, "verified": True, "rolledBack": True})
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        first = preview_publish(
            ws,
            reg,
            "demo",
            mode="direct",
            listen_host="203.0.113.10",
            listen_port=42000,
            config=cfg,
            gateway=gateway,
        )
        apply_publish(
            ws,
            reg,
            "demo",
            mode="direct",
            listen_host="203.0.113.10",
            listen_port=42000,
            preview_digest=first["confirmation_digest"],
            confirmed=True,
            gateway=gateway,
            config=cfg,
        )

        switch_cfg = load_config(ws)
        preview = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42001,
            config=switch_cfg,
            gateway=gateway,
        )
        assert preview["requires_confirmation"] is True

        class SwitchFaultGateway(_RecordingGateway):
            def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
                self.calls.append(dict(plan))
                if plan.get("phase") == "retract":
                    return {"applied": True, "operation_id": plan.get("operation_id")}
                raise RuntimeError("new target probe failed")

            def rollback_visibility(self, plan: dict[str, Any]) -> Any:
                self.rolled_back.append(dict(plan))
                return None  # 未知回滚结果

        fault = SwitchFaultGateway()
        with pytest.raises(VisibilityBlockedError, match="回滚结果未知|网关应用失败"):
            apply_policy_change(
                reg,
                "demo",
                InstanceVisibilityPolicy(
                    private=["lan"], public={"mode": "loopback", "protocol": "http"}
                ),
                gateway=fault,
                preview_digest=preview["confirmation_digest"],
                confirmed=True,
                public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42001},
                config=switch_cfg,
            )

        # 撤旧先下发：第一次调用必须是 phase=retract 且不含旧公网绑定。
        assert len(fault.calls) >= 2
        retract_plan, main_plan = fault.calls[0], fault.calls[1]
        assert retract_plan.get("phase") == "retract"
        assert retract_plan.get("target_binding") is None
        assert retract_plan["target_policy"]["public"] is None
        assert main_plan.get("phase") != "retract"
        assert main_plan["target_binding"]["listen_port"] == 42001
        # 新目标失败且回滚未知：新端口保留不释放；旧公网已持久化撤回，重编译不复活 42000。
        assert 42000 in reserved_ports(reg)
        assert 42001 in reserved_ports(reg)
        assert get_instance_state(reg, "demo")["public_mode"] is None
        recompiled = compile_workspace_routes_from_state(ws, load_config(ws), reg)
        assert recompiled.by_scope("public") == []
        assert "42000" not in render_plan_config(recompiled)
    finally:
        reg.close()


def test_round3_bug10_verified_rollback_releases_new_reservation(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round3_bugfixes(reg, ws, "demo", host_port=21001, private=["lan"])
        gateway = _RecordingGateway()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        preview = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42005,
            config=cfg,
            gateway=gateway,
        )
        failing = _RecordingGateway(
            fail_on=lambda plan: True,
            rollback_result={"ok": True, "verified": True, "rolledBack": True},
        )
        with pytest.raises(VisibilityBlockedError):
            apply_publish(
                ws,
                reg,
                "demo",
                mode="loopback",
                listen_host="127.0.0.1",
                listen_port=42005,
                preview_digest=preview["confirmation_digest"],
                confirmed=True,
                gateway=failing,
                config=cfg,
            )
        assert 42005 not in reserved_ports(reg)
    finally:
        reg.close()


def test_apply_publish_rechecks_outlet_from_disk_after_preview(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round3_bugfixes(reg, ws, "demo", host_port=21001, private=[])
        gateway = _RecordingGateway()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        preview = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42009,
            config=cfg,
            gateway=gateway,
        )
        disabled = cfg.visibility.model_copy(
            update={"outlet": cfg.visibility.outlet.model_copy(update={"enabled": False})}
        )
        save_workspace_visibility(ws, disabled)
        with pytest.raises(VisibilityBlockedError, match="出口未激活"):
            apply_publish(
                ws,
                reg,
                "demo",
                mode="loopback",
                listen_host="127.0.0.1",
                listen_port=42009,
                preview_digest=preview["confirmation_digest"],
                confirmed=True,
                gateway=gateway,
                config=cfg,
            )
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert gateway.calls == []
    finally:
        reg.close()


class _FakeStatic__visibility_round3_bugfixes:
    def __init__(self, root: Path) -> None:
        self.ws = Workspace(root)
        self.ws.ensure_workspace_dirs()
        self.config = Config(
            staticGateway="caddy",
            portPool=PortPool(start=22000, end=22050),
            visibility=default_workspace_visibility(),
        )
        self.main_config_path = lambda: self.ws.static_gateway / "Caddyfile"
        self._main = self.main_config_path()

    def detect_backend(self) -> str:
        return "caddy"

    def inspect_caddy_owner(self) -> dict[str, Any]:
        return {"owner": "lwa_service_user", "workspace_match": True, "admin_alive": True, "pid": None}


def _digest_from_main(gw: _FakeStatic__visibility_round3_bugfixes) -> dict[str, str]:
    for line in gw._main.read_text(encoding="utf-8").splitlines():
        if line.startswith("# visibility-plan:"):
            return {"digest": line.removeprefix("# visibility-plan:").strip()}
    return {}


def _route_entry(entry_id: str, alias: str, port: int, upstream: int) -> dict[str, Any]:
    return {
        "entry_id": entry_id,
        "workspace_id": "ws",
        "scope": "private",
        "access_mode": "lan",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": port,
        "protocol": "http",
        "upstream_port": upstream,
        "instance_id": entry_id,
        "instance_identity": f"id-{entry_id}",
        "aliases": (alias,),
        "allowed_sources": ("192.168.1.0/24",),
    }


def test_round3_bug10_rollback_probes_use_rollback_plan_not_withdrawn_port(
    tmp_path: Path,
) -> None:
    gw = _FakeStatic__visibility_round3_bugfixes(tmp_path / "ws")
    keep = _route_entry("keep", "keep", 28081, 21001)
    new = _route_entry("new", "new", 28082, 21002)
    previous = compile_route_plan("ws", [keep])
    target = compile_route_plan("ws", [keep, new])
    apply_route_plan(
        gw,
        previous,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: _digest_from_main(gw),
        listener_verifier=lambda p: True,
    )
    calls: list[str] = []

    def probe_runner(probe: dict[str, Any]) -> bool:
        url = str(probe.get("url") or "")
        calls.append(url)
        # 新端口在回滚时已关闭：只允许原目标探测阶段失败，回滚不得再探测它。
        return ":28082/" not in url

    with pytest.raises(GatewayApplyError) as exc:
        apply_route_plan(
            gw,
            target,
            validator=lambda p, t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: _digest_from_main(gw),
            listener_verifier=lambda p: True,
            target_probes=[
                {"url": "http://127.0.0.1:28081/keep/"},
                {"url": "http://127.0.0.1:28082/new/"},
            ],
            probe_runner=probe_runner,
        )
    assert exc.value.stage == "probe" and exc.value.rolled_back is True
    assert sum(":28082/" in url for url in calls) == 1
    assert sum(":28081/" in url for url in calls) >= 2
    state = read_apply_state(gw.ws)
    assert state is not None and state["status"] == "rolled_back"
    assert [r.entry_id for r in RoutePlan.from_dict(state["applied_plan"]).routes] == ["keep"]


def test_round3_bug10_withdrawn_listener_verification_detects_open_socket(tmp_path: Path) -> None:
    empty = RoutePlan(workspace_id="ws", routes=())
    # 全量门禁和 W12 证据子进程可能同时核验撤回，监听端口须由各自的套接字持有。
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        plan = compile_route_plan("ws", [_route_entry("new", "new", port, 21002)])
        server.listen(1)
        open_ports = _withdrawn_listeners_still_open(None, plan, empty, timeout=0.2)
        assert f"127.0.0.1:{port}" in open_ports
    assert _withdrawn_listeners_still_open(None, plan, empty, timeout=0.2) == []


def test_round3_bug10_adapter_rollback_never_claims_unknown_success(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    state_path(ws).write_text(
        json.dumps({"status": "unknown", "stage": "rollback_failed", "block_reuse": True}),
        encoding="utf-8",
    )
    adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
    adapter.ws = ws
    adapter.static = _FakeStatic__visibility_round3_bugfixes(tmp_path / "ws")
    adapter.config = load_config(ws)
    adapter._previous = {"op": None}
    adapter._applied = {}
    adapter._apply_errors = {"op": GatewayApplyError("probe failed", stage="probe", rolled_back=False)}
    with pytest.raises(GatewayApplyError, match="回滚结果未知|无法|缺少"):
        adapter.rollback_visibility({"operation_id": "op"})

    # 无 _applied 且无显式已核实结果也不得返回空操作冒充成功。
    adapter._previous = {"op2": None}
    adapter._applied = {}
    adapter._apply_errors = {}
    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_digest": "old"}),
        encoding="utf-8",
    )
    with pytest.raises(GatewayApplyError):
        adapter.rollback_visibility({"operation_id": "op2"})


@requires_caddy
def test_round3_bug11_runtime_verification_rejects_swapped_alias_upstreams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = caddy_binary()
    assert binary is not None
    plan = compile_route_plan(
        "ws",
        [
            _route_entry("abc", "abc", 28090, 21001),
            {**_route_entry("xyz", "xyz", 28090, 21002)},
        ],
    )
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(render_plan_config(plan, admin_port=2019), encoding="utf-8")
    adapted = subprocess.run(
        [binary, "adapt", "--config", str(caddyfile), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        check=True,
    )
    actual = json.loads(adapted.stdout)
    ok, detail = runtime_config_matches(actual, plan)
    assert ok is True, detail

    swapped = copy.deepcopy(actual)
    holders: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("handler") == "reverse_proxy":
                holders.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(swapped["apps"]["http"]["servers"])
    assert len(holders) == 2
    first = holders[0]["upstreams"][0]["dial"]
    second = holders[1]["upstreams"][0]["dial"]
    assert {first, second} == {"127.0.0.1:21001", "127.0.0.1:21002"}
    holders[0]["upstreams"][0]["dial"] = second
    holders[1]["upstreams"][0]["dial"] = first
    ok, detail = runtime_config_matches(swapped, plan)
    assert ok is False and "上游不匹配" in detail


# ---- W05 --------------------------------------------------------------------


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b'{"ok": true}' if self.path == "/api/health" else b"UPSTREAM_OK"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def _start_http(handler: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


@pytest.fixture()
def isolated_management_caddy(tmp_path, monkeypatch):
    if caddy_binary() is None:
        pytest.skip("需要 caddy 可执行文件（PATH 或 LWA_TEST_CADDY）做真实隔离网关")
    binary = isolated_adapter_binary(monkeypatch)
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    mgmt_port, upstream_port, admin_port = free_loopback_ports(3)
    route_plan = compile_route_plan(
        "ws-real",
        [
            {
                "entry_id": "management",
                "workspace_id": "ws-real",
                "scope": "management",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": mgmt_port,
                "protocol": "https",
                "tls": "internal",
                "upstream_port": upstream_port,
                "allowed_sources": ("192.168.1.50/32",),
                "hosts": ("127.0.0.1",),
                "tls_names": ("127.0.0.1",),
            }
        ],
    )
    mgmt_port = int(route_plan.routes[0].listen_port)
    ws.run.mkdir(parents=True, exist_ok=True)
    (ws.run / "admin-port").write_text(f"{admin_port}\n", encoding="utf-8")
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(
        render_plan_config(
            route_plan,
            admin_port=admin_port,
            global_options=["auto_https disable_redirects", "skip_install_trust"],
        ),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(tmp_path),
            "XDG_DATA_HOME": str(ws.run / "caddy-data"),
            "XDG_CONFIG_HOME": str(ws.run / "caddy-config"),
        }
    )
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
                pytest.fail(f"isolated caddy exited early: {err[-800:]}")
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=0.5).read()
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        else:
            pytest.fail("isolated caddy admin did not start")
        # 触发内部证书签发并等待根证书落在工作区路径下供 HTTPS 探测信任。
        from local_webpage_access.static_gateway import caddy_root_cert_path

        root_cert = caddy_root_cert_path(ws)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not root_cert.is_file():
            try:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                with socket.create_connection(("127.0.0.1", mgmt_port), timeout=0.5) as raw:
                    with ctx.wrap_socket(raw, server_hostname="127.0.0.1"):
                        pass
            except OSError:
                pass
            time.sleep(0.05)
        assert root_cert.is_file()

        class AdapterStatic(_FakeStatic__visibility_round3_bugfixes):
            def __init__(self) -> None:
                super().__init__(tmp_path / "ws")
                self._main = main
                self.main_config_path = lambda: main

            def _admin_base_url(self) -> str:
                return f"http://127.0.0.1:{admin_port}"

            def inspect_caddy_owner(self) -> dict[str, Any]:
                return {
                    "owner": "lwa_service_user",
                    "workspace_match": True,
                    "admin_alive": True,
                    "pid": proc.pid,
                }

            def _reload_with_self_heal(self) -> tuple[bool, str]:
                result = subprocess.run(
                    [
                        "caddy",
                        "reload",
                        "--config",
                        str(main),
                        "--adapter",
                        "caddyfile",
                        "--address",
                        f"127.0.0.1:{admin_port}",
                    ],
                    capture_output=True,
                    env=env,
                    timeout=15,
                    check=False,
                )
                return result.returncode == 0, result.stderr.decode("utf-8", "replace")

        static = AdapterStatic()
        static.config.gatewayTls = "internal"
        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        adapter.ws = ws
        adapter.config = load_config(ws)
        adapter.static = static
        adapter._previous = {}
        adapter._applied = {}
        adapter._apply_errors = {}
        import local_webpage_access.visibility_gateway_adapter as adapter_mod

        monkeypatch.setattr(adapter_mod, "compile_workspace_routes_from_state",
                            lambda *args, **kwargs: route_plan)
        yield adapter, route_plan
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_round3_bug13_management_probe_fails_when_backend_returns_502(isolated_management_caddy):
    adapter, route_plan = isolated_management_caddy
    probes = adapter._target_probes(route_plan)
    assert any("/api/health" in p["url"] and p.get("expect_json_ok") for p in probes)
    assert adapter._run_target_probe(probes[0]) is False
    with pytest.raises(GatewayApplyError) as exc:
        adapter._apply_with_probes(route_plan)
    assert exc.value.stage == "probe", (exc.value.stage, exc.value.detail, exc.value.diagnostics)
    assert (exc.value.diagnostics or {}).get("probesRun") == 1
    result = adapter.apply_management_route()
    assert result["newEntryVerified"] is False
    assert result["newEntryVerification"] == "failed"
    assert result["applied"] is False


@pytest.mark.parametrize("entry", ["api", "cli"])
def test_first_management_apply_through_real_api_and_caddy(isolated_management_caddy, monkeypatch, entry):
    """实际管理后端必须能在同一次 API 提交中完成 HTTPS 回源探活。"""
    import uvicorn
    import httpx

    from local_webpage_access import manager_visibility_routes
    from local_webpage_access.manager_api import create_app, ensure_token

    adapter, plan = isolated_management_caddy
    ws = adapter.ws
    route = plan.routes[0]
    cfg = load_config(ws)
    cfg.managerPort, cfg.managerTlsPort = route.upstream_port, route.listen_port
    cfg.staticGateway = "caddy"
    cfg.gatewayTls = "internal"
    cfg.save(ws.config_path)
    monkeypatch.setattr(manager_visibility_routes, "_api_gateway", lambda *args: adapter)
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, cfg, reg, token=token)
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=cfg.managerPort, log_level="error", lifespan="off",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 8
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        base = f"http://127.0.0.1:{cfg.managerPort}"
        with httpx.Client(base_url=base, timeout=18, trust_env=False,
                          headers={"Origin": base, "Authorization": f"Bearer {token}"}) as client:
            if entry == "cli":
                from typer.testing import CliRunner
                from local_webpage_access.cli import app as cli
                from local_webpage_access.cli import manager as manager_cli

                monkeypatch.setattr(manager_cli, "_management_gateway", lambda *args: adapter)
                args = ["--workspace", str(ws.root), "manager", "visibility", "set",
                        "lan", "--network", "192.168.1.50/32", "--json"]
                runner = CliRunner()
                preview = runner.invoke(cli, [*args, "--preview"])
                assert preview.exit_code == 0, preview.output
                digest = json.loads(preview.stdout)["preview"]["confirmationDigest"]
                result = runner.invoke(cli, [*args, "--preview-digest", digest, "--confirm"])
                assert result.exit_code == 0, result.output
                assert json.loads(result.stdout)["newEntryVerified"] is True
            else:
                body = {"target": {"scope": "lan", "networks": ["192.168.1.50/32"]}}
                url = "/api/visibility/management"
                preview = client.post(url + "/preview", json=body)
                assert preview.status_code == 200, preview.text
                digest = preview.json()["preview"]["confirmationDigest"]
                result = client.post(url + "/apply", json={
                    **body, "previewDigest": digest, "confirmed": True,
                })
                assert result.status_code == 200, result.text
                assert result.json()["newEntryVerified"] is True
            assert client.get("/api/health").json()["ok"] is True
            from local_webpage_access.static_gateway import caddy_root_cert_path

            tls = ssl.create_default_context(cafile=str(caddy_root_cert_path(ws)))
            with httpx.Client(base_url=f"https://127.0.0.1:{cfg.managerTlsPort}",
                              verify=tls, trust_env=False) as remote:
                forged = {"Authorization": "LwaProbe " + "0" * 64}
                assert remote.get("/api/health").status_code == 403
                assert remote.get("/api/health", headers=forged).status_code == 403
                assert remote.get("/api/visibility", headers=forged).status_code == 403
            assert not list(ws.run.glob("management-probe-*"))
    finally:
        server.should_exit = True
        thread.join(timeout=8)
        reg.close()


def test_round3_bug14_local_loopback_recovery_bypasses_remote_host_and_route(
    tmp_path: Path,
) -> None:
    policy = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    ctx = ManagerRequestContext(client_host="127.0.0.1", host_header="127.0.0.1:17800")
    decision = evaluate_manager_request(
        policy,
        ctx,
        allowed_hosts=["192.168.1.10"],
        manage_route_ready=False,
    )
    assert decision.allowed is True and decision.local_session is True

    # 真实中间件：远程管理启用且 manifest 不含 localhost 时，本机回环恢复仍可用。
    from fastapi.testclient import TestClient

    from local_webpage_access.manager_api import create_app, ensure_token

    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    _enable_management_tls(ws)
    cfg = load_config(ws)
    save_workspace_visibility(
        ws,
        cfg.visibility.model_copy(
            update={"management": ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])}
        ),
    )
    cfg = load_config(ws)
    plan = compile_workspace_plan(
        "ws",
        apps=[],
        management={
            "scope": "lan",
            "listenHost": "192.168.1.10",
            "listenPort": cfg.managerTlsPort,
            "protocol": "https",
            "tls": "internal",
            "hosts": ("192.168.1.10",),
            "allowed_sources": ("192.168.1.0/24",),
            "upstreamPort": cfg.managerPort,
        },
    )
    write_route_manifest(ws, plan)
    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_digest": plan.digest()}),
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, cfg, reg, token=token)
    try:
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url="http://127.0.0.1:17800",
        ) as client:
            assert client.get("/api/health").status_code == 200
            assert client.get("/").status_code == 200
            agent_url = "/api/agent/v1/capabilities"
            assert client.get(agent_url).status_code == 401
            local_agent = client.get(agent_url, headers={"Authorization": f"Bearer {token}"})
            assert local_agent.status_code == 200, local_agent.text
            remote_agent = client.get(
                agent_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Forwarded-For": "192.168.1.50",
                    "X-Forwarded-Proto": "https",
                },
            )
            assert remote_agent.status_code == 403
    finally:
        reg.close()


def _enable_management_tls(ws: Workspace) -> None:
    import re

    text = ws.config_path.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^gatewayTls:\s*\S+", "gatewayTls: internal", text, count=1)
    text = re.sub(r"(?m)^staticGateway:\s*\S+", "staticGateway: caddy", text, count=1)
    ws.config_path.write_text(text, encoding="utf-8")
    from local_webpage_access.static_gateway import caddy_root_cert_path

    root = caddy_root_cert_path(ws)
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_text("test CA presence marker", encoding="utf-8")


def test_round3_bug14_session_loss_preview_includes_current_entry_host(tmp_path: Path) -> None:
    current = ManagementPolicy(scope="lan", networks=["192.168.1.0/24", "192.168.2.0/24"])
    target = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    losing = preview_management_change(
        current,
        target,
        session_source="192.168.1.50",
        session_kind="lan",
        entry_host="192.168.2.10:9443",
    )
    assert losing["losesSessionAccess"] is True
    assert losing["requiresConfirmation"] is True
    kept = preview_management_change(
        current,
        target,
        session_source="192.168.1.50",
        session_kind="lan",
        entry_host="192.168.1.10",
    )
    assert kept["losesSessionAccess"] is False
    assert kept["confirmationDigest"] != losing["confirmationDigest"]

    # API 路径：服务端从 Host 核实入口地址并纳入摘要。
    from fastapi.testclient import TestClient

    from local_webpage_access.manager_api import create_app, ensure_token

    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    _enable_management_tls(ws)
    cfg = load_config(ws)
    save_workspace_visibility(
        ws,
        cfg.visibility.model_copy(
            update={
                "management": ManagementPolicy(
                    scope="lan", networks=["192.168.1.0/24", "192.168.2.0/24"]
                )
            }
        ),
    )
    cfg = load_config(ws)
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "management",
                "workspace_id": "ws",
                "scope": "management",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": cfg.managerTlsPort,
                "protocol": "https",
                "tls": "internal",
                "hosts": ("192.168.1.10", "192.168.2.10"),
                "tls_names": ("192.168.1.10", "192.168.2.10"),
                "allowed_sources": (
                    "192.168.1.0/24",
                    "192.168.2.0/24",
                ),
                "upstream_port": cfg.managerPort,
            }
        ],
    )
    write_route_manifest(ws, plan)
    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_digest": plan.digest()}),
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, cfg, reg, token=token)
    headers = {
        "X-Forwarded-For": "192.168.1.50",
        "X-Forwarded-Proto": "https",
        "Authorization": f"Bearer {token}",
    }
    try:
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url=f"https://192.168.2.10:{cfg.managerTlsPort}",
        ) as client:
            res = client.post(
                "/api/visibility/management/preview",
                headers=headers,
                json={"target": {"scope": "lan", "networks": ["192.168.1.0/24"]}},
            )
            assert res.status_code == 200, res.text
            preview = res.json()["preview"]
            assert preview["entryHost"] == "192.168.2.10"
            assert preview["losesSessionAccess"] is True
            assert preview["requiresConfirmation"] is True
    finally:
        reg.close()


def test_management_health_requires_explicit_success(tmp_path: Path) -> None:
    responses = [
        (b"<html>maintenance</html>", False), (b"", False), (b"{}", False),
        (b'{"ok":null}', False), (b'{"ok":"false"}', False), (b'{"ok":1}', False),
        (b'{"ok":false}', False), (b'{"ok":true}' + b' ' * 4096 + b'junk', False),
        (b'{"ok":true,"more":"' + b'x' * 5000 + b'"}', True),
        (b'{"ok":true}', True),
    ]

    class Handler(_HealthHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/9")
                self.end_headers()
                return
            body = responses[int(self.path[1:])][0]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    adapter = StaticVisibilityGateway(ws, Config())
    server, port = _start_http(Handler)
    try:
        def probe(path):
            return adapter._run_target_probe(
                {"url": f"http://127.0.0.1:{port}/{path}", "expect_json_ok": True}
            )
        assert [probe(i) for i in range(len(responses))] == [ok for _, ok in responses]
        assert not probe("redirect")
    finally:
        server.shutdown()
        server.server_close()


def test_unknown_socket_status_does_not_prove_withdrawal(monkeypatch) -> None:
    def unreachable(*args, **kwargs):
        raise TimeoutError()

    monkeypatch.setattr(socket, "create_connection", unreachable)
    assert not StaticVisibilityGateway._listener_closed("127.0.0.1", 41999)
    plan = compile_route_plan("ws", [_route_entry("abc", "abc", 28090, 21001)])
    assert _withdrawn_listeners_still_open(None, plan, compile_route_plan("ws", []))


def test_management_probe_ticket_is_single_use_and_bound_to_entry(tmp_path):
    from dataclasses import replace
    from local_webpage_access.visibility_manager import management_probe, consume_management_probe

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    host = "192.168.1.10:9443"
    ctx = ManagerRequestContext(
        client_host="127.0.0.1", host_header=host, method="GET", path="/api/health",
        forwarded_for="192.168.1.10", forwarded_proto="https",
    )
    with management_probe(ws, host) as auth:
        for bad in (replace(ctx, method="POST"), replace(ctx, path="/api/visibility"),
                    replace(ctx, host_header="192.168.1.20:9443"), replace(ctx, forwarded_proto="http"),
                    replace(ctx, forwarded_for="192.168.1.51")):
            assert not consume_management_probe(ws, bad, auth, 9443)
        assert consume_management_probe(ws, ctx, auth, 9443)
        assert not consume_management_probe(ws, ctx, auth, 9443)


def test_rollback_excludes_broader_sources_and_never_creates_management_on_first_failure():
    from local_webpage_access.visibility_apply import rollback_intersection, _probes_for_plan

    initial = _route_entry("app", "demo", 28090, 21001)
    old = compile_route_plan("ws", [{**initial, "allowed_sources": ("192.168.1.0/24",)}])
    narrow = compile_route_plan("ws", [{**initial, "allowed_sources": ("192.168.1.50/32",)}])
    assert not rollback_intersection(old, narrow, "ws").routes
    assert not _probes_for_plan(old, [{"url": "http://127.0.0.2:28090/demo/"}])
    manager = compile_route_plan("ws", [{
        "entry_id": "manager", "workspace_id": "ws", "scope": "management",
        "access_mode": "lan", "address_family": "ipv4", "listen_host": "192.168.1.10",
        "listen_port": 9443, "protocol": "https", "tls": "internal",
        "allowed_sources": ("192.168.1.0/24",), "upstream_port": 17800,
    }])
    assert not rollback_intersection(None, manager, "ws").routes


# ---- merged from test_visibility_round4_bugfixes.py ----

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"

def _free_port__visibility_round4_bugfixes() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _route(
    entry_id: str,
    alias: str,
    port: int,
    upstream: int,
    **overrides: Any,
) -> dict[str, Any]:
    return {
        "entry_id": entry_id,
        "workspace_id": "ws",
        "scope": "private",
        "access_mode": "lan",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": port,
        "protocol": "http",
        "upstream_port": upstream,
        "instance_id": entry_id,
        "instance_identity": f"id-{entry_id}",
        "aliases": (alias,),
        "allowed_sources": ("192.168.1.0/24",),
        **overrides,
    }


class _FakeStatic__visibility_round4_bugfixes:
    def __init__(self, root: Path) -> None:
        self.ws = Workspace(root)
        self.ws.ensure_workspace_dirs()
        self.config = Config(
            staticGateway="caddy",
            portPool=PortPool(start=22000, end=22050),
            visibility=default_workspace_visibility(),
        )
        self.main_config_path = lambda: self.ws.static_gateway / "Caddyfile"

    def detect_backend(self) -> str:
        return "caddy"

    def inspect_caddy_owner(self) -> dict[str, Any]:
        return {
            "owner": "lwa_service_user",
            "workspace_match": True,
            "admin_alive": True,
            "pid": None,
        }


# ---- 1. rollback_visibility：新增路由后必须撤销新增而不是 rollback_unknown ---


def test_adapter_rollback_after_added_route_applies_intersection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.visibility_gateway_adapter as adapter_mod

    gw = _FakeStatic__visibility_round4_bugfixes(tmp_path / "ws")
    previous = compile_route_plan("ws", [_route("keep", "keep", 28100, 21001)])
    applied_new = compile_route_plan(
        "ws",
        [
            _route("keep", "keep", 28100, 21001),
            _route("added", "added", 28101, 21002),
        ],
    )
    state_path(gw.ws).write_text(
        json.dumps(
            {
                "status": "verified",
                "applied_digest": applied_new.digest(),
                "block_reuse": False,
            }
        ),
        encoding="utf-8",
    )
    rolled: list[Any] = []
    monkeypatch.setattr(
        adapter_mod,
        "apply_route_plan",
        lambda static, plan, **kw: rolled.append(plan)
        or {"ok": True, "status": "verified"},
    )
    adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
    adapter.ws = gw.ws
    adapter.static = gw
    adapter.config = gw.config
    adapter._previous = {"op": previous}
    adapter._applied = {"op": applied_new}
    adapter._apply_errors = {}
    monkeypatch.setattr(adapter, "_compile_latest_workspace", lambda **_kw: applied_new)
    result = adapter.rollback_visibility({"operation_id": "op"})
    assert result["ok"] is True and result["verified"] is True
    assert len(rolled) == 1
    assert rolled[0].digest() == previous.digest()
    assert [route.entry_id for route in rolled[0].routes] == ["keep"]

    # 已核实等于当前 applied 的相同清单才允许无操作成功
    state_path(gw.ws).write_text(
        json.dumps(
            {
                "status": "verified",
                "applied_digest": applied_new.digest(),
                "block_reuse": False,
            }
        ),
        encoding="utf-8",
    )
    adapter._previous = {"op": applied_new}
    adapter._applied = {"op": applied_new}
    adapter._apply_errors = {}
    rolled.clear()
    same_plan = adapter.rollback_visibility({"operation_id": "op"})
    assert same_plan["ok"] is True and same_plan["verified"] is True
    assert rolled == []


def test_rollback_probes_retain_management_health_probe() -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "manager",
                "workspace_id": "ws",
                "scope": "management",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 9443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("127.0.0.1",),
                "allowed_sources": ("127.0.0.0/8",),
                "upstream_port": 17800,
            }
        ],
    )
    probe = {
        "url": "https://127.0.0.1:9443/api/health",
        "expect_json_ok": True,
        "scope": "management",
    }
    assert _probes_for_plan(plan, [probe]) == [probe]
    assert _probes_for_plan(plan, [{"url": "https://127.0.0.1:9443/other"}]) == []


# ---- 2. 路由渲染：local 无 Host、管理未授权 Host 403、私网 HTTPS 证书 subjects -


@requires_caddy
def test_round4_rendered_routes_adapt_for_local_management_and_private_https(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = caddy_binary()
    assert binary is not None

    def _adapt(entries: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        plan = compile_route_plan("ws", entries)
        text = render_plan_config(plan)
        caddyfile = tmp_path / f"Caddyfile-{len(text)}"
        caddyfile.write_text(text, encoding="utf-8")
        adapted = subprocess.run(
            [binary, "adapt", "--config", str(caddyfile), "--adapter", "caddyfile"],
            capture_output=True,
            text=True,
            check=True,
        )
        actual = json.loads(adapted.stdout)
        ok, detail = runtime_config_matches(actual, plan)
        assert ok is True, detail
        return text, actual

    root = tmp_path / "site"
    root.mkdir()
    local_text, local_actual = _adapt(
        [
            {
                "entry_id": "local:demo",
                "workspace_id": "ws",
                "scope": "local",
                "access_mode": "local",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 21001,
                "protocol": "http",
                "instance_id": "demo",
                "instance_identity": "id",
                "serve": "static",
                "root": str(root),
            }
        ]
    )
    assert "http://:21001" in local_text
    assert "http://127.0.0.1:21001" not in local_text
    assert "bind 127.0.0.1" in local_text
    local_server = next(iter(local_actual["apps"]["http"]["servers"].values()))
    assert all("host" not in match for route in local_server["routes"] for match in route.get("match", []))

    private_text, private_actual = _adapt(
        [
            _route(
                "private:lan:demo:ipv4:192.168.1.10:9443:demo",
                "demo",
                9443,
                21001,
                scope="private",
                access_mode="lan",
                listen_host="192.168.1.10",
                address_family="ipv4",
                protocol="https",
                tls="internal",
                tls_names=("192.168.1.10",),
                allowed_sources=("192.168.1.0/24",),
            )
        ]
    )
    assert "https://:9443" in private_text
    policies = private_actual["apps"]["tls"]["automation"]["policies"]
    assert any("192.168.1.10" in (policy.get("subjects") or []) for policy in policies)
    assert not any(policy.get("on_demand") for policy in policies)
    private_server = next(iter(private_actual["apps"]["http"]["servers"].values()))
    assert private_server["listen"] == ["192.168.1.10:9443"]
    assert all("host" not in match for route in private_server["routes"] for match in route.get("match", []))

    management_entries = [
        {
            "entry_id": "manager",
            "workspace_id": "ws",
            "scope": "management",
            "access_mode": "lan",
            "address_family": "ipv4",
            "listen_host": "192.168.1.10",
            "listen_port": 9443,
            "protocol": "https",
            "tls": "internal",
            "hosts": ("192.168.1.10",),
            "tls_names": ("192.168.1.10",),
            "allowed_sources": ("192.168.1.0/24",),
            "upstream_port": 17800,
        }
    ]
    management_text, management_actual = _adapt(management_entries)
    assert "https://:9443" in management_text
    management_server = next(iter(management_actual["apps"]["http"]["servers"].values()))
    management_routes = json.dumps(management_server["routes"])
    assert '"host": ["192.168.1.10"]' in management_routes
    assert '"status_code": 403' in management_routes
    management_policies = management_actual["apps"]["tls"]["automation"]["policies"]
    assert any("192.168.1.10" in (policy.get("subjects") or []) for policy in management_policies)


@requires_caddy
def test_round4_real_isolated_caddy_rendering_behaviors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    binary = isolated_adapter_binary(monkeypatch)
    upstream, upstream_port = _start_upstream__visibility_round4_bugfixes()
    proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port, local_port, private_port, management_port = free_loopback_ports(4)
        root = tmp_path / "site"
        root.mkdir()
        (root / "index.html").write_text("STATIC_FILE_OK", encoding="utf-8")
        plan = compile_route_plan(
            "ws-real",
            [
                {
                    "entry_id": "local:demo",
                    "workspace_id": "ws-real",
                    "scope": "local",
                    "access_mode": "local",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": local_port,
                    "protocol": "http",
                    "instance_id": "demo",
                    "instance_identity": "id",
                    "serve": "static",
                    "root": str(root),
                },
                {
                    "entry_id": "private:demo",
                    "workspace_id": "ws-real",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": private_port,
                    "protocol": "https",
                    "tls": "internal",
                    "tls_names": ("127.0.0.1",),
                    "upstream_port": upstream_port,
                    "instance_id": "demo",
                    "instance_identity": "id",
                    "aliases": ("demo",),
                    "allowed_sources": ("127.0.0.0/8",),
                },
                {
                    "entry_id": "manager",
                    "workspace_id": "ws-real",
                    "scope": "management",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": management_port,
                    "protocol": "https",
                    "tls": "internal",
                    "tls_names": ("127.0.0.1",),
                    "hosts": ("127.0.0.1",),
                    "allowed_sources": ("127.0.0.0/8",),
                    "upstream_port": upstream_port,
                },
            ],
        )
        main = tmp_path / "Caddyfile"
        main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")
        env = dict(os.environ)
        env.update(
            {
                "HOME": str(tmp_path),
                "XDG_DATA_HOME": str(tmp_path / "caddy-data"),
                "XDG_CONFIG_HOME": str(tmp_path / "caddy-config"),
            }
        )
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
                pytest.fail(f"isolated caddy exited early: {err[-800:]}")
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{admin_port}/config/", timeout=0.5
                ).read()
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        else:
            pytest.fail("isolated caddy admin did not start")

        # local 静态站点：localhost Host 必须命中并返回站点内容。
        request = urllib.request.Request(
            f"http://127.0.0.1:{local_port}/", headers={"Host": "localhost"}
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            assert response.status == 200
            assert "STATIC_FILE_OK" in response.read().decode("utf-8", "replace")

        # private HTTPS：真实 TLS 握手 + 证书签发成功，别名路由可达。
        deadline = time.monotonic() + 8
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                status, body = _get__visibility_round4_bugfixes(
                    f"https://127.0.0.1:{private_port}/demo/", insecure=True
                )
                break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                time.sleep(0.15)
        else:
            pytest.fail(f"private HTTPS endpoint not ready: {last_error}")
        assert status == 200 and "UPSTREAM_OK" in body

        # management：合法 Host 可达，未授权 Host 必须被网关拒绝（非空 200）。
        request = urllib.request.Request(
            f"https://127.0.0.1:{management_port}/",
            headers={"Host": f"127.0.0.1:{management_port}"},
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(request, timeout=3, context=ctx) as response:
                    status = response.status
                    body = response.read().decode("utf-8", "replace")
                break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                time.sleep(0.15)
        else:
            pytest.fail(f"management HTTPS endpoint not ready: {last_error}")
        assert status == 200 and "UPSTREAM_OK" in body
        evil = urllib.request.Request(
            f"https://127.0.0.1:{management_port}/",
            headers={"Host": "evil.example"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(evil, timeout=3, context=ctx)
        assert exc_info.value.code in (403, 421)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        upstream.shutdown()
        upstream.server_close()


class _Handler__visibility_round4_bugfixes(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b'{"ok": true}' if self.path == "/api/health" else b"UPSTREAM_OK"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        return


def _start_upstream__visibility_round4_bugfixes() -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler__visibility_round4_bugfixes)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def _get__visibility_round4_bugfixes(url: str, *, insecure: bool = False) -> tuple[int, str]:
    ctx = None
    if insecure:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(url, timeout=3, context=ctx) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


# ---- 3. 真实 stop 链路不复活静态站 + 新模型别名活验证走真实入口地址 ----------


def test_stop_instance_persists_disabled_before_gateway_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import hosting
    from local_webpage_access import static_gateway as sg_mod

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=21001, enabled=True),
            desiredState=DesiredState.RUNNING,
            status=Status.RUNNING,
        )
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        cfg = Config(
            staticGateway="caddy",
            portPool=PortPool(start=21000, end=21050),
            visibility=default_workspace_visibility(),
        )
        initial = compile_workspace_routes_from_state(ws, cfg, reg)
        write_route_manifest(ws, initial)
        assert any(route.instance_id == "demo" for route in initial.by_scope("local"))

        synced: list[tuple[bool, Any]] = []

        def fake_sync(self: Any) -> dict[str, Any]:
            latest = compile_workspace_routes_from_state(ws, cfg, reg)
            disk = InstanceManifest.load(ws.app_manifest_path("demo"))
            enabled = bool(disk.static and disk.static.enabled)
            synced.append((enabled, latest))
            write_route_manifest(ws, latest)
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(sg_mod.StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(
            StaticVisibilityGateway, "sync_workspace_routes", fake_sync
        )
        stopped = hosting.stop_instance(ws, cfg, reg, "demo")
        assert stopped.status == Status.STOPPED
        assert stopped.static is not None and stopped.static.enabled is False
        assert synced, "stop_instance 必须触发网关同步"
        assert synced[0][0] is False, "同步编译时磁盘 manifest 必须已是 disabled"
        assert all(route.instance_id != "demo" for route in synced[0][1].by_scope("local"))
        from local_webpage_access.visibility_routes import load_route_manifest

        final = load_route_manifest(ws)
        assert final is not None
        assert all(route.instance_id != "demo" for route in final.by_scope("local"))
    finally:
        reg.close()


def test_verify_alias_live_new_model_probes_real_interface_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import path_alias, visibility_sources

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    cfg = Config(
        staticGateway="caddy",
        gatewayTls="off",
        staticGatewayPort=18080,
        portPool=PortPool(start=21000, end=21050),
        visibility=WorkspaceVisibilityPolicy(
            management=ManagementPolicy(scope="lan", networks=["192.168.1.0/24"]),
            applicationDefault=ApplicationDefaultPolicy(private=[]),
        ),
    )
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=21001, enabled=True),
            desiredState=DesiredState.RUNNING,
            status=Status.RUNNING,
        )
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        ensure_instance_identity(reg, "demo", default_private=["lan"])
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"]),
            expected_revision=1,
        )
        manifest.static = StaticConfig(
            hostPort=21001,
            enabled=True,
            routeMode="name",
            routeHost="demo",
        )
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)

        monkeypatch.setattr(
            visibility_sources,
            "source_interfaces_for_networks",
            lambda networks, candidates=None: {
                "authorizedNetworks": list(networks),
                "trustedInterfaces": ["192.168.1.0/24"],
                "matchingInterfaces": [
                    {
                        "interface": "eth0",
                        "address": "192.168.1.10",
                        "network": "192.168.1.0/24",
                        "trusted": True,
                    }
                ],
                "hasTrustedPath": True,
                "evidence": [],
                "unavailableReasons": [],
            },
        )
        urls: list[str] = []

        def fake_probe(
            url: str, *, timeout: float = 3.0, ssl_context: Any = None
        ) -> tuple[bool, int | None, str | None, bytes]:
            urls.append(url)
            if url.startswith("http://192.168.1.10:18080/demo/"):
                return True, 200, "text/html", b"<html><body>ok</body></html>"
            return False, None, None, b""

        monkeypatch.setattr(path_alias, "_http_probe_alias_resource", fake_probe)
        result = path_alias.verify_alias_live(
            cfg,
            "demo",
            entry_html=None,
            instance_id="demo",
            workspace=ws,
        )
        assert result.coverage.checked == 0
        assert urls and urls[0] == "http://192.168.1.10:18080/demo/"
        assert all("127.0.0.1" not in url for url in urls)
    finally:
        reg.close()


# ---- 4. rollback.py：builtin 后端新模型回滚不应调用仅 Caddy 的路由同步 -----------


def test_rollback_builtin_new_model_skips_caddy_route_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import hosting, path_alias, rebuild_txn, rollback, versions
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

    root = tmp_path / "ws"
    init_workspace(root, start_manager=False, static_gateway="builtin")
    ws = Workspace(root)
    cfg = Config(
        staticGateway="builtin",
        instanceBindHost="127.0.0.1",
        portPool=PortPool(start=21000, end=21050),
        visibility=default_workspace_visibility(),
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        ws.ensure_app_dirs("demo")
        manifest = make_container_manifest(
            "demo", status=Status.RUNNING, desiredState=DesiredState.RUNNING
        )
        manifest.appPath = str(ws.app_current("demo"))
        manifest.container.containerId = "cur-container"
        manifest.container.imageId = "img-current"
        manifest.container.hostPort = 21001
        manifest.container.composePath = str(ws.app_compose_path("demo"))
        manifest.container.dockerfilePath = str(ws.app_dockerfile_path("demo"))
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)

        docker_dir = ws.app_docker("demo")
        docker_dir.mkdir(parents=True, exist_ok=True)
        (docker_dir / "compose.yaml").write_text(
            "services:\n  app:\n    image: current\n    ports:\n      - \"127.0.0.1:21001:80\"\n"
        )
        (docker_dir / "Dockerfile").write_text("FROM x\n")
        (docker_dir / ".env").write_text("A=1\n")
        b1 = reg.add_build("demo", status="running")
        reg.finish_build(b1, status="success")
        snap = docker_dir / "builds" / str(b1)
        snap.mkdir(parents=True)
        (snap / "compose.yaml").write_text(
            "services:\n  app:\n    image: old\n    ports:\n      - \"127.0.0.1:21001:80\"\n"
        )
        (snap / "Dockerfile").write_text("FROM x\n")
        (snap / ".env").write_text("A=1\n")
        reg.record_build_artifacts(
            b1,
            image_ref="lwa-demo-app:b1",
            image_id="img-old",
            source_hash="hash-old",
            config_snapshot=str(snap),
        )
        b2 = reg.add_build("demo", status="running")
        reg.finish_build(b2, status="failed", error_summary="failed")

        runtime = MagicMock(name="runtime")
        runtime.container_id.return_value = "old-container"
        runtime.image_id.return_value = "img-old"
        monkeypatch.setattr(rollback, "DockerRuntime", MagicMock(return_value=runtime))
        monkeypatch.setattr(rebuild_txn, "tag_image", lambda *a, **k: None)
        monkeypatch.setattr(path_alias, "maybe_verify_alias_after_start", lambda *a, **k: True)
        monkeypatch.setattr(versions, "image_exists", lambda ref: True)
        monkeypatch.setattr(hosting, "stop_or_abort", lambda *a, **k: None)
        monkeypatch.setattr(
            hosting,
            "_evaluate_container_verification",
            lambda *a, **k: {
                "overall_status": "passed",
                "liveness_passed": True,
                "mandatory_all_passed": True,
                "optional_warnings": [],
                "probe_notes": [],
                "observed_capabilities": [],
            },
        )

        def _forbidden_sync(self: Any) -> dict[str, Any]:
            raise AssertionError("builtin 后端不得调用 Caddy 路由同步")

        monkeypatch.setattr(
            StaticVisibilityGateway, "sync_workspace_routes", _forbidden_sync
        )
        rolled = rollback.rollback_instance(ws, cfg, reg, "demo")
        assert rolled.status == Status.RUNNING
        assert rolled.container is not None and rolled.container.imageId == "img-old"
    finally:
        reg.close()


# ---- 5. 仅剩 registry/local-web.db 的旧目录也必须受老库保护 -------------------


def test_registry_only_legacy_workspace_not_migrated_or_initialized(tmp_path: Path) -> None:
    source = FIXTURES / "visibility_baseline" / "legacy-registry-schema8.sqlite"
    ws = Workspace(tmp_path / "legacy-only")
    ws.registry_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, ws.db_path)
    assert not (ws.root / "apps").exists()
    assert not ws.config_path.exists()

    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert get_schema_version(reg.conn) == 8
        assert str(reg.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal"
    finally:
        reg.close()
    with pytest.raises(ValueError, match="禁止使用 init"):
        init_workspace(ws.root, start_manager=False)
    assert not ws.config_path.exists()

    # 其他路径的独立 SQLite（非工作区 registry/local-web.db）仍可自动/显式迁移。
    standalone = tmp_path / "legacy-standalone.sqlite"
    shutil.copy2(source, standalone)
    other = Registry(standalone)
    other.open()
    try:
        assert get_schema_version(other.conn) == CURRENT_SCHEMA_VERSION
    finally:
        other.close()


# ---- merged from test_visibility_round8_bugfixes.py ----

def _workspace(tmp_path: Path, name: str = "ws") -> tuple[Workspace, Registry]:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


def _seed__visibility_round8_bugfixes(reg: Registry, ws: Workspace, iid: str = "demo", *, private: list[str] | None = None) -> None:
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


def _candidate(address: str = "192.168.1.10", network: str = "192.168.1.0/24") -> dict[str, Any]:
    return {
        "interface": "eth0",
        "address": address,
        "prefixlen": 24,
        "network": network,
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }


class _GatewayFake:
    requires_caddy_binary = True
    supports_visibility_gateway = True
    is_test_double = True

    def __init__(self) -> None:
        self.fail = False
        self.rollback_ok = True
        self.listener_ok = True
        self.applied: list[dict[str, Any]] = []

    def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("gateway apply failed")
        self.applied.append(dict(plan))
        return {"applied": True, "operation_id": plan.get("operation_id")}

    def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    def rollback_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        if not self.rollback_ok:
            raise RuntimeError("rollback failed")
        return {"ok": True, "verified": True, "rolledBack": True}

    def verify_retracted_listener(self, binding: dict[str, Any]) -> bool:
        return self.listener_ok

    def sync_workspace_routes(self) -> dict[str, Any]:
        return {"ok": True}


# ---- BUG-1140 -------------------------------------------------------------


def test_bug1140_cross_workspace_private_port_conflict_skips_to_next_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "local_webpage_access.visibility_routes.is_port_in_use", lambda *_a, **_k: False
    )
    regs: list[Registry] = []
    ports: dict[str, int] = {}
    try:
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22430, end=22440),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        for name in ("a", "b"):
            ws = Workspace(tmp_path / name)
            ws.ensure_workspace_dirs()
            ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
            reg = Registry(ws.db_path)
            reg.open()
            regs.append(reg)
            _seed__visibility_round8_bugfixes(reg, ws)
            plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
            route = next(
                r for r in plan.routes if r.scope == "private" and r.access_mode == "lan"
            )
            ports[name] = route.listen_port
            if name == "b":
                assert ports["a"] in reserved_ports(regs[0], include_host_ledger=True)
        assert ports["a"] != ports["b"]
        assert 22430 <= ports["a"] <= 22440
        assert 22430 <= ports["b"] <= 22440
    finally:
        for reg in regs:
            reg.close()


# ---- BUG-1141 -------------------------------------------------------------


def test_bug1141_shared_private_listener_restricts_sources_per_entry() -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:a:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8088,
                "protocol": "http",
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 21001,
                "instance_id": "a",
                "instance_identity": "id-a",
                "aliases": ("demo-a",),
            },
            {
                "entry_id": "private:b:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8088,
                "protocol": "http",
                "allowed_sources": ("10.0.0.0/8",),
                "upstream_port": 21002,
                "instance_id": "b",
                "instance_identity": "id-b",
                "aliases": ("demo-b",),
            },
        ],
    )
    text = render_plan_config(
        plan,
        admin_port=20199,
        global_options=["auto_https disable_redirects", "skip_install_trust"],
    )
    assert "@lwa_src_0 {" in text
    assert "@lwa_src_1 {" in text
    block0 = text.split("@lwa_src_0 {", 1)[1].split("}", 1)[0]
    block1 = text.split("@lwa_src_1 {", 1)[1].split("}", 1)[0]
    assert "remote_ip 192.168.1.0/24" in block0 and "path /demo-a /demo-a/*" in block0
    assert "remote_ip 10.0.0.0/8" in block1 and "path /demo-b /demo-b/*" in block1
    assert "respond 403" in text
    # 不会把两个来源并集放进同一个 remote_ip 规则。
    assert "remote_ip 192.168.1.0/24 10.0.0.0/8" not in text


# ---- BUG-1142 -------------------------------------------------------------


def test_bug1142_protected_recovery_clears_block_only_with_confirmation_and_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _ApplyGateway:
        def __init__(self, root: Path) -> None:
            self.ws = Workspace(root)
            self.ws.ensure_workspace_dirs()
            self.config = Config(
                staticGateway="caddy",
                gatewayTls="off",
                visibility=WorkspaceVisibilityPolicy(
                    management=ManagementPolicy(scope="local"),
                    applicationDefault={"private": []},
                ),
            )
            self._main = self.ws.static_gateway / "Caddyfile"

        def detect_backend(self) -> str:
            return "caddy"

        def main_config_path(self) -> Path:
            return self._main

    class _ReadySocket:
        def __enter__(self) -> "_ReadySocket":
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: _ReadySocket())
    gw = _ApplyGateway(tmp_path / "gw")
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8088,
                "protocol": "http",
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            }
        ],
    )

    def current_runtime() -> dict[str, str]:
        if not gw._main.is_file():
            return {}
        text = gw._main.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("# visibility-plan:"):
                return {"_lwa_plan_digest": line.split(":", 1)[1].strip()}
        return {}

    state_path = apply_mod.state_path(gw.ws)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "block_reuse": True,
                "status": "unknown",
                "stage": "rollback_failed",
                "applied_digest": plan.digest(),
                "applied_plan": plan.to_dict(),
            }
        ),
        encoding="utf-8",
    )
    # 未确认时普通 apply 仍被阻断。
    with pytest.raises(GatewayApplyError, match="阻止复用"):
        apply_mod.apply_route_plan(
            gw,
            plan,
            validator=lambda _p, _t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=current_runtime,
        )
    with pytest.raises(VisibilityPolicyError):
        recover_blocked_plan(gw, plan, confirmed_by="", reason="manual")

    def broken_runtime() -> dict[str, Any]:
        raise OSError("admin unavailable")

    with pytest.raises(GatewayApplyError) as exc_info:
        recover_blocked_plan(
            gw,
            plan,
            confirmed_by="alice",
            reason="manual verified",
            validator=lambda _p, _t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=broken_runtime,
        )
    assert exc_info.value.stage == "recovery_runtime_unavailable"
    assert json.loads(state_path.read_text(encoding="utf-8"))["block_reuse"] is True

    result = recover_blocked_plan(
        gw,
        plan,
        confirmed_by="alice",
        reason="manual verified",
        validator=lambda _p, _t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=current_runtime,
        target_probes=[{"url": "http://192.168.1.10:8088/demo/"}],
        probe_runner=lambda _probe: True,
    )
    assert result["ok"] is True
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["block_reuse"] is False
    assert state["status"] == "verified"
    assert state["recovery_confirmed_by"] == "alice"
    assert state["recovery_reason"] == "manual verified"
    assert state["recovery_runtime_sha256"]
    assert state["recovery_target_digest"] == plan.digest()

    # 已恢复后再次调用必须显式拒绝，避免误用。
    with pytest.raises(GatewayApplyError) as again:
        recover_blocked_plan(gw, plan, confirmed_by="alice", reason="again")
    assert again.value.stage == "not_blocked"


def test_bug1142_adapter_recovery_replays_only_currently_authorized_intersection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        route = lambda iid, port, alias: {  # noqa: E731
            "entry_id": f"private:{iid}:lan",
            "workspace_id": "ws",
            "scope": "private",
            "access_mode": "lan",
            "address_family": "ipv4",
            "listen_host": "192.168.1.10",
            "listen_port": port,
            "protocol": "http",
            "allowed_sources": ("192.168.1.0/24",),
            "upstream_port": 21000 + port % 100,
            "instance_id": iid,
            "instance_identity": f"id-{iid}",
            "aliases": (alias,),
        }
        previous = compile_route_plan("ws", [route("a", 8081, "a"), route("b", 8082, "b")])
        fresh = compile_route_plan("ws", [route("b", 8082, "b"), route("c", 8083, "c")])
        adapter = StaticVisibilityGateway(ws, load_config(ws))
        monkeypatch.setattr(adapter_mod, "compile_workspace_routes_from_state", lambda *_a, **_k: fresh)
        monkeypatch.setattr(adapter, "_safe_previous_plan", lambda: previous)
        captured: dict[str, Any] = {}

        def fake_recover(gateway: Any, target: RoutePlan, **kwargs: Any) -> dict[str, Any]:
            captured["gateway"] = gateway
            captured["target"] = target
            captured["kwargs"] = kwargs
            return {"ok": True, "status": "verified", "digest": target.digest()}

        monkeypatch.setattr(adapter_mod, "recover_blocked_plan", fake_recover)
        result = adapter.recover_blocked_routes(confirmed_by="alice", reason="verified")
        assert result["recovered"] is True
        target = captured["target"]
        assert {r.instance_id for r in target.routes} == {"b"}
        assert "c" not in {r.instance_id for r in target.routes}
        assert "a" not in {r.instance_id for r in target.routes}
        assert captured["kwargs"]["confirmed_by"] == "alice"
        assert captured["kwargs"]["reason"] == "verified"
    finally:
        reg.close()


# ---- BUG-1143 -------------------------------------------------------------


def test_bug1143_tailscale_ipv6_timeout_is_not_verified_and_only_prunes_ipv6(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _ApplyGateway:
        def __init__(self, root: Path) -> None:
            self.ws = Workspace(root)
            self.ws.ensure_workspace_dirs()
            self.config = Config(staticGateway="caddy", gatewayTls="off")
            self._main = self.ws.static_gateway / "Caddyfile"

        def detect_backend(self) -> str:
            return "caddy"

        def main_config_path(self) -> Path:
            return self._main

    class _ReadySocket:
        def __enter__(self) -> "_ReadySocket":
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    def fake_connect(address: Any, *_a: Any, **_k: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else str(address)
        if host == "fd7a:115c:a1e0::8":
            raise TimeoutError("simulated IPv6 timeout")
        return _ReadySocket()

    monkeypatch.setattr(socket, "create_connection", fake_connect)
    gw = _ApplyGateway(tmp_path / "gw")
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:demo:ts-v4",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv4",
                "listen_host": "100.64.0.8",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("100.64.0.8",),
                "allowed_sources": ("100.64.0.0/10",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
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
                "aliases": ("demo",),
            },
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8080,
                "protocol": "http",
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
        ],
    )

    def current_runtime() -> dict[str, str]:
        text = gw._main.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("# visibility-plan:"):
                return {"_lwa_plan_digest": line.split(":", 1)[1].strip()}
        return {}

    result = apply_mod.apply_route_plan(
        gw,
        plan,
        validator=lambda _p, _t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=current_runtime,
    )
    assert result["ok"] is True
    state = apply_mod.read_apply_state(gw.ws) or {}
    applied = RoutePlan.from_dict(state["applied_plan"])
    assert all(r.listen_host != "fd7a:115c:a1e0::8" for r in applied.routes)
    assert {r.listen_host for r in applied.routes} == {"100.64.0.8", "192.168.1.10"}
    assert any("Tailscale IPv6" in warning for warning in applied.warnings)
    assert apply_mod._default_probe({"url": "http://127.0.0.1:1/", "allow_timeout": True}) is False


def test_build_plan_omitted_lan_networks_preserves_persisted_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import RoutePlan

    import local_webpage_access.visibility_gateway_adapter as adapter_mod

    ws_root = tmp_path / "ws-adapter"
    init_workspace(ws_root, start_manager=False)
    ws = Workspace(ws_root)
    adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
    adapter.ws = ws
    adapter.config = SimpleNamespace()
    captured: dict[str, object] = {}

    def fake_compile(_ws, _cfg, _reg, **kwargs):
        captured.clear()
        captured.update(kwargs)
        return RoutePlan(workspace_id=str(ws.root), routes=(), policy_revision=0)

    monkeypatch.setattr(adapter_mod, "compile_workspace_routes_from_state", fake_compile)
    adapter._build_plan(
        {
            "instance_id": "demo",
            "target_policy": {"private": ["lan"], "public": None, "lanNetworks": None},
            "target_binding": None,
            "route_version": 1,
        }
    )
    assert "override_lan_networks" not in captured

    adapter._build_plan(
        {
            "instance_id": "demo",
            "target_policy": {
                "private": ["lan"],
                "public": None,
                "lanNetworks": ["10.181.0.0/16"],
            },
            "target_binding": None,
            "route_version": 2,
        }
    )
    assert captured["override_lan_networks"] == ["10.181.0.0/16"]


# ---- BUG-1144 -------------------------------------------------------------


def test_bug1144_lan_cidr_rejects_host_bits_with_canonical_hint() -> None:
    with pytest.raises(ValueError, match=r"主机位越界.*192\.168\.1\.0/24"):
        validate_lan_cidr("192.168.1.7/24")
    assert validate_lan_cidr("192.168.1.0/24") == "192.168.1.0/24"
    with pytest.raises(ValueError, match="IPv6"):
        validate_lan_cidr("fd00::/8")


# ---- BUG-1145 -------------------------------------------------------------


def test_bug1145_operations_same_second_tie_break_by_rowid_desc(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed__visibility_round8_bugfixes(reg, ws)
        create_operation(reg, operation_id="op-a", kind="apply", payload={"x": 1})
        create_operation(reg, operation_id="op-b", kind="apply", payload={"x": 2})
        with reg.txn() as tx:
            tx.execute(
                "UPDATE visibility_operations SET created_at = '2026-12-17T00:00:00'"
            )
        ops = list_operations(reg, limit=10)
        assert [op["operation_id"] for op in ops[:2]] == ["op-b", "op-a"]
    finally:
        reg.close()


# ---- BUG-1146 -------------------------------------------------------------


def test_bug1146_pending_public_reservation_reason_not_prematurely_active(
    tmp_path: Path,
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed__visibility_round8_bugfixes(reg, ws)
        gateway = _GatewayFake()
        cfg = load_config(ws)
        on = preview_outlet_change(ws, reg, True, config=cfg, gateway=gateway)
        apply_outlet_change(
            ws, reg, True, preview_digest=on["confirmationDigest"], config=cfg, gateway=gateway
        )
        cfg = load_config(ws)
        seen: list[list[dict[str, Any]]] = []
        original_apply = gateway.apply_visibility

        def capture_apply(plan: dict[str, Any]) -> dict[str, Any]:
            if (plan.get("target_policy") or {}).get("public"):
                seen.append([dict(row) for row in active_reservations(reg)])
                raise RuntimeError("simulated gateway failure")
            return original_apply(plan)

        gateway.apply_visibility = capture_apply  # type: ignore[method-assign]
        p = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42560,
            config=cfg,
            gateway=gateway,
        )
        with pytest.raises(Exception) as caught:
            apply_publish(
                ws,
                reg,
                "demo",
                mode="loopback",
                listen_host="127.0.0.1",
                listen_port=42560,
                preview_digest=p["confirmation_digest"],
                confirmed=True,
                config=cfg,
                gateway=gateway,
            )
        assert seen, f"应捕获到网关应用前的保留记录：{caught.value}"
        rows = [row for row in seen[0] if int(row.get("port") or 0) == 42560]
        assert rows
        assert rows[0]["reason"].startswith("pending public grant")
        assert "active public grant" not in rows[0]["reason"]

        # 成功后原因才转为 active public grant。
        gateway.apply_visibility = original_apply  # type: ignore[method-assign]
        p2 = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42560,
            config=cfg,
            gateway=gateway,
        )
        apply_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42560,
            preview_digest=p2["confirmation_digest"],
            confirmed=True,
            config=cfg,
            gateway=gateway,
        )
        active = [
            row for row in active_reservations(reg) if int(row.get("port") or 0) == 42560
        ]
        assert active and active[0]["reason"].startswith("active public grant")
    finally:
        reg.close()


def test_bug1146_release_reservation_cli_requires_confirmation_and_evidence(
    tmp_path: Path,
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed__visibility_round8_bugfixes(reg, ws)
        reserve_resource(
            reg,
            port=42570,
            address_family="ipv4",
            listen_host="127.0.0.1",
            instance_id="demo",
            instance_identity="id-demo",
            purpose="public",
            reason="pending public grant (op-test)",
        )
    finally:
        reg.close()
    runner = CliRunner()
    base = ["--workspace", str(ws.root), "access", "release-reservation"]
    missing_confirm = runner.invoke(
        app,
        [
            *base,
            "--port",
            "42570",
            "--listen-host",
            "127.0.0.1",
            "--confirmed-by",
            "alice",
            "--reason",
            "manual verified clean",
            "--active-connections",
            "0",
            "--backend-clear",
            "--external-mapping",
            "confirmed_removed",
            "--json",
        ],
    )
    assert missing_confirm.exit_code != 0
    assert "missing_confirmation" in missing_confirm.stdout

    missing_evidence = runner.invoke(
        app,
        [
            *base,
            "--port",
            "42570",
            "--listen-host",
            "127.0.0.1",
            "--confirm",
            "--confirmed-by",
            "alice",
            "--reason",
            "manual verified clean",
            "--json",
        ],
    )
    assert missing_evidence.exit_code != 0
    assert "核实证据" in missing_evidence.stdout

    ok = runner.invoke(
        app,
        [
            *base,
            "--port",
            "42570",
            "--family",
            "ipv4",
            "--listen-host",
            "127.0.0.1",
            "--confirm",
            "--confirmed-by",
            "alice",
            "--reason",
            "manual verified clean",
            "--active-connections",
            "0",
            "--backend-clear",
            "--external-mapping",
            "confirmed_removed",
            "--json",
        ],
    )
    assert ok.exit_code == 0, ok.output
    payload = json.loads(ok.stdout)
    assert payload["ok"] is True
    reservation = payload["reservation"]
    assert reservation["state"] == "released"
    assert reservation["release_confirmed_by"] == "alice"
    assert reservation["release_reason"] == "manual verified clean"

    # 直接使用 store 的无证据调用仍被拒绝。
    reg = Registry(ws.db_path)
    reg.open()
    try:
        with pytest.raises(VisibilityPolicyError):
            release_reservation(
                reg,
                port=42570,
                listen_host="127.0.0.1",
                verified_clear=True,
                confirmed_by="alice",
                release_reason="x",
                release_evidence={},
            )
    finally:
        reg.close()


# ---- merged from test_visibility_round10_bugfixes.py ----

@pytest.fixture
def private_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(routes, "is_port_in_use", lambda *_a, **_kw: False)
    ws, reg = _workspace__visibility_round10_bugfixes(tmp_path)
    try:
        _seed__visibility_round10_bugfixes(reg, ws, private=["lan", "tailscale"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="internal",
            portPool=PortPool(start=19111, end=19121),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="tailscale"),
                lanNetworks=["192.168.1.0/24"],
            ),
        )
        yield ws, reg, cfg
    finally:
        reg.close()


def _compile(ws, reg, cfg):
    return routes.compile_workspace_routes_from_state(
        ws, cfg, reg, lan_evidence=[_candidate__visibility_round10_bugfixes()], tailscale_snapshot=_dual_stack_snapshot()
    )


def _check_ledgers(reg):
    mapping = routes._load_private_gateway_ports(reg)
    expected = {item["port"] for item in mapping.values()}
    assert set(reg.instance_ports("demo")) == expected
    assert visibility_store.reserved_ports(reg, include_host_ledger=False) == expected
    with contextlib.closing(visibility_store._host_connect()) as conn:
        rows = conn.execute("SELECT port FROM host_visibility_reservations WHERE state='reserved'")
        assert sorted(row["port"] for row in rows) == sorted(expected)
    return mapping


@pytest.mark.parametrize("existing", [False, True])
def test_private_mapping_write_error_aborts_allocation(private_workspace, existing):
    ws, reg, cfg = private_workspace
    if existing:
        _compile(ws, reg, cfg)
    before = _check_ledgers(reg)
    # 拒绝真实元数据写入，既覆盖首次分配也覆盖已有端口刷新。
    reg.conn.execute("""
        CREATE TEMP TRIGGER reject_mapping BEFORE INSERT ON workspace_meta
        WHEN NEW.key='visibility_private_gateway_ports'
             AND instr(NEW.value, 'demo:tailscale:ipv4') > 0
        BEGIN SELECT RAISE(ABORT, 'mapping write failed'); END
    """)
    with pytest.raises(RegistryError, match="mapping write failed"):
        _compile(ws, reg, cfg)
    after = _check_ledgers(reg)
    if existing:
        assert after == before
    else:
        assert "demo:tailscale:ipv4" not in after
    reg.close()
    reg.open()
    _compile(ws, reg, cfg)
    recovered = _check_ledgers(reg)
    assert len(recovered) == 3
    _compile(ws, reg, cfg)
    assert _check_ledgers(reg) == recovered


def test_workspace_commit_failure_aborts_host_reservation(private_workspace, monkeypatch):
    ws, reg, cfg = private_workspace

    # 在映射语句已执行、工作区 COMMIT 尚未完成时拒绝一次提交。
    class LockedOnCommit(sqlite3.Connection):
        armed = False

        def execute(self, sql, parameters=()):
            if (
                "INSERT OR REPLACE INTO workspace_meta" in sql
                and parameters[0] == routes._PRIVATE_PORT_META_KEY
            ):
                self.armed = True
            if self.armed and sql == "COMMIT":
                self.armed = False
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, parameters)

    reg.close()
    original = sqlite3.connect
    with monkeypatch.context() as mp:
        mp.setattr(sqlite3, "connect", lambda *a, **kw: original(*a, factory=LockedOnCommit, **kw))
        reg.open()
    with pytest.raises(RegistryError, match="database is locked"):
        _compile(ws, reg, cfg)
    assert _check_ledgers(reg) == {}
    reg.close()
    reg.open()
    _compile(ws, reg, cfg)
    assert len(_check_ledgers(reg)) == 3


def test_host_commit_failure_retries_same_local_mapping(private_workspace, monkeypatch):
    ws, reg, cfg = private_workspace
    original = visibility_store._host_connect

    def deny_commit(action, arg, *_):
        if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def failing_host():
        conn = original()
        conn.set_authorizer(deny_commit)
        return conn

    with monkeypatch.context() as mp:
        mp.setattr(visibility_store, "_host_connect", failing_host)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _compile(ws, reg, cfg)
    first = routes._load_private_gateway_ports(reg)
    assert len(first) == 1
    reg.close()
    reg.open()
    _compile(ws, reg, cfg)
    recovered = _check_ledgers(reg)
    assert len(recovered) == 3
    assert all(recovered[key] == entry for key, entry in first.items())


def test_unwritten_mapping_cannot_reserve_a_port(private_workspace):
    ws, reg, cfg = private_workspace
    reg.conn.execute("""
        CREATE TEMP TRIGGER ignore_mapping BEFORE INSERT ON workspace_meta
        WHEN NEW.key='visibility_private_gateway_ports'
        BEGIN SELECT RAISE(IGNORE); END
    """)
    with pytest.raises(RegistryError, match="端口映射"):
        _compile(ws, reg, cfg)
    assert _check_ledgers(reg) == {}


@pytest.mark.parametrize(
    "failure", [TimeoutError, ConnectionRefusedError, OSError, "probe", "only_ipv6"]
)
def test_shared_management_ipv6_failure_keeps_healthy_routes(
    private_workspace, monkeypatch: pytest.MonkeyPatch, failure
):
    ws, reg, cfg = private_workspace
    plan = _compile(ws, reg, cfg)
    if failure == "only_ipv6":
        plan = dataclasses.replace(
            plan,
            routes=tuple(
                r for r in plan.routes if r.access_mode != "tailscale" or r.address_family == "ipv6"
            ),
        )
    gateway = StaticVisibilityGateway(ws, cfg)
    monkeypatch.setattr(gateway.static, "inspect_caddy_owner", lambda: {"owner": "none"})
    monkeypatch.setattr(gateway.static, "detect_backend", lambda: "caddy")
    v6 = _dual_stack_snapshot()["ipv6"]
    assert {r.scope for r in plan.routes if r.listen_host == v6} == {"management", "private"}

    def connect(address, **_kwargs):
        if address[0] == v6 and failure != "probe":
            error = TimeoutError if failure == "only_ipv6" else failure
            raise error("IPv6 unavailable")
        return contextlib.nullcontext()

    def runtime():
        text = gateway.static.main_config_path().read_text(encoding="utf-8")
        digest = next(
            line.split(":", 1)[1].strip()
            for line in text.splitlines()
            if line.startswith("# visibility-plan:")
        )
        return {"_lwa_plan_digest": digest}

    def apply(gw, candidate, **kwargs):
        return visibility_apply.apply_route_plan(
            gw,
            candidate,
            validator=lambda *_: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=runtime,
            **kwargs,
        )

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(config__visibility_round10_bugfixes, "load_config", lambda _ws: cfg)
    monkeypatch.setattr(
        visibility_gateway_adapter, "compile_workspace_routes_from_state", lambda *_: plan
    )
    monkeypatch.setattr(visibility_gateway_adapter, "apply_route_plan", apply)
    monkeypatch.setattr(gateway, "_run_target_probe", lambda probe: v6 not in probe["url"])
    monkeypatch.setattr(gateway, "_probe_tls_certificate", lambda host, port: {"ok": host != v6})
    result = gateway.apply_management_route()
    applied = routes.load_route_manifest(ws)
    assert result["planDigest"] == applied.digest()
    if failure == "only_ipv6":
        assert not result["newEntryVerified"]
        assert result["managementEntries"] == []
        assert "没有可核实的远程管理入口" in result["reason"]
        assert {r.listen_host for r in applied.by_scope("private")} == {"192.168.1.10"}
        return
    assert result["newEntryVerified"], result["reason"]
    assert [r["listenHost"] for r in result["managementEntries"]] == ["100.64.0.8"]
    assert {r.listen_host for r in applied.by_scope("private")} == {"192.168.1.10", "100.64.0.8"}
    assert [r.listen_host for r in applied.by_scope("management")] == ["100.64.0.8"]
    assert any("IPv6" in warning and "管理" in warning for warning in applied.warnings)


def test_bug1508_route_marker_uses_override_operator_for_proxy_and_static_routes() -> None:
    from local_webpage_access.visibility_routes import render_alias_rules

    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42010,
                "protocol": "http",
                "upstream_port": 21011,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            }
        ],
    )
    text = "\n".join(render_public_routes(plan))
    alias_text = render_alias_rules(
        "demo", 21011, instance_id="demo", instance_identity="id-demo", route_identity="marker-a"
    )
    assert "header >X-LWA-Route-Marker" in text or ">X-LWA-Route-Marker" in text
    assert "header >X-LWA-Route-Marker marker-a" in alias_text
    assert "header X-LWA-Route-Marker" not in text
    assert "header X-LWA-Route-Marker" not in alias_text


@pytest.mark.parametrize("scenario", [
    "reconnected", "timeout", "open", "wildcard", "runtime_changed", "lsof_unavailable",
    "digest_only", "runtime_error",
])
def test_wifi_withdrawal_rechecks_only_unknown_private_listeners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    """断网先撤回，DHCP 恢复后须有明确拒绝连接的证据，不能靠超时解除阻断。"""
    from types import SimpleNamespace

    from local_webpage_access import visibility_apply as apply

    gw = _FakeStatic(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    host = "192.168.1.131"
    previous = _route_plan([
        _private_entry(f"old-{p}", f"old-{p}", listen_host=host, listen_port=p)
        for p in (17843, 17880)
    ])
    empty = _route_plan([])
    apply._write_state(gw.ws, {
        "status": "verified", "applied_plan": previous.to_dict(),
        "applied_digest": previous.digest(), "block_reuse": False,
    })
    elapsed = 0.0
    reloads = []
    closed = set()

    def sleep(seconds):
        nonlocal elapsed
        assert reloads, "等待网络恢复前必须先撤回路由"
        elapsed += seconds
        assert elapsed <= 13

    def runtime():
        servers = {}
        if scenario == "digest_only" and elapsed:
            return {"digest": empty.digest()}
        if scenario == "runtime_error" and elapsed:
            raise OSError("admin unavailable")
        if scenario == "runtime_changed" and elapsed:
            servers["stale"] = {"listen": [f"{host}:17843"]}
        return {"apps": {"http": {"servers": servers}}}

    def listeners(port):
        if scenario == "lsof_unavailable":
            return None
        if scenario == "wildcard" and elapsed:
            return [{"host": "0.0.0.0", "family": 4, "command": "other"}]
        return []

    def probe(addr, port, timeout):
        assert addr == host
        if scenario == "open" and port == 17843:
            return "open"
        if scenario == "digest_only" and elapsed:
            return "closed"
        if scenario == "timeout" or elapsed < 10:
            return "unknown"
        closed.add(port)
        return "closed"

    monkeypatch.setattr(apply, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: elapsed))
    monkeypatch.setattr(apply, "_lsof_listeners_for_port", listeners)
    monkeypatch.setattr(apply, "listener_socket_state", probe)

    def withdraw():
        return apply_route_plan(
            gw, empty, validator=lambda *_: True,
            reloader=lambda: (reloads.append(1) is None, ""),
            runtime_config_loader=runtime, listener_verifier=lambda p: True,
        )

    if scenario == "reconnected":
        assert withdraw()["status"] == "verified"
        assert closed == {17843, 17880} and len(reloads) == 1
        assert not read_apply_state(gw.ws)["block_reuse"]
    else:
        with pytest.raises(GatewayApplyError):
            withdraw()
        assert read_apply_state(gw.ws)["block_reuse"]
        if scenario in ("open", "lsof_unavailable"):
            assert elapsed == 0
        elif scenario == "timeout":
            assert 10 <= elapsed <= 13
        else:
            assert 0 < elapsed < 10


def test_wifi_retry_never_applies_to_shared_public_endpoint(monkeypatch):
    from dataclasses import replace

    from local_webpage_access import visibility_apply as apply

    lan = _route_plan([_private_entry("demo", "demo", listen_host="192.168.1.2")]).routes[0]
    public = replace(lan, entry_id="public:demo", scope="public", access_mode="direct")
    previous = RoutePlan(workspace_id="ws", routes=(lan, public))
    empty = _route_plan([])
    monkeypatch.setattr(apply, "_lsof_listeners_for_port", lambda p: [])
    monkeypatch.setattr(apply, "listener_socket_state", lambda *_: "unknown")
    assert apply._verify_withdrawal_after_reload(
        previous, empty, {"apps": {}}, lambda: pytest.fail("混合公网入口不应重试"),
    ) == ["192.168.1.2:8080"]


def test_private_alias_switch_auto_releases_temporary_reservation_while_public_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无公网授权的私有实例成功切换别名后自动释放临时旧别名保留；持有公网授权时仍保留供人工核对。"""
    from local_webpage_access.path_alias import set_instance_path_alias

    root = tmp_path / "alias-auto-release-ws"
    init_workspace(root, start_manager=False, static_gateway="caddy")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = _seed(reg, ws, "priv", host_port=21011)
        manifest.static.routeMode = "name"
        manifest.static.routeHost = "old-priv"
        manifest.save(ws.app_manifest_path("priv"))
        reg.upsert_from_manifest(manifest)
        ws.app_gateway_config("priv").write_text("old-priv\n", encoding="utf-8")

        def verified_sync(self):
            from local_webpage_access.visibility_apply import _write_state

            plan = compile_route_plan(reg.get_or_create_workspace_id(), [])
            _write_state(ws, {
                "status": "verified", "block_reuse": False,
                "applied_plan": plan.to_dict(), "applied_digest": plan.digest(),
            })
            return {"applied": True, "ok": True, "status": "verified", "planDigest": plan.digest()}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", verified_sync)
        res = set_instance_path_alias(
            ws, load_config(ws), reg, "priv", "new-priv", skip_compat_check=True
        )
        assert res.alias == "new-priv" and res.gateway_reloaded is True
        assert "old-priv" not in reserved_aliases(reg)

        # 持有公网授权的实例改别名时，仍保留旧别名供人工核对外部映射
        pub_manifest = _seed(reg, ws, "pub", host_port=21012)
        pub_manifest.static.routeMode = "name"
        pub_manifest.static.routeHost = "old-pub"
        pub_manifest.save(ws.app_manifest_path("pub"))
        reg.upsert_from_manifest(pub_manifest)
        ws.app_gateway_config("pub").write_text("old-pub\n", encoding="utf-8")
        from local_webpage_access.visibility_policy import PublicGrant

        set_instance_policy(
            reg,
            "pub",
            InstanceVisibilityPolicy(
                private=["lan"],
                public=PublicGrant(
                    mode="loopback",
                    addressFamily="ipv4",
                    listenHost="127.0.0.1",
                    listenPort=41012,
                ),
            ),
        )
        res_pub = set_instance_path_alias(
            ws, load_config(ws), reg, "pub", "new-pub", skip_compat_check=True
        )
        assert res_pub.alias == "new-pub"
        assert "old-pub" in reserved_aliases(reg)
    finally:
        reg.close()


def test_wifi_retry_allows_management_lan_route_but_blocks_tailscale_or_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-1721 复审：管理面经 LAN 网关暴露时，Wi-Fi 短断重试同样放行；混合公网或 Tailscale 仍阻断。"""
    from dataclasses import replace

    from local_webpage_access import visibility_apply as apply

    lan_app = _route_plan([_private_entry("demo", "demo", listen_host="192.168.1.2")]).routes[0]
    mgmt_lan = replace(
        lan_app,
        entry_id="management:lan",
        scope="management",
        access_mode="lan",
        listen_port=17943,
    )
    previous = RoutePlan(workspace_id="ws", routes=(lan_app, mgmt_lan))
    empty = _route_plan([])

    now = [0.0]
    reloads = [0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    def fake_socket(host: str, port: int, timeout: float = 0.4) -> str:
        # 模拟 Wi-Fi 第 3 秒恢复：前 3 秒 unknown，第 3 秒起 closed
        return "closed" if now[0] >= 3.0 else "unknown"

    def fake_load_runtime() -> dict[str, Any]:
        reloads[0] += 1
        return {"apps": {}}

    monkeypatch.setattr(apply.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(apply.time, "sleep", fake_sleep)
    monkeypatch.setattr(apply, "_lsof_listeners_for_port", lambda p: [])
    monkeypatch.setattr(apply, "listener_socket_state", fake_socket)

    unresolved = apply._verify_withdrawal_after_reload(
        previous, empty, {"apps": {}}, fake_load_runtime
    )
    assert unresolved == []
    assert now[0] == 3.0
    assert reloads[0] == 3

    # 若包含 Tailscale 路由，则不得走 LAN 重试（立即返回、0 次重读）
    ts_route = replace(
        lan_app,
        entry_id="private:demo:ts",
        scope="private",
        access_mode="tailscale",
        listen_host="100.64.0.9",
        listen_port=17843,
    )
    now[0] = 0.0
    reloads[0] = 0
    unresolved_ts = apply._verify_withdrawal_after_reload(
        RoutePlan(workspace_id="ws", routes=(lan_app, ts_route)),
        empty,
        {"apps": {}},
        fake_load_runtime,
    )
    assert "100.64.0.9:17843" in unresolved_ts
    assert now[0] == 0.0
    assert reloads[0] == 0


def test_alias_auto_release_blocked_when_gateway_rollback_failed_or_not_reloaded(
    tmp_path: Path,
) -> None:
    """CHK-681 P1-1：网关处于 rollback_failed/block_reuse 且未重载时，绝不得提前自动释放旧别名。"""
    from local_webpage_access.path_alias import set_instance_path_alias
    from local_webpage_access.visibility_apply import _write_state

    root = tmp_path / "alias-blocked-ws"
    init_workspace(root, start_manager=False, static_gateway="caddy")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = _seed(reg, ws, "demo", host_port=21020)
        manifest.static.routeMode = "name"
        manifest.static.routeHost = "old-sticky"
        manifest.static.enabled = False
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        # 模拟网关处于 rollback_failed + block_reuse，且已应用计划仍包含旧别名
        _write_state(
            ws,
            {
                "status": "unknown",
                "stage": "rollback_failed",
                "block_reuse": True,
                "applied_plan": {
                    "workspace_id": "ws",
                    "routes": [
                        {
                            "aliases": ["old-sticky"],
                            "path_prefix": "/old-sticky/",
                            "listen_host": "10.0.0.1",
                            "listen_port": 17843,
                        }
                    ],
                },
            },
        )
        res = set_instance_path_alias(
            ws, load_config(ws), reg, "demo", "new-alias", skip_compat_check=True
        )
        assert res.alias == "new-alias" and res.gateway_reloaded is False
        assert "old-sticky" in reserved_aliases(reg), "网关阻断且未核实撤回旧别名时必须保留"
    finally:
        reg.close()


@pytest.mark.parametrize("case", ["missing", "bad_digest", "bad_plan", "old_prefix", "unverified"])
def test_chk681_alias_requires_complete_verified_withdrawal(tmp_path, monkeypatch, case):
    from local_webpage_access.path_alias import set_instance_path_alias
    from local_webpage_access.visibility_apply import _write_state

    root = tmp_path / "alias"
    init_workspace(root, start_manager=False, static_gateway="caddy")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = _seed(reg, ws, "demo", host_port=21011)
        manifest.static.routeMode = "name"
        manifest.static.routeHost = "old-test"
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        ws.app_gateway_config("demo").write_text("old-test\n", encoding="utf-8")

        def sync(self):
            from dataclasses import replace

            plan = compile_route_plan(reg.get_or_create_workspace_id(), [])
            if case == "old_prefix":
                route = _route_plan([_private_entry("demo", "new-test")]).routes[0]
                plan = replace(plan, routes=(replace(route, local_alias_prefixes=("/old-test/",)),))
            if case != "missing":
                _write_state(ws, {
                    "status": "verified", "block_reuse": False,
                    "applied_plan": {} if case == "bad_plan" else plan.to_dict(),
                    "applied_digest": "wrong" if case == "bad_digest" else plan.digest(),
                })
            return {"applied": True, "ok": case != "unverified", "status": "verified",
                    "planDigest": plan.digest()}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", sync)
        set_instance_path_alias(ws, load_config(ws), reg, "demo", "new-test", skip_compat_check=True)
        assert reserved_aliases(reg).get("old-test") == "demo"
    finally:
        reg.close()


def test_chk681_withdrawal_budget_covers_each_system_probe(monkeypatch):
    from types import SimpleNamespace

    from local_webpage_access import visibility_apply as apply

    elapsed = 0.0
    timeouts = []

    def spend(seconds):
        nonlocal elapsed
        elapsed += seconds

    def slow_lsof(*args, timeout, **kwargs):
        timeouts.append(timeout)
        spend(timeout)
        return SimpleNamespace(returncode=1, stdout="")

    def unknown(host, port, timeout):
        spend(timeout)
        return "unknown"

    monkeypatch.setattr(apply, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=spend))
    monkeypatch.setattr(apply.shutil, "which", lambda name: name)
    monkeypatch.setattr(apply.subprocess, "run", slow_lsof)
    monkeypatch.setattr(apply, "listener_socket_state", unknown)
    previous = _route_plan([
        _private_entry(f"test{i}", f"test{i}", listen_port=18000+i) for i in range(6)
    ])
    unresolved = apply._verify_withdrawal_after_reload(
        previous, _route_plan([]), {"apps": {}}, lambda: pytest.fail("超时不得再发请求"),
    )
    assert len(unresolved) == 6
    assert elapsed <= 12.001 and timeouts[-1] < 3
