"""内置轻量静态文件服务器（BUG-1063：支持 SPA history 路由回退）。

当 ``static_gateway`` 在 ``builtin`` 模式下启用前端 SPA 站点（``spa_fallback=True``）
时，由 ``python -u -m local_webpage_access.builtin_static_server`` 启动。
语义与 Caddy 的 ``try_files {path} {path}/ /index.html`` 对齐：
- 磁盘上存在对应文件，或目录内存在 ``index.html`` / ``index.htm``：正常提供；
- 否则若站点根存在 ``index.html``：改写为 ``/index.html`` 返回 200；
- 根不存在 ``index.html``：按标准 ``SimpleHTTPRequestHandler`` 返回 404。
"""

from __future__ import annotations

import argparse
import functools
import os
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class _SpaFallbackHandler(SimpleHTTPRequestHandler):
    """在 ``SimpleHTTPRequestHandler`` 基础上增加 SPA history 路由回退。"""

    def __init__(self, *args, spa_fallback: bool = False, **kwargs) -> None:
        self._spa_fallback = spa_fallback
        super().__init__(*args, **kwargs)

    def _maybe_rewrite_spa(self) -> None:
        if not self._spa_fallback:
            return
        raw_path = urllib.parse.urlsplit(self.path).path
        translated = Path(self.translate_path(raw_path))
        if translated.is_file():
            return
        if translated.is_dir() and (
            (translated / "index.html").is_file() or (translated / "index.htm").is_file()
        ):
            return
        root_index = Path(self.directory) / "index.html"
        if root_index.is_file():
            self.path = "/index.html"

    def do_GET(self) -> None:  # noqa: N802
        self._maybe_rewrite_spa()
        super().do_GET()

    def do_HEAD(self) -> None:  # noqa: N802
        self._maybe_rewrite_spa()
        super().do_HEAD()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="LWA builtin static HTTP server")
    parser.add_argument("port", type=int, help="Listen port")
    parser.add_argument("--directory", "-d", default=os.getcwd(), help="Root directory")
    parser.add_argument("--bind", "-b", default="0.0.0.0", help="Bind address")
    parser.add_argument(
        "--spa-fallback",
        action="store_true",
        help="Fallback unmatched paths to /index.html",
    )
    args = parser.parse_args(argv)
    handler = functools.partial(
        _SpaFallbackHandler,
        directory=args.directory,
        spa_fallback=args.spa_fallback,
    )
    server = ThreadingHTTPServer((args.bind, args.port), handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
