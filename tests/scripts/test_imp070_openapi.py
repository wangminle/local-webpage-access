"""IMP-070 二期：OpenAPI JSON 拉取与静默回退。"""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
import time

from local_webpage_access.access import (
    _OPENAPI_MAX_BYTES,
    _fetch_json,
    _load_openapi_methods,
)
from local_webpage_access.config import Config


class _OpenApiHandler(http.server.BaseHTTPRequestHandler):
    STATUS = 200
    BODY = b'{"openapi":"3.1.0","paths":{}}'
    CONTENT_TYPE = "application/json"
    CONTENT_LENGTH = None
    SEND_CONTENT_LENGTH = True

    def do_GET(self):  # noqa: N802
        self.send_response(self.STATUS)
        self.send_header("Content-Type", self.CONTENT_TYPE)
        if self.SEND_CONTENT_LENGTH:
            length = len(self.BODY) if self.CONTENT_LENGTH is None else self.CONTENT_LENGTH
            self.send_header("Content-Length", str(length))
        self.end_headers()
        try:
            self.wfile.write(self.BODY)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # noqa: ARG002
        pass


def _serve(**attrs):
    cls = type("_H", (_OpenApiHandler,), attrs)
    httpd = socketserver.TCPServer(("127.0.0.1", 0), cls)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    return port, httpd


def _url(port: int) -> str:
    return f"http://127.0.0.1:{port}/openapi.json"


def test_fetch_json_returns_object_for_2xx_json():
    port, httpd = _serve()
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc == {"openapi": "3.1.0", "paths": {}}


def test_fetch_json_rejects_html():
    port, httpd = _serve(
        BODY=b"<!doctype html><html></html>",
        CONTENT_TYPE="text/html",
    )
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_401():
    port, httpd = _serve(STATUS=401, BODY=b'{"detail":"Unauthorized"}')
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_404():
    port, httpd = _serve(STATUS=404, BODY=b'{"detail":"Not Found"}')
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_invalid_json():
    port, httpd = _serve(BODY=b"not-json", CONTENT_TYPE="application/json")
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_oversized_declared_body():
    port, httpd = _serve(BODY=b"{}", CONTENT_LENGTH=_OPENAPI_MAX_BYTES + 1)
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_oversized_stream_without_content_length():
    port, httpd = _serve(
        BODY=b" " * (_OPENAPI_MAX_BYTES + 1),
        SEND_CONTENT_LENGTH=False,
    )
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


class _ContinuousJsonHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        deadline = time.monotonic() + 3
        try:
            while time.monotonic() < deadline:
                self.wfile.write(b" " * 4096)
                self.wfile.flush()
                time.sleep(0.005)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # noqa: ARG002
        pass


class _ChunkedDelayedTrailerJsonHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        body = b'{"openapi":"3.1.0","paths":{}}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            self.wfile.write(f"{len(body):X}\r\n".encode() + body + b"\r\n")
            self.wfile.flush()
            for octet in b"0\r\n\r\n":
                time.sleep(0.08)
                self.wfile.write(bytes([octet]))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # noqa: ARG002
        pass


def test_fetch_json_rejects_chunked_body_completed_after_deadline():
    httpd = socketserver.ThreadingTCPServer(
        ("127.0.0.1", 0), _ChunkedDelayedTrailerJsonHandler
    )
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    started = time.monotonic()
    try:
        doc = _fetch_json(_url(port), timeout=0.2)
        elapsed = time.monotonic() - started
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None
    assert elapsed < 0.35


def test_fetch_json_enforces_total_read_timeout_for_continuous_response():
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _ContinuousJsonHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    started = time.monotonic()
    try:
        doc = _fetch_json(_url(port), timeout=0.1)
        elapsed = time.monotonic() - started
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None
    assert elapsed < 1.0


class _SlowDripJsonHandler(http.server.BaseHTTPRequestHandler):
    """每 20 ms 只吐 1 字节、持续 3 秒：单次 read 会被拖过总时限。"""

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        deadline = time.monotonic() + 3
        try:
            while time.monotonic() < deadline:
                self.wfile.write(b" ")
                self.wfile.flush()
                time.sleep(0.02)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # noqa: ARG002
        pass


def test_fetch_json_bounds_slow_drip_read_time():
    """慢速滴流的响应也必须按总时限放弃，而不是等单块读满（BUG-1042）。"""
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _SlowDripJsonHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    started = time.monotonic()
    try:
        doc = _fetch_json(_url(port), timeout=0.2)
        elapsed = time.monotonic() - started
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None
    assert elapsed < 1.5


def test_fetch_json_accepts_openapi_plus_json_type():
    spec = {"openapi": "3.0.0", "paths": {"/api/x": {"get": {}}}}
    port, httpd = _serve(
        BODY=json.dumps(spec).encode(),
        CONTENT_TYPE="application/openapi+json",
    )
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc == spec


def test_load_openapi_methods_prefers_alias_entry(monkeypatch):
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("/demo/openapi.json"):
            return {
                "openapi": "3.1.0",
                "paths": {"/api/auth/login": {"post": {"responses": {"200": {}}}}},
            }
        raise AssertionError(f"should stop after alias hit: {url}")

    monkeypatch.setattr("local_webpage_access.access._fetch_json", fake_fetch)
    methods = _load_openapi_methods(
        Config(staticGateway="caddy", staticGatewayPort=8080),
        "demo",
        host_port=18001,
    )
    assert methods["/api/auth/login"] == frozenset({"post"})
    assert calls == ["http://127.0.0.1:8080/demo/openapi.json"]


def test_load_openapi_methods_falls_back_to_host_port(monkeypatch):
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("/demo/openapi.json"):
            return None
        return {
            "openapi": "3.1.0",
            "paths": {"/api/x": {"get": {"responses": {"200": {}}}}},
        }

    monkeypatch.setattr("local_webpage_access.access._fetch_json", fake_fetch)
    methods = _load_openapi_methods(
        Config(staticGateway="caddy", staticGatewayPort=8080),
        "demo",
        host_port=18001,
    )
    assert methods["/api/x"] == frozenset({"get"})
    assert calls == [
        "http://127.0.0.1:8080/demo/openapi.json",
        "http://127.0.0.1:18001/openapi.json",
    ]


def test_load_openapi_methods_empty_when_unavailable(monkeypatch):
    monkeypatch.setattr("local_webpage_access.access._fetch_json", lambda *a, **k: None)
    assert (
        _load_openapi_methods(
            Config(staticGateway="caddy", staticGatewayPort=8080),
            "demo",
            host_port=18001,
        )
        == {}
    )


def test_load_openapi_methods_skips_plain_json_and_falls_back(monkeypatch):
    """别名入口普通 JSON 不得当 OpenAPI，应继续试容器直连。"""
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("/demo/openapi.json"):
            return {"paths": {"/api/items": {"post": None}}}
        return {
            "openapi": "3.1.0",
            "paths": {"/api/real": {"post": {"responses": {"200": {}}}}},
        }

    monkeypatch.setattr("local_webpage_access.access._fetch_json", fake_fetch)
    methods = _load_openapi_methods(
        Config(staticGateway="caddy", staticGatewayPort=8080),
        "demo",
        host_port=18001,
    )
    assert methods["/api/real"] == frozenset({"post"})
    assert "/api/items" not in methods
    assert calls == [
        "http://127.0.0.1:8080/demo/openapi.json",
        "http://127.0.0.1:18001/openapi.json",
    ]


class _RedirectOpenApiHandler(http.server.BaseHTTPRequestHandler):
    """别名 /demo/openapi.json 302 到另一应用；直连 /openapi.json 才是本应用。"""

    OTHER_SPEC = {"openapi": "3.1.0", "paths": {"/other/only": {"get": {"responses": {}}}}}
    OWN_SPEC = {"openapi": "3.1.0", "paths": {"/api/demo": {"post": {"responses": {}}}}}

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/demo/openapi.json":
            loc = f"http://127.0.0.1:{self.server.server_address[1]}/other/openapi.json"
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/other/openapi.json":
            body = json.dumps(self.OTHER_SPEC).encode()
        elif path == "/openapi.json":
            body = json.dumps(self.OWN_SPEC).encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: ARG002
        pass


def test_fetch_json_does_not_follow_redirect():
    httpd = socketserver.TCPServer(("127.0.0.1", 0), _RedirectOpenApiHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    try:
        doc = _fetch_json(f"http://127.0.0.1:{port}/demo/openapi.json")
        followed = _fetch_json(f"http://127.0.0.1:{port}/other/openapi.json")
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None
    assert followed == _RedirectOpenApiHandler.OTHER_SPEC


def test_load_openapi_methods_ignores_cross_alias_redirect():
    """别名规范 302 到另一应用时，不得拿对方规范解释本实例。"""
    httpd = socketserver.TCPServer(("127.0.0.1", 0), _RedirectOpenApiHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    try:
        methods = _load_openapi_methods(
            Config(staticGateway="caddy", staticGatewayPort=port),
            "demo",
            host_port=port,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert methods == {"/api/demo": frozenset({"post"})}
