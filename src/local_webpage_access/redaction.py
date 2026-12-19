"""诊断、状态与导出文本的统一脱敏工具。

保留 URL 形态但遮蔽 userinfo/常见令牌；移除 PEM 私钥；隐藏工作区根路径与
常见宿主机绝对路径，避免排障 JSON/报告泄漏本机路径或凭据。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_URL_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+")
_URL_USERINFO_RE = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]*://)([^/\s:@\"'<>]+):([^/\s@\"'<>]+)@"
)
_AUTH_HEADER_RE = re.compile(
    r"(?im)^(\s*(?:authorization|x-lwa-token|x-api-key)\s*:\s*)(.+)$"
)
_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}|"
    r"(basic\s+)[A-Za-z0-9+/=]{8,}|"
    r"(x-lwa-token\s*[:=]\s*)[^\s&,;\"']+|"
    r"(authorization\s*[=:]\s*)(?:(?:bearer|basic|token)\s+)?[^\s&,;\"']+|"
    r"((?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret|passphrase|password|passwd|pwd|api[_-]?key|apikey|access[_-]?key|private[_-]?key|signing[_-]?key|key|credential|cookie|signature|sig)\s*[=:]\s*)(?:(?:bearer|basic|token)\s+)?[^\s&,;\"']+"
)
_RAW_SECRET_RE = re.compile(
    r"(?i)\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,}|"
    r"tskey-[A-Za-z0-9_-]{10,}|AKIA[0-9A-Z]{16}|"
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})\b"
)
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_POSIX_ABS_PATH_RE = re.compile(
    r"(?<![\w:])/(?:Users|home|private|tmp|var|etc|opt|root|srv|mnt|media|Volumes|data|workspace|workspaces)"
    r"(?:/[^\s\"'<>|?#&,;]+)+"
)
_WINDOWS_ABS_PATH_RE = re.compile(
    r"(?i)(?<![\w])(?:[a-z]:[\\/]|\\\\)[^\s\"'<>|?#&,;]+"
)


def _workspace_roots(workspace_root: str | Path | None) -> list[str]:
    roots: list[str] = []
    if not workspace_root:
        return roots
    raw_root = str(workspace_root)
    if raw_root:
        roots.append(raw_root)
        roots.append(raw_root.replace("\\", "/"))
        try:
            resolved = str(Path(raw_root).resolve())
            if resolved:
                roots.append(resolved)
            alt = (
                resolved.replace("/private/", "/")
                if resolved.startswith("/private/")
                else f"/private{resolved}"
                if resolved.startswith("/")
                else ""
            )
            if alt:
                roots.append(alt)
        except OSError:
            pass
    return sorted({item for item in roots if item}, key=len, reverse=True)


def redact_text(value: Any, workspace_root: str | Path | None = None) -> Any:
    """脱敏字符串中的凭据、私钥、工作区根路径与常见绝对路径。"""
    if not isinstance(value, str) or not value:
        return value
    out = _PEM_BLOCK_RE.sub("[redacted-private-key]", value)
    out = _URL_USERINFO_RE.sub(lambda m: f"{m.group(1)}***:***@", out)
    out = _AUTH_HEADER_RE.sub(r"\1<REDACTED>", out)
    out = _SENSITIVE_VALUE_RE.sub(
        lambda m: (next((g for g in m.groups() if g), "") + "***"),
        out,
    )
    out = _RAW_SECRET_RE.sub("***", out)
    for root in _workspace_roots(workspace_root):
        out = out.replace(root, "<workspace>")
    urls: list[str] = []

    def preserve_url(match: re.Match[str]) -> str:
        urls.append(match.group(0))
        return f"\x00LWA_URL_{len(urls) - 1}\x00"

    out = _URL_RE.sub(preserve_url, out)
    out = _WINDOWS_ABS_PATH_RE.sub("<path>", out)
    out = _POSIX_ABS_PATH_RE.sub("<path>", out)
    for index, url in enumerate(urls):
        out = out.replace(f"\x00LWA_URL_{index}\x00", url)
    return out


def redact_payload(value: Any, workspace_root: str | Path | None = None) -> Any:
    """递归脱敏 dict/list 中的全部字符串。"""
    if isinstance(value, str):
        return redact_text(value, workspace_root)
    if isinstance(value, dict):
        return {key: redact_payload(item, workspace_root) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_payload(item, workspace_root) for item in value]
    return value


__all__ = ["redact_payload", "redact_text"]
