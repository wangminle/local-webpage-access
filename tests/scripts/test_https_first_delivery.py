"""HTTPS 首版交付回归（2026-09-18 WBS，CHK-352）。

覆盖 W01 配置校验、W02 CA 归属与指纹、W04 Caddyfile TLS 块与明文抑制、
W06 端口收敛、W07 URL scheme、W09 反代 XFF 鉴权、W10 doctor TLS 检查。
真机 Caddy TLS 端到端验收按 docs/https.md §7 人工清单执行（两台设备）。
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from local_webpage_access.config import Config, PortPool, tls_enabled
from local_webpage_access.paths import Workspace
from local_webpage_access.static_gateway import StaticGateway

# ---- merged imports ----
import json
import logging
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
from local_webpage_access.static_gateway import _caddy_quote
from local_webpage_access.static_gateway import caddy_root_cert_fingerprint
from local_webpage_access.static_gateway import caddy_root_cert_path
from local_webpage_access.static_gateway import caddy_spawn_env
from local_webpage_access.static_gateway import entry_tls_cert_paths
from local_webpage_access.static_gateway import entry_tls_meta_path
from tests.scripts._caddy import caddy_binary
from tests.scripts._helpers import free_loopback_ports
from tests.scripts._caddy import requires_caddy
import ipaddress
from local_webpage_access.access import sync_caddy_tls_bind
from tests.scripts._caddy import adapt_caddyfile_text
from tests.scripts._caddy import simulate_request
import stat
import sys
from local_webpage_access import static_gateway as gateway
from local_webpage_access import wsl_network as _wsl_network_module
from local_webpage_access.file_lock import try_acquire_exclusive

# 在模块导入时保存真实采集函数：autouse 替身会在测试期间替换模块属性。
_REAL_COLLECT_WSL_NETWORK_SNAPSHOT = _wsl_network_module.collect_wsl_network_snapshot

# 一个最小可用 PEM 根证书（内容随意，指纹按 DER 摘要——仅验证计算路径）
_FAKE_CERT_B64 = b"MA0GC2CGSAGG+hMBBAMCAQI="  # 无效 DER，仅用于指纹测试


def _tls_config(**overrides) -> Config:
    base = dict(
        staticGateway="caddy",
        staticGatewayPort=8080,
        gatewayTls="internal",
        portPool=PortPool(start=21000, end=21050),
    )
    base.update(overrides)
    return Config(**base)


# ---- W01：配置校验 --------------------------------------------------------------


def test_gateway_tls_defaults_off_keeps_current_behavior() -> None:
    config = Config()
    assert config.gatewayTls == "off"
    assert config.gatewayPlainPort is None
    assert config.instanceBindHost == "0.0.0.0"
    assert tls_enabled(config) is False


def test_gateway_tls_rejects_builtin_backend() -> None:
    with pytest.raises(ValueError, match="仅支持 staticGateway=caddy"):
        Config(staticGateway="builtin", gatewayTls="internal")


def test_gateway_tls_port_conflicts_rejected() -> None:
    with pytest.raises(ValueError, match="不能与 managerPort"):
        _tls_config(managerPort=8443)
    with pytest.raises(ValueError, match="gatewayTlsPort 与 managerTlsPort"):
        _tls_config(gatewayTlsPort=9443, managerTlsPort=9443)
    with pytest.raises(ValueError, match="不能落在端口池"):
        _tls_config(gatewayTlsPort=21010)


def test_instance_bind_host_must_be_ip() -> None:
    with pytest.raises(ValueError, match="合法 IP"):
        Config(instanceBindHost="example.com")


def test_instance_bind_host_rejects_non_loopback_unicast() -> None:
    """CHK-353：网关上游固定回环——LAN IP 绑定会使别名反代/探活全部失效。"""
    with pytest.raises(ValueError, match="仅支持 0.0.0.0"):
        Config(instanceBindHost="192.168.1.5")
    assert Config(instanceBindHost="127.0.0.1").instanceBindHost == "127.0.0.1"
    # BUG-719：IPv6 通配/回环不再接受——上游与探活固定 IPv4 回环
    with pytest.raises(ValueError, match="仅支持 0.0.0.0"):
        Config(instanceBindHost="::1")
    with pytest.raises(ValueError, match="仅支持 0.0.0.0"):
        Config(instanceBindHost="::")


# ---- W02：CA 归属与指纹 ---------------------------------------------------------


def test_root_cert_paths_belong_to_workspace(workspace: Workspace) -> None:
    from local_webpage_access.static_gateway import (
        caddy_root_cert_path,
        caddy_spawn_env,
    )

    ws = workspace
    cert = caddy_root_cert_path(ws)
    assert cert.is_relative_to(ws.run / "caddy-data" / "caddy")

    env = caddy_spawn_env(ws)
    assert env["XDG_DATA_HOME"] == str(ws.run / "caddy-data")
    assert (ws.run / "caddy-data").stat().st_mode & 0o777 == 0o700


def test_root_cert_fingerprint_sha256_of_der(workspace: Workspace) -> None:
    from local_webpage_access.static_gateway import (
        caddy_root_cert_fingerprint,
        caddy_root_cert_path,
    )

    ws = workspace
    assert caddy_root_cert_fingerprint(ws) is None  # 未签发

    der = base64.b64decode(_FAKE_CERT_B64)
    cert = caddy_root_cert_path(ws)
    cert.parent.mkdir(parents=True, exist_ok=True)
    cert.write_bytes(
        b"-----BEGIN CERTIFICATE-----\n"
        + base64.encodebytes(der)
        + b"-----END CERTIFICATE-----\n"
    )
    digest = hashlib.sha256(der).hexdigest().upper()
    expected = ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))
    assert caddy_root_cert_fingerprint(ws) == expected


# ---- W04：Caddyfile TLS 块 ------------------------------------------------------


def _gateway_with_aliases(ws: Workspace, config: Config) -> None:
    aliases = ws.static_aliases
    aliases.mkdir(parents=True, exist_ok=True)
    (aliases / "demo.conf").write_text(
        'handle_path /demo/* { reverse_proxy 127.0.0.1:18001 }',
        encoding="utf-8",
    )


def test_main_config_emits_tls_blocks_and_suppresses_plain(workspace: Workspace) -> None:
    ws = workspace
    config = _tls_config()
    _gateway_with_aliases(ws, config)

    text = StaticGateway(ws, config)._assemble_main_config()

    assert "tls internal" in text
    assert f"https://127.0.0.1:{config.gatewayTlsPort}" in text
    # 管理面独立 origin：独立端口反代回环 manager
    assert f"reverse_proxy 127.0.0.1:{config.managerPort}" in text
    assert f"https://127.0.0.1:{config.managerTlsPort}" in text
    # 明文 staticGatewayPort 块被抑制
    assert "\n:8080 {" not in text
    assert "# IMP-006 路径别名统一入口（端口 8080" not in text


def test_main_config_plain_port_optional(workspace: Workspace) -> None:
    ws = workspace
    config = _tls_config(gatewayPlainPort=8080)
    _gateway_with_aliases(ws, config)

    text = StaticGateway(ws, config)._assemble_main_config()
    assert ":8080 {" in text, "gatewayPlainPort 显式保留时明文块在场"


def test_wsl_tls_san_includes_windows_host_lan_ip_without_binding_it(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """草案 §3.3：HTTPS 对外地址须覆盖 Windows 入口 IP；guest 不能绑定该地址。"""
    from tests.scripts.test_wsl_network import YI14_OUTPUTS

    snap = _REAL_COLLECT_WSL_NETWORK_SNAPSHOT(
        platform="wsl",
        guest_ip="172.22.148.94",
        outputs=YI14_OUTPUTS,
        use_cache=False,
    )
    assert snap is not None
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: snap,
    )
    monkeypatch.setattr(
        "local_webpage_access.ports.resolve_lan_ip",
        lambda _cfg: "172.22.148.94",
    )
    ws = workspace
    config = _tls_config()
    _gateway_with_aliases(ws, config)
    text = StaticGateway(ws, config)._assemble_main_config()
    assert "https://172.22.148.94:8443" in text
    assert "https://10.180.105.74:8443" in text
    assert "https://10.180.105.74:9443" in text
    assert "\tbind 0.0.0.0" in text


def test_site_config_binds_instance_host(workspace: Workspace, tmp_path: Path) -> None:
    ws = workspace
    site_root = tmp_path / "site"
    site_root.mkdir()

    converged = StaticGateway(ws, _tls_config(instanceBindHost="127.0.0.1"))
    path = converged.generate_site_config("demo", 18001, site_root)
    assert "bind 127.0.0.1" in path.read_text(encoding="utf-8")

    default = StaticGateway(ws, Config())
    path = default.generate_site_config("demo2", 18002, site_root)
    assert "bind " not in path.read_text(encoding="utf-8"), "默认通配不 bind"


# ---- W06：compose 端口发布 ------------------------------------------------------


def test_compose_publish_host_ip_when_converged(workspace, registry, tmp_path: Path) -> None:
    from local_webpage_access.compose import generate_compose
    from local_webpage_access.models import ContainerConfig, Kind, ServingMode, Status
    from tests.scripts._helpers import make_container_manifest

    manifest = make_container_manifest(
        "tlsdemo",
        kind=Kind.PYTHON,
        servingMode=ServingMode.CONTAINER,
        status=Status.STOPPED,
        container=ContainerConfig(
            projectName="lwa-tlsdemo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
    )
    manifest.save(workspace.app_manifest_path("tlsdemo"))
    workspace.ensure_app_dirs("tlsdemo")

    config = Config(instanceBindHost="127.0.0.1")
    text = generate_compose(manifest, workspace, host_port=18006, config=config).read_text(
        encoding="utf-8"
    )
    assert '"127.0.0.1:${HOST_PORT}:${INTERNAL_PORT}"' in text

    plain = generate_compose(manifest, workspace, host_port=18006).read_text(encoding="utf-8")
    assert '"${HOST_PORT}:${INTERNAL_PORT}"' in plain, "缺省 config 保持通配发布"


# ---- W07：URL scheme ------------------------------------------------------------


def test_url_builders_follow_tls() -> None:
    from local_webpage_access.ports import (
        build_lan_url,
        build_route_url,
        lan_entry_port,
        manager_entry_url,
    )

    tls = _tls_config()
    plain = Config()

    assert build_lan_url("10.0.0.5", 18001) == "http://10.0.0.5:18001"
    assert build_lan_url("10.0.0.5", 8443, config=tls) == "https://10.0.0.5:8443"
    assert lan_entry_port(plain) == 8080
    assert lan_entry_port(tls) == 8443
    assert build_route_url("10.0.0.5", 8443, "demo", config=tls) == "https://10.0.0.5:8443/demo/"
    assert build_route_url("10.0.0.5", 443, "demo", config=tls) == "https://10.0.0.5/demo/"
    assert manager_entry_url(plain, "10.0.0.5") == "http://10.0.0.5:17800/"
    assert manager_entry_url(tls, "10.0.0.5") == "https://10.0.0.5:9443/"


def test_network_entry_records_bind_and_tls_route() -> None:
    from local_webpage_access.ports import build_network_entry

    tls = _tls_config(instanceBindHost="127.0.0.1")
    entry = build_network_entry(tls, 18001, path_alias="demo", lan_ip="10.0.0.5")
    assert entry["host"] == "127.0.0.1"
    assert entry["routeUrl"] == "https://10.0.0.5:8443/demo/"
    # BUG-713：lanUrl 保持直连明文语义（实例直连口不走 TLS）
    assert entry["lanUrl"] == "http://10.0.0.5:18001"

    plain = Config()
    entry = build_network_entry(plain, 18001, path_alias="demo", lan_ip="10.0.0.5")
    assert entry["host"] == "0.0.0.0"
    assert entry["routeUrl"] == "http://10.0.0.5:8080/demo/"


# ---- W09：反代 XFF 鉴权 ---------------------------------------------------------


def _agent_app(workspace_root: Path, *, tls: bool):
    from local_webpage_access.manager_api import create_app, ensure_token
    from local_webpage_access.registry import Registry

    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    config = _tls_config() if tls else Config()
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    return app, token, reg


def test_xff_chain_blocks_lan_impersonation_via_proxy(workspace_root: Path) -> None:
    """W09：经反代（peer=127.0.0.1）的 LAN 客户端伪造 Host 不得免鉴权。"""
    app, _token, reg = _agent_app(workspace_root, tls=True)
    client = TestClient(app, base_url="http://127.0.0.1:17800", client=("127.0.0.1", 50000))

    # 直连本机（无 XFF）：回环 GET 免 token
    resp = client.get("/api/stats", headers={"Host": "127.0.0.1:17800"})
    assert resp.status_code == 200

    # 经反代的 LAN 客户端：XFF 链含非回环地址 → 必须带 token
    resp = client.get(
        "/api/stats",
        headers={"Host": "127.0.0.1:17800", "X-Forwarded-For": "192.168.1.50"},
    )
    assert resp.status_code == 401, "LAN 客户端经反代伪造 Host 不得免鉴权"

    # 本机客户端经反代（XFF 链全回环）→ 仍按本机免 token
    resp = client.get(
        "/api/stats",
        headers={"Host": "127.0.0.1:17800", "X-Forwarded-For": "127.0.0.1"},
    )
    assert resp.status_code == 200
    reg.close()


def test_no_xff_parsing_when_tls_off(workspace_root: Path) -> None:
    """W09 对照：非 TLS 部署（无反代）不解析 XFF——维持既有语义。"""
    app, _token, reg = _agent_app(workspace_root, tls=False)
    client = TestClient(app, base_url="http://127.0.0.1:17800", client=("127.0.0.1", 50000))
    resp = client.get(
        "/api/stats",
        headers={"Host": "127.0.0.1:17800", "X-Forwarded-For": "192.168.1.50"},
    )
    assert resp.status_code == 200, "TLS 关闭时 XFF 不参与本机判定（直连语义）"
    reg.close()


# ---- W10：doctor TLS 检查 -------------------------------------------------------


def test_doctor_tls_check_states(workspace: Workspace) -> None:
    from local_webpage_access.doctor import check_gateway_tls

    off = check_gateway_tls(workspace, Config())
    assert off.status == "skip" and "gatewayTls=off" in off.message

    on = check_gateway_tls(workspace, _tls_config())
    assert on.status == "fail", "根证书缺失（未签发）应为 FAIL"
    assert "根证书缺失" in on.message


# ---- BUG-710：Caddyfile global 块 -----------------------------------------------


def test_tls_caddyfile_starts_with_global_block(workspace: Workspace) -> None:
    """BUG-710：TLS 模式首块必须是 global 选项——禁 sudo 装根证书与 :80 重定向。"""
    config = _tls_config()
    _gateway_with_aliases(workspace, config)
    text = StaticGateway(workspace, config)._assemble_main_config()
    assert text.startswith("{"), "global 块必须是 Caddyfile 首块"
    header = text[: text.index("}") + 1]
    assert "skip_install_trust" in header, "禁止 Caddy 自动 sudo 安装根证书"
    assert "auto_https disable_redirects" in header, "禁止额外监听明文 :80"


# ---- BUG-711：TLS 验证语义（502=TLS 层健康；证书错立即失败）----------------------


def test_tls_verify_treats_502_as_healthy(workspace: Workspace, monkeypatch) -> None:
    """BUG-711：启动顺序 gateway→manager——反代 502 证明 TLS 层正常，不算失败。"""
    import urllib.error

    import local_webpage_access.probe as probe_mod

    def fake_urlopen(url, timeout=None, ssl_context=None):
        raise urllib.error.HTTPError(
            str(url), 502, "Bad Gateway", hdrs=None, fp=None  # type: ignore[arg-type]
        )

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    from local_webpage_access.gateway_service import verify_tls_entries

    assert verify_tls_entries(workspace, _tls_config()) is None


def test_tls_verify_cert_error_fails_immediately(workspace: Workspace, monkeypatch) -> None:
    """BUG-711 对照：根证书在场时证书校验失败立即报错（不重试、不降级）。"""
    import ssl
    import urllib.error

    import local_webpage_access.probe as probe_mod
    from local_webpage_access.static_gateway import caddy_root_cert_path

    cert = caddy_root_cert_path(workspace)
    cert.parent.mkdir(parents=True, exist_ok=True)
    cert.write_bytes(
        b"-----BEGIN CERTIFICATE-----\nMA0GC2CGSAGG+hMBBAMCAQI=\n-----END CERTIFICATE-----\n"
    )
    calls = {"n": 0}

    def fake_urlopen(url, timeout=None, ssl_context=None):
        calls["n"] += 1
        raise urllib.error.URLError(ssl.SSLCertVerificationError("cert verify failed"))

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    from local_webpage_access.gateway_service import verify_tls_entries

    error = verify_tls_entries(workspace, _tls_config())
    assert error is not None and "证书验证失败" in error
    assert calls["n"] == 1, "真证书错误不得重试"


# ---- BUG-712：G6 复检 TLS 适配 ---------------------------------------------------


def test_imp023_recheck_probes_https_entry(workspace: Workspace, monkeypatch) -> None:
    """BUG-712：TLS 模式下复检走 https 入口 + 证书验证，不再恒 False。"""
    import local_webpage_access.access as access_mod

    config = _tls_config()
    seen: dict[str, object] = {}

    def fake_fetch_text(url, *, timeout=5.0, ssl_context=None):
        seen["entry_url"] = url
        seen["entry_ctx"] = ssl_context
        return '<html><script src="/assets/app.js"></script></html>'

    def fake_http_get(url, *, timeout=5.0, ssl_context=None):
        # IMP-023 语义：绝对路径打到入口根失败，带别名前缀成功 → mismatch
        seen.setdefault("probe_urls", []).append(url)
        from local_webpage_access.access import UrlProbe

        probe = UrlProbe(url=url)
        prefixed = "/demo/" in url
        probe.status_code = 200 if prefixed else 404
        probe.ok = prefixed
        probe.content_length = 128 if prefixed else 0
        return probe

    monkeypatch.setattr(access_mod, "_fetch_text", fake_fetch_text)
    monkeypatch.setattr(access_mod, "_http_get", fake_http_get)

    still = access_mod.instance_still_has_imp023(
        config, path_alias="demo", workspace=workspace
    )
    assert seen["entry_url"] == "https://127.0.0.1:8443/demo/"
    assert seen["entry_ctx"] is not None, "https 探测必须带证书验证上下文"
    assert all(str(u).startswith("https://") for u in seen["probe_urls"])  # type: ignore[union-attr]
    assert still is True


# ---- CHK-356 复审修复回归 --------------------------------------------------------


def test_tls_verify_cert_error_message_not_truncated(workspace: Workspace, monkeypatch) -> None:
    """修复1：证书错误消息完整——含排查指引，不以逗号截断结尾。"""
    import ssl
    import urllib.error

    import local_webpage_access.probe as probe_mod
    from local_webpage_access.static_gateway import caddy_root_cert_path

    # 根证书在场（真证书错误路径：立即失败，不重试）
    cert = caddy_root_cert_path(workspace)
    cert.parent.mkdir(parents=True, exist_ok=True)
    cert.write_bytes(
        b"-----BEGIN CERTIFICATE-----\nMA0GC2CGSAGG+hMBBAMCAQI=\n-----END CERTIFICATE-----\n"
    )

    def fake_urlopen(url, timeout=None, ssl_context=None):
        raise urllib.error.URLError(ssl.SSLCertVerificationError("cert verify failed"))

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    from local_webpage_access.gateway_service import verify_tls_entries

    error = verify_tls_entries(workspace, _tls_config())
    assert error is not None
    assert "证书验证失败" in error
    assert error.rstrip().endswith("`lwa gateway on`"), "消息不得以逗号截断"
    assert "run/caddy-data" in error


def test_tls_verify_first_start_race_recovers(workspace: Workspace, monkeypatch) -> None:
    """修复4：首启竞态——根证书未落盘时的证书错误按可重试，落盘后通过。"""
    import ssl
    import urllib.error

    import local_webpage_access.gateway_service as gs
    import local_webpage_access.probe as probe_mod
    from local_webpage_access.static_gateway import caddy_root_cert_path

    calls = {"n": 0}

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(url, timeout=None, ssl_context=None):
        calls["n"] += 1
        if calls["n"] <= 2:
            # 前两次：Caddy 尚未写出 root.crt，上下文只有系统 CA → 验证失败
            raise urllib.error.URLError(ssl.SSLCertVerificationError("not trusted yet"))
        return _Resp()

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    sleeps: list[float] = []
    monkeypatch.setattr(gs.time, "sleep", lambda s: sleeps.append(s))

    # 根证书在第三次调用前落盘（竞态时序：Caddy 启动加载配置时才生成 CA）
    cert = caddy_root_cert_path(workspace)

    def controlled(url, timeout=None, ssl_context=None):
        if calls["n"] == 2 and not cert.is_file():
            cert.parent.mkdir(parents=True, exist_ok=True)
            cert.write_bytes(
                b"-----BEGIN CERTIFICATE-----\nMA0=\n-----END CERTIFICATE-----\n"
            )
        return fake_urlopen(url, timeout, ssl_context)

    monkeypatch.setattr(probe_mod, "urlopen_direct", controlled)
    from local_webpage_access.gateway_service import verify_tls_entries

    assert verify_tls_entries(workspace, _tls_config()) is None, "竞态应恢复为健康"
    assert calls["n"] == 3


def test_gateway_plain_port_full_conflict_validation() -> None:
    """修复5：gatewayPlainPort 撞 managerPort / TLS 端口 / 落端口池均拒绝。"""
    base = dict(staticGateway="caddy", gatewayTls="internal", portPool=PortPool(start=21000, end=21050))
    with pytest.raises(ValueError, match="不能与管理页端口"):
        Config(**base, gatewayPlainPort=8090, managerPort=8090)
    with pytest.raises(ValueError, match="不能与 TLS 端口"):
        Config(**base, gatewayPlainPort=8443)
    with pytest.raises(ValueError, match="不能落在端口池"):
        Config(**base, gatewayPlainPort=21010)
    assert Config(**base, gatewayPlainPort=8090).gatewayPlainPort == 8090


def test_doctor_caddy_health_probes_tls_entry(workspace: Workspace, registry, monkeypatch) -> None:
    """修复2：TLS 模式下 caddy_health 探测 https 入口（端口/scheme/证书上下文）。

    S2-05 后入口探测改走 path_alias.verify_alias_live——打桩其底层
    _http_probe_alias_resource 观察实际请求的 URL 与证书上下文。
    """
    import shutil as shutil_mod

    import local_webpage_access.doctor as doctor_mod
    from local_webpage_access import path_alias
    from local_webpage_access.static_gateway import StaticGateway

    config = _tls_config()
    captured: dict[str, object] = {}

    def fake_probe(url, *, timeout=3.0, ssl_context=None):
        captured["url"] = url
        captured["ctx"] = ssl_context
        return True, 200, "text/html", b"<!doctype html><html><body>ok</body></html>"

    monkeypatch.setattr(path_alias, "_http_probe_alias_resource", fake_probe)
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self: True)
    monkeypatch.setattr(
        shutil_mod, "which", lambda name: "/usr/bin/caddy" if name == "caddy" else None
    )
    monkeypatch.setattr(registry, "list_route_hosts", lambda: {"demo": 18001})
    monkeypatch.setattr(registry, "list_instances", lambda: [])

    result = doctor_mod.check_caddy_health(workspace, config, registry=registry)
    url = str(captured["url"])
    assert url.startswith("https://127.0.0.1:8443/demo/"), (
        f"TLS 模式入口应为 https + gatewayTlsPort，实际 {url}"
    )
    assert captured["ctx"] is not None, "https 探活必须带证书验证上下文"
    assert result.status in ("ok", "warn", "fail"), result.message


# ---- BUG-726：JS bundle 抓取 TLS 适配 --------------------------------------------


def test_collect_api_paths_gateway_candidate_follows_tls(monkeypatch) -> None:
    """BUG-726：别名入口 bundle 候选走 https + 证书上下文；直连候选保持 http。"""
    import ssl as ssl_mod

    import local_webpage_access.access as access_mod

    html = (
        '<!doctype html><script type="module" src="/demo/assets/index.js"></script>'
    )
    captured: list[tuple[str, object]] = []

    def fake_fetch_js(url, *, timeout=5.0, ssl_context=None):
        captured.append((url, ssl_context))
        return 'fetch("/api/v1/users")'

    monkeypatch.setattr(access_mod, "_fetch_javascript", fake_fetch_js)
    ctx = ssl_mod.create_default_context()

    paths = access_mod._collect_api_paths(
        html,
        host_port=18001,
        entry_port=8443,
        path_alias="demo",
        entry_scheme="https",
        ssl_context=ctx,
    )
    assert "/api/v1/users" in paths
    urls = [u for u, _ in captured]
    assert any(u.startswith("https://127.0.0.1:8443/demo") for u in urls), (
        "别名入口候选必须是 https（TLS 入口）"
    )
    assert any(u.startswith("http://127.0.0.1:18001") for u in urls), (
        "直连候选保持明文（BUG-713 口径）"
    )
    https_ctx = [c for (u, c) in captured if u.startswith("https")]
    assert https_ctx and all(c is ctx for c in https_ctx)


def test_fetch_javascript_passes_ssl_context_to_urlopen(monkeypatch) -> None:
    """BUG-726：https bundle 抓取必须把证书上下文交给 urlopen_direct。"""
    import ssl as ssl_mod

    import local_webpage_access.access as access_mod

    captured: dict[str, object] = {}

    class _Resp:
        status = 200
        headers = {"Content-Type": "application/javascript"}

        def __init__(self) -> None:
            self._body: bytes | None = b'fetch("/api/v1/users")'

        def read(self, _size: int = -1) -> bytes:
            chunk = self._body or b""
            self._body = None
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None, ssl_context=None):
        captured["ssl_context"] = ssl_context
        captured["url"] = req.full_url
        return _Resp()

    monkeypatch.setattr(access_mod, "urlopen_direct", fake_urlopen)
    ctx = ssl_mod.create_default_context()
    body = access_mod._fetch_javascript(
        "https://127.0.0.1:8443/demo/assets/index.js", ssl_context=ctx
    )
    assert body is not None and "/api/v1/users" in body
    assert captured["ssl_context"] is ctx


def test_check_api_paths_forwards_tls_scheme_and_context(monkeypatch) -> None:
    """BUG-726：生产调用点必须把 https scheme、8443 与证书上下文交给 bundle 抓取。"""
    import ssl as ssl_mod

    import local_webpage_access.access as access_mod

    captured: dict[str, object] = {}

    def fake_collect(html, **kwargs):
        captured.update(kwargs)
        return ["/api/v1/users"]

    def fake_http_get(url, *, timeout=3.0, ssl_context=None):
        return access_mod.UrlProbe(url=url, status_code=200, content_length=12, ok=True)

    monkeypatch.setattr(access_mod, "_collect_api_paths", fake_collect)
    monkeypatch.setattr(access_mod, "_http_get", fake_http_get)

    ctx = ssl_mod.create_default_context()
    rep = access_mod.InstanceAccessReport(instance_id="demo")
    html = '<script src="/demo/assets/index.js"></script>'
    access_mod._check_api_paths(
        rep,
        _tls_config(),
        "demo",
        html,
        host_port=18001,
        ssl_context=ctx,
        openapi_methods={},
    )

    assert captured.get("entry_scheme") == "https"
    assert captured.get("ssl_context") is ctx
    assert captured.get("entry_port") == 8443
    assert captured.get("host_port") == 18001


# ---- merged from test_bug944_tls_multi_san.py ----

GUEST_IP = "172.22.148.94"
WINDOWS_IP = "10.180.105.74"
PLAIN_LAN_IP = "192.168.1.50"

_OPENSSL = shutil.which("openssl")
requires_openssl = pytest.mark.skipif(
    _OPENSSL is None, reason="需要 openssl 可执行文件签发多 SAN 入口证书"
)
_E2E_ENV = "LWA_RUN_CADDY_TLS_E2E"


def _tls_config__bug944_tls_multi_san(**overrides) -> Config:
    base = dict(
        staticGateway="caddy",
        staticGatewayPort=8080,
        gatewayTls="internal",
        portPool=PortPool(start=21000, end=21050),
    )
    base.update(overrides)
    return Config(**base)


def _with_alias(ws: Workspace) -> None:
    ws.static_aliases.mkdir(parents=True, exist_ok=True)
    (ws.static_aliases / "demo.conf").write_text(
        "handle_path /demo/* {\n\treverse_proxy 127.0.0.1:18001\n}\n", encoding="utf-8"
    )


def _wsl_nat(monkeypatch: pytest.MonkeyPatch, *, lan_ip: str | None = GUEST_IP) -> None:
    """N10-3 实机快照：guest 172.22.148.94，Windows 局域网 IP 10.180.105.74。"""
    from tests.scripts.test_wsl_network import YI14_OUTPUTS

    # 用模块导入时保存的真实函数构造快照，绕过 autouse 替身且不依赖收集顺序。
    snap = _REAL_COLLECT_WSL_NETWORK_SNAPSHOT(
        platform="wsl",
        guest_ip=GUEST_IP,
        outputs=YI14_OUTPUTS,
        use_cache=False,
    )
    assert snap is not None and snap.host_lan_ip == WINDOWS_IP
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: snap
    )
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda _cfg: lan_ip)


def _no_wsl(monkeypatch: pytest.MonkeyPatch, *, lan_ip: str | None = PLAIN_LAN_IP) -> None:
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: None
    )
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda _cfg: lan_ip)


def _render(ws: Workspace, config: Config | None = None) -> str:
    config = config or _tls_config__bug944_tls_multi_san()
    _with_alias(ws)
    return StaticGateway(ws, config)._assemble_main_config()


def _openssl(*args: str) -> subprocess.CompletedProcess[str]:
    assert _OPENSSL is not None
    return subprocess.run(
        [_OPENSSL, *args], capture_output=True, text=True, encoding="utf-8", timeout=30
    )


def _cert_text(path: Path) -> str:
    proc = _openssl("x509", "-in", str(path), "-noout", "-text")
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _san_ips(path: Path) -> set[str]:
    return set(re.findall(r"IP Address:([0-9A-Fa-f.:]+)", _cert_text(path)))


def _manual_tls_directive(ws: Workspace) -> str:
    cert, key = entry_tls_cert_paths(ws)
    return f"tls {_caddy_quote(cert.as_posix())} {_caddy_quote(key.as_posix())}"


# ---- 渲染口径 ------------------------------------------------------------------


@requires_openssl
def test_wsl_entry_uses_one_certificate_covering_windows_ip(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WSL NAT：别名入口与管理面都改用同一张覆盖回环 / guest / Windows IP 的证书。"""
    _wsl_nat(monkeypatch)
    text = _render(workspace)

    assert "tls internal" not in text, "逐地址 tls internal 会让无 SNI 客户端拿到回环/guest 证书"
    assert text.count(_manual_tls_directive(workspace)) == 2, text
    cert, key = entry_tls_cert_paths(workspace)
    assert cert.is_file() and key.is_file()
    assert key.stat().st_mode & 0o777 == 0o600
    assert _san_ips(cert) == {"127.0.0.1", GUEST_IP, WINDOWS_IP}
    # 站点地址与 bind 语义不变：Windows IP 仍只进 SAN，不让 Caddy 去绑定它
    assert (
        f"https://127.0.0.1:8443, https://{GUEST_IP}:8443, https://{WINDOWS_IP}:8443 {{" in text
    )
    assert f"https://127.0.0.1:9443, https://{GUEST_IP}:9443, https://{WINDOWS_IP}:9443 {{" in text
    assert "\tbind 0.0.0.0" in text


def test_non_wsl_keeps_per_address_tls_internal(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非 WSL：回环与 LAN IP 都是本机地址，按本地地址选证书本就正确，保持不变。"""
    _no_wsl(monkeypatch)
    text = _render(workspace)
    assert text.count("\ttls internal") == 2
    assert "run/tls/entry" not in text
    cert, key = entry_tls_cert_paths(workspace)
    assert not cert.exists() and not key.exists()
    assert not caddy_root_cert_path(workspace).exists(), "非 WSL 不自举 CA，仍由 Caddy 首签时生成"


@requires_openssl
def test_wsl_without_resolvable_lan_ip_still_covers_loopback_and_windows_ip(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """portproxy 以 127.0.0.1 为目标时本地地址是回环——回环名字也必须落在同一张证书上。"""
    _wsl_nat(monkeypatch, lan_ip=None)
    text = _render(workspace)
    assert "tls internal" not in text
    cert, _key = entry_tls_cert_paths(workspace)
    assert _san_ips(cert) == {"127.0.0.1", WINDOWS_IP}
    assert f"https://127.0.0.1:8443, https://{WINDOWS_IP}:8443 {{" in text


# ---- 证书链与扩展 ----------------------------------------------------------------


@requires_openssl
def test_entry_cert_bootstraps_workspace_root_and_verifies(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全新工作区没有 Caddy CA：按 Caddy 的 pki 路径自举 root，叶证书由该 root 直签。"""
    _wsl_nat(monkeypatch)
    assert caddy_root_cert_fingerprint(workspace) is None
    _render(workspace)

    root = caddy_root_cert_path(workspace)
    root_key = root.with_name("root.key")
    assert root.is_file() and root_key.is_file()
    assert root_key.stat().st_mode & 0o777 == 0o600
    assert root.parent.stat().st_mode & 0o777 == 0o700
    assert "CA:TRUE" in _cert_text(root)
    assert caddy_root_cert_fingerprint(workspace) is not None, "lwa ca export 口径不变"

    cert, _key = entry_tls_cert_paths(workspace)
    proc = _openssl("verify", "-CAfile", str(root), str(cert))
    assert proc.returncode == 0, proc.stdout + proc.stderr


@requires_openssl
def test_entry_cert_reuses_existing_root(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已有 CA（Caddy 此前首签生成）时直接用它签，不重建 root——否则客户端已信任的指纹会失效。"""
    _wsl_nat(monkeypatch)
    _render(workspace)
    fingerprint = caddy_root_cert_fingerprint(workspace)
    root = caddy_root_cert_path(workspace)
    before = root.read_bytes()

    cert, _key = entry_tls_cert_paths(workspace)
    cert.unlink()
    _render(workspace)
    assert root.read_bytes() == before
    assert caddy_root_cert_fingerprint(workspace) == fingerprint
    proc = _openssl("verify", "-CAfile", str(root), str(cert))
    assert proc.returncode == 0, proc.stdout + proc.stderr


@requires_openssl
def test_entry_cert_has_server_auth_and_is_not_ca(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """iOS 13+/macOS 10.15+ 要求：SAN 在场、EKU 含 serverAuth、有效期不超过 825 天。"""
    _wsl_nat(monkeypatch)
    _render(workspace)
    cert, _key = entry_tls_cert_paths(workspace)
    text = _cert_text(cert)
    assert "TLS Web Server Authentication" in text
    assert "CA:FALSE" in text
    meta = json.loads(entry_tls_meta_path(workspace).read_text(encoding="utf-8"))
    assert sorted(meta["sans"]) == sorted(["127.0.0.1", GUEST_IP, WINDOWS_IP])
    proc = _openssl("x509", "-in", str(cert), "-noout", "-checkend", str(800 * 86400))
    assert proc.returncode == 0, "有效期应覆盖至少 800 天（避免依赖频繁 reload 续签）"
    proc = _openssl("x509", "-in", str(cert), "-noout", "-checkend", str(826 * 86400))
    assert proc.returncode != 0, "有效期不得超过 825 天"


# ---- 重签与复用 ------------------------------------------------------------------


@requires_openssl
def test_entry_cert_reused_when_sans_unchanged_and_regenerated_when_changed(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wsl_nat(monkeypatch)
    _render(workspace)
    cert, key = entry_tls_cert_paths(workspace)
    cert_before, key_before = cert.read_bytes(), key.read_bytes()

    _render(workspace)
    assert cert.read_bytes() == cert_before and key.read_bytes() == key_before, "SAN 未变不重签"

    # guest IP 漂移（WSL 重启常见）→ SAN 集合变化 → 重签，旧地址不再残留
    _wsl_nat(monkeypatch, lan_ip="172.30.0.7")
    text = _render(workspace)
    assert cert.read_bytes() != cert_before
    assert _san_ips(cert) == {"127.0.0.1", "172.30.0.7", WINDOWS_IP}
    assert "https://172.30.0.7:8443" in text


@requires_openssl
def test_entry_cert_regenerated_when_root_changes(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """root 被替换（指纹变化）后旧叶证书成了孤儿，必须重签。"""
    _wsl_nat(monkeypatch)
    _render(workspace)
    cert, _key = entry_tls_cert_paths(workspace)
    before = cert.read_bytes()

    root = caddy_root_cert_path(workspace)
    root.unlink()
    root.with_name("root.key").unlink()
    _render(workspace)
    assert cert.read_bytes() != before
    proc = _openssl("verify", "-CAfile", str(root), str(cert))
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---- 退化路径 --------------------------------------------------------------------


def test_missing_openssl_falls_back_to_tls_internal_with_warning(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _wsl_nat(monkeypatch)
    monkeypatch.setattr("local_webpage_access.static_gateway._openssl_binary", lambda: None)
    # 管理页/CLI 可先初始化独立日志，确保本测试的告警也传给 pytest 的捕获器。
    monkeypatch.setattr(logging.getLogger("local_webpage_access"), "propagate", True)
    with caplog.at_level(logging.WARNING, logger="local_webpage_access"):
        text = _render(workspace)
    assert text.count("\ttls internal") == 2, "签不出多 SAN 证书时退回旧行为，不让网关起不来"
    assert any("BUG-944" in rec.getMessage() for rec in caplog.records)
    cert, _key = entry_tls_cert_paths(workspace)
    assert not cert.exists()


def test_signing_failure_falls_back_without_partial_files(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """openssl 存在但执行失败：不留半成品证书/密钥，不抛异常。"""
    _wsl_nat(monkeypatch)
    fake = workspace.root / "fake-openssl"
    fake.write_text("#!/bin/sh\necho 'boom' >&2\nexit 3\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway._openssl_binary", lambda: str(fake)
    )
    # 管理页/CLI 可先初始化独立日志，确保本测试的告警也传给 pytest 的捕获器。
    monkeypatch.setattr(logging.getLogger("local_webpage_access"), "propagate", True)
    with caplog.at_level(logging.WARNING, logger="local_webpage_access"):
        text = _render(workspace)
    assert text.count("\ttls internal") == 2
    cert, key = entry_tls_cert_paths(workspace)
    assert not cert.exists() and not key.exists()
    assert not entry_tls_meta_path(workspace).exists()
    assert any("boom" in rec.getMessage() for rec in caplog.records)


# ---- 重签后强制 reload ------------------------------------------------------------


@requires_openssl
def test_reload_forces_when_certificate_renewed_but_caddyfile_unchanged(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只换证书文件、Caddyfile 文本不变时 Caddy 会判「配置未变化」跳过 reload，
    须 ``caddy reload --force``；证书复用时不加，避免无谓重载。"""
    import local_webpage_access.static_gateway as sg

    _wsl_nat(monkeypatch)
    monkeypatch.setenv("LWA_ALLOW_CADDY_ADMIN", "1")
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.admin_address", lambda _ws: "127.0.0.1:2100"
    )
    gateway = StaticGateway(workspace, _tls_config__bug944_tls_multi_san())
    _with_alias(workspace)

    def reload_cmd() -> list[str]:
        calls: list[list[str]] = []

        def fake_run(cmd, **_kw):  # noqa: ANN001
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with monkeypatch.context() as patch:
            patch.setattr(sg.subprocess, "run", fake_run)
            ok, _stderr = gateway._reload_once()
        assert ok and len(calls) == 1
        return calls[0]

    first = gateway._assemble_main_config()
    assert gateway._entry_cert_renewed is True, "首次渲染签发 → 需要强制 reload"
    assert "--force" in reload_cmd()

    second = gateway._assemble_main_config()
    assert second == first
    assert gateway._entry_cert_renewed is False, "证书复用 → 普通 reload"
    assert "--force" not in reload_cmd()


# ---- Caddy 语义 ------------------------------------------------------------------


@requires_openssl
@requires_caddy
def test_caddy_validate_loads_manual_entry_certificate(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``caddy validate`` 真实加载 ``tls <cert> <key>``：PEM 可解析且覆盖全部站点名。"""
    _wsl_nat(monkeypatch)
    text = _render(workspace)
    path = workspace.static_gateway / "Caddyfile"
    path.write_text(text, encoding="utf-8")
    binary = caddy_binary()
    assert binary is not None
    proc = subprocess.run(
        [binary, "validate", "--config", str(path), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        env=caddy_spawn_env(workspace),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---- 真实 Caddy 无 SNI 握手（默认跳过；LWA_RUN_CADDY_TLS_E2E=1 启用）--------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_listening(port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"Caddy 未在 {timeout}s 内监听 127.0.0.1:{port}")


def _wait_file(path: Path, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return
        time.sleep(0.1)
    raise AssertionError(f"{path} 未在 {timeout}s 内生成")


def _handshake_without_sni(port: int, expected_ip: str, cafile: Path) -> None:
    """按 IP 字面量校验证书。CPython 对 IP 字面量不发 SNI，与浏览器 / curl 一致。"""
    context = ssl.create_default_context(cafile=str(cafile))
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname=expected_ip) as tls:
            tls.getpeercert()


def _wait_tls_ready(port: int, expected_ip: str, cafile: Path, timeout: float = 20.0) -> None:
    """等到 Caddy 真能完成握手：``tls internal`` 在启动后异步签发，首批连接会收到
    ``tlsv1 alert internal error``。只对这类非校验错误重试，校验失败立即抛出。"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            _handshake_without_sni(port, expected_ip, cafile)
            return
        except ssl.SSLCertVerificationError:
            raise
        except (ssl.SSLError, OSError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def _legacy_caddyfile(text: str, ws: Workspace) -> str:
    """把修复后的 ``tls <cert> <key>`` 还原成修复前的逐地址 ``tls internal``。"""
    return text.replace(_manual_tls_directive(ws), "tls internal")


requires_e2e = pytest.mark.skipif(
    os.environ.get(_E2E_ENV) != "1", reason=f"真实 Caddy TLS 握手端到端：设置 {_E2E_ENV}=1 启用"
)


class _CaddyRun:
    """在隔离工作区里拉起一个真实 Caddy（独立 admin 端口与 XDG 目录，BUG-121）。"""

    def __init__(self, ws: Workspace, text: str) -> None:
        binary = caddy_binary()
        assert binary is not None
        self.path = ws.static_gateway / "Caddyfile"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")
        self.proc = subprocess.Popen(
            [binary, "run", "--config", str(self.path), "--adapter", "caddyfile"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=caddy_spawn_env(ws),
        )

    def stop(self) -> str:
        self.proc.terminate()
        try:
            out, _ = self.proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            out, _ = self.proc.communicate()
        return (out or b"").decode("utf-8", "replace")


def _e2e_setup(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> tuple[Config, int, int]:
    from local_webpage_access.admin_port import ensure_admin_port

    ensure_admin_port(ws)
    tls_port, manager_tls = free_loopback_ports(2)
    config = _tls_config__bug944_tls_multi_san(gatewayTlsPort=tls_port, managerTlsPort=manager_tls)
    _wsl_nat(monkeypatch)
    return config, tls_port, manager_tls


@requires_e2e
@requires_openssl
@requires_caddy
def test_real_caddy_existing_ca_then_multi_san(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存量部署：Caddy 已用 tls internal 建好 CA。

    阶段一（修复前行为）复现 BUG-944：按本地地址选中回环证书，按 Windows IP 校验
    失败；阶段二用 Caddy 自己的 root 直签多 SAN 证书，三个地址在两个端口都通过。
    """
    config, tls_port, manager_tls = _e2e_setup(workspace, monkeypatch)
    fixed = _render(workspace, config)
    assert "tls internal" not in fixed
    root = caddy_root_cert_path(workspace)
    # 清掉自举产物，让阶段一的 Caddy 像老部署一样自己生成 CA
    shutil.rmtree(root.parents[2], ignore_errors=True)
    cert, _key = entry_tls_cert_paths(workspace)
    cert.unlink()

    legacy = _CaddyRun(workspace, _legacy_caddyfile(fixed, workspace))
    try:
        _wait_listening(manager_tls)
        _wait_file(root)
        _wait_tls_ready(manager_tls, "127.0.0.1", root)
        with pytest.raises(ssl.SSLCertVerificationError, match=re.escape(WINDOWS_IP)):
            _handshake_without_sni(manager_tls, WINDOWS_IP, root)
    finally:
        legacy_log = legacy.stop()
    assert root.is_file(), legacy_log

    fingerprint = caddy_root_cert_fingerprint(workspace)
    fixed = _render(workspace, config)
    assert caddy_root_cert_fingerprint(workspace) == fingerprint, "沿用 Caddy 的 root"
    run = _CaddyRun(workspace, fixed)
    try:
        _wait_listening(manager_tls)
        _wait_listening(tls_port)
        _wait_tls_ready(manager_tls, "127.0.0.1", root)
        for ip in ("127.0.0.1", GUEST_IP, WINDOWS_IP):
            _handshake_without_sni(manager_tls, ip, root)
            _handshake_without_sni(tls_port, ip, root)
    finally:
        run.stop()


@requires_e2e
@requires_openssl
@requires_caddy
def test_real_caddy_adopts_bootstrapped_root(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全新 WSL 工作区：LWA 先自举 root；之后若配置回到 tls internal，Caddy 必须沿用该 root。"""
    config, _tls_port, manager_tls = _e2e_setup(workspace, monkeypatch)
    fixed = _render(workspace, config)
    root = caddy_root_cert_path(workspace)
    fingerprint = caddy_root_cert_fingerprint(workspace)
    assert fingerprint is not None

    run = _CaddyRun(workspace, _legacy_caddyfile(fixed, workspace))
    try:
        _wait_listening(manager_tls)
        _wait_tls_ready(manager_tls, "127.0.0.1", root)
    finally:
        run.stop()
    assert caddy_root_cert_fingerprint(workspace) == fingerprint, "Caddy 不得重建已自举的 root"


# ---- merged from test_bug1025_tailscale_tls.py ----

LAN = "192.168.1.50"
TS4 = "100.101.102.103"
TS6 = "fd7a:115c:a1e0::1234"


_TLS_WSL_TESTS = {
    "test_real_caddy_existing_ca_then_multi_san",
    "test_real_caddy_adopts_bootstrapped_root",
}


@pytest.fixture(autouse=True)
def isolated_network(monkeypatch, request):
    # 两条真实 Caddy TLS 用例使用自己的 WSL NAT 快照与 LAN 地址，不套用本组替身。
    if request.node.name in _TLS_WSL_TESTS:
        # 仅保留真实 WSL/LAN 拓扑；Tailscale 探测仍须隔离，避免访问宿主真实节点状态。
        _tailscale(monkeypatch)
        return
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda _cfg: LAN)
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_kw: None
    )
    _tailscale(monkeypatch)


def _tailscale(monkeypatch, ipv4=None, ipv6=None):
    monkeypatch.setattr(
        "local_webpage_access.tailscale_network.probe_tailscale",
        lambda: {"available": bool(ipv4 or ipv6), "ipv4": ipv4, "ipv6": ipv6},
    )


def _config():
    return Config(staticGateway="caddy", gatewayTls="internal")


def _main(workspace, by_port):
    path = workspace.static_gateway / "Caddyfile"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            StaticGateway._tls_addresses(hosts, port) + " {\n\ttls internal\n}\n"
            for port, hosts in by_port.items()
        ),
        encoding="utf-8",
    )
    return path


def _online(monkeypatch):
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self: True)
    calls = []
    monkeypatch.setattr(StaticGateway, "reload_all", lambda self: calls.append("reload"))
    return calls


@pytest.mark.parametrize("ipv4,ipv6", [(TS4, None), (None, TS6), (TS4, TS6)])
def test_tls_render_covers_local_tailscale_on_both_origins(workspace, monkeypatch, ipv4, ipv6):
    _tailscale(monkeypatch, ipv4, ipv6)
    workspace.static_aliases.mkdir(parents=True, exist_ok=True)
    (workspace.static_aliases / "demo.conf").write_text("handle /demo {\n\trespond 200\n}\n")
    text = StaticGateway(workspace, _config())._assemble_main_config()
    for ip in filter(None, (ipv4, ipv6)):
        host = f"[{ip}]" if ":" in ip else ip
        for port in (8443, 9443):
            assert f"https://{host}:{port}" in text
    assert f"https://{LAN}:8443" in text
    assert "https://127.0.0.1:9443" in text


def test_no_tailscale_keeps_lan_and_loopback(workspace):
    assert StaticGateway(workspace, _config())._tls_hosts() == (["127.0.0.1", LAN], False)


def test_duplicate_tailscale_and_lan_only_appears_once(workspace, monkeypatch):
    _tailscale(monkeypatch, LAN)
    hosts, _ = StaticGateway(workspace, _config())._tls_hosts()
    assert hosts.count(LAN) == 1


@pytest.mark.parametrize("port", [8443, 9443])
def test_refresh_adds_missing_tailscale_even_when_lan_unchanged(workspace, monkeypatch, port):
    _tailscale(monkeypatch, TS4, TS6)
    _main(workspace, {port: ["127.0.0.1", LAN]})
    calls = _online(monkeypatch)
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (True, None)
    assert calls == ["reload"]


def test_refresh_with_current_tailscale_is_idempotent(workspace, monkeypatch):
    _tailscale(monkeypatch, TS4, TS6)
    hosts = ["127.0.0.1", LAN, TS4, TS6]
    _main(workspace, {8443: hosts, 9443: hosts})
    calls = _online(monkeypatch)
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (False, None)
    assert calls == []


def test_refresh_replaces_old_tailscale_address(workspace, monkeypatch):
    _tailscale(monkeypatch, TS4)
    _main(workspace, {8443: ["127.0.0.1", LAN, "100.111.112.113"]})
    calls = _online(monkeypatch)
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (True, None)
    assert calls == ["reload"]


def test_refresh_removes_disconnected_tailscale(workspace, monkeypatch):
    _main(workspace, {8443: ["127.0.0.1", LAN, TS4]})
    calls = _online(monkeypatch)
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (True, None)
    assert calls == ["reload"]


def test_refresh_does_not_start_offline_gateway(workspace, monkeypatch):
    _tailscale(monkeypatch, TS4)
    _main(workspace, {8443: ["127.0.0.1", LAN]})
    calls = _online(monkeypatch)
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self: False)
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (False, None)
    assert calls == []


def test_refresh_preserves_wsl_extra_host_without_reload_loop(workspace, monkeypatch):
    _tailscale(monkeypatch, TS4)
    monkeypatch.setattr(StaticGateway, "_wsl_tls_extra_ip", lambda self: "192.168.1.60")
    hosts = ["127.0.0.1", LAN, "192.168.1.60", TS4]
    _main(workspace, {8443: hosts, 9443: hosts})
    calls = _online(monkeypatch)
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (False, None)
    assert calls == []


def test_failed_lan_probe_preserves_last_trusted_tls_hosts(workspace, monkeypatch):
    _tailscale(monkeypatch, TS4)
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda _cfg: None)
    path = _main(workspace, {8443: ["127.0.0.1", LAN, TS4]})
    before = path.read_bytes()
    calls = _online(monkeypatch)
    assert sync_caddy_tls_bind(workspace, _config(), None) == (False, None)
    assert calls == []
    assert path.read_bytes() == before


def test_wsl_explicit_bind_also_listens_on_ipv6(workspace, monkeypatch):
    _tailscale(monkeypatch, TS4, TS6)
    monkeypatch.setattr(StaticGateway, "_wsl_tls_extra_ip", lambda self: "192.168.1.60")
    monkeypatch.setattr(StaticGateway, "_tls_directive", lambda self, hosts, foreign: "tls internal")
    text = "\n".join(StaticGateway(workspace, _config())._tls_blocks([]))
    assert "bind 0.0.0.0 [::]" in text


@requires_caddy
def test_real_caddy_adapt_covers_tailscale_certificate_and_routes(workspace, monkeypatch):
    _tailscale(monkeypatch, TS4, TS6)
    workspace.static_aliases.mkdir(parents=True, exist_ok=True)
    (workspace.static_aliases / "demo.conf").write_text("handle /demo {\n\trespond 200\n}\n")
    text = StaticGateway(workspace, _config())._assemble_main_config()
    adapted = adapt_caddyfile_text(text, workspace.static_gateway)
    policies = adapted["apps"]["tls"]["automation"]["policies"]
    subjects = {subject for p in policies for subject in p["subjects"]}
    assert {TS4, TS6, LAN, "127.0.0.1"} <= subjects
    for host in (TS4, TS6, LAN, "127.0.0.1"):
        assert simulate_request(adapted, "/demo", host=host, port=8443).status == 200
        assert simulate_request(adapted, "/absent", host=host, port=8443).status == 404
        result = simulate_request(adapted, "/", host=host, port=9443)
        assert result.kind == "reverse_proxy"
        assert result.upstreams == ("127.0.0.1:17800",)


def test_refresh_network_entries_preserves_tls_config_when_lan_probe_fails(
    workspace, registry, monkeypatch
):
    from local_webpage_access.access import refresh_network_entries

    _tailscale(monkeypatch, TS4)
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda _cfg: None)
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda _cfg: None)
    path = _main(workspace, {8443: ["127.0.0.1", LAN, TS4]})
    before = path.read_bytes()
    calls = _online(monkeypatch)
    result = refresh_network_entries(workspace, _config(), registry)
    assert result.lan_ip is None
    assert result.refreshed == []
    assert result.caddy_reloaded is False
    assert calls == []
    assert path.read_bytes() == before


def test_render_without_lan_still_covers_tailscale(workspace, monkeypatch):
    _tailscale(monkeypatch, TS4)
    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda _cfg: None)
    hosts, _ = StaticGateway(workspace, _config())._tls_hosts()
    assert hosts == ["127.0.0.1", TS4]


def test_repeated_sync_uses_one_tailscale_probe(workspace, monkeypatch):
    from local_webpage_access import tailscale_network as ts

    probes = []

    def probe():
        probes.append(True)
        return {"available": True, "ipv4": TS4, "ipv6": None}

    monkeypatch.setattr(ts, "probe_tailscale", probe)
    hosts = ["127.0.0.1", LAN, TS4]
    _main(workspace, {8443: hosts, 9443: hosts})
    calls = _online(monkeypatch)
    for _ in range(3):
        assert sync_caddy_tls_bind(workspace, _config(), LAN) == (False, None)
    assert len(probes) == 1
    assert calls == []


@pytest.mark.parametrize("reason", ["timeout", "probe_failed", "command_failed"])
def test_uncertain_tailscale_probe_does_not_delete_working_tls_hosts(
    workspace, monkeypatch, reason
):
    monkeypatch.setattr(
        "local_webpage_access.tailscale_network.probe_tailscale",
        lambda: {"available": False, "state": "unavailable", "reason": reason},
    )
    _main(workspace, {8443: ["127.0.0.1", LAN, TS4]})
    calls = _online(monkeypatch)
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (False, None)
    assert calls == []


def test_tls_snapshot_expires_and_distinguishes_uncertain_from_disconnected(monkeypatch):
    from local_webpage_access import tailscale_network as ts

    now = [0.0]
    results = iter(
        [
            {"available": True, "ipv4": TS4},
            {"available": False, "state": "unavailable", "reason": "timeout"},
            {"available": False, "state": "Stopped", "reason": "not_connected"},
        ]
    )
    monkeypatch.setattr(ts.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ts, "probe_tailscale", lambda: next(results))
    first = ts.cached_tls_snapshot()
    first["ipv4"] = "100.111.112.113"
    now[0] = 29.9
    assert ts.cached_tls_snapshot()["ipv4"] == TS4
    now[0] = 30.0
    uncertain = ts.cached_tls_snapshot()
    assert uncertain["available"] is True
    assert uncertain["ipv4"] == TS4
    assert uncertain["reason"] == "timeout"
    now[0] = 60.0
    assert ts.cached_tls_snapshot()["available"] is False
    assert ts.cached_tls_snapshot().get("ipv4") is None


@pytest.mark.parametrize("has_tailscale", [False, True])
def test_uncertain_tailscale_preserves_names_while_healing_changed_lan(
    workspace, monkeypatch, has_tailscale
):
    from local_webpage_access.tailscale_network import _unavailable

    old_lan = "192.168.1.40"
    hosts = ["127.0.0.1", old_lan] + ([TS4] if has_tailscale else [])
    path = _main(workspace, {9443: hosts})
    monkeypatch.setattr(
        "local_webpage_access.tailscale_network.probe_tailscale",
        lambda: _unavailable("unavailable", "command_failed"),
    )
    calls = _online(monkeypatch)

    def reload(self):
        calls.append("reload")
        path.write_text(self._assemble_main_config(), encoding="utf-8")

    monkeypatch.setattr(StaticGateway, "reload_all", reload)
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (True, None)
    text = path.read_text()
    assert f"https://{LAN}:9443" in text
    assert f"https://{old_lan}:9443" in text
    if has_tailscale:
        assert f"https://{TS4}:9443" in text
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (False, None)
    assert calls == ["reload"]


def test_tls_snapshot_serializes_concurrent_probes(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from local_webpage_access import tailscale_network as ts

    entered = threading.Event()
    release = threading.Event()
    probes = []

    def probe():
        probes.append(True)
        entered.set()
        assert release.wait(3)
        return {"available": True, "ipv4": TS4}

    monkeypatch.setattr(ts, "probe_tailscale", probe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(ts.cached_tls_snapshot)
        assert entered.wait(3)
        two = pool.submit(ts.cached_tls_snapshot)
        release.set()
        assert one.result(timeout=3) == two.result(timeout=3)
    assert len(probes) == 1


@requires_openssl
@requires_caddy
def test_wsl_certificate_and_dual_stack_listener_cover_tailscale(workspace, monkeypatch):
    from local_webpage_access.static_gateway import entry_tls_cert_paths

    _tailscale(monkeypatch, TS4, TS6)
    extra = "192.168.1.60"
    monkeypatch.setattr(StaticGateway, "_wsl_tls_extra_ip", lambda self: extra)
    text = StaticGateway(workspace, _config())._assemble_main_config()
    cert, _key = entry_tls_cert_paths(workspace)
    assert {str(ipaddress.ip_address(v)) for v in _san_ips(cert)} == {
        "127.0.0.1", LAN, extra, TS4, TS6
    }
    adapted = adapt_caddyfile_text(text, workspace.static_gateway)
    listeners = {
        address
        for server in adapted["apps"]["http"]["servers"].values()
        for address in server["listen"]
    }
    assert "0.0.0.0:9443" in listeners
    assert "[::]:9443" in listeners


def test_control_plane_blip_keeps_tailscale_tls_hosts(workspace, monkeypatch):
    """Running 但 Self.Online=false（控制面抖动）按未知处理：不摘 Tailscale 主机、不 reload。"""
    from local_webpage_access import tailscale_network as ts

    monkeypatch.setattr(
        ts, "probe_tailscale", lambda: ts._unavailable("Running", "control_offline")
    )
    _main(workspace, {8443: ["127.0.0.1", LAN, TS4], 9443: ["127.0.0.1", LAN, TS4]})
    calls = _online(monkeypatch)
    assert sync_caddy_tls_bind(workspace, _config(), LAN) == (False, None)
    assert calls == []


def test_control_plane_blip_does_not_keep_old_benchmark_host(workspace, monkeypatch):
    from local_webpage_access import tailscale_network as ts

    monkeypatch.setattr(
        ts, "probe_tailscale", lambda: ts._unavailable("Running", "control_offline")
    )
    previous_hosts = ["127.0.0.1", LAN, TS4, "198.18.0.1"]
    _main(workspace, {8443: previous_hosts, 9443: previous_hosts})
    hosts, _ = StaticGateway(workspace, _config())._tls_hosts(lan_ip=LAN)
    assert TS4 in hosts
    assert "198.18.0.1" not in hosts


# ---- merged from test_bug1022_certificate_recovery.py ----

NAMES = ("key.pem", "cert.pem", "meta.json")
OLD_SANS = ["127.0.0.1", "192.168.1.50"]
NEW_SANS = ["127.0.0.1", "192.168.1.51"]
requires_openssl__bug1022_certificate_recovery = pytest.mark.skipif(shutil.which("openssl") is None, reason="需要 openssl")


def test_certificate_flush_uses_writable_file_handles(tmp_path, monkeypatch):
    """Windows 的 FlushFileBuffers 要求可写句柄，在其他平台模拟此约束。"""
    replacements = []
    for name in NAMES:
        source, destination = tmp_path / f"{name}.new", tmp_path / name
        source.write_text(f"new-{name}")
        replacements.append((source, destination))
    original_fsync = os.fsync

    def require_writable(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.write(fd, b"")
        original_fsync(fd)

    monkeypatch.setattr(gateway.os, "fsync", require_writable)
    gateway._replace_entry_certificate_files(replacements)
    assert [dst.read_text() for _, dst in replacements] == [f"new-{name}" for name in NAMES]


def test_certificate_lock_is_reentrant_without_releasing_outer_lock(workspace, monkeypatch):
    monkeypatch.setattr(gateway, "_ENTRY_LOCK_TIMEOUT", 0.02)
    with gateway._entry_tls_lock(workspace):
        with gateway._entry_tls_lock(workspace):
            pass
        fd = os.open(gateway.entry_tls_dir(workspace) / ".lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                try_acquire_exclusive(fd)
        finally:
            os.close(fd)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("error_type", [KeyboardInterrupt, SystemExit])
def test_certificate_interrupt_restores_whole_group(tmp_path, monkeypatch, name, error_type):
    replacements = []
    for item in NAMES:
        destination, source = tmp_path / item, tmp_path / f"{item}.new"
        destination.write_text(f"old-{item}")
        source.write_text(f"new-{item}")
        replacements.append((source, destination))
    failure = error_type("certificate interrupted")
    original_replace = os.replace
    interrupted = False

    def interrupt_after_replace(src, dst):
        nonlocal interrupted
        original_replace(src, dst)
        if Path(src).name == f"{name}.new" and not interrupted:
            interrupted = True
            raise failure

    monkeypatch.setattr(gateway.os, "replace", interrupt_after_replace)
    with pytest.raises(error_type) as caught:
        gateway._replace_entry_certificate_files(replacements)
    assert caught.value is failure
    assert [dst.read_text() for _, dst in replacements] == [f"old-{item}" for item in NAMES]


def _snapshot(workspace):
    directory = gateway.entry_tls_dir(workspace)
    return {name: (directory / name).read_bytes() for name in NAMES}


def _check_material(workspace, sans):
    """真实解析证书与私钥，不能只依赖 meta 判断成功。"""
    cert, key = gateway.entry_tls_cert_paths(workspace)

    def openssl(*args):
        result = subprocess.run(
            [shutil.which("openssl"), *map(str, args)], capture_output=True, timeout=10
        )
        assert result.returncode == 0, result.stderr.decode()
        return result.stdout

    assert openssl("x509", "-in", cert, "-pubkey", "-noout") == openssl(
        "pkey", "-in", key, "-pubout"
    )
    openssl("verify", "-CAfile", gateway.caddy_root_cert_path(workspace), cert)
    meta = json.loads(gateway.entry_tls_meta_path(workspace).read_text())
    assert meta["sans"] == sorted(sans)
    assert meta["rootFingerprint"] == gateway.caddy_root_cert_fingerprint(workspace)
    decoded = ssl._ssl._test_decode_cert(str(cert))
    assert {value for kind, value in decoded["subjectAltName"] if kind == "IP Address"} == set(sans)
    if os.name != "nt":
        assert key.stat().st_mode & 0o777 == 0o600
    assert not (gateway.entry_tls_dir(workspace) / ".certificate-transaction.json").exists()


_CRASH_SIGNING = """
import os, sys
from pathlib import Path
from local_webpage_access import static_gateway as gateway
from local_webpage_access.paths import Workspace
ws = Workspace(Path(sys.argv[1]))
destination = gateway.entry_tls_dir(ws) / sys.argv[2]
original_replace = os.replace
original_unlink = Path.unlink
def crash_after_commit(path, *args, **kwargs):
    original_unlink(path, *args, **kwargs)
    if str(sys.argv[2]) == 'commit' and path.name == '.certificate-transaction.json':
        os._exit(73)
def crash_after_replace(src, dst):
    original_replace(src, dst)
    if Path(dst) == destination:
        os._exit(73)
gateway.os.replace = crash_after_replace
Path.unlink = crash_after_commit
gateway.ensure_entry_tls_cert(ws, ['127.0.0.1', '192.168.1.51'])
raise SystemExit('未触发预期中断点')
"""


def _crash_signing(workspace, name):
    env = dict(os.environ, PYTHONPATH=str(Path(gateway.__file__).parents[1]))
    result = subprocess.run(
        [sys.executable, "-c", _CRASH_SIGNING, str(workspace.root), name],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 73, result.stdout + result.stderr


@requires_openssl__bug1022_certificate_recovery
@pytest.mark.parametrize("name", (*NAMES, ".certificate-transaction.json"))
def test_next_reader_recovers_after_process_exit(workspace, name):
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    before = _snapshot(workspace)
    _crash_signing(workspace, name)

    journal = gateway.entry_tls_dir(workspace) / ".certificate-transaction.json"
    assert journal.is_file()
    if os.name != "nt":
        assert journal.stat().st_mode & 0o777 == 0o600

    # 强制退出不会执行 except/finally；恢复必须依赖磁盘，而非上个进程内的状态。
    material = gateway.ensure_entry_tls_cert(workspace, OLD_SANS)
    assert material is not None
    assert _snapshot(workspace) == before
    assert material.renewed, "恢复文件后也应强制 Caddy 重新加载"
    _check_material(workspace, OLD_SANS)


@requires_openssl__bug1022_certificate_recovery
@pytest.mark.parametrize("name", NAMES)
def test_first_issuance_recovers_after_process_exit(workspace, name):
    _crash_signing(workspace, name)
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    _check_material(workspace, OLD_SANS)


@requires_openssl__bug1022_certificate_recovery
@pytest.mark.parametrize("name", NAMES)
def test_recovery_can_itself_be_interrupted(workspace, name):
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    before = _snapshot(workspace)
    _crash_signing(workspace, "meta.json")
    _crash_signing(workspace, name)
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    assert _snapshot(workspace) == before
    _check_material(workspace, OLD_SANS)


@requires_openssl__bug1022_certificate_recovery
def test_recovery_failure_preserves_journal_for_retry(workspace, monkeypatch):
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    before = _snapshot(workspace)
    _crash_signing(workspace, "cert.pem")
    original_replace = os.replace

    def fail_recovery(src, dst):
        if Path(dst).name == "key.pem":
            raise OSError("recovery unavailable")
        return original_replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(gateway.os, "replace", fail_recovery)
        assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is None
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    assert _snapshot(workspace) == before
    _check_material(workspace, OLD_SANS)


@requires_openssl__bug1022_certificate_recovery
def test_recovery_runs_even_without_openssl(workspace, monkeypatch):
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    before = _snapshot(workspace)
    _crash_signing(workspace, "key.pem")
    monkeypatch.setattr(gateway, "_openssl_binary", lambda: None)
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is None
    assert _snapshot(workspace) == before


@requires_openssl__bug1022_certificate_recovery
def test_successful_commit_is_not_rolled_back_on_next_read(workspace):
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    old = _snapshot(workspace)
    assert gateway.ensure_entry_tls_cert(workspace, NEW_SANS) is not None
    committed = _snapshot(workspace)
    assert committed != old
    material = gateway.ensure_entry_tls_cert(workspace, NEW_SANS)
    assert material is not None and not material.renewed
    assert _snapshot(workspace) == committed
    _check_material(workspace, NEW_SANS)


@requires_openssl__bug1022_certificate_recovery
def test_exit_after_commit_keeps_complete_new_generation(workspace):
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    old = _snapshot(workspace)
    _crash_signing(workspace, "commit")
    committed = _snapshot(workspace)
    assert committed != old
    material = gateway.ensure_entry_tls_cert(workspace, NEW_SANS)
    assert material is not None and not material.renewed
    assert _snapshot(workspace) == committed
    _check_material(workspace, NEW_SANS)


@pytest.mark.parametrize("recovery_error", [OSError, SystemExit])
def test_interrupted_rollback_keeps_journal_and_original_exception(
    tmp_path, monkeypatch, recovery_error,
):
    replacements = []
    for name in NAMES:
        destination, source = tmp_path / name, tmp_path / f"{name}.new"
        destination.write_text(f"old-{name}")
        source.write_text(f"new-{name}")
        replacements.append((source, destination))
    failure = KeyboardInterrupt("original interruption")
    original_replace = os.replace
    interrupted = False

    def interrupt_both(src, dst):
        nonlocal interrupted
        if interrupted and Path(dst).name in NAMES:
            raise recovery_error("rollback unavailable")
        original_replace(src, dst)
        if Path(src).name == "key.pem.new":
            interrupted = True
            raise failure

    with monkeypatch.context() as patch:
        patch.setattr(gateway.os, "replace", interrupt_both)
        with pytest.raises(KeyboardInterrupt) as caught:
            gateway._replace_entry_certificate_files(replacements)
        assert caught.value is failure
    assert (tmp_path / ".certificate-transaction.json").is_file()
    assert gateway._recover_entry_certificate_files(tmp_path)
    assert [dst.read_text() for _, dst in replacements] == [f"old-{name}" for name in NAMES]


@requires_openssl__bug1022_certificate_recovery
@pytest.mark.parametrize("content", ["{", '{"version":1,"files":{"../key.pem":null}}'])
def test_invalid_journal_is_retained_and_never_reuses_certificates(workspace, content):
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    before = _snapshot(workspace)
    journal = gateway.entry_tls_dir(workspace) / ".certificate-transaction.json"
    journal.write_text(content)
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is None
    assert journal.read_text() == content
    assert _snapshot(workspace) == before


@requires_openssl__bug1022_certificate_recovery
@pytest.mark.parametrize("operation", ["start", "reload"])
@pytest.mark.parametrize("recovery_fails", [False, True])
def test_caddy_load_recovers_and_holds_certificate_lock(
    workspace, monkeypatch, operation, recovery_fails,
):
    assert gateway.ensure_entry_tls_cert(workspace, OLD_SANS) is not None
    before = _snapshot(workspace)
    _crash_signing(workspace, "key.pem")
    instance = gateway.StaticGateway(workspace, Config(staticGateway="caddy"))
    main = instance.main_config_path()
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text("{\n admin 127.0.0.1:2019\n}\n")
    monkeypatch.setattr(gateway, "_refuse_caddy_admin_in_pytest", lambda action: None)
    monkeypatch.setattr(gateway, "ensure_admin_port", lambda ws: gateway.LEGACY_ADMIN_PORT)
    called = []

    def check_caddy_load(*args, **kwargs):
        called.append(args)
        assert not recovery_fails, "恢复失败时不能让 Caddy 读取混合文件"
        assert _snapshot(workspace) == before
        fd = os.open(gateway.entry_tls_dir(workspace) / ".lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                try_acquire_exclusive(fd)
        finally:
            os.close(fd)
        if operation == "start":
            raise OSError("测试阻止真实启动")
        assert "--force" in args[0]
        return subprocess.CompletedProcess(args[0], 0, b"", b"")

    if recovery_fails:
        original_replace = os.replace

        def fail_recovery(src, dst):
            if Path(dst).name == "key.pem":
                raise OSError("recovery unavailable")
            return original_replace(src, dst)

        monkeypatch.setattr(gateway.os, "replace", fail_recovery)
    if operation == "start":
        monkeypatch.setattr(gateway.subprocess, "Popen", check_caddy_load)
        assert instance.caddy_start() is False
    else:
        monkeypatch.setattr(gateway.subprocess, "run", check_caddy_load)
        ok, _ = instance._reload_once()
        assert ok is not recovery_fails
    assert bool(called) is not recovery_fails
