"""诊断、状态与导出文本的统一脱敏工具（M7）。

字段策略与文本格式处理分工：

* 结构化数据优先递归，按字段策略处理（凭据字段整体遮蔽，地址字段可单独匿名化）；
* 自由文本中的请求头、URL、JSON 键值对、PEM 私钥和裸令牌再按格式脱敏；
* 凭据遮蔽与地址匿名化是两套独立策略：默认脱敏凭据，``anonymize_addresses=True``
  或证据脱敏器另行对 IPv4 / IPv6 主机地址做稳定匿名映射，保留可定位的上下文。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_URL_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+")
_URL_USERINFO_RE = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]*://)([^/\s@\"'<>]+)@"
)
_HEADER_NAMES = (
    r"authorization|proxy-authorization|x-lwa-token|x-lwa-agent-token|x-auth-token|"
    r"x-api-key|api-key|x-real-ip|x-forwarded-for|forwarded|cookie|set-cookie"
)
_AUTH_HEADER_RE = re.compile(
    rf"(?i)(?<![\w-])((?:{_HEADER_NAMES})\s*:\s*)([^\r\n]+)"
)
_CREDENTIAL_FIELD_RE = re.compile(
    r"(?i)^(?:"
    r"(?:access|refresh|id|auth|api|bearer|session|csrf|manager|management|agent|client|"
    r"x[-_]auth|x[-_]lwa(?:[-_](?:agent|manager))?|user|admin)[-_ ]?token|"
    r"token|password|passwd|pwd|passphrase|"
    r"(?:client[-_ ]?|api[-_ ]?|app[-_ ]?)?secret|"
    r"(?:api|x[-_]api|access|secret|private|signing)[-_ ]?key|apikey|"
    r"(?:proxy[-_ ]?)?authorization|signature|sig|(?:set[-_ ])?cookie|"
    r"(?:session|csrf)[-_ ]?id|credentials?"
    r")$"
)
_NETWORK_ADDRESS_FIELD_RE = re.compile(
    r"(?i)^(?:source|client|remote|peer|server|listen|host|target|local)?[-_ ]?"
    r"(?:ip|ipv4|ipv6|ip[-_ ]?address|addr|address|hostname|sans?)$"
)
_CRED_TEXT_KEYS = (
    r"(?:access|refresh|id|auth|api|bearer|session|csrf|manager|management|agent|client|"
    r"x[-_]auth|x[-_]lwa(?:[-_](?:agent|manager))?|user|admin)?[-_ ]?token|"
    r"password|passwd|pwd|passphrase|secret|client[-_ ]?secret|api[-_ ]?key|apikey|"
    r"private[-_ ]?key|signing[-_ ]?key|access[-_ ]?key|authorization|"
    r"proxy[-_ ]?authorization|cookie|set[-_ ]?cookie|(?:session|csrf)[-_ ]?id|"
    r"credentials?|signature|sig"
)
_NON_AUTH_TEXT_KEYS = (
    r"(?:access|refresh|id|auth|api|bearer|session|csrf|manager|management|agent|client|"
    r"x[-_]auth|x[-_]lwa(?:[-_](?:agent|manager))?|user|admin)?[-_ ]?token|"
    r"password|passwd|pwd|passphrase|secret|client[-_ ]?secret|api[-_ ]?key|apikey|"
    r"private[-_ ]?key|signing[-_ ]?key|access[-_ ]?key|credentials?|signature|sig"
)
_JSON_SENSITIVE_PAIR_RE = re.compile(
    rf"""(?ix)
    ((?:"(?:{_CRED_TEXT_KEYS})"|'(?:{_CRED_TEXT_KEYS})')\s*:\s*)
    (?!(?:<REDACTED>|"(?:\[redacted\]|\*\*\*)"|\[redacted\]|\*\*\*))
    (?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^,}}\]\s]+)
    |
    ((?<![\w\-])(?:{_NON_AUTH_TEXT_KEYS})\s*:\s*)
    (?!(?:<REDACTED>|"(?:\[redacted\]|\*\*\*)"|\[redacted\]|\*\*\*))
    (?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^,}}\]\s]+)
    """
)
_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}|"
    r"(basic\s+)[A-Za-z0-9+/=]{8,}|"
    r"(x-lwa(?:-agent)?-token\s*[:=]\s*)[^\s&,;\"']+|"
    r"(x-auth-token\s*[:=]\s*)[^\s&,;\"']+|"
    r"(x-api-key\s*[:=]\s*)[^\s&,;\"']+|"
    r"(authorization\s*[=:]\s*)(?:(?:bearer|basic|token)\s+)?[^\s&,;\"']+|"
    r"((?:access[_-]?token|refresh[_-]?token|id[_-]?token|manager[_-]?token|agent[_-]?token|token|secret|client[_-]?secret|passphrase|password|passwd|pwd|api[_-]?key|apikey|access[_-]?key|private[_-]?key|signing[_-]?key|key|credential|credentials|cookie|signature|sig)\s*[=:]\s*)(?:(?:bearer|basic|token)\s+)?[^\s&,;\"']+"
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
_IPV4_RE = re.compile(r"(?<![0-9A-Za-z.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9A-Za-z]|\.[0-9A-Za-z])")
_IPV6_RE = re.compile(
    r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{0,4}:){2,7}"
    r"(?:(?:\d{1,3}\.){3}\d{1,3}|[0-9a-f]{1,4})(?![0-9a-f:])"
)


def is_credential_field(key: Any) -> bool:
    """字段策略：键名是否属于凭据（需要整体遮蔽）。"""
    return bool(_CREDENTIAL_FIELD_RE.match(str(key).strip()))


def is_network_address_field(key: Any) -> bool:
    """字段策略：键名是否属于网络地址（匿名化策略独立于凭据遮蔽）。"""
    return bool(_NETWORK_ADDRESS_FIELD_RE.match(str(key).strip()))


class _AddressAnonymizer:
    """IPv4/IPv6 地址稳定匿名映射；与 evidence_sanitization 分类保持一致。

    - 文档保留网段（192.0.2.0/24、198.51.100.0/24、203.0.113.0/24、2001:db8::/32）
      与 Tailscale 占位段（100.64.0.0/24）视为已匿名占位，保持幂等并预留避免碰撞；
    - Tailscale CGNAT 100.64.0.0/10 使用独立占位族（100.64.0.x），不归类普通私网；
    - 分配前预留本次输入中已出现的全部占位地址，防止 2001:db8::11 等占位碰撞。
    """

    def __init__(self) -> None:
        self.ipv4_map: dict[str, str] = {}
        self.ipv6_map: dict[str, str] = {}
        self.reserved_ipv4: set[str] = set()
        self.reserved_ipv6: set[str] = set()
        self.counters = {"private": 0, "tailscale": 0, "public": 0, "v6": 0}

    def reserve_text(self, value: str) -> None:
        import ipaddress

        for match in _IPV6_RE.finditer(value):
            raw = match.group(0)
            try:
                address = ipaddress.IPv6Address(raw)
            except ipaddress.AddressValueError:
                continue
            if address in ipaddress.IPv6Network("2001:db8::/32"):
                self.reserved_ipv6.add(address.compressed.lower())
        for match in _IPV4_RE.finditer(value):
            raw = match.group(0)
            try:
                address = ipaddress.IPv4Address(raw)
            except ipaddress.AddressValueError:
                continue
            if (
                address in ipaddress.IPv4Network("192.0.2.0/24")
                or address in ipaddress.IPv4Network("198.51.100.0/24")
                or address in ipaddress.IPv4Network("203.0.113.0/24")
                or address in ipaddress.IPv4Network("100.64.0.0/24")
            ):
                self.reserved_ipv4.add(str(address))

    def replace_ipv4(self, raw: str) -> str:
        import ipaddress

        if raw in {"0.0.0.0", "127.0.0.1", "255.255.255.255"}:
            return raw
        try:
            address = ipaddress.IPv4Address(raw)
        except ipaddress.AddressValueError:
            return raw
        canonical = str(address)
        if canonical in self.ipv4_map:
            return self.ipv4_map[canonical]
        # 文档保留网段与 Tailscale 占位段视为已匿名占位，保持幂等。
        if (
            address in ipaddress.IPv4Network("192.0.2.0/24")
            or address in ipaddress.IPv4Network("198.51.100.0/24")
            or address in ipaddress.IPv4Network("203.0.113.0/24")
            or address in ipaddress.IPv4Network("100.64.0.0/24")
        ):
            self.reserved_ipv4.add(canonical)
            self.ipv4_map[canonical] = canonical
            return canonical
        if address in ipaddress.IPv4Network("100.64.0.0/10"):
            bucket, prefix = "tailscale", "100.64.0"
        elif address.is_private:
            bucket, prefix = "private", "192.0.2"
        else:
            bucket, prefix = "public", "203.0.113"
        while True:
            self.counters[bucket] += 1
            candidate = f"{prefix}.{self.counters[bucket]}"
            if candidate not in self.reserved_ipv4 and candidate not in self.ipv4_map.values():
                self.ipv4_map[canonical] = candidate
                return candidate

    def replace_ipv6(self, raw: str) -> str:
        import ipaddress

        try:
            address = ipaddress.IPv6Address(raw)
        except ipaddress.AddressValueError:
            return raw
        if address.is_loopback or address.is_unspecified:
            return raw
        canonical = address.compressed.lower()
        if canonical in self.ipv6_map:
            return self.ipv6_map[canonical]
        if address in ipaddress.IPv6Network("2001:db8::/32"):
            self.reserved_ipv6.add(canonical)
            self.ipv6_map[canonical] = canonical
            return canonical
        while True:
            self.counters["v6"] += 1
            candidate = f"2001:db8::{0x10 + self.counters['v6']:x}"
            if candidate not in self.reserved_ipv6 and candidate not in self.ipv6_map.values():
                self.ipv6_map[canonical] = candidate
                return candidate

    def text(self, value: str) -> str:
        self.reserve_text(value)
        out = _IPV6_RE.sub(lambda m: self.replace_ipv6(m.group(0)), value)
        out = _IPV4_RE.sub(lambda m: self.replace_ipv4(m.group(0)), out)
        return out

    def reserve_payload(self, value: Any) -> None:
        if isinstance(value, str):
            self.reserve_text(value)
        elif isinstance(value, dict):
            for key, item in value.items():
                if isinstance(key, str):
                    self.reserve_text(key)
                self.reserve_payload(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                self.reserve_payload(item)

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


def _redact_text_formats(out: str, workspace_root: str | Path | None) -> str:
    out = _PEM_BLOCK_RE.sub("[redacted-private-key]", out)
    out = _URL_USERINFO_RE.sub(
        lambda m: f"{m.group(1)}" + ("***:***@" if ":" in m.group(2) else "***@"),
        out,
    )
    out = _AUTH_HEADER_RE.sub(r"\1<REDACTED>", out)
    out = _JSON_SENSITIVE_PAIR_RE.sub(
        lambda m: (
            (m.group(1) if m.group(1) is not None else m.group(2) or "")
            + '"[redacted]"'
        ),
        out,
    )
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


def redact_text(
    value: Any,
    workspace_root: str | Path | None = None,
    *,
    anonymize_addresses: bool = False,
    _anonymizer: _AddressAnonymizer | None = None,
) -> Any:
    """脱敏字符串中的凭据、私钥、工作区路径；可选独立匿名化网络地址。"""
    if not isinstance(value, str) or not value:
        return value
    stripped = value.strip()
    if stripped.startswith(("{", "[")) and len(stripped) <= 512 * 1024:
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            cleaned = redact_payload(
                parsed,
                workspace_root,
                anonymize_addresses=anonymize_addresses,
            )
            return json.dumps(cleaned, ensure_ascii=False)
    out = value
    if anonymize_addresses:
        anonymizer = _anonymizer or _AddressAnonymizer()
        out = anonymizer.text(out)
    return _redact_text_formats(out, workspace_root)


def _mask_credential_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _mask_credential_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_credential_value(item) for item in value]
    return "[redacted]"


def redact_payload(
    value: Any,
    workspace_root: str | Path | None = None,
    *,
    anonymize_addresses: bool = False,
) -> Any:
    """递归脱敏 dict/list/JSON 结构：先字段策略，再对自由文本按格式处理。"""
    anonymizer = _AddressAnonymizer() if anonymize_addresses else None
    if anonymizer is not None:
        anonymizer.reserve_payload(value)

    def _walk(item: Any, *, force_mask: bool = False) -> Any:
        if isinstance(item, str):
            if force_mask:
                return "[redacted]"
            return redact_text(
                item,
                workspace_root,
                anonymize_addresses=anonymize_addresses,
                _anonymizer=anonymizer,
            )
        if isinstance(item, dict):
            cleaned: dict[str, Any] = {}
            for key, child in item.items():
                if isinstance(key, str):
                    new_key: Any = redact_text(
                        key,
                        workspace_root,
                        anonymize_addresses=anonymize_addresses,
                        _anonymizer=anonymizer,
                    )
                else:
                    new_key = key
                if is_credential_field(key):
                    cleaned[new_key] = _mask_credential_value(child)
                elif force_mask:
                    cleaned[new_key] = _mask_credential_value(child)
                else:
                    cleaned[new_key] = _walk(child)
            return cleaned
        if isinstance(item, (list, tuple)):
            return [_walk(child, force_mask=force_mask) for child in item]
        return item

    return _walk(value)


__all__ = [
    "anonymize_addresses_in_text",
    "is_credential_field",
    "is_network_address_field",
    "redact_payload",
    "redact_text",
]


def anonymize_addresses_in_text(value: Any) -> Any:
    """独立入口：仅对文本中的 IPv4/IPv6 地址做稳定匿名化（不改变凭据策略）。"""
    if not isinstance(value, str) or not value:
        return value
    return _AddressAnonymizer().text(value)
