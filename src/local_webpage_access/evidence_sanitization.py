"""实机验收证据的定向脱敏：保留结论与协议结果，移除真实网络与主机身份。"""

from __future__ import annotations

from collections.abc import Mapping
import ipaddress
import json
import re
from pathlib import Path
from typing import Any

from local_webpage_access.redaction import redact_payload, redact_text

_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_ACCOUNT_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_MDNS_HOST_RE = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)*\.local\b")
_PROCESS_RE = re.compile(r"(?i)\b(?:pid|process(?:es)?)\s*[:#]?\s*\d+\b")
_PRODUCTION_PROCESS_RE = re.compile(r"生产进程(?!(?:信息已脱敏))(?:\s+\d+(?:/\d+)*)?")
_TAILSCALE_V6_RE = re.compile(
    r"\bfd7a:115c:a1e0:[0-9a-fA-F:]*[0-9a-fA-F]\b"
)


def _replace_ipv4(value: str) -> str:
    counters = {"private": 0, "tailscale": 0, "public": 0}

    def replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        if raw in {"0.0.0.0", "127.0.0.1", "255.255.255.255"}:
            return raw
        try:
            address = ipaddress.IPv4Address(raw)
        except ipaddress.AddressValueError:
            return raw
        if address in ipaddress.IPv4Network("192.0.2.0/24"):
            return raw
        if address in ipaddress.IPv4Network("203.0.113.0/24"):
            return raw
        if address in ipaddress.IPv4Network("100.64.0.0/10"):
            counters["tailscale"] += 1
            return f"100.64.0.{counters['tailscale']}"
        if address.is_private:
            counters["private"] += 1
            return f"192.0.2.{counters['private']}"
        counters["public"] += 1
        return f"203.0.113.{counters['public']}"

    return _IPV4_RE.sub(replace, value)


def sanitize_environment_text(
    value: str,
    *,
    host_aliases: Mapping[str, str] | None = None,
) -> str:
    out = _ACCOUNT_RE.sub("<redacted-account>", value)
    if host_aliases:
        for name, replacement in sorted(
            host_aliases.items(), key=lambda pair: len(pair[0]), reverse=True
        ):
            if name:
                out = re.sub(re.escape(name), replacement, out, flags=re.IGNORECASE)
    out = _MDNS_HOST_RE.sub("<redacted-host>.local", out)
    out = _TAILSCALE_V6_RE.sub("fd7a:115c:a1e0::10", out)
    out = _PRODUCTION_PROCESS_RE.sub("生产进程信息已脱敏", out)
    out = _PROCESS_RE.sub("process <redacted>", out)
    out = _replace_ipv4(out)
    sanitized = redact_text(out)
    return sanitized if isinstance(sanitized, str) else out


def sanitize_environment_payload(
    value: Any,
    *,
    host_aliases: Mapping[str, str] | None = None,
) -> Any:
    if isinstance(value, str):
        return sanitize_environment_text(value, host_aliases=host_aliases)
    redacted = redact_payload(value)
    if isinstance(redacted, dict):
        return {
            sanitize_environment_text(str(key), host_aliases=host_aliases): sanitize_environment_payload(
                item, host_aliases=host_aliases
            )
            for key, item in redacted.items()
        }
    if isinstance(redacted, list):
        return [
            sanitize_environment_payload(item, host_aliases=host_aliases)
            for item in redacted
        ]
    return redacted


def sanitize_environment_file(
    source: Path,
    destination: Path,
    *,
    host_aliases: Mapping[str, str] | None = None,
) -> None:
    payload = json.loads(source.read_text(encoding="utf-8"))
    sanitized = sanitize_environment_payload(payload, host_aliases=host_aliases)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(sanitized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


__all__ = [
    "sanitize_environment_file",
    "sanitize_environment_payload",
    "sanitize_environment_text",
]
