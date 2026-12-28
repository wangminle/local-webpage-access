"""P08 真实隔离 Caddy 回归：逐实例 HTTP 分享、撤销与监听关闭。

该用例直接启动本机真实 caddy 进程（随机 admin/HTTPS/HTTP 端口），不使用
Caddyfile 离线模拟器替代：
* 同一别名在 HTTPS 主入口与额外 HTTP 分享端口均可访问；
* 共享 HTTP 端口只命中已声明的分享路径，未知路径/根路径 404；
* 关闭一个别名只移除其 HTTP 路径，另一个别名与双方 HTTPS 不受影响；
* 关闭最后一条 HTTP 分享后对应监听消失，HTTPS 仍正常；
* 全程 Caddy 进程未重启，上游进程未重建（只更新路由）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import ssl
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
from local_webpage_access.visibility_routes import compile_route_plan, render_plan_config
from tests.scripts._caddy import caddy_binary, requires_caddy


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _distinct_ports(count: int) -> list[int]:
    ports: list[int] = []
    for _ in range(100):
        port = _free_port()
        if port not in ports:
            ports.append(port)
        if len(ports) == count:
            return ports
    raise AssertionError(f"无法分配 {count} 个互异端口：{ports}")


def _start_marker_server(marker: str) -> tuple[ThreadingHTTPServer, int, list[str]]:
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            paths.append(self.path)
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
    return server, port, paths


def _request(url: str, *, ssl_ctx: ssl.SSLContext | None = None, timeout: float = 3.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=ssl_ctx) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _wait_admin(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/config/", timeout=0.5).read()
            return
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    raise AssertionError("隔离 Caddy admin 未就绪")


def _wait_until(predicate, *, timeout: float = 10.0, message: str = "条件未满足") -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.1)
    raise AssertionError(f"{message}（最后错误：{last!r}）")


def _port_closed(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return False
    except OSError:
        return True


def _plan(
    workspace_id: str,
    *,
    https_port: int,
    share_port: int,
    up_a: int,
    up_b: int,
    http_aliases: tuple[str, ...],
    second_ip_http: bool = True,
) -> object:
    entries: list[dict] = [
        {
            "entry_id": "lan-https:a",
            "scope": "private",
            "access_mode": "lan",
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": https_port,
            "protocol": "https",
            "tls": "internal",
            "upstream_port": up_a,
            "instance_id": "app-a",
            "instance_identity": "id-a",
            "aliases": ("share-a",),
            "allowed_sources": ("127.0.0.0/8",),
        },
        {
            "entry_id": "lan-https:b",
            "scope": "private",
            "access_mode": "lan",
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": https_port,
            "protocol": "https",
            "tls": "internal",
            "upstream_port": up_b,
            "instance_id": "app-b",
            "instance_identity": "id-b",
            "aliases": ("share-b",),
            "allowed_sources": ("127.0.0.0/8",),
        },
    ]
    if "a" in http_aliases:
        entries.append(
            {
                "entry_id": "lan-http:a",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": share_port,
                "protocol": "http",
                "tls": "off",
                "upstream_port": up_a,
                "instance_id": "app-a",
                "instance_identity": "id-a",
                "aliases": ("share-a",),
                "allowed_sources": ("127.0.0.0/8",),
            }
        )
    if "b" in http_aliases:
        entries.append(
            {
                "entry_id": "lan-http:b",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": share_port,
                "protocol": "http",
                "tls": "off",
                "upstream_port": up_b,
                "instance_id": "app-b",
                "instance_identity": "id-b",
                "aliases": ("share-b",),
                "allowed_sources": ("127.0.0.0/8",),
            }
        )
    if second_ip_http:
        entries.append(
            {
                "entry_id": "lan-http:c",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv6",
                "listen_host": "::1",
                "listen_port": share_port,
                "protocol": "http",
                "tls": "off",
                "upstream_port": up_b,
                "instance_id": "app-c",
                "instance_identity": "id-c",
                "aliases": ("share-c",),
                "allowed_sources": ("::1/128",),
            }
        )
    return compile_route_plan(workspace_id, entries)


@requires_caddy
def test_p08_real_caddy_http_share_keep_https_close_single_and_last_share(tmp_path: Path) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口，不使用生产 admin 开关")
    binary = caddy_binary()
    assert binary is not None
    srv_a, up_a, paths_a = _start_marker_server("APP_A_OK")
    srv_b, up_b, paths_b = _start_marker_server("APP_B_OK")
    admin_port, https_port, share_port = _distinct_ports(3)
    ws = Workspace(tmp_path / "ws-p08")
    ws.ensure_workspace_dirs()
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(tmp_path),
            "XDG_DATA_HOME": str(tmp_path / "caddy-data"),
            "XDG_CONFIG_HOME": str(tmp_path / "caddy-config"),
        }
    )
    proc: subprocess.Popen[bytes] | None = None
    ssl_ctx = ssl._create_unverified_context()  # noqa: S323 — 隔离内部 CA，仅验证握手/内容

    def reload(plan) -> None:
        main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")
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
            timeout=20,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(
                "caddy reload 失败：" + result.stderr.decode("utf-8", "replace")
            )

    try:
        both = _plan(
            "ws-p08",
            https_port=https_port,
            share_port=share_port,
            up_a=up_a,
            up_b=up_b,
            http_aliases=("a", "b"),
        )
        main.write_text(render_plan_config(both, admin_port=admin_port), encoding="utf-8")
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        pid = proc.pid
        _wait_admin(admin_port)

        # A02/A03：同一别名 HTTPS 主入口与 HTTP 分享端口均命中对应上游，且互不串站。
        _wait_until(
            lambda: _request(f"https://127.0.0.1:{https_port}/share-a/", ssl_ctx=ssl_ctx)[0] == 200,
            message="HTTPS A 未就绪",
        )
        status, body = _request(f"https://127.0.0.1:{https_port}/share-a/", ssl_ctx=ssl_ctx)
        assert status == 200 and "APP_A_OK" in body
        status, body = _request(f"https://127.0.0.1:{https_port}/share-b/", ssl_ctx=ssl_ctx)
        assert status == 200 and "APP_B_OK" in body
        status, body = _request(f"http://127.0.0.1:{share_port}/share-a/")
        assert status == 200 and "APP_A_OK" in body
        status, body = _request(f"http://127.0.0.1:{share_port}/share-b/")
        assert status == 200 and "APP_B_OK" in body
        # A08：另一监听地址族 IP（::1）保留同号分享入口。
        status, body = _request(f"http://[::1]:{share_port}/share-c/")
        assert status == 200 and "APP_B_OK" in body
        # A06：未声明路径/根路径不得到达上游，也无默认站兜底。
        a_before = len(paths_a)
        b_before = len(paths_b)
        for bad_path in ("/", "/unknown/", "/share-a-extra/"):
            status, body = _request(f"http://127.0.0.1:{share_port}{bad_path}")
            assert status in (403, 404), (bad_path, status, body)
            assert "APP_A_OK" not in body and "APP_B_OK" not in body
        assert len(paths_a) == a_before and len(paths_b) == b_before

        # A07：关闭 A 的 HTTP 分享，仅移除 A 的 HTTP 路径；B HTTP 与双方 HTTPS 保持。
        without_a = _plan(
            "ws-p08",
            https_port=https_port,
            share_port=share_port,
            up_a=up_a,
            up_b=up_b,
            http_aliases=("b",),
        )
        reload(without_a)
        _wait_until(
            lambda: _request(f"http://127.0.0.1:{share_port}/share-a/")[0] in (403, 404),
            message="关闭 A 的 HTTP 分享后旧路径仍可访问",
        )
        status, body = _request(f"http://127.0.0.1:{share_port}/share-b/")
        assert status == 200 and "APP_B_OK" in body
        status, body = _request(f"https://127.0.0.1:{https_port}/share-a/", ssl_ctx=ssl_ctx)
        assert status == 200 and "APP_A_OK" in body
        status, body = _request(f"https://127.0.0.1:{https_port}/share-b/", ssl_ctx=ssl_ctx)
        assert status == 200 and "APP_B_OK" in body

        # A08：关闭 127.0.0.1 最后一条 HTTP 分享，该 IP 监听消失；另一 IP 同号分享仍可用。
        no_http_first = _plan(
            "ws-p08",
            https_port=https_port,
            share_port=share_port,
            up_a=up_a,
            up_b=up_b,
            http_aliases=(),
            second_ip_http=True,
        )
        reload(no_http_first)
        _wait_until(
            lambda: _port_closed("127.0.0.1", share_port),
            message="127.0.0.1 的 HTTP 分享端口在关闭最后一条后仍监听",
        )
        status, body = _request(f"http://[::1]:{share_port}/share-c/")
        assert status == 200 and "APP_B_OK" in body
        status, body = _request(f"https://127.0.0.1:{https_port}/share-a/", ssl_ctx=ssl_ctx)
        assert status == 200 and "APP_A_OK" in body
        status, body = _request(f"https://127.0.0.1:{https_port}/share-b/", ssl_ctx=ssl_ctx)
        assert status == 200 and "APP_B_OK" in body
        assert proc.poll() is None and proc.pid == pid

        # 再关闭另一 IP 的最后一条 HTTP 分享，所有分享监听消失；HTTPS 仍可用。
        no_http = _plan(
            "ws-p08",
            https_port=https_port,
            share_port=share_port,
            up_a=up_a,
            up_b=up_b,
            http_aliases=(),
            second_ip_http=False,
        )
        reload(no_http)
        _wait_until(
            lambda: _port_closed("::1", share_port),
            message="::1 的 HTTP 分享端口在关闭最后一条后仍监听",
        )
        assert _port_closed("127.0.0.1", share_port)
        status, body = _request(f"https://127.0.0.1:{https_port}/share-a/", ssl_ctx=ssl_ctx)
        assert status == 200 and "APP_A_OK" in body
        status, body = _request(f"https://127.0.0.1:{https_port}/share-b/", ssl_ctx=ssl_ctx)
        assert status == 200 and "APP_B_OK" in body
        assert proc.poll() is None and proc.pid == pid
        # 运行配置反映最新清单，且不含 HTTP 分享站点。
        runtime = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2)
            .read()
            .decode("utf-8")
        )
        dumped = json.dumps(runtime)
        assert str(https_port) in dumped and str(up_a) in dumped and str(up_b) in dumped
        assert f":{share_port}" not in dumped

        # 重启 Caddy 后同样保持关闭（不复开已关闭的最后一条分享）。
        proc.terminate()
        proc.wait(timeout=5)
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        _wait_admin(admin_port)
        _wait_until(
            lambda: _request(f"https://127.0.0.1:{https_port}/share-a/", ssl_ctx=ssl_ctx)[0] == 200,
            message="重启后 HTTPS 未恢复",
        )
        assert _port_closed("127.0.0.1", share_port)
        assert _port_closed("::1", share_port)
        status, body = 0, ""
        try:
            status, body = _request(f"http://127.0.0.1:{share_port}/share-a/")
        except Exception:  # noqa: BLE001 — 端口已关闭即预期
            pass
        assert status != 200 and "APP_A_OK" not in body and "APP_B_OK" not in body
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        srv_a.shutdown()
        srv_a.server_close()
        srv_b.shutdown()
        srv_b.server_close()


def _start_spa_server() -> tuple[ThreadingHTTPServer, int, list[str]]:
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            paths.append(path)
            if path in ("/", "/deep/link"):
                html = (
                    "<!doctype html><html><head>"
                    '<link rel="stylesheet" href="/app/assets/style.css">'
                    '</head><body><div id="spa">SPA_INDEX</div>'
                    '<div id="api"></div>'
                    '<script src="/app/assets/app.js"></script>'
                    "</body></html>"
                ).encode()
                self._send(200, "text/html; charset=utf-8", html)
            elif path == "/assets/style.css":
                self._send(200, "text/css", b"#spa { color: rgb(1, 2, 3); }\n")
            elif path == "/assets/app.js":
                js = (
                    "fetch('/app/api/value').then(r => r.json()).then(d => {"
                    "document.getElementById('api').textContent = 'API:' + d.value;"
                    "document.body.dataset.js = 'ok';"
                    "});"
                ).encode()
                self._send(200, "application/javascript", js)
            elif path == "/api/value":
                self._send(200, "application/json", b'{"value": 42}')
            else:
                self._send(404, "text/plain", b"not found")

        def log_message(self, fmt: str, *args) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port, paths


@requires_caddy
def test_p08_real_caddy_chrome_http_share_static_spa_assets_api_and_deep_link(
    tmp_path: Path,
) -> None:
    """A14：真实 Chrome 同时经 HTTP 分享与 HTTPS 主入口加载同一别名 SPA。"""
    from tests.scripts._browser import launch_chrome, require_playwright_sync

    sync_api = require_playwright_sync()
    binary = caddy_binary()
    assert binary is not None
    server, upstream_port, upstream_paths = _start_spa_server()
    admin_port, https_port, share_port = _distinct_ports(3)
    ws = Workspace(tmp_path / "ws-a14")
    ws.ensure_workspace_dirs()
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(tmp_path),
            "XDG_DATA_HOME": str(tmp_path / "caddy-data"),
            "XDG_CONFIG_HOME": str(tmp_path / "caddy-config"),
        }
    )
    proc: subprocess.Popen[bytes] | None = None
    browser = None
    try:
        plan = compile_route_plan(
            "ws-a14",
            [
                {
                    "entry_id": "https:spa", "scope": "private", "access_mode": "lan",
                    "address_family": "ipv4", "listen_host": "127.0.0.1",
                    "listen_port": https_port, "protocol": "https", "tls": "internal",
                    "upstream_port": upstream_port, "instance_id": "spa-app",
                    "instance_identity": "id-spa", "aliases": ("app",),
                    "allowed_sources": ("127.0.0.0/8",),
                },
                {
                    "entry_id": "http:spa", "scope": "private", "access_mode": "lan",
                    "address_family": "ipv4", "listen_host": "127.0.0.1",
                    "listen_port": share_port, "protocol": "http", "tls": "off",
                    "upstream_port": upstream_port, "instance_id": "spa-app",
                    "instance_identity": "id-spa", "aliases": ("app",),
                    "allowed_sources": ("127.0.0.0/8",),
                },
            ],
        )
        main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")
        proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        _wait_admin(admin_port)
        _wait_until(lambda: _request(f"http://127.0.0.1:{share_port}/app/")[0] == 200, message="HTTP SPA 未就绪")
        _wait_until(
            lambda: _request(f"https://127.0.0.1:{https_port}/app/", ssl_ctx=ssl._create_unverified_context())[0] == 200,
            message="HTTPS SPA 未就绪",
        )
        with sync_api.sync_playwright() as pw:
            browser = launch_chrome(pw)
            context = browser.new_context(ignore_https_errors=True)
            for scheme in ("http", "https"):
                port = share_port if scheme == "http" else https_port
                page = context.new_page()
                console_errors: list[str] = []
                page.on("pageerror", lambda exc: console_errors.append(str(exc)))
                responses: list[tuple[int, str]] = []
                page.on("response", lambda resp: responses.append((resp.status, resp.url)))
                for path in ("/app/", "/app/deep/link"):
                    url = f"{scheme}://127.0.0.1:{port}{path}"
                    resp = page.goto(url, wait_until="networkidle")
                    assert resp is not None and resp.status == 200, (url, resp and resp.status)
                    page.wait_for_function(
                        "() => document.body.dataset.js === 'ok' && document.getElementById('api').textContent === 'API:42'",
                        timeout=10000,
                    )
                    assert page.url == url, (page.url, url)
                    assert page.locator("#spa").inner_text() == "SPA_INDEX"
                    color = page.eval_on_selector("#spa", "el => getComputedStyle(el).color")
                    assert color == "rgb(1, 2, 3)", color
                    # 深链接刷新也必须保持内容与资源。
                    page.reload(wait_until="networkidle")
                    page.wait_for_function(
                        "() => document.body.dataset.js === 'ok' && document.getElementById('api').textContent === 'API:42'",
                        timeout=10000,
                    )
                    assert page.url == url
                assert not console_errors, console_errors
                asset_responses = [
                    (status, url)
                    for status, url in responses
                    if url.endswith("/app/assets/app.js")
                    or url.endswith("/app/assets/style.css")
                    or url.endswith("/app/api/value")
                ]
                assert any("/app/assets/app.js" in u and s == 200 for s, u in asset_responses)
                assert any("/app/assets/style.css" in u and s == 200 for s, u in asset_responses)
                assert any("/app/api/value" in u and s == 200 for s, u in asset_responses)
                assert all(s == 200 for s, _ in asset_responses), asset_responses
                page.close()
            browser.close()
            browser = None
        # HTTP 分享与 HTTPS 均只转发到同一上游，路径前缀已剥离。
        assert any(p == "/deep/link" for p in upstream_paths)
        assert any(p == "/api/value" for p in upstream_paths)
    finally:
        # 先停 Caddy：浏览器清理若卡住或被中断，也不会遗留孤儿网关进程。
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001 — 避免遮蔽用例原始失败
                pass
        server.shutdown()
        server.server_close()


# ---- A14：--follow-alias-base 的真实 Vite 构建 -------------------------------

_VITE_ENV = "LWA_TEST_VITE"

_VITE_FILES = {
    "package.json": '{"name": "a14-vite", "private": true, "type": "module"}\n',
    "vite.config.js": "export default { base: process.env.VITE_BASE || '/' };\n",
    "index.html": (
        '<!doctype html><html><head><title>A14</title></head><body>'
        '<div id="spa"></div><div id="api"></div><div id="moved"></div>'
        '<a id="go" href="#">go</a>'
        '<script type="module" src="/src/main.js"></script></body></html>\n'
    ),
    "src/style.css": "#spa { color: rgb(1, 2, 3); }\n",
    "src/main.js": """\
import './style.css';
const base = import.meta.env.BASE_URL;
const render = () => {
  document.getElementById('spa').textContent = 'VITE:' + location.pathname.slice(base.length - 1);
};
render();
document.getElementById('go').addEventListener('click', (event) => {
  event.preventDefault();
  history.pushState({}, '', base + 'deep/link');
  render();
});
const load = (path, id) => fetch(base + path).then((r) => r.json()).then((d) => {
  document.getElementById(id).textContent = String(d.value);
});
Promise.all([load('api/value', 'api'), load('api/moved', 'moved')]).then(() => {
  document.body.dataset.js = 'ok';
});
""",
}


def _start_dist_server(dist: Path, alias: str) -> tuple[ThreadingHTTPServer, int, list[str]]:
    """按 SPA 语义托管构建产物：静态文件、API、别名内重定向与深链接回退。"""
    paths: list[str] = []
    types = {".js": "text/javascript", ".css": "text/css", ".html": "text/html; charset=utf-8"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            paths.append(path)
            if path == "/api/moved":
                self.send_response(302)
                self.send_header("Location", f"/{alias}/api/value")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            target = dist / path.lstrip("/")
            if path == "/api/value":
                status, ctype, body = 200, "application/json", b'{"value": 42}'
            elif target.is_file():
                status, ctype, body = 200, types.get(target.suffix, "text/plain"), target.read_bytes()
            elif "." in path.rsplit("/", 1)[-1]:
                status, ctype, body = 404, "text/plain", b"not found"
            else:
                status, ctype, body = 200, types[".html"], (dist / "index.html").read_bytes()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1]), paths


@requires_caddy
def test_p08_real_vite_follow_alias_base_over_http_share_and_https(tmp_path: Path) -> None:
    """A14：跟随别名的真实 Vite 产物在 HTTP 分享与 HTTPS 主入口均可用。"""
    vite = Path(os.environ.get(_VITE_ENV, "")) / "bin" / "vite.js"
    node = shutil.which("node")
    if not os.environ.get(_VITE_ENV) or not vite.is_file() or node is None:
        pytest.skip(f"设置 {_VITE_ENV}=<node_modules/vite 目录> 以启用真实 Vite 构建")
    from local_webpage_access.instance_settings import effective_build_env
    from local_webpage_access.models import (
        InstanceManifest,
        Kind,
        ResourceProfile,
        Runtime,
        ServingMode,
        StaticConfig,
    )
    from tests.scripts._browser import launch_chrome, require_playwright_sync

    sync_api = require_playwright_sync()
    binary = caddy_binary()
    assert binary is not None

    alias = "vite-app"
    manifest = InstanceManifest(
        id="vite-app",
        name="Vite",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(routeMode="name", routeHost=alias),
        buildBaseFromAlias=True,
    )
    project = tmp_path / "vite-project"
    for name, text in _VITE_FILES.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    build = subprocess.run(
        [node, str(vite), "build"],
        cwd=project,
        env={**os.environ, **effective_build_env(manifest)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert build.returncode == 0, build.stdout + build.stderr
    index = (project / "dist" / "index.html").read_text(encoding="utf-8")
    assets = re.findall(r'(?:src|href)="([^"#]+)"', index)
    assert assets and all(item.startswith(f"/{alias}/assets/") for item in assets), assets

    server, upstream_port, upstream_paths = _start_dist_server(project / "dist", alias)
    admin_port, https_port, share_port = _distinct_ports(3)
    base_entry = {
        "scope": "private", "access_mode": "lan", "address_family": "ipv4",
        "listen_host": "127.0.0.1", "upstream_port": upstream_port,
        "instance_id": alias, "instance_identity": "id-vite", "aliases": (alias,),
        "allowed_sources": ("127.0.0.0/8",),
    }
    plan = compile_route_plan(
        "ws-a14-vite",
        [
            {**base_entry, "entry_id": "https:vite", "listen_port": https_port,
             "protocol": "https", "tls": "internal"},
            {**base_entry, "entry_id": "http:vite", "listen_port": share_port,
             "protocol": "http", "tls": "off"},
        ],
    )
    main = tmp_path / "Caddyfile"
    main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "caddy-data"),
        "XDG_CONFIG_HOME": str(tmp_path / "caddy-config"),
    }
    proc = subprocess.Popen(
        [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        _wait_admin(admin_port)
        insecure = ssl._create_unverified_context()  # noqa: S323 — 隔离内部 CA
        origins = (f"http://127.0.0.1:{share_port}", f"https://127.0.0.1:{https_port}")
        for origin in origins:
            _wait_until(
                lambda origin=origin: _request(f"{origin}/{alias}/", ssl_ctx=insecure)[0] == 200,
                message=f"{origin} 未就绪",
            )
        ready = (
            "() => document.body.dataset.js === 'ok'"
            " && document.getElementById('api').textContent === '42'"
            " && document.getElementById('moved').textContent === '42'"
        )
        with sync_api.sync_playwright() as pw:
            browser = launch_chrome(pw)
            context = browser.new_context(ignore_https_errors=True)
            for origin in origins:
                page = context.new_page()
                errors: list[str] = []
                responses: list[tuple[int, str]] = []
                page.on("pageerror", lambda exc, errors=errors: errors.append(str(exc)))
                page.on(
                    "response",
                    lambda resp, responses=responses: responses.append((resp.status, resp.url)),
                )
                page.goto(f"{origin}/{alias}/", wait_until="networkidle")
                page.wait_for_function(ready, timeout=10000)
                assert page.locator("#spa").inner_text() == "VITE:/"
                assert (
                    page.eval_on_selector("#spa", "el => getComputedStyle(el).color")
                    == "rgb(1, 2, 3)"
                )
                # 前端路由跳转后刷新深链接，仍留在原协议、原端口和别名内。
                page.click("#go")
                page.reload(wait_until="networkidle")
                page.wait_for_function(ready, timeout=10000)
                assert page.url == f"{origin}/{alias}/deep/link"
                assert page.locator("#spa").inner_text() == "VITE:/deep/link"
                assert not errors, errors
                own = [(status, url) for status, url in responses if "favicon" not in url]
                assert all(url.startswith(f"{origin}/{alias}/") for _, url in own), own
                assert all(status in (200, 302, 304) for status, _ in own), own
                page.close()
            browser.close()
        assert any(path.startswith("/assets/") for path in upstream_paths)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        server.shutdown()
        server.server_close()


# ---- A20：真实监管进程 + 真实 Caddy 崩溃恢复 ----------------------------------

@requires_caddy
@pytest.mark.skipif(os.name == "nt", reason="SIGKILL 与进程组语义仅适用于 POSIX")
def test_p08_a20_real_supervisor_recovers_killed_caddy_without_reviving_revoked_share(
    tmp_path: Path,
) -> None:
    """A20：杀掉真实 Caddy 后由监管进程恢复；撤销、缺依赖和停用均生效。

    监管进程走生产入口且不打桩；仅授权本机 LAN 地址 /32，同网段其他设备会被拒绝。
    """
    from local_webpage_access.gateway_service import (
        GatewayState,
        read_state,
        write_state,
    )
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
    from local_webpage_access.registry import Registry
    from local_webpage_access.service_failures import FAILURE_BINARY_MISSING
    from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
    from local_webpage_access.visibility_store import ensure_instance_identity, set_instance_policy

    binary = caddy_binary()
    assert binary is not None
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    # conftest 在用例进程内屏蔽了网卡探测；这里与监管进程一样在独立进程中读取。
    lan_ip = subprocess.run(
        [
            sys.executable,
            "-c",
            "from local_webpage_access.lan_network import lan_candidates\n"
            "print(next((c.address for c in lan_candidates() or () if c.trusted), ''))",
        ],
        env={**os.environ, "PYTHONPATH": src_dir},
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout.strip()
    if not lan_ip:
        pytest.skip("本机没有可信的私有 LAN 地址，无法核实真实私网入口")

    # 独立 PATH：caddy 只经由可删除的符号链接可见，用于模拟依赖缺失。
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("openssl", "lsof", "ps", "ifconfig", "ip"):
        found = shutil.which(tool)
        if found:
            (bin_dir / tool).symlink_to(found)
    caddy_link = bin_dir / "caddy"
    caddy_link.symlink_to(binary)
    other_dirs = [
        item
        for item in os.environ.get("PATH", "").split(os.pathsep)
        if item and not (Path(item) / "caddy").exists()
    ]

    admin_port, https_port, share_port, host_port = _distinct_ports(4)
    ws = Workspace(tmp_path / "ws-a20")
    init_workspace(ws.root, static_gateway="caddy", start_manager=False)
    text = ws.config_path.read_text(encoding="utf-8")
    text, n1 = re.subn(r"(?m)^gatewayTlsPort:.*$", f"gatewayTlsPort: {https_port}", text)
    text, n2 = re.subn(r"(?m)^staticGatewayPort:.*$", f"staticGatewayPort: {share_port}", text)
    text, n3 = re.subn(
        r"(?m)^visibility:$", f'visibility:\\n  lanNetworks: ["{lan_ip}/32"]', text
    )
    assert (n1, n2, n3) == (1, 1, 1)
    ws.config_path.write_text(text, encoding="utf-8")
    (ws.run / "admin-port").write_text(f"{admin_port}\n", encoding="utf-8")
    for root in (ws.app_public("demo"), ws.app_current("demo")):
        root.mkdir(parents=True, exist_ok=True)
        (root / "index.html").write_text("A20_DEMO_OK", encoding="utf-8")
    manifest = InstanceManifest(
        id="demo",
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=host_port, routeMode="name", routeHost="demo"),
        desiredState=DesiredState.RUNNING,
        status=Status.RUNNING,
    )
    manifest.save(ws.app_manifest_path("demo"))

    def set_share(scopes: list[str]) -> None:
        reg = Registry(ws.db_path)
        reg.open()
        try:
            set_instance_policy(
                reg, "demo", InstanceVisibilityPolicy(private=["lan"], httpShareScopes=scopes)
            )
        finally:
            reg.close()

    reg = Registry(ws.db_path)
    reg.open()
    try:
        reg.upsert_from_manifest(manifest)
        ensure_instance_identity(reg, "demo", default_private=["lan"])
    finally:
        reg.close()
    set_share(["lan"])
    write_state(ws, GatewayState(enabled=True, port=https_port, admin_port=admin_port))

    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(
        {
            "HOME": str(tmp_path),
            "PATH": os.pathsep.join([str(bin_dir), *other_dirs]),
            "PYTHONPATH": src_dir,
        }
    )
    log_path = tmp_path / "supervisor.log"
    insecure = ssl._create_unverified_context()  # noqa: S323 — 隔离内部 CA
    https_url = f"https://{lan_ip}:{https_port}/demo/"
    share_url = f"http://{lan_ip}:{share_port}/demo/"
    pid_path = ws.run / "caddy.pid"

    def master_pid() -> int:
        return int(pid_path.read_text(encoding="utf-8").strip())

    def serves(url: str) -> bool:
        status, body = _request(url, ssl_ctx=insecure)
        return status == 200 and "A20_DEMO_OK" in body

    def wait(predicate, message: str) -> None:
        try:
            _wait_until(predicate, timeout=60, message=message)
        except AssertionError as exc:
            raise AssertionError(
                f"{exc}\n{log_path.read_text(encoding='utf-8', errors='replace')[-4000:]}"
            ) from exc

    with log_path.open("wb") as log_file:
        supervisor = subprocess.Popen(
            [
                sys.executable, "-m", "local_webpage_access.gateway_service",
                "--workspace", str(ws.root), "--poll", "0.3",
            ],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env=env,
        )
    try:
        wait(lambda: serves(https_url) and serves(share_url), "监管进程未拉起双协议入口")

        # 等监管进程完成首启核实、进入探活循环，再制造运行期崩溃。
        wait(
            lambda: "前台监管就绪" in (ws.logs / "gateway.log").read_text(encoding="utf-8"),
            "监管进程未进入探活循环",
        )

        # 1) 崩溃：监管进程不变，换新 master，HTTPS 与已授权分享都恢复。
        first = master_pid()
        os.kill(first, signal.SIGKILL)
        wait(
            lambda: master_pid() != first and serves(https_url) and serves(share_url),
            "Caddy 被杀后未恢复双协议入口",
        )
        assert supervisor.poll() is None

        # 2) 撤销分享后再次崩溃：只恢复 HTTPS，旧 HTTP 不复活。
        second = master_pid()
        set_share([])
        os.kill(second, signal.SIGKILL)
        wait(lambda: master_pid() != second and serves(https_url), "撤销后未恢复 HTTPS")
        assert _port_closed(lan_ip, share_port)
        state = read_state(ws)
        assert state is not None and state.enabled is True

        # 3) 依赖缺失：停止重试并给出类别，不由 builtin 或明文入口顶替。
        third = master_pid()
        caddy_link.unlink()
        os.kill(third, signal.SIGKILL)

        def stopped_for_missing_binary() -> bool:
            current = read_state(ws)
            return bool(current and current.recovery_stopped_reason)

        wait(stopped_for_missing_binary, "缺少 Caddy 时未停止恢复")
        state = read_state(ws)
        assert state is not None and state.enabled is True
        assert state.last_failure_category == FAILURE_BINARY_MISSING
        assert state.recovery_next_retry_at is None
        for port in (https_port, share_port):
            assert _port_closed(lan_ip, port), port
        assert _port_closed("127.0.0.1", host_port)
        assert supervisor.poll() is None

        # 4) 用户停用：监管进程正常退出，依赖恢复后也不再拉起。
        state.enabled = False
        write_state(ws, state)
        assert supervisor.wait(timeout=30) == 0
        caddy_link.symlink_to(binary)
        time.sleep(1)
        assert _port_closed("127.0.0.1", admin_port)
        assert _port_closed(lan_ip, https_port)
    finally:
        if supervisor.poll() is None:
            supervisor.terminate()
            try:
                supervisor.wait(timeout=20)
            except subprocess.TimeoutExpired:
                supervisor.kill()
                supervisor.wait(timeout=5)
        # 仅当 admin 端口仍由本用例的 master 监听时按 pidfile 兜底清理。
        if not _port_closed("127.0.0.1", admin_port) and pid_path.is_file():
            os.kill(master_pid(), signal.SIGKILL)


@requires_caddy
def test_http_share_502_disables_copy_in_chrome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """BUG-1588：网关监听仍正常、后端退出时，真实 502 必须撤掉复制入口。"""
    from dataclasses import replace

    from local_webpage_access import visibility_status as status
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
        write_route_manifest,
    )
    from local_webpage_access.visibility_store import set_instance_policy
    from tests.scripts._browser import launch_chrome, require_playwright_sync
    from tests.scripts.test_visibility_http_share_p04_p05 import _alias_ws

    sync_api = require_playwright_sync()
    ws, registry, config, evidence = _alias_ws(tmp_path, monkeypatch)
    import ipaddress

    from local_webpage_access import visibility_policy

    # 只在夹具内将回环视为 LAN，真实监听和来源校验均限制在本机。
    monkeypatch.setattr(
        visibility_policy, "LAN_PRIVATE_RANGES",
        (*visibility_policy.LAN_PRIVATE_RANGES, ipaddress.ip_network("127.0.0.0/8")),
    )
    server, backend, _ = _start_marker_server("SHARE_502")
    admin, https, share = _distinct_ports(3)
    config = config.model_copy(update={"gatewayTlsPort": https, "staticGatewayPort": share})
    proc = None
    try:
        set_instance_policy(registry, "demo", {"private": ["lan"], "httpShareScopes": ["lan"]})
        plan = compile_workspace_routes_from_state(ws, config, registry, lan_evidence=evidence)
        set_instance_policy(registry, "demo", {
            "private": ["lan"], "httpShareScopes": ["lan"], "lanNetworks": ["127.0.0.0/8"],
        })
        routes = tuple(
            replace(
                route, listen_host="127.0.0.1", upstream_port=backend,
                tls_names=("127.0.0.1",) if route.protocol == "https" else (),
                allowed_sources=("127.0.0.0/8",),
            )
            for route in plan.routes if route.scope == "private"
        )
        plan = replace(plan, routes=routes)
        write_route_manifest(ws, plan)
        main = ws.static_gateway / "Caddyfile"
        main.write_text(render_plan_config(plan, admin_port=admin), encoding="utf-8")
        proc = subprocess.Popen(
            [caddy_binary(), "run", "--config", str(main), "--adapter", "caddyfile"],
            env=dict(os.environ, HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path / "data"),
                     XDG_CONFIG_HOME=str(tmp_path / "cfg")),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        _wait_admin(admin)
        helpers = Path(status.__file__).parent / "manager_static" / "helpers.js"
        url = f"http://127.0.0.1:{share}/demo/"
        with sync_api.sync_playwright() as pw:
            browser = launch_chrome(pw)
            try:
                page = browser.new_page()
                page.add_script_tag(path=str(helpers))
                for online in (True, False):
                    if not online:
                        server.shutdown()
                        server.server_close()
                    code, body = _request(url)
                    assert code == (200 if online else 502)
                    assert ("SHARE_502" in body) == online
                    snap = status.collect_visibility_snapshot(
                        ws, config=config, registry=registry, gateway_running=True,
                        host_ports={"demo": backend},
                        runtime_loader=lambda: json.loads(_request(f"http://127.0.0.1:{admin}/config/")[1]),
                        listener_checker=status._make_socket_listener_checker(workspace_root=str(ws.root)),
                        host_port_checker=status._make_host_port_checker(),
                    )
                    item = snap["instances"]["demo"]
                    assert item["httpShare"]["verified"] is online, item["httpShare"]
                    assert status.evaluate_http_share_doctor(snap)["status"] == ("ok" if online else "fail")
                    info = page.evaluate("d => window.LWA.httpShareInfo(d, 'lan')", item)
                    assert info["verified"] is online
                    assert info["url"] == (url if online else "")
                    assert proc.poll() is None
            finally:
                browser.close()
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait(timeout=10)
        server.shutdown()
        server.server_close()
        registry.close()
