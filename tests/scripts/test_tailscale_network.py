"""IMP-069：本机组网探测与共享缓存。"""

from __future__ import annotations

import json
import subprocess
import threading

import pytest

from local_webpage_access import tailscale_network as ts


def test_probe_self_addresses_and_running_state(monkeypatch):
    monkeypatch.setattr(ts, "find_tailscale", lambda: "/bin/tailscale")
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "BackendState": "Running",
                    "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.101.102.103"],
                    "Self": {"Online": True},
                    "Peer": {"x": {"TailscaleIPs": ["100.1.1.1"]}},
                }
            ),
            "",
        )

    monkeypatch.setattr(ts.subprocess, "run", run)
    snap = ts.probe_tailscale()
    assert snap["available"] is True
    assert snap["selectedIp"] == "100.101.102.103"
    assert snap["ipv6"] == "fd7a:115c:a1e0::1"
    assert "Peer" not in snap
    assert calls[0][1]["timeout"] == 2
    assert "--json" in calls[0][0]


@pytest.mark.parametrize(
    "data",
    [
        {"BackendState": "Stopped", "Self": {"Online": True}, "TailscaleIPs": ["100.1.1.1"]},
        {"BackendState": "NeedsLogin"},
        {"BackendState": "Running", "Self": {"Online": False}, "TailscaleIPs": ["100.1.1.1"]},
        {"BackendState": "Running", "Self": {"Online": True}, "TailscaleIPs": []},
        {
            "BackendState": "Running",
            "Self": {"Online": True},
            "TailscaleIPs": ["invalid", "127.0.0.1"],
        },
        {"BackendState": "Running", "Self": None},
        [],
        None,
    ],
)
def test_unavailable_state_never_keeps_old_ip(monkeypatch, data):
    monkeypatch.setattr(ts, "find_tailscale", lambda: "tailscale")
    monkeypatch.setattr(
        ts.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(data), ""),
    )
    snap = ts.probe_tailscale()
    assert not snap["available"]
    assert snap["selectedIp"] is None


@pytest.mark.parametrize("error", [OSError("denied"), subprocess.TimeoutExpired("tailscale", 2)])
def test_probe_errors_are_unavailable(monkeypatch, error):
    monkeypatch.setattr(ts, "find_tailscale", lambda: "tailscale")

    def run(*a, **k):
        raise error

    monkeypatch.setattr(ts.subprocess, "run", run)
    assert not ts.probe_tailscale()["available"]


def test_missing_cli_and_invalid_json(monkeypatch):
    monkeypatch.setattr(ts, "find_tailscale", lambda: None)
    assert ts.probe_tailscale()["state"] == "not_installed"
    monkeypatch.setattr(ts, "find_tailscale", lambda: "tailscale")
    monkeypatch.setattr(
        ts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, "{", "")
    )
    assert not ts.probe_tailscale()["available"]


def test_cache_read_never_probes_and_expires(monkeypatch):
    now = [0.0]
    cache = ts.NetworkContextCache(clock=lambda: now[0])
    assert not cache.snapshot()["available"]
    monkeypatch.setattr(
        ts,
        "probe_tailscale",
        lambda: {"available": True, "selectedIp": "100.1.1.1", "state": "Running"},
    )
    cache.refresh()
    now[0] = 59
    assert cache.snapshot()["validForSeconds"] == 1
    assert cache.snapshot()["available"]
    now[0] = 60
    assert not cache.snapshot()["available"]
    assert cache.snapshot()["selectedIp"] is None
    assert cache.snapshot()["state"] == "stale"


def test_background_initial_probe_and_shutdown(monkeypatch):
    called = threading.Event()

    def probe():
        called.set()
        return {"available": False, "state": "Stopped"}

    monkeypatch.setattr(ts, "probe_tailscale", probe)
    cache = ts.NetworkContextCache()
    cache.start()
    assert called.wait(1)
    cache.stop()
    assert not cache.thread.is_alive()
    assert ts.REFRESH_SECONDS == 30


def test_ipv6_only_and_command_failure(monkeypatch):
    monkeypatch.setattr(ts, "find_tailscale", lambda: "tailscale")
    data = {
        "BackendState": "Running",
        "Self": {"Online": True, "TailscaleIPs": ["fd7a:115c:a1e0::1"]},
    }
    monkeypatch.setattr(
        ts.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(data), ""),
    )
    assert ts.probe_tailscale()["selectedIp"] == "fd7a:115c:a1e0::1"
    monkeypatch.setattr(
        ts.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 1, json.dumps(data), "denied"),
    )
    assert not ts.probe_tailscale()["available"]


def test_background_cadence_recovers_and_invalidates_on_error(monkeypatch):
    results = iter(
        [
            {"available": False, "state": "Stopped"},
            {"available": True, "selectedIp": "100.1.1.2", "state": "Running"},
            RuntimeError("unexpected failure"),
        ]
    )
    snapshots, waits = [], []
    cache = ts.NetworkContextCache()

    def probe():
        value = next(results)
        if isinstance(value, Exception):
            raise value
        return value

    class Stop:
        def is_set(self):
            return False

        def wait(self, delay):
            waits.append(delay)
            snapshots.append(cache.snapshot())
            return len(waits) == 3

    monkeypatch.setattr(ts, "probe_tailscale", probe)
    cache._stop = Stop()
    cache._run()
    assert waits == [30, 30, 30]
    assert [s["available"] for s in snapshots] == [False, True, False]
    assert snapshots[-1]["selectedIp"] is None


def test_macos_gui_cli_discovery(monkeypatch):
    monkeypatch.setattr(ts.shutil, "which", lambda name: None)
    monkeypatch.setattr(ts.sys, "platform", "darwin")
    monkeypatch.setattr(
        ts.Path,
        "is_file",
        lambda p: str(p) == "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    )
    monkeypatch.setattr(ts.os, "access", lambda *a: True)
    assert ts.find_tailscale() == "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def test_running_but_control_plane_offline_is_uncertain_for_gateway(monkeypatch):
    data = {"BackendState": "Running", "Self": {"Online": False}, "TailscaleIPs": ["100.1.1.1"]}
    monkeypatch.setattr(ts, "find_tailscale", lambda: "tailscale")
    monkeypatch.setattr(
        ts.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(data), ""),
    )
    snap = ts.probe_tailscale()
    assert snap["available"] is False
    assert snap["selectedIp"] is None
    assert snap["reason"] == "control_offline"
    assert snap["reason"] in ts.UNCERTAIN_PROBE_REASONS


def test_find_tailscale_windows_and_linux_and_which(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 find_tailscale 的 which 命中、Windows 候选路径与 Linux 回退。"""
    monkeypatch.setattr(ts.shutil, "which", lambda _name: "/usr/bin/tailscale")
    assert ts.find_tailscale() == "/usr/bin/tailscale"

    monkeypatch.setattr(ts.shutil, "which", lambda _name: None)
    monkeypatch.setattr(ts.sys, "platform", "win32")
    monkeypatch.setenv("ProgramFiles", "/fake/pf")
    monkeypatch.setattr(
        ts.Path,
        "is_file",
        lambda p: str(p).replace("\\", "/") == "/fake/pf/Tailscale/tailscale.exe",
    )
    monkeypatch.setattr(ts.os, "access", lambda *_a: True)
    assert ts.find_tailscale() is not None

    monkeypatch.setattr(ts.sys, "platform", "linux")
    assert ts.find_tailscale() is None


def test_container_runtime_detection_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 _container_runtime 的 .dockerenv、cgroup 命中/未命中与 OSError。"""
    monkeypatch.setattr(ts.Path, "exists", lambda p: str(p) == "/.dockerenv")
    assert ts._container_runtime() is True

    monkeypatch.setattr(ts.Path, "exists", lambda _p: False)
    monkeypatch.setattr(ts.Path, "is_file", lambda p: str(p) == "/proc/1/cgroup")
    monkeypatch.setattr(ts.Path, "read_text", lambda _p, **kw: "0::/kubepods/burstable")
    assert ts._container_runtime() is True

    monkeypatch.setattr(ts.Path, "read_text", lambda _p, **kw: "0::/init.scope")
    assert ts._container_runtime() is False

    monkeypatch.setattr(
        ts.Path, "exists", lambda _p: (_ for _ in ()).throw(OSError("permission denied"))
    )
    assert ts._container_runtime() is False


def test_local_interface_addresses_all_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 Linux(ip -j)、macOS(ifconfig -a)、Windows(PowerShell) 与异常/未知平台分支。"""
    # Linux: returncode != 0 / 非 list / 混合有效与脏条目
    monkeypatch.setattr(ts.sys, "platform", "linux")
    monkeypatch.setattr(
        ts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "err")
    )
    assert ts._local_interface_addresses() is None

    monkeypatch.setattr(
        ts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, "{}", "")
    )
    assert ts._local_interface_addresses() is None

    linux_payload = [
        "not-a-dict",
        {"ifname": "", "addr_info": [{"local": "1.2.3.4"}]},
        {"ifname": "lo", "addr_info": []},
        {
            "ifname": "tailscale0",
            "addr_info": [
                "bad-entry",
                {"local": ""},
                {"local": "100.64.0.1"},
                {"local": "[fd7a:115c:a1e0::1]"},
            ],
        },
    ]
    monkeypatch.setattr(
        ts.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(linux_payload), ""),
    )
    assert ts._local_interface_addresses() == {
        "tailscale0": ["100.64.0.1", "fd7a:115c:a1e0::1"]
    }

    # macOS: returncode != 0 / 正常解析含前导空行、非法地址、重复地址与 scope id
    monkeypatch.setattr(ts.sys, "platform", "darwin")
    monkeypatch.setattr(
        ts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "err")
    )
    assert ts._local_interface_addresses() is None

    darwin_out = "\n".join(
        [
            "  orphan line before interface",
            "utun3: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280",
            "\toptions=6463<RXCSUM>",
            "\tinet 100.64.0.2 --> 100.64.0.2 netmask 0xffffffff",
            "\tinet 100.64.0.2 --> 100.64.0.2 netmask 0xffffffff",
            "\tinet not-an-ip",
            "\tinet6 fd7a:115c:a1e0::2%utun3 prefixlen 128",
        ]
    )
    monkeypatch.setattr(
        ts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, darwin_out, "")
    )
    assert ts._local_interface_addresses() == {
        "utun3": ["100.64.0.2", "fd7a:115c:a1e0::2"]
    }

    # Windows: returncode != 0 / 单对象 dict / 非法 JSON 类型 / list 去重与脏条目
    monkeypatch.setattr(ts.sys, "platform", "win32")
    monkeypatch.setattr(
        ts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "err")
    )
    assert ts._local_interface_addresses() is None

    monkeypatch.setattr(
        ts.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            [], 0, json.dumps({"InterfaceAlias": "Tailscale", "IPAddress": "100.64.0.3"}), ""
        ),
    )
    assert ts._local_interface_addresses() == {"Tailscale": ["100.64.0.3"]}

    monkeypatch.setattr(
        ts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, '"bad"', "")
    )
    assert ts._local_interface_addresses() is None

    win_list = [
        "bad",
        {"InterfaceAlias": "", "IPAddress": "100.64.0.9"},
        {"InterfaceAlias": "Tailscale", "IPAddress": "100.64.0.3"},
        {"InterfaceAlias": "Tailscale", "IPAddress": "100.64.0.3"},
        {"InterfaceAlias": "Tailscale", "IPAddress": "fd7a:115c:a1e0::3%12"},
    ]
    monkeypatch.setattr(
        ts.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(win_list), ""),
    )
    assert ts._local_interface_addresses() == {
        "Tailscale": ["100.64.0.3", "fd7a:115c:a1e0::3"]
    }

    # 子进程异常 & 未知平台
    monkeypatch.setattr(
        ts.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no ps"))
    )
    assert ts._local_interface_addresses() is None

    monkeypatch.setattr(ts.sys, "platform", "freebsd")
    assert ts._local_interface_addresses() is None


def test_interface_checks_and_probe_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 _tailscale_interface_name、_interface_checks、非 list/非 str IP、cached_tls_snapshot 与并发锁。"""
    monkeypatch.setattr(ts.sys, "platform", "darwin")
    assert ts._tailscale_interface_name("utun4") is True
    assert ts._tailscale_interface_name("en0") is False
    monkeypatch.setattr(ts.sys, "platform", "linux")
    assert ts._tailscale_interface_name("tailscale0") is True
    assert ts._tailscale_interface_name("eth0") is False
    monkeypatch.setattr(ts.sys, "platform", "win32")
    assert ts._tailscale_interface_name("Tailscale") is True
    assert ts._tailscale_interface_name("") is False

    # interface_probe_failed
    monkeypatch.setattr(ts, "_local_interface_addresses", lambda: None)
    failed = ts._interface_checks({4: "100.64.0.1"})
    assert failed["interfaceReason"] == "interface_probe_failed"

    # 双栈均命中同一接口（含非 Tailscale 接口跳过 & names 去重）
    monkeypatch.setattr(ts.sys, "platform", "darwin")
    monkeypatch.setattr(
        ts,
        "_local_interface_addresses",
        lambda: {
            "en0": ["192.168.1.5"],
            "utun4": ["100.64.0.1", "fd7a:115c:a1e0::1"],
        },
    )
    ok = ts._interface_checks({4: "100.64.0.1", 6: "fd7a:115c:a1e0::1"})
    assert ok["interfaceVerified"] is True
    assert ok["allAddressesOwned"] is True
    assert ok["interfaceName"] == "utun4"

    # TailscaleIPs 非 list 与包含非字符串元素
    monkeypatch.setattr(ts, "find_tailscale", lambda: "tailscale")
    bad_list = {"BackendState": "Running", "Self": {"Online": True}, "TailscaleIPs": "100.64.0.1"}
    monkeypatch.setattr(
        ts.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(bad_list), ""),
    )
    assert ts.probe_tailscale()["reason"] == "invalid_addresses"

    mixed = {"BackendState": "Running", "Self": {"Online": True}, "TailscaleIPs": [123, "100.64.0.1"]}
    monkeypatch.setattr(
        ts.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(mixed), ""),
    )
    assert ts.probe_tailscale()["selectedIp"] == "100.64.0.1"

    # cached_tls_snapshot：缓存命中、不确定故障保留旧可用、旧不可用不升格、明确离线清空
    monkeypatch.setattr(ts, "_tls_snapshot", None)
    monkeypatch.setattr(ts, "_tls_checked_at", None)
    clock = [100.0]
    monkeypatch.setattr(ts.time, "monotonic", lambda: clock[0])
    probes = iter(
        [
            {"available": False, "state": "Stopped", "reason": "not_connected"},
            {"available": False, "state": "unavailable", "reason": "timeout"},
            {"available": True, "state": "Running", "reason": "", "selectedIp": "100.64.0.1"},
            {"available": False, "state": "Running", "reason": "control_offline"},
        ]
    )
    monkeypatch.setattr(ts, "probe_tailscale", lambda: next(probes))
    s1 = ts.cached_tls_snapshot()
    assert s1["available"] is False
    # 30s 内命中缓存不重探
    clock[0] = 110.0
    assert ts.cached_tls_snapshot()["state"] == "Stopped"
    # 超过 30s 且上一次不可用 → 不保留
    clock[0] = 140.0
    assert ts.cached_tls_snapshot()["reason"] == "timeout"
    # 恢复可用后，再次出现不确定原因 → 保留可用地址
    clock[0] = 180.0
    assert ts.cached_tls_snapshot()["available"] is True
    clock[0] = 220.0
    retained = ts.cached_tls_snapshot()
    assert retained["available"] is True
    assert retained["reason"] == "control_offline"

    # NetworkContextCache：并发 refresh 跳过 & stop 已置位直接退出 _run
    cache = ts.NetworkContextCache()
    assert cache._refresh_lock.acquire(blocking=False)
    try:
        called = False
        monkeypatch.setattr(ts, "probe_tailscale", lambda: (_ for _ in ()).throw(AssertionError("should skip")))
        cache.refresh()
        assert not called
    finally:
        cache._refresh_lock.release()
    cache._stop.set()
    cache._run()
