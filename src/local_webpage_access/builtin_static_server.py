"""内置轻量静态文件服务器（BUG-1063：支持 SPA history 路由回退）。

当 ``static_gateway`` 在 ``builtin`` 模式下启用前端 SPA 站点（``spa_fallback=True``）
时，由 ``python -u -m local_webpage_access.builtin_static_server`` 启动。
语义与 Caddy 的 ``try_files {path} {path}/ /index.html`` 对齐：
- 磁盘上存在对应文件，或目录内存在 ``index.html`` / ``index.htm``：正常提供；
- 否则若站点根存在 ``index.html``：改写为 ``/index.html`` 返回 200；
- 根不存在 ``index.html``：按标准 ``SimpleHTTPRequestHandler`` 返回 404。

W03/H3：所有文件读取经 :mod:`restricted_fs` 的受限打开（逐级 ``O_NOFOLLOW``），
不跟随站点内符号链接；目录首页与 SPA 回退同样无法读出站点根之外的内容。
"""

from __future__ import annotations

import argparse
import datetime
import email.utils
import functools
import html
import io
import os
import stat
import sys
import urllib.parse
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from local_webpage_access.restricted_fs import (
    RestrictedPathError,
    lstat_inside,
    open_directory_inside,
    open_regular_inside,
)


def _request_parts(raw_path: str) -> tuple[tuple[str, ...], bool]:
    """把请求 URL 路径解析为安全相对路径组件；拒绝 ``..`` 与反斜杠。"""
    path = urllib.parse.urlsplit(raw_path).path
    try:
        path = urllib.parse.unquote(path, errors="surrogatepass")
    except UnicodeDecodeError:
        path = urllib.parse.unquote(path)
    trailing_slash = path.endswith("/")
    parts: list[str] = []
    for word in path.split("/"):
        if word in ("", "."):
            continue
        if word == ".." or "\\" in word or "\x00" in word or os.sep in word:
            raise RestrictedPathError(f"非法请求路径：{raw_path}", reason="outside")
        parts.append(word)
    return tuple(parts), trailing_slash


class _SpaFallbackHandler(SimpleHTTPRequestHandler):
    """在 ``SimpleHTTPRequestHandler`` 基础上增加 SPA 回退与受限读取。"""

    def __init__(self, *args: object, spa_fallback: bool = False, **kwargs: object) -> None:
        self._spa_fallback = spa_fallback
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    # ---- 受限解析 ---------------------------------------------------------

    def _resolve(self, parts: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
        """返回 (kind, parts)：kind 为 file / dir / missing；链接与越界按 missing。"""
        if not parts:
            return "dir", ()
        rel = "/".join(parts)
        try:
            st = lstat_inside(self.directory, rel)
        except RestrictedPathError:
            return "missing", parts
        if stat.S_ISLNK(st.st_mode):
            return "missing", parts
        if stat.S_ISDIR(st.st_mode):
            return "dir", parts
        if stat.S_ISREG(st.st_mode):
            return "file", parts
        return "missing", parts

    def _open_rel(self, parts: tuple[str, ...]) -> int | None:
        try:
            return open_regular_inside(self.directory, "/".join(parts))
        except RestrictedPathError:
            return None

    def _index_parts(self, parts: tuple[str, ...]) -> tuple[str, ...] | None:
        for name in ("index.html", "index.htm"):
            candidate = (*parts, name)
            try:
                st = lstat_inside(self.directory, "/".join(candidate))
            except RestrictedPathError:
                continue
            if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                fd = self._open_rel(candidate)
                if fd is not None:
                    os.close(fd)
                    return candidate
        return None

    def _serve_file(self, parts: tuple[str, ...]) -> object | None:
        fd = self._open_rel(parts)
        if fd is None:
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return None
        try:
            f = os.fdopen(fd, "rb")
            fd = -1
            fs = os.fstat(f.fileno())
            if "If-Modified-Since" in self.headers and "If-None-Match" not in self.headers:
                try:
                    ims = email.utils.parsedate_to_datetime(
                        self.headers["If-Modified-Since"]
                    )
                except (TypeError, IndexError, OverflowError, ValueError):
                    ims = None
                if ims is not None:
                    if ims.tzinfo is None:
                        ims = ims.replace(tzinfo=datetime.timezone.utc)
                    if ims.tzinfo is datetime.timezone.utc:
                        last_modif = datetime.datetime.fromtimestamp(
                            fs.st_mtime, datetime.timezone.utc
                        ).replace(microsecond=0)
                        if last_modif <= ims:
                            self.send_response(HTTPStatus.NOT_MODIFIED)
                            self.end_headers()
                            f.close()
                            return None
            ctype = self.guess_type(parts[-1] if parts else "")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-type", ctype)
            self.send_header("Content-Length", str(fs.st_size))
            self.send_header("Last-Modified", self.date_time_string(fs.st_mtime))
            self.end_headers()
            return f
        except Exception:
            if fd >= 0:
                os.close(fd)
            else:
                f.close()
            raise

    def _list_directory(self, parts: tuple[str, ...]) -> object | None:
        try:
            dir_fd = open_directory_inside(self.directory, "/".join(parts))
        except RestrictedPathError:
            self.send_error(HTTPStatus.NOT_FOUND, "No permission to list directory")
            return None
        try:
            names = sorted(os.listdir(dir_fd), key=str.lower)
            entries: list[tuple[str, bool, bool]] = []
            for name in names:
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    continue
                entries.append(
                    (name, stat.S_ISDIR(st.st_mode), stat.S_ISLNK(st.st_mode))
                )
        finally:
            os.close(dir_fd)
        display_path = urllib.parse.unquote(
            urllib.parse.urlsplit(self.path).path, errors="surrogatepass"
        )
        enc = sys.getfilesystemencoding()
        rows = [
            "<!DOCTYPE HTML>",
            '<html lang="en">',
            "<head>",
            f'<meta charset="{enc}">',
            f"<title>Directory listing for {html.escape(display_path, quote=False)}</title>",
            "</head>",
            "<body>",
            f"<h1>Directory listing for {html.escape(display_path, quote=False)}</h1>",
            "<hr>",
            "<ul>",
        ]
        for name, is_dir, is_link in entries:
            linkname = name + "/" if is_dir else name
            displayname = linkname + ("@" if is_link else "")
            rows.append(
                '<li><a href="%s">%s</a></li>'
                % (
                    urllib.parse.quote(linkname, errors="surrogatepass"),
                    html.escape(displayname, quote=False),
                )
            )
        rows.extend(["</ul>", "<hr>", "</body>", "</html>", ""])
        encoded = "\n".join(rows).encode(enc, "surrogateescape")
        body = io.BytesIO(encoded)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-type", f"text/html; charset={enc}")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        return body

    def _serve_request(self) -> object | None:
        try:
            parts, trailing_slash = _request_parts(self.path)
        except RestrictedPathError:
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return None
        kind, resolved = self._resolve(parts)
        if kind == "dir":
            index_parts = self._index_parts(resolved)
            if index_parts is not None:
                if not trailing_slash:
                    split = urllib.parse.urlsplit(self.path)
                    new_parts = (split[0], split[1], split[2] + "/", split[3], split[4])
                    self.send_response(HTTPStatus.MOVED_PERMANENTLY)
                    self.send_header("Location", urllib.parse.urlunsplit(new_parts))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return None
                return self._serve_file(index_parts)
            # W03/R11：SPA 模式下无首页的目录回退根首页（与旧 try_files 语义一致），
            # 只有非 SPA 或根也无首页时才列出目录/重定向。
            if self._spa_fallback:
                root_index = self._index_parts(())
                if root_index is not None:
                    return self._serve_file(root_index)
            if not trailing_slash:
                split = urllib.parse.urlsplit(self.path)
                new_parts = (split[0], split[1], split[2] + "/", split[3], split[4])
                self.send_response(HTTPStatus.MOVED_PERMANENTLY)
                self.send_header("Location", urllib.parse.urlunsplit(new_parts))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            return self._list_directory(resolved)
        if kind == "file":
            if trailing_slash:
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return None
            return self._serve_file(resolved)
        # missing：SPA 回退到站点根 index.html（同样经受限打开）。
        if self._spa_fallback:
            root_index = self._index_parts(())
            if root_index is not None:
                return self._serve_file(root_index)
        self.send_error(HTTPStatus.NOT_FOUND, "File not found")
        return None

    def send_head(self):  # noqa: ANN201 — 与标准库签名一致
        return self._serve_request()

    # 保留 ``_maybe_rewrite_spa`` 名称供既有引用/测试使用（语义已并入受限解析）。
    def _maybe_rewrite_spa(self) -> None:
        return None

    def do_GET(self) -> None:  # noqa: N802
        f = self.send_head()
        if f:
            try:
                self.copyfile(f, self.wfile)  # type: ignore[arg-type]
            finally:
                f.close()  # type: ignore[attr-defined]

    def do_HEAD(self) -> None:  # noqa: N802
        f = self.send_head()
        if f:
            f.close()  # type: ignore[attr-defined]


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