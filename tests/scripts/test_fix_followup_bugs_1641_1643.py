"""BUG-1641～BUG-1643 及 BUG-1627 提示补充的回归测试。"""

from __future__ import annotations

import contextlib
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from local_webpage_access.cli import app
from local_webpage_access.config import load_config, new_workspace_config_text
from local_webpage_access.models import DesiredState, InstanceManifest, Status
from local_webpage_access.paths import Workspace
from local_webpage_access.port_migration import (
    _default_route_applier,
    preview_port_migration,
)
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.visibility_apply import (
    GatewayApplyError,
    apply_route_plan,
    read_apply_state,
)
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_routes import (
    RouteConflictError,
    RouteEntry,
    RoutePlan,
    _load_private_gateway_ports,
    release_orphan_private_gateway_ports,
    route_response_marker,
)
from local_webpage_access.visibility_runtime import decide_gateway_backend
from tests.scripts.test_audit_fixes_v0116_bugs import (
    _seed_migration_ws,
    _seed_vis_workspace,
)

# ---- BUG-1641：旧模型迁移不得把已停止实例重新写进网关配置 ----------------------


def _stop(ws, reg, *, status: Status = Status.STOPPED) -> None:
    path = ws.app_manifest_path("demo")
    manifest = InstanceManifest.load(path)
    manifest.desiredState, manifest.status = DesiredState.STOPPED, status
    manifest.save(path)
    with reg.txn() as tx:
        tx.execute(
            "UPDATE instances SET desired_state='stopped', status=? WHERE id='demo'",
            (status.value,),
        )


def _legacy_ws(tmp_path: Path, *, runtime_kind: str):
    return _seed_migration_ws(
        tmp_path / "ws",
        gateway_tls="off",
        legacy_model=True,
        runtime_kind=runtime_kind,
        backend_port=18010,
    )


def _apply_legacy_routes(ws, monkeypatch) -> tuple[Path, Path]:
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self: False)
    _default_route_applier(ws, load_config(ws))
    return ws.static_sites / "demo.conf", ws.static_aliases / "demo.conf"


@pytest.mark.parametrize("stale_fragments", [False, True])
def test_bug1641_stopped_static_instance_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_fragments: bool
) -> None:
    ws, reg, _ = _legacy_ws(tmp_path, runtime_kind="static")
    _stop(ws, reg)
    reg.close()
    if stale_fragments:
        for path in (ws.static_sites / "demo.conf", ws.static_aliases / "demo.conf"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# stale\n", encoding="utf-8")
    site, alias = _apply_legacy_routes(ws, monkeypatch)
    assert not site.exists()
    assert not alias.exists()


def test_bug1641_stopped_container_keeps_existing_alias_with_current_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """容器停止时别名片段按既定语义保留：存在则按新端口重写。"""
    ws, reg, _ = _legacy_ws(tmp_path, runtime_kind="docker-compose")
    _stop(ws, reg)
    reg.close()
    alias_path = ws.static_aliases / "demo.conf"
    alias_path.parent.mkdir(parents=True, exist_ok=True)
    alias_path.write_text("# old port 19999\n", encoding="utf-8")
    _site, alias = _apply_legacy_routes(ws, monkeypatch)
    assert "18010" in alias.read_text(encoding="utf-8")


def test_bug1641_stopped_container_without_alias_stays_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg, _ = _legacy_ws(tmp_path, runtime_kind="docker-compose")
    _stop(ws, reg)
    reg.close()
    _site, alias = _apply_legacy_routes(ws, monkeypatch)
    assert not alias.exists()


# ---- BUG-1642：回滚核实只豁免确认停机的后端 ------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def _gateway_answering(status: int):
    marker: dict[str, str] = {"value": ""}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(status)
            if marker["value"]:
                # M15：停机后端 502/503/504 豁免必须带真实路由标记响应头。
                self.send_header("X-LWA-Route-Marker", marker["value"])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield int(server.server_address[1]), marker
    finally:
        server.shutdown()
        server.server_close()


def _failed_reapply(tmp_path: Path, *, status: int, allowed: str) -> dict:
    """先建立已应用基线，再让同一清单的真实目标探针失败，返回应用状态。"""
    ws, cfg, reg, identity = _seed_vis_workspace(tmp_path / "ws")
    reg.close()
    with _gateway_answering(status) as (port, marker):
        route = RouteEntry(
            entry_id="r-lan",
            workspace_id="ws-1",
            scope="private",
            access_mode="lan",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=port,
            protocol="http",
            instance_id="demo",
            instance_identity=identity,
            aliases=("demo",),
            allowed_sources=(allowed,),
            serve="proxy",
            upstream_host="127.0.0.1",
            upstream_port=_free_port(),  # 无人监听：后端停机
        )
        marker["value"] = route_response_marker(route)
        plan = RoutePlan(workspace_id="ws-1", routes=(route,), policy_revision=1)
        gateway = StaticGateway(ws, cfg)
        adapter = StaticVisibilityGateway(ws, cfg)
        common = dict(
            validator=lambda _p, _t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"digest": plan.digest()},
            listener_verifier=lambda _p: True,
            target_probes=adapter._target_probes(plan, include_management=False),
        )
        apply_route_plan(gateway, plan, probe_runner=lambda _p: True, **common)
        with pytest.raises(GatewayApplyError):
            apply_route_plan(gateway, plan, probe_runner=adapter._run_target_probe, **common)
    return read_apply_state(ws) or {}


@pytest.mark.parametrize("status", [502, 503, 504])
def test_bug1642_stopped_backend_does_not_lock_rollback(tmp_path: Path, status: int) -> None:
    state = _failed_reapply(tmp_path, status=status, allowed="127.0.0.0/8")
    assert state.get("status") == "rolled_back"
    assert state.get("block_reuse") is False


@pytest.mark.parametrize(
    ("status", "allowed"),
    [
        (500, "127.0.0.0/8"),  # 非网关错误：不能归因于后端停机
        (200, "10.9.9.9/32"),  # 应 403 却放行：来源限制失效
        (502, "10.9.9.9/32"),  # 应 403 却走到反代：来源限制失效
    ],
)
def test_bug1642_other_probe_failures_still_lock(
    tmp_path: Path, status: int, allowed: str
) -> None:
    state = _failed_reapply(tmp_path, status=status, allowed=allowed)
    assert state.get("status") == "unknown"
    assert state.get("block_reuse") is True


# ---- BUG-1643：残留专口映射有受保护的清理入口 ----------------------------------


def _seed_orphan(tmp_path: Path, *, instance_id: str = "deleted-app"):
    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    mapping = {
        f"{instance_id}:lan:ipv4:primary_https": {
            "port": 19555,
            "instance_id": instance_id,
            "instance_identity": "id-deleted",
            "scope": "lan",
            "address_family": "ipv4",
            "listen_host": "192.168.1.10",
            "purpose": "primary_https",
        }
    }
    with reg.txn() as tx:
        tx.execute(
            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
            ("visibility_private_gateway_ports", json.dumps(mapping)),
        )
    return ws, reg


def test_bug1643_release_orphan_unblocks_preview(tmp_path: Path) -> None:
    ws, reg = _seed_orphan(tmp_path)
    try:
        before = preview_port_migration(ws, listeners=[], host_reservations=[])
        assert any("release-orphan-port --port 19555" in b for b in before["blockers"])
        released = release_orphan_private_gateway_ports(
            reg,
            port=19555,
            confirmed_by="ops",
            release_reason="instance removed",
            listener_check=lambda _h, _p: "closed",
        )
        assert [r["instance_id"] for r in released] == ["deleted-app"]
        assert _load_private_gateway_ports(reg) == {}
    finally:
        reg.close()
    after = preview_port_migration(ws, listeners=[], host_reservations=[])
    assert not any("orphan_dedicated_port" in b for b in after["blockers"])


@pytest.mark.parametrize(
    ("instance_id", "socket_state", "message"),
    [("deleted-app", "open", "仍未核实关闭"), ("demo", "closed", "没有已删除实例")],
)
def test_bug1643_release_orphan_refuses_unsafe_cases(
    tmp_path: Path, instance_id: str, socket_state: str, message: str
) -> None:
    _ws, reg = _seed_orphan(tmp_path, instance_id=instance_id)
    try:
        with pytest.raises(RouteConflictError, match=message):
            release_orphan_private_gateway_ports(
                reg,
                port=19555,
                confirmed_by="ops",
                release_reason="cleanup",
                listener_check=lambda _h, _p: socket_state,
            )
        assert len(_load_private_gateway_ports(reg)) == 1
    finally:
        reg.close()


def test_bug1643_cli_requires_confirm_then_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _seed_orphan(tmp_path)
    reg.close()
    monkeypatch.setattr(
        "local_webpage_access.visibility_apply.listener_socket_state",
        lambda _h, _p: "closed",
    )
    args = [
        "--workspace", str(ws.root), "access", "release-orphan-port",
        "--port", "19555", "--confirmed-by", "ops", "--reason", "cleanup",
    ]
    refused = CliRunner().invoke(app, args)
    assert refused.exit_code != 0
    done = CliRunner().invoke(app, [*args, "--confirm"])
    assert done.exit_code == 0, done.output
    assert "19555" in done.output


# ---- BUG-1627：缺 Caddy 的阻断提示给出可执行出路 -------------------------------


def test_bug1627_blocked_reason_names_builtin_switch(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    decision = decide_gateway_backend(load_config(ws), workspace_root=ws.root, caddy_bin=False)
    assert decision.blocked
    assert "lwa gateway switch builtin" in json.dumps(
        [getattr(decision, "blocked_reason", None), list(decision.steps)], ensure_ascii=False
    )
