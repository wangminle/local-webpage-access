"""管理/Agent 请求的追踪 ID 与公开错误上下文。

请求中间件为每个请求设置 ``X-LWA-Trace-ID``；错误响应与内部脱敏日志共用
同一 ID，使对外可公开说明与内部必要上下文可以关联，而不暴露内部异常原文。
"""

from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path
import re
import uuid

_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_trace_id: ContextVar[str | None] = ContextVar("lwa_trace_id", default=None)
_workspace_root: ContextVar[str | None] = ContextVar("lwa_workspace_root", default=None)


def new_trace_id() -> str:
    return uuid.uuid4().hex


def normalize_trace_id(value: str | None) -> str:
    """接受客户端提供的小型安全追踪 ID，否则生成新 ID。"""
    if isinstance(value, str):
        text = value.strip()
        if text and _TRACE_ID_RE.match(text):
            return text
    return new_trace_id()


def set_request_context(trace_id: str | None, workspace_root: str | Path | None = None) -> tuple:
    token_trace = _trace_id.set(trace_id)
    token_root = _workspace_root.set(str(workspace_root) if workspace_root else None)
    return token_trace, token_root


def reset_request_context(tokens: tuple) -> None:
    token_trace, token_root = tokens
    _trace_id.reset(token_trace)
    _workspace_root.reset(token_root)


def current_trace_id() -> str | None:
    return _trace_id.get()


def current_workspace_root() -> str | None:
    return _workspace_root.get()


__all__ = [
    "TraceIdMiddleware",
    "current_trace_id",
    "current_workspace_root",
    "new_trace_id",
    "normalize_trace_id",
    "reset_request_context",
    "set_request_context",
]


class TraceIdMiddleware:
    """为每个 HTTP 请求绑定追踪 ID（响应头 + contextvar）并清理上下文。"""

    def __init__(self, app: object, *, workspace_root: str | None = None) -> None:
        self.app = app
        self.workspace_root = workspace_root

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)  # type: ignore[operator]
            return
        headers: dict[bytes, object] = {}
        for raw_key, raw_value in scope.get("headers") or []:
            if isinstance(raw_key, str):
                key = raw_key.encode("latin-1", errors="ignore").lower()
            else:
                key = bytes(raw_key).lower()
            headers[key] = raw_value
        raw_trace = headers.get(b"x-lwa-trace-id")
        if isinstance(raw_trace, bytes):
            proposed = raw_trace.decode("latin-1", errors="replace")
        elif raw_trace is None:
            proposed = None
        else:
            proposed = str(raw_trace)
        trace_id = normalize_trace_id(proposed)
        # 保存到 scope，外层 ServerErrorMiddleware 在中间件 finally 清理上下文后
        # 仍可按同一 traceId 输出公开错误并关联日志（M8）。
        scope["lwa_trace_id"] = trace_id
        tokens = set_request_context(trace_id, self.workspace_root)

        async def send_with_trace(message: dict) -> None:
            if message.get("type") == "http.response.start":
                raw_headers = list(message.get("headers") or [])
                if not any(
                    (k.encode("latin-1", errors="ignore") if isinstance(k, str) else bytes(k)).lower()
                    == b"x-lwa-trace-id"
                    for k, _ in raw_headers
                ):
                    raw_headers.append((b"x-lwa-trace-id", trace_id.encode("ascii")))
                message = dict(message)
                message["headers"] = raw_headers
            await send(message)  # type: ignore[operator]

        try:
            await self.app(scope, receive, send_with_trace)  # type: ignore[operator]
        finally:
            reset_request_context(tokens)
