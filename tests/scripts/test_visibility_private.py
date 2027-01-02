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

# ---- merged imports ----
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from local_webpage_access.config import load_config
from local_webpage_access.config import new_workspace_config_text
from local_webpage_access.paths import Workspace
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.static_gateway import caddy_spawn_env
from local_webpage_access.visibility_apply import GatewayIsolationError
from local_webpage_access.visibility_apply import apply_route_plan
from local_webpage_access.visibility_apply import assert_workspace_gateway_owned
from local_webpage_access.visibility_policy import default_workspace_visibility
from local_webpage_access.visibility_routes import compile_route_plan
from local_webpage_access.visibility_routes import render_plan_config
import local_webpage_access.visibility_apply as apply_mod
import sqlite3
from typing import Any
from local_webpage_access import visibility_apply as apply_mod__visibility_round6_bugfixes
from local_webpage_access import visibility_service as service_mod
from local_webpage_access.errors import LifecycleError
from local_webpage_access.models import DesiredState
from local_webpage_access.models import InstanceManifest
from local_webpage_access.models import Kind
from local_webpage_access.models import ResourceProfile
from local_webpage_access.models import Runtime
from local_webpage_access.models import ServingMode
from local_webpage_access.models import StaticConfig
from local_webpage_access.models import Status
from local_webpage_access.visibility_apply import _runtime_listener_present
from local_webpage_access.visibility_apply import runtime_config_matches
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
from local_webpage_access.visibility_policy import VisibilityBlockedError
from local_webpage_access.visibility_policy import WorkspaceVisibilityPolicy
from local_webpage_access.visibility_publish import _outlet_dependency_list
from local_webpage_access.visibility_publish import apply_outlet_change
from local_webpage_access.visibility_publish import apply_publish
from local_webpage_access.visibility_publish import preflight_public_checks
from local_webpage_access.visibility_publish import preview_outlet_change
from local_webpage_access.visibility_publish import preview_publish
from local_webpage_access.visibility_publish import preview_revoke_public
from local_webpage_access.visibility_publish import revoke_public_instance
from local_webpage_access.visibility_routes import RouteConflictError
from local_webpage_access.visibility_routes import RoutePlan
from local_webpage_access.visibility_routes import compile_workspace_routes_from_state
from local_webpage_access.visibility_status import _recommended_urls
from local_webpage_access.visibility_store import ensure_instance_identity
from local_webpage_access.visibility_store import get_instance_state
from local_webpage_access.visibility_store import list_grants
from local_webpage_access.visibility_store import list_operations
from tests.scripts._caddy import caddy_binary, requires_caddy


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
        "100.64.1.2", snapshot=online, platform="linux", distro_id="ubuntu", distro_version="24.04"
    ).allowed is True
    assert tailscale_source_decision(
        "192.168.1.2", snapshot=online, platform="linux", distro_id="ubuntu", distro_version="24.04"
    ).code == "source_denied"
    # 其他 Linux 发行版未实测，必须拒绝
    assert tailscale_source_decision(
        "100.64.1.2", snapshot=online, platform="linux", distro_id="debian", distro_version="12"
    ).allowed is False
    # 离线、未知、超时都拒绝
    offline = tailscale_source_decision(
        "100.64.1.2", snapshot={"available": False, "state": "Stopped", "reason": "not_connected"}, platform="linux",
        distro_id="ubuntu", distro_version="24.04",
    )
    assert offline.allowed is False and offline.code == "tailscale_offline"
    uncertain = tailscale_path_evidence(
        {"available": True, "state": "Running", "reason": "timeout", "ipv4": "100.64.0.8"},
        platform="linux", distro_id="ubuntu", distro_version="24.04",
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
        distro_id="ubuntu",
        distro_version="24.04",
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
        distro_id="ubuntu",
        distro_version="24.04",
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


# ---- merged from test_visibility_proxy_isolation.py ----

def _entry(entry_id: str, **overrides) -> dict:
    base = dict(
        entry_id=entry_id,
        workspace_id="ws-x12",
        scope="private",
        access_mode="tailscale",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=18080,
        protocol="http",
        upstream_host="127.0.0.1",
        upstream_port=21001,
        instance_id="app-a",
        instance_identity="id-a",
        policy_revision=1,
        route_version=1,
        aliases=("alpha",),
    )
    base.update(overrides)
    if base.get("scope") == "private" and "allowed_sources" not in overrides:
        base["allowed_sources"] = ("192.168.1.0/24",)
    return base


class FakeGateway:
    def __init__(self, root: Path, owner: dict) -> None:
        self.ws = Workspace(root)
        self.ws.ensure_workspace_dirs()
        self.owner = owner
        self.config = Config(
            staticGateway="caddy",
            portPool=PortPool(start=23000, end=23050),
            visibility=default_workspace_visibility(),
        )
        self.main_config_path = lambda: self.ws.static_gateway / "Caddyfile"

    def detect_backend(self) -> str:
        return "caddy"

    def inspect_caddy_owner(self) -> dict:
        return dict(self.owner)

    def _admin_base_url(self) -> str:
        return "http://127.0.0.1:19888"


def test_foreign_or_unknown_caddy_ownership_stops_operation(tmp_path: Path) -> None:
    plan = compile_route_plan("ws-x12", [_entry("app-a")])
    for owner, match in (
        ("system_caddy", "system_caddy"),
        ("foreign_process", "外来进程"),
        ("unknown", "未知"),
    ):
        gw = FakeGateway(
            tmp_path / owner,
            {
                "owner": owner,
                "workspace_match": False,
                "admin_alive": True,
                "pid": 12345,
            },
        )
        main = gw.main_config_path()
        main.parent.mkdir(parents=True, exist_ok=True)
        main.write_text("external-config\n", encoding="utf-8")
        with pytest.raises(GatewayIsolationError):
            assert_workspace_gateway_owned(gw)
        with pytest.raises(GatewayIsolationError):
            apply_route_plan(
                gw,
                plan,
                validator=lambda path, text: True,
                reloader=lambda: (True, ""),
                runtime_config_loader=lambda: {"digest": plan.digest()},
                listener_verifier=lambda p: True,
            )
        # 外部配置与目标工作区文件均未被改写
        assert main.read_text(encoding="utf-8") == "external-config\n"
        assert not (main.with_name("Caddyfile.candidate")).exists()


def test_pid_cmdline_must_match_workspace_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = FakeGateway(
        tmp_path / "ws",
        {
            "owner": "lwa_service_user",
            "workspace_match": True,
            "admin_alive": True,
            "pid": 4242,
            "process_user": "tester",
        },
    )
    monkeypatch.setattr(
        apply_mod, "_pid_cmdline", lambda pid: "/usr/bin/caddy run --config /other/Caddyfile"
    )
    with pytest.raises(GatewayIsolationError, match="不是目标工作区"):
        assert_workspace_gateway_owned(gw)
    monkeypatch.setattr(
        apply_mod,
        "_pid_cmdline",
        lambda pid: f"/usr/bin/caddy run --config {gw.ws.root}/static-gateway/Caddyfile",
    )
    assert assert_workspace_gateway_owned(gw)["owner"] == "lwa_service_user"


def test_workspace_paths_admin_port_and_data_dir_are_isolated(tmp_path: Path) -> None:
    ws1 = Workspace(tmp_path / "ws1")
    ws2 = Workspace(tmp_path / "ws2")
    for ws in (ws1, ws2):
        ws.ensure_workspace_dirs()
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    # 显式登记不同 admin 端口，核对管理接口与配置文件完全隔离
    ws1.run.mkdir(parents=True, exist_ok=True)
    ws2.run.mkdir(parents=True, exist_ok=True)
    (ws1.run / "admin-port").write_text("19401\n", encoding="utf-8")
    (ws2.run / "admin-port").write_text("19402\n", encoding="utf-8")
    gw1 = StaticGateway(ws1, load_config(ws1))
    gw2 = StaticGateway(ws2, load_config(ws2))
    assert gw1._admin_base_url() == "http://127.0.0.1:19401"
    assert gw2._admin_base_url() == "http://127.0.0.1:19402"
    assert gw1.main_config_path() != gw2.main_config_path()
    env1 = caddy_spawn_env(ws1)
    env2 = caddy_spawn_env(ws2)
    assert env1.get("XDG_DATA_HOME") and env1["XDG_DATA_HOME"] != env2.get("XDG_DATA_HOME")
    assert str(ws1.root) in env1["XDG_DATA_HOME"]
    assert str(ws2.root) in env2["XDG_DATA_HOME"]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _MarkedHandler(BaseHTTPRequestHandler):
    marker = "APP_A_OK"

    def do_GET(self) -> None:  # noqa: N802
        body = f"<html>{self.marker}:{self.path}</html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # noqa: A002
        return


def _start_upstream(marker: str) -> tuple[ThreadingHTTPServer, int]:
    class Handler(_MarkedHandler):
        pass

    Handler.marker = marker
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def _wait_url(url: str, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5) as response:
                if response.status == 200:
                    return
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    raise AssertionError(f"timeout waiting for {url}")


def _http_get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _distinct_free_ports(count: int, max_attempts: int = 50) -> list[int]:
    ports: list[int] = []
    for _ in range(max_attempts):
        candidate = _free_port()
        if candidate not in ports:
            ports.append(candidate)
        if len(ports) == count:
            return ports
    raise AssertionError(f"无法在 {max_attempts} 次尝试内分配 {count} 个互异端口：{ports}")


@requires_caddy
def test_g1_real_isolated_caddy_compares_plan_runtime_and_positive_negative_access(
    tmp_path: Path,
) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口，不使用生产 admin 开关")
    binary = caddy_binary()
    assert binary is not None
    upstream, upstream_port = _start_upstream("APP_A_OK")
    caddy_proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port, gateway_port, management_port, management_upstream = _distinct_free_ports(4)
        ws_root = tmp_path / "isolated-ws"
        ws = Workspace(ws_root)
        ws.ensure_workspace_dirs()
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        main = ws.static_gateway / "Caddyfile"
        main.parent.mkdir(parents=True, exist_ok=True)
        plan = compile_route_plan(
            "ws-x12",
            [
                _entry(
                    "management",
                    scope="management",
                    access_mode="local",
                    listen_port=management_port,
                    upstream_port=management_upstream,
                    instance_id=None,
                    instance_identity=None,
                    aliases=(),
                    source="workspace.management",
                ),
                _entry(
                    "app-a:alpha",
                    listen_port=gateway_port,
                    upstream_port=upstream_port,
                    allowed_sources=("127.0.0.0/8",),
                ),
            ],
        )
        main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")

        data_dir = tmp_path / "caddy-data"
        config_dir = tmp_path / "caddy-config"
        env = dict(os.environ)
        env.update(
            {
                "HOME": str(tmp_path),
                "XDG_DATA_HOME": str(data_dir),
                "XDG_CONFIG_HOME": str(config_dir),
            }
        )
        caddy_proc = subprocess.Popen(
            [binary, "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        _wait_url(f"http://127.0.0.1:{admin_port}/config/")

        # X12：核对进程命令行、配置文件、admin 端口、数据目录均属于隔离工作区。
        cmdline = Path(f"/proc/{caddy_proc.pid}/cmdline")
        proc_text = (
            cmdline.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            if cmdline.is_file()
            else subprocess.run(
                ["ps", "-p", str(caddy_proc.pid), "-o", "command="],
                capture_output=True,
                text=True,
                check=False,
            ).stdout
        )
        assert str(main) in proc_text
        assert main.read_text(encoding="utf-8").startswith("{")

        class RealIsolatedGateway:
            def __init__(self) -> None:
                self.ws = ws
                self.config = load_config(ws)
                self.main_config_path = lambda: main

            def detect_backend(self) -> str:
                return "caddy"

            def inspect_caddy_owner(self) -> dict:
                return {
                    "owner": "lwa_service_user",
                    "workspace_match": True,
                    "admin_alive": True,
                    "pid": caddy_proc.pid,
                    "process_user": os.environ.get("USER"),
                }

            def _admin_base_url(self) -> str:
                return f"http://127.0.0.1:{admin_port}"

            def _reload_with_self_heal(self) -> tuple[bool, str]:
                result = subprocess.run(
                    [
                        binary,
                        "reload",
                        "--config",
                        str(main),
                        "--adapter",
                        "caddyfile",
                        "--address",
                        f"127.0.0.1:{admin_port}",
                    ],
                    capture_output=True,
                    env=env,
                    timeout=15,
                    check=False,
                )
                return result.returncode == 0, result.stderr.decode("utf-8", "replace")

        gateway = RealIsolatedGateway()
        result = apply_route_plan(
            gateway,
            plan,
            admin_port=admin_port,
            access_log=ws.logs / "static-access.log",
            caddy_bin=binary,
            runtime_config_loader=lambda: json.loads(
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2)
                .read()
                .decode("utf-8")
            ),
            target_probes=[
                {
                    "url": f"http://127.0.0.1:{gateway_port}/alpha/",
                    "expected_status": 200,
                    "marker": "APP_A_OK",
                }
            ],
        )
        assert result["ok"] is True
        assert result["runtimeVerified"] is True
        # 正向：别名命中目标实例；负向：未命中路径 404、错误前缀不串站
        status, body = _http_get(f"http://127.0.0.1:{gateway_port}/alpha/")
        assert status == 200 and "APP_A_OK" in body
        status, body = _http_get(f"http://127.0.0.1:{gateway_port}/alphax/")
        assert status == 404
        status, body = _http_get(f"http://127.0.0.1:{gateway_port}/alpha")
        assert status == 200 and "APP_A_OK" in body
        # 管理入口独立监听且不挂应用别名
        status, _ = _http_get(f"http://127.0.0.1:{management_port}/alpha/")
        assert status in (500, 502, 503, 504)
        # 运行配置与计划摘要一致
        loaded = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2)
            .read()
            .decode("utf-8")
        )
        assert str(gateway_port) in json.dumps(loaded)
        assert str(upstream_port) in json.dumps(loaded)
    finally:
        if caddy_proc is not None:
            caddy_proc.terminate()
            try:
                caddy_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                caddy_proc.kill()
        upstream.shutdown()
        upstream.server_close()


# ---- merged from test_visibility_round6_bugfixes.py ----

def _seed(
    reg: Registry,
    ws: Workspace,
    iid: str,
    *,
    host_port: int | None = 21001,
    private: list[str] | None = None,
    static_enabled: bool = True,
    alias: str | None = None,
) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid.title(),
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(
            hostPort=host_port,
            enabled=static_enabled,
            routeMode="name" if alias else "port",
            routeHost=alias,
        ),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(
        reg, iid, default_private=list(private) if private is not None else ["lan"]
    )


def _workspace(tmp_path: Path, name: str = "ws"):
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


def _candidate(address: str = "192.168.1.10", interface: str = "eth0", network: str = "192.168.1.0/24") -> dict[str, Any]:
    return {
        "interface": interface,
        "address": address,
        "prefixlen": 24,
        "network": network,
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }


def _cfg(**overrides: Any) -> Config:
    visibility = overrides.pop(
        "visibility",
        WorkspaceVisibilityPolicy(
            management=ManagementPolicy(scope="local"),
            applicationDefault={"private": []},
        ),
    )
    return Config(
        staticGateway="caddy",
        gatewayTls=overrides.pop("gatewayTls", "off"),
        portPool=overrides.pop("portPool", PortPool(start=22500, end=22530)),
        visibility=visibility,
        **overrides,
    )


def test_round6_lan_app_networks_independent_of_management_policy(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        # 管理面 local + 应用默认无网段：按本机可信物理 LAN 推导，不受管理范围影响。
        cfg = _cfg(
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                applicationDefault={"private": []},
            )
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        route = next(r for r in plan.by_scope("private") if r.instance_id == "demo")
        assert route.listen_host == "192.168.1.10"
        assert route.allowed_sources == ("192.168.1.0/24",)
        assert all(r.scope != "management" for r in plan.routes)

        # 管理面 lan=10.x 时不得把应用 LAN 入口绑到管理网段。
        cfg_mgmt = _cfg(
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="lan", networks=["10.9.0.0/24"]),
                applicationDefault={"private": []},
            )
        )
        plan2 = compile_workspace_routes_from_state(ws, cfg_mgmt, reg, lan_evidence=[_candidate()])
        route2 = next(r for r in plan2.by_scope("private") if r.instance_id == "demo")
        assert route2.listen_host == "192.168.1.10"
        assert "10.9.0.0/24" not in route2.allowed_sources
    finally:
        reg.close()


def test_round6_virtual_bridge_veth_vlan_rejected_as_trusted_lan(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {
            "ifname": name,
            "link_type": "ether",
            "flags": ["UP", "BROADCAST", "LOWER_UP"],
            "operstate": "UP",
            "linkinfo": {"info_kind": kind},
            "addr_info": [
                {
                    "family": "inet",
                    "scope": "global",
                    "local": addr,
                    "prefixlen": 24,
                }
            ],
        }
        for name, kind, addr in (
            ("br0", "bridge", "192.168.1.2"),
            ("veth0", "", "192.168.1.3"),
            ("eth0.100", "vlan", "192.168.1.4"),
            ("bond0", "bond", "192.168.1.5"),
        )
    ]
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, json.dumps(rows)),
    )
    candidates = lan_network.lan_candidates() or []
    assert not candidates
    assert lan_network.is_virtual_interface("br0", "")
    assert lan_network.is_virtual_interface("eth0.100", "vlan")


def test_round6_tailscale_interface_ownership_and_runtime_path_fail_closed() -> None:
    unverified = {"available": True, "state": "Running", "ipv4": "100.64.0.8"}
    denied = tailscale_path_evidence(
        unverified, platform="linux", distro_id="ubuntu", distro_version="24.04"
    )
    assert denied.allowed is False
    assert denied.code == "tailscale_path_unverified"
    assert denied.invalid_reason == "interface_evidence_missing"

    both = {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "ipv6": "fd7a:115c:a1e0::8",
        "interfaceChecks": {
            "ipv4": {"address": "100.64.0.8", "owned": True, "interface": "tailscale0"},
            "ipv6": {"address": "fd7a:115c:a1e0::8", "owned": False, "interface": None},
        },
    }
    assert tailscale_path_evidence(
        both, platform="linux", distro_id="ubuntu", distro_version="24.04"
    ).allowed is False

    ok = {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "interfaceChecks": {
            "ipv4": {"address": "100.64.0.8", "owned": True, "interface": "tailscale0"},
            "ipv6": {"address": None, "owned": None, "interface": None},
        },
    }
    assert tailscale_path_evidence(
        ok, platform="linux", distro_id="ubuntu", distro_version="24.04"
    ).allowed is True
    # 生产快照运行形态（userSpace/runtimePath）必须传入并 fail-closed。
    user_space = {**ok, "userSpace": True, "runtimePath": "user_space"}
    assert tailscale_path_evidence(
        user_space, platform="linux", distro_id="ubuntu", distro_version="24.04"
    ).allowed is False


def test_round6_private_ports_stable_across_other_instance_delete_and_identity_binding(
    tmp_path: Path,
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo741", private=["lan"])
        _seed(reg, ws, "demo", private=["lan"])
        cfg = _cfg()
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        port_before = next(
            r for r in plan.by_scope("private") if r.instance_id == "demo741"
        ).listen_port
        old_demo_port = next(
            r for r in plan.by_scope("private") if r.instance_id == "demo"
        ).listen_port
        # 删除 demo 后重新编译，demo741 端口不得漂移，旧端口保留。
        reg.delete_instance("demo")
        plan2 = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        port_after = next(
            r for r in plan2.by_scope("private") if r.instance_id == "demo741"
        ).listen_port
        assert port_after == port_before
        # 同一 ID 以新身份重建时不得静默复用旧身份端口。
        _seed(reg, ws, "demo", private=["lan"])
        plan3 = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        new_demo = next(
            r for r in plan3.by_scope("private") if r.instance_id == "demo"
        )
        assert new_demo.listen_port != old_demo_port
        old_demo_res = [
            r for r in reg._fetchall("SELECT * FROM visibility_reservations WHERE state='reserved'")
            if r["purpose"] == "private_dedicated" and r["port"] == old_demo_port
        ]
        assert old_demo_res
    finally:
        reg.close()


def test_round6_tailscale_dual_stack_probe_timeout_split_and_cert_subjects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:demo:ts-v4",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv4",
                "listen_host": "100.64.0.8",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("100.64.0.8",),
                "allowed_sources": ("100.64.0.0/10",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
            {
                "entry_id": "private:demo:ts-v6",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv6",
                "listen_host": "fd7a:115c:a1e0::8",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("fd7a:115c:a1e0::8",),
                "allowed_sources": ("fd7a:115c:a1e0::/48",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
        ],
    )
    ws, reg = _workspace(tmp_path)
    try:
        adapter = StaticVisibilityGateway(ws, load_config(ws))
        probes = adapter._target_probes(plan)
        by_url = {p["url"]: p for p in probes}
        assert "allow_timeout" not in by_url["https://100.64.0.8:8443/demo/"]
        assert "allow_timeout" not in by_url["https://[fd7a:115c:a1e0::8]:8443/demo/"]

        # 超时不得视为核实通过：Tailscale IPv6 超时同样进入隔离剪枝路径。
        monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
        assert set(apply_mod__visibility_round6_bugfixes._check_loopback_listeners(plan)) == {
            "100.64.0.8:8443",
            "[fd7a:115c:a1e0::8]:8443",
        }

        text = render_plan_config(plan, admin_port=20199, global_options=["auto_https disable_redirects", "skip_install_trust"])
        assert "https://100.64.0.8:8443" in text
        assert "https://[fd7a:115c:a1e0::8]:8443" in text
        binary = caddy_binary()
        if binary:
            # caddy adapt 从 stdin 仅在 config - 时读取；用临时文件保证稳定。
            tmp = tmp_path / "Caddyfile"
            tmp.write_text(text, encoding="utf-8")
            result = subprocess.run(
                [binary, "adapt", "--config", str(tmp), "--adapter", "caddyfile"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert result.returncode == 0, result.stderr
            adapted = json.loads(result.stdout)
            policies = adapted["apps"]["tls"]["automation"]["policies"]
            subjects = {
                str(s) for policy in policies for s in (policy.get("subjects") or [])
            }
            assert "100.64.0.8" in subjects and "fd7a:115c:a1e0::8" in subjects
    finally:
        reg.close()


def test_round6_alias_preview_apply_consistency_and_revision_digest(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"], alias="demo")
        cfg = load_config(ws)
        # 未持久化别名在预览阶段即阻止，不允许临时覆盖。
        target = InstanceVisibilityPolicy(private=["lan"])
        preview = service_mod.preview_instance_policy(
            reg, "demo", target, config=cfg, alias="other"
        )
        assert preview["blocked"] is True
        assert any("未持久化" in r for r in preview["blocked_reasons"])

        # 编译期同样拒绝临时别名覆盖。
        with pytest.raises(RouteConflictError, match="未持久化"):
            compile_workspace_routes_from_state(
                ws, cfg, reg, override_instance_id="demo", override_alias="other"
            )

        # 实例内容 revision 变化后确认摘要必须失效。
        p1 = service_mod.preview_instance_policy(
            reg, "demo", InstanceVisibilityPolicy(private=["lan", "tailscale"]), config=cfg
        )
        reg.cas_increment_revision("demo", reg.get_revision("demo"))
        p2 = service_mod.preview_instance_policy(
            reg, "demo", InstanceVisibilityPolicy(private=["lan", "tailscale"]), config=cfg
        )
        assert p1["confirmation_digest"] != p2["confirmation_digest"]
    finally:
        reg.close()


def _gateway_fake():
    class _GW:
        requires_caddy_binary = True
        supports_visibility_gateway = True
        is_test_double = True

        def __init__(self) -> None:
            self.fail = False
            self.rollback_ok = True
            self.listener_ok = True
            self.applied: list[dict[str, Any]] = []
            self.rolled_back: list[dict[str, Any]] = []
            self.sync_calls = 0

        def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
            if self.fail:
                raise RuntimeError("gateway apply failed")
            self.applied.append(dict(plan))
            return {"applied": True, "operation_id": plan.get("operation_id")}

        def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True}

        def rollback_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
            self.rolled_back.append(dict(plan))
            if not self.rollback_ok:
                raise RuntimeError("rollback failed")
            return {"ok": True, "verified": True, "rolledBack": True}

        def verify_retracted_listener(self, binding: dict[str, Any]) -> bool:
            return self.listener_ok

        def sync_workspace_routes(self) -> dict[str, Any]:
            self.sync_calls += 1
            return {"ok": True}

    return _GW()


def _enable_outlet(ws: Workspace, reg: Registry, gateway: Any) -> None:
    cfg = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=cfg, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=cfg, gateway=gateway
    )


def test_round6_outlet_residual_identity_refuses_false_success(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        p = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42500, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42500, preview_digest=p["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        # 模拟残留：公网授权被误置 revoked 但身份 public_mode 仍指向旧入口。
        with reg.txn() as tx:
            tx.execute("UPDATE visibility_grants SET status='revoked' WHERE scope='public'")
        deps = _outlet_dependency_list(reg)
        assert any(d["instance_id"] == "demo" and d.get("residual") for d in deps)
        off = preview_outlet_change(ws, reg, False, config=load_config(ws), gateway=gateway)
        assert any(d["instance_id"] == "demo" for d in off["dependencies"])
        # 旧监听核实未关闭时，停用不得报告成功。
        gateway.listener_ok = False
        result = apply_outlet_change(
            ws, reg, False, preview_digest=off["confirmationDigest"], confirmed=True,
            config=load_config(ws), gateway=gateway,
        )
        assert result["possiblyPublic"] is True
        assert "demo" in result["failed"]
        # 旧监听关闭后重试必须清理残留身份 public_mode，不得永久卡死。
        gateway.listener_ok = True
        off2 = preview_outlet_change(ws, reg, False, config=load_config(ws), gateway=gateway)
        result2 = apply_outlet_change(
            ws, reg, False, preview_digest=off2["confirmationDigest"], confirmed=True,
            config=load_config(ws), gateway=gateway,
        )
        assert result2["possiblyPublic"] is False, result2
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert _outlet_dependency_list(reg) == []
    finally:
        reg.close()


def test_round6_post_gateway_persistence_failure_rolls_back_and_terminal_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        p = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42510, config=cfg, gateway=gateway,
        )

        def boom(*a: Any, **k: Any) -> Any:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(service_mod, "set_instance_policy", boom)
        with pytest.raises(VisibilityBlockedError):
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42510, preview_digest=p["confirmation_digest"],
                confirmed=True, config=cfg, gateway=gateway,
            )
        assert gateway.rolled_back, "网关已成功但持久化失败必须补偿回滚"
        ops = list_operations(reg, instance_id="demo")
        assert ops and all(op["status"] not in ("pending", "running") for op in ops)
        assert get_instance_state(reg, "demo")["public_mode"] is None

        # 回滚无法核实必须标记未知/可能公开，且操作不得停留 running。
        monkeypatch.setattr(service_mod, "set_instance_policy", boom)
        gateway.rollback_ok = False
        p2 = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42511, config=cfg, gateway=gateway,
        )
        with pytest.raises(VisibilityBlockedError, match="可能|未知"):
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42511, preview_digest=p2["confirmation_digest"],
                confirmed=True, config=cfg, gateway=gateway,
            )
        ops2 = list_operations(reg, instance_id="demo")
        assert all(op["status"] not in ("pending", "running") for op in ops2)
        assert apply_mod__visibility_round6_bugfixes.read_apply_state(ws) and apply_mod__visibility_round6_bugfixes.read_apply_state(ws)["block_reuse"] is True
    finally:
        reg.close()


def test_round6_missing_target_manifest_or_static_disabled_blocks_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        _seed(reg, ws, "blog", host_port=21002, private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        ws.app_manifest_path("demo").unlink()
        p = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42520, config=cfg, gateway=gateway,
        )
        assert p["blocked"] is True
        assert any("manifest" in reason for reason in p["blocked_reasons"])
        with pytest.raises(VisibilityBlockedError):
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42520, preview_digest=p["confirmation_digest"],
                confirmed=True, config=cfg, gateway=gateway,
            )
        assert not gateway.applied

        # static.enabled=false 且无容器：不得编译出公网/私网路由。
        _seed(reg, ws, "offapp", host_port=21003, private=["lan"], static_enabled=False)
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        assert all(
            r.instance_id != "offapp" for r in plan.routes if r.instance_id is not None
        )
        p2 = preview_publish(
            ws, reg, "offapp", mode="loopback", listen_host="127.0.0.1",
            listen_port=42521, config=cfg, gateway=gateway,
        )
        assert p2["blocked"] is True
        assert any("停用" in reason or "后端" in reason for reason in p2["blocked_reasons"])
    finally:
        reg.close()


def test_round6_empty_admin_only_runtime_config_and_retracted_listener_runtime_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = RoutePlan(workspace_id="ws", routes=())
    assert runtime_config_matches({"admin": {"listen": "127.0.0.1:2019"}}, empty)[0] is True
    assert _runtime_listener_present({"admin": {"listen": "127.0.0.1:2019"}}, "127.0.0.1", 42000) is False
    assert runtime_config_matches({"stale": {"listen": ["127.0.0.1:42000"]}}, empty)[0] is False

    ws, reg = _workspace(tmp_path)
    try:
        adapter = StaticVisibilityGateway(ws, load_config(ws))
        monkeypatch.setattr(adapter, "_listener_closed", lambda *a, **k: False)
        monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
        monkeypatch.setattr(
            adapter,
            "_load_runtime_configuration",
            lambda: {"apps": {"http": {"servers": {"s": {"listen": ["100.64.0.8:8443"]}}}}},
        )
        # 运行配置仍保留旧监听：超时也不能判为已撤回。
        assert adapter.verify_retracted_listener({"listen_host": "100.64.0.8", "listen_port": 8443}, attempts=1) is False
        monkeypatch.setattr(
            adapter,
            "_load_runtime_configuration",
            lambda: {"apps": {"http": {"servers": {}}}},
        )
        # 运行配置已移除旧监听：超时不再误报未关闭。
        assert adapter.verify_retracted_listener({"listen_host": "100.64.0.8", "listen_port": 8443}, attempts=1) is True
        monkeypatch.setattr(
            adapter,
            "_load_runtime_configuration",
            lambda: (_ for _ in ()).throw(OSError("admin unreachable")),
        )
        # 无运行配置证明时，超时仍按未核实处理（不伪报成功）。
        assert adapter.verify_retracted_listener({"listen_host": "100.64.0.8", "listen_port": 8443}, attempts=1) is False
    finally:
        reg.close()


def test_round6_gateway_start_and_config_generation_respect_host_identity_and_migration_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        p = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42530, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42530, preview_digest=p["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )

        # 迁移未完成：配置生成不得再产出旧公网 42530 路由。
        from local_webpage_access.visibility_store import MIGRATION_STATE_KEY

        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (MIGRATION_STATE_KEY, "in_progress"),
            )
        from local_webpage_access.static_gateway import StaticGateway
        from local_webpage_access.errors import GatewayError

        # P1-01：编译异常必须显式抛出，不能吞掉并回退为空路由配置。
        with pytest.raises(GatewayError, match="迁移"):
            StaticGateway(ws, cfg)._assemble_visibility_config()

        # 手工 gateway on 同样被守卫拒绝启动。
        from local_webpage_access import gateway_service

        class _FakeGateway:
            def __init__(self, workspace: Any, config: Any) -> None:
                self.ws = workspace
                self.config = config

            def detect_backend(self) -> str:
                return "caddy"

        monkeypatch.setattr(gateway_service, "StaticGateway", _FakeGateway)
        with pytest.raises(LifecycleError, match="迁移"):
            gateway_service.start_gateway(ws, cfg, registry=reg)
    finally:
        reg.close()


def test_round6_route_probe_identity_header_and_preflight_actual_public_root(tmp_path: Path) -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42540,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            }
        ],
    )
    from local_webpage_access.visibility_routes import route_response_marker

    marker = route_response_marker(plan.routes[0])
    assert marker in render_plan_config(plan)
    ws, reg = _workspace(tmp_path)
    try:
        adapter = StaticVisibilityGateway(ws, load_config(ws))
        probe = adapter._target_probes(plan)[0]
        assert probe["expected_headers"]["X-LWA-Route-Marker"] == marker
        assert probe["accept_any_status"] is True
        assert apply_mod__visibility_round6_bugfixes._default_probe({**probe, "url": "http://127.0.0.1:1/", "allow_timeout": True}) is False

        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        ws.app_current("demo").mkdir(parents=True, exist_ok=True)
        checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert checks["sensitive_files"]["status"] == "unknown"
        assert "扫描不完整" in checks["sensitive_files"]["message"]
        ws.app_public("demo").mkdir(parents=True, exist_ok=True)
        checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert checks["sensitive_files"]["status"] == "pass"
        ws.app_public("demo").joinpath(".env").write_text("SECRET=1\n", encoding="utf-8")
        checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert checks["sensitive_files"]["status"] == "fail"
        assert "public:.env" in checks["sensitive_files"]["message"]
    finally:
        reg.close()


def test_round6_recommended_urls_include_private_alias_path() -> None:
    urls = _recommended_urls(
        {
            "loopbackUrl": "http://127.0.0.1:21001/",
            "routes": [
                {
                    "scope": "private",
                    "accessMode": "lan",
                    "listenHost": "192.168.1.10",
                    "listenPort": 22501,
                    "protocol": "https",
                    "aliases": ["demo"],
                }
            ],
        }
    )
    by_kind = {u["kind"]: u for u in urls}
    assert by_kind["private-lan"]["url"] == "https://192.168.1.10:22501/demo/"
    assert by_kind["private-lan"]["authorized"] is True
    assert by_kind["private-lan"]["internet"] is False
    assert "仅别名路径" in by_kind["private-lan"]["note"]


def test_round6_network_change_reconciliation_excludes_stale_lan_routes(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        cfg = _cfg(
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            )
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        assert plan.by_scope("private")
        moved = [_candidate("192.168.9.10", network="192.168.9.0/24")]
        result = reconcile_private_routes(
            ["lan"],
            networks=["192.168.1.0/24"],
            previous_fingerprint=evidence_fingerprint(lan_candidates=[_candidate()]),
            lan_candidates=moved,
        )
        assert result["revokedScopes"] == ["lan"]
        plan2 = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=moved)
        assert plan2.by_scope("private") == []
    finally:
        reg.close()


def test_round6_review_old_preview_cannot_reactivate_revoking_public_grant(
    tmp_path: Path,
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        first = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42550, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42550, preview_digest=first["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        # 撤回前取得一份“现有公网配置”预览（与当前绑定相同，原本无需确认）。
        old_preview = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42550, config=cfg, gateway=gateway,
        )
        assert old_preview["blocked"] is False

        revoke_preview = preview_revoke_public(reg, "demo", config=cfg, gateway=gateway)
        gateway.fail = True
        with pytest.raises(VisibilityBlockedError):
            revoke_public_instance(
                reg, "demo",
                preview_digest=revoke_preview["confirmation_digest"],
                confirmed=True, config=cfg, gateway=gateway,
            )
        gateway.fail = False
        grant = next(
            g for g in list_grants(reg, instance_id="demo")
            if g["scope"] == "public"
        )
        assert grant["status"] == "revoking"

        # 旧预览摘要不得再匹配，且即使 confirmed=False 也不能复活授权。
        with pytest.raises(VisibilityBlockedError) as exc:
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42550, preview_digest=old_preview["confirmation_digest"],
                confirmed=False, config=cfg, gateway=gateway,
            )
        assert "预览已过期" in str(exc.value) or "撤回" in str(exc.value)
        assert any(
            g["scope"] == "public" and g["status"] == "revoking"
            for g in list_grants(reg, instance_id="demo")
        )

        # 重新预览必须重新确认；未确认不得在待撤回期间重新公开。
        fresh = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42551, config=cfg, gateway=gateway,
        )
        assert fresh["blocked"] is False, fresh["blocked_reasons"]
        assert fresh["requires_confirmation"] is True
        assert fresh["confirmation_digest"] != old_preview["confirmation_digest"]
        with pytest.raises(VisibilityBlockedError, match="确认"):
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42551, preview_digest=fresh["confirmation_digest"],
                confirmed=False, config=cfg, gateway=gateway,
            )
        assert compile_workspace_routes_from_state(ws, cfg, reg).by_scope("public") == []
    finally:
        reg.close()


def test_round6_review_set_instance_policy_post_commit_read_failure_keeps_db_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import visibility_store as visibility_store_mod

    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        preview = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42560, config=cfg, gateway=gateway,
        )
        # 模拟旧实现：事务提交后回读 get_instance_state 抛 OperationalError。
        # 新实现应在事务内完成回读，不再触发提交后失败，也不能回滚网关/释放端口。
        def failing_post_commit_read(*_a: Any, **_k: Any) -> Any:
            raise sqlite3.OperationalError("database is locked")

        real_get_instance_state = visibility_store_mod.get_instance_state
        monkeypatch.setattr(visibility_store_mod, "get_instance_state", failing_post_commit_read)
        result = apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42560, preview_digest=preview["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        assert result["verified"] is True
        assert not gateway.rolled_back
        grants = [g for g in list_grants(reg, instance_id="demo") if g["scope"] == "public"]
        assert grants and grants[0]["status"] == "active"
        assert grants[0]["listen_port"] == 42560
        monkeypatch.setattr(visibility_store_mod, "get_instance_state", real_get_instance_state)
        routes = compile_workspace_routes_from_state(ws, cfg, reg).by_scope("public")
        assert any(route.listen_port == 42560 for route in routes)
    finally:
        reg.close()


def test_round6_review_multi_lan_conflict_does_not_block_stale_tailscale_retraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.access as access_mod

    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan", "tailscale"])
        cfg = _cfg(
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24", "10.0.0.0/24"],
                applicationDefault={"private": []},
            )
        )
        evidence = [
            _candidate(),
            _candidate("10.0.0.10", interface="eth1", network="10.0.0.0/24"),
        ]
        offline_snapshot = {"available": False, "state": "Stopped", "reason": "offline"}
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: evidence)
        monkeypatch.setattr(
            "local_webpage_access.tailscale_network.cached_tls_snapshot",
            lambda: offline_snapshot,
        )
        monkeypatch.setattr("local_webpage_access.config.load_config", lambda _ws: cfg)

        class _Static:
            def __init__(self, workspace: Any, config: Any) -> None:
                self.ws = workspace
                self.config = config

            def detect_backend(self) -> str:
                return "caddy"

            def _admin_alive(self) -> bool:
                return True

        monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _Static)

        # 普通编译仍必须因 LAN 多候选阻断（但同步链路需先收缩失效入口）。
        with pytest.raises(RouteConflictError, match="多个"):
            compile_workspace_routes_from_state(
                ws, cfg, reg, lan_evidence=evidence, tailscale_snapshot=offline_snapshot
            )
        fallback = compile_workspace_routes_from_state(
            ws,
            cfg,
            reg,
            lan_evidence=evidence,
            tailscale_snapshot=offline_snapshot,
            defer_ambiguous_lan=True,
        )
        assert any("多个匹配地址" in warning for warning in fallback.warnings)
        assert fallback.by_scope("private") == []

        sync_calls: list[int] = []
        monkeypatch.setattr(
            apply_mod__visibility_round6_bugfixes,
            "apply_route_plan",
            lambda _gateway, _plan: sync_calls.append(1) or {"ok": True, "status": "verified"},
        )
        reloaded, error = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert error is None
        assert reloaded is True
        assert sync_calls == [1]
    finally:
        reg.close()


def test_round6_review_tailscale_ipv6_self_connect_refused_prunes_only_ipv6(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _ApplyGateway:
        def __init__(self, root: Path) -> None:
            self.ws = Workspace(root)
            self.ws.ensure_workspace_dirs()
            self.config = _cfg()
            self._main = self.ws.static_gateway / "Caddyfile"

        def detect_backend(self) -> str:
            return "caddy"

        def main_config_path(self) -> Path:
            return self._main

    class _ReadySocket:
        def __enter__(self) -> "_ReadySocket":
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    gw = _ApplyGateway(tmp_path / "gw")
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:demo:ts-v4",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv4",
                "listen_host": "100.64.0.8",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("100.64.0.8",),
                "allowed_sources": ("100.64.0.0/10",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
            {
                "entry_id": "private:demo:ts-v6",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv6",
                "listen_host": "fd7a:115c:a1e0::8",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("fd7a:115c:a1e0::8",),
                "allowed_sources": ("fd7a:115c:a1e0::/48",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8080,
                "protocol": "http",
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
        ],
    )

    def fake_connect(address: Any, *_a: Any, **_k: Any) -> _ReadySocket:
        host = address[0] if isinstance(address, tuple) else str(address)
        if host == "fd7a:115c:a1e0::8":
            raise ConnectionRefusedError("simulated IPv6 self-connect refusal")
        return _ReadySocket()

    monkeypatch.setattr(socket, "create_connection", fake_connect)
    # W08：监听核实现要求确认归属本工作区 Caddy；本测试只验证 IPv6 自连失败
    # 时仅裁剪 IPv6 路由，因此模拟其余地址归属本工作区网关。
    monkeypatch.setattr(
        "local_webpage_access.visibility_apply.gateway_listener_owned",
        lambda *_a, **_k: True,
    )

    def current_runtime() -> dict[str, str]:
        text = gw._main.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("# visibility-plan:"):
                return {"_lwa_plan_digest": line.split(":", 1)[1].strip()}
        return {}

    result = apply_mod__visibility_round6_bugfixes.apply_route_plan(
        gw,
        plan,
        validator=lambda _path, _text: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=current_runtime,
    )
    assert result["ok"] is True
    state = apply_mod__visibility_round6_bugfixes.read_apply_state(gw.ws) or {}
    applied = RoutePlan.from_dict(state["applied_plan"])
    hosts = {(route.access_mode, route.listen_host) for route in applied.routes}
    assert ("tailscale", "100.64.0.8") in hosts
    assert ("lan", "192.168.1.10") in hosts
    assert all(route.listen_host != "fd7a:115c:a1e0::8" for route in applied.routes)
    assert any("Tailscale IPv6" in warning for warning in applied.warnings)

    # 目标探针阶段 IPv6 自连被拒同样只移除该 IPv6 路由，不整体回滚健康入口。
    gw2 = _ApplyGateway(tmp_path / "gw2")
    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: _ReadySocket())

    def current_runtime2() -> dict[str, str]:
        text = gw2._main.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("# visibility-plan:"):
                return {"_lwa_plan_digest": line.split(":", 1)[1].strip()}
        return {}

    probes = [
        {"url": "https://100.64.0.8:8443/demo/"},
        {"url": "https://[fd7a:115c:a1e0::8]:8443/demo/"},
        {"url": "http://192.168.1.10:8080/demo/"},
    ]
    result2 = apply_mod__visibility_round6_bugfixes.apply_route_plan(
        gw2,
        plan,
        validator=lambda _path, _text: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=current_runtime2,
        target_probes=probes,
        probe_runner=lambda probe: "fd7a:115c:a1e0::8" not in str(probe.get("url")),
    )
    assert result2["ok"] is True
    state2 = apply_mod__visibility_round6_bugfixes.read_apply_state(gw2.ws) or {}
    applied2 = RoutePlan.from_dict(state2["applied_plan"])
    assert all(route.listen_host != "fd7a:115c:a1e0::8" for route in applied2.routes)
    assert {route.access_mode for route in applied2.routes} == {"tailscale", "lan"}


def test_round6_review_preflight_unreadable_static_dir_is_incomplete_not_pass(
    tmp_path: Path,
) -> None:
    import os

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 用户不受目录权限 000 限制")
    ws, reg = _workspace(tmp_path)
    public_dir = ws.app_public("demo")
    try:
        _seed(reg, ws, "demo", private=["lan"])
        ws.app_current("demo").mkdir(parents=True, exist_ok=True)
        public_dir.mkdir(parents=True, exist_ok=True)
        public_dir.joinpath(".env").write_text("SECRET=1\n", encoding="utf-8")
        checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert checks["sensitive_files"]["status"] == "fail"

        public_dir.chmod(0o000)
        try:
            checks_locked = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
            assert checks_locked["sensitive_files"]["status"] != "pass"
            assert checks_locked["sensitive_files"]["status"] == "unknown"
            assert "扫描不完整" in checks_locked["sensitive_files"]["message"]
        finally:
            public_dir.chmod(0o755)
    finally:
        if public_dir.exists():
            public_dir.chmod(0o755)
        reg.close()


def test_preview_blocks_unmatched_lan_cidr_and_unverified_tailscale_on_real_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跨子网不重叠 LAN CIDR 与未验证平台 Tailscale 须在 preview 阶段前置阻断并给出明确理由。"""
    from local_webpage_access import visibility_routes, visibility_service
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=[])
        cfg = _cfg()
        cfg.save(ws.config_path)
        gw = StaticVisibilityGateway(ws, cfg)

        # 模拟宿主机只有 10.22.16.11/23 物理网卡
        monkeypatch.setattr(
            "local_webpage_access.lan_network.lan_candidates",
            lambda: [{**_candidate("10.22.16.11", "enp1s0f1", "10.22.16.0/23"), "prefixlen": 23}],
        )
        # 1) 仅传与本机网卡无重叠的远端路由子网 -> preview 前置阻断，不再等到 apply 回滚报通用错
        prev_bad = visibility_service.preview_instance_policy(
            reg,
            "demo",
            {"version": 1, "private": ["lan"], "lanNetworks": ["10.22.30.128/25"]},
            config=cfg,
            gateway=gw,
        )
        assert prev_bad["blocked"] is True
        assert any("无重叠" in r and "10.22.16.0/23" in r for r in prev_bad["blocked_reasons"])
        assert prev_bad["blockedReasons"] == prev_bad["blocked_reasons"]

        with pytest.raises(visibility_service.VisibilityPolicyError) as exc_info:
            visibility_service.apply_policy_change(
                reg,
                "demo",
                {"version": 1, "private": ["lan"], "lanNetworks": ["10.22.30.128/25"]},
                confirmation_digest=prev_bad["confirmationDigest"],
                confirmed=True,
                config=cfg,
                gateway=gw,
            )
        assert exc_info.value.code == "blocked"
        assert "无重叠" in str(exc_info.value)

        # 2) 本机 /32 有证据但远端路由子网未覆盖 -> 按 M14 部分证据阻断，不放行残缺入口
        prev_ok = visibility_service.preview_instance_policy(
            reg,
            "demo",
            {
                "version": 1,
                "private": ["lan"],
                "lanNetworks": ["10.22.16.11/32", "10.22.30.128/25"],
            },
            config=cfg,
            gateway=gw,
        )
        assert prev_ok["blocked"] is True
        assert any("未覆盖" in r for r in prev_ok["blocked_reasons"])

        # 3) 未验证平台 Tailscale -> preview 前置阻断并带出平台原因
        monkeypatch.setattr(
            visibility_routes,
            "_tailscale_route_state",
            lambda snapshot=None: (
                False,
                [],
                "当前 Linux 发行版 ubuntu 26.04 未取得 Tailscale 入站路径实测，拒绝对应入口",
            ),
        )
        prev_ts = visibility_service.preview_instance_policy(
            reg,
            "demo",
            {"version": 1, "private": ["tailscale"]},
            config=cfg,
            gateway=gw,
        )
        assert prev_ts["blocked"] is True
        assert any("ubuntu 26.04" in r for r in prev_ts["blocked_reasons"])

        # 4) 已有私网授权时仅撤回公网（不改私网）绝不被私网探测阻断
        _seed(reg, ws, "demo-pub", private=["lan", "tailscale"])
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: [])
        prev_revoke_keep = visibility_service.preview_instance_policy(
            reg,
            "demo-pub",
            {"version": 1, "private": ["lan", "tailscale"], "public": None},
            config=cfg,
            gateway=gw,
        )
        assert prev_revoke_keep["blocked"] is False
    finally:
        reg.close()
