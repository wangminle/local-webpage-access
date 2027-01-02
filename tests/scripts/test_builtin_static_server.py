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


# ---- W03/H3 受限静态读取：链接与越界不可读出根外标记 --------------------------


def test_w03_3_h3_direct_and_head_symlink_cannot_read_outside_marker(
    tmp_path: Path,
) -> None:
    site = tmp_path / "public"
    site.mkdir()
    (site / "index.html").write_text("safe-index", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE-MARKER-H3", encoding="utf-8")
    (site / "leak.txt").symlink_to(outside / "secret.txt")
    with _serve_dir(site, spa_fallback=False) as base:
        for method in ("GET", "HEAD"):
            status, body = _request(f"{base}/leak.txt", method=method)
            assert "OUTSIDE-MARKER-H3" not in body
            assert status in (403, 404)
        # 正常文件与 head 仍工作
        assert _request(f"{base}/index.html")[0] == 200
        head_status, head_body = _request(f"{base}/index.html", method="HEAD")
        assert head_status == 200 and head_body == ""


def test_w03_3_h3_directory_index_and_spa_root_index_symlink_never_escape(
    tmp_path: Path,
) -> None:
    site = tmp_path / "public"
    (site / "sub").mkdir(parents=True)
    (site / "sub" / "ok.txt").write_text("ok-sub", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.html").write_text("OUTSIDE-MARKER-H3-INDEX", encoding="utf-8")
    (site / "sub" / "index.html").symlink_to(outside / "secret.html")
    with _serve_dir(site, spa_fallback=False) as base:
        # 目录首页可为安全目录列表，但不得读取链接指向的根外内容
        status, body = _request(f"{base}/sub/")
        assert status in (200, 403, 404)
        assert "OUTSIDE-MARKER-H3-INDEX" not in body
        leak_status, leak_body = _request(f"{base}/sub/index.html")
        assert leak_status in (403, 404)
        assert "OUTSIDE-MARKER-H3-INDEX" not in leak_body
    # 根 index 链接：直连与 SPA 回退均不得返回根外标记
    site2 = tmp_path / "public2"
    site2.mkdir()
    (site2 / "asset.txt").write_text("asset-ok", encoding="utf-8")
    (site2 / "index.html").symlink_to(outside / "secret.html")
    with _serve_dir(site2, spa_fallback=True) as base:
        for path in ("/", "/route/deep"):
            status, body = _request(f"{base}{path}")
            assert "OUTSIDE-MARKER-H3-INDEX" not in body
        assert _request(f"{base}/asset.txt") == (200, "asset-ok")


def test_w03_3_h3_normal_site_direct_dir_index_and_spa_still_served(
    tmp_path: Path,
) -> None:
    (tmp_path / "index.html").write_text("spa-root", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "index.html").write_text("sub-index", encoding="utf-8")
    with _serve_dir(tmp_path, spa_fallback=True) as base:
        assert _request(f"{base}/sub/") == (200, "sub-index")
        assert _request(f"{base}/route") == (200, "spa-root")
