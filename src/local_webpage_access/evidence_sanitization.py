"""实机验收证据的定向脱敏：保留结论与协议结果，移除真实网络与主机身份。"""

from __future__ import annotations

from collections.abc import Mapping
import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from local_webpage_access.redaction import redact_text

_IPV4_RE = re.compile(r"(?<![0-9A-Za-z.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9A-Za-z]|\.[0-9A-Za-z])")
_IPV6_RE = re.compile(
    r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{0,4}:){2,7}"
    r"(?:(?:\d{1,3}\.){3}\d{1,3}|[0-9a-f]{1,4})(?![0-9a-f:])"
)
_DOC_IPV6_NET = ipaddress.IPv6Network("2001:db8::/32")
_TAILSCALE_V6_NET = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
_ACCOUNT_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9])"
)
_MDNS_HOST_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9-])[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)*\.local(?![A-Za-z0-9-]|\.[A-Za-z0-9-])"
)
_PROCESS_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:pid|process(?:es)?)\s*[:#]?\s*\d+(?![0-9A-Za-z_])"
)
_PRODUCTION_PROCESS_RE = re.compile(r"生产进程(?!(?:信息已脱敏))(?:\s+\d+(?:/\d+)*)?")
_CREDENTIAL_KEY_RE = re.compile(
    r"(?i)^(?:"
    r"(?:access|refresh|id|auth|api|bearer|session|csrf|manager|management|agent|client|x[-_]auth|x[-_]lwa(?:[-_](?:agent|manager))?|user|admin)[-_ ]?token|"
    r"token|"
    r"password|passwd|pwd|passphrase|"
    r"(?:client[-_ ]?|api[-_ ]?|app[-_ ]?)?secret|"
    r"(?:api|x[-_]api|access|secret|private|signing)[-_ ]?key|apikey|"
    r"(?:proxy[-_ ]?)?authorization|signature|sig|"
    r"(?:set[-_ ])?cookie|"
    r"(?:session|csrf)[-_ ]?id|"
    r"credentials?"
    r")$"
)
_DOC_PRIVATE_NET = ipaddress.IPv4Network("192.0.2.0/24")
_DOC_PUBLIC_NET = ipaddress.IPv4Network("203.0.113.0/24")
_TAILSCALE_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_PLACEHOLDER_TAILSCALE_NET = ipaddress.IPv4Network("100.64.0.0/24")


@dataclass
class _SanitizationState:
    ipv4_map: dict[str, str] = field(default_factory=dict)
    ipv6_map: dict[str, str] = field(default_factory=dict)
    reserved_ipv4: set[str] = field(default_factory=set)
    reserved_ipv6: set[str] = field(default_factory=set)
    counters: dict[str, int] = field(
        default_factory=lambda: {"private": 0, "tailscale": 0, "public": 0, "v6": 0}
    )

    def _allocate_ipv4(self, bucket: str, prefix: str) -> str:
        while True:
            self.counters[bucket] += 1
            num = self.counters[bucket]
            if num > 254:
                raise ValueError(f"脱敏占位 IPv4 地址已耗尽：{bucket}")
            candidate = f"{prefix}.{num}"
            if candidate not in self.reserved_ipv4:
                self.reserved_ipv4.add(candidate)
                return candidate

    def replace_ipv4(self, raw: str) -> str:
        if raw in {"0.0.0.0", "127.0.0.1", "255.255.255.255"}:
            return raw
        try:
            address = ipaddress.IPv4Address(raw)
        except ipaddress.AddressValueError:
            return raw
        canonical = str(address)
        if canonical in self.ipv4_map:
            return self.ipv4_map[canonical]
        if (
            address in _DOC_PRIVATE_NET
            or address in _DOC_PUBLIC_NET
            or address in _PLACEHOLDER_TAILSCALE_NET
        ):
            self.reserved_ipv4.add(canonical)
            self.ipv4_map[canonical] = canonical
            return canonical
        if address in _TAILSCALE_CGNAT_NET:
            replacement = self._allocate_ipv4("tailscale", "100.64.0")
        elif address.is_private:
            replacement = self._allocate_ipv4("private", "192.0.2")
        else:
            replacement = self._allocate_ipv4("public", "203.0.113")
        self.ipv4_map[canonical] = replacement
        return replacement

    def replace_tailscale_v6(self, raw: str) -> str:
        try:
            canonical = ipaddress.IPv6Address(raw).compressed.lower()
        except ipaddress.AddressValueError:
            canonical = raw.lower()
        if canonical in self.ipv6_map:
            return self.ipv6_map[canonical]
        suffix = 0x10 + len(self.ipv6_map)
        replacement = f"fd7a:115c:a1e0::{suffix:x}"
        self.ipv6_map[canonical] = replacement
        return replacement

    def replace_ipv6(self, raw: str) -> str:
        """任意 IPv6 地址稳定匿名化；Tailscale 与普通地址使用不同占位族。"""
        try:
            address = ipaddress.IPv6Address(raw)
        except ipaddress.AddressValueError:
            return raw
        if address.is_loopback or address.is_unspecified:
            return raw
        canonical = address.compressed.lower()
        if canonical in self.ipv6_map:
            return self.ipv6_map[canonical]
        if address in _DOC_IPV6_NET:
            self.reserved_ipv6.add(canonical)
            self.ipv6_map[canonical] = canonical
            return canonical
        if address in _TAILSCALE_V6_NET:
            return self.replace_tailscale_v6(canonical)
        while True:
            self.counters["v6"] += 1
            candidate = f"2001:db8::{0x10 + self.counters['v6']:x}"
            if (
                candidate not in self.reserved_ipv6
                and candidate not in self.ipv6_map.values()
            ):
                self.ipv6_map[canonical] = candidate
                return candidate


def _seed_reserved_placeholders(value: Any, state: _SanitizationState) -> None:
    if isinstance(value, str):
        for match in _IPV6_RE.finditer(value):
            raw = match.group(0)
            try:
                address = ipaddress.IPv6Address(raw)
            except ipaddress.AddressValueError:
                continue
            if address in _DOC_IPV6_NET:
                state.reserved_ipv6.add(address.compressed.lower())
        for match in _IPV4_RE.finditer(value):
            raw = match.group(0)
            try:
                address = ipaddress.IPv4Address(raw)
            except ipaddress.AddressValueError:
                continue
            if (
                address in _DOC_PRIVATE_NET
                or address in _DOC_PUBLIC_NET
                or address in _PLACEHOLDER_TAILSCALE_NET
            ):
                state.reserved_ipv4.add(str(address))
    elif isinstance(value, dict):
        for key, item in value.items():
            _seed_reserved_placeholders(str(key), state)
            _seed_reserved_placeholders(item, state)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _seed_reserved_placeholders(item, state)


def _is_credential_key(key: Any) -> bool:
    return bool(_CREDENTIAL_KEY_RE.match(str(key).strip()))


def _mask_credential_value(
    value: Any,
    state: _SanitizationState,
    *,
    host_aliases: Mapping[str, str] | None = None,
) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (str, int, float)):
        return "***"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            new_key = _sanitize_text(str(key), state, host_aliases=host_aliases)
            if new_key in out:
                raise ValueError(f"脱敏后出现重复字典键：{new_key!r}")
            out[new_key] = _mask_credential_value(
                item, state, host_aliases=host_aliases
            )
        return out
    if isinstance(value, (list, tuple)):
        return [
            _mask_credential_value(item, state, host_aliases=host_aliases)
            for item in value
        ]
    return "***"


def _sanitize_text(
    value: str,
    state: _SanitizationState,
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
    out = _IPV6_RE.sub(lambda m: state.replace_ipv6(m.group(0)), out)
    out = _PRODUCTION_PROCESS_RE.sub("生产进程信息已脱敏", out)
    out = _PROCESS_RE.sub("process <redacted>", out)
    out = _IPV4_RE.sub(lambda m: state.replace_ipv4(m.group(0)), out)
    sanitized = redact_text(out)
    return sanitized if isinstance(sanitized, str) else out


def _sanitize_value(
    value: Any,
    state: _SanitizationState,
    *,
    host_aliases: Mapping[str, str] | None = None,
) -> Any:
    if isinstance(value, str):
        return _sanitize_text(value, state, host_aliases=host_aliases)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            new_key = _sanitize_text(str(key), state, host_aliases=host_aliases)
            if new_key in out:
                raise ValueError(f"脱敏后出现重复字典键：{new_key!r}")
            if _is_credential_key(key):
                out[new_key] = _mask_credential_value(
                    item, state, host_aliases=host_aliases
                )
            else:
                out[new_key] = _sanitize_value(
                    item, state, host_aliases=host_aliases
                )
        return out
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_value(item, state, host_aliases=host_aliases)
            for item in value
        ]
    return value


def sanitize_environment_text(
    value: str,
    *,
    host_aliases: Mapping[str, str] | None = None,
) -> str:
    state = _SanitizationState()
    _seed_reserved_placeholders(value, state)
    return _sanitize_text(value, state, host_aliases=host_aliases)


def sanitize_environment_payload(
    value: Any,
    *,
    host_aliases: Mapping[str, str] | None = None,
) -> Any:
    state = _SanitizationState()
    _seed_reserved_placeholders(value, state)
    return _sanitize_value(value, state, host_aliases=host_aliases)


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
