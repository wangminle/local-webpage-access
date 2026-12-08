"""访问地址刷新与可用性复核测试（建议 B/C/E/I，gateway-switch-access-review）。

覆盖：
* :func:`refresh_network_entries`（G1）—— LAN IP 变化后重算 lanUrl/routeUrl、
  漂移检测、保留 hostPort/别名、幂等。
* :func:`review_access`（G2/G5）—— 回环探活、lanUrl 漂移、IMP-023 空 200 子资源。
* :func:`maybe_rebuild_after_review`（G6）—— 默认只提示；``--rebuild-if-needed``
  仅对 IMP-023 命中实例调用 rebuild。
* 切换事务（建议 A）—— ``enable()`` 停活 builtin、``stop_all_builtin`` 清孤儿。
"""

from __future__ import annotations

import http.server
import json
import sys
import socketserver
import threading
import time
from pathlib import Path

import pytest

from local_webpage_access.access import (
    _collect_api_paths,
    _extract_api_paths,
    _extract_js_bundle_paths,
    _fetch_text,
    _http_get,
    format_rebuild_advice,
    format_review_report,
    instance_still_has_imp023,
    instances_needing_rebuild,
    maybe_rebuild_after_review,
    refresh_network_entries,
    review_access,
)
from local_webpage_access import access as access_mod
from local_webpage_access.models import DesiredState, InstanceManifest, Status


# ---- 工具：构造静态实例 manifest --------------------------------------------


def _seed_static(
    workspace,
    registry,
    iid: str = "demo",
    *,
    host_port: int = 21000,
    lan_url: str | None = "http://10.0.0.99:21000",
    route_host: str | None = None,
    route_url: str | None = None,
    container: bool = False,
):
    """种入一个 static（默认）或 container 实例（含 manifest + registry 行）。"""
    from local_webpage_access.models import (
        ContainerConfig,
        InstanceManifest,
        Kind,
        NetworkConfig,
        RouteMode,
        Runtime,
        ServingMode,
        StaticConfig,
        Status,
        DesiredState,
        ResourceProfile,
    )

    workspace.ensure_app_dirs(iid)
    route_mode = RouteMode.NAME.value if route_host else RouteMode.PORT.value
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.NODE if container else Kind.STATIC,
        runtime=Runtime.DOCKER_COMPOSE if container else Runtime.SHARED_STATIC,
        servingMode=ServingMode.CONTAINER if container else ServingMode.SHARED_STATIC,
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
        container=(
            ContainerConfig(
                projectName=iid,
                composePath="docker/compose.yaml",
                dockerfilePath="docker/Dockerfile",
                hostPort=host_port,
                internalPort=host_port,
                routeMode=route_mode,
                routeHost=route_host,
            )
            if container
            else None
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
    registry.upsert_static_site(
        iid,
        {
            "root": "public",
            "gateway": "caddy",
            "routeMode": (RouteMode.NAME.value if route_host else RouteMode.PORT.value),
            "hostPort": host_port,
            "routeHost": route_host,
            "enabled": True,
        },
    )
    return manifest


# ---- refresh_network_entries（G1）------------------------------------------


def test_refresh_rewrites_lanurl_on_drift(workspace, registry, config, monkeypatch):
    """LAN IP 变化后 refresh 重写 lanUrl 并报告漂移。"""
    _seed_static(workspace, registry, "demo", host_port=21000, lan_url="http://10.0.0.99:21000")
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")

    report = refresh_network_entries(workspace, config, registry)

    assert report.lan_ip == "192.168.1.50"
    assert len(report.refreshed) == 1
    item = report.refreshed[0]
    assert item.instance_id == "demo"
    assert item.drifted is True
    assert item.old_host == "10.0.0.99"
    assert item.new_host == "192.168.1.50"
    assert item.lan_url == "http://192.168.1.50:21000"

    # manifest 已落盘
    from local_webpage_access.models import InstanceManifest

    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.network.lanUrl == "http://192.168.1.50:21000"
    # hostPort 保留
    assert saved.static.hostPort == 21000


def test_refresh_serializes_with_instance_settings_writer(workspace, registry, config, monkeypatch):
    from local_webpage_access.lifecycle import instance_lock

    manifest = _seed_static(workspace, registry, "demo", host_port=21000)
    manifest.buildEnv = {"OLD": "1"}
    manifest.save(workspace.app_manifest_path("demo"))
    original_load = InstanceManifest.load
    read_event = threading.Event()
    finish_event = threading.Event()
    writer_started = threading.Event()
    blocked = threading.Event()

    def slow_load(path):
        loaded = original_load(path)
        if threading.current_thread().name == "refresh" and not blocked.is_set():
            blocked.set()
            read_event.set()
            finish_event.wait(5)
        return loaded

    def write_latest():
        writer_started.set()
        with instance_lock(workspace, "demo"):
            latest = original_load(workspace.app_manifest_path("demo"))
            latest.buildEnv = {"NEW": "1"}
            latest.save(workspace.app_manifest_path("demo"))

    monkeypatch.setattr(InstanceManifest, "load", slow_load)
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    refresh = threading.Thread(
        target=refresh_network_entries,
        args=(workspace, config, registry),
        name="refresh",
    )
    refresh.start()
    assert read_event.wait(2)
    writer = threading.Thread(target=write_latest, name="settings-writer")
    writer.start()
    assert writer_started.wait(1)
    finish_event.set()
    refresh.join(timeout=3)
    writer.join(timeout=3)
    assert not refresh.is_alive() and not writer.is_alive()
    assert InstanceManifest.load(workspace.app_manifest_path("demo")).buildEnv == {"NEW": "1"}


def test_refresh_preserves_path_alias_and_routeurl(workspace, registry, config, monkeypatch):
    """刷新保留 pathAlias，并按当前 LAN IP 重算 routeUrl。"""
    _seed_static(
        workspace,
        registry,
        "vp",
        host_port=21001,
        lan_url="http://10.0.0.99:21001",
        route_host="voiceprint",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")

    report = refresh_network_entries(workspace, config, registry)
    item = report.refreshed[0]
    assert item.route_url == "http://192.168.1.50:8080/voiceprint/"

    from local_webpage_access.models import InstanceManifest

    saved = InstanceManifest.load(workspace.app_manifest_path("vp"))
    assert saved.static.routeHost == "voiceprint"  # 别名保留
    assert saved.network.routeUrl == "http://192.168.1.50:8080/voiceprint/"


def test_refresh_preserves_network_extra_fields(workspace, registry, config, monkeypatch) -> None:
    """BUG-365：refresh 只更新地址字段，不得抹掉 NetworkConfig extra=allow 的扩展键。"""
    _seed_static(
        workspace,
        registry,
        "demo",
        host_port=21000,
        lan_url="http://10.0.0.99:21000",
    )
    from local_webpage_access.models import InstanceManifest, NetworkConfig

    manifest_path = workspace.app_manifest_path("demo")
    manifest = InstanceManifest.load(manifest_path)
    manifest.network = NetworkConfig(
        lanUrl=manifest.network.lanUrl if manifest.network else "",
        customMeta={"source": "skill"},
    )
    manifest.save(manifest_path)

    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    refresh_network_entries(workspace, config, registry)

    saved = InstanceManifest.load(manifest_path)
    assert saved.network.lanUrl == "http://192.168.1.50:21000"
    assert saved.network.customMeta == {"source": "skill"}


def test_refresh_ignores_stale_routehost_when_port_mode(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-109：routeMode=port 时残留 routeHost 不得被 refresh 写回别名模式。"""
    from local_webpage_access.access import _extract_host_port_alias
    from local_webpage_access.models import (
        ContainerConfig,
        DesiredState,
        InstanceManifest,
        Kind,
        NetworkConfig,
        ResourceProfile,
        RouteMode,
        Runtime,
        ServingMode,
        StaticConfig,
        Status,
    )

    iid = "ctr"
    workspace.ensure_app_dirs(iid)
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.NODE,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        # 残留 static.routeHost，但容器与 network 均为 port 模式
        static=StaticConfig(
            root="public",
            routeMode=RouteMode.PORT.value,
            routeHost="stale-alias",
        ),
        container=ContainerConfig(
            projectName="ctr",
            composePath="compose.yml",
            dockerfilePath="Dockerfile",
            hostPort=21001,
            internalPort=3000,
            routeMode=RouteMode.PORT.value,
            routeHost=None,
        ),
        network=NetworkConfig(
            hostPort=21001,
            internalPort=3000,
            routeMode=RouteMode.PORT.value,
            routeHost=None,
            routeUrl=None,
            lanUrl="http://10.0.0.99:21001",
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)

    # review 仍应看到残留别名（I2）；refresh 不得持久化
    _hp, review_alias, _ip = _extract_host_port_alias(manifest, for_review=True)
    assert review_alias == "stale-alias"
    _hp2, active_alias, _ip2 = _extract_host_port_alias(manifest, for_review=False)
    assert active_alias is None

    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    report = refresh_network_entries(workspace, config, registry)
    assert report.refreshed[0].route_url is None

    saved = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert saved.network.routeMode == RouteMode.PORT.value
    assert saved.network.routeHost is None
    assert saved.network.routeUrl is None
    assert saved.network.lanUrl == "http://192.168.1.50:21001"
    # 磁盘残留 static.routeHost 可保留（未主动清理），但不得升格 network
    assert saved.static.routeHost == "stale-alias"


def test_refresh_is_idempotent_when_no_drift(workspace, registry, config, monkeypatch):
    """地址未漂移时刷新幂等，drifted_count=0。"""
    _seed_static(workspace, registry, "demo", host_port=21000, lan_url="http://192.168.1.50:21000")
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")

    report = refresh_network_entries(workspace, config, registry)
    assert report.drifted_count == 0
    assert report.refreshed[0].drifted is False


def test_refresh_skips_instance_without_hostport(workspace, registry, config, monkeypatch):
    """无 hostPort 的实例被跳过，不报错。"""
    from local_webpage_access.models import (
        InstanceManifest,
        Kind,
        Runtime,
        ServingMode,
        Status,
        DesiredState,
    )

    workspace.ensure_app_dirs("noport")
    manifest = InstanceManifest(
        id="noport",
        name="noport",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        status=Status.PENDING,
        desiredState=DesiredState.STOPPED,
    )
    manifest.save(workspace.app_manifest_path("noport"))
    registry.upsert_from_manifest(manifest)
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")

    report = refresh_network_entries(workspace, config, registry)
    assert "noport" in report.skipped
    assert report.lock_skipped == []


def test_refresh_classifies_real_instance_lock_contention(
    workspace, registry, config, monkeypatch
):
    from local_webpage_access.lifecycle import instance_lock

    _seed_static(workspace, registry, "busy", host_port=21000)
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    with instance_lock(workspace, "busy"):
        report = refresh_network_entries(workspace, config, registry)

    assert report.skipped == ["busy"]
    assert report.lock_skipped == ["busy"]
    assert report.to_dict()["lockSkipped"] == ["busy"]


def _tls_config(config):
    """issue #44：TLS 站点块按 LAN IP 绑定，刷新后必须能重载 Caddy。"""
    config.gatewayTls = "internal"
    config.staticGateway = "caddy"
    return config


def _write_caddyfile(workspace, text: str) -> None:
    path = workspace.static_gateway / "Caddyfile"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _patch_caddy_reload(monkeypatch):
    """挡住真实 caddy reload / admin 探测，只记录是否被调用。"""
    from local_webpage_access.static_gateway import StaticGateway

    calls: list[str] = []

    def reload_all(self) -> None:
        calls.append("reload")

    def admin_alive(self, **kwargs) -> bool:
        return True

    def detect_backend(self) -> str:
        return "caddy"

    monkeypatch.setattr(StaticGateway, "reload_all", reload_all)
    monkeypatch.setattr(StaticGateway, "_admin_alive", admin_alive)
    monkeypatch.setattr(StaticGateway, "detect_backend", detect_backend)
    return calls


def test_refresh_reloads_caddy_when_tls_bind_drifts(workspace, registry, config, monkeypatch):
    """issue #44：manifest 漂移且主 Caddyfile 仍绑旧 IP 时，重载在线 Caddy。"""
    _tls_config(config)
    _seed_static(workspace, registry, "demo", host_port=21000, lan_url="http://10.0.0.99:21000")
    _write_caddyfile(
        workspace,
        "https://127.0.0.1:8443, https://10.0.0.99:8443 {\n\ttls internal\n}\n",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    calls = _patch_caddy_reload(monkeypatch)

    report = refresh_network_entries(workspace, config, registry)

    assert report.drifted_count == 1
    assert calls == ["reload"]
    assert report.caddy_reloaded is True
    assert report.caddy_reload_error is None


def test_refresh_reloads_caddy_when_manifest_already_matches(
    workspace, registry, config, monkeypatch
):
    """issue #44：manifest 已是新 IP、Caddyfile 仍是旧 IP 时，显式刷新也要重载。"""
    _tls_config(config)
    _seed_static(workspace, registry, "demo", host_port=21000, lan_url="http://192.168.1.50:21000")
    _write_caddyfile(
        workspace,
        "https://127.0.0.1:8443, https://10.181.239.168:8443 {\n\ttls internal\n}\n"
        "https://127.0.0.1:9443, https://10.181.239.168:9443 {\n\ttls internal\n}\n",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    calls = _patch_caddy_reload(monkeypatch)

    report = refresh_network_entries(workspace, config, registry)

    assert report.drifted_count == 0
    assert calls == ["reload"]
    assert report.caddy_reloaded is True


def test_refresh_does_not_start_stopped_caddy(workspace, registry, config, monkeypatch):
    """issue #44：网关已关闭时只记下陈旧绑定，不把 Caddy 拉起来。"""
    from local_webpage_access.static_gateway import StaticGateway

    _tls_config(config)
    _seed_static(workspace, registry, "demo", host_port=21000, lan_url="http://10.0.0.99:21000")
    _write_caddyfile(
        workspace,
        "https://127.0.0.1:8443, https://10.0.0.99:8443 {\n\ttls internal\n}\n",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    calls: list[str] = []
    monkeypatch.setattr(StaticGateway, "reload_all", lambda self: calls.append("reload"))
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **kwargs: False)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")

    report = refresh_network_entries(workspace, config, registry)

    assert report.drifted_count == 1
    assert calls == []
    assert report.caddy_reloaded is False


def test_refresh_continues_when_full_profile_caddy_missing(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-738：Full Profile 暂时找不到 caddy 时，地址刷新仍返回，reload 只记警告。"""
    import local_webpage_access.static_gateway as static_gateway
    from local_webpage_access.models import InstanceManifest

    _tls_config(config)
    config.profile = "full"
    _seed_static(workspace, registry, "demo", host_port=21000, lan_url="http://10.0.0.99:21000")
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    real_which = static_gateway.shutil.which

    def which(cmd, *args, **kwargs):
        if cmd == "caddy":
            return None
        return real_which(cmd, *args, **kwargs)

    monkeypatch.setattr(static_gateway.shutil, "which", which)

    report = refresh_network_entries(workspace, config, registry)

    assert report.lan_ip == "192.168.1.50"
    assert report.caddy_reloaded is False
    assert report.caddy_reload_error
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.network.lanUrl == "http://192.168.1.50:21000"


def test_refresh_skips_caddy_reload_when_tls_off(workspace, registry, config, monkeypatch):
    """明文网关的站点块不绑 LAN IP，地址刷新不得触发 Caddy reload。"""
    _seed_static(workspace, registry, "demo", host_port=21000, lan_url="http://10.0.0.99:21000")
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    calls = _patch_caddy_reload(monkeypatch)

    report = refresh_network_entries(workspace, config, registry)

    assert report.drifted_count == 1
    assert calls == []
    assert report.caddy_reloaded is False


def test_caddyfile_tls_bind_stale_ignores_current_ip() -> None:
    from local_webpage_access.access import caddyfile_tls_bind_stale

    current = "https://127.0.0.1:8443, https://192.168.1.50:8443 {\n"
    assert caddyfile_tls_bind_stale(current, "192.168.1.50", {8443, 9443}) is False
    stale = "https://127.0.0.1:8443, https://10.0.0.99:8443 {\n"
    assert caddyfile_tls_bind_stale(stale, "192.168.1.50", {8443, 9443}) is True
    loopback_only = "https://127.0.0.1:8443 {\n"
    assert caddyfile_tls_bind_stale(loopback_only, "192.168.1.50", {8443, 9443}) is True
    assert caddyfile_tls_bind_stale(":8080 {\n", "192.168.1.50", {8443, 9443}) is False
    # 8443 已是新 IP 不得掩盖 9443 仍只绑回环：两个端口各自判断。
    split = (
        "https://127.0.0.1:8443, https://192.168.1.50:8443 {\n\ttls internal\n}\n"
        "https://127.0.0.1:9443 {\n\ttls internal\n}\n"
    )
    assert caddyfile_tls_bind_stale(split, "192.168.1.50", {8443, 9443}) is True
    both_current = (
        "https://127.0.0.1:8443, https://192.168.1.50:8443 {\n"
        "https://127.0.0.1:9443, https://192.168.1.50:9443 {\n"
    )
    assert caddyfile_tls_bind_stale(both_current, "192.168.1.50", {8443, 9443}) is False


def test_refresh_reloads_when_only_manager_tls_port_is_stale(
    workspace, registry, config, monkeypatch
):
    """issue #44：别名入口已绑新 IP、管理面仍只绑回环时，仍须重载 Caddy。"""
    _tls_config(config)
    _seed_static(workspace, registry, "demo", host_port=21000, lan_url="http://192.168.1.50:21000")
    _write_caddyfile(
        workspace,
        "https://127.0.0.1:8443, https://192.168.1.50:8443 {\n\ttls internal\n}\n"
        "https://127.0.0.1:9443 {\n\ttls internal\n}\n",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    calls = _patch_caddy_reload(monkeypatch)

    report = refresh_network_entries(workspace, config, registry)

    assert report.drifted_count == 0
    assert calls == ["reload"]
    assert report.caddy_reloaded is True


def test_refresh_skips_write_when_lan_ip_unavailable(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-325：LAN IP 探测失败时不得把现有 lanUrl/routeUrl 写成 None。"""
    _seed_static(
        workspace,
        registry,
        "demo",
        host_port=21000,
        lan_url="http://10.0.0.99:21000",
        route_host="demo-alias",
        route_url="http://10.0.0.99:8080/demo-alias/",
    )
    from local_webpage_access.models import InstanceManifest

    from types import SimpleNamespace

    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: None)
    monkeypatch.setattr(
        "local_webpage_access.ports.resolve_lan_resolution",
        lambda cfg: SimpleNamespace(reason="source_unverified", probe_address="172.19.0.1"),
    )

    report = refresh_network_entries(workspace, config, registry)

    assert report.lan_ip is None
    assert report.lan_reason == "source_unverified"
    assert report.to_dict()["lanProbeAddress"] == "172.19.0.1"
    assert report.refreshed == []
    assert "demo" in report.skipped
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.network is not None
    assert saved.network.lanUrl == "http://10.0.0.99:21000"
    assert saved.network.routeUrl == "http://10.0.0.99:8080/demo-alias/"


# ---- review_access：lanUrl 漂移（G1/G5）------------------------------------


def test_review_detects_lan_url_stale(workspace, registry, config, monkeypatch):
    """lanUrl host 与当前 LAN IP 不一致 → lan_url_stale=True。"""
    _seed_static(workspace, registry, "demo", host_port=21000, lan_url="http://10.0.0.99:21000")
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    # 回环探活通过（服务在本机跑）
    monkeypatch.setattr(
        "local_webpage_access.access._http_get",
        lambda url, **kw: _probe_ok(url),
    )

    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    assert rep.lan_url_stale is True
    assert rep.status == "warn"
    assert any("漂移" in f for f in rep.findings)


def test_review_skips_desired_stopped_instance(workspace, registry, config, monkeypatch) -> None:
    """BUG-301：用户已停用的实例不应因端口不可达被判访问失败。"""
    _seed_static(
        workspace,
        registry,
        "demo",
        host_port=21000,
        lan_url="http://127.0.0.1:21000",
    )
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    manifest.desiredState = DesiredState.STOPPED
    manifest.status = Status.STOPPED
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    monkeypatch.setattr(
        "local_webpage_access.access._http_get",
        lambda *a, **kw: pytest.fail("停用实例不应发起 HTTP 探测"),
    )

    report = review_access(workspace, config, registry)

    assert report.instances[0].status == "skip"
    assert any("已停用" in item for item in report.instances[0].findings)


def _probe_ok(url, status=200, length=1024):
    from local_webpage_access.access import UrlProbe

    return UrlProbe(url=url, status_code=status, content_length=length, ok=True)


# ---- review_access：IMP-023 空 200 子资源（E，真实 HTTP）-------------------


class _SpaHandler(http.server.BaseHTTPRequestHandler):
    """模拟 IMP-023 场景：别名入口 HTML 含绝对资源；绝对路径空 200，带前缀有实体。"""

    HTML = (
        b"<!doctype html><html><head>"
        b'<script type="module" src="/assets/app.js"></script>'
        b"</head><body>spa</body></html>"
    )

    def do_GET(self):  # noqa: N802
        # 真实静态服务器（http.server / Caddy）忽略 query；剥掉 __lwa_probe 等
        path = self.path.split("?", 1)[0]
        if path == "/" or path == "/alias/":
            self._send(200, self.HTML if path == "/alias/" else b"root")
        elif path == "/alias/assets/app.js":
            self._send(200, b"x" * 1200)  # 带前缀：有实体
        elif path == "/assets/app.js":
            self._send(200, b"")  # 绝对路径：空 200（IMP-023）
        else:
            self._send(404, b"nf")

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # 静默
        pass


@pytest.fixture()
def spa_server():
    """启动一个模拟别名入口的真实 HTTP 服务（IMP-023 空 200 场景）。"""
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), _SpaHandler)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()


def _free_port() -> int:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_review_detects_spa_empty_200(workspace, registry, config, spa_server, monkeypatch):
    """E：别名入口绝对路径资源返回 200 但 0 字节 → IMP-023 风险（WARN）。"""
    port = spa_server
    # host_port 与 staticGatewayPort 都指向测试服务（同一端口的 `/` 返回 200）
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "vp",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",  # 同机，不漂移
        route_host="alias",
        route_url=f"http://127.0.0.1:{port}/alias/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")

    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    assert rep.status == "warn"
    assert rep.subresources, "应检测到绝对路径子资源"
    empty = [s for s in rep.subresources if s.empty_200]
    assert empty, "应识别出 IMP-023 空 200 子资源"
    assert empty[0].path == "/assets/app.js"
    assert empty[0].absolute.content_length == 0
    assert empty[0].prefixed.content_length == 1200
    assert empty[0].alias_resource_mismatch is True
    assert any("IMP-023" in f for f in rep.findings)


class _Spa404Handler(http.server.BaseHTTPRequestHandler):
    """BUG-381：绝对路径 404、带前缀 200 —— 常见别名白屏（非空 200）。"""

    HTML = (
        b"<!doctype html><html><head>"
        b'<script type="module" src="/assets/app.js"></script>'
        b"</head><body>spa</body></html>"
    )

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/" or path == "/alias/":
            self._send(200, self.HTML if path == "/alias/" else b"root", "text/html")
        elif path == "/alias/assets/app.js":
            self._send(200, b"x" * 1200, "application/javascript")
        elif path == "/assets/app.js":
            self._send(404, b"nf", "text/plain")
        else:
            self._send(404, b"nf", "text/plain")

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class _SpaMimeHandler(http.server.BaseHTTPRequestHandler):
    """BUG-381：绝对路径返回非空 HTML（错误 MIME），带前缀返回真实 JS。"""

    HTML = (
        b"<!doctype html><html><head>"
        b'<script type="module" src="/assets/app.js"></script>'
        b"</head><body>spa</body></html>"
    )

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/" or path == "/alias/":
            self._send(200, self.HTML if path == "/alias/" else b"root", "text/html")
        elif path == "/alias/assets/app.js":
            self._send(200, b"x" * 1200, "application/javascript")
        elif path == "/assets/app.js":
            self._send(200, b"<html>not found</html>", "text/html")
        else:
            self._send(404, b"nf", "text/plain")

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def spa_404_server():
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), _Spa404Handler)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture()
def spa_mime_server():
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), _SpaMimeHandler)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_review_detects_spa_absolute_404_mismatch(
    workspace, registry, config, spa_404_server, monkeypatch
):
    """BUG-381：绝对路径 404 + 带前缀 200 → alias_resource_mismatch / needsRebuild。"""
    port = spa_404_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "vp404",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="alias",
        route_url=f"http://127.0.0.1:{port}/alias/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")

    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    assert rep.status == "warn"
    mismatched = [s for s in rep.subresources if s.alias_resource_mismatch]
    assert mismatched, "应识别出别名资源不匹配"
    assert mismatched[0].path == "/assets/app.js"
    assert mismatched[0].empty_200 is False
    assert mismatched[0].absolute.status_code == 404
    assert mismatched[0].prefixed.ok is True
    assert rep.needs_rebuild is True
    assert "vp404" in instances_needing_rebuild(report)
    assert any("IMP-023" in f for f in rep.findings)


def test_alias_mismatch_ignores_connection_failures() -> None:
    """BUG-399：绝对路径 TIMEOUT/REFUSED 不得判为 IMP-023。"""
    from local_webpage_access.access import UrlProbe, _alias_resource_mismatch

    prefixed = UrlProbe(url="http://x/alias/a.js", ok=True, content_length=10)
    for note in ("TIMEOUT", "REFUSED", "UNREACHABLE"):
        absolute = UrlProbe(url="http://x/a.js", ok=False, status_code=None, note=note)
        empty, mismatch = _alias_resource_mismatch("/a.js", absolute, prefixed)
        assert empty is False
        assert mismatch is False, note
    # HTTP 404 仍应命中
    abs404 = UrlProbe(url="http://x/a.js", ok=False, status_code=404, note=None)
    _e, mismatch404 = _alias_resource_mismatch("/a.js", abs404, prefixed)
    assert mismatch404 is True


def test_review_detects_spa_wrong_mime_mismatch(
    workspace, registry, config, spa_mime_server, monkeypatch
) -> None:
    """BUG-381：绝对路径错误 MIME（text/html）+ 带前缀 JS → mismatch。"""
    port = spa_mime_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "vpmime",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="alias",
        route_url=f"http://127.0.0.1:{port}/alias/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")

    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    mismatched = [s for s in rep.subresources if s.alias_resource_mismatch]
    assert mismatched, "应识别出错误 MIME 不匹配"
    assert mismatched[0].empty_200 is False
    assert mismatched[0].absolute.ok is True
    assert (mismatched[0].absolute.content_length or 0) > 0
    assert rep.needs_rebuild is True
    assert any("IMP-023" in f for f in rep.findings)


def test_review_no_mismatch_when_both_absolute_and_prefixed_fail(
    workspace, registry, config, monkeypatch
):
    """BUG-381 矩阵：两边都失败 → 不误判成 alias mismatch。"""
    from local_webpage_access.access import UrlProbe

    config.staticGatewayPort = 18080
    _seed_static(
        workspace,
        registry,
        "bothfail",
        host_port=18080,
        lan_url="http://127.0.0.1:18080",
        route_host="alias",
        route_url="http://127.0.0.1:18080/alias/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")
    monkeypatch.setattr(
        "local_webpage_access.access._fetch_text",
        lambda url, **kw: '<script src="/assets/app.js"></script>' if "/alias/" in url else None,
    )

    def fake_get(url, **kw):
        # 入口/回环通；绝对与带前缀资源均 404
        if url.rstrip("/").endswith("/alias") or url.endswith(":18080/"):
            return UrlProbe(url=url, status_code=200, content_length=10, ok=True)
        return UrlProbe(url=url, status_code=404, content_length=0, ok=False, note="HTTP 404")

    monkeypatch.setattr("local_webpage_access.access._http_get", fake_get)
    report = review_access(workspace, config, registry)
    rep = next(r for r in report.instances if r.instance_id == "bothfail")
    mismatched = [s for s in rep.subresources if s.alias_resource_mismatch]
    assert mismatched == []
    assert rep.needs_rebuild is False


def test_review_no_mismatch_when_absolute_mime_correct(
    workspace, registry, config, spa_ok_server, monkeypatch
):
    """BUG-381 矩阵：绝对与带前缀均正确 MIME/非空 → 不告警。"""
    port = spa_ok_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "okmime",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="alias",
        route_url=f"http://127.0.0.1:{port}/alias/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")
    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    assert rep.subresources
    assert all(not s.alias_resource_mismatch for s in rep.subresources)
    assert rep.needs_rebuild is False


class _SpaOkHandler(http.server.BaseHTTPRequestHandler):
    HTML = (
        b"<!doctype html><html><head>"
        b'<script type="module" src="/assets/app.js"></script>'
        b"</head><body>spa</body></html>"
    )

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in {"/", "/alias/"}:
            body = self.HTML if path == "/alias/" else b"root"
            self._send(200, body, "text/html")
        elif path in {"/assets/app.js", "/alias/assets/app.js"}:
            self._send(200, b"x" * 800, "application/javascript")
        else:
            self._send(404, b"nf", "text/plain")

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def spa_ok_server():
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), _SpaOkHandler)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_http_get_ignores_env_http_proxy(monkeypatch) -> None:
    """BUG-380：access._http_get 在无效代理下仍直连本机。"""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from local_webpage_access.access import _http_get

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    port = _free_port()
    server = HTTPServer(("127.0.0.1", port), _H)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        probe = _http_get(f"http://127.0.0.1:{port}/")
        assert probe.ok is True
        assert probe.status_code == 200
    finally:
        server.shutdown()
        server.server_close()


def test_review_synthesizes_route_when_route_url_missing(
    workspace, registry, config, spa_server, monkeypatch
):
    """I2：network.routeUrl 为空但仍有 static.routeHost → 合成别名入口并做空 200 检测。"""
    port = spa_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "prd",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="alias",
        route_url=None,  # 元数据漂移：有别名无 routeUrl
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")

    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    assert rep.status == "warn"
    assert any("合成探测" in f for f in rep.findings)
    empty = [s for s in rep.subresources if s.empty_200]
    assert empty, "routeUrl 为空时仍应检出 IMP-023 空 200"
    assert any("IMP-023" in f for f in rep.findings)


# ---- G6：切换后 rebuild 兼容检查 -------------------------------------------


def test_instances_needing_rebuild_from_imp023(
    workspace, registry, config, spa_server, monkeypatch
) -> None:
    """G6：IMP-023 空 200 → needs_rebuild / needsRebuild 列表。"""
    port = spa_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "vp",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="alias",
        route_url=f"http://127.0.0.1:{port}/alias/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")

    report = review_access(workspace, config, registry)
    assert instances_needing_rebuild(report) == ["vp"]
    assert report.instances[0].needs_rebuild is True
    assert report.to_dict()["needsRebuild"] == ["vp"]
    text = format_review_report(report)
    assert "建议 rebuild" in text
    assert "lwa rebuild vp" in text
    assert "--rebuild-if-needed" in text


def test_maybe_rebuild_skipped_without_flag(
    workspace, registry, config, spa_server, monkeypatch
) -> None:
    """G6：无 --rebuild-if-needed 时不调用 rebuild，仅列出候选。"""
    port = spa_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "vp",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="alias",
        route_url=f"http://127.0.0.1:{port}/alias/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")
    report = review_access(workspace, config, registry)
    calls: list[str] = []

    def fake_rebuild(ws, cfg, reg, iid):
        calls.append(iid)

    out = maybe_rebuild_after_review(
        workspace,
        config,
        registry,
        report,
        rebuild_if_needed=False,
        rebuild_fn=fake_rebuild,
    )
    assert out.skipped is True
    assert out.candidates == ["vp"]
    assert calls == []
    assert out.all_ok is True


def test_maybe_rebuild_runs_when_flag_set(
    workspace, registry, config, spa_server, monkeypatch
) -> None:
    """G6：--rebuild-if-needed 时对 IMP-023 命中实例调用 rebuild。"""
    port = spa_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "vp",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="alias",
        route_url=f"http://127.0.0.1:{port}/alias/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")
    # 复检桩为「已修复」，避免 spa_server 仍返回绝对路径导致 still_imp023。
    monkeypatch.setattr(
        "local_webpage_access.access.instance_still_has_imp023",
        lambda cfg, *, path_alias: False,
    )
    report = review_access(workspace, config, registry)
    calls: list[str] = []

    def fake_rebuild(ws, cfg, reg, iid):
        calls.append(iid)

    out = maybe_rebuild_after_review(
        workspace,
        config,
        registry,
        report,
        rebuild_if_needed=True,
        rebuild_fn=fake_rebuild,
    )
    assert out.skipped is False
    assert calls == ["vp"]
    assert out.results[0].ok is True
    assert out.results[0].still_imp023 is False
    assert out.all_ok is True
    text = format_review_report(report, rebuild_report=out)
    assert "已自动 rebuild vp" in text
    assert "复检通过" in text


def test_maybe_rebuild_still_imp023_when_assets_unchanged(
    workspace, registry, config, spa_server, monkeypatch
) -> None:
    """G6：rebuild 调用成功但产物仍绝对路径 → still_imp023，勿假绿。"""
    port = spa_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "vp",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="alias",
        route_url=f"http://127.0.0.1:{port}/alias/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")
    report = review_access(workspace, config, registry)
    # spa_server 仍提供绝对 /assets → 复检应仍命中
    assert instance_still_has_imp023(config, path_alias="alias") is True

    out = maybe_rebuild_after_review(
        workspace,
        config,
        registry,
        report,
        rebuild_if_needed=True,
        rebuild_fn=lambda *a, **k: None,
    )
    assert out.results[0].ok is True
    assert out.results[0].still_imp023 is True
    assert out.results[0].resolved is False
    assert out.all_ok is False
    text = format_review_report(report, rebuild_report=out)
    assert "IMP-023 仍命中" in text
    assert "base: './'" in text
    assert "[WARN]" in text


def test_maybe_rebuild_ignores_non_imp023_warnings(
    workspace, registry, config, monkeypatch
) -> None:
    """G6：仅 LAN 漂移等 WARN 不进入 rebuild 候选。"""
    _seed_static(
        workspace,
        registry,
        "demo",
        host_port=21000,
        lan_url="http://10.0.0.99:21000",  # 与当前 IP 不一致 → 漂移
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "10.0.0.1")
    # 回环不通时 status=fail，仍不应因漂移触发 rebuild；此处桩回环为通。
    monkeypatch.setattr(
        "local_webpage_access.access._http_get",
        lambda url, **kw: __import__("local_webpage_access.access", fromlist=["UrlProbe"]).UrlProbe(
            url=url, status_code=200, content_length=10, ok=True
        ),
    )
    report = review_access(workspace, config, registry)
    assert any(r.lan_url_stale for r in report.instances)
    assert instances_needing_rebuild(report) == []
    calls: list[str] = []
    out = maybe_rebuild_after_review(
        workspace,
        config,
        registry,
        report,
        rebuild_if_needed=True,
        rebuild_fn=lambda *a, **k: calls.append(a[3]),
    )
    assert calls == []
    assert out.candidates == []


# ---- 切换事务：enable() 停活 builtin（建议 A）------------------------------


def test_enable_caddy_stops_live_builtin(workspace, config, monkeypatch):
    """G3：切换到 caddy 时，enable() 先停掉该实例仍存活的 builtin 进程。"""
    from local_webpage_access.static_gateway import StaticGateway

    gateway = StaticGateway(workspace, config)
    # 模拟一个「存活」的 builtin pid 文件（不真正起进程，用当前进程 pid 兜底判定）
    calls = {"stopped": []}
    monkeypatch.setattr(gateway, "_stop_builtin", lambda iid: calls["stopped"].append(iid))
    monkeypatch.setattr(gateway, "_read_pid", lambda iid: 99999)
    monkeypatch.setattr(gateway, "_pid_alive", lambda pid: True)
    # enable 的其余依赖桩掉
    monkeypatch.setattr(gateway, "_clear_stale_static_pid", lambda iid: None)
    monkeypatch.setattr(
        gateway, "generate_site_config", lambda iid, hp, root, **kw: Path("/tmp/x")
    )
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    monkeypatch.setattr(gateway, "reload_all", lambda: None)

    root = workspace.root / "public"
    root.mkdir(parents=True, exist_ok=True)
    gateway.enable("demo", 21000, root)

    assert calls["stopped"] == ["demo"], "enable 前应先停掉存活 builtin"


def test_stop_all_builtin_clears_live_and_dead(workspace, config, monkeypatch):
    """stop_all_builtin 停存活进程、清死 pid 文件，返回被停实例列表。"""
    from local_webpage_access.static_gateway import StaticGateway

    gateway = StaticGateway(workspace, config)
    # 两个 pid 文件：一个存活，一个死
    workspace.run.mkdir(parents=True, exist_ok=True)
    (workspace.run / "static-live.pid").write_text("111")
    (workspace.run / "static-dead.pid").write_text("222")

    stopped = []
    monkeypatch.setattr(gateway, "_read_pid", lambda iid: {"live": 111, "dead": 222}.get(iid))
    monkeypatch.setattr(gateway, "_pid_alive", lambda pid: pid == 111)  # live 存活，dead 已死
    monkeypatch.setattr(gateway, "_stop_builtin", lambda iid: stopped.append(iid) or True)
    monkeypatch.setattr(gateway, "_clear_stale_static_pid", lambda iid: None)
    # 无 pid-less 孤儿
    monkeypatch.setattr(gateway, "_enumerate_workspace_builtin_pids", lambda: [])

    result = gateway.stop_all_builtin()
    assert result == ["live"]
    assert stopped == ["live"]


def test_stop_all_builtin_kills_pid_less_orphans(workspace, config, monkeypatch):
    """§2.7：pid 文件已丢失的孤儿（PPID=1）靠 workspace 枚举捕获并杀掉。"""
    from local_webpage_access.static_gateway import StaticGateway

    gateway = StaticGateway(workspace, config)
    # 无 pid 文件，但枚举发现一个孤儿
    monkeypatch.setattr(gateway, "_read_pid", lambda iid: None)
    monkeypatch.setattr(
        gateway, "_enumerate_workspace_builtin_pids", lambda: [(65599, "demo-static")]
    )
    killed = []
    monkeypatch.setattr(
        gateway, "_kill_process", lambda pid, proc=None, **kw: killed.append(pid) or True
    )

    result = gateway.stop_all_builtin()
    assert result == ["demo-static"]
    assert killed == [65599]


def test_enumerate_workspace_builtin_pids_parses_pgrep_lf(workspace, config, monkeypatch):
    """§10.2-C1 / BUG-512：Darwin 用 ``pgrep -lf``；Linux 用 ``pgrep -af``。"""
    from local_webpage_access.static_gateway import StaticGateway

    gateway = StaticGateway(workspace, config)
    apps = str(workspace.apps)
    cmdline = (
        f"65599 /usr/bin/python -u -m http.server 18000 "
        f"--directory {apps}/demo-static/public --bind 0.0.0.0"
    )
    captured: dict = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = list(cmd)

        class _R:
            returncode = 0
            stdout = cmdline + "\n"
            stderr = ""

        return _R()

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.run", fake_run)
    found = gateway._enumerate_workspace_builtin_pids()
    assert captured["cmd"][0] == "pgrep"
    if sys.platform.startswith("linux"):
        assert captured["cmd"][1:3] == ["-af", "http.server|builtin_static_server"]
    else:
        assert captured["cmd"][1:3] == ["-lf", "http.server|builtin_static_server"]
    assert found == [(65599, "demo-static")]

    # Darwin -af 形态：只有 PID → 应被过滤（无 cmdline）
    def fake_af(cmd, **kw):
        class _R:
            returncode = 0
            stdout = "65599\n"
            stderr = ""

        return _R()

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.run", fake_af)
    assert gateway._enumerate_workspace_builtin_pids() == []


def test_fetch_text_marks_probe_param(monkeypatch) -> None:
    """BUG-179：_fetch_text 带 __lwa_probe=1，不被 pageviews 计为真实浏览。"""
    from local_webpage_access import access as access_mod

    captured = {}

    class _Resp:
        status = 200

        def __init__(self) -> None:
            self._body: bytes | None = b"<html>alias entry</html>"

        def read(self, _size: int = -1) -> bytes:
            chunk = self._body or b""
            self._body = None
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None, ssl_context=None):  # W08：ssl_context kwarg
        captured["url"] = req.full_url
        return _Resp()

    monkeypatch.setattr(access_mod, "urlopen_direct", fake_urlopen)
    text = _fetch_text("http://10.0.0.1:8080/my-app/")
    assert text == "<html>alias entry</html>"
    assert "__lwa_probe=" in captured["url"]
    assert "/my-app/" in captured["url"]


# ---- IMP-055 / BUG-467 / BUG-468：API 对照探测与报告聚合 -------------------


class _BookshelfApiHandler(http.server.BaseHTTPRequestHandler):
    """模拟 home-bookshelf：API 仅出现在 JS bundle，HTML 无 /api 字面量。

    - 入口 HTML 引用绝对 ``/assets/index-abc.js``（无 API 字面）
    - 绝对 ``/assets/...`` 空 200（无 spa_fallback）；带别名前缀才有真实 bundle
    - bundle 内含 ``"/api/v1/members"``
    - 默认兜底 ``/api/`` ``/api/v1/`` 带前缀端返回 404 JSON（非 2xx）→ 旧逻辑漏报
    - ``/api/v1/members``：根空 200，带前缀有 JSON → 应判 mismatch
    """

    HTML = (
        b"<!doctype html><html><head>"
        b'<script type="module" src="/assets/index-abc.js"></script>'
        b"</head><body>bookshelf</body></html>"
    )
    BUNDLE = b'const u="/api/v1/members";const b="/api/v1/books";fetch(u);'
    MEMBERS_JSON = b'[{"id":1,"name":"a"}]'
    NOT_FOUND_JSON = b'{"detail":"Not Found"}'

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in {"/", "/home-bookshelf", "/home-bookshelf/"}:
            body = self.HTML if "home-bookshelf" in path else b"root"
            self._send(200, body, "text/html")
        elif path == "/home-bookshelf/assets/index-abc.js":
            self._send(200, self.BUNDLE, "application/javascript")
        elif path == "/assets/index-abc.js":
            self._send(200, b"", "application/javascript")  # 空 200
        elif path == "/home-bookshelf/api/v1/members":
            self._send(200, self.MEMBERS_JSON, "application/json")
        elif path == "/api/v1/members":
            self._send(200, b"", "application/json")  # 根空 200
        elif path in {
            "/api/",
            "/api/v1/",
            "/api/v1",
            "/home-bookshelf/api/",
            "/home-bookshelf/api/v1/",
            "/home-bookshelf/api/v1",
        }:
            self._send(404, self.NOT_FOUND_JSON, "application/json")
        else:
            self._send(404, b"nf", "text/plain")

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: ARG002
        pass


@pytest.fixture()
def bookshelf_api_server():
    """home-bookshelf 形态的真实 HTTP 服务（API 在 bundle 内）。"""
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), _BookshelfApiHandler)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_extract_api_paths_preserves_concrete_endpoint() -> None:
    """BUG-467：具体端点路径不强制加尾斜杠（否则探成 /members/ → 404 漏报）。"""
    paths = _extract_api_paths('const API="/api/v1/members";')
    assert "/api/v1/members" in paths
    assert "/api/v1/members/" not in paths
    paths2 = _extract_api_paths('fetch("/api/v1/")')
    assert "/api/v1/" in paths2


def test_extract_js_bundle_paths_finds_script_srcs() -> None:
    html = '<script src="./assets/index.js"></script><script src="/vendor/runtime.js"></script>'
    srcs = _extract_js_bundle_paths(html)
    assert "./assets/index.js" in srcs
    assert "/vendor/runtime.js" in srcs


def test_collect_api_paths_fetches_bundle_via_alias(bookshelf_api_server) -> None:
    """BUG-467：绝对 script 在入口根为空时，须经别名前缀拉取真实 bundle。"""
    port = bookshelf_api_server
    html = '<!doctype html><script type="module" src="/assets/index-abc.js"></script>'
    # 不带别名：入口根空 bundle → 抽不到 API
    assert "/api/v1/members" not in _collect_api_paths(html, entry_port=port)
    # 带别名：从 /home-bookshelf/assets/... 取到真实 bundle
    paths = _collect_api_paths(html, entry_port=port, path_alias="home-bookshelf")
    assert "/api/v1/members" in paths
    assert "/api/v1/books" in paths


def test_collect_api_paths_empty_html_returns_empty() -> None:
    assert _collect_api_paths(None, entry_port=8000, path_alias="x") == []
    assert _collect_api_paths("", entry_port=8000, path_alias="x") == []


def test_review_detects_api_mismatch_from_js_bundle(
    workspace, registry, config, bookshelf_api_server, monkeypatch
):
    """BUG-467 / WBS 055.10：API 仅在外链 bundle 时仍须检出 mismatch，不得 overall=ok。"""
    port = bookshelf_api_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "home-bookshelf",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="home-bookshelf",
        route_url=f"http://127.0.0.1:{port}/home-bookshelf/",
        container=True,
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")

    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    assert rep.has_api_mismatch is True
    mismatched = [f for f in rep.api_findings if f.mismatch]
    assert mismatched, "应从 JS bundle 抽出 /api/v1/members 并判 mismatch"
    assert any(f.path == "/api/v1/members" for f in mismatched)
    assert rep.status != "ok"
    assert any("IMP-055" in f and "API" in f for f in rep.findings)
    text = format_review_report(report)
    assert "API 错位" in text or "IMP-055" in text
    advice = format_rebuild_advice(report)
    assert "API 路径错位" in advice
    assert "home-bookshelf" in advice


def test_has_api_mismatch_ignores_non_mismatch_findings() -> None:
    """BUG-468：只要执行过 API 探测就会有 finding；聚合必须看 mismatch 标志。"""
    from local_webpage_access.access import (
        ApiPathFinding,
        InstanceAccessReport,
        UrlProbe,
    )

    rep = InstanceAccessReport(instance_id="x")
    rep.api_findings.append(
        ApiPathFinding(
            path="/api/",
            absolute=UrlProbe(url="a", status_code=404, ok=False, note="HTTP 404"),
            prefixed=UrlProbe(url="b", status_code=404, ok=False, note="HTTP 404"),
            mismatch=False,
        )
    )
    assert rep.has_api_mismatch is False
    rep.api_findings.append(
        ApiPathFinding(
            path="/api/v1/members",
            absolute=UrlProbe(url="c", status_code=200, ok=True, content_length=0),
            prefixed=UrlProbe(url="d", status_code=200, ok=True, content_length=42),
            mismatch=True,
        )
    )
    assert rep.has_api_mismatch is True


def test_format_rebuild_advice_api_only_mismatch() -> None:
    """BUG-468：无静态 rebuild 候选时，API-only mismatch 仍须输出建议段。"""
    from local_webpage_access.access import (
        AccessReviewReport,
        ApiPathFinding,
        InstanceAccessReport,
        UrlProbe,
    )

    rep = InstanceAccessReport(
        instance_id="api-only",
        status="warn",
        path_alias="demo",
    )
    rep.api_findings.append(
        ApiPathFinding(
            path="/api/v1/members",
            absolute=UrlProbe(url="a", status_code=200, ok=True, content_length=0),
            prefixed=UrlProbe(url="b", status_code=200, ok=True, content_length=10),
            mismatch=True,
        )
    )
    report = AccessReviewReport(
        lan_ip="10.0.0.1",
        backend="caddy",
        static_gateway_port=8080,
        instances=[rep],
    )
    text = format_rebuild_advice(report)
    assert text, "API-only mismatch 不得返回空建议"
    assert "API 路径错位" in text
    assert "api-only" in text
    assert "BASE_URL" in text


# ---- BUG-467 续：别名感知 script URL + JSON 404 高置信判定 ---------------


@pytest.mark.parametrize(
    "src,alias,backend,gateway",
    [
        ("/assets/app.js", "home-bookshelf", "/assets/app.js", "/home-bookshelf/assets/app.js"),
        ("./assets/app.js", "home-bookshelf", "/assets/app.js", "/home-bookshelf/assets/app.js"),
        (
            "/home-bookshelf/assets/app.js",
            "home-bookshelf",
            "/assets/app.js",
            "/home-bookshelf/assets/app.js",
        ),
    ],
)
def test_resolve_alias_aware_script_urls_matrix(src, alias, backend, gateway) -> None:
    """CHK-186：根绝对 / 相对 / 已带别名前缀三种 script src 解析矩阵。"""
    be, gw = access_mod._resolve_alias_aware_script_urls(src, path_alias=alias)
    assert be == backend
    assert gw == gateway


def test_resolve_alias_aware_script_urls_never_double_prefix() -> None:
    """防双前缀：已带别名的 src 不得再生成 /alias/alias/...。"""
    be, gw = access_mod._resolve_alias_aware_script_urls(
        "/home-bookshelf/assets/index.js", path_alias="home-bookshelf"
    )
    assert be == "/assets/index.js"
    assert gw == "/home-bookshelf/assets/index.js"
    assert "/home-bookshelf/home-bookshelf/" not in (gw or "")


class _PrefixedScriptBundleHandler(http.server.BaseHTTPRequestHandler):
    """script src 已带别名前缀；后端真实路径无前缀；错误双前缀返回 HTML SPA fallback。"""

    HTML = (
        b"<!doctype html><html><head>"
        b'<script type="module" src="/home-bookshelf/assets/index.js"></script>'
        b"</head><body>app</body></html>"
    )
    BUNDLE = b'const BASE="/api/v1";fetch(`${BASE}${"/members"}`);'
    SPA_HTML = b"<!doctype html><html><body>spa-fallback</body></html>"
    MEMBERS = b'[{"id":1}]'
    NOT_FOUND = b'{"detail":"Not Found"}'

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in {"/", "/home-bookshelf", "/home-bookshelf/"}:
            body = self.HTML if "home-bookshelf" in path else b"root"
            self._send(200, body, "text/html")
        elif path == "/assets/index.js":
            self._send(200, self.BUNDLE, "application/javascript")
        elif path == "/home-bookshelf/assets/index.js":
            self._send(200, self.BUNDLE, "application/javascript")
        elif path == "/home-bookshelf/home-bookshelf/assets/index.js":
            # 双前缀：SPA fallback 返回 HTML 200（掩盖探测失败）
            self._send(200, self.SPA_HTML, "text/html")
        elif path == "/api/v1":
            self._send(200, b"", "application/json")
        elif path == "/home-bookshelf/api/v1":
            self._send(404, self.NOT_FOUND, "application/json")
        elif path == "/home-bookshelf/api/v1/members":
            self._send(200, self.MEMBERS, "application/json")
        elif path == "/api/v1/members":
            self._send(200, b"", "application/json")
        elif path in {
            "/api/",
            "/api/v1/",
            "/home-bookshelf/api/",
            "/home-bookshelf/api/v1/",
        }:
            self._send(404, self.NOT_FOUND, "application/json")
        else:
            self._send(404, b"nf", "text/plain")

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: ARG002
        pass


@pytest.fixture()
def prefixed_script_bundle_server():
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), _PrefixedScriptBundleHandler)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_collect_api_paths_strips_alias_for_host_port(prefixed_script_bundle_server) -> None:
    """已带别名前缀的 script src：hostPort 须请求 /assets/...，不得双前缀。"""
    port = prefixed_script_bundle_server
    html = '<!doctype html><script type="module" src="/home-bookshelf/assets/index.js"></script>'
    fetched: list[str] = []

    def tracking_fetch(url: str, **_kw):
        fetched.append(url)
        return access_mod._fetch_javascript(url)

    paths = _collect_api_paths(
        html,
        host_port=port,
        entry_port=port,
        path_alias="home-bookshelf",
        fetch_text=tracking_fetch,
    )
    assert "/api/v1" in paths
    assert f"http://127.0.0.1:{port}/assets/index.js" in fetched
    assert not any("/home-bookshelf/home-bookshelf/" in u for u in fetched)
    # 仅 hostPort 也能抽到（去前缀后命中真实 bundle）
    assert "/api/v1" in _collect_api_paths(html, host_port=port, path_alias="home-bookshelf")


def test_collect_api_paths_ignores_html_spa_fallback_as_bundle() -> None:
    """Content-Type 为 text/html 的 SPA fallback 不得当 JS bundle 解析。"""
    html = '<script src="/assets/missing.js"></script>'

    # 模拟：错误路径返回 HTML 200（含误导性 /api 字面量）
    class _HtmlTrap(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b'<!doctype html><script>const x="/api/v1/trap";</script>'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # noqa: ARG002
            pass

    trap_port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", trap_port), _HtmlTrap)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        paths = _collect_api_paths(html, host_port=trap_port, entry_port=trap_port, path_alias="x")
        assert "/api/v1/trap" not in paths
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_review_probable_json_404_now_uncertain(
    workspace, registry, config, prefixed_script_bundle_server, monkeypatch
):
    """BUG-843：bundle 仅有 BASE=/api/v1；根空 200 + 前缀 JSON 404 证据不足——
    记「不确定」，不计错位、不升 WARN（旧「疑似错位」分支已移除）。"""
    port = prefixed_script_bundle_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "backend",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="home-bookshelf",
        route_url=f"http://127.0.0.1:{port}/home-bookshelf/",
        container=True,
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")

    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    assert rep.has_api_mismatch is False
    finding = next(f for f in rep.api_findings if f.path == "/api/v1")
    assert finding.mismatch is False
    assert finding.uncertain is True
    assert not any("路径错位" in f for f in rep.findings)
    # #155：不确定项只进 notes，不进 findings，不升 WARN
    assert not any("不确定" in f for f in rep.findings)
    assert any("不确定" in n for n in rep.notes)
    assert rep.status == "ok"
    assert report.overall == "ok"


class _CompatiblePrefixedHandler(http.server.BaseHTTPRequestHandler):
    """新版正向：HTML / 静态 / API 均带别名前缀；无绝对 /api 字面量。"""

    HTML = (
        b"<!doctype html><html><head>"
        b'<script type="module" src="/home-bookshelf/assets/app.js"></script>'
        b"</head><body>ok</body></html>"
    )
    BUNDLE = b'const BASE="/home-bookshelf/api/v1";fetch(BASE+"/members");'
    MEMBERS = b'[{"id":1}]'
    NOT_FOUND = b'{"detail":"Not Found"}'

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in {"/", "/home-bookshelf", "/home-bookshelf/"}:
            body = self.HTML if "home-bookshelf" in path else b"root"
            self._send(200, body, "text/html")
        elif path in {"/assets/app.js", "/home-bookshelf/assets/app.js"}:
            self._send(200, self.BUNDLE, "application/javascript")
        elif path == "/home-bookshelf/api/v1/members":
            self._send(200, self.MEMBERS, "application/json")
        elif path in {
            "/api/",
            "/api/v1/",
            "/api/v1",
            "/home-bookshelf/api/",
            "/home-bookshelf/api/v1/",
            "/home-bookshelf/api/v1",
        }:
            self._send(404, self.NOT_FOUND, "application/json")
        else:
            self._send(404, b"nf", "text/plain")

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: ARG002
        pass


@pytest.fixture()
def compatible_prefixed_server():
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), _CompatiblePrefixedHandler)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_review_compatible_prefixed_app_overall_ok(
    workspace, registry, config, compatible_prefixed_server, monkeypatch
):
    """新版正向：资源与 API 均带别名前缀时 overall=ok，不得误报。"""
    port = compatible_prefixed_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "backend",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="home-bookshelf",
        route_url=f"http://127.0.0.1:{port}/home-bookshelf/",
        container=True,
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")

    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    assert rep.has_api_mismatch is False
    assert rep.status == "ok"
    assert report.overall == "ok"


class _AliasBuiltPortDirectHandler(_CompatiblePrefixedHandler):
    """#156：按别名绝对前缀构建——端口直达根也返回带 /home-bookshelf/ 前缀资源的 HTML。"""

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, self.HTML, "text/html")
            return
        super().do_GET()


def test_review_notes_port_direct_blank_page_for_alias_built_app(
    workspace, registry, config, monkeypatch
):
    """#156：端口直达入口的 HTML 引用 /<alias>/ 前缀资源 → 端口直达会白屏。

    只给 INFO 提示（notes）和正确入口，不升 WARN（按别名构建是受支持的方案 B）。
    """
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), _AliasBuiltPortDirectHandler)
    httpd.allow_reuse_address = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        config.staticGatewayPort = port
        _seed_static(
            workspace,
            registry,
            "backend",
            host_port=port,
            lan_url=f"http://127.0.0.1:{port}",
            route_host="home-bookshelf",
            route_url=f"http://127.0.0.1:{port}/home-bookshelf/",
        )
        monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")
        report = review_access(workspace, config, registry)
    finally:
        httpd.shutdown()
        httpd.server_close()
    rep = report.instances[0]
    assert rep.status == "ok" and report.overall == "ok"
    note = next((n for n in rep.notes if "端口直达" in n), "")
    assert "白屏" in note and "/home-bookshelf/" in note
    assert f"http://127.0.0.1:{port}/home-bookshelf/" in note  # 给出正确入口
    assert rep.port_direct_blank is True
    assert rep.to_dict()["portDirectBlank"] is True


def test_review_no_port_direct_note_for_relative_or_root_base(
    workspace, registry, config, compatible_prefixed_server, monkeypatch
):
    """端口根不引用别名前缀资源（相对 base / 根 base）时不提示。"""
    port = compatible_prefixed_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "backend",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="home-bookshelf",
        route_url=f"http://127.0.0.1:{port}/home-bookshelf/",
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")
    rep = review_access(workspace, config, registry).instances[0]
    assert not any("端口直达" in n for n in rep.notes)
    assert rep.port_direct_blank is False


class _NoApiHandler(http.server.BaseHTTPRequestHandler):
    """无 API 项目：默认 /api/ 探针 JSON 404，不得误报。"""

    HTML = b"<!doctype html><html><body><h1>static</h1></body></html>"
    NOT_FOUND = b'{"detail":"Not Found"}'

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in {"/", "/demo", "/demo/"}:
            body = self.HTML
            self._send(200, body, "text/html")
        elif path in {
            "/api/",
            "/api/v1/",
            "/demo/api/",
            "/demo/api/v1/",
        }:
            self._send(404, self.NOT_FOUND, "application/json")
        else:
            self._send(404, b"nf", "text/plain")

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: ARG002
        pass


@pytest.fixture()
def no_api_server():
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), _NoApiHandler)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_review_no_api_project_default_probes_no_false_positive(
    workspace, registry, config, no_api_server, monkeypatch
):
    """无 API 项目：默认 /api/、/api/v1/ 返回 JSON 404 仍不得告警。"""
    port = no_api_server
    config.staticGatewayPort = port
    _seed_static(
        workspace,
        registry,
        "static-only",
        host_port=port,
        lan_url=f"http://127.0.0.1:{port}",
        route_host="demo",
        route_url=f"http://127.0.0.1:{port}/demo/",
        container=True,
    )
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1")

    report = review_access(workspace, config, registry)
    rep = report.instances[0]
    assert rep.has_api_mismatch is False
    assert rep.status == "ok"


class _ApiEvidenceHandler(http.server.BaseHTTPRequestHandler):
    """IMP-070：可控 API 对照证据（是否从 bundle 发现、前缀返回 JSON/HTML/401）。"""

    DISCOVERED = True
    PREFIX_STATUS = 200
    PREFIX_BODY = b'{"ok":true}'
    PREFIX_TYPE = "application/json"
    OPENAPI = None
    OPENAPI_STATUS = 200
    OPENAPI_TYPE = "application/json"

    HTML = b"<!doctype html><html><body>app</body></html>"
    HTML_WITH_BUNDLE = (
        b"<!doctype html><html><head>"
        b'<script type="module" src="/assets/app.js"></script>'
        b"</head><body>app</body></html>"
    )
    BUNDLE = b'const u="/api/v1/members";fetch(u);'
    NOT_FOUND = b'{"detail":"Not Found"}'

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in {"/openapi.json", "/demo/openapi.json"}:
            self._send_openapi()
            return
        if path in {"/", "/demo", "/demo/"}:
            body = self.HTML_WITH_BUNDLE if self.DISCOVERED else self.HTML
            self._send(200, body, "text/html")
        elif path in {"/assets/app.js", "/demo/assets/app.js"} and self.DISCOVERED:
            self._send(200, self.BUNDLE, "application/javascript")
        elif path in {"/api/v1/members", "/api/", "/api/v1/", "/api/v1"}:
            self._send(404, self.NOT_FOUND, "application/json")
        elif path.startswith("/demo/api/"):
            self._send(self.PREFIX_STATUS, self.PREFIX_BODY, self.PREFIX_TYPE)
        else:
            self._send(404, b"nf", "text/plain")

    def _send_openapi(self):
        if self.OPENAPI is None and self.OPENAPI_STATUS == 200:
            self._send(404, self.NOT_FOUND, "application/json")
            return
        body = (
            self.OPENAPI
            if isinstance(self.OPENAPI, (bytes, bytearray))
            else json.dumps(self.OPENAPI or {}).encode()
        )
        self._send(self.OPENAPI_STATUS, body, self.OPENAPI_TYPE)

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: ARG002
        pass


def _start_evidence_server(**attrs):
    """启动一个按类属性定制响应形态的 evidence server。"""
    cls = type("_ConfiguredEvidenceHandler", (_ApiEvidenceHandler,), attrs)
    port = _free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), cls)
    httpd.allow_reuse_address = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return port, httpd


def test_review_shared_static_skips_api_probe(workspace, registry, config, monkeypatch):
    """IMP-070：shared-static 无同源后端，不产生 apiFindings，也不升 WARN。"""
    port, httpd = _start_evidence_server()
    try:
        config.staticGatewayPort = port
        _seed_static(
            workspace,
            registry,
            "static-app",
            host_port=port,
            lan_url=f"http://127.0.0.1:{port}",
            route_host="demo",
            route_url=f"http://127.0.0.1:{port}/demo/",
        )
        monkeypatch.setattr(
            "local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1"
        )
        rep = review_access(workspace, config, registry).instances[0]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert rep.api_findings == []
    assert rep.status == "ok"
    assert not any("IMP-055" in n for n in rep.notes)


def test_review_default_fallback_evidence_is_info_only(
    workspace, registry, config, monkeypatch
):
    """IMP-070：默认兜底路径根缺失、前缀 JSON 可达时只记 ℹ，不判错位。"""
    port, httpd = _start_evidence_server(DISCOVERED=False)
    try:
        config.staticGatewayPort = port
        _seed_static(
            workspace,
            registry,
            "default-only",
            host_port=port,
            lan_url=f"http://127.0.0.1:{port}",
            route_host="demo",
            route_url=f"http://127.0.0.1:{port}/demo/",
            container=True,
        )
        monkeypatch.setattr(
            "local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1"
        )
        rep = review_access(workspace, config, registry).instances[0]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert rep.status == "ok"
    assert rep.has_api_mismatch is False
    assert not any("路径错位" in f for f in rep.findings)
    assert any("默认兜底" in n for n in rep.notes)


def test_review_html_fallback_is_not_route_exists(workspace, registry, config, monkeypatch):
    """IMP-070：带前缀返回 200 text/html 是 SPA 回退，不得当作 API 路由存在。"""
    port, httpd = _start_evidence_server(
        DISCOVERED=True,
        PREFIX_STATUS=200,
        PREFIX_BODY=b"<!doctype html><html><body>fallback</body></html>",
        PREFIX_TYPE="text/html",
    )
    try:
        config.staticGatewayPort = port
        _seed_static(
            workspace,
            registry,
            "html-fallback",
            host_port=port,
            lan_url=f"http://127.0.0.1:{port}",
            route_host="demo",
            route_url=f"http://127.0.0.1:{port}/demo/",
            container=True,
        )
        monkeypatch.setattr(
            "local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1"
        )
        rep = review_access(workspace, config, registry).instances[0]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert rep.status == "ok"
    assert rep.has_api_mismatch is False
    assert not any("路径错位" in f for f in rep.findings)
    assert any("HTML 回退" in n for n in rep.notes)


def test_review_discovered_json_401_still_warns(workspace, registry, config, monkeypatch):
    """IMP-070：401 JSON 说明路由已到达处理器，发现的绝对 API 路径仍判错位。"""
    port, httpd = _start_evidence_server(
        DISCOVERED=True,
        PREFIX_STATUS=401,
        PREFIX_BODY=b'{"detail":"Unauthorized"}',
        PREFIX_TYPE="application/json",
    )
    try:
        config.staticGatewayPort = port
        _seed_static(
            workspace,
            registry,
            "real-api",
            host_port=port,
            lan_url=f"http://127.0.0.1:{port}",
            route_host="demo",
            route_url=f"http://127.0.0.1:{port}/demo/",
            container=True,
        )
        monkeypatch.setattr(
            "local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1"
        )
        rep = review_access(workspace, config, registry).instances[0]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert rep.status == "warn"
    assert rep.has_api_mismatch is True
    assert any("IMP-055" in f and "路径错位" in f for f in rep.findings)


def test_review_openapi_post_only_explains_uncertain(
    workspace, registry, config, monkeypatch
):
    """IMP-070 二期：OpenAPI 标明仅 POST 时，双 GET 404 改 ℹ，不升 WARN。"""
    port, httpd = _start_evidence_server(
        DISCOVERED=True,
        PREFIX_STATUS=404,
        PREFIX_BODY=b'{"detail":"Not Found"}',
        PREFIX_TYPE="application/json",
        BUNDLE=b'axios.post("/api/auth/login");',
        OPENAPI={
            "openapi": "3.1.0",
            "paths": {"/api/auth/login": {"post": {"responses": {"200": {}}}}},
        },
    )
    try:
        config.staticGatewayPort = port
        _seed_static(
            workspace,
            registry,
            "openapi-post",
            host_port=port,
            lan_url=f"http://127.0.0.1:{port}",
            route_host="demo",
            route_url=f"http://127.0.0.1:{port}/demo/",
            container=True,
        )
        monkeypatch.setattr(
            "local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1"
        )
        rep = review_access(workspace, config, registry).instances[0]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert rep.status == "ok"
    assert rep.has_api_mismatch is False
    assert not any("不确定" in n for n in rep.notes)
    assert any("OpenAPI" in n and "POST" in n for n in rep.notes)


def test_review_openapi_html_fallback_keeps_phase1_uncertain(
    workspace, registry, config, monkeypatch
):
    """非 FastAPI / OpenAPI 返回 HTML 时静默回退一期不确定口径。"""
    port, httpd = _start_evidence_server(
        DISCOVERED=True,
        PREFIX_STATUS=404,
        PREFIX_BODY=b'{"detail":"Not Found"}',
        PREFIX_TYPE="application/json",
        BUNDLE=b'axios.post("/api/auth/login");',
        OPENAPI=b"<!doctype html><html></html>",
        OPENAPI_TYPE="text/html",
    )
    try:
        config.staticGatewayPort = port
        _seed_static(
            workspace,
            registry,
            "no-openapi",
            host_port=port,
            lan_url=f"http://127.0.0.1:{port}",
            route_host="demo",
            route_url=f"http://127.0.0.1:{port}/demo/",
            container=True,
        )
        monkeypatch.setattr(
            "local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1"
        )
        rep = review_access(workspace, config, registry).instances[0]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert rep.status == "ok"
    assert any("不确定" in n for n in rep.notes)
    assert not any("OpenAPI" in n for n in rep.notes)


def test_review_openapi_401_keeps_phase1_uncertain(
    workspace, registry, config, monkeypatch
):
    """OpenAPI 认证拦截（401）静默回退一期不确定口径。"""
    port, httpd = _start_evidence_server(
        DISCOVERED=True,
        PREFIX_STATUS=404,
        PREFIX_BODY=b'{"detail":"Not Found"}',
        PREFIX_TYPE="application/json",
        BUNDLE=b'axios.post("/api/auth/login");',
        OPENAPI=b'{"detail":"Unauthorized"}',
        OPENAPI_STATUS=401,
    )
    try:
        config.staticGatewayPort = port
        _seed_static(
            workspace,
            registry,
            "openapi-auth",
            host_port=port,
            lan_url=f"http://127.0.0.1:{port}",
            route_host="demo",
            route_url=f"http://127.0.0.1:{port}/demo/",
            container=True,
        )
        monkeypatch.setattr(
            "local_webpage_access.access.resolve_lan_ip", lambda cfg: "127.0.0.1"
        )
        rep = review_access(workspace, config, registry).instances[0]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert rep.status == "ok"
    assert any("不确定" in n for n in rep.notes)
    assert not any("OpenAPI" in n for n in rep.notes)


def test_review_warns_about_benchmark_urls_even_when_local_http_works(
    workspace, registry, config, monkeypatch
):
    _seed_static(
        workspace,
        registry,
        "demo",
        lan_url="http://198.18.0.1:21000",
        route_host="demo",
        route_url="http://198.18.0.1:8080/demo/",
    )
    monkeypatch.setattr(access_mod, "resolve_lan_ip", lambda cfg: None)
    monkeypatch.setattr(access_mod, "_http_get", lambda url, **kwargs: _probe_ok(url))
    monkeypatch.setattr(access_mod, "_fetch_text", lambda *a, **kw: None)
    assert review_access(workspace, config, registry).overall == "warn"


class _StreamingHandler(http.server.BaseHTTPRequestHandler):
    """持续输出 3 秒的流式响应（SSE/日志流形态）；单次 socket timeout 不会触发。"""

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        deadline = time.monotonic() + 3
        try:
            while time.monotonic() < deadline:
                self.wfile.write(b"data: x\n\n")
                self.wfile.flush()
                time.sleep(0.01)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # noqa: ARG002
        pass


def _start_streaming_server():
    port = _free_port()
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", port), _StreamingHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return port, httpd


def test_http_get_bounds_streaming_body_read():
    """BUG-1047：流式端点不得让访问复核无限挂起（按总时限放弃）。"""
    port, httpd = _start_streaming_server()
    started = time.monotonic()
    try:
        probe = _http_get(f"http://127.0.0.1:{port}/api/events", timeout=0.2)
        elapsed = time.monotonic() - started
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert elapsed < 1.5
    assert probe.status_code == 200
    assert probe.content_length >= 1
    assert probe.note == "TIMEOUT"


def test_fetch_text_bounds_streaming_body_read():
    """BUG-1047：入口 HTML 拉取同样按总时限放弃，不无限等待。"""
    port, httpd = _start_streaming_server()
    started = time.monotonic()
    try:
        html = _fetch_text(f"http://127.0.0.1:{port}/", timeout=0.2)
        elapsed = time.monotonic() - started
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert html is None
    assert elapsed < 1.5
