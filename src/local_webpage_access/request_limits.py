"""管理端与 Agent API 的请求体大小限制（M9）。

在应用层解析 JSON 前按实际接收字节累计并限制峰值：``Content-Length`` 只用于快速拒绝，仍需逐块累计实际字节，覆盖无长度/分块/虚构长度请求。超限在处理器执行前返回 413；仅显式列入上传白名单的路由可使用 multipart 上传预算，
其它任意路径伪造 ``multipart/form-data`` 仍按对应 JSON 限额执行（M9 修复绕过与 100 MiB 内存缓冲）。
"""

from __future__ import annotations

import json
from typing import Any

# 普通 JSON 预算按接口分档；默认与 Caddy 管理路由 ``request_body max_size`` 对齐。
MANAGER_JSON_BODY_LIMIT = 1024 * 1024
AGENT_JSON_BODY_LIMIT = 1024 * 1024
VISIBILITY_JSON_BODY_LIMIT = 512 * 1024
UPLOAD_BODY_LIMIT = 100 * 1024 * 1024

# 管理路由（与后端 MANAGER_JSON_BODY_LIMIT = 1 MiB 精确对齐；Caddy 的
# ``1MB`` 是十进制 1,000,000 小于 1MiB，改用二进制单位 ``1MiB``）。
MANAGEMENT_CADDY_REQUEST_BODY_LIMIT = "1MiB"

# 当前全仓没有任何 multipart 上传路由；未来新增上传接口时必须显式登记路径
# 前缀（精确段前缀匹配），未登记路径的 multipart 请求不会获得上传预算。
UPLOAD_PATH_PREFIXES: tuple[str, ...] = ()


def is_multipart_upload_path(path: str) -> bool:
    normalized = str(path or "")
    for prefix in UPLOAD_PATH_PREFIXES:
        clean = prefix.rstrip("/")
        if not clean:
            continue
        if normalized == clean or normalized.startswith(clean + "/"):
            return True
    return False


def request_body_limit_for(path: str, content_type: str = "") -> int:
    """按路径与内容类型解析请求体预算；multipart 仅限显式上传白名单路径。"""
    if is_multipart_upload_path(path) and str(content_type or "").lower().startswith(
        "multipart/form-data"
    ):
        return UPLOAD_BODY_LIMIT
    return json_body_limit_for_path(path)


def json_body_limit_for_path(path: str) -> int:
    if path.startswith("/api/agent/v1"):
        return AGENT_JSON_BODY_LIMIT
    if path.startswith("/api/visibility"):
        return VISIBILITY_JSON_BODY_LIMIT
    if path.startswith("/api/"):
        return MANAGER_JSON_BODY_LIMIT
    return MANAGER_JSON_BODY_LIMIT


class RequestBodyLimitMiddleware:
    """纯 ASGI 中间件：缓冲（受预算约束的）请求体，再交下游解析。"""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "")
        if method in {"GET", "HEAD", "OPTIONS"} or not path.startswith("/api/"):
            await self.app(scope, receive, send)
            return

        headers: dict[bytes, object] = {}
        for raw_key, raw_value in scope.get("headers") or []:
            if isinstance(raw_key, str):
                key = raw_key.encode("latin-1", errors="ignore").lower()
            else:
                key = bytes(raw_key).lower()
            headers[key] = raw_value

        def _header_text(name: bytes) -> str | None:
            value = headers.get(name)
            if value is None:
                return None
            if isinstance(value, bytes):
                return value.decode("latin-1", errors="replace")
            return str(value)

        content_type = (_header_text(b"content-type") or "").lower()
        limit = request_body_limit_for(path, content_type)
        header_limit = limit

        raw_length = _header_text(b"content-length")
        if raw_length:
            try:
                declared = int(raw_length)
            except (TypeError, ValueError):
                declared = None
            if declared is not None and declared > limit:
                await self._send_too_large(send, header_limit)
                return

        chunks: list[bytes] = []
        received = 0
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            if message.get("type") != "http.request":
                continue
            body = message.get("body") or b""
            received += len(body)
            if received > limit:
                await self._send_too_large(send, limit)
                return
            if body:
                chunks.append(body)
            if not message.get("more_body", False):
                break
        body_bytes = b"".join(chunks)
        consumed = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)

    async def _send_too_large(self, send: Any, limit: int) -> None:
        from local_webpage_access.request_context import current_trace_id, new_trace_id

        trace = current_trace_id() or new_trace_id()
        payload = json.dumps(
            {
                "error": {
                    "code": "payload_too_large",
                    "message": f"请求体超过接口限制（最大 {limit} 字节）",
                    "traceId": trace,
                }
            },
            ensure_ascii=False,
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                    (b"x-lwa-trace-id", trace.encode("ascii", errors="ignore")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})


__all__ = [
    "AGENT_JSON_BODY_LIMIT",
    "MANAGEMENT_CADDY_REQUEST_BODY_LIMIT",
    "MANAGER_JSON_BODY_LIMIT",
    "RequestBodyLimitMiddleware",
    "UPLOAD_BODY_LIMIT",
    "UPLOAD_PATH_PREFIXES",
    "is_multipart_upload_path",
    "request_body_limit_for",
    "VISIBILITY_JSON_BODY_LIMIT",
    "json_body_limit_for_path",
]
