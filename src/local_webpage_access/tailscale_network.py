"""IMP-069：LWA 运行环境的 Tailscale 只读探测及进程内共享快照。"""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REFRESH_SECONDS = 30
STALE_SECONDS = 60
PROBE_TIMEOUT_SECONDS = 2
UNCERTAIN_PROBE_REASONS = frozenset(
    {
        "timeout",
        "probe_failed",
        "command_failed",
        "invalid_status",
        "invalid_addresses",
        "control_offline",
    }
)
_tls_probe_lock = threading.Lock()
_tls_snapshot: dict[str, Any] | None = None
_tls_checked_at: float | None = None


def find_tailscale() -> str | None:
    """兼容服务 PATH 与 macOS GUI / Windows 常规安装。"""
    found = shutil.which("tailscale")
    if found:
        return found
    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates = [
            Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
            Path("/usr/local/bin/tailscale"),
            Path("/opt/homebrew/bin/tailscale"),
        ]
    elif sys.platform == "win32":
        candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale/tailscale.exe"
        ]
    return next((str(p) for p in candidates if p.is_file() and os.access(p, os.X_OK)), None)


def _container_runtime() -> bool:
    """只读识别常见容器运行环境；识别失败按非容器处理（由其他证据判定）。"""
    try:
        if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
            return True
        cgroup = Path("/proc/1/cgroup")
        if cgroup.is_file():
            text = cgroup.read_text(encoding="utf-8", errors="replace").lower()
            if any(token in text for token in ("docker", "kubepods", "containerd", "lxc", "podman")):
                return True
    except OSError:
        pass
    return False


def _runtime_markers(data: dict[str, Any] | None = None) -> dict[str, Any]:
    """采集 Tailscale 入站路径运行形态标记（用户态/容器）。"""
    payload = data if isinstance(data, dict) else {}
    tun_flag = payload.get("TUN")
    # tailscale status --json 在 userspace-networking 下 TUN=false；
    # 若字段缺失则由 platform/runtime 检查决定，不把缺失当作普通 TUN。
    user_space = tun_flag is False
    container = _container_runtime()
    runtime_path = "user_space" if user_space else ("container" if container else "system")
    return {
        "userSpace": bool(user_space),
        "container": bool(container),
        "runtimePath": runtime_path,
        "tun": tun_flag if isinstance(tun_flag, bool) else None,
    }


def _local_interface_addresses() -> dict[str, list[str]] | None:
    """只读枚举本机接口地址；失败返回 None（由上层 fail-closed 拒绝入口）。"""
    try:
        if sys.platform == "linux":
            proc = subprocess.run(
                ["ip", "-j", "addr", "show"],
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT_SECONDS,
                check=False,
            )
            if proc.returncode:
                return None
            rows = json.loads(proc.stdout)
            if not isinstance(rows, list):
                return None
            out: dict[str, list[str]] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("ifname") or "")
                if not name:
                    continue
                values: list[str] = []
                for info in row.get("addr_info") or []:
                    if not isinstance(info, dict):
                        continue
                    local = info.get("local")
                    if isinstance(local, str) and local:
                        values.append(local.strip("[]"))
                if values:
                    out[name] = values
            return out
        if sys.platform == "darwin":
            proc = subprocess.run(
                ["/sbin/ifconfig", "-a"],
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT_SECONDS,
                check=False,
            )
            if proc.returncode:
                return None
            out = {}
            current = ""
            for line in proc.stdout.splitlines():
                if line and not line[0].isspace() and ":" in line:
                    current = line.split(":", 1)[0].strip()
                    continue
                if not current:
                    continue
                parts = line.split()
                if len(parts) >= 2 and parts[0] in {"inet", "inet6"}:
                    raw = parts[1].strip("[]").split("%", 1)[0]
                    try:
                        normalized = str(ipaddress.ip_address(raw))
                    except ValueError:
                        continue
                    out.setdefault(current, [])
                    if normalized not in out[current]:
                        out[current].append(normalized)
            return out
        if sys.platform == "win32":
            script = (
                "Get-NetIPAddress | Select-Object InterfaceAlias,IPAddress "
                "| ConvertTo-Json -Compress"
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT_SECONDS,
                check=False,
            )
            if proc.returncode:
                return None
            rows = json.loads(proc.stdout or "[]")
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list):
                return None
            out = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("InterfaceAlias") or "")
                ip = str(row.get("IPAddress") or "").strip("[]").split("%", 1)[0]
                if name and ip:
                    out.setdefault(name, [])
                    if ip not in out[name]:
                        out[name].append(ip)
            return out
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError, json.JSONDecodeError):
        return None
    return None


def _tailscale_interface_name(name: str) -> bool:
    value = name.strip()
    if sys.platform == "darwin":
        return value.startswith("utun")
    if sys.platform == "linux":
        return value == "tailscale0" or value.startswith("tailscale")
    return bool(value)


def _interface_checks(ips: dict[int, str]) -> dict[str, Any]:
    """按 IPv4/IPv6 分别核实地址是否实际位于本机 Tailscale 接口。"""
    local = _local_interface_addresses()
    result: dict[str, Any] = {
        "interfaceVerified": False,
        "allAddressesOwned": False,
        "verifiedAddresses": [],
        "interfaceName": None,
        "interfaceReason": "",
        "interfaceChecks": {},
    }
    if local is None:
        result["interfaceReason"] = "interface_probe_failed"
        return result
    owned: list[str] = []
    names: list[str] = []
    checks: dict[str, Any] = {}
    all_owned = True
    for family, key in ((4, "ipv4"), (6, "ipv6")):
        address = ips.get(family)
        if not address:
            checks[key] = {"address": None, "owned": None, "interface": None}
            continue
        matched_iface: str | None = None
        for iface, addresses in local.items():
            if not _tailscale_interface_name(iface):
                continue
            if address in addresses:
                matched_iface = iface
                break
        checks[key] = {
            "address": address,
            "owned": matched_iface is not None,
            "interface": matched_iface,
        }
        if matched_iface is not None:
            owned.append(address)
            if matched_iface not in names:
                names.append(matched_iface)
        else:
            all_owned = False
    result.update(
        {
            "interfaceVerified": bool(owned),
            "allAddressesOwned": bool(owned) and all_owned,
            "verifiedAddresses": owned,
            "interfaceName": names[0] if names else None,
            "interfaceReason": "" if owned else "interface_address_not_owned",
            "interfaceChecks": checks,
        }
    )
    return result


def _unavailable(state: str, reason: str = "") -> dict[str, Any]:
    return {
        "available": False,
        "state": state,
        "reason": reason or state,
        "ipv4": None,
        "ipv6": None,
        "selectedIp": None,
        **_runtime_markers(),
        "interfaceVerified": False,
        "allAddressesOwned": False,
        "verifiedAddresses": [],
        "interfaceName": None,
        "interfaceReason": "",
        "interfaceChecks": {},
    }


def probe_tailscale() -> dict[str, Any]:
    """每轮最多一个只读子进程；只输出本机字段，不泄漏 tailnet peers。"""
    executable = find_tailscale()
    if not executable:
        return _unavailable("not_installed")
    try:
        proc = subprocess.run(
            [executable, "status", "--json", "--peers=false"],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode:
            return _unavailable("unavailable", "command_failed")
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            return _unavailable("unknown", "invalid_status")
        state = data.get("BackendState")
        own = data.get("Self")
        if state != "Running" or not isinstance(own, dict):
            return _unavailable(str(state or "unknown"), "not_connected")
        if own.get("Online") is not True:
            # 后端 Running 但控制面暂时断开：数据面可能仍可达，属瞬时抖动；
            # 网关侧按「未知」处理，避免抖动期间摘掉 Tailscale TLS 主机并 reload。
            return _unavailable("Running", "control_offline")
        addresses = data.get("TailscaleIPs") or own.get("TailscaleIPs") or []
        if not isinstance(addresses, list):
            return _unavailable("unknown", "invalid_addresses")
        ips: dict[int, str] = {}
        for value in addresses:
            if not isinstance(value, str):
                continue
            try:
                addr = ipaddress.ip_address(value)
            except ValueError:
                continue
            if not (
                addr.is_loopback or addr.is_unspecified or addr.is_multicast or addr.is_link_local
            ):
                ips.setdefault(addr.version, str(addr))
        if not ips:
            return _unavailable("Running", "no_address")
        markers = _runtime_markers(data)
        interface = _interface_checks(ips)
        return {
            "available": True,
            "state": "Running",
            "reason": "",
            "ipv4": ips.get(4),
            "ipv6": ips.get(6),
            "selectedIp": ips.get(4) or ips[6],
            **markers,
            **interface,
        }
    except subprocess.TimeoutExpired:
        return _unavailable("unavailable", "timeout")
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError):
        return _unavailable("unknown", "probe_failed")


def cached_tls_snapshot() -> dict[str, Any]:
    """TLS 入口同步的 30 秒单飞快照；未知保留最近可信地址，明确离线才清除。

    这份缓存只服务网关配置，不供管理页显示；UI 仍遵守 NetworkContextCache
    的新鲜度规则。复制返回值，避免调用方改写共享快照。
    """
    global _tls_snapshot, _tls_checked_at
    with _tls_probe_lock:
        now = time.monotonic()
        if _tls_checked_at is not None and now - _tls_checked_at < REFRESH_SECONDS:
            return dict(_tls_snapshot or {})
        data = probe_tailscale()
        if data.get("reason") in UNCERTAIN_PROBE_REASONS and _tls_snapshot:
            if _tls_snapshot.get("available"):
                data = {**_tls_snapshot, "state": data.get("state"), "reason": data["reason"]}
        _tls_snapshot = dict(data)
        _tls_checked_at = time.monotonic()
        return dict(data)


class NetworkContextCache:
    """只由后台任务更新；API 不触发探测，过期不暴露旧地址。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._stop = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._started = False
        self._data = _unavailable("unknown")
        self._updated: float | None = None
        self._checked_at: str | None = None
        self.thread = threading.Thread(target=self._run, name="lwa-tailscale-probe", daemon=True)

    def refresh(self) -> None:
        # 防止同一缓存意外出现两个并发采集者。
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            try:
                data = probe_tailscale()
            except Exception:  # 单轮异常不终结后台检测，也不继续提供旧 available。
                data = _unavailable("unknown", "probe_failed")
            with self._lock:
                self._data = data
                self._updated = self._clock()
                self._checked_at = datetime.now(timezone.utc).isoformat()
        finally:
            self._refresh_lock.release()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            age = None if self._updated is None else max(0, self._clock() - self._updated)
            data = dict(self._data)
            if age is not None and age >= STALE_SECONDS:
                data = _unavailable("stale")
            return {
                **data,
                "checkedAt": self._checked_at,
                "validForSeconds": 0 if age is None else max(0, STALE_SECONDS - age),
            }

    def _run(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            if self._stop.wait(REFRESH_SECONDS):
                break

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._started:
                return
            self._stop.clear()
            self._started = True
            self.thread.start()

    def stop(self) -> None:
        with self._lifecycle_lock:
            if not self._started:
                return
            self._stop.set()
            thread = self.thread
        thread.join(timeout=PROBE_TIMEOUT_SECONDS + 0.5)
        with self._lifecycle_lock:
            self._started = False
