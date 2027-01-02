"""W12 独立审查补充证据：真实隔离网关、平台范围与跨入口回归。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from local_webpage_access.paths import Workspace
from local_webpage_access.visibility_routes import (
    RouteConflictError,
    compile_route_plan,
    render_plan_config,
)
from tests.scripts._caddy import caddy_binary, isolated_adapter_binary, requires_caddy


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _nearby_port(port: int, offset: int = 1) -> int:
    """返回不与 ``port`` 冲突且不越界（1..65535）的端口号。"""
    candidate = port + offset
    if 1 <= candidate <= 65535:
        return candidate
    candidate = port - offset
    if 1 <= candidate <= 65535:
        return candidate
    raise AssertionError(f"无法为端口 {port} 选择相邻端口")


def _distinct_ports(count: int, max_attempts: int = 50) -> list[int]:
    ports: list[int] = []
    for _ in range(max_attempts):
        port = _free_port()
        if port not in ports:
            ports.append(port)
        if len(ports) == count:
            return ports
    raise AssertionError(f"无法分配 {count} 个互异端口：{ports}")


def _start_marker_server(marker: str) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = f"{marker}:{self.path}".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def _request(url: str, *, host: str | None = None, timeout: float = 3.0) -> tuple[int, str]:
    headers = {"Host": host} if host else {}
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _wait_admin(port: int, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/config/", timeout=0.5).read()
            return
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    raise AssertionError("隔离 Caddy admin 未就绪")


def _run_caddy_plan(
    tmp_path: Path,
    plan,
    *,
    admin_port: int,
    binary: str,
) -> tuple[subprocess.Popen[bytes], dict[str, str], Path]:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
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
        stderr=subprocess.DEVNULL,
        env=env,
    )
    return proc, env, main


def _stop_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@requires_caddy
def test_a04_a05_real_isolated_caddy_public_dedicated_port_only_public_host(
    tmp_path: Path,
) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    binary = caddy_binary()
    assert binary is not None
    public_srv, public_up = _start_marker_server("PUBLIC_ONLY")
    private_srv, private_up = _start_marker_server("PRIVATE_ONLY")
    mgmt_srv, mgmt_up = _start_marker_server("MGMT_ONLY")
    proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port, pub_port, priv_port, mgmt_port = _distinct_ports(4)
        plan = compile_route_plan(
            "ws-a04-a05",
            [
                {
                    "entry_id": "public:demo",
                    "scope": "public",
                    "access_mode": "loopback",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": pub_port,
                    "protocol": "http",
                    "upstream_port": public_up,
                    "instance_id": "demo",
                    "instance_identity": "id-demo",
                    "hosts": ("public.example",),
                },
                {
                    "entry_id": "private:lan:demo",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": priv_port,
                    "protocol": "http",
                    "upstream_port": private_up,
                    "instance_id": "demo",
                    "instance_identity": "id-demo",
                    "aliases": ("private-app",),
                    "allowed_sources": ("127.0.0.0/8",),
                },
                {
                    "entry_id": "management",
                    "scope": "management",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": mgmt_port,
                    "protocol": "http",
                    "upstream_port": mgmt_up,
                    "hosts": ("admin.example",),
                    "allowed_sources": ("127.0.0.0/8",),
                },
            ],
        )
        proc, _env, _main = _run_caddy_plan(
            tmp_path, plan, admin_port=admin_port, binary=binary
        )
        _wait_admin(admin_port)

        # 公网专用入口：仅声明的公开 Host 命中公开上游内容。
        status, body = _request(
            f"http://127.0.0.1:{pub_port}/anything", host="public.example"
        )
        assert status == 200 and "PUBLIC_ONLY" in body
        assert "PRIVATE_ONLY" not in body and "MGMT_ONLY" not in body
        # 私有/管理 Host 指向公网端口不能串到私有或管理内容。
        for host in ("private.example", "admin.example", "127.0.0.1"):
            status, body = _request(
                f"http://127.0.0.1:{pub_port}/private-app/", host=host
            )
            assert status == 404, (host, status, body)
            assert "PRIVATE_ONLY" not in body and "MGMT_ONLY" not in body

        # 私网入口只提供私有路由；管理入口只提供管理上游，错误 Host 被拒。
        status, body = _request(
            f"http://127.0.0.1:{priv_port}/private-app/", host="private.example"
        )
        assert status == 200 and "PRIVATE_ONLY" in body
        assert "PUBLIC_ONLY" not in body and "MGMT_ONLY" not in body
        status, _ = _request(f"http://127.0.0.1:{priv_port}/", host="private.example")
        assert status == 404
        status, body = _request(f"http://127.0.0.1:{mgmt_port}/", host="admin.example")
        assert status == 200 and "MGMT_ONLY" in body
        assert "PUBLIC_ONLY" not in body and "PRIVATE_ONLY" not in body
        status, body = _request(f"http://127.0.0.1:{mgmt_port}/", host="public.example")
        assert status == 403, (status, body)
        assert "PUBLIC_ONLY" not in body and "MGMT_ONLY" not in body
    finally:
        _stop_proc(proc)
        for server in (public_srv, private_srv, mgmt_srv):
            server.shutdown()
            server.server_close()


@requires_caddy
def test_a20_real_isolated_caddy_two_root_path_apps_keep_content_and_loopback(
    tmp_path: Path,
) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    binary = caddy_binary()
    assert binary is not None
    # 同监听两个无别名根路径应用被路由校验拒绝，避免串站。
    with pytest.raises(RouteConflictError, match="无别名根路径"):
        compile_route_plan(
            "ws-dup",
            [
                {
                    "entry_id": "private:lan:a",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 41900,
                    "protocol": "http",
                    "upstream_port": 18001,
                    "instance_id": "a",
                    "instance_identity": "id-a",
                    "allowed_sources": ("127.0.0.0/8",),
                },
                {
                    "entry_id": "private:lan:b",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 41900,
                    "protocol": "http",
                    "upstream_port": 18002,
                    "instance_id": "b",
                    "instance_identity": "id-b",
                    "allowed_sources": ("127.0.0.0/8",),
                },
            ],
        )
    srv_a, up_a = _start_marker_server("ROOT_APP_A")
    srv_b, up_b = _start_marker_server("ROOT_APP_B")
    proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port, port_a, port_b = _distinct_ports(3)
        plan = compile_route_plan(
            "ws-a20",
            [
                {
                    "entry_id": "private:lan:a",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": port_a,
                    "protocol": "http",
                    "upstream_port": up_a,
                    "instance_id": "a",
                    "instance_identity": "id-a",
                    "allowed_sources": ("127.0.0.0/8",),
                },
                {
                    "entry_id": "private:lan:b",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": port_b,
                    "protocol": "http",
                    "upstream_port": up_b,
                    "instance_id": "b",
                    "instance_identity": "id-b",
                    "allowed_sources": ("127.0.0.0/8",),
                },
            ],
        )
        assert {r.listen_port for r in plan.by_scope("private")} == {port_a, port_b}
        proc, _env, _main = _run_caddy_plan(
            tmp_path, plan, admin_port=admin_port, binary=binary
        )
        _wait_admin(admin_port)
        loaded = json.loads(
            urllib.request.urlopen(
                f"http://127.0.0.1:{admin_port}/config/", timeout=2
            ).read()
        )
        serialized = json.dumps(loaded)
        assert f"127.0.0.1:{up_a}" in serialized and f"127.0.0.1:{up_b}" in serialized

        for port, marker, other in (
            (port_a, "ROOT_APP_A", "ROOT_APP_B"),
            (port_b, "ROOT_APP_B", "ROOT_APP_A"),
        ):
            status, body = _request(f"http://127.0.0.1:{port}/")
            assert status == 200 and marker in body and other not in body
            status, body = _request(f"http://127.0.0.1:{port}/deep/path?x=1")
            assert status == 200 and marker in body and other not in body
            # 错误 Host 不能把根路径切到另一应用。
            status, body = _request(
                f"http://127.0.0.1:{port}/", host="other-app.example"
            )
            assert status == 200 and marker in body and other not in body
    finally:
        _stop_proc(proc)
        for server in (srv_a, srv_b):
            server.shutdown()
            server.server_close()


def test_x09_tailscale_platform_matrix_matches_w00_report_and_rejects_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_webpage_access import tailscale_network, visibility_sources
    from local_webpage_access.platform_detect import PLATFORM_LINUX, PLATFORM_MACOS

    # 基准来自已脱敏的实测摘要，干净检出也能核对；本机有原件时另验指纹。
    fixture = Path("tests/fixtures/visibility_samples/tailscale-platforms.json")
    baseline = json.loads(fixture.read_text(encoding="utf-8"))
    assert baseline["environments"]["Ubuntu"]["version"].startswith("24.04.")
    assert "macOS" in baseline["environments"]
    assert "WSL2 NAT/mirrored" in baseline["results"]["unverified"]
    assert any("userspace" in item for item in baseline["results"]["unsupported_in_first_version"])
    assert visibility_sources.SUPPORTED_TAILSCALE_PLATFORMS == {
        "darwin",
        PLATFORM_MACOS,
    }
    # 仅 Ubuntu 24.04.x 有 W00 实测证据；不能因单个发行版就放行所有 Linux。
    monkeypatch.setattr(
        visibility_sources,
        "_read_os_release",
        lambda: {"ID": "ubuntu", "VERSION_ID": "24.04"},
    )
    online = {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "reason": "",
        "interfaceVerified": True,
    }
    for platform in ("darwin", PLATFORM_MACOS, PLATFORM_LINUX):
        decision = visibility_sources.tailscale_path_evidence(online, platform=platform)
        assert decision.allowed is True, decision
    assert visibility_sources.tailscale_path_evidence(
        online, platform=PLATFORM_LINUX, distro_id="ubuntu", distro_version="24.04.3"
    ).allowed is True
    for distro_id, distro_version in (
        ("debian", "12"),
        ("fedora", "40"),
        ("ubuntu", "22.04"),
        ("arch", ""),
        ("", ""),
    ):
        denied = visibility_sources.tailscale_path_evidence(
            online,
            platform=PLATFORM_LINUX,
            distro_id=distro_id,
            distro_version=distro_version,
        )
        assert denied.allowed is False, (distro_id, distro_version)
        assert denied.code == "tailscale_path_unverified"
    # W00 报告保留未验组合：WSL、user-space、容器/未知路径与其他平台必须拒绝。
    for kwargs in (
        {"platform": "wsl", "snapshot": online},
        {"platform": "linux", "snapshot": online, "wsl": True},
        {"platform": "linux", "snapshot": {**online, "runtimePath": "wsl"}},
        {"platform": "linux", "snapshot": {**online, "userSpace": True}},
        {"platform": "linux", "snapshot": online, "runtime_path": "user_space"},
        {"platform": "linux", "snapshot": {**online, "container": True}},
        {"platform": "win32", "snapshot": online},
        {"platform": "freebsd", "snapshot": online},
    ):
        snapshot = kwargs.pop("snapshot")
        decision = visibility_sources.tailscale_path_evidence(snapshot, **kwargs)
        assert decision.allowed is False
        assert decision.code == "tailscale_path_unverified"
    # 控制面离线/超时/陈旧、无地址、非 Tailscale 地址均不能作为当前证据。
    monkeypatch.setattr(tailscale_network, "cached_tls_snapshot", lambda: None)
    for snapshot, code in (
        ({"available": False, "state": "Stopped", "reason": "not_connected"}, "tailscale_offline"),
        ({**online, "reason": "timeout"}, "tailscale_evidence_invalid"),
        ({**online, "state": "stale"}, "tailscale_evidence_invalid"),
        ({**online, "ipv4": "192.168.1.9"}, "tailscale_evidence_invalid"),
        ({**online, "ipv4": None}, "tailscale_evidence_invalid"),
        (None, "tailscale_evidence_missing"),
    ):
        decision = visibility_sources.tailscale_path_evidence(
            snapshot, platform="linux", distro_id="ubuntu", distro_version="24.04"
        )
        assert decision.allowed is False and decision.code == code
    # 失效证据导致仅对应 scope 被撤销，LAN 路径保留且本机回环不关。
    fp_online = visibility_sources.lan_candidate_evidence(
        [
            {
                "interface": "eth0",
                "address": "192.168.1.10",
                "prefixlen": 24,
                "network": "192.168.1.0/24",
                "trusted": True,
            }
        ]
    )
    reconciled = visibility_sources.reconcile_private_routes(
        ["lan", "tailscale"],
        networks=["192.168.1.0/24"],
        lan_candidates=fp_online,
        tailscale_snapshot={**online, "userSpace": True},
        platform="linux",
        distro_id="ubuntu",
        distro_version="24.04",
    )
    assert reconciled["activeScopes"] == ["lan"]
    assert reconciled["revokedScopes"] == ["tailscale"]
    assert reconciled["invalidReasons"]["tailscale"] == "tailscale_path_unverified"
    assert reconciled["localRecoveryRetained"] is True


def test_w12_distinct_port_helpers_fail_bounded_when_ports_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.scripts import test_visibility_gateway as gw_mod
    from tests.scripts import test_visibility_private as priv_mod

    seq = iter([50001, 50002, 50002, 50003, 50003, 50004])
    monkeypatch.setattr(priv_mod, "_free_port", lambda: next(seq))
    assert priv_mod._distinct_free_ports(3) == [50001, 50002, 50003]

    monkeypatch.setattr(priv_mod, "_free_port", lambda: 50001)
    with pytest.raises(AssertionError, match="互异端口"):
        priv_mod._distinct_free_ports(2, max_attempts=5)

    calls = {"n": 0}
    values = [51001, 51002, 51002, 51003, 51003, 51004]

    def fake_gw_port() -> int:
        idx = min(calls["n"], len(values) - 1)
        calls["n"] += 1
        return values[idx]

    monkeypatch.setattr(gw_mod, "_free_port", fake_gw_port)
    assert gw_mod._distinct_free_ports__visibility_isolated(3) == [51001, 51002, 51003]
    monkeypatch.setattr(gw_mod, "_free_port", lambda: 51001)
    with pytest.raises(AssertionError, match="互异端口"):
        gw_mod._distinct_free_ports__visibility_isolated(2, max_attempts=5)


def test_bug1426_caddy_binary_honors_lwa_test_caddy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.scripts import _caddy

    fake = tmp_path / "caddy-custom"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("LWA_TEST_CADDY", str(fake))
    monkeypatch.setattr(_caddy.shutil, "which", lambda _name: None)
    assert _caddy.caddy_binary() == str(fake)
    monkeypatch.setenv("LWA_TEST_CADDY", str(tmp_path / "missing"))
    assert _caddy.caddy_binary() is None


def test_bug1424_browser_helper_strict_mode_fails_instead_of_skipping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.scripts import _browser

    class FakeChromium:
        def launch(self, **_kwargs):
            raise RuntimeError("Chromium distribution 'chrome' is not found at /missing")

    class FakePlaywright:
        chromium = FakeChromium()

    monkeypatch.setenv("LWA_GATE_REQUIRE_PLAYWRIGHT", "1")
    with pytest.raises(BaseException) as strict_exc:
        _browser.launch_chrome(FakePlaywright())
    # pytest.fail 抛 Failed（继承自 BaseException）
    assert strict_exc.value.__class__.__name__ == "Failed"

    monkeypatch.setenv("LWA_GATE_REQUIRE_PLAYWRIGHT", "0")
    with pytest.raises(BaseException) as skip_exc:
        _browser.launch_chrome(FakePlaywright())
    assert skip_exc.value.__class__.__name__ == "Skipped"


def test_bug1424_browser_helper_does_not_swallow_other_launch_errors() -> None:
    from tests.scripts import _browser

    class FakeChromium:
        def launch(self, **_kwargs):
            raise RuntimeError("browser crashed while opening page: page logic bug")

    class FakePlaywright:
        chromium = FakeChromium()

    # 非“缺少 Chrome channel”的错误必须原样抛出，不能被当成环境跳过。
    assert _browser.is_missing_chrome_error(
        RuntimeError("browser crashed while opening page: page logic bug")
    ) is False
    with pytest.raises(RuntimeError, match="page logic bug"):
        _browser.launch_chrome(FakePlaywright())


def test_bug1423_gate_serial_and_missing_xdist_are_bash32_safe(tmp_path: Path) -> None:
    gate = Path("tests/gate.sh")
    text = gate.read_text(encoding="utf-8")
    assert 'LWA_GATE_JOBS=${JOBS}' in text
    assert '${#PYTEST_PAR[@]}' in text
    # 在临时目录放一个不提供 xdist 的假解释器，仍能走到 pytest 步骤且不因空数组退出。
    fake_py = tmp_path / "fake-python"
    marker = tmp_path / "ran.txt"
    fake_py.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then\n'
        '  case "$2" in\n'
        '    *version_info*) exit 0;;\n'
        '    *import\\ xdist*) exit 1;;\n'
        '    *import\\ playwright*) exit 1;;\n'
        '    *import\\ sys*) exit 0;;\n'
        '  esac\n'
        'fi\n'
        'echo "$@" >> "' + str(marker) + '"\n'
        'exit 0\n',
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    # 伪造 git diff --check 成功：在临时仓库执行门禁。
    ws = tmp_path / "repo"
    (ws / "tests").mkdir(parents=True)
    (ws / "tests" / "gate.sh").write_text(text, encoding="utf-8")
    (ws / "tests" / "scripts").mkdir()
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=ws, check=True
    )
    subprocess.run(["git", "config", "user.name", "test"], cwd=ws, check=True)
    (ws / "tracked.txt").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=ws, check=True)
    for jobs in ("0", "1", "2"):
        env = dict(os.environ)
        env.update(
            {
                "LWA_GATE_PYTHON": str(fake_py),
                "LWA_GATE_JOBS": jobs,
                "LWA_GATE_REQUIRE_PLAYWRIGHT": "0",
                "LWA_TEST_CADDY": str(tmp_path / "custom caddy"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
        )
        proc = subprocess.run(
            ["bash", "tests/gate.sh", "-k", "dummy"],
            cwd=ws,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "custom caddy" in proc.stdout
        assert ("pytest 串行执行" if jobs == "2" else "gate: pytest 串行") in proc.stdout
        assert "unbound variable" not in proc.stderr
    assert marker.is_file()
    logged = marker.read_text(encoding="utf-8")
    assert "-m pytest" in logged and "-k dummy" in logged


def test_bug1424_gate_strict_playwright_preflight_blocks_missing_chrome(tmp_path: Path) -> None:
    gate = Path("tests/gate.sh")
    text = gate.read_text(encoding="utf-8")
    fake_py = tmp_path / "fake-python"
    marker = tmp_path / "pytest-ran.txt"
    fake_py.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-" ]; then\n'
        '  cat >/dev/null\n'
        '  if [ "${FAKE_CHROME_OK:-0}" = "1" ]; then exit 0; fi\n'
        '  echo "simulated chrome missing" >&2\n'
        '  exit 1\n'
        "fi\n"
        'if [ "$1" = "-c" ]; then\n'
        '  case "$2" in\n'
        '    *import\\ playwright*) exit 0;;\n'
        '    *import\\ xdist*) exit 1;;\n'
        '    *import\\ sys*) exit 0;;\n'
        '  esac\n'
        "  exit 0\n"
        "fi\n"
        'echo "$@" >> "' + str(marker) + '"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    ws = tmp_path / "repo"
    (ws / "tests").mkdir(parents=True)
    (ws / "tests" / "gate.sh").write_text(text, encoding="utf-8")
    (ws / "tests" / "scripts").mkdir()
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=ws, check=True
    )
    subprocess.run(["git", "config", "user.name", "test"], cwd=ws, check=True)
    (ws / "tracked.txt").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=ws, check=True)
    base_env = dict(os.environ)
    base_env.update(
        {
            "LWA_GATE_PYTHON": str(fake_py),
            "LWA_GATE_JOBS": "0",
            "LWA_GATE_REQUIRE_PLAYWRIGHT": "1",
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
    )
    blocked = subprocess.run(
        ["bash", "tests/gate.sh", "-k", "dummy"],
        cwd=ws,
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert "阻断门禁" in blocked.stderr
    assert not marker.exists(), "严格预检失败后不得继续执行 pytest"
    ok_env = dict(base_env)
    ok_env["FAKE_CHROME_OK"] = "1"
    passed = subprocess.run(
        ["bash", "tests/gate.sh", "-k", "dummy"],
        cwd=ws,
        env=ok_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert "已确认 Chrome 可启动" in passed.stdout
    assert marker.is_file() and "-m pytest" in marker.read_text(encoding="utf-8")


# ---- A07：出口已激活时 inbox 声明 public 不改变授权或路由 --------------------


def test_a07_enabled_outlet_inbox_public_claim_keeps_existing_and_new_routes_private(
    workspace: Workspace, registry, tmp_path: Path
) -> None:
    import zipfile

    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access.config import Config, PortPool, new_workspace_config_text
    from local_webpage_access.config_edit import save_workspace_visibility
    from local_webpage_access.importer import Importer
    from local_webpage_access.visibility_policy import (
        ApplicationDefaultPolicy,
        OutletPolicy,
        WorkspaceVisibilityPolicy,
    )
    from local_webpage_access.visibility_routes import compile_workspace_routes_from_state
    from local_webpage_access.visibility_store import get_instance_state, list_grants

    workspace.config_path.write_text(
        new_workspace_config_text(static_gateway="caddy"), encoding="utf-8"
    )
    visibility = WorkspaceVisibilityPolicy(
        applicationDefault=ApplicationDefaultPolicy(private=["lan"]),
        outlet=OutletPolicy(enabled=True),
    )
    save_workspace_visibility(workspace, visibility)
    config = Config(
        staticGateway="caddy",
        portPool=PortPool(start=21600, end=21640),
        visibility=visibility,
    )

    def _zip(name: str, files: dict[str, str]) -> Path:
        path = tmp_path / name
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for member, content in files.items():
                zf.writestr(member, content)
        return path

    importer = Importer(workspace, config, registry)
    blog = importer.import_zip(
        _zip("blog.zip", {"index.html": "<h1>BLOG_ALREADY_RUNNING</h1>"}),
        name="blog",
    )
    assert blog.instance_id == "blog"
    before_state = get_instance_state(registry, "blog")
    before_grants = list_grants(registry, instance_id="blog")
    lan_evidence = [
        {
            "interface": "eth0",
            "address": "192.168.1.10",
            "prefixlen": 24,
            "network": "192.168.1.0/24",
            "trusted": True,
        }
    ]
    before_plan = compile_workspace_routes_from_state(
        workspace, config, registry, lan_evidence=lan_evidence
    )
    before_blog_routes = [
        route.canonical() for route in before_plan.routes if route.instance_id == "blog"
    ]
    assert before_state["private_scope"] == ["lan"]
    assert before_state["public_mode"] is None
    assert [g["scope"] for g in before_grants] == ["lan"]
    assert before_plan.by_scope("public") == []

    # inbox 包显式声明 public：出口虽已激活，仍只生成默认私网授权与私网路由。
    inbox_zip = _zip(
        "claimed.zip",
        {
            "readme.txt": "unknown",
            "package.json": json.dumps(
                {
                    "lwa": {"visibility": {"private": [], "public": {"mode": "direct"}}},
                    "visibility": {"public": {"mode": "direct"}},
                }
            ),
        },
    )
    summary = daemon_mod.process_zip(workspace, config, registry, inbox_zip)
    new_id = str(summary["instance_id"])
    new_state = get_instance_state(registry, new_id)
    assert new_state["private_scope"] == ["lan"]
    assert new_state["public_mode"] is None
    assert [g["scope"] for g in list_grants(registry, instance_id=new_id)] == ["lan"]
    events = registry.list_events(new_id)
    assert any("忽略包内声明" in str(e.get("message")) for e in events)

    after_state = get_instance_state(registry, "blog")
    assert after_state["private_scope"] == before_state["private_scope"]
    assert after_state["public_mode"] is None
    assert [g["scope"] for g in list_grants(registry, instance_id="blog")] == ["lan"]
    after_plan = compile_workspace_routes_from_state(
        workspace, config, registry, lan_evidence=lan_evidence
    )
    assert after_plan.by_scope("public") == []
    after_blog_routes = [
        route.canonical() for route in after_plan.routes if route.instance_id == "blog"
    ]
    assert after_blog_routes == before_blog_routes


# ---- A13 / A19：Tailscale 地址变化、离线恢复与同实例逐条撤回 ------------------


def _seed_dual_private(tmp_path: Path):
    from local_webpage_access.config import Config, PortPool, new_workspace_config_text
    from local_webpage_access.config_edit import save_workspace_visibility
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
    from local_webpage_access.visibility_policy import (
        ApplicationDefaultPolicy,
        InstanceVisibilityPolicy,
        ManagementPolicy,
        WorkspaceVisibilityPolicy,
    )
    from local_webpage_access.visibility_store import (
        ensure_instance_identity,
        set_instance_policy,
    )

    ws = Workspace(tmp_path / "ws-a13")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        new_workspace_config_text(static_gateway="caddy"), encoding="utf-8"
    )
    visibility = WorkspaceVisibilityPolicy(
        management=ManagementPolicy(scope="local"),
        lanNetworks=["192.168.1.0/24"],
        applicationDefault=ApplicationDefaultPolicy(private=[]),
    )
    save_workspace_visibility(ws, visibility)
    config = Config(
        staticGateway="caddy",
        portPool=PortPool(start=21700, end=21750),
        visibility=visibility,
    )
    reg = Registry(ws.db_path)
    reg.open()
    manifest = InstanceManifest(
        id="album",
        name="Album",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=21710),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path("album"))
    ws.app_public("album").mkdir(parents=True, exist_ok=True)
    (ws.app_public("album") / "index.html").write_text("ALBUM", encoding="utf-8")
    reg.upsert_from_manifest(manifest)
    ensured = ensure_instance_identity(reg, "album", default_private=["lan", "tailscale"])
    set_instance_policy(
        reg,
        "album",
        InstanceVisibilityPolicy(private=["lan", "tailscale"]),
        expected_revision=ensured["policy_revision"],
    )
    return ws, config, reg


_LAN_EVIDENCE = [
    {
        "interface": "eth0",
        "address": "192.168.1.10",
        "prefixlen": 24,
        "network": "192.168.1.0/24",
        "trusted": True,
        "unavailableReason": None,
    }
]


def _ts_snapshot(ipv4: str | None = "100.64.0.8") -> dict:
    if ipv4 is None:
        return {"available": False, "state": "Stopped", "reason": "not_connected"}
    return {
        "available": True,
        "state": "Running",
        "ipv4": ipv4,
        "interfaceVerified": True,
        "interfaceChecks": {
            "ipv4": {"address": ipv4, "owned": True, "interface": "utun4"}
        },
    }


def test_a13_tailscale_address_change_offline_and_recovery_keep_lan_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import visibility_routes as routes_mod
    from local_webpage_access import visibility_sources
    from local_webpage_access.visibility_routes import compile_workspace_routes_from_state

    monkeypatch.setattr(routes_mod, "is_port_in_use", lambda *_a, **_k: False)
    ws, config, reg = _seed_dual_private(tmp_path)
    try:
        def compile_with(snapshot: dict):
            return compile_workspace_routes_from_state(
                ws,
                config,
                reg,
                lan_evidence=_LAN_EVIDENCE,
                tailscale_snapshot=snapshot,
            )

        first = compile_with(_ts_snapshot("100.64.0.8"))
        first_lan = [
            r for r in first.by_scope("private") if r.access_mode == "lan"
        ]
        first_ts = [
            r for r in first.by_scope("private") if r.access_mode == "tailscale"
        ]
        assert len(first_lan) == 1 and len(first_ts) == 1
        assert first_lan[0].listen_host == "192.168.1.10"
        assert first_lan[0].allowed_sources == ("192.168.1.0/24",)
        assert first_ts[0].listen_host == "100.64.0.8"
        assert first_ts[0].allowed_sources == ("100.64.0.0/10",)
        lan_route_before = first_lan[0].canonical()
        ts_route_before = first_ts[0].canonical()

        # 地址变化：Tailscale 入口换到新地址，LAN 实际路由保持不变。
        changed = compile_with(_ts_snapshot("100.64.0.99"))
        changed_lan = [
            r for r in changed.by_scope("private") if r.access_mode == "lan"
        ]
        changed_ts = [
            r for r in changed.by_scope("private") if r.access_mode == "tailscale"
        ]
        assert changed_lan and changed_lan[0].canonical() == lan_route_before
        assert changed_ts and changed_ts[0].listen_host == "100.64.0.99"
        assert changed_ts[0].canonical() != ts_route_before

        # 离线：仅 Tailscale scope 被判定失效，LAN 仍 active 且回环恢复保留。
        fp_online = visibility_sources.evidence_fingerprint(
            lan_candidates=_LAN_EVIDENCE,
            tailscale_snapshot=_ts_snapshot("100.64.0.99"),
            platform="linux",
        )
        offline_snapshot = _ts_snapshot(None)
        reconciled = visibility_sources.reconcile_private_routes(
            ["lan", "tailscale"],
            networks=["192.168.1.0/24"],
            previous_fingerprint=fp_online,
            lan_candidates=_LAN_EVIDENCE,
            tailscale_snapshot=offline_snapshot,
            platform="linux",
            distro_id="ubuntu",
            distro_version="24.04",
        )
        assert reconciled["changed"] is True
        assert reconciled["activeScopes"] == ["lan"]
        assert reconciled["revokedScopes"] == ["tailscale"]
        assert reconciled["invalidReasons"]["tailscale"] == "tailscale_offline"
        assert reconciled["localRecoveryRetained"] is True
        offline_plan = compile_with(offline_snapshot)
        assert offline_plan.by_scope("private") and all(
            r.access_mode == "lan" for r in offline_plan.by_scope("private")
        )
        offline_lan = offline_plan.by_scope("private")
        assert offline_lan[0].canonical() == lan_route_before

        # 恢复：新地址再次核实后 Tailscale 路由恢复，LAN 仍未被替换。
        recovered = compile_with(_ts_snapshot("100.64.0.99"))
        recovered_lan = [
            r for r in recovered.by_scope("private") if r.access_mode == "lan"
        ]
        recovered_ts = [
            r for r in recovered.by_scope("private") if r.access_mode == "tailscale"
        ]
        assert recovered_lan and recovered_lan[0].canonical() == lan_route_before
        assert recovered_ts and recovered_ts[0].listen_host == "100.64.0.99"
    finally:
        reg.close()


def test_a19_revoke_single_private_grant_preserves_other_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import visibility_routes as routes_mod
    from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
    from local_webpage_access.visibility_routes import compile_workspace_routes_from_state
    from local_webpage_access.visibility_store import (
        get_instance_state,
        list_grants,
        set_instance_policy,
    )

    monkeypatch.setattr(routes_mod, "is_port_in_use", lambda *_a, **_k: False)
    ws, config, reg = _seed_dual_private(tmp_path)
    try:
        def compile_plan():
            return compile_workspace_routes_from_state(
                ws,
                config,
                reg,
                lan_evidence=_LAN_EVIDENCE,
                tailscale_snapshot=_ts_snapshot("100.64.0.8"),
            )

        def _route_shape(route):
            return (
                route.access_mode,
                route.listen_host,
                route.listen_port,
                route.upstream_port,
                route.allowed_sources,
                route.aliases,
                route.protocol,
            )

        both = compile_plan()
        lan_before = _route_shape(
            [r for r in both.by_scope("private") if r.access_mode == "lan"][0]
        )
        ts_before = _route_shape(
            [r for r in both.by_scope("private") if r.access_mode == "tailscale"][0]
        )

        # 仅撤回 Tailscale 授权（保留 LAN）：Tailscale 路由消失，LAN 路由原样保留。
        state = get_instance_state(reg, "album")
        set_instance_policy(
            reg,
            "album",
            InstanceVisibilityPolicy(private=["lan"]),
            expected_revision=state["policy_revision"],
        )
        assert [g["scope"] for g in list_grants(reg, instance_id="album")] == ["lan"]
        only_lan = compile_plan()
        assert [r.access_mode for r in only_lan.by_scope("private")] == ["lan"]
        assert _route_shape(only_lan.by_scope("private")[0]) == lan_before
        assert all(r.listen_host != "100.64.0.8" for r in only_lan.routes)

        # 切回同时授权后再单独撤回 LAN：只保留 Tailscale 路由。
        state = get_instance_state(reg, "album")
        set_instance_policy(
            reg,
            "album",
            InstanceVisibilityPolicy(private=["lan", "tailscale"]),
            expected_revision=state["policy_revision"],
        )
        state = get_instance_state(reg, "album")
        set_instance_policy(
            reg,
            "album",
            InstanceVisibilityPolicy(private=["tailscale"]),
            expected_revision=state["policy_revision"],
        )
        assert [g["scope"] for g in list_grants(reg, instance_id="album")] == ["tailscale"]
        only_ts = compile_plan()
        assert [r.access_mode for r in only_ts.by_scope("private")] == ["tailscale"]
        assert _route_shape(only_ts.by_scope("private")[0]) == ts_before
    finally:
        reg.close()


# ---- A29 / X04：真实隔离进程的迁移停旧、旧链接关闭、中断重入与恢复 ------------


def _start_static_process(directory: Path, port: int, marker: str) -> subprocess.Popen[bytes]:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "index.html").write_text(marker, encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "http.server",
            str(port),
            "--bind",
            "127.0.0.1",
            "--directory",
            str(directory),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        try:
            status, _body = _request(f"http://127.0.0.1:{port}/", timeout=0.5)
            if status == 200:
                return proc
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    _stop_proc(proc)
    raise AssertionError(f"隔离静态进程未在 127.0.0.1:{port} 就绪")


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def test_a29_x04_real_process_migration_stop_old_close_links_reentry_and_restore(
    tmp_path: Path,
) -> None:
    from tests.scripts.test_visibility_migration import _legacy_workspace
    from local_webpage_access.config import load_config
    from local_webpage_access.visibility_migration import (
        MigrationError,
        execute_migration,
        preview_migration,
        restore_migration,
    )
    from local_webpage_access.visibility_store import classify_workspace

    # 1) 正常闭环：真实旧进程停止 → 旧链接关闭 → 新进程可用 → 新模型生效。
    ws = _legacy_workspace(tmp_path / "case-ok")
    from local_webpage_access.models import InstanceManifest

    album_port = int(InstanceManifest.load(ws.app_manifest_path("album")).static.hostPort)
    old_dir = tmp_path / "old-site"
    old_proc = _start_static_process(old_dir, album_port, "OLD_ALBUM_PROCESS")
    new_procs: list[subprocess.Popen[bytes]] = []
    new_port = _free_port()
    events: list[str] = []
    try:
        def stop_old(info):
            events.append("stop_old")
            _stop_proc(old_proc)
            assert _port_open(album_port) is False
            return True

        def start_new(info):
            events.append("start_new")
            new_procs.append(
                _start_static_process(tmp_path / "new-site", new_port, "NEW_ALBUM_PROCESS")
            )

        def verify_project(project):
            events.append(f"verify:{project['instanceId']}")
            if project["instanceId"] == "album":
                status, body = _request(f"http://127.0.0.1:{new_port}/")
                return status == 200 and "NEW_ALBUM_PROCESS" in body
            return True

        preview = preview_migration(ws)
        result = execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            stop_old=stop_old,
            migrate_project=lambda p: events.append(f"migrate:{p['instanceId']}"),
            rebuild_project=lambda p: events.append(f"rebuild:{p['instanceId']}"),
            start_new=start_new,
            verify_project=verify_project,
        )
        assert result["status"] == "completed"
        assert classify_workspace(ws.root) == "migrated"
        assert _port_open(album_port) is False, "迁移完成后旧入口不得仍可达"
        assert _request(f"http://127.0.0.1:{new_port}/")[1] == "NEW_ALBUM_PROCESS"
        assert events[0] == "stop_old"
        assert not list(ws.static_aliases.glob("*.conf"))
        assert not (ws.static_gateway / "Caddyfile").exists()
        saved = load_config(ws)
        assert saved.visibility is not None
        assert saved.visibility.outlet.enabled is False
        assert saved.visibility.applicationDefault.private == []
        assert not _port_open(album_port)
    finally:
        _stop_proc(old_proc)
        for proc in new_procs:
            _stop_proc(proc)

    # 2) 中断后重入：服务失败进入 recovery_required；修正后显式确认重入完成。
    ws2 = _legacy_workspace(tmp_path / "case-reentry")
    port2 = int(InstanceManifest.load(ws2.app_manifest_path("album")).static.hostPort)
    old_proc2 = _start_static_process(tmp_path / "old-site-2", port2, "OLD_REENTRY")
    try:
        def stop_old2(info):
            _stop_proc(old_proc2)
            return True

        def failing_rebuild(project):
            raise RuntimeError("simulated service interruption")

        preview2 = preview_migration(ws2)
        with pytest.raises(MigrationError) as interrupted:
            execute_migration(
                ws2,
                preview_digest=preview2["confirmationDigest"],
                backup_confirmed=True,
                confirm_external_dependencies=True,
                stop_old=stop_old2,
                migrate_project=lambda p: None,
                rebuild_project=failing_rebuild,
            )
        assert interrupted.value.code == "interrupted"
        assert classify_workspace(ws2.root) == "recovery_required"
        assert _port_open(port2) is False
        preview_retry = preview_migration(ws2)
        resumed = execute_migration(
            ws2,
            preview_digest=preview_retry["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            confirm_recovery=True,
            stop_old=lambda info: True,
            migrate_project=lambda p: None,
            rebuild_project=lambda p: None,
            start_new=lambda info: None,
            verify_project=lambda p: True,
        )
        assert resumed["status"] == "completed"
        assert classify_workspace(ws2.root) == "migrated"
        assert _port_open(port2) is False
    finally:
        _stop_proc(old_proc2)

    # 3) 整套恢复：中断后按快照恢复旧配置并重新拉起旧进程，旧路由恢复可用。
    ws3 = _legacy_workspace(tmp_path / "case-restore")
    port3 = int(InstanceManifest.load(ws3.app_manifest_path("album")).static.hostPort)
    old_proc3 = _start_static_process(tmp_path / "old-site-3", port3, "OLD_RESTORED")
    restored_proc: subprocess.Popen[bytes] | None = None
    try:
        preview3 = preview_migration(ws3)
        with pytest.raises(MigrationError):
            execute_migration(
                ws3,
                preview_digest=preview3["confirmationDigest"],
                backup_confirmed=True,
                confirm_external_dependencies=True,
                stop_old=lambda info: (_stop_proc(old_proc3), True)[1],
                migrate_project=lambda p: None,
                rebuild_project=lambda p: (_ for _ in ()).throw(RuntimeError("interrupt")),
            )
        assert _port_open(port3) is False
        restored = restore_migration(
            ws3, confirm_old_ports_reopen=True, stop_new=lambda: True
        )
        assert restored["restored"] is True
        assert classify_workspace(ws3.root) == "legacy"
        assert (ws3.static_gateway / "Caddyfile").is_file()
        assert list(ws3.static_aliases.glob("*.conf"))
        # 恢复不自动启动旧服务；人工拉起后旧路由内容恢复可用。
        restored_proc = _start_static_process(
            tmp_path / "old-site-3", port3, "OLD_RESTORED"
        )
        status, body = _request(f"http://127.0.0.1:{port3}/")
        assert status == 200 and "OLD_RESTORED" in body
    finally:
        _stop_proc(old_proc3)
        _stop_proc(restored_proc)


# ---- X01：跨进程配置写入、注释保留与过期修订 --------------------------------


def test_x01_two_process_interleaved_config_writes_and_stale_revision(tmp_path: Path) -> None:
    from local_webpage_access.config import load_config
    from local_webpage_access.config_edit import (
        load_visibility_config_snapshot,
        save_workspace_visibility,
    )
    from local_webpage_access.paths import Workspace
    from local_webpage_access.visibility_policy import (
        OutletPolicy,
        WorkspaceVisibilityPolicy,
    )

    ws = Workspace(tmp_path / "ws-x01")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "# keep-header-comment\n"
        "staticGateway: builtin\n"
        "lanIpStrategy: auto\n"
        "manualLanIp: null\n"
        "# keep-build-proxy-comment\n"
        'buildProxy:\n  enabled: false\n  url: ""\n  network: ""\n',
        encoding="utf-8",
    )
    script_a = r"""
import sys
from pathlib import Path
from local_webpage_access.config_edit import save_workspace_visibility
from local_webpage_access.paths import Workspace
from local_webpage_access.visibility_policy import OutletPolicy, WorkspaceVisibilityPolicy
ws = Workspace(Path(sys.argv[1]))
for idx in range(26):
    save_workspace_visibility(
        ws, WorkspaceVisibilityPolicy(outlet=OutletPolicy(enabled=bool(idx % 2)))
    )
"""
    script_b = r"""
import sys
from pathlib import Path
from local_webpage_access.build_proxy import BuildProxy, write_build_proxy
from local_webpage_access.lan_policy import write_lan_policy
from local_webpage_access.paths import Workspace
ws = Workspace(Path(sys.argv[1]))
for idx in range(26):
    write_lan_policy(ws, "192.168.1.20" if idx % 2 else None)
    write_build_proxy(
        ws.config_path,
        BuildProxy(enabled=bool(idx % 2), url=f"http://127.0.0.1:{18080 + idx % 3}", network="host" if idx % 2 else ""),
    )
"""
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script_a, str(ws.root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ),
        subprocess.Popen(
            [sys.executable, "-c", script_b, str(ws.root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ),
    ]
    try:
        outputs = [proc.communicate(timeout=60) for proc in procs]
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    for proc, (stdout, stderr) in zip(procs, outputs):
        assert proc.returncode == 0, stdout + stderr
    final = load_config(ws)
    text = ws.config_path.read_text(encoding="utf-8")
    assert "# keep-header-comment" in text
    assert "# keep-build-proxy-comment" in text
    assert final.staticGateway == "builtin"
    assert final.visibility is not None
    assert final.visibility.outlet.enabled is True
    assert final.manualLanIp == "192.168.1.20"
    assert final.buildProxy is not None
    assert final.buildProxy.url == "http://127.0.0.1:18081"
    assert final.buildProxy.enabled is True and final.buildProxy.network == "host"
    assert text.count("\nvisibility:") == 1
    assert text.count("\nbuildProxy:") == 1
    assert text.count("\nmanualLanIp:") == 1
    import yaml

    parsed = yaml.safe_load(text)
    assert isinstance(parsed, dict)
    assert {"visibility", "buildProxy", "manualLanIp", "staticGateway"} <= set(parsed)

    # 跨进程过期修订：A 持旧摘要等待，B 写入新策略后 A 必须被拒绝而不覆盖 B。
    _, old_digest = load_visibility_config_snapshot(ws)
    ready = tmp_path / "stale-ready"
    done = tmp_path / "stale-done"
    stale_script = r"""
import sys
from pathlib import Path
from local_webpage_access.config_edit import save_workspace_visibility
from local_webpage_access.paths import Workspace
from local_webpage_access.visibility_policy import (
    OutletPolicy, VisibilityConflictError, WorkspaceVisibilityPolicy,
)
ws = Workspace(Path(sys.argv[1]))
old_digest = sys.argv[2]
Path(sys.argv[3]).write_text("ready", encoding="utf-8")
import time
deadline = time.monotonic() + 10
while not Path(sys.argv[4]).exists() and time.monotonic() < deadline:
    time.sleep(0.02)
try:
    save_workspace_visibility(
        ws,
        WorkspaceVisibilityPolicy(outlet=OutletPolicy(enabled=True)),
        expected_digest=old_digest,
    )
except VisibilityConflictError:
    print("stale_rejected")
    raise SystemExit(0)
print("stale_not_rejected")
raise SystemExit(1)
"""
    stale = subprocess.Popen(
        [
            sys.executable,
            "-c",
            stale_script,
            str(ws.root),
            str(old_digest),
            str(ready),
            str(done),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()
        from local_webpage_access.visibility_policy import ApplicationDefaultPolicy

        current_outlet = load_config(ws).visibility.outlet.enabled
        winner_private = ["tailscale"] if current_outlet else ["lan"]
        winner = WorkspaceVisibilityPolicy(
            outlet=OutletPolicy(enabled=not current_outlet),
            applicationDefault=ApplicationDefaultPolicy(private=winner_private),
        )
        assert save_workspace_visibility(ws, winner) is not None
        done.write_text("done", encoding="utf-8")
        out, err = stale.communicate(timeout=30)
    finally:
        if stale.poll() is None:
            stale.kill()
            stale.wait(timeout=5)
    assert stale.returncode == 0, out + err
    assert "stale_rejected" in out
    # B（最新写入者）的结果未被 A 覆盖；无重复键。
    final_visibility = load_config(ws).visibility
    assert final_visibility.outlet.enabled is (not current_outlet)
    assert final_visibility.applicationDefault.private == winner_private
    assert ws.config_path.read_text(encoding="utf-8").count("\nvisibility:") == 1


# ---- X02：撤回/删除/分配交错与中断边界 ----------------------------------------


def _setup_public_demo(tmp_path: Path, name: str, port: int):
    from local_webpage_access.config import load_config, new_workspace_config_text
    from local_webpage_access.config_edit import save_workspace_visibility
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
    from local_webpage_access.visibility_policy import (
        ApplicationDefaultPolicy,
        OutletPolicy,
        WorkspaceVisibilityPolicy,
    )
    from local_webpage_access.visibility_store import ensure_instance_identity
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway, publish_instance

    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        new_workspace_config_text(static_gateway="caddy"), encoding="utf-8"
    )
    save_workspace_visibility(
        ws,
        WorkspaceVisibilityPolicy(
            applicationDefault=ApplicationDefaultPolicy(private=[]),
            outlet=OutletPolicy(enabled=True),
        ),
    )
    reg = Registry(ws.db_path)
    reg.open()
    manifest = InstanceManifest(
        id="demo",
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=_nearby_port(port, 1)),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path("demo"))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, "demo", default_private=["lan"])
    config = load_config(ws)
    publish_instance(
        ws,
        reg,
        "demo",
        private=["lan"],
        listen_port=port,
        gateway=FakeVisibilityGateway(),
    )
    return ws, reg, config


def test_x02_interleaved_revoke_delete_allocation_and_interrupt_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from local_webpage_access import visibility_service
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
    from local_webpage_access.ports import PortAllocator
    from local_webpage_access.visibility_policy import VisibilityBlockedError, VisibilityConflictError
    from local_webpage_access.visibility_publish import (
        preview_revoke_public,
        revoke_public_instance,
    )
    from local_webpage_access.visibility_store import (
        ensure_instance_identity,
        get_instance_state,
        get_operation,
        release_reservation,
        reserve_resource,
        reserved_ports,
    )
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway

    port = _free_port()
    ws, reg, config = _setup_public_demo(tmp_path, "ws-x02", port)
    try:
        # 中断 1：网关重载失败（撤旧阶段 apply 抛错）→ 旧授权/保留仍在，记录失败。
        failing_reload = FakeVisibilityGateway(
            fail=True, record_on_fail=True, fail_message="simulated reload failure"
        )
        pv = preview_revoke_public(reg, "demo", config=config, gateway=failing_reload)
        with pytest.raises(VisibilityBlockedError):
            revoke_public_instance(
                reg,
                "demo",
                preview_digest=pv["confirmation_digest"],
                confirmed=True,
                gateway=failing_reload,
                config=config,
                operation_id="x02-reload-fail",
            )
        assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
        op_fail = get_operation(reg, "x02-reload-fail")
        assert op_fail["status"] in ("rolled_back", "failed")
        assert op_fail["stage"] == "retract_failed"

        # 中断 2：撤旧后核实失败 → 不提交撤回，保留旧授权与错误阶段。
        failing_verify = FakeVisibilityGateway(verify_ok=False)
        pv = preview_revoke_public(reg, "demo", config=config, gateway=failing_verify)
        with pytest.raises(VisibilityBlockedError):
            revoke_public_instance(
                reg,
                "demo",
                preview_digest=pv["confirmation_digest"],
                confirmed=True,
                gateway=failing_verify,
                config=config,
                operation_id="x02-verify-fail",
            )
        assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
        op_verify = get_operation(reg, "x02-verify-fail")
        assert op_verify["status"] == "failed"
        assert op_verify["stage"] == "retract_verify_failed"

        # 中断 3：写库阶段失败（撤旧已核实、持久化失败）→ 记录错误且不伪称成功。
        good_gateway = FakeVisibilityGateway()
        original_mark = visibility_service.mark_public_retracted

        def broken_mark(*args, **kwargs):
            raise sqlite3.OperationalError("simulated disk/db write failure")

        monkeypatch.setattr(visibility_service, "mark_public_retracted", broken_mark)
        pv = preview_revoke_public(reg, "demo", config=config, gateway=good_gateway)
        with pytest.raises(VisibilityBlockedError):
            revoke_public_instance(
                reg,
                "demo",
                preview_digest=pv["confirmation_digest"],
                confirmed=True,
                gateway=good_gateway,
                config=config,
                operation_id="x02-db-fail",
            )
        op_db = get_operation(reg, "x02-db-fail")
        assert op_db["status"] == "failed"
        assert op_db["stage"] == "retract_persist_failed"
        monkeypatch.setattr(visibility_service, "mark_public_retracted", original_mark)

        # 恢复：显式重试撤回成功，旧端口进入资源保留（记账）且旧授权清空。
        pv = preview_revoke_public(reg, "demo", config=config, gateway=good_gateway)
        revoked = revoke_public_instance(
            reg,
            "demo",
            preview_digest=pv["confirmation_digest"],
            confirmed=True,
            gateway=good_gateway,
            config=config,
            operation_id="x02-revoke-ok",
        )
        assert revoked["public"] is False
        assert revoked["verified"] is True
        assert revoked["oldBindingRetained"] is True
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert port in reserved_ports(reg)

        # 交错：删除实例与另一实例端口分配并发执行，保留记录不随删除丢失。
        fresh_manifest = InstanceManifest(
            id="fresh",
            name="Fresh",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=_nearby_port(port, 10)),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        fresh_manifest.save(ws.app_manifest_path("fresh"))
        reg.upsert_from_manifest(fresh_manifest)
        fresh_identity = ensure_instance_identity(reg, "fresh", default_private=[])["identity"]
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def delete_demo() -> None:
            barrier.wait(timeout=5)
            reg.delete_instance("demo")
            results["deleted"] = True

        def allocate_fresh() -> None:
            barrier.wait(timeout=5)
            # 优先尝试刚撤销的原端口，避免原端口不在测试池内导致断言空转。
            allocator = PortAllocator(config, reg)
            monkeypatch.setattr(allocator, "candidate_ports", lambda: [port, port - 1])
            results["allocated"] = allocator.allocate("fresh", probe_host=False)

        threads = [
            threading.Thread(target=delete_demo),
            threading.Thread(target=allocate_fresh),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()
        assert results.get("deleted") is True
        allocated = results.get("allocated")
        assert allocated == port - 1
        assert port in reserved_ports(reg), "删除实例后旧端口保留必须继续生效"
        assert get_instance_state(reg, "demo")["state"] == "deleted"

        # 恢复后拒绝复用：新身份直接申请保留端口被拒；显式核实释放后才可复用。
        with pytest.raises(VisibilityConflictError):
            reserve_resource(
                reg,
                port=port,
                address_family="ipv4",
                listen_host="127.0.0.1",
                instance_id="fresh",
                instance_identity=fresh_identity,
                reason="attempt reuse after delete",
            )
        with pytest.raises(ValueError):
            release_reservation(
                reg,
                port=port,
                address_family="ipv4",
                listen_host="127.0.0.1",
                verified_clear=False,
                confirmed_by="ops",
                release_reason="no verification",
                release_evidence={
                    "active_connections": 0,
                    "backend_clear": True,
                    "external_mapping": "confirmed_removed",
                },
            )
        released = release_reservation(
            reg,
            port=port,
            address_family="ipv4",
            listen_host="127.0.0.1",
            verified_clear=True,
            confirmed_by="ops",
            release_reason="verified cleanup",
            release_evidence={
                "active_connections": 0,
                "backend_clear": True,
                "external_mapping": "confirmed_removed",
            },
        )
        assert released["state"] == "released"
        assert port not in reserved_ports(reg)
    finally:
        reg.close()


# ---- X10：正式 CLI 同实例重放、失败/诊断/审计对照 -----------------------------


def test_x10_official_cli_replay_same_instance_failure_diagnostics_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import access as access_cli
    from local_webpage_access.cli import app
    from local_webpage_access.config import new_workspace_config_text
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
    from local_webpage_access.visibility_store import (
        ensure_instance_identity,
        get_instance_state,
        list_operations,
        reserved_ports,
    )
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway

    ws = Workspace(tmp_path / "ws-x10")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    manifest = InstanceManifest(
        id="demo",
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=21901),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path("demo"))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, "demo", default_private=["lan"])
    reg.close()

    gateway = FakeVisibilityGateway()
    monkeypatch.setattr(access_cli, "_visibility_gateway", lambda _ws, _cfg: gateway)
    runner = CliRunner()
    base = ["--workspace", str(ws.root), "access"]

    def run(args: list[str]):
        res = runner.invoke(app, args)
        payload = None
        try:
            payload = json.loads(res.stdout)
        except Exception:  # noqa: BLE001
            payload = None
        return res, payload

    # 激活出口（正式 CLI 预览→确认）
    res, payload = run([*base, "outlet", "--enable", "--preview", "--json"])
    assert res.exit_code == 0, res.output
    digest = payload["preview"]["confirmationDigest"]
    res, payload = run(
        [*base, "outlet", "--enable", "--preview-digest", digest, "--json"]
    )
    assert res.exit_code == 0, res.output

    # 发布 loopback：同一实例同一组参数预览→确认，带幂等操作 ID。
    pub_port = _free_port()
    pub_target = [
        *base,
        "set",
        "demo",
        "public",
        "--mode",
        "loopback",
        "--listen-host",
        "127.0.0.1",
        "--listen-port",
        str(pub_port),
        "--private",
        "lan",
    ]
    res, payload = run([*pub_target, "--preview", "--json"])
    assert res.exit_code == 0, res.output
    pub_digest = payload["preview"]["confirmation_digest"]
    res, payload = run(
        [
            *pub_target,
            "--preview-digest",
            pub_digest,
            "--confirm",
            "--operation-id",
            "cli-x10-pub",
            "--json",
        ]
    )
    assert res.exit_code == 0, res.output
    assert payload["ok"] is True and payload.get("mode") == "loopback"

    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
        ops = list_operations(reg, instance_id="demo")
        pub_op = next(op for op in ops if op["operation_id"] == "cli-x10-pub")
        assert pub_op["status"] == "succeeded"
    finally:
        reg.close()

    # 诊断：正式 CLI show/status 读到保存策略与最近操作，且不误报未核实的运行态。
    res, shown = run([*base, "show", "demo", "--json"])
    assert res.exit_code == 0, res.output
    assert shown["ok"] is True
    assert shown["authorized"]["private"] == ["lan"]
    assert shown["authorized"]["public"]["mode"] == "loopback"
    assert shown["status"] != "effective"
    assert any(
        item.get("operationId") == "cli-x10-pub"
        for item in (shown.get("recentOperations") or [])
    )
    snap = Registry(ws.db_path)
    snap.open()
    try:
        # 审计：操作记录可查询并带实例/身份/阶段，不只停留在 CLI 文本。
        ops = list_operations(snap, instance_id="demo")
        assert any(op["kind"] == "visibility.set" for op in ops)
        assert any(op["stage"] == "verified" for op in ops)
    finally:
        snap.close()

    # 重载失败：同一实例撤回在网关抛错时 CLI 非零退出，授权不静默变为成功。
    res, preview_payload = run([*base, "revoke", "demo", "--preview", "--json"])
    assert res.exit_code == 0, res.output
    revoke_digest = preview_payload["preview"]["confirmation_digest"]
    gateway.fail = True
    gateway.fail_message = "simulated caddy reload failed"
    res, failed = run(
        [
            *base,
            "revoke",
            "demo",
            "--preview-digest",
            revoke_digest,
            "--confirm",
            "--operation-id",
            "cli-x10-revoke-fail",
            "--json",
        ]
    )
    assert res.exit_code == 1, res.output
    assert failed["ok"] is False
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
        op_fail = next(
            op
            for op in list_operations(reg, instance_id="demo")
            if op["operation_id"] == "cli-x10-revoke-fail"
        )
        assert op_fail["status"] in ("rolled_back", "failed")
    finally:
        reg.close()
    res, diag_after_fail = run([*base, "show", "demo", "--json"])
    assert res.exit_code == 0, res.output
    assert diag_after_fail["status"] != "effective"

    # 恢复：网关正常后重新预览并确认撤回；旧端口进入保留，诊断显示已撤回。
    gateway.fail = False
    res, preview_payload = run([*base, "revoke", "demo", "--preview", "--json"])
    assert res.exit_code == 0, res.output
    revoke_digest = preview_payload["preview"]["confirmation_digest"]
    res, revoked = run(
        [
            *base,
            "revoke",
            "demo",
            "--preview-digest",
            revoke_digest,
            "--confirm",
            "--operation-id",
            "cli-x10-revoke-ok",
            "--json",
        ]
    )
    assert res.exit_code == 0, res.output
    assert revoked["ok"] is True and revoked["public"] is False
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert pub_port in reserved_ports(reg)
        op_ok = next(
            op
            for op in list_operations(reg, instance_id="demo")
            if op["operation_id"] == "cli-x10-revoke-ok"
        )
        assert op_ok["status"] == "succeeded"
    finally:
        reg.close()
    res, diag_revoked = run([*base, "show", "demo", "--json"])
    assert res.exit_code == 0, res.output
    assert diag_revoked["authorized"]["public"] is None
    assert diag_revoked["authorized"]["private"] == ["lan"]


def _port_accepts(port: int, timeout: float = 0.5) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", port)) == 0


@requires_caddy
def test_w12_03_recovery_drill_rollback_restart_rebuild_and_cleanup_no_residual_demo(
    tmp_path: Path,
) -> None:
    """W12.03：真实隔离 Caddy 下回滚/重启重建路由，清理后无残留 demo 链接。"""
    from local_webpage_access.visibility_apply import read_apply_state, record_restart_sync
    from local_webpage_access.visibility_routes import load_route_manifest, write_route_manifest

    binary = caddy_binary()
    assert binary is not None
    demo_srv, demo_up = _start_marker_server("DEMO_OLD")
    blog_srv, blog_up = _start_marker_server("BLOG_KEEP")
    proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port, demo_port, blog_port = _distinct_ports(3)
        plan_before = compile_route_plan(
            "ws-w12-03",
            [
                {
                    "entry_id": "public:demo",
                    "workspace_id": "ws-w12-03",
                    "scope": "public",
                    "access_mode": "loopback",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": demo_port,
                    "protocol": "http",
                    "upstream_port": demo_up,
                    "instance_id": "demo",
                    "instance_identity": "id-demo",
                },
                {
                    "entry_id": "public:blog",
                    "workspace_id": "ws-w12-03",
                    "scope": "public",
                    "access_mode": "loopback",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": blog_port,
                    "protocol": "http",
                    "upstream_port": blog_up,
                    "instance_id": "blog",
                    "instance_identity": "id-blog",
                },
            ],
        )
        proc, env, main = _run_caddy_plan(
            tmp_path, plan_before, admin_port=admin_port, binary=binary
        )
        _wait_admin(admin_port)
        ws = Workspace(tmp_path / "ws")
        write_route_manifest(ws, plan_before)
        assert _request(f"http://127.0.0.1:{demo_port}/")[0] == 200
        assert "DEMO_OLD" in _request(f"http://127.0.0.1:{demo_port}/")[1]
        assert "BLOG_KEEP" in _request(f"http://127.0.0.1:{blog_port}/")[1]

        # 回滚/重启重建：恢复前状态不含 demo 公网授权，只保留 blog 路由。
        plan_after = compile_route_plan(
            "ws-w12-03",
            [
                {
                    "entry_id": "public:blog",
                    "workspace_id": "ws-w12-03",
                    "scope": "public",
                    "access_mode": "loopback",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": blog_port,
                    "protocol": "http",
                    "upstream_port": blog_up,
                    "instance_id": "blog",
                    "instance_identity": "id-blog",
                }
            ],
        )
        main.write_text(render_plan_config(plan_after, admin_port=admin_port), encoding="utf-8")
        _stop_proc(proc)
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        _wait_admin(admin_port)
        # 进程重启后按当前授权同步清单与 apply state（restart_unverified，不沿用旧摘要）。
        sync = record_restart_sync(ws, plan_after)
        assert sync["status"] == "restart_unverified"
        state = read_apply_state(ws)
        assert state is not None and state["status"] == "restart_unverified"
        assert all(
            route.get("instance_id") != "demo"
            for route in (state.get("applied_plan") or {}).get("routes", [])
        )

        # demo 旧专用端口不再提供内容；blog 仍正常。
        assert not _port_accepts(demo_port)
        status, body = _request(f"http://127.0.0.1:{blog_port}/")
        assert status == 200 and "BLOG_KEEP" in body
        manifest = load_route_manifest(ws)
        assert manifest is not None and manifest.digest() == plan_after.digest()
        assert all(route.instance_id != "demo" for route in manifest.routes)

        # 清理：停止隔离 Caddy 后所有演示端口关闭，清单无残留 demo 链接。
        _stop_proc(proc)
        proc = None
        assert not _port_accepts(demo_port)
        assert not _port_accepts(blog_port)
        final_manifest = load_route_manifest(ws)
        assert final_manifest is not None
        assert all(route.instance_id != "demo" for route in final_manifest.routes)
    finally:
        _stop_proc(proc)
        for server in (demo_srv, blog_srv):
            server.shutdown()
            server.server_close()


@requires_caddy
def test_x10_official_cli_with_real_isolated_caddy_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正式 CLI 预览→确认→查询→撤回，驱动随机 admin 端口的真实隔离 Caddy。"""
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    from typer.testing import CliRunner

    from local_webpage_access.cli import access as access_cli
    from local_webpage_access.cli import app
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
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_store import ensure_instance_identity, get_instance_state

    binary = isolated_adapter_binary(monkeypatch)
    admin_port, upstream_port, public_port = _distinct_ports(3)
    ws = Workspace(tmp_path / "ws-x10-real-caddy")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(static_gateway="caddy"), encoding="utf-8")
    (ws.run / "admin-port").write_text(f"{admin_port}\n", encoding="utf-8")
    public_root = ws.app_public("demo")
    public_root.mkdir(parents=True, exist_ok=True)
    (public_root / "index.html").write_text("X10_REAL_CADDY_OK", encoding="utf-8")
    current = ws.app_current("demo")
    current.mkdir(parents=True, exist_ok=True)
    (current / "index.html").write_text("X10_REAL_CADDY_OK", encoding="utf-8")
    manifest = InstanceManifest(
        id="demo",
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=upstream_port),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path("demo"))
    reg = Registry(ws.db_path)
    reg.open()
    try:
        reg.upsert_from_manifest(manifest)
        ensure_instance_identity(reg, "demo", default_private=[])
    finally:
        reg.close()

    main = ws.static_gateway / "Caddyfile"
    empty_plan = compile_route_plan("ws-x10-real", [])
    main.write_text(render_plan_config(empty_plan, admin_port=admin_port), encoding="utf-8")
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(tmp_path),
            "XDG_DATA_HOME": str(tmp_path / "caddy-data"),
            "XDG_CONFIG_HOME": str(tmp_path / "caddy-config"),
        }
    )
    proc: subprocess.Popen[bytes] | None = None

    class RealIsolatedGateway:
        def __init__(self) -> None:
            self.ws = ws
            self.config = load_config(ws)

        def main_config_path(self) -> Path:
            return main

        def detect_backend(self) -> str:
            return "caddy"

        def inspect_caddy_owner(self) -> dict:
            assert proc is not None
            return {
                "owner": "lwa_service_user",
                "workspace_match": True,
                "admin_alive": True,
                "pid": proc.pid,
                "process_user": os.environ.get("USER"),
            }

        def _admin_base_url(self) -> str:
            return f"http://127.0.0.1:{admin_port}"

        def _admin_alive(self) -> bool:
            return proc is not None and proc.poll() is None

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

    config = load_config(ws)
    adapter = StaticVisibilityGateway(ws, config)
    adapter.static = RealIsolatedGateway()  # type: ignore[assignment]
    monkeypatch.setattr(access_cli, "_visibility_gateway", lambda _ws, _cfg: adapter)
    monkeypatch.setattr("local_webpage_access.visibility_runtime.caddy_available", lambda: True)
    monkeypatch.setattr("local_webpage_access.visibility_publish.caddy_available", lambda: True)
    runner = CliRunner()
    base = ["--workspace", str(ws.root), "access"]

    def invoke(args: list[str]) -> dict:
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    try:
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        _wait_admin(admin_port)

        outlet_preview = invoke([*base, "outlet", "--enable", "--preview", "--json"])
        invoke(
            [
                *base,
                "outlet",
                "--enable",
                "--preview-digest",
                outlet_preview["preview"]["confirmationDigest"],
                "--json",
            ]
        )
        target = [
            *base,
            "set",
            "demo",
            "public",
            "--mode",
            "loopback",
            "--listen-host",
            "127.0.0.1",
            "--listen-port",
            str(public_port),
            "--expected-revision",
            "1",
            "--operation-id",
            "x10-real-publish",
        ]
        publish_preview = invoke([*target, "--preview", "--json"])
        published = invoke(
            [
                *target,
                "--preview-digest",
                publish_preview["preview"]["confirmation_digest"],
                "--confirm",
                "--json",
            ]
        )
        assert published["verified"] is True
        status, body = _request(f"http://127.0.0.1:{public_port}/")
        assert status == 200 and "X10_REAL_CADDY_OK" in body
        shown = invoke([*base, "show", "demo", "--json"])
        assert shown["authorized"]["public"]["mode"] == "loopback"

        revoke_preview = invoke(
            [*base, "revoke", "demo", "--expected-revision", "2", "--preview", "--json"]
        )
        revoked = invoke(
            [
                *base,
                "revoke",
                "demo",
                "--expected-revision",
                "2",
                "--preview-digest",
                revoke_preview["preview"]["confirmation_digest"],
                "--confirm",
                "--operation-id",
                "x10-real-revoke",
                "--json",
            ]
        )
        assert revoked["verified"] is True
        assert not _port_open(public_port)
        reg = Registry(ws.db_path)
        reg.open()
        try:
            state = get_instance_state(reg, "demo")
            assert state is not None and state["public_mode"] is None
        finally:
            reg.close()
    finally:
        _stop_proc(proc)


def test_x02_rebuild_during_retraction_and_after_journal_interrupt(tmp_path, monkeypatch):
    """网关尚未撤完和完成记账中断时，自愈都必须舍弃旧清单中的公网入口。"""
    from concurrent.futures import ThreadPoolExecutor

    from local_webpage_access import visibility_service as service
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_publish import preview_revoke_public, revoke_public_instance
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
        load_route_manifest,
        write_route_manifest,
    )
    from local_webpage_access.visibility_store import get_operation, reserved_ports
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway

    port = _free_port()
    ws, reg, cfg = _setup_public_demo(tmp_path, "rebuild", port)

    def rebuild():
        reader = Registry(ws.db_path)
        reader.open()
        try:
            return compile_workspace_routes_from_state(ws, cfg, reader, lan_evidence=[])
        finally:
            reader.close()

    class Gateway(FakeVisibilityGateway):
        def apply_visibility(self, plan):
            with ThreadPoolExecutor(max_workers=1) as executor:
                during = executor.submit(rebuild).result(timeout=10)
            assert not during.by_scope("public")
            # 原子替换前中断，留在磁盘的仍是旧清单。
            with monkeypatch.context() as patch:
                def interrupted(*args):
                    raise OSError("manifest replace interrupted")

                patch.setattr(Path, "replace", interrupted)
                with pytest.raises(OSError, match="manifest replace interrupted"):
                    write_route_manifest(ws, during)
            assert load_route_manifest(ws).by_scope("public")
            return super().apply_visibility(plan)

    real_update = service.update_operation

    def interrupt_final_record(*args, **kwargs):
        if kwargs.get("stage") == "verified":
            raise InterruptedError("journal interrupted")
        return real_update(*args, **kwargs)

    try:
        original = rebuild()
        assert [e.listen_port for e in original.by_scope("public")] == [port]
        write_route_manifest(ws, original)
        gateway = Gateway()
        pv = preview_revoke_public(reg, "demo", config=cfg, gateway=gateway)
        monkeypatch.setattr(service, "update_operation", interrupt_final_record)
        with pytest.raises(InterruptedError, match="journal interrupted"):
            revoke_public_instance(
                reg, "demo", preview_digest=pv["confirmation_digest"], confirmed=True,
                gateway=gateway, config=cfg, operation_id="x02-journal",
            )
        assert len(gateway.applied) == 1
        assert get_operation(reg, "x02-journal")["status"] != "succeeded"
        assert port in reserved_ports(reg)
        restored = rebuild()
        assert not restored.by_scope("public")
        write_route_manifest(ws, restored)
        assert not load_route_manifest(ws).by_scope("public")
    finally:
        reg.close()


@requires_caddy
def test_w12_03_production_caddy_start_and_rollback_compensation_route_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-08：走生产 caddy_start + 回滚/补偿路由同步，不手工写 Caddyfile 绕过。"""
    from local_webpage_access import rollback
    from local_webpage_access.config import load_config, new_workspace_config_text
    from local_webpage_access.config_edit import save_workspace_visibility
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
    from local_webpage_access.registry import Registry
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_policy import (
        ApplicationDefaultPolicy,
        OutletPolicy,
        WorkspaceVisibilityPolicy,
    )
    from local_webpage_access.visibility_publish import (
        preview_revoke_public,
        revoke_public_instance,
    )
    from local_webpage_access.visibility_store import (
        active_reservations,
        ensure_instance_identity,
        release_reservation,
    )
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway, publish_instance

    binary = caddy_binary()
    assert binary is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "caddy").symlink_to(binary)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(
        "local_webpage_access.static_gateway._refuse_caddy_admin_in_pytest",
        lambda _action: None,
    )

    admin_port, public_port, host_port = _distinct_ports(3)
    ws = Workspace(tmp_path / "ws-w12-prod-caddy")
    ws.ensure_workspace_dirs()
    public_root = ws.app_public("demo")
    public_root.mkdir(parents=True, exist_ok=True)
    (public_root / "index.html").write_text("PROD_ROLLBACK_OK", encoding="utf-8")
    ws.config_path.write_text(
        new_workspace_config_text(static_gateway="caddy"), encoding="utf-8"
    )
    save_workspace_visibility(
        ws,
        WorkspaceVisibilityPolicy(
            applicationDefault=ApplicationDefaultPolicy(private=[]),
            outlet=OutletPolicy(enabled=True),
        ),
    )
    (ws.run / "admin-port").write_text(f"{admin_port}\n", encoding="utf-8")

    reg = Registry(ws.db_path)
    reg.open()
    gateway: StaticGateway | None = None
    try:
        manifest = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=host_port),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        ensure_instance_identity(reg, "demo", default_private=[])
        config = load_config(ws)
        publish_instance(
            ws,
            reg,
            "demo",
            private=[],
            listen_port=public_port,
            gateway=FakeVisibilityGateway(),
        )

        # 生产 caddy_start：按当前授权编译并启动隔离 Caddy，写入重启同步状态。
        gateway = StaticGateway(ws, config)
        assert gateway.caddy_start() is True
        status, body = _request(f"http://127.0.0.1:{public_port}/")
        assert status == 200 and "PROD_ROLLBACK_OK" in body

        # 回滚路径：撤回公网授权后由生产路由同步重建，旧入口关闭。
        fake = FakeVisibilityGateway()
        pv = preview_revoke_public(reg, "demo", config=config, gateway=fake)
        revoke_public_instance(
            reg,
            "demo",
            preview_digest=pv["confirmation_digest"],
            confirmed=True,
            gateway=fake,
            config=config,
        )
        rollback._sync_visibility_routes_after_rollback(ws, config, reg, "demo")
        assert not _port_accepts(public_port)

        # 补偿路径：释放已核实清除的撤回保留，恢复原公网授权后再次重建，入口恢复。
        for row in active_reservations(reg):
            if int(row.get("port") or 0) != public_port:
                continue
            release_reservation(
                reg,
                port=public_port,
                address_family=str(row.get("address_family") or "ipv4"),
                listen_host=str(row.get("listen_host") or "127.0.0.1"),
                alias=(row.get("alias") or None),
                verified_clear=True,
                confirmed_by="w12-compensation",
                release_reason="route removed during rollback drill",
                release_evidence={
                    "active_connections": 0,
                    "backend_clear": True,
                    "external_mapping": "confirmed_removed",
                },
                workspace=ws,
            )
        publish_instance(
            ws,
            reg,
            "demo",
            private=[],
            listen_port=public_port,
            gateway=FakeVisibilityGateway(),
        )
        rollback._sync_visibility_routes_after_rollback(ws, config, reg, "demo")
        status, body = _request(f"http://127.0.0.1:{public_port}/")
        assert status == 200 and "PROD_ROLLBACK_OK" in body
    finally:
        if gateway is not None:
            gateway.caddy_stop()
        reg.close()


def test_w12_03_caddy_rollback_instance_end_to_end_and_compensation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W12.03：经完整 rollback_instance() 验证 Caddy 新模型成功路由重建、补偿重建与失败 fail-closed 保留。"""
    from local_webpage_access import hosting as hosting_mod
    from local_webpage_access import rebuild_txn, rollback, versions
    from local_webpage_access.config import load_config
    from local_webpage_access.config_edit import save_workspace_visibility
    from local_webpage_access.errors import HostingError
    from local_webpage_access.init_workspace import init_workspace
    from local_webpage_access.models import ContainerConfig, Status
    from local_webpage_access.registry import Registry
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_policy import (
        ApplicationDefaultPolicy,
        OutletPolicy,
        WorkspaceVisibilityPolicy,
    )
    from local_webpage_access.visibility_store import (
        active_reservations,
        ensure_instance_identity,
    )
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway, publish_instance
    from tests.scripts._helpers import make_container_manifest

    ws = Workspace(tmp_path / "ws-caddy-rb")
    init_workspace(ws.root, static_gateway="caddy", start_manager=False)
    save_workspace_visibility(
        ws,
        WorkspaceVisibilityPolicy(
            applicationDefault=ApplicationDefaultPolicy(private=[]),
            outlet=OutletPolicy(enabled=True),
        ),
    )
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        host_port, public_port = _distinct_ports(2)
        ws.ensure_app_dirs("demo")
        docker_dir = ws.app_docker("demo")
        docker_dir.mkdir(parents=True, exist_ok=True)
        compose_path = docker_dir / "compose.yaml"
        compose_text = (
            "services:\n  app:\n    image: lwa-demo:latest\n"
            f'    ports:\n      - "127.0.0.1:{host_port}:8080"\n'
        )
        compose_path.write_text(compose_text, encoding="utf-8")
        (docker_dir / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        (docker_dir / ".env").write_text(f"HOST_PORT={host_port}\n", encoding="utf-8")
        manifest = make_container_manifest(
            "demo",
            status=Status.RUNNING,
            container=ContainerConfig(
                projectName="lwa-demo",
                hostPort=host_port,
                internalPort=8080,
                composePath="docker/compose.yaml",
                dockerfilePath="docker/Dockerfile",
                imageId="sha256:cur-img",
            ),
        )
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        ensure_instance_identity(reg, "demo", default_private=[])
        publish_instance(
            ws,
            reg,
            "demo",
            private=[],
            listen_port=public_port,
            gateway=FakeVisibilityGateway(),
        )

        sync_calls: list[str] = []
        sync_mode = {"fail": False}

        def fake_sync(self) -> dict[str, object]:
            sync_calls.append("sync")
            if sync_mode["fail"]:
                return {"ok": False, "status": "failed", "error": "injected caddy reload failure"}
            return {"ok": True, "status": "verified"}

        class _FakeRuntime:
            up_calls: list[str] = []
            down_calls: list[str] = []

            def __init__(self, _ws: object, _reg: object = None) -> None:
                pass

            @classmethod
            def ensure_available(cls) -> None:
                return None

            def image_id(self, _iid: str) -> str:
                return "sha256:cur-img"

            def container_id(self, _iid: str) -> str:
                return "cid-demo-1"

            def up(self, iid: str) -> None:
                type(self).up_calls.append(iid)

            def down(self, iid: str) -> None:
                type(self).down_calls.append(iid)

        tags: list[tuple[str, str]] = []

        def _tag(src_ref: str, dst_ref: str) -> None:
            tags.append((src_ref, dst_ref))

        def _latest(repo: str) -> str | None:
            suffix = f"{repo}:latest"
            for src_ref, dst_ref in reversed(tags):
                if dst_ref == suffix:
                    return str(src_ref).removeprefix("sha256:")
            return None

        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", fake_sync)
        monkeypatch.setattr(hosting_mod, "stop_or_abort", lambda *_a, **_k: None)
        monkeypatch.setattr(rebuild_txn, "tag_image", _tag)
        monkeypatch.setattr(versions, "image_exists", lambda ref: True)
        monkeypatch.setattr(versions, "resolve_repo_image_id", _latest)
        monkeypatch.setattr(
            rollback,
            "_validate_target",
            lambda _ws, _reg, _iid, _to: {
                "id": 1,
                "image_ref": "lwa-demo:b1",
                "image_id": "sha256:prev-img",
            },
        )
        monkeypatch.setattr(versions, "restore_config_snapshot", lambda *_a, **_k: True)
        monkeypatch.setattr(rollback, "DockerRuntime", _FakeRuntime)

        # 1) 成功路径：完整 rollback_instance 触发 Caddy 路由同步，临时保留正常清理
        monkeypatch.setattr(
            hosting_mod,
            "_evaluate_container_verification",
            lambda *_a, **_k: {"overall_status": "verified", "summary": "ok"},
        )
        res = rollback.rollback_instance(
            ws, config, reg, "demo", to_build_id=1, run_alias_guard=False
        )
        assert res.status == Status.RUNNING
        assert len(sync_calls) == 1
        assert not [
            r
            for r in active_reservations(reg)
            if r.get("reason") == "version rollback in progress"
        ]

        # 2) 验证失败但补偿成功：重拉原容器 + 补偿路由重建，临时保留正常清理
        sync_calls.clear()
        verify_outcomes = iter(
            [
                {"overall_status": "failed", "error": "healthcheck failed"},
                {"overall_status": "verified", "summary": "recovered"},
            ]
        )
        monkeypatch.setattr(
            hosting_mod,
            "_evaluate_container_verification",
            lambda *_a, **_k: next(verify_outcomes),
        )
        with pytest.raises(HostingError, match="已恢复原版本"):
            rollback.rollback_instance(
                ws, config, reg, "demo", to_build_id=1, run_alias_guard=False
            )
        assert len(sync_calls) == 3  # 目标同步 + 补偿启动前隔离 + 补偿成功恢复路由
        assert not [
            r
            for r in active_reservations(reg)
            if r.get("reason") == "version rollback in progress"
        ]

        # 3) 补偿路由同步也失败（restored=False）：临时保留必须按 fail-closed 保留不被释放
        sync_calls.clear()
        sync_mode["fail"] = True
        monkeypatch.setattr(
            hosting_mod,
            "_evaluate_container_verification",
            lambda *_a, **_k: {"overall_status": "verified", "summary": "ok"},
        )
        with pytest.raises(HostingError, match="未能恢复原版本"):
            rollback.rollback_instance(
                ws, config, reg, "demo", to_build_id=1, run_alias_guard=False
            )
        assert len(sync_calls) == 2
        assert any(
            r.get("reason") == "version rollback in progress"
            for r in active_reservations(reg)
        )
    finally:
        reg.close()


def test_x09_first_release_scope_deferrals_match_docs_and_matrix() -> None:
    """X09：首版支持范围、确认延期、平台未验限制与矩阵/用户文档一致。"""
    fixture_path = Path("tests/fixtures/visibility_samples/first-release-scope.json")
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    decision = Path(fixture["decision_ref"])
    assert decision.is_file(), fixture["decision_ref"]
    decision_text = decision.read_text(encoding="utf-8")
    known = Path("docs/known-limitations.md").read_text(encoding="utf-8")
    assert "### 可见范围首版支持范围与确认延期（2026-12-20）" in known
    for token in (
        "macOS 14+",
        "Ubuntu 24.04 LTS",
        "loopback",
        "direct",
        "Windows/WSL2",
        "user-space",
        "隧道",
        "跨盘/跨机",
        "IMP-042.b",
        "staticRateLimit",
    ):
        assert token in known, token
    assert "确认延期" in known and "不作为首版支持" in known

    from tests.scripts.test_visibility_acceptance import SCENARIOS

    deferred = {
        key for key, entry in SCENARIOS.items()
        if entry.get("support_scope") == "confirmed_deferred"
    }
    fixture_scenarios = {
        scenario
        for item in fixture["confirmed_deferred"]
        for scenario in item.get("scenarios", [])
    }
    assert deferred == fixture_scenarios
    assert len(deferred) == 18
    for item in fixture["confirmed_deferred"]:
        assert item["status"] == "confirmed_deferred"
        assert item["id"] in decision_text
        assert item["reason"].strip() and item["reverify"].strip()
        for scenario in item.get("scenarios", []):
            assert scenario in deferred
            assert scenario in decision_text
            entry = SCENARIOS[scenario]
            assert entry["deferral_ids"] and item["id"] in entry["deferral_ids"]
            assert entry["missing_environment"]
    # 支持范围内的场景必须是整体通过或纯本地通过，不能有未分类未验/失败。
    for key, entry in SCENARIOS.items():
        if key in deferred:
            continue
        assert entry.get("support_scope", "supported_required") == "supported_required", key
        assert entry.get("overall_status") == "passed" or not entry.get("missing_environment"), key
    host_ids = {item["id"] for item in fixture["supported"]["host_platforms"]}
    assert {"macos-14-plus", "ubuntu-2404"} <= host_ids
    assert fixture["supported"]["public_outlet"]["mode"] == "loopback"
    assert "direct" in fixture["supported"]["public_outlet"]["note"]
    assert "WSL2 NAT/mirrored" in fixture["unverified_platforms"]
    assert "真实公网 direct 直连" in fixture["unverified_platforms"]

    release = Path("docs/release-checklist.md").read_text(encoding="utf-8")
    acceptance = Path("docs/acceptance-checklist.md").read_text(encoding="utf-8")
    assert "first-release-scope.json" in release
    assert "first-release-scope.json" in acceptance


def test_gate_runs_archive_check_with_pytest_options_and_filters(tmp_path: Path) -> None:
    gate_text = Path("tests/gate.sh").read_text(encoding="utf-8")
    ws = tmp_path / "repo"
    (ws / "tests" / "scripts").mkdir(parents=True)
    (ws / "tests" / "gate.sh").write_text(gate_text, encoding="utf-8")

    fake_py = tmp_path / "fake-python"
    log_path = tmp_path / "calls.jsonl"
    archive_marker = tmp_path / "archive-ran"
    archive_node = (
        "tests/scripts/test_visibility_acceptance.py::"
        "test_archived_acceptance_checkpoint_is_current_and_traceable"
    )
    fake_py.write_text(
        "#!" + sys.executable + "\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == '-c':\n"
        "    code = args[1] if len(args) > 1 else ''\n"
        "    if 'import xdist' in code:\n"
        "        raise SystemExit(int(os.environ.get('NO_XDIST', '0')))\n"
        "    if 'import playwright' in code:\n"
        "        raise SystemExit(1)\n"
        "    raise SystemExit(0)\n"
        "with open(os.environ['FAKE_LOG'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(args) + '\\n')\n"
        "if args[:2] == ['-m', 'ruff']:\n"
        "    raise SystemExit(0)\n"
        "if '-m' in args and 'pytest' in args:\n"
        f"    archive_node = {archive_node!r}\n"
        "    for idx, arg in enumerate(args):\n"
        "        if arg == archive_node and (idx == 0 or args[idx - 1] != '--deselect'):\n"
        "            open(os.environ['ARCHIVE_MARKER'], 'w').write('ran')\n"
        "            if os.environ.get('FAIL_ARCHIVE') == '1':\n"
        "                raise SystemExit(1)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)

    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=ws, check=True)
    subprocess.run(["git", "add", "tests/gate.sh"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=ws, check=True)

    def run_case(
        label: str,
        extra_args: list[str],
        *,
        checkpoint: str | None,
        fail_archive: bool,
        jobs: str = "5",
        no_xdist: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], bool]:
        log_path.write_text("", encoding="utf-8")
        archive_marker.unlink(missing_ok=True)
        env = dict(os.environ)
        env.pop("LWA_W12_CHECKPOINT", None)
        env.update(
            {
                "LWA_GATE_PYTHON": str(fake_py),
                "LWA_GATE_JOBS": jobs,
                "NO_XDIST": str(int(no_xdist)),
                "LWA_GATE_REQUIRE_PLAYWRIGHT": "0",
                "FAKE_LOG": str(log_path),
                "ARCHIVE_MARKER": str(archive_marker),
                "FAIL_ARCHIVE": "1" if fail_archive else "0",
            }
        )
        if checkpoint is not None:
            env["LWA_W12_CHECKPOINT"] = checkpoint
        proc = subprocess.run(
            ["bash", "tests/gate.sh", *extra_args],
            cwd=ws,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        parallel_ran = any("-n" in call for call in calls if "pytest" in call)
        assert parallel_ran == (jobs not in ("0", "1") and not no_xdist), f"{label}: 并行阶段未执行: {proc.stdout}\n{proc.stderr}"
        return proc, archive_marker.exists()

    invalid_checkpoint = str(tmp_path / "missing-checkpoint")
    proc, ran = run_case(
        "pytest -q", ["-q"], checkpoint=invalid_checkpoint, fail_archive=True
    )
    assert ran and proc.returncode != 0

    proc, ran = run_case(
        "pytest -q valid", ["-q"], checkpoint=invalid_checkpoint, fail_archive=False
    )
    assert ran and proc.returncode == 0

    proc, ran = run_case(
        "filtered with checkpoint",
        ["-k", "unrelated_name"],
        checkpoint=invalid_checkpoint,
        fail_archive=True,
    )
    assert ran and proc.returncode != 0

    proc, ran = run_case(
        "filtered without checkpoint",
        ["-k", "unrelated_name"],
        checkpoint=None,
        fail_archive=True,
    )
    assert not ran and proc.returncode == 0

    proc, ran = run_case(
        "collect-only",
        ["--collect-only"],
        checkpoint=invalid_checkpoint,
        fail_archive=True,
    )
    assert not ran and proc.returncode == 0

    for jobs, no_xdist in (("0", False), ("1", False), ("5", True)):
        proc, ran = run_case(
            "serial filtered", ["-k", "unrelated_name", "-q"],
            checkpoint=invalid_checkpoint, fail_archive=True, jobs=jobs, no_xdist=no_xdist,
        )
        assert ran and proc.returncode != 0
        proc, ran = run_case(
            "serial collect", ["--co"], checkpoint=invalid_checkpoint,
            fail_archive=True, jobs=jobs, no_xdist=no_xdist,
        )
        assert not ran and proc.returncode == 0
