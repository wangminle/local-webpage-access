"""W17 低优先级线索补核回归（锁初始化/原子写/MCP/一致性/可见性/分页）。"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_webpage_access import (
    build_sources,
    compose,
    consistency,
    directory_picker,
    gateway_switch,
    health,
    update_source,
    versions,
)
from local_webpage_access.errors import DirectoryPickerError
from local_webpage_access.paths import Workspace
from local_webpage_access.visibility_manager import (
    ManagerRequestContext,
    evaluate_manager_request,
    normalize_certificate_name,
    validate_management_certificate,
)
from local_webpage_access.visibility_policy import ManagementPolicy
from local_webpage_access.visibility_routes import (
    RouteEntry,
    compile_route_plan,
    manifest_target_fingerprint,
    route_response_marker,
)
from tests.scripts._helpers import make_static_manifest
from tests.scripts.test_compose import _mk_manifest


def _open_fd_count() -> int:
    for path in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(path):
            return len(os.listdir(path))
    raise AssertionError("no fd directory")


# ---- W17.1：锁初始化失败释放 FD / 原子写与私有权限 ------------------------


def test_gateway_switch_lock_init_failure_closes_fd(workspace: Workspace, monkeypatch) -> None:
    def boom(fd: int) -> None:  # noqa: ARG001
        raise RuntimeError("lock unsupported")

    monkeypatch.setattr(gateway_switch, "ensure_lockable", boom)
    before = _open_fd_count()
    with pytest.raises(RuntimeError, match="lock unsupported"):
        with gateway_switch._switch_lock(workspace):
            pass
    assert _open_fd_count() == before


@pytest.mark.parametrize(
    "locker,kind",
    [
        ("repo", update_source.acquire_repo_lock),
        ("workspace", update_source.acquire_workspace_lock),
        ("visibility", update_source.acquire_visibility_operation_lock),
    ],
)
def test_update_source_lock_init_failure_closes_fd(
    workspace: Workspace, tmp_path: Path, monkeypatch, locker: str, kind
) -> None:
    from local_webpage_access import file_lock

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(update_source, "_git_common_dir", lambda p: repo / ".git")

    def boom(fd: int) -> None:  # noqa: ARG001
        raise RuntimeError("lock init failed")

    monkeypatch.setattr(file_lock, "ensure_lockable", boom)
    before = _open_fd_count()
    if locker == "repo":
        with pytest.raises(RuntimeError, match="lock init failed"):
            kind(repo, workspace)
    else:
        with pytest.raises(RuntimeError, match="lock init failed"):
            kind(workspace.root)
    assert _open_fd_count() == before


@pytest.mark.parametrize("failure_index", [2, 3], ids=["workspace", "visibility"])
def test_update_locks_partial_acquire_failure_releases_all_fds(
    workspace: Workspace, tmp_path: Path, monkeypatch, failure_index: int
) -> None:
    from local_webpage_access import file_lock

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(update_source, "_git_common_dir", lambda p: repo / ".git")
    real_ensure = file_lock.ensure_lockable
    calls = {"n": 0}

    def fail_at_requested_lock(fd: int) -> None:
        calls["n"] += 1
        if calls["n"] == failure_index:
            raise RuntimeError("lock init failed")
        real_ensure(fd)

    monkeypatch.setattr(file_lock, "ensure_lockable", fail_at_requested_lock)
    before = _open_fd_count()
    with pytest.raises(RuntimeError, match="lock init failed"):
        update_source.acquire_update_locks(repo, workspace.root)
    assert _open_fd_count() == before

    # 包括第三把 visibility 锁失败在内，之前获取的全部内核锁都必须可重新获取。
    monkeypatch.setattr(file_lock, "ensure_lockable", real_ensure)
    locks = update_source.acquire_update_locks(repo, workspace.root)
    locks.close()


def test_compose_yaml_written_atomically_with_private_mode_and_keeps_old_on_failure(
    workspace: Workspace, monkeypatch
) -> None:
    m = _mk_manifest()
    path = compose.generate_compose(m, workspace, host_port=18000)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    old = path.read_text(encoding="utf-8")
    real_atomic = compose.atomic_write_text

    def boom(target: Path, content: str, **kwargs) -> None:
        if target == path:
            raise OSError("disk full")
        real_atomic(target, content, **kwargs)

    monkeypatch.setattr(compose, "atomic_write_text", boom)
    with pytest.raises(OSError, match="disk full"):
        compose.generate_compose(m, workspace, host_port=18001)
    assert path.read_text(encoding="utf-8") == old
    assert not list(path.parent.glob(f".{path.name}.*.tmp"))


def test_build_sources_registration_atomic_private_and_preserves_old_on_failure(
    workspace: Workspace, monkeypatch
) -> None:
    build_sources.record_source_failure(workspace, "registry.npmjs.org", error="502")
    health_path = build_sources._health_path(workspace)
    assert stat.S_IMODE(health_path.stat().st_mode) == 0o600
    old = health_path.read_text(encoding="utf-8")
    real_atomic = build_sources.atomic_write_text

    def boom(target: Path, content: str, **kwargs) -> None:
        if target == health_path:
            raise OSError("disk full")
        real_atomic(target, content, **kwargs)

    monkeypatch.setattr(build_sources, "atomic_write_text", boom)
    with pytest.raises(OSError, match="disk full"):
        build_sources.record_source_success(workspace, "registry.npmjs.org")
    assert health_path.read_text(encoding="utf-8") == old
    assert not list(health_path.parent.glob("*.tmp"))

    owner_path = build_sources._owner_path(workspace, "demo")
    build_sources.mark_build_owner(workspace, "demo", owner="manual", reason="lwa rebuild")
    assert stat.S_IMODE(owner_path.stat().st_mode) == 0o600
    assert json.loads(owner_path.read_text(encoding="utf-8"))["owner"] == "manual"


# ---- W17.2：启停互斥 / MCP / 一致性 / 探针 / 时区 / 目录选择 / 分页 --------


def test_stop_daemon_and_manager_entries_take_start_lock(workspace: Workspace, monkeypatch) -> None:
    import contextlib

    from local_webpage_access import daemon, manager_service

    calls = {"daemon": 0, "manager": 0}

    @contextlib.contextmanager
    def fake_daemon_lock(ws, **kwargs):  # noqa: ARG001
        calls["daemon"] += 1
        yield

    @contextlib.contextmanager
    def fake_manager_lock(ws, **kwargs):  # noqa: ARG001
        calls["manager"] += 1
        yield

    monkeypatch.setattr(daemon, "daemon_start_lock", fake_daemon_lock)
    monkeypatch.setattr(manager_service, "manager_start_lock", fake_manager_lock)
    assert daemon.stop_daemon(workspace) is True
    assert daemon.stop_daemon_internal(workspace) is True
    assert manager_service.stop_manager(workspace) is True
    assert manager_service.stop_manager_internal(workspace) is True
    assert calls == {"daemon": 2, "manager": 2}


def test_mcp_call_tool_runs_bridge_off_event_loop_and_redacts_errors(
    workspace: Workspace, monkeypatch
) -> None:
    from mcp.types import CallToolRequestParams

    from local_webpage_access.mcp.client_bridge import AgentBridge
    from local_webpage_access.mcp.server import build_server, uncaught_tool_error

    def slow(self, name: str, arguments: dict) -> tuple[dict, None]:  # noqa: ARG001
        time.sleep(0.25)
        return {"ok": True}, None

    monkeypatch.setattr(AgentBridge, "call_tool", slow)
    server = build_server(workspace)
    entry = server.get_request_handler("tools/call")
    assert entry is not None

    async def scenario():
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.02)

        task = asyncio.create_task(ticker())
        try:
            result = await entry.handler(
                None, CallToolRequestParams(name="lwa_get_capabilities", arguments={})
            )
        finally:
            task.cancel()
        return ticks, result

    ticks, result = asyncio.run(scenario())
    assert ticks >= 3, "同步 bridge 调用不应阻塞 MCP 事件循环"
    assert json.loads(result.content[0].text) == {"ok": True}

    # 异常文本先脱敏：凭据/URL token 不得原样进入 MCP 错误响应。
    leaked = RuntimeError(
        f"https://user:pw@example.test/path?token=supersecret123 {workspace.root}/secret"
    )
    err = uncaught_tool_error(leaked, workspace_root=workspace.root)
    assert "supersecret123" not in err["message"]
    assert "user:pw@" not in err["message"]
    assert str(workspace.root) not in err["message"]


def test_consistency_detects_missing_static_site_and_route_host_drift(
    workspace: Workspace, registry
) -> None:
    from local_webpage_access.models import NetworkConfig, StaticConfig

    manifest = make_static_manifest(
        "site",
        static=StaticConfig(
            hostPort=21001, routeMode="name", routeHost="site-a.example"
        ),
        network=NetworkConfig(hostPort=21001, routeMode="name", routeHost="site-a.example"),
    )
    manifest.save(workspace.app_manifest_path("site"))
    registry.upsert_from_manifest(manifest)

    manifests: dict = {}
    assert consistency.check_manifest_registry(workspace, registry, manifests) == []

    # routeHost 在 registry 副本中被改写 -> 报告漂移
    registry.upsert_static_site(
        "site",
        {"hostPort": 21001, "routeMode": "name", "routeHost": "site-b.example"},
    )
    drifts = consistency.check_manifest_registry(workspace, registry, {})
    assert any("routeHost 不一致" in d.message for d in drifts)

    # static_sites 子表缺失 -> 报告缺失登记
    registry.delete_static_site("site")
    drifts2 = consistency.check_manifest_registry(workspace, registry, {})
    assert any("缺少 static_sites 记录" in d.message for d in drifts2)


def test_health_probe_closes_responses_and_honors_method(monkeypatch) -> None:
    closed: list[str] = []

    class Resp:
        def __init__(self, status: int, tag: str) -> None:
            self.status = status
            self.tag = tag

        def getcode(self) -> int:
            return self.status

        def close(self) -> None:
            closed.append(self.tag)

    monkeypatch.setattr(
        health, "urlopen_direct", lambda url, timeout=2.0: (Resp(200, "http"),)[0]
    )
    assert health.http_ok(18080) == (True, 200)
    assert closed == ["http"]

    monkeypatch.setattr(
        health, "urlopen_direct", lambda url, timeout=2.0: (Resp(200, "api"),)[0]
    )
    assert health.api_probe(18080) == (True, "/health")
    assert closed == ["http", "api"]

    seen: dict[str, object] = {}

    def fake_open(target, timeout=2.0):  # noqa: ARG001
        seen["type"] = type(target).__name__
        seen["method"] = getattr(target, "method", None)
        seen["url"] = target if isinstance(target, str) else target.full_url
        return Resp(201, "probe")

    monkeypatch.setattr(health, "urlopen_direct", fake_open)
    from local_webpage_access.models import ProbeSpec

    passed, code = health.run_probe_spec(
        18080,
        ProbeSpec(path="/submit", method="POST", expectedStatus=201, source="declared"),
    )
    assert passed is True and code == 201
    assert seen["type"] == "Request" and seen["method"] == "POST"
    assert "/submit" in seen["url"]
    assert closed[-1] == "probe"


def test_systemd_timestamp_rejects_timezone_mismatch_and_accepts_match(
    workspace: Workspace, monkeypatch
) -> None:
    from local_webpage_access import autostart, service_intent

    monkeypatch.setattr(
        autostart, "service_supervision_mode", lambda name: autostart.SERVICE_MODE_SYSTEMD
    )
    monkeypatch.setattr(autostart, "systemd_unit_name", lambda name: f"lwa-{name}.service")
    monkeypatch.setattr(time, "tzname", ("CST", "CST"))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0,
            stdout="inactive\nTue 2026-08-18 14:03:11 CST\n",
            stderr="",
        ),
    )
    assert service_intent._gateway_supervised_down_since("gateway") is not None

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0,
            stdout="inactive\nTue 2026-08-18 14:03:11 EST\n",
            stderr="",
        ),
    )
    assert service_intent._gateway_supervised_down_since("gateway") is None


def test_directory_picker_linux_headless_is_errors_not_cancel(monkeypatch) -> None:
    monkeypatch.setattr(directory_picker.sys, "platform", "linux")
    monkeypatch.setattr(
        directory_picker.shutil, "which", lambda name: "/usr/bin/zenity" if name == "zenity" else None
    )

    def fake_run(cmd, **kwargs):  # noqa: ARG001
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout="",
            stderr="(zenity:123): Gtk-WARNING **: cannot open display: :99",
        )

    with pytest.raises(DirectoryPickerError) as exc:
        directory_picker.pick_directory(runner=fake_run)
    assert exc.value.code == "unavailable"


def test_daemon_stop_preserves_state_when_pid_identity_unreadable(workspace: Workspace, monkeypatch) -> None:
    from local_webpage_access import daemon as daemon_mod

    state = daemon_mod.DaemonState(enabled=True, pid=4242)
    daemon_mod.write_state(workspace, state)
    monkeypatch.setattr(daemon_mod, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(daemon_mod, "read_pid_cmdline", lambda pid: None)
    assert daemon_mod._stop_daemon_internal_locked(workspace) is False
    assert daemon_mod.read_state(workspace).pid == 4242


def test_tailscale_cache_start_stop_is_idempotent(monkeypatch) -> None:
    from local_webpage_access import tailscale_network

    monkeypatch.setattr(tailscale_network, "probe_tailscale", lambda: {"available": False})
    cache = tailscale_network.NetworkContextCache()
    cache.start()
    first = cache.thread
    cache.start()
    assert cache.thread is first
    cache.stop()
    cache.stop()
    assert first.is_alive() is False


def test_admin_port_allocation_is_stable_and_workspace_scoped(tmp_path: Path) -> None:
    from local_webpage_access.admin_port import ensure_admin_port, read_admin_port

    ws_a = Workspace(tmp_path / "a")
    ws_b = Workspace(tmp_path / "b")
    first = ensure_admin_port(ws_a)
    assert first == read_admin_port(ws_a)
    assert ensure_admin_port(ws_a) == first
    assert ensure_admin_port(ws_b) == read_admin_port(ws_b)
    assert first > 2019 and read_admin_port(ws_b) > 2019


def test_admin_port_concurrent_workspaces_never_share_allocation(
    tmp_path: Path, monkeypatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from local_webpage_access import admin_port
    from local_webpage_access.admin_port import ensure_admin_port, read_admin_port

    monkeypatch.setattr(
        admin_port,
        "_candidate_ports",
        lambda workspace: [20391, 20392],
    )
    monkeypatch.setattr(admin_port, "is_port_listening", lambda port: False)
    workspaces = [Workspace(tmp_path / name) for name in ("a", "b")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        allocated = list(pool.map(ensure_admin_port, workspaces))
    assert len(set(allocated)) == 2
    assert sorted(allocated) == [20391, 20392]
    assert [read_admin_port(ws) for ws in workspaces] == allocated
    assert ensure_admin_port(workspaces[0]) == allocated[0]


def test_manifest_fingerprint_uses_route_target_priority(workspace: Workspace) -> None:
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from tests.scripts._helpers import make_container_manifest

    manifest = make_container_manifest("demo")
    manifest.static = StaticConfig(
        hostPort=21001, routeMode="name", routeHost="static-alias"
    )
    manifest.container.routeMode = "port"
    manifest.container.routeHost = None
    manifest.network = NetworkConfig(
        hostPort=22001, routeMode="name", routeHost="network-alias"
    )
    manifest.save(workspace.app_manifest_path("demo"))
    fingerprint = manifest_target_fingerprint(workspace, "demo")
    assert fingerprint is not None
    assert fingerprint["route_mode"] == "name"
    assert fingerprint["route_host"] == "network-alias"


def test_build_and_version_lists_support_pagination_without_hard_cap(
    workspace: Workspace, registry
) -> None:
    from local_webpage_access.logging import now_iso

    registry.upsert_instance(
        {
            "id": "demo",
            "name": "demo",
            "version": "1",
            "kind": "python",
            "runtime": "docker-compose",
            "serving_mode": "container",
            "resource_profile": "small",
            "stack_json": "[]",
            "desired_state": "stopped",
            "status": "stopped",
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
    )
    ids = []
    for _ in range(3):
        bid = registry.add_build("demo", status="succeeded")
        registry.record_build_artifacts(
            bid, image_ref=f"lwa-demo:b{bid}", image_id=f"sha256:{bid}", source_hash="x"
        )
        ids.append(bid)
    page = registry.list_builds("demo", limit=2, offset=1)
    assert [r["id"] for r in page] == [ids[1], ids[0]]
    assert [r["id"] for r in registry.iter_builds("demo", page_size=2)] == list(reversed(ids))
    assert [r["id"] for r in versions.list_versions(registry, "demo", limit=1, offset=1)] == [
        ids[1]
    ]
    assert len(versions._all_builds(registry, "demo")) == 3


# ---- W17.3：可编译条目字段、指纹、本地会话来源与 IPv6 SAN -----------------


def _route_dict(**overrides) -> dict:
    base = dict(
        entry_id="app-a",
        workspace_id="ws-1",
        scope="private",
        access_mode="lan",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=8080,
        protocol="http",
        upstream_host="127.0.0.1",
        upstream_port=21001,
        instance_id="app-a",
        instance_identity="id-a",
        policy_revision=1,
        route_version=1,
        aliases=("one",),
        allowed_sources=("192.168.1.0/24",),
    )
    base.update(overrides)
    return base


def test_compile_route_plan_preserves_local_alias_prefixes_and_digest_changes() -> None:
    base = compile_route_plan("ws-1", [_route_dict()])
    with_prefix = compile_route_plan(
        "ws-1", [_route_dict(local_alias_prefixes=("app",))]
    )
    assert with_prefix.routes[0].local_alias_prefixes == ("app",)
    assert with_prefix.digest() != base.digest()
    # RouteEntry 输入路径同样保留（规范化去重排序）
    entry = RouteEntry(
        **{**_route_dict(), "local_alias_prefixes": ("b", "app", "b")}
    )
    plan = compile_route_plan("ws-1", [entry])
    assert plan.routes[0].local_alias_prefixes == ("app", "b")


def test_manifest_target_fingerprint_and_route_marker_cover_route_fields(
    workspace: Workspace,
) -> None:
    from local_webpage_access.models import StaticConfig

    m = make_static_manifest(
        "site",
        static=StaticConfig(hostPort=21001, routeHost="a.example", precompressed=False),
    )
    m.save(workspace.app_manifest_path("site"))
    fp1 = manifest_target_fingerprint(workspace, "site")
    assert fp1 is not None and "local_static" in fp1 and "route_host" in fp1
    m2 = make_static_manifest(
        "site",
        static=StaticConfig(
            hostPort=21001, routeHost="b.example", precompressed=True, routeMode="name"
        ),
    )
    m2.save(workspace.app_manifest_path("site"))
    fp2 = manifest_target_fingerprint(workspace, "site")
    assert fp2 != fp1

    r1 = compile_route_plan("ws-1", [_route_dict()]).routes[0]
    r2 = compile_route_plan("ws-1", [_route_dict(upstream_port=21002)]).routes[0]
    assert route_response_marker(r1) != route_response_marker(r2)
    r3 = compile_route_plan(
        "ws", [_route_dict(workspace_id="ws")]
    ).routes[0]
    assert route_response_marker(r1) != route_response_marker(r3)


def test_local_session_rejects_cross_site_write_without_token() -> None:
    policy = ManagementPolicy(scope="local")
    ctx = ManagerRequestContext(
        client_host="127.0.0.1",
        host_header="127.0.0.1:17800",
        method="POST",
        fetch_site="cross-site",
    )
    decision = evaluate_manager_request(policy, ctx)
    assert decision.local_session is True
    assert decision.write_allowed is False and decision.allowed is False
    # 同源/无头信息 + 同源 Origin 保持允许
    ok = evaluate_manager_request(
        policy,
        ManagerRequestContext(
            client_host="127.0.0.1",
            host_header="127.0.0.1:17800",
            method="POST",
            origin="http://127.0.0.1:17800",
            fetch_site="same-origin",
        ),
    )
    assert ok.allowed is True
    # 持有有效 token 的跨站写（如 CLI/脚本设置头）仍允许
    token_ok = evaluate_manager_request(policy, _ctx_with(fetch_site="cross-site", token_valid=True))
    assert token_ok.allowed is True


def _ctx_with(**overrides) -> ManagerRequestContext:
    base = dict(
        client_host="127.0.0.1",
        host_header="127.0.0.1:17800",
        method="POST",
    )
    base.update(overrides)
    return ManagerRequestContext(**base)


def test_ipv6_certificate_san_normalization(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access import visibility_manager

    assert normalize_certificate_name("[FD7A:115C:A1E0:0:0:0:0:1]") == "fd7a:115c:a1e0::1"
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("dummy", encoding="utf-8")
    key.write_text("dummy", encoding="utf-8")
    info = {
        "status": "ok",
        "sans": ["FD7A:115C:A1E0:0000:0000:0000:0000:0001"],
        "validity": {"valid": True, "expired": False, "notYetValid": False},
        "sha256": "aa",
    }
    monkeypatch.setattr(visibility_manager, "inspect_certificate", lambda p: info)
    monkeypatch.setattr(visibility_manager, "_run_openssl", lambda args: "PUBKEY")
    result = validate_management_certificate(
        cert, key, ["fd7a:115c:a1e0::1", "[FD7A:115C:A1E0::1]"]
    )
    assert result["ok"] is True, result


def test_preserve_live_revocations_writes_iso_local_offset_timestamp(
    workspace: Workspace, registry
) -> None:
    from local_webpage_access import port_migration
    from local_webpage_access.visibility_store import ensure_instance_identity

    state = ensure_instance_identity(registry, "demo", default_private=["lan"])
    assert state["identity"]
    applied = port_migration._preserve_live_revocations(
        workspace, {"identities": {"demo": {"identity": "other-identity"}}}
    )
    assert any("identity missing/changed" in item for item in applied)
    row = registry._fetchone("SELECT updated_at FROM visibility_identities WHERE instance_id = ?", ("demo",))
    assert row is not None
    stamp = str(row["updated_at"])
    # 与 now_iso() 同口径：YYYY-MM-DDTHH:MM:SS±HH:MM（不得是 UTC naive 空格格式）
    assert "T" in stamp and ("+" in stamp[10:] or "-" in stamp[10:])


def test_cutoff_comparison_handles_utc_naive_and_local_offset() -> None:
    from local_webpage_access.visibility_publish import _timestamp_le_cutoff

    cutoff = "2026-08-18T14:00:00+08:00"  # 06:00:00 UTC
    assert _timestamp_le_cutoff("2026-08-18 05:59:59", cutoff) is True
    assert _timestamp_le_cutoff("2026-08-18 06:00:01", cutoff) is False
    assert _timestamp_le_cutoff("2026-08-18T13:59:59+08:00", cutoff) is True
    assert _timestamp_le_cutoff("2026-08-18T14:00:01+08:00", cutoff) is False
    assert _timestamp_le_cutoff("", cutoff) is True


def test_gc_build_artifacts_processes_more_than_500_rows(
    workspace: Workspace, monkeypatch
) -> None:
    rows = [
        {
            "id": build_id,
            "status": "success",
            "image_ref": f"lwa-demo:b{build_id}",
            "image_id": "img-current",
        }
        for build_id in range(505, 0, -1)
    ]
    cleared: list[int] = []

    class FakeRegistry:
        def iter_builds(self, instance_id: str):  # noqa: ARG002
            return iter(rows)

        def clear_build_artifacts(self, build_id: int) -> None:
            cleared.append(build_id)

    monkeypatch.setattr(versions, "_image_rm", lambda ref: None)
    monkeypatch.setattr(versions, "image_inspect_status", lambda ref: "missing")
    result = versions.gc_build_artifacts(
        workspace,
        SimpleNamespace(imageRetention=3),
        FakeRegistry(),
        "demo",
        in_use_image_id="img-current",
    )
    assert len(result["kept"]) == 3
    assert len(result["removed"]) == 502
    assert len(result["cleaned"]) == 502
    assert 1 in result["cleaned"]
    assert cleared == result["cleaned"]


def test_manifest_fingerprint_changes_for_each_route_field_independently(
    workspace: Workspace,
) -> None:
    from local_webpage_access.models import StaticConfig

    def manifest(**kwargs) -> object:
        values = {
            "hostPort": 21001,
            "routeMode": "name",
            "routeHost": "a.example",
            "precompressed": False,
        }
        values.update(kwargs)
        return make_static_manifest("site", static=StaticConfig(**values))

    base = manifest()
    base.save(workspace.app_manifest_path("site"))
    baseline = manifest_target_fingerprint(workspace, "site")
    assert baseline is not None
    variants = [
        manifest(hostPort=21002),
        manifest(routeMode="port"),
        manifest(routeHost="b.example"),
        manifest(precompressed=True),
        manifest().model_copy(update={"sourceSyncHash": "sync-new"}),
        manifest().model_copy(update={"sourceZipHash": "zip-new"}),
    ]
    for variant in variants:
        variant.save(workspace.app_manifest_path("site"))
        assert manifest_target_fingerprint(workspace, "site") != baseline


def test_real_manager_api_enforces_sec_fetch_site_for_local_writes(
    workspace: Workspace, registry, config
) -> None:
    from fastapi.testclient import TestClient

    from local_webpage_access.config import load_config, new_workspace_config_text
    from local_webpage_access.manager_api import create_app, ensure_token

    workspace.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(workspace)
    assert config.visibility is not None
    token = ensure_token(workspace)
    app = create_app(workspace, config, registry, token=token)
    headers = {
        "Authorization": f"Bearer {token}",
        "Host": "127.0.0.1:17800",
    }
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        cross_site = client.post(
            "/api/instances/demo/start",
            headers={
                "Host": "127.0.0.1:17800",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        cross_site_with_token = client.post(
            "/api/instances/demo/start",
            headers={**headers, "Sec-Fetch-Site": "cross-site"},
        )
        same_origin = client.post(
            "/api/instances/demo/start",
            headers={**headers, "Sec-Fetch-Site": "same-origin"},
        )
    assert cross_site.status_code == 403
    assert cross_site_with_token.status_code != 403
    assert same_origin.status_code != 403
