"""多网卡发布地址及工作区手工策略回归。"""

from __future__ import annotations

import json
import subprocess

import pytest
from typer.testing import CliRunner

from local_webpage_access import access_workflow, lan_network, ports
from local_webpage_access.cli import app
from local_webpage_access.config import Config, load_config

# ---- merged imports ----
from types import SimpleNamespace
from local_webpage_access import platform_support as ps
from local_webpage_access import wsl_network as wn
from local_webpage_access import access
from local_webpage_access import doctor
from local_webpage_access import status
from local_webpage_access.models import InstanceManifest
from local_webpage_access.static_gateway import StaticGateway
from tests.scripts.test_access import _seed_static
import threading
from pathlib import Path
from local_webpage_access.config import PortPool
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.status import instance_status
import tests.scripts.conftest as cf


@pytest.fixture(autouse=True)
def reset_candidates():
    lan_network._discover.cache_clear()
    yield
    lan_network._discover.cache_clear()


def test_linux_prefers_active_ethernet_in_interface_order(monkeypatch):
    def interface(name, address, *, kind="", active=True):
        return {
            "ifname": name,
            "link_type": "ether",
            "flags": ["UP", "BROADCAST", "LOWER_UP"] if active else ["UP", "NO-CARRIER"],
            "operstate": "UP" if active else "DOWN",
            "linkinfo": {"info_kind": kind},
            "addr_info": [{"family": "inet", "scope": "global", "local": address}],
        }

    interfaces = [
        interface("wlan0", "192.168.1.3"),
        interface("eth1", "192.168.1.10"),
        interface("eth0", "192.168.1.50"),
        interface("eth2", "192.168.1.4", active=False),
        interface("mihomo", "198.18.0.1", kind="tun"),
        interface("wg0", "10.5.0.2", kind="wireguard"),
    ]
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, json.dumps(interfaces)))
    assert ports.detect_lan_ip() == "192.168.1.50"


def test_cli_sets_workspace_policy_and_restores_auto(workspace, monkeypatch):
    workspace.config_path.write_text(
        "# 保留已有注释\nstaticGateway: builtin\nlanIpStrategy: auto # 保留行尾\nmanualLanIp: null\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ports, "detect_lan_ip", lambda: "192.168.1.50")
    runner = CliRunner()
    args = ["--workspace", str(workspace.root), "access", "lan"]
    before = workspace.config_path.read_bytes()
    rejected = runner.invoke(app, [*args, "set", "198.18.0.1"])
    assert rejected.exit_code == 2
    assert workspace.config_path.read_bytes() == before

    set_result = runner.invoke(app, [*args, "set", "192.168.1.10"])
    assert set_result.exit_code == 0, set_result.output
    saved = load_config(workspace)
    assert (saved.lanIpStrategy, saved.manualLanIp) == ("manual", "192.168.1.10")
    assert "# 保留已有注释" in workspace.config_path.read_text()
    assert "# 保留行尾" in workspace.config_path.read_text()

    show_result = runner.invoke(app, [*args, "show"])
    assert show_result.exit_code == 0, show_result.output
    assert "192.168.1.10" in show_result.output

    auto_result = runner.invoke(app, [*args, "auto"])
    assert auto_result.exit_code == 0, auto_result.output
    saved = load_config(workspace)
    assert (saved.lanIpStrategy, saved.manualLanIp) == ("auto", None)
    assert "192.168.1.50" in auto_result.output


def test_background_uses_new_manual_policy_with_old_config(workspace, registry, config, monkeypatch):
    access_workflow.reset_lan_refresh_throttle_state()
    workspace.config_path.write_text(
        "staticGateway: builtin\nlanIpStrategy: manual\nmanualLanIp: 192.168.1.10\n",
        encoding="utf-8",
    )
    assert isinstance(config, Config) and config.lanIpStrategy == "auto"
    monkeypatch.setattr(ports, "detect_lan_ip", lambda: "192.168.1.50")
    synced = []
    monkeypatch.setattr(
        "local_webpage_access.access.sync_caddy_tls_bind",
        lambda ws, cfg, ip: synced.append(ip) or (False, None),
    )
    assert access_workflow.maybe_throttled_lan_refresh(workspace, config, registry) is None
    assert synced == ["192.168.1.10"]


def test_macos_uses_hardware_type_over_interface_number(monkeypatch):
    hardware = "Hardware Port: Wi-Fi\nDevice: en0\n\nHardware Port: Ethernet\nDevice: en5\n"
    interfaces = (
        "en0: flags=1<UP,BROADCAST>\n\tinet 192.168.1.10\n\tstatus: active\n"
        "en5: flags=1<UP,BROADCAST>\n\tinet 192.168.1.50\n\tstatus: active\n"
        "utun0: flags=1<UP,POINTOPOINT>\n\tinet 198.18.0.1\n"
    )
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(
        lan_network, "_run", lambda command, **kw: hardware if "networksetup" in command[0] else interfaces
    )
    assert [(c.interface, c.address) for c in lan_network.lan_candidates()] == [
        ("en5", "192.168.1.50"),
        ("en0", "192.168.1.10"),
    ]


def test_windows_uses_interface_index_within_media_type(monkeypatch):
    rows = [
        {"interface": "Wireless", "medium": 9, "index": 1, "address": "192.168.1.3"},
        {"interface": "Ethernet A", "medium": 14, "index": 8, "address": "192.168.1.10"},
        {"interface": "Ethernet B", "medium": 14, "index": 3, "address": "192.168.1.50"},
    ]
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(lan_network, "_run", lambda *a, **kw: json.dumps(rows))
    assert ports.detect_lan_ip() == "192.168.1.50"


@pytest.mark.parametrize("address", ["198.18.0.1", "172.19.0.1", "100.64.1.2"])
def test_unavailable_interface_probe_rejects_unverified_udp_address(monkeypatch, address):
    class UdpSocket:
        def connect(self, _target):
            pass

        def getsockname(self):
            return address, 12345

        def close(self):
            pass

    monkeypatch.setattr(ports, "lan_candidates", lambda: None)
    monkeypatch.setattr(ports.socket, "socket", lambda *_args: UdpSocket())
    resolution = ports.detect_lan_resolution()
    assert ports.detect_lan_ip() is None
    assert resolution.ip is None
    if address != "198.18.0.1":
        assert resolution.source == "udp"
        assert resolution.reason == "source_unverified"
        assert resolution.probe_address == address


def test_enumerated_empty_result_differs_from_unavailable_probe(monkeypatch):
    monkeypatch.setattr(ports, "lan_candidates", lambda: ())
    resolution = ports.detect_lan_resolution()
    assert resolution.ip is None
    assert resolution.reason == "no_candidates"


def test_manual_resolution_keeps_explicit_priority(config):
    config.lanIpStrategy = "manual"
    config.manualLanIp = "192.168.1.14"
    resolution = ports.resolve_lan_resolution(config)
    assert resolution.ip == "192.168.1.14"
    assert resolution.source == "manual"
    assert resolution.reason is None


@pytest.mark.parametrize("kind", ["bridge", "vlan", "veth"])
def test_linux_accepts_verified_bridge_vlan_and_container_interfaces(monkeypatch, kind):
    rows = [
        {
            "ifname": "mihomo",
            "link_type": "ether",
            "flags": ["UP"],
            "operstate": "UP",
            "linkinfo": {"info_kind": "tun"},
            "addr_info": [{"family": "inet", "scope": "global", "local": "10.8.0.1"}],
        },
        {
            "ifname": f"lan-{kind}",
            "link_type": "ether",
            "flags": ["UP", "LOWER_UP"],
            "operstate": "UP",
            "linkinfo": {"info_kind": kind},
            "addr_info": [{"family": "inet", "scope": "global", "local": "192.168.1.20"}],
        },
    ]
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(lan_network, "_run", lambda *a, **kw: json.dumps(rows))
    resolution = ports.detect_lan_resolution()
    # 虚拟桥接/VLAN/veth 接口不得被误判为可信物理 LAN。
    assert resolution.ip != "192.168.1.20"
    assert resolution.interface != f"lan-{kind}"


def test_linux_only_tunnel_has_no_automatic_candidate(monkeypatch):
    rows = [
        {
            "ifname": "mihomo",
            "link_type": "ether",
            "flags": ["UP"],
            "operstate": "UP",
            "linkinfo": {"info_kind": "tun"},
            "addr_info": [{"family": "inet", "scope": "global", "local": "198.18.0.1"}],
        }
    ]
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(lan_network, "_run", lambda *a, **kw: json.dumps(rows))
    assert ports.detect_lan_resolution().reason == "no_candidates"


# ---- merged from test_bug943_wsl_output.py ----

NETSH_TEXT = (
    "\r\n侦听 ipv4:                 连接到 ipv4:\r\n\r\n"
    "地址            端口        地址            端口\r\n"
    "--------------- ----------  --------------- ----------\r\n"
    "0.0.0.0         23722       172.22.148.94   23722\r\n"
    "0.0.0.0         24722       172.22.148.94   24722\r\n\r\n"
)
NETSH_GBK = NETSH_TEXT.encode("gbk")


def test_gbk_netsh_decodes_exactly_and_preserves_both_rules() -> None:
    assert NETSH_GBK.startswith(bytes.fromhex("0d0ad5ecccfd20697076343a"))
    decoded = ps._decode_wsl_cli_output(NETSH_GBK)
    assert decoded == NETSH_TEXT.replace("\r\n", "\n")
    assert [(r.listen_port, r.connect_port) for r in wn.parse_portproxy_text(decoded)] == [
        (23722, 23722),
        (24722, 24722),
    ]


@pytest.mark.parametrize(
    ("encoding", "prefix"),
    [
        ("utf-8", b""),
        ("utf-8-sig", b""),
        ("utf-16-le", b""),
        ("utf-16-le", b"\xff\xfe"),
        ("utf-16-be", b"\xfe\xff"),
    ],
)
@pytest.mark.parametrize("label", ["version", "版本"])
def test_wsl_unicode_outputs_remain_compatible(encoding: str, prefix: bytes, label: str) -> None:
    text = f"WSL {label}: 2.4.13.0\r\nWindows {label}: 10.0.19045.6456\r\n"
    raw = prefix + text.encode(encoding)
    assert ps._decode_wsl_cli_output(raw) == text.replace("\r\n", "\n")


@pytest.mark.parametrize("raw", [None, b"", "", "nat\x00\r\n"])
def test_empty_and_predecoded_outputs_remain_compatible(raw) -> None:
    assert ps._decode_wsl_cli_output(raw) == ("nat\n" if raw else "")


def _runner_snapshot(monkeypatch, portproxy: bytes, *, profile: bytes = b""):
    monkeypatch.setattr(ps, "_wsl_exe_candidates", lambda: ["wsl.exe"])
    monkeypatch.setattr(ps, "detect_wsl_kernel_kind", lambda: "2")

    def runner(args, **kwargs):
        assert kwargs["text"] is False
        if args == ["wsl.exe", "--version"]:
            out = "WSL 版本: 3.0.3.0\r\nWindows 版本: 10.0.19045.6456\r\n".encode(
                "utf-16-le"
            )
        elif args == ["wslinfo", "--networking-mode"]:
            out = b"nat\n"
        elif args[1:] == ["interface", "portproxy", "show", "all"]:
            out = portproxy
        elif "Get-NetIPAddress" in args[-1]:
            out = "10.180.105.74|无线网络|Dhcp\r\n".encode("utf-8")
        elif "Get-NetRoute" in args[-1]:
            out = "无线网络|10.180.105.1|0\r\n".encode("utf-8")
        elif "Get-NetConnectionProfile" in args[-1]:
            out = "无线网络|Private\r\n".encode("utf-8")
        elif "Get-NetTCPConnection" in args[-1]:
            out = b"0.0.0.0|8080\n"
        elif "Get-NetFirewallProfile" in args[-1]:
            out = b"Private|Block\n"
        elif "Get-NetFirewallHyperV" in args[-1]:
            out = b"S|WSL|Block\n"
        elif args[-1] == "Write-Output $env:USERPROFILE":
            out = profile
        else:
            pytest.fail(f"意外命令：{args}")
        return SimpleNamespace(returncode=0, stdout=out, stderr=b"")

    snapshot = wn.collect_wsl_network_snapshot(
        platform="wsl", guest_ip="172.22.148.94", runner=runner, use_cache=False
    )
    assert snapshot is not None
    assert snapshot.networking_mode == wn.MODE_NAT
    assert snapshot.package_version == "3.0.3.0"
    assert snapshot.host_lan_ip == "10.180.105.74"
    return snapshot


def test_runner_gbk_ssh_rules_visible_but_web_entries_missing(monkeypatch) -> None:
    snapshot = _runner_snapshot(monkeypatch, NETSH_GBK)
    assert snapshot.capabilities["portproxy"].status == "available"
    assert snapshot.to_dict()["portproxyRules"] == [
        {
            "listenAddress": "0.0.0.0",
            "listenPort": port,
            "connectAddress": "172.22.148.94",
            "connectPort": port,
            "targetsGuestDynamicIp": True,
        }
        for port in (23722, 24722)
    ]
    for alias, expected_port in [(None, 18000), ("hello-lwa", 8080)]:
        access = wn.describe_instance_access(
            snapshot, host_port=18000, route_host=alias, config=Config()
        )
        assert access.lan_exposure == wn.EXPOSURE_ENTRY_MISSING
        assert access.expected_port == expected_port
        assert access.host_lan_url is None


@pytest.mark.parametrize(
    ("connect_port", "alias", "url"),
    [
        (18000, None, "http://10.180.105.74:19000"),
        (8080, "hello-lwa", "http://10.180.105.74:19000/hello-lwa/"),
    ],
)
def test_runner_gbk_web_rule_matches_connect_port(monkeypatch, connect_port, alias, url) -> None:
    raw = (NETSH_TEXT + f"0.0.0.0         19000       127.0.0.1      {connect_port}\r\n").encode(
        "gbk"
    )
    snapshot = _runner_snapshot(monkeypatch, raw)
    assert len(snapshot.portproxy_rules) == 3
    access = wn.describe_instance_access(
        snapshot, host_port=18000, route_host=alias, config=Config()
    )
    assert access.lan_exposure == wn.EXPOSURE_CANDIDATE_UNVERIFIED
    assert access.host_lan_url == url
    assert access.listen_port == 19000
    assert access.connect_port == connect_port
    assert access.connect_address == "127.0.0.1"


@pytest.mark.parametrize(
    "raw", [b"\x81", b"\x81\x30", b"\xff\xfe\x00", b"\xfe\xff\x00", b"W\x00S"]
)
def test_runner_undecodable_portproxy_is_unknown(monkeypatch, raw) -> None:
    snapshot = _runner_snapshot(monkeypatch, raw)
    cap = snapshot.capabilities["portproxy"]
    assert cap.status == "unknown"
    assert cap.reason == "decode-error"
    assert snapshot.portproxy_rules == []
    access = wn.describe_instance_access(
        snapshot, host_port=18000, route_host="hello-lwa", config=Config()
    )
    assert access.lan_exposure == wn.EXPOSURE_UNKNOWN
    assert access.host_lan_url is None


def test_runner_empty_portproxy_proves_web_entry_missing(monkeypatch) -> None:
    snapshot = _runner_snapshot(monkeypatch, b"")
    assert snapshot.capabilities["portproxy"].status == "available"
    assert snapshot.portproxy_rules == []
    access = wn.describe_instance_access(
        snapshot, host_port=18000, route_host=None, config=Config()
    )
    assert access.lan_exposure == wn.EXPOSURE_ENTRY_MISSING


def test_runner_undecodable_profile_does_not_abort_snapshot(monkeypatch) -> None:
    snapshot = _runner_snapshot(monkeypatch, NETSH_GBK, profile=b"\x81")
    assert snapshot.capabilities["wslconfig"].status == "unknown"
    assert snapshot.capabilities["wslconfig"].reason == "decode-error"
    assert len(snapshot.portproxy_rules) == 2


# ---- merged from test_lan_acceptance_followup.py ----

LAN = "192.168.1.14"
BAD = "http://[broken:8080/demo/"


def test_static_enable_keeps_legal_links_when_lan_is_unknown(workspace, registry, config, monkeypatch):
    from local_webpage_access.hosting import _enable_static

    manifest = _seed_static(
        workspace, registry, "demo", lan_url=f"http://{LAN}:21000",
        route_host="demo", route_url=f"http://{LAN}:8080/demo/",
    )
    monkeypatch.setattr(ports, "detect_lan_ip", lambda: None)
    monkeypatch.setattr(StaticGateway, "enable", lambda *a, **kw: None)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "builtin")
    updated = _enable_static(workspace, config, registry, "demo", manifest, workspace.app_public("demo"))
    assert updated.network.lanUrl == f"http://{LAN}:21000"
    assert updated.network.routeUrl == f"http://{LAN}:8080/demo/"
    assert updated.network.healthUrl == "http://127.0.0.1:21000"


def test_status_marks_preserved_entry_for_review_when_lan_is_unknown(
    workspace, registry, config, monkeypatch,
):
    _seed_static(workspace, registry, "demo", lan_url=f"http://{LAN}:21000")
    monkeypatch.setattr(ports, "detect_lan_ip", lambda: None)
    monkeypatch.setattr("local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None)
    snap = status.instance_status(workspace, config, registry, "demo")
    assert snap.lan_url == f"http://{LAN}:21000"
    assert snap.lan_address_stale


@pytest.mark.parametrize("field", ["lanUrl", "routeUrl"])
def test_bad_url_is_reported_and_refresh_can_repair_it(
    workspace, registry, config, monkeypatch, field,
):
    manifest = _seed_static(
        workspace, registry, "demo", lan_url=f"http://{LAN}:21000",
        route_host="demo", route_url=f"http://{LAN}:8080/demo/",
    )
    setattr(manifest.network, field, BAD)
    path = workspace.app_manifest_path("demo")
    manifest.save(path)
    monkeypatch.setattr(ports, "detect_lan_ip", lambda: LAN)
    monkeypatch.setattr("local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None)
    monkeypatch.setattr(access, "_http_get", lambda url, **kw: access.UrlProbe(url=url, ok=True))

    result = doctor.check_lan_url_stale(workspace, config, registry)
    assert result.status == doctor.STATUS_WARN and field in (result.detail or "")
    assert access.review_access(workspace, config, registry).overall == "warn"
    assert access_workflow._persisted_lan_hosts_differ(workspace, registry, LAN)
    snap = status.instance_status(workspace, config, registry, "demo")
    assert snap.lan_address_stale and BAD not in (snap.lan_url, snap.route_url)
    assert len(access.refresh_network_entries(workspace, config, registry).refreshed) == 1
    saved = InstanceManifest.load(path)
    assert (saved.network.lanUrl, saved.network.routeUrl) == (
        f"http://{LAN}:21000", f"http://{LAN}:8080/demo/",
    )


def test_legacy_manual_benchmark_does_not_pass_doctor(workspace, registry, config, monkeypatch):
    _seed_static(
        workspace, registry, "demo", lan_url="http://198.18.0.1:21000",
        route_host="demo", route_url="http://198.18.0.1:8080/demo/",
    )
    config.lanIpStrategy = "manual"
    config.manualLanIp = "198.18.0.1"
    monkeypatch.setattr("local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None)
    result = doctor.check_lan_url_stale(workspace, config, registry)
    assert result.status == doctor.STATUS_WARN
    assert "基准测试" in result.message
    assert "lan set" in (result.suggestion or "")


def test_refresh_lock_retry_records_non_lock_skip_once(workspace, registry, config, monkeypatch):
    reports = iter((
        access.RefreshReport(lan_ip=LAN, skipped=["noport", "busy"], lock_skipped=["busy"]),
        access.RefreshReport(lan_ip=LAN, skipped=["busy"]),
    ))
    monkeypatch.setattr(access_workflow, "refresh_network_entries", lambda *a, **kw: next(reports))
    monkeypatch.setattr(access_workflow.time, "sleep", lambda _: None)
    result = access_workflow.refresh_with_lock_retry(workspace, config, registry)
    assert result.skipped == ["noport", "busy"]
    assert result.lock_skipped == []


@pytest.mark.parametrize(
    ("saved_route", "expected"),
    [
        (f"http://{LAN}/demo/", f"http://{LAN}/demo/"),
        (f"http://{LAN}/old/", None),
        ("http://198.18.0.1/demo/", None),
        (BAD, None),
    ],
)
def test_rebuild_preserves_only_matching_route_on_implicit_gateway_port(
    config, monkeypatch, saved_route, expected,
):
    from local_webpage_access.models import NetworkConfig

    config.staticGatewayPort = 80
    monkeypatch.setattr(ports, "detect_lan_ip", lambda: None)
    previous = NetworkConfig(
        lanUrl=f"http://{LAN}:21000", routeUrl=saved_route, routeMode="name", routeHost="demo"
    )
    result = ports.build_network_entry(config, 21001, path_alias="demo", previous=previous)
    assert result["lanUrl"] is None
    assert result["routeUrl"] == expected
    assert result["healthUrl"] == "http://127.0.0.1:21001"


def test_refresh_does_not_retry_other_lifecycle_errors(workspace, registry, config, monkeypatch):
    from local_webpage_access.errors import LifecycleError

    _seed_static(workspace, registry, "demo", lan_url=f"http://{LAN}:21000")
    monkeypatch.setattr(access, "resolve_lan_ip", lambda cfg: LAN)

    def reject_save(*args, **kwargs):
        raise LifecycleError("非锁竞争")

    monkeypatch.setattr(InstanceManifest, "save", reject_save)
    result = access_workflow.refresh_with_lock_retry(workspace, config, registry, timeout=0.001)
    assert result.skipped == ["demo"]
    assert result.lock_skipped == []
    assert result.lock_retries == 0


def test_retry_repairs_released_real_lock_without_repeating_tls_sync(
    workspace, registry, config, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from local_webpage_access.lifecycle import instance_lock

    _seed_static(workspace, registry, "busy")
    monkeypatch.setattr(access, "resolve_lan_ip", lambda cfg: LAN)
    tls_syncs = []
    monkeypatch.setattr(
        access, "sync_caddy_tls_bind", lambda ws, cfg, ip: tls_syncs.append(ip) or (False, None),
    )
    locked, release = Event(), Event()

    def hold_lock():
        with instance_lock(workspace, "busy"):
            locked.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as executor:
        holder = executor.submit(hold_lock)
        assert locked.wait(5)

        def unlock(_delay):
            release.set()
            holder.result(timeout=5)

        monkeypatch.setattr(access_workflow.time, "sleep", unlock)
        try:
            report = access_workflow.refresh_with_lock_retry(workspace, config, registry)
        finally:
            release.set()

    assert report.lock_retries == 1
    assert report.skipped == report.lock_skipped == []
    assert [item.instance_id for item in report.refreshed] == ["busy"]
    assert tls_syncs == [LAN]
    assert InstanceManifest.load(workspace.app_manifest_path("busy")).network.lanUrl == f"http://{LAN}:21000"


def test_retry_leaves_pending_instance_when_lan_policy_changes(
    workspace, registry, config, monkeypatch,
):
    from local_webpage_access.lan_policy import write_lan_policy

    workspace.config_path.write_text("lanIpStrategy: auto\nmanualLanIp: null\n", encoding="utf-8")
    calls = []
    first = access.RefreshReport(lan_ip=LAN, skipped=["busy"], lock_skipped=["busy"])

    def refresh(*args, **kwargs):
        calls.append(kwargs)
        return first if len(calls) == 1 else access.RefreshReport(lan_ip=LAN)

    monkeypatch.setattr(access_workflow, "refresh_network_entries", refresh)
    monkeypatch.setattr(
        access_workflow.time, "sleep", lambda _: write_lan_policy(workspace, "192.168.0.22"),
    )
    result = access_workflow.refresh_with_lock_retry(workspace, config, registry)
    assert calls == [{}]
    assert result.lan_reason == "policy_changed"
    assert result.lock_skipped == ["busy"]


def test_manual_benchmark_cannot_return_via_tls_fallback(workspace, config, monkeypatch):
    config.staticGateway = "caddy"
    config.gatewayTls = "internal"
    config.lanIpStrategy = "manual"
    config.manualLanIp = "198.18.0.1"
    monkeypatch.setattr("local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None)
    hosts, _ = StaticGateway(workspace, config)._tls_hosts()
    assert "198.18.0.1" not in hosts


def test_background_fills_missing_links_after_lan_recovers(workspace, registry, config, monkeypatch):
    _seed_static(workspace, registry, "demo", lan_url=None, route_host="demo", route_url=None)
    access_workflow.reset_lan_refresh_throttle_state()
    monkeypatch.setattr(access_workflow, "resolve_lan_ip", lambda cfg: LAN)
    monkeypatch.setattr(access, "resolve_lan_ip", lambda cfg: LAN)
    monkeypatch.setattr(ports, "resolve_lan_ip", lambda cfg: LAN)
    monkeypatch.setattr("local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None)
    assert doctor.check_lan_url_stale(workspace, config, registry).status == doctor.STATUS_SKIP
    try:
        report = access_workflow.maybe_throttled_lan_refresh(workspace, config, registry)
    finally:
        access_workflow.reset_lan_refresh_throttle_state()
    assert report is not None and len(report.refreshed) == 1
    network = InstanceManifest.load(workspace.app_manifest_path("demo")).network
    assert (network.lanUrl, network.routeUrl) == (f"http://{LAN}:21000", f"http://{LAN}:8080/demo/")


# ---- merged from test_status_lan_freshness.py ----

def _seed(
    workspace: Workspace,
    registry: Registry,
    iid: str = "demo",
    *,
    host_port: int = 21000,
    lan_url: str,
    route_host: str | None = None,
    route_url: str | None = None,
):
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        Kind,
        NetworkConfig,
        ResourceProfile,
        Runtime,
        ServingMode,
        StaticConfig,
        Status,
    )

    workspace.ensure_app_dirs(iid)
    route_mode = "name" if route_host else "port"
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(
            root="public",
            hostPort=host_port,
            routeMode=route_mode,
            routeHost=route_host,
            enabled=True,
        ),
        network=NetworkConfig(
            hostPort=host_port,
            routeMode=route_mode,
            routeHost=route_host,
            routeUrl=route_url,
            lanUrl=lan_url,
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    registry.allocate_port(iid, host_port)
    return manifest


@pytest.fixture()
def ws_reg(tmp_path: Path):
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    yield ws, reg
    reg.close()


def test_status_synthesizes_live_lan_url_when_persisted_stale(ws_reg, monkeypatch) -> None:
    """旧落盘 IP + mock 新 IP → DTO lanUrl 已是新地址。"""
    # 本用例模拟原生 LAN，避免宿主 WSL 快照覆盖 mock IP。
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None
    )
    ws, reg = ws_reg
    _seed(ws, reg, lan_url="http://10.0.0.99:21000")
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    cfg = Config(lanIpStrategy="auto", portPool=PortPool(start=21000, end=21050))
    snap = instance_status(ws, cfg, reg, "demo")
    data = snap.to_dict()
    assert data["lanUrl"] == "http://192.168.1.50:21000"
    assert data["currentLanIp"] == "192.168.1.50"
    assert data["persistedLanIp"] == "10.0.0.99"
    assert data["lanAddressStale"] is True
    assert data["lanUrlSource"] in ("live", "auto")


def test_status_synthesizes_route_url_host_on_drift(ws_reg, monkeypatch) -> None:
    # 本用例模拟原生 LAN，避免宿主 WSL 快照覆盖 mock IP。
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None
    )
    ws, reg = ws_reg
    _seed(
        ws,
        reg,
        lan_url="http://10.0.0.99:21000",
        route_host="demo",
        route_url="http://10.0.0.99:8080/demo/",
    )
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    cfg = Config(
        lanIpStrategy="auto",
        staticGatewayPort=8080,
        portPool=PortPool(start=21000, end=21050),
    )
    snap = instance_status(ws, cfg, reg, "demo")
    assert snap.route_url == "http://192.168.1.50:8080/demo/"
    assert snap.route_host == "demo"


def test_manual_strategy_uses_manual_ip(ws_reg, monkeypatch) -> None:
    """manual：用配置 IP 合成；不盲信落盘，也不用 detect。"""
    # 本用例模拟原生 LAN，避免宿主 WSL 快照覆盖手动 IP。
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None
    )
    ws, reg = ws_reg
    _seed(ws, reg, lan_url="http://10.0.0.99:21000")
    monkeypatch.setattr(
        "local_webpage_access.ports.detect_lan_ip",
        lambda: (_ for _ in ()).throw(AssertionError("detect 不应被调用")),
    )
    cfg = Config(
        lanIpStrategy="manual",
        manualLanIp="192.168.9.9",
        portPool=PortPool(start=21000, end=21050),
    )
    snap = instance_status(ws, cfg, reg, "demo")
    data = snap.to_dict()
    assert data["lanUrl"] == "http://192.168.9.9:21000"
    assert data["currentLanIp"] == "192.168.9.9"
    assert data["lanUrlSource"] == "manual"
    assert data["lanAddressStale"] is True


def test_status_wsl_nat_does_not_advertise_guest_ip_as_lan(ws_reg, monkeypatch) -> None:
    """BUG-923：DTO 保留 guest lanUrl，但标明仅宿主可达且无局域网入口。"""
    from tests.scripts.test_wsl_network import _yi14_snapshot

    ws, reg = ws_reg
    _seed(ws, reg, lan_url="http://172.22.148.94:21000", route_host="hello-lwa")
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "172.22.148.94")
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: _yi14_snapshot(),
    )
    cfg = Config(
        lanIpStrategy="auto",
        staticGatewayPort=8080,
        portPool=PortPool(start=21000, end=21050),
    )
    data = instance_status(ws, cfg, reg, "demo").to_dict()
    assert data["lanUrl"] == "http://172.22.148.94:21000"
    assert data["lanReachability"] == "windows-host"
    assert data["lanExposure"] == "entry-missing"
    assert data["hostLanIp"] == "10.180.105.74"
    assert data["hostLanUrl"] is None
    assert data["wslNetworkMode"] == "nat"
    assert data["lanAddressStale"] is False


def test_status_wsl_nat_manual_ip_does_not_replace_guest_lan_url(
    ws_reg, monkeypatch
) -> None:
    """草案 §3.3：不能把 resolve_lan_ip / manualLanIp 直接换成 Windows IP。"""
    from tests.scripts.test_wsl_network import _yi14_snapshot

    ws, reg = ws_reg
    _seed(ws, reg, lan_url="http://172.22.148.94:21000", route_host="hello-lwa")
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: _yi14_snapshot(),
    )
    cfg = Config(
        lanIpStrategy="manual",
        manualLanIp="10.180.105.74",
        staticGatewayPort=8080,
        portPool=PortPool(start=21000, end=21050),
    )
    data = instance_status(ws, cfg, reg, "demo").to_dict()
    assert data["lanUrl"] == "http://172.22.148.94:21000"
    assert data["lanReachability"] == "windows-host"
    assert data["hostLanIp"] == "10.180.105.74"


def test_status_consumes_persisted_lan_observation(ws_reg, monkeypatch) -> None:
    from local_webpage_access.access import record_lan_observation
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.wsl_network import EXPOSURE_EXTERNALLY_VERIFIED
    from tests.scripts.test_wsl_network import YI14_NETIP, YI14_NETROUTE, YI14_WSL_VERSION
    from local_webpage_access.wsl_network import InteropOutputs, collect_wsl_network_snapshot

    ws, reg = ws_reg
    _seed(
        ws,
        reg,
        lan_url="http://172.22.148.94:21000",
        route_host="hello-lwa",
        route_url="http://172.22.148.94:8080/hello-lwa/",
    )
    outputs = InteropOutputs(
        wsl_version_text=YI14_WSL_VERSION,
        wslinfo_text="nat\n",
        netip_text=YI14_NETIP,
        netroute_text=YI14_NETROUTE,
        portproxy_text="0.0.0.0            8080       127.0.0.1         8080\n",
    )
    snap = collect_wsl_network_snapshot(
        platform="wsl", guest_ip="172.22.148.94", outputs=outputs, use_cache=False
    )
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: snap,
    )
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "172.22.148.94")
    cfg = Config(
        lanIpStrategy="auto",
        staticGatewayPort=8080,
        portPool=PortPool(start=21000, end=21050),
    )
    record_lan_observation(
        ws,
        cfg,
        "demo",
        vantage="lan-client",
        protocol="http",
        evidence="content-match",
        status_code=200,
        url="http://10.180.105.74:8080/hello-lwa/",
    )
    saved = InstanceManifest.load(ws.app_manifest_path("demo"))
    assert saved.network.externalLanObservation["vantage"] == "lan-client"
    data = instance_status(ws, cfg, reg, "demo").to_dict()
    assert data["lanExposure"] == EXPOSURE_EXTERNALLY_VERIFIED
    assert data["lanObservation"]["protocol"] == "http"
    assert data["lanObservationStale"] is False


def test_status_invalidates_observation_after_network_change(ws_reg, monkeypatch) -> None:
    from local_webpage_access.access import record_lan_observation
    from local_webpage_access.wsl_network import EXPOSURE_CANDIDATE_UNVERIFIED
    from tests.scripts.test_wsl_network import YI14_NETIP, YI14_NETROUTE, YI14_WSL_VERSION
    from local_webpage_access.wsl_network import InteropOutputs, collect_wsl_network_snapshot

    ws, reg = ws_reg
    _seed(
        ws,
        reg,
        lan_url="http://172.22.148.94:21000",
        route_host="hello-lwa",
        route_url="http://172.22.148.94:8080/hello-lwa/",
    )
    outputs = InteropOutputs(
        wsl_version_text=YI14_WSL_VERSION,
        wslinfo_text="nat\n",
        netip_text=YI14_NETIP,
        netroute_text=YI14_NETROUTE,
        portproxy_text="0.0.0.0            8080       127.0.0.1         8080\n",
    )
    snap = collect_wsl_network_snapshot(
        platform="wsl", guest_ip="172.22.148.94", outputs=outputs, use_cache=False
    )
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: snap,
    )
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "172.22.148.94")
    cfg = Config(
        lanIpStrategy="auto",
        staticGatewayPort=8080,
        portPool=PortPool(start=21000, end=21050),
    )
    record_lan_observation(
        ws,
        cfg,
        "demo",
        vantage="lan-client",
        protocol="http",
        evidence="page",
        status_code=200,
        url="http://10.180.105.74:8080/hello-lwa/",
    )
    changed = collect_wsl_network_snapshot(
        platform="wsl", guest_ip="172.22.148.100", outputs=outputs, use_cache=False
    )
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: changed,
    )
    data = instance_status(ws, cfg, reg, "demo").to_dict()
    assert data["lanExposure"] == EXPOSURE_CANDIDATE_UNVERIFIED
    assert data["lanObservationStale"] is True
    assert data["lanObservation"]["vantage"] == "lan-client"


def test_record_lan_observation_does_not_clobber_concurrent_build_env(
    ws_reg, monkeypatch
) -> None:
    """记录观测必须持实例锁再读改写，不能把并发 configure 的 buildEnv 覆盖掉。"""
    from local_webpage_access.access import record_lan_observation
    from local_webpage_access.instance_settings import update_instance_settings
    from local_webpage_access.models import InstanceManifest
    from tests.scripts.test_wsl_network import YI14_NETIP, YI14_NETROUTE, YI14_WSL_VERSION
    from local_webpage_access.wsl_network import InteropOutputs, collect_wsl_network_snapshot

    ws, reg = ws_reg
    _seed(
        ws,
        reg,
        lan_url="http://172.22.148.94:21000",
        route_host="hello-lwa",
        route_url="http://172.22.148.94:8080/hello-lwa/",
    )
    outputs = InteropOutputs(
        wsl_version_text=YI14_WSL_VERSION,
        wslinfo_text="nat\n",
        netip_text=YI14_NETIP,
        netroute_text=YI14_NETROUTE,
        portproxy_text="0.0.0.0            8080       127.0.0.1         8080\n",
    )
    snap = collect_wsl_network_snapshot(
        platform="wsl", guest_ip="172.22.148.94", outputs=outputs, use_cache=False
    )
    started = threading.Event()
    proceed = threading.Event()

    def _slow_collect(**_k):
        started.set()
        assert proceed.wait(timeout=5)
        return snap

    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        _slow_collect,
    )
    cfg = Config(
        lanIpStrategy="auto",
        staticGatewayPort=8080,
        portPool=PortPool(start=21000, end=21050),
    )
    errors: list[BaseException] = []

    def _record() -> None:
        try:
            record_lan_observation(
                ws,
                cfg,
                "demo",
                vantage="lan-client",
                protocol="http",
                evidence="content-match",
                status_code=200,
                url="http://10.180.105.74:8080/hello-lwa/",
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=_record)
    thread.start()
    assert started.wait(timeout=5)
    update_instance_settings(ws, reg, "demo", {"buildEnv": {"VITE_BASE": "/hello-lwa/"}})
    proceed.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []
    saved = InstanceManifest.load(ws.app_manifest_path("demo"))
    assert saved.buildEnv == {"VITE_BASE": "/hello-lwa/"}
    assert saved.network.externalLanObservation is not None
    assert saved.network.externalLanObservation["vantage"] == "lan-client"


def test_status_hides_old_benchmark_urls_without_a_current_ip(ws_reg, monkeypatch):
    ws, reg = ws_reg
    _seed(
        ws,
        reg,
        lan_url="http://198.18.0.1:21000",
        route_host="demo",
        route_url="http://198.18.0.1:8080/demo/",
    )
    monkeypatch.setattr("local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None)
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: None)
    snap = instance_status(ws, Config(), reg, "demo")
    assert snap.lan_url is None
    assert snap.route_url is None
    assert snap.lan_address_stale is True


# ---- merged from test_conftest_leak_net.py ----

def test_pytest_ws_mark_matches_common_temp_layouts() -> None:
    assert cf._PYTEST_WS_MARK.search("/tmp/pytest-of-user/pytest-12/test0/ws")
    assert cf._PYTEST_WS_MARK.search(r"C:\Users\x\AppData\Local\Temp\pytest-of-x\pytest-3\ws")
    assert cf._PYTEST_WS_MARK.search("/tmp/pytest-0/test_init_preserves0/ws")
    assert cf._PYTEST_WS_MARK.search("/var/folders/xx/pytest-of-me/pytest-1/ws") is not None


def test_pytest_ws_mark_rejects_production_workspace() -> None:
    assert cf._PYTEST_WS_MARK.search("/home/user/lwa-runtime") is None
    assert cf._PYTEST_WS_MARK.search("/opt/local-webpage-access") is None
    assert cf._PYTEST_WS_MARK.search("/tmp/my-app-workspace") is None


def test_lwa_service_ws_extracts_workspace_path() -> None:
    cmd = (
        "12345 /usr/bin/python -m local_webpage_access.manager_service "
        "--workspace /tmp/pytest-of-u/pytest-1/test0/ws"
    )
    m = cf._LWA_SERVICE_WS.search(cmd)
    assert m is not None
    assert m.group(1).endswith("/ws")


def test_list_helpers_accept_empty_process_table(monkeypatch) -> None:
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: "")
    assert cf._list_http_server_pids_on_test_ports() == set()
    assert cf._list_lwa_service_pids_on_pytest_workspaces() == set()


def test_list_http_server_covers_agent_acceptance_pool(monkeypatch) -> None:
    """Agent 验收端口池 23000–23050 的 http.server 必须被泄漏网看见。"""
    out = (
        "111\t/usr/bin/python -m http.server 23001 --directory "
        "/tmp/pytest-of-u/pytest-1/test_acc/ws/apps/acc-site/current\n"
    )
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    assert cf._list_http_server_pids_on_test_ports() == {111}


def test_http_cleanup_excludes_other_workers_and_sessions(monkeypatch, tmp_path) -> None:
    root = tmp_path / "pytest-of-u" / "pytest-1"
    own = root / "popen-gw1"
    dirs = [
        own / "demo space",
        root / "popen-gw10" / "demo",
        root.parent / "pytest-2" / "popen-gw1" / "demo",
        own / ".." / "popen-gw0" / "demo",
    ]
    out = "".join(
        f'{pid}\tpython -m http.server 21001 --directory "{directory}" --bind 127.0.0.1\n'
        for pid, directory in enumerate(dirs, 111)
    )
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    assert cf._list_http_server_pids_on_test_ports() == {111, 112, 113, 114}
    assert cf._list_http_server_pids_on_test_ports(only_under=own) == {111}


def test_list_http_server_covers_pytest_workspace_default_pool(monkeypatch) -> None:
    """operations 测试默认端口池 18000 落在 pytest 临时工作区时也要回收。"""
    out = (
        "222\t/usr/bin/python -m http.server 18001 --directory "
        "/tmp/pytest-of-u/pytest-1/test_ops0/ws/apps/site-y/current\n"
    )
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    assert cf._list_http_server_pids_on_test_ports() == {222}


def test_list_http_server_ignores_production_default_pool(monkeypatch) -> None:
    """正式工作区 18000 段 http.server 不得被测试泄漏网误杀。"""
    out = (
        "333\t/usr/bin/python -m http.server 18001 --directory "
        "/opt/local-webpage-access/apps/prod/current\n"
    )
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    assert cf._list_http_server_pids_on_test_ports() == set()


def test_list_lwa_services_only_pytest_workspaces(monkeypatch) -> None:
    out = (
        "111\tpython -m local_webpage_access.manager_service "
        "--workspace /home/user/prod-ws\n"
        "222\tpython -m local_webpage_access.manager_service "
        "--workspace /tmp/pytest-of-u/pytest-9/test_x/ws\n"
        "333\tpython -m local_webpage_access.daemon "
        "--workspace /tmp/pytest-of-u/pytest-9/test_y/ws\n"
    )
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    assert cf._list_lwa_service_pids_on_pytest_workspaces() == {222, 333}


# ---- CHK-178/P2：会话级过滤避免清理并发 pytest 会话 -----------------------


def _session_procs_output():
    """模拟两个并发 pytest 会话各自的 manager/daemon 命令行。"""
    return (
        "111\tpython -m local_webpage_access.manager_service "
        "--workspace /tmp/pytest-of-u/pytest-9/test_x/ws\n"
        "222\tpython -m local_webpage_access.daemon "
        "--workspace /tmp/pytest-of-u/pytest-9/test_y/ws\n"
        "333\tpython -m local_webpage_access.manager_service "
        "--workspace /tmp/pytest-of-u/pytest-10/test_z/ws\n"
    )


def test_only_under_returns_own_session_pids(monkeypatch) -> None:
    """only_under=本会话根时只返回本会话拉起的进程，不碰并发会话。"""
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: _session_procs_output())
    own_root = "/tmp/pytest-of-u/pytest-9"
    assert cf._list_lwa_service_pids_on_pytest_workspaces(only_under=own_root) == {111, 222}


def test_only_under_excludes_concurrent_session(monkeypatch) -> None:
    """另一并发会话（pytest-10）的进程绝不被本会话（pytest-9）纳入清理。"""
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: _session_procs_output())
    own_root = "/tmp/pytest-of-u/pytest-9"
    pids = cf._list_lwa_service_pids_on_pytest_workspaces(only_under=own_root)
    assert 333 not in pids


def test_only_under_with_orphans_picks_dead_workspace(monkeypatch, tmp_path) -> None:
    """include_orphans 纳入工作区目录已不存在的真孤儿（跨 session 残留）。

    其工作区此刻必然不存在，绝不会误伤仍活着的并发会话。
    """
    # 另一「活跃会话」：workspace 不在本会话根子树，但目录确实存在
    other_alive_ws = tmp_path / "concurrent-session-ws"
    other_alive_ws.mkdir()
    own_root = str(tmp_path / "my-session")

    out = (
        f"111\tpython -m local_webpage_access.manager_service "
        f"--workspace {other_alive_ws}\n"
        "222\tpython -m local_webpage_access.daemon "
        "--workspace /tmp/pytest-of-u/pytest-8/gone-ws\n"
    )
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    # 不带 orphan：other_alive_ws 不在子树且存在 → 跳过；gone-ws 不在子树
    # 且默认不查孤儿 → 跳过
    pids_no_orphan = cf._list_lwa_service_pids_on_pytest_workspaces(only_under=own_root)
    assert pids_no_orphan == set()
    # 带 orphan：other_alive_ws 存在 → 仍跳过；gone-ws 目录不存在 → 纳入
    pids_with_orphan = cf._list_lwa_service_pids_on_pytest_workspaces(
        only_under=own_root, include_orphans=True
    )
    assert pids_with_orphan == {222}


def test_only_under_with_orphans_ignores_missing_production_workspace(
    monkeypatch, tmp_path
) -> None:
    """孤儿清理只接管 pytest 路径，不得终止目录已删除的正式服务。"""
    own_root = str(tmp_path / "my-session")
    out = (
        "111\tpython -m local_webpage_access.manager_service "
        "--workspace /opt/local-webpage-access/deleted-workspace\n"
        "222\tpython -m local_webpage_access.daemon "
        "--workspace /tmp/my-app-deleted-workspace\n"
    )
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)

    assert (
        cf._list_lwa_service_pids_on_pytest_workspaces(only_under=own_root, include_orphans=True)
        == set()
    )


def test_only_under_prefix_does_not_cross_directory_boundary(monkeypatch, tmp_path) -> None:
    """前缀匹配不得越界：pytest-9* 不应被 pytest-9 的根吃掉（目录分隔）。"""
    sibling = tmp_path / "session-A-extra"
    sibling.mkdir()
    out = f"111\tpython -m local_webpage_access.manager_service --workspace {sibling}\n"
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    own_root = str(tmp_path / "session-A")
    # own_root 不存在；sibling = tmp_path/session-A-extra，不以 own_root + sep 开头
    assert cf._list_lwa_service_pids_on_pytest_workspaces(only_under=own_root) == set()


# ---- DEV-166：跨会话残留（被中断的旧 pytest 会话）的陈旧 http.server 清理 ------------


def test_parse_etime_handles_all_ps_formats() -> None:
    assert cf._parse_etime("00:05") == 5
    assert cf._parse_etime("07:37") == 7 * 60 + 37
    assert cf._parse_etime("01:02:03") == 3723
    assert cf._parse_etime("1-04:30:11") == 86400 + 4 * 3600 + 30 * 60 + 11
    assert cf._parse_etime("garbage") is None
    assert cf._parse_etime("") is None


def test_stale_http_server_only_returns_old_test_processes(monkeypatch) -> None:
    """陈旧 = 属于 pytest 工作区且存活超过阈值；年轻的（可能是并发会话）不动。"""
    out = (
        "111\t/usr/bin/python -m http.server 21001 --directory "
        "/tmp/pytest-of-u/pytest-1/t_old/ws/apps/a/public\n"
        "222\t/usr/bin/python -m http.server 21002 --directory "
        "/tmp/pytest-of-u/pytest-1/t_new/ws/apps/b/public\n"
        "333\t/usr/bin/python -m http.server 18001 --directory /opt/lwa/apps/prod/current\n"
    )
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    ages = {111: 2 * 86400, 222: 30, 333: 9 * 86400}
    monkeypatch.setattr(cf, "_process_age_seconds", lambda pid: ages.get(pid))
    assert cf._list_stale_http_server_pids(max_age_seconds=3600) == {111}


def test_stale_http_server_skips_unknown_age(monkeypatch) -> None:
    """取不到进程年龄（如 Windows / ps 失败）时保守不杀。"""
    out = (
        "111\t/usr/bin/python -m http.server 21001 --directory "
        "/tmp/pytest-of-u/pytest-1/t_old/ws/apps/a/public\n"
    )
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    monkeypatch.setattr(cf, "_process_age_seconds", lambda pid: None)
    assert cf._list_stale_http_server_pids(max_age_seconds=3600) == set()


@pytest.mark.parametrize("port", [21001, 22001, 23001])
def test_http_cleanup_preserves_unrelated_servers_on_test_ports(monkeypatch, port) -> None:
    """端口和存活时间都不能证明普通 HTTP 服务属于 pytest。"""
    out = f"111\t/usr/bin/python -m http.server {port} --directory /srv/my-site\n"
    monkeypatch.setattr(cf, "_pgrep_lf", lambda pattern: out)
    monkeypatch.setattr(cf, "_process_age_seconds", lambda pid: 9 * 86400)
    assert cf._list_stale_http_server_pids() == set()
    assert cf._list_http_server_pids_on_test_ports() == set()


# ---- DEV-166：xdist 分组 -----------------------------------------------------------


def test_xdist_group_puts_port_bound_files_together() -> None:
    assert cf._xdist_group_for("test_hosting") == cf._xdist_group_for("test_agent_api")
    assert cf._xdist_group_for("test_hosting") == "real-ports"


def test_xdist_group_isolates_other_files_per_module() -> None:
    assert cf._xdist_group_for("test_scanner") == "test_scanner"
    assert cf._xdist_group_for("test_models") == "test_models"
