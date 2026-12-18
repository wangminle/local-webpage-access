"""builtin_static_server 轻量静态与 SPA 回退服务测试。"""

from __future__ import annotations

import functools
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from local_webpage_access import builtin_static_server as bss


@contextmanager
def _serve_dir(root: Path, *, spa_fallback: bool):
    handler = functools.partial(
        bss._SpaFallbackHandler,
        directory=str(root),
        spa_fallback=spa_fallback,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _request(url: str, *, method: str = "GET") -> tuple[int, str]:
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def test_builtin_static_server_without_spa_fallback_returns_404(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<h1>root</h1>", encoding="utf-8")
    (tmp_path / "app.js").write_text("console.log('ok');", encoding="utf-8")
    with _serve_dir(tmp_path, spa_fallback=False) as base:
        assert _request(f"{base}/app.js") == (200, "console.log('ok');")
        status, _ = _request(f"{base}/missing/route")
        assert status == 404
        head_status, _ = _request(f"{base}/missing/route", method="HEAD")
        assert head_status == 404


def test_builtin_static_server_spa_fallback_respects_files_subdirs_and_query(
    tmp_path: Path,
) -> None:
    (tmp_path / "index.html").write_text("<h1>spa-root</h1>", encoding="utf-8")
    (tmp_path / "asset.txt").write_text("real-asset", encoding="utf-8")
    sub_html = tmp_path / "sub"
    sub_html.mkdir()
    (sub_html / "index.html").write_text("<h2>sub-html</h2>", encoding="utf-8")
    sub_htm = tmp_path / "sub2"
    sub_htm.mkdir()
    (sub_htm / "index.htm").write_text("<h2>sub-htm</h2>", encoding="utf-8")

    with _serve_dir(tmp_path, spa_fallback=True) as base:
        # 1) 真实静态文件直出
        assert _request(f"{base}/asset.txt") == (200, "real-asset")
        # 2) 子目录含 index.html / index.htm 时返回子目录自身入口
        assert _request(f"{base}/sub/") == (200, "<h2>sub-html</h2>")
        assert _request(f"{base}/sub2/") == (200, "<h2>sub-htm</h2>")
        # 3) 未命中路径回退到根 index.html（GET 与 HEAD）
        assert _request(f"{base}/dashboard/settings?tab=1") == (200, "<h1>spa-root</h1>")
        head_status, head_body = _request(f"{base}/dashboard/settings", method="HEAD")
        assert head_status == 200 and head_body == ""


def test_builtin_static_server_spa_fallback_without_root_index_returns_404(tmp_path: Path) -> None:
    (tmp_path / "only.txt").write_text("only", encoding="utf-8")
    with _serve_dir(tmp_path, spa_fallback=True) as base:
        assert _request(f"{base}/only.txt") == (200, "only")
        status, _ = _request(f"{base}/missing")
        assert status == 404


def test_builtin_static_server_main_parses_args_and_closes_on_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = []
    bound = []

    class _FakeServer:
        def __init__(self, addr, handler) -> None:
            bound.append((addr, handler))

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(bss, "ThreadingHTTPServer", _FakeServer)
    bss.main(["0", "--directory", str(tmp_path), "--bind", "127.0.0.1", "--spa-fallback"])
    assert len(bound) == 1
    assert bound[0][0] == ("127.0.0.1", 0)
    assert bound[0][1].keywords == {"directory": str(tmp_path), "spa_fallback": True}
    assert closed == [True]
