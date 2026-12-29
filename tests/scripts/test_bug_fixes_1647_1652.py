"""CHK-666 发现的 BUG-1647～BUG-1652 专项回归测试。"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from local_webpage_access import doctor as doctor_mod
from local_webpage_access import port_migration as pm
from local_webpage_access.caddy_runtime import save_caddy_runtime, snapshot_caddy_runtime
from local_webpage_access.config import (
    NEW_HTTP_SHARE_PORT,
    NEW_PORT_POOL_END,
    NEW_PORT_POOL_START,
    load_config,
    new_workspace_config_text,
)
from local_webpage_access.doctor import RECOMMENDED_CADDY_VERSION, STATUS_WARN, check_caddy
from local_webpage_access.gateway_switch import switch_gateway
from local_webpage_access.models import InstanceManifest
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_routes import (
    compile_workspace_routes_from_state,
    render_plan_config,
)
from tests.scripts._caddy import adapt_caddyfile_text, caddy_binary, requires_caddy
from tests.scripts.test_audit_fixes_v0116_bugs import _seed_migration_ws, _seed_vis_workspace


def _proc(returncode: int, *, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


# ---- BUG-1647 ---------------------------------------------------------------


def test_bug1647_alias_prefix_strip_is_conditional_on_segment_and_missing_file(
    tmp_path: Path,
) -> None:
    ws, cfg, reg, _ = _seed_vis_workspace(tmp_path / "ws", alias="app")
    try:
        plan = compile_workspace_routes_from_state(ws, cfg, reg)
        caddyfile = render_plan_config(plan)
    finally:
        reg.close()
    pattern = re.compile(
        r"\t(@lwa_alias_strip_[0-9a-f]+) \{\n"
        r"\t\tpath /app /app/\*\n"
        r"\t\tnot file \{path\}\n"
        r"\t\}\n"
        r"\turi \1 strip_prefix /app\n"
    )
    match = pattern.search(caddyfile)
    assert match, caddyfile
    assert caddyfile.index(match.group(0)) < caddyfile.index("file_server")
    # 不再有会误剥 /app.js 的无条件指令。
    assert "\turi strip_prefix /app\n" not in caddyfile


@requires_caddy
def test_bug1647_conditional_static_rewrite_adapts_with_real_caddy(tmp_path: Path) -> None:
    ws, cfg, reg, _ = _seed_vis_workspace(tmp_path / "ws", alias="app")
    try:
        plan = compile_workspace_routes_from_state(ws, cfg, reg)
        caddyfile = render_plan_config(plan, admin_port=2019)
        adapt_caddyfile_text(caddyfile, tmp_path / "caddy")
    finally:
        reg.close()


@requires_caddy
def test_bug1647_real_caddy_requests_strip_only_alias_path_segment(tmp_path: Path) -> None:
    import os
    import socket
    import subprocess
    import time
    import urllib.error
    import urllib.request

    from local_webpage_access.visibility_routes import _render_static_directives

    ws, cfg, reg, _ = _seed_vis_workspace(tmp_path / "ws", alias="app")
    proc: subprocess.Popen[bytes] | None = None
    try:
        plan = compile_workspace_routes_from_state(ws, cfg, reg)
        route = next(r for r in plan.routes if r.scope == "local" and r.instance_id == "demo")
        public = ws.app_public("demo")
        files = {
            "index.html": "ROOT-INDEX\n",
            "app.js": "ROOT-APP-JS\n",
            "assets/a.js": "ASSET-JS\n",
            "app/real.txt": "REAL-APP-FILE\n",
            "real.txt": "STRIPPED-REAL\n",
            "app-other/a.js": "ORIGINAL-OTHER\n",
            "-other/a.js": "STRIPPED-OTHER\n",
            "-other/missing.txt": "STRIPPED-MISSING\n",
        }
        for rel, content in files.items():
            target = public / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        caddyfile = (
            "{\n\tauto_https off\n\tadmin off\n}\n"
            f"http://127.0.0.1:{port} {{\n" + "\n".join(_render_static_directives(route)) + "\n}\n"
        )
        cfg_path = tmp_path / "Caddyfile"
        cfg_path.write_text(caddyfile, encoding="utf-8")
        log_path = tmp_path / "caddy.log"
        env = os.environ.copy()
        env["XDG_DATA_HOME"] = str(tmp_path / "xdg-data")
        env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg-config")
        with log_path.open("wb") as log:
            proc = subprocess.Popen(
                [caddy_binary(), "run", "--config", str(cfg_path), "--adapter", "caddyfile"],
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def fetch(path: str) -> tuple[int, str]:
            try:
                with opener.open(f"http://127.0.0.1:{port}{path}", timeout=2) as resp:
                    return int(resp.status), resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                return int(exc.code), exc.read().decode("utf-8", "replace")

        deadline = time.monotonic() + 10
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(
                    f"Caddy 启动失败（exit={proc.returncode}）：\n"
                    + log_path.read_text(encoding="utf-8", errors="replace")
                )
            try:
                status, _ = fetch("/")
                if status == 200:
                    break
            except OSError as exc:
                last_err = exc
            time.sleep(0.05)
        else:
            pytest.fail(
                f"Caddy 未就绪：{last_err}\n"
                + log_path.read_text(encoding="utf-8", errors="replace")
            )

        assert fetch("/") == (200, "ROOT-INDEX\n")
        assert fetch("/app") == (200, "ROOT-INDEX\n")
        assert fetch("/app/") == (200, "ROOT-INDEX\n")
        assert fetch("/app/assets/a.js") == (200, "ASSET-JS\n")
        # 原路径存在真实文件时不得剥离成根目录同名文件。
        assert fetch("/app/real.txt") == (200, "REAL-APP-FILE\n")
        # 同字符串前缀但不是路径段边界的请求必须原样保留。
        assert fetch("/app.js") == (200, "ROOT-APP-JS\n")
        assert fetch("/app-other/a.js") == (200, "ORIGINAL-OTHER\n")
        assert fetch("/app-other/missing.txt")[0] == 404
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        reg.close()


def test_bug1647_rewrite_only_path_matchers_are_not_exposed_alias_paths() -> None:
    from local_webpage_access.visibility_apply import _collect_server_info

    server = {
        "routes": [
            {
                "match": [{"path": ["/app", "/app/*"]}],
                "handle": [{"handler": "rewrite", "strip_path_prefix": "/app"}],
            },
            {"handle": [{"handler": "file_server"}]},
            {
                "match": [{"path": ["/api/health"]}],
                "handle": [{"handler": "static_response"}],
            },
        ]
    }
    info = _collect_server_info(server)
    assert info["paths"] == {"/api/health"}
    assert info["fileServers"] == 1


# ---- BUG-1648 ---------------------------------------------------------------


def _patch_switch_io(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("local_webpage_access.gateway_switch._caddy_available", lambda: True)
    monkeypatch.setattr("local_webpage_access.gateway_switch.stop_gateway", lambda _w, _c: True)
    monkeypatch.setattr("local_webpage_access.gateway_switch.start_gateway", lambda *_a, **_k: 4242)
    monkeypatch.setattr(
        "local_webpage_access.gateway_switch.run_access_pass", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_switch.refresh_workspace_route_manifest",
        lambda *_a, **_k: None,
        raising=False,
    )


def test_bug1648_roundtrip_builtin_restores_suspended_internal_tls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_switch_io(monkeypatch)
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        cfg = load_config(ws)
        assert cfg.gatewayTls == "internal"
        to_builtin = switch_gateway(ws, cfg, reg, "builtin", review=False)
        assert to_builtin.ok, to_builtin.error
        paused = load_config(ws)
        assert paused.staticGateway == "builtin"
        assert paused.gatewayTls == "off"
        assert paused.gatewayTlsSuspended == "internal"
        raw = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
        assert raw["gatewayTlsSuspended"] == "internal"

        back = switch_gateway(ws, paused, reg, "caddy", review=False)
        assert back.ok, back.error
        restored = load_config(ws)
        assert restored.staticGateway == "caddy"
        assert restored.gatewayTls == "internal"
        assert restored.gatewayTlsSuspended is None
        raw_after = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
        assert "gatewayTlsSuspended" not in raw_after
    finally:
        reg.close()


def test_bug1648_caddy_switch_keeps_off_when_tls_was_originally_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_switch_io(monkeypatch)
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    raw = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    raw["gatewayTls"] = "off"
    raw.pop("gatewayTlsSuspended", None)
    ws.config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        cfg = load_config(ws)
        switch_gateway(ws, cfg, reg, "builtin", review=False)
        paused = load_config(ws)
        assert paused.gatewayTlsSuspended is None
        back = switch_gateway(ws, paused, reg, "caddy", review=False)
        assert back.ok, back.error
        assert load_config(ws).gatewayTls == "off"
    finally:
        reg.close()


# ---- BUG-1649 ---------------------------------------------------------------


def _completed_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str):
    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    monkeypatch.setattr(pm, "_port_bindable", lambda *_a, **_k: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda *_a, **_k: "closed")
    preview = pm.preview_port_migration(ws, listeners=[], host_reservations=[])
    result = pm.apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id=op,
        route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
        service_restarter=lambda *_a, **_k: {"ok": True},
        listeners=[],
        host_reservations=[],
    )
    assert result["status"] == "completed"
    return ws


@pytest.mark.parametrize("change", ["db", "manifest"])
def test_bug1649_rollback_rejects_post_migration_existing_instance_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    ws = _completed_migration(tmp_path, monkeypatch, f"op-update-{change}")
    manifest_path = ws.app_manifest_path("demo")
    manifest = InstanceManifest.load(manifest_path)
    manifest.name = "renamed-demo"
    manifest.version = "2"
    manifest.save(manifest_path)
    if change == "db":
        import sqlite3

        with sqlite3.connect(ws.db_path) as conn:
            conn.execute(
                "UPDATE instances SET name = ?, version = ? WHERE id = ?",
                ("renamed-demo", "2", "demo"),
            )
        # 即便 manifest 被回改与快照一致，DB 中的更新也必须被识别。
        snap = pm._snapshot_root(ws) / "files" / "apps" / "demo" / "local-web.json"
        manifest_path.write_bytes(snap.read_bytes())

    with pytest.raises(pm.PortMigrationError) as exc:
        pm.rollback_port_migration(ws, operation_id=f"op-update-{change}")
    assert exc.value.code == "post_migration_writes_detected"
    assert pm.read_port_migration_journal(ws)["status"] == "completed"
    assert load_config(ws).managerPort == 17800  # 迁移结果未被回滚覆盖
    if change == "db":
        reg = Registry(ws.db_path)
        reg.open()
        try:
            row = reg.get_instance("demo")
            assert row is not None and row["name"] == "renamed-demo" and row["version"] == "2"
        finally:
            reg.close()
    else:
        preserved = InstanceManifest.load(manifest_path)
        assert preserved.name == "renamed-demo" and preserved.version == "2"


# ---- BUG-1650 ---------------------------------------------------------------


def _seed_missing_port_key_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    raw = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    raw["managerHost"] = "0.0.0.0"
    for key in ("portPool", "staticGatewayPort", "gatewayTlsPort", "managerTlsPort"):
        raw.pop(key, None)
    ws.config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(pm, "_port_bindable", lambda *_a, **_k: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda *_a, **_k: "closed")
    return ws


def test_bug1650_rollback_removes_migrated_default_keys_and_preserves_nonport_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _seed_missing_port_key_workspace(tmp_path, monkeypatch)
    preview = pm.preview_port_migration(ws, listeners=[], host_reservations=[])
    result = pm.apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-missing-keys",
        route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
        service_restarter=lambda *_a, **_k: {"ok": True},
        listeners=[],
        host_reservations=[],
    )
    assert result["status"] == "completed"
    live = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    assert live["staticGatewayPort"] == NEW_HTTP_SHARE_PORT
    assert live["gatewayPlainPort"] is None
    assert live["portPool"] == {"start": NEW_PORT_POOL_START, "end": NEW_PORT_POOL_END}

    # 迁移后修改非端口项，触发现有局部还原路径。
    live["logLevel"] = "DEBUG"
    ws.config_path.write_text(yaml.safe_dump(live, sort_keys=False), encoding="utf-8")

    rb = pm.rollback_port_migration(
        ws,
        operation_id="op-missing-keys",
        route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
        service_restarter=lambda *_a, **_k: {"ok": True},
    )
    assert rb["status"] == "rolled_back"
    restored_raw = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    assert restored_raw["logLevel"] == "DEBUG"  # 非端口修改保留
    for key in (
        "staticGatewayPort",
        "gatewayPlainPort",
        "gatewayTlsPort",
        "managerTlsPort",
        "portPool",
    ):
        assert key not in restored_raw, f"{key} 迁移新增键应被删除而非写成 null"
    restored = load_config(ws)
    assert restored.managerPort == 17801
    assert restored.staticGatewayPort == 8080  # 缺省键恢复默认启用，不是 null
    assert restored.gatewayPlainPort is None
    assert restored.gatewayTlsPort == 8443
    assert restored.managerTlsPort == 9443
    assert (restored.portPool.start, restored.portPool.end) == (18000, 19999)
    # 迁移收紧的 managerHost 不应被回滚放宽。
    assert restored.managerHost == "127.0.0.1"


def test_bug1650_rollback_keeps_post_migration_disabled_plaintext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _seed_missing_port_key_workspace(tmp_path, monkeypatch)
    preview = pm.preview_port_migration(ws, listeners=[], host_reservations=[])
    pm.apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-disable-plain",
        route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
        service_restarter=lambda *_a, **_k: {"ok": True},
        listeners=[],
        host_reservations=[],
    )
    live = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    live["staticGatewayPort"] = None
    live["gatewayPlainPort"] = None
    ws.config_path.write_text(yaml.safe_dump(live, sort_keys=False), encoding="utf-8")

    rb = pm.rollback_port_migration(
        ws,
        operation_id="op-disable-plain",
        route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
        service_restarter=lambda *_a, **_k: {"ok": True},
    )
    assert rb["status"] == "rolled_back"
    raw = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    # 用户在迁移后显式写入关闭值：回滚不得重新启用明文入口。
    assert raw.get("staticGatewayPort") is None
    assert raw.get("gatewayPlainPort") is None
    cfg = load_config(ws)
    assert cfg.staticGatewayPort is None and cfg.gatewayPlainPort is None


# ---- BUG-1651 ---------------------------------------------------------------


def test_bug1651_legacy_route_applier_preserves_spa_history_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg, _ = _seed_migration_ws(
        tmp_path / "ws",
        gateway_tls="off",
        legacy_model=True,
        runtime_kind="static",
        backend_port=18010,
    )
    reg.close()
    manifest_path = ws.app_manifest_path("demo")
    manifest = InstanceManifest.load(manifest_path)
    manifest.entry.build = "npm run build"
    manifest.save(manifest_path)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway._admin_alive",
        lambda self: False,
    )

    result = pm._default_route_applier(ws, load_config(ws))
    assert result["ok"] is True
    site_conf = ws.static_sites / "demo.conf"
    assert site_conf.is_file()
    assert "try_files {path} {path}/ /index.html" in site_conf.read_text(encoding="utf-8")


# ---- BUG-1652 ---------------------------------------------------------------


def test_bug1652_macos_bare_caddy_resolves_process_path_not_doctor_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    (ws.static_gateway / "Caddyfile").parent.mkdir(parents=True, exist_ok=True)
    (ws.static_gateway / "Caddyfile").write_text(":8080 {}\n", encoding="utf-8")
    (ws.run / "caddy.pid").write_text("4242\n", encoding="utf-8")

    actual = tmp_path / "opt" / "homebrew" / "Cellar" / "caddy" / "2.11.9" / "bin" / "caddy"
    actual.parent.mkdir(parents=True, exist_ok=True)
    actual.write_bytes(b"caddy-2.11.9-fake")
    old = tmp_path / "usr" / "local" / "bin" / "caddy"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"caddy-2.11.4-fake")

    monkeypatch.setattr(doctor_mod, "_pid_alive_local", lambda _pid: True)
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda _pid: f"caddy run --config {ws.static_gateway}/Caddyfile --adapter caddyfile",
    )
    monkeypatch.setattr(doctor_mod, "_darwin_process_executable", lambda _pid: str(actual))
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda _name: str(old))
    metadata = snapshot_caddy_runtime(str(actual))
    assert metadata is not None
    save_caddy_runtime(ws.root, metadata)

    running = doctor_mod._running_caddy_binary(ws.root)
    assert running == (4242, str(actual))

    def runner(cmd, **_kwargs):
        if cmd == ["caddy", "version"]:
            return _proc(0, stdout="v2.11.4\n")
        if cmd == [str(actual), "version"]:
            return _proc(0, stdout=f"v{RECOMMENDED_CADDY_VERSION}\n")
        raise AssertionError(cmd)

    result = check_caddy(load_config(ws), runner=runner, workspace_root=ws.root)
    assert result.status == STATUS_WARN  # PATH 上仍是旧二进制，需清理
    assert "实际运行 Caddy v2.11.4" not in result.message
    assert "已在进程启动后变化" not in result.message
    assert "需受控重启" not in result.message


def test_bug1652_bare_caddy_falls_back_to_runtime_record_then_refuses_path_guess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    (ws.static_gateway / "Caddyfile").parent.mkdir(parents=True, exist_ok=True)
    (ws.static_gateway / "Caddyfile").write_text(":8080 {}\n", encoding="utf-8")
    (ws.run / "caddy.pid").write_text("4242\n", encoding="utf-8")
    actual = tmp_path / "opt" / "homebrew" / "bin" / "caddy"
    actual.parent.mkdir(parents=True, exist_ok=True)
    actual.write_bytes(b"caddy-fake")

    monkeypatch.setattr(doctor_mod, "_pid_alive_local", lambda _pid: True)
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda _pid: f"caddy run --config {ws.static_gateway}/Caddyfile",
    )
    monkeypatch.setattr(doctor_mod, "_darwin_process_executable", lambda _pid: None)
    monkeypatch.setattr(
        doctor_mod.shutil,
        "which",
        lambda _name: (_ for _ in ()).throw(AssertionError("不应按 doctor PATH 猜测")),
    )
    assert doctor_mod._running_caddy_binary(ws.root)[2] is False  # 无启动记录不猜测

    metadata = snapshot_caddy_runtime(str(actual))
    assert metadata is not None
    save_caddy_runtime(ws.root, metadata)
    assert doctor_mod._running_caddy_binary(ws.root) == (4242, str(actual))


@requires_caddy
def test_bug1647_runtime_config_matches_real_caddy_adapt(tmp_path: Path) -> None:
    """真实 caddy adapt 产物必须通过 runtime_config_matches，不得把本机条件 strip_prefix 误判为残留路径。"""
    from local_webpage_access.visibility_apply import runtime_config_matches

    ws, cfg, reg, _ = _seed_vis_workspace(tmp_path / "ws", alias="app")
    try:
        plan = compile_workspace_routes_from_state(ws, cfg, reg)
        caddyfile = render_plan_config(plan, admin_port=2019)
    finally:
        reg.close()
    actual = adapt_caddyfile_text(caddyfile, tmp_path / "caddy")
    ok, detail = runtime_config_matches(actual, plan)
    assert ok is True, detail


def test_bug1649_rollback_allows_post_migration_derived_network_url_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """迁移后后台仅刷新派生的 network URL/外部观测（无人工配置改动）时，不得误拦截正常回滚。"""
    import json

    ws = _completed_migration(tmp_path, monkeypatch, "op-derived-network-urls")
    manifest_path = ws.app_manifest_path("demo")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    net = dict(data.get("network") or {})
    net["lanUrl"] = "https://10.0.0.2:17843/demo/"
    net["routeUrl"] = "https://10.0.0.2:17843/demo/"
    net["healthUrl"] = "http://127.0.0.1:18010/"
    net["externalLanObservation"] = {"ok": True, "checkedAt": "2026-12-29T16:00:00+08:00"}
    data["network"] = net
    manifest_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    rb = pm.rollback_port_migration(
        ws,
        operation_id="op-derived-network-urls",
        route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
        service_restarter=lambda *_a, **_k: {"ok": True},
    )
    assert rb["status"] == "rolled_back"
