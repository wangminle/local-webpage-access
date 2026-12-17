"""W04.07 / G1：工作区与外部 Caddy 的进程/配置/管理接口/数据隔离测试。

测试只启动临时随机端口、临时数据目录的隔离 Caddy，绝不触碰生产 Caddy 或
系统 Caddy admin 端口。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from local_webpage_access.config import Config, PortPool, load_config, new_workspace_config_text
from local_webpage_access.paths import Workspace
from local_webpage_access.static_gateway import StaticGateway, caddy_spawn_env
from local_webpage_access.visibility_apply import (
    GatewayIsolationError,
    apply_route_plan,
    assert_workspace_gateway_owned,
)
from local_webpage_access.visibility_policy import default_workspace_visibility
from local_webpage_access.visibility_routes import (
    compile_route_plan,
    render_plan_config,
)
import local_webpage_access.visibility_apply as apply_mod


def _entry(entry_id: str, **overrides) -> dict:
    base = dict(
        entry_id=entry_id,
        workspace_id="ws-x12",
        scope="private",
        access_mode="tailscale",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=18080,
        protocol="http",
        upstream_host="127.0.0.1",
        upstream_port=21001,
        instance_id="app-a",
        instance_identity="id-a",
        policy_revision=1,
        route_version=1,
        aliases=("alpha",),
    )
    base.update(overrides)
    return base


class FakeGateway:
    def __init__(self, root: Path, owner: dict) -> None:
        self.ws = Workspace(root)
        self.ws.ensure_workspace_dirs()
        self.owner = owner
        self.config = Config(
            staticGateway="caddy",
            portPool=PortPool(start=23000, end=23050),
            visibility=default_workspace_visibility(),
        )
        self.main_config_path = lambda: self.ws.static_gateway / "Caddyfile"

    def detect_backend(self) -> str:
        return "caddy"

    def inspect_caddy_owner(self) -> dict:
        return dict(self.owner)

    def _admin_base_url(self) -> str:
        return "http://127.0.0.1:19888"


def test_foreign_or_unknown_caddy_ownership_stops_operation(tmp_path: Path) -> None:
    plan = compile_route_plan("ws-x12", [_entry("app-a")])
    for owner, match in (
        ("system_caddy", "system_caddy"),
        ("foreign_process", "外来进程"),
        ("unknown", "未知"),
    ):
        gw = FakeGateway(
            tmp_path / owner,
            {
                "owner": owner,
                "workspace_match": False,
                "admin_alive": True,
                "pid": 12345,
            },
        )
        main = gw.main_config_path()
        main.parent.mkdir(parents=True, exist_ok=True)
        main.write_text("external-config\n", encoding="utf-8")
        with pytest.raises(GatewayIsolationError):
            assert_workspace_gateway_owned(gw)
        with pytest.raises(GatewayIsolationError):
            apply_route_plan(
                gw,
                plan,
                validator=lambda path, text: True,
                reloader=lambda: (True, ""),
                runtime_config_loader=lambda: {"digest": plan.digest()},
                listener_verifier=lambda p: True,
            )
        # 外部配置与目标工作区文件均未被改写
        assert main.read_text(encoding="utf-8") == "external-config\n"
        assert not (main.with_name("Caddyfile.candidate")).exists()


def test_pid_cmdline_must_match_workspace_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = FakeGateway(
        tmp_path / "ws",
        {
            "owner": "lwa_service_user",
            "workspace_match": True,
            "admin_alive": True,
            "pid": 4242,
            "process_user": "tester",
        },
    )
    monkeypatch.setattr(
        apply_mod, "_pid_cmdline", lambda pid: "/usr/bin/caddy run --config /other/Caddyfile"
    )
    with pytest.raises(GatewayIsolationError, match="不是目标工作区"):
        assert_workspace_gateway_owned(gw)
    monkeypatch.setattr(
        apply_mod,
        "_pid_cmdline",
        lambda pid: f"/usr/bin/caddy run --config {gw.ws.root}/static-gateway/Caddyfile",
    )
    assert assert_workspace_gateway_owned(gw)["owner"] == "lwa_service_user"


def test_workspace_paths_admin_port_and_data_dir_are_isolated(tmp_path: Path) -> None:
    ws1 = Workspace(tmp_path / "ws1")
    ws2 = Workspace(tmp_path / "ws2")
    for ws in (ws1, ws2):
        ws.ensure_workspace_dirs()
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    # 显式登记不同 admin 端口，核对管理接口与配置文件完全隔离
    ws1.run.mkdir(parents=True, exist_ok=True)
    ws2.run.mkdir(parents=True, exist_ok=True)
    (ws1.run / "admin-port").write_text("19401\n", encoding="utf-8")
    (ws2.run / "admin-port").write_text("19402\n", encoding="utf-8")
    gw1 = StaticGateway(ws1, load_config(ws1))
    gw2 = StaticGateway(ws2, load_config(ws2))
    assert gw1._admin_base_url() == "http://127.0.0.1:19401"
    assert gw2._admin_base_url() == "http://127.0.0.1:19402"
    assert gw1.main_config_path() != gw2.main_config_path()
    env1 = caddy_spawn_env(ws1)
    env2 = caddy_spawn_env(ws2)
    assert env1.get("XDG_DATA_HOME") and env1["XDG_DATA_HOME"] != env2.get("XDG_DATA_HOME")
    assert str(ws1.root) in env1["XDG_DATA_HOME"]
    assert str(ws2.root) in env2["XDG_DATA_HOME"]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _MarkedHandler(BaseHTTPRequestHandler):
    marker = "APP_A_OK"

    def do_GET(self) -> None:  # noqa: N802
        body = f"<html>{self.marker}:{self.path}</html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # noqa: A002
        return


def _start_upstream(marker: str) -> tuple[ThreadingHTTPServer, int]:
    class Handler(_MarkedHandler):
        pass

    Handler.marker = marker
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def _wait_url(url: str, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5) as response:
                if response.status == 200:
                    return
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    raise AssertionError(f"timeout waiting for {url}")


def _http_get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_g1_real_isolated_caddy_compares_plan_runtime_and_positive_negative_access(
    tmp_path: Path,
) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口，不使用生产 admin 开关")
    upstream, upstream_port = _start_upstream("APP_A_OK")
    caddy_proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port = _free_port()
        gateway_port = _free_port()
        management_port = _free_port()
        management_upstream = _free_port()
        while len({admin_port, gateway_port, management_port, management_upstream}) < 4:
            admin_port = _free_port()
        ws_root = tmp_path / "isolated-ws"
        ws = Workspace(ws_root)
        ws.ensure_workspace_dirs()
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        main = ws.static_gateway / "Caddyfile"
        main.parent.mkdir(parents=True, exist_ok=True)
        plan = compile_route_plan(
            "ws-x12",
            [
                _entry(
                    "management",
                    scope="management",
                    access_mode="local",
                    listen_port=management_port,
                    upstream_port=management_upstream,
                    instance_id=None,
                    instance_identity=None,
                    aliases=(),
                    source="workspace.management",
                ),
                _entry(
                    "app-a:alpha",
                    listen_port=gateway_port,
                    upstream_port=upstream_port,
                ),
            ],
        )
        main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")

        data_dir = tmp_path / "caddy-data"
        config_dir = tmp_path / "caddy-config"
        env = dict(os.environ)
        env.update(
            {
                "HOME": str(tmp_path),
                "XDG_DATA_HOME": str(data_dir),
                "XDG_CONFIG_HOME": str(config_dir),
            }
        )
        caddy_proc = subprocess.Popen(
            ["caddy", "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
        )
        _wait_url(f"http://127.0.0.1:{admin_port}/config/")

        # X12：核对进程命令行、配置文件、admin 端口、数据目录均属于隔离工作区。
        cmdline = Path(f"/proc/{caddy_proc.pid}/cmdline")
        proc_text = (
            cmdline.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            if cmdline.is_file()
            else subprocess.run(
                ["ps", "-p", str(caddy_proc.pid), "-o", "command="],
                capture_output=True,
                text=True,
                check=False,
            ).stdout
        )
        assert str(main) in proc_text
        assert main.read_text(encoding="utf-8").startswith("{")

        class RealIsolatedGateway:
            def __init__(self) -> None:
                self.ws = ws
                self.config = load_config(ws)
                self.main_config_path = lambda: main

            def detect_backend(self) -> str:
                return "caddy"

            def inspect_caddy_owner(self) -> dict:
                return {
                    "owner": "lwa_service_user",
                    "workspace_match": True,
                    "admin_alive": True,
                    "pid": caddy_proc.pid,
                    "process_user": os.environ.get("USER"),
                }

            def _admin_base_url(self) -> str:
                return f"http://127.0.0.1:{admin_port}"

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

        gateway = RealIsolatedGateway()
        result = apply_route_plan(
            gateway,
            plan,
            admin_port=admin_port,
            access_log=ws.logs / "static-access.log",
            caddy_bin="caddy",
            runtime_config_loader=lambda: json.loads(
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2)
                .read()
                .decode("utf-8")
            ),
            target_probes=[
                {
                    "url": f"http://127.0.0.1:{gateway_port}/alpha/",
                    "expected_status": 200,
                    "marker": "APP_A_OK",
                }
            ],
        )
        assert result["ok"] is True
        assert result["runtimeVerified"] is True
        # 正向：别名命中目标实例；负向：未命中路径 404、错误前缀不串站
        status, body = _http_get(f"http://127.0.0.1:{gateway_port}/alpha/")
        assert status == 200 and "APP_A_OK" in body
        status, body = _http_get(f"http://127.0.0.1:{gateway_port}/alphax/")
        assert status == 404
        status, body = _http_get(f"http://127.0.0.1:{gateway_port}/alpha")
        assert status == 200 and "APP_A_OK" in body
        # 管理入口独立监听且不挂应用别名
        status, _ = _http_get(f"http://127.0.0.1:{management_port}/alpha/")
        assert status in (500, 502, 503, 504)
        # 运行配置与计划摘要一致
        loaded = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2)
            .read()
            .decode("utf-8")
        )
        assert str(gateway_port) in json.dumps(loaded)
        assert str(upstream_port) in json.dumps(loaded)
    finally:
        if caddy_proc is not None:
            caddy_proc.terminate()
            try:
                caddy_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                caddy_proc.kill()
        upstream.shutdown()
        upstream.server_close()
