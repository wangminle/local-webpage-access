"""第四轮验收剩余 5 项缺陷回归：回滚条件、路由渲染/TLS、真实停用链路、builtin 回滚、旧库保护。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from local_webpage_access.config import Config, PortPool, new_workspace_config_text
from local_webpage_access.init_workspace import init_workspace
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
from local_webpage_access.registry.connection import get_schema_version
from local_webpage_access.visibility_apply import (
    _probes_for_plan,
    runtime_config_matches,
    state_path,
)
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import (
    ApplicationDefaultPolicy,
    InstanceVisibilityPolicy,
    ManagementPolicy,
    WorkspaceVisibilityPolicy,
    default_workspace_visibility,
)
from local_webpage_access.visibility_routes import (
    compile_route_plan,
    compile_workspace_routes_from_state,
    render_plan_config,
    write_route_manifest,
)
from local_webpage_access.visibility_store import ensure_instance_identity, set_instance_policy
from tests.scripts._helpers import make_container_manifest

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
@pytest.fixture(autouse=True)
def _isolated_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


def _free_port() -> int:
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
        **overrides,
    }


class _FakeStatic:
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

    gw = _FakeStatic(tmp_path / "ws")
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


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_round4_rendered_routes_adapt_for_local_management_and_private_https(
    tmp_path: Path,
) -> None:
    def _adapt(entries: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        plan = compile_route_plan("ws", entries)
        text = render_plan_config(plan)
        caddyfile = tmp_path / f"Caddyfile-{len(text)}"
        caddyfile.write_text(text, encoding="utf-8")
        adapted = subprocess.run(
            ["caddy", "adapt", "--config", str(caddyfile), "--adapter", "caddyfile"],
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


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_round4_real_isolated_caddy_rendering_behaviors(tmp_path: Path) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    upstream, upstream_port = _start_upstream()
    proc: subprocess.Popen[bytes] | None = None
    try:
        ports: set[int] = set()
        while len(ports) < 4:
            ports.add(_free_port())
        admin_port, local_port, private_port, management_port = sorted(ports)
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
            ["caddy", "run", "--config", str(main), "--adapter", "caddyfile"],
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
                status, body = _get(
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


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b'{"ok": true}' if self.path == "/api/health" else b"UPSTREAM_OK"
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
        (docker_dir / "compose.yaml").write_text("services:\n  app:\n    image: current\n")
        (docker_dir / "Dockerfile").write_text("FROM x\n")
        (docker_dir / ".env").write_text("A=1\n")
        b1 = reg.add_build("demo", status="running")
        reg.finish_build(b1, status="success")
        snap = docker_dir / "builds" / str(b1)
        snap.mkdir(parents=True)
        (snap / "compose.yaml").write_text("services:\n  app:\n    image: old\n")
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
        assert get_schema_version(other.conn) == 9
    finally:
        other.close()
