"""W06：LAN 网卡前缀证据、CIDR 校验、Tailscale 路径证据与漂移撤销测试。"""

from __future__ import annotations

import json
import subprocess

import pytest

from local_webpage_access import lan_network
from local_webpage_access.config import Config, PortPool
from local_webpage_access.ports import PortAllocator
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_policy import (
    ManagementPolicy,
    normalize_lan_networks,
    validate_lan_cidr,
)
from local_webpage_access.visibility_sources import (
    evaluate_private_source,
    evidence_fingerprint,
    lan_candidate_evidence,
    lan_source_decision,
    reconcile_private_routes,
    root_path_restricted_port,
    source_interfaces_for_networks,
    tailscale_path_evidence,
    tailscale_source_decision,
)


@pytest.fixture(autouse=True)
def clear_lan_cache():
    lan_network._discover.cache_clear()
    yield
    lan_network._discover.cache_clear()


def _fake_linux(monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, json.dumps(rows)),
    )


def _iface(
    name: str,
    address: str,
    *,
    prefix: int | None = None,
    kind: str = "",
    flags: list[str] | None = None,
    master: str | None = None,
) -> dict:
    info = {"family": "inet", "scope": "global", "local": address}
    if prefix is not None:
        info["prefixlen"] = prefix
    row = {
        "ifname": name,
        "link_type": "ether",
        "flags": flags or ["UP", "BROADCAST", "LOWER_UP"],
        "operstate": "UP",
        "linkinfo": {"info_kind": kind},
        "addr_info": [info],
    }
    if master:
        row["master"] = master
    return row


def test_linux_candidates_include_trusted_prefix_and_exclude_virtual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_linux(
        monkeypatch,
        [
            _iface("eth0", "192.168.1.10", prefix=24),
            _iface("eth1", "192.168.2.20"),  # 缺掩码：不猜 /24
            _iface("docker0", "172.17.0.1", prefix=16),
            _iface("mihomo", "10.8.0.1", prefix=24, kind="tun"),
            _iface("eth2", "192.168.1.30", prefix=24, master="br0"),
        ],
    )
    candidates = lan_network.lan_candidates()
    assert candidates is not None
    by_name = {c.interface: c for c in candidates}
    assert "docker0" not in by_name and "mihomo" not in by_name
    assert "eth2" not in by_name
    eth0 = by_name["eth0"]
    assert (eth0.prefixlen, eth0.network, eth0.trusted, eth0.source) == (
        24,
        "192.168.1.0/24",
        True,
        "linux.ip-addr-json",
    )
    eth1 = by_name["eth1"]
    assert eth1.prefixlen is None
    assert eth1.network is None
    assert eth1.trusted is False
    assert eth1.unavailable_reason == "接口地址缺少掩码"
    evidence = lan_candidate_evidence(candidates)
    assert any(item["trusted"] for item in evidence)
    assert any(not item["trusted"] and item["network"] is None for item in evidence)


def test_macos_candidate_parses_netmask_without_guessing(monkeypatch: pytest.MonkeyPatch) -> None:
    hardware = "Hardware Port: Ethernet\nDevice: en5\n"
    interfaces = (
        "en5: flags=1<UP,BROADCAST>\n"
        "\tinet 192.168.1.50 netmask 0xffffff00\n\tstatus: active\n"
        "en6: flags=1<UP,BROADCAST>\n"
        "\tinet 10.0.0.20\n\tstatus: active\n"
    )
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(
        lan_network,
        "_run",
        lambda command, **kw: hardware if "networksetup" in command[0] else interfaces,
    )
    # en6 不在 hardware ports? en6 会被跳过（仅保留已识别物理接口）
    candidates = lan_network.lan_candidates()
    assert candidates and candidates[0].interface == "en5"
    assert candidates[0].prefixlen == 24
    assert candidates[0].network == "192.168.1.0/24"
    assert candidates[0].trusted is True
    assert candidates[0].source == "darwin.ifconfig"


def test_lan_cidr_validation_normalization_and_multi_network() -> None:
    assert validate_lan_cidr("192.168.1.0/24") == "192.168.1.0/24"
    with pytest.raises(ValueError, match="主机位越界.*192.168.1.0/24"):
        validate_lan_cidr("192.168.1.7/24")
    assert normalize_lan_networks(["192.168.1.0/24", "10.0.0.5/32"]) == [
        "192.168.1.0/24",
        "10.0.0.5/32",
    ]
    assert ManagementPolicy(
        scope="lan", networks=["192.168.1.0/24", "10.0.0.5/32"]
    ).networks == ["192.168.1.0/24", "10.0.0.5/32"]
    for bad in ("0.0.0.0/0", "8.8.8.0/24", "192.168.1.0/8", "10.0.0.0/7", "fd00::/8", "not-a-cidr", "192.168.1.1"):
        with pytest.raises(ValueError):
            validate_lan_cidr(bad)
    with pytest.raises(ValueError):
        normalize_lan_networks(["192.168.1.0/24", "192.168.1.1/24"])


def test_lan_source_permission_separate_from_interface_evidence() -> None:
    allowed = lan_source_decision(["192.168.1.0/24"], "192.168.1.50")
    assert allowed.allowed is True
    denied = lan_source_decision(["192.168.1.0/24"], "192.168.2.50")
    assert denied.allowed is False and denied.code == "source_denied"
    ipv6 = lan_source_decision(["192.168.1.0/24"], "fe80::1")
    assert ipv6.allowed is False and ipv6.code == "lan_ipv6_denied"
    missing = lan_source_decision([], "192.168.1.50")
    assert missing.allowed is False and missing.code == "lan_network_missing"
    wrong_source = evaluate_private_source("public", client_ip="192.168.1.50")
    assert wrong_source.allowed is False and wrong_source.code == "scope_denied"

    good_candidate = {
        "interface": "eth0",
        "address": "192.168.1.10",
        "prefixlen": 24,
        "network": "192.168.1.0/24",
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }
    bad_candidate = {
        "interface": "eth0",
        "address": "192.168.1.10",
        "prefixlen": None,
        "network": None,
        "source": "test",
        "trusted": False,
        "unavailableReason": "接口地址缺少掩码",
    }
    ok = lan_source_decision(
        ["192.168.1.0/24"],
        "192.168.1.50",
        candidates=[good_candidate],
        require_interface_evidence=True,
    )
    assert ok.allowed is True and ok.evidence_source == "interface+request"
    # 缺掩码不能证明授权网段在本机：拒绝，不猜 /24
    bad = lan_source_decision(
        ["192.168.1.0/24"],
        "192.168.1.50",
        candidates=[bad_candidate],
        require_interface_evidence=True,
    )
    assert bad.allowed is False and bad.code == "lan_interface_unverified"
    info = source_interfaces_for_networks(["192.168.1.0/24"], [bad_candidate])
    assert info["hasTrustedPath"] is False
    assert info["unavailableReasons"]


def test_tailscale_path_evidence_positive_and_failure_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    online = {"available": True, "state": "Running", "ipv4": "100.64.0.8", "reason": "", "interfaceVerified": True}
    ok = tailscale_path_evidence(online, platform="darwin")
    assert ok.allowed is True and "tailscale.status+darwin" in ok.evidence_source
    assert ok.conditions
    assert tailscale_source_decision(
        "100.64.1.2", snapshot=online, platform="linux"
    ).allowed is True
    assert tailscale_source_decision(
        "192.168.1.2", snapshot=online, platform="linux"
    ).code == "source_denied"
    # 离线、未知、超时都拒绝
    offline = tailscale_source_decision(
        "100.64.1.2", snapshot={"available": False, "state": "Stopped", "reason": "not_connected"}, platform="linux"
    )
    assert offline.allowed is False and offline.code == "tailscale_offline"
    uncertain = tailscale_path_evidence(
        {"available": True, "state": "Running", "reason": "timeout", "ipv4": "100.64.0.8"},
        platform="linux",
    )
    assert uncertain.allowed is False and uncertain.code == "tailscale_evidence_invalid"
    # 未验证平台/路径拒绝
    assert tailscale_path_evidence(online, platform="linux", wsl=True).code == "tailscale_path_unverified"
    assert tailscale_path_evidence(online, platform="linux", user_space=True).code == "tailscale_path_unverified"
    assert tailscale_path_evidence(online, platform="win32").code == "tailscale_path_unverified"
    monkeypatch.setattr(
        "local_webpage_access.tailscale_network.cached_tls_snapshot", lambda: None
    )
    assert tailscale_path_evidence(None, platform="darwin").code == "tailscale_evidence_missing"


def test_drift_reconciliation_revokes_only_affected_scope() -> None:
    online = {"available": True, "state": "Running", "ipv4": "100.64.0.8", "reason": "", "interfaceVerified": True}
    lan_ok = [
        {
            "interface": "eth0",
            "address": "192.168.1.10",
            "prefixlen": 24,
            "network": "192.168.1.0/24",
            "trusted": True,
            "unavailableReason": None,
        }
    ]
    fp1 = evidence_fingerprint(
        lan_candidates=lan_ok, tailscale_snapshot=online, platform="linux", runtime_path="systemd"
    )
    fp2 = evidence_fingerprint(
        lan_candidates=lan_ok,
        tailscale_snapshot={"available": False, "state": "Stopped", "reason": "not_connected"},
        platform="linux",
        runtime_path="systemd",
    )
    assert fp1 != fp2
    result = reconcile_private_routes(
        ["lan", "tailscale"],
        networks=["192.168.1.0/24"],
        previous_fingerprint=fp1,
        lan_candidates=lan_ok,
        tailscale_snapshot={"available": False, "state": "Stopped", "reason": "not_connected"},
        platform="linux",
        runtime_path="systemd",
    )
    assert result["changed"] is True
    assert result["activeScopes"] == ["lan"]
    assert result["revokedScopes"] == ["tailscale"]
    assert result["invalidReasons"]["tailscale"] == "tailscale_offline"
    assert result["localRecoveryRetained"] is True
    # LAN 接口漂移到未授权网段：仅撤销 LAN，Tailscale 保持有效
    moved = [
        {
            "interface": "eth0",
            "address": "192.168.9.10",
            "prefixlen": 24,
            "network": "192.168.9.0/24",
            "trusted": True,
            "unavailableReason": None,
        }
    ]
    result2 = reconcile_private_routes(
        ["lan", "tailscale"],
        networks=["192.168.1.0/24"],
        previous_fingerprint=fp1,
        lan_candidates=moved,
        tailscale_snapshot=online,
        platform="linux",
    )
    assert result2["activeScopes"] == ["tailscale"]
    assert result2["revokedScopes"] == ["lan"]
    assert result2["invalidReasons"]["lan"] == "lan_interface_unverified"


def test_root_path_port_uses_restricted_pool_not_forbidden_ports(tmp_path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    reg = Registry(root / "registry.db")
    reg.open()
    try:
        config = Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21010))
        from tests.scripts._helpers import make_static_manifest

        reg.upsert_from_manifest(make_static_manifest("root-app"))
        allocator = PortAllocator(config, reg)
        port = root_path_restricted_port(
            allocator,
            "root-app",
            forbidden_ports=[config.managerPort, config.managerTlsPort],
        )
        assert 21000 <= port <= 21010
        assert port not in {config.managerPort, config.managerTlsPort}
    finally:
        reg.close()