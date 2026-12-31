"""CHK-666 发现的 BUG-1647～BUG-1652 专项回归测试。"""

from __future__ import annotations

import json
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
    Config,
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


# ---- BUG-1655 / BUG-1656 / BUG-1657 / BUG-1659 ------------------------------


def test_bug1655_rollback_allows_container_id_change_but_blocks_image_id_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1655：迁移重建过的容器再次启动更换 containerId 不应被误拦回滚；但重建镜像（imageId 变化）仍须拦截。"""
    import json

    from local_webpage_access.models import ContainerConfig, Runtime, ServingMode

    ws = _completed_migration(tmp_path, monkeypatch, "op-bug1655")
    snap_dir = Path(pm.read_port_migration_journal(ws)["snapshotDir"])
    # 给快照和现场都补一份 container 块，模拟容器实例迁移后重启仅变化 containerId。
    for mpath in (snap_dir / "files" / "apps" / "demo" / "local-web.json", ws.app_manifest_path("demo")):
        data = json.loads(mpath.read_text(encoding="utf-8"))
        data["runtime"] = Runtime.DOCKER_COMPOSE.value
        data["servingMode"] = ServingMode.CONTAINER.value
        data["container"] = ContainerConfig(
            projectName="lwa-demo",
            serviceName="app",
            imageId="sha256:orig-img",
            containerId="cid-before-restart",
            internalPort=8000,
            hostPort=int((data.get("static") or {}).get("hostPort") or 18010),
            composePath=str(ws.apps / "demo" / "docker" / "compose.yaml"),
            dockerfilePath=str(ws.apps / "demo" / "docker" / "Dockerfile"),
        ).model_dump(mode="json")
        mpath.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 1) 仅 containerId 变化 → 比较视图一致，允许检查通过
    live_path = ws.app_manifest_path("demo")
    live_data = json.loads(live_path.read_text(encoding="utf-8"))
    live_data["container"]["containerId"] = "cid-after-restart"
    live_path.write_text(json.dumps(live_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    snap_manifest = json.loads((snap_dir / "snapshot.json").read_text(encoding="utf-8"))
    pm._check_no_post_migration_instances(ws, snap_dir, snap_manifest)

    # 2) imageId 变化（迁移后真正重建了镜像）→ 仍须拒绝整库回滚
    live_data["container"]["imageId"] = "sha256:rebuilt-img"
    live_path.write_text(json.dumps(live_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(pm.PortMigrationError) as exc_info:
        pm._check_no_post_migration_instances(ws, snap_dir, snap_manifest)
    assert exc_info.value.code == "post_migration_writes_detected"


def test_bug1656_rollback_retry_after_failure_preserves_tightened_manager_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1656：已完成迁移首次回滚失败（rollback_failed）后重试，managerHost 仍须保持 127.0.0.1。"""
    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    raw_init = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    raw_init["managerHost"] = "0.0.0.0"
    ws.config_path.write_text(
        yaml.safe_dump(raw_init, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    monkeypatch.setattr(pm, "_port_bindable", lambda *_a, **_k: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda *_a, **_k: "closed")
    preview = pm.preview_port_migration(ws, listeners=[], host_reservations=[])
    applied = pm.apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-bug1656",
        route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
        service_restarter=lambda *_a, **_k: {"ok": True},
        listeners=[],
        host_reservations=[],
    )
    assert applied["status"] == "completed"
    # 迁移后人工把 managerHost 收紧为 127.0.0.1
    raw = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    raw["managerHost"] = "127.0.0.1"
    ws.config_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")

    # 首次回滚在恢复主机保留阶段失败 → journal.status 变为 rollback_failed
    orig_restore_host = pm._restore_host_reservations_for_workspace
    monkeypatch.setattr(
        pm,
        "_restore_host_reservations_for_workspace",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("injected rollback fail")),
    )
    with pytest.raises(pm.PortMigrationError):
        pm.rollback_port_migration(
            ws,
            operation_id="op-bug1656",
            route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
            service_restarter=lambda *_a, **_k: {"ok": True},
        )
    journal = pm.read_port_migration_journal(ws)
    assert journal is not None and journal["status"] == "rollback_failed"
    assert yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))["managerHost"] == "127.0.0.1"

    # 重试回滚成功 → 仍须保留 127.0.0.1，不得放宽回 0.0.0.0
    monkeypatch.setattr(pm, "_restore_host_reservations_for_workspace", orig_restore_host)
    rb = pm.rollback_port_migration(
        ws,
        operation_id="op-bug1656",
        route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
        service_restarter=lambda *_a, **_k: {"ok": True},
    )
    assert rb["status"] == "rolled_back"
    final_raw = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    assert final_raw["managerHost"] == "127.0.0.1"


def test_bug1657_rollback_rejects_invalid_merged_config_without_corrupting_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1657：局部配置还原与迁移后人工修改产生端口冲突时，必须报错中止且不得写出无法加载的配置。"""
    ws = _completed_migration(tmp_path, monkeypatch, "op-bug1657")
    # 迁移后人工把 managerTlsPort 改为 8443（与默认 gatewayTlsPort=8443 冲突；当前 gatewayTlsPort=17843 合法）
    raw = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    raw["managerTlsPort"] = 8443
    ws.config_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    assert load_config(ws).managerTlsPort == 8443

    # 回滚尝试删除迁移新增的 gatewayTlsPort（恢复默认 8443）与 managerTlsPort=8443 冲突 → 必须报错且原文件仍可加载
    with pytest.raises(pm.PortMigrationError):
        pm.rollback_port_migration(
            ws,
            operation_id="op-bug1657",
            route_applier=lambda *_a, **_k: {"ok": True, "status": "verified"},
            service_restarter=lambda *_a, **_k: {"ok": True},
        )
    reloaded = load_config(ws)
    assert reloaded.managerTlsPort == 8443
    assert reloaded.gatewayTlsPort == 17843


def test_bug1659_cli_alias_set_skip_compat_check_wording_and_rebuild_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-1659：CLI --skip-compat-check 帮助文案与输出同步跳过入口 HTML 守卫并提示 rebuild，不误报未监听。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import alias as alias_cli
    from local_webpage_access.path_alias import PathAliasResult

    runner = CliRunner()
    help_res = runner.invoke(alias_cli.app, ["set", "--help"])
    assert help_res.exit_code == 0
    assert "入口 HTML" in help_res.output
    assert "活验证" in help_res.output

    class _DummyReg:
        def close(self) -> None:
            return None

    monkeypatch.setattr(alias_cli, "open_workspace_registry", lambda: (object(), object(), _DummyReg()))
    monkeypatch.setattr(
        "local_webpage_access.path_alias.set_instance_path_alias",
        lambda *_a, **_k: PathAliasResult(
            instance_id="m5",
            alias="translation-workbench",
            route_url="https://10.0.0.1:17843/translation-workbench/",
            alias_entry_enabled=True,
            gateway_reloaded=True,
            unchanged=False,
            html_verified=False,
            live_verified=False,
            compat_check_skipped=True,
            rebuild_recommended=True,
        ),
    )
    res = runner.invoke(alias_cli.app, ["set", "m5", "translation-workbench", "--skip-compat-check"])
    assert res.exit_code == 0, res.output
    assert "已跳过入口 HTML 守卫与别名活验证" in res.output
    assert "lwa rebuild m5" in res.output
    assert "实例可能未监听" not in res.output

    # clear 同样在 rebuild_recommended=True 时提示 lwa rebuild
    monkeypatch.setattr(
        "local_webpage_access.path_alias.set_instance_path_alias",
        lambda *_a, **_k: PathAliasResult(
            instance_id="m5",
            alias=None,
            route_url=None,
            alias_entry_enabled=False,
            gateway_reloaded=True,
            unchanged=False,
            rebuild_recommended=True,
        ),
    )
    clear_res = runner.invoke(alias_cli.app, ["clear", "m5"])
    assert clear_res.exit_code == 0, clear_res.output
    assert "lwa rebuild m5" in clear_res.output


# ---- BUG-1667：静态 enable 须先落盘 manifest 再启用网关，避免并发 reload 撤路由 ---


def test_bug1667_enable_static_persists_manifest_before_gateway_enable_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1667：demo 启用静态站后窗口内 other 触发工作区 reload，demo 路由不得被撤掉；失败须回滚。"""
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.hosting import _enable_static, host_static
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        Kind,
        ResourceProfile,
        Runtime,
        ServingMode,
        Status,
    )
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
        write_route_manifest,
    )

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    cfg = cfg.model_copy(update={"portRangeStart": 18200, "portRangeEnd": 18250})
    reg = Registry(ws.db_path)
    reg.open()
    try:
        for iid in ("demo", "other"):
            cur = ws.app_current(iid)
            cur.mkdir(parents=True, exist_ok=True)
            (cur / "index.html").write_text(f"<h1>{iid}</h1>", encoding="utf-8")
            ws.app_public(iid).mkdir(parents=True, exist_ok=True)
            m = InstanceManifest(
                id=iid,
                name=iid,
                version="1.0.0",
                kind=Kind.STATIC,
                runtime=Runtime.SHARED_STATIC,
                servingMode=ServingMode.SHARED_STATIC,
                resourceProfile=ResourceProfile.TINY,
                status=Status.STOPPED,
                desiredState=DesiredState.STOPPED,
            )
            m.save(ws.app_manifest_path(iid))
            reg.upsert_from_manifest(m)

        def _fake_sync(self, *, local_static_overrides=None, **_kw):
            from local_webpage_access.visibility_apply import _write_state

            r = Registry(ws.db_path)
            r.open()
            try:
                plan = compile_workspace_routes_from_state(
                    ws, cfg, r, local_static_overrides=local_static_overrides
                )
            finally:
                r.close()
            write_route_manifest(ws, plan)
            _write_state(
                ws,
                {
                    "status": "verified",
                    "stage": "verified",
                    "applied_digest": plan.digest(),
                    "applied_plan": plan.to_dict(),
                    "block_reuse": False,
                },
            )
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", _fake_sync)
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(StaticGateway, "health_check", lambda self, port, **kw: True)

        orig_enable = StaticGateway.enable
        interleaved = {"done": False}

        def _interleaving_enable(self, instance_id, host_port, root, **kw):
            orig_enable(self, instance_id, host_port, root, **kw)
            # 模拟 demo enable 返回后、host_static 尚未 save 前，other 触发工作区级 reload
            if instance_id == "demo" and not interleaved["done"]:
                interleaved["done"] = True
                StaticVisibilityGateway(ws, cfg).sync_workspace_routes()

        monkeypatch.setattr(StaticGateway, "enable", _interleaving_enable)

        demo_manifest = host_static(ws, cfg, reg, "demo")
        assert interleaved["done"] is True
        assert demo_manifest.network.hostPort is not None
        gw = StaticGateway(ws, cfg)
        assert gw.has_static_route("demo", demo_manifest.network.hostPort) is True

        # 失败回滚：gateway.enable 抛错时必须恢复磁盘 manifest 原貌并释放新分配端口
        other_path = ws.app_manifest_path("other")
        before_bytes = other_path.read_text(encoding="utf-8")
        other_manifest = InstanceManifest.load(other_path)
        monkeypatch.setattr(
            StaticGateway,
            "enable",
            lambda *a, **k: (_ for _ in ()).throw(GatewayError("simulated fail")),
        )
        with pytest.raises(GatewayError, match="simulated fail"):
            _enable_static(ws, cfg, reg, "other", other_manifest, ws.app_public("other"))
        assert other_path.read_text(encoding="utf-8") == before_bytes
        assert other_manifest.static is None
        assert reg.allocated_ports() == [demo_manifest.network.hostPort]
    finally:
        reg.close()


# ---- BUG-1668：visibility 分支 _sync_alias_port 异常降级 + 静态丢路由补齐 ----


def test_bug1668_sync_alias_port_visibility_catches_reload_error_and_heals_static(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1668：新模型容器 reload_all 失败不得把已成功的 restart 标成 failed；静态丢路由可补齐。"""
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.lifecycle import _sync_alias_port, restart_instance
    from local_webpage_access.models import (
        ContainerConfig,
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
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_routes import RoutePlan, write_route_manifest

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        # 1. 容器实例带别名，restart 成功但 reload_all 抛错 → restart 仍成功且 lastOperation=succeeded
        ws.app_docker("app").mkdir(parents=True, exist_ok=True)
        (ws.app_docker("app") / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        app_m = InstanceManifest(
            id="app",
            name="app",
            version="1.0.0",
            kind=Kind.PYTHON,
            runtime=Runtime.DOCKER_COMPOSE,
            servingMode=ServingMode.CONTAINER,
            resourceProfile=ResourceProfile.SMALL,
            status=Status.RUNNING,
            desiredState=DesiredState.RUNNING,
            container=ContainerConfig(
                projectName="lwa-app",
                composePath="docker/compose.yaml",
                dockerfilePath="docker/Dockerfile",
                image="lwa-app:latest",
                containerName="lwa-app",
                internalPort=8000,
                hostPort=18010,
                routeMode="name",
                routeHost="my-app",
            ),
            network=NetworkConfig(hostPort=18010, routeMode="name", routeHost="my-app"),
        )
        app_m.save(ws.app_manifest_path("app"))
        reg.upsert_from_manifest(app_m)
        write_route_manifest(ws, RoutePlan(workspace_id="ws", routes=()))

        monkeypatch.setattr(
            "local_webpage_access.visibility_runtime.assert_workspace_startable", lambda *a, **k: None
        )
        monkeypatch.setattr(
            "local_webpage_access.visibility_service.verify_workspace_host", lambda *a, **k: None
        )
        monkeypatch.setattr(
            "local_webpage_access.lifecycle._is_deployed_container", lambda *_a, **_k: True
        )
        monkeypatch.setattr(
            "local_webpage_access.lifecycle._deployed_action", lambda *a, **k: ("none", [])
        )
        monkeypatch.setattr(
            "local_webpage_access.hosting.stop_or_abort", lambda *a, **k: None
        )
        monkeypatch.setattr(
            "local_webpage_access.hosting.start_container", lambda *a, **k: app_m
        )
        monkeypatch.setattr(
            "local_webpage_access.path_alias.maybe_verify_alias_after_start", lambda *a, **k: None
        )
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        reload_calls = {"n": 0}

        def _boom_reload(self):
            reload_calls["n"] += 1
            raise GatewayError("caddy reload transient error")

        monkeypatch.setattr(StaticGateway, "reload_all", _boom_reload)

        res = restart_instance(ws, cfg, reg, "app")
        assert reload_calls["n"] == 1
        assert res.lastOperation is not None
        assert res.lastOperation["status"] == "succeeded"
        row = reg.get_instance("app")
        assert json.loads(row["last_operation_json"])["status"] == "succeeded"

        # 2. shared-static 在 visibility 分支缺少本机路由时应尝试 reload_all 补齐（即使无别名）
        static_m = InstanceManifest(
            id="st",
            name="st",
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.RUNNING,
            desiredState=DesiredState.RUNNING,
            static=StaticConfig(root="public", gateway="caddy", hostPort=18011, enabled=True),
            network=NetworkConfig(hostPort=18011),
        )
        static_m.save(ws.app_manifest_path("st"))
        reg.upsert_from_manifest(static_m)

        # reload_all 失败时返回 False 且不抛出
        assert _sync_alias_port(ws, cfg, "st", static_m) is False
        assert reload_calls["n"] == 2

        # reload_all 成功时返回 True
        ok_calls = {"n": 0}
        monkeypatch.setattr(
            StaticGateway, "reload_all", lambda self: ok_calls.__setitem__("n", ok_calls["n"] + 1)
        )
        assert _sync_alias_port(ws, cfg, "st", static_m) is True
        assert ok_calls["n"] == 1

        # 路由已存在时不再多余 reload
        monkeypatch.setattr(StaticGateway, "has_static_route", lambda self, iid, port=None: True)
        assert _sync_alias_port(ws, cfg, "st", static_m) is False
        assert ok_calls["n"] == 1
    finally:
        reg.close()


# ---- BUG-1669：进程中断后无 finishedAt 的在途操作须自动释放，不永久锁死按钮 ----


def test_bug1669_interrupted_restart_operation_unlocks_status_and_ui_buttons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1669：restart 写入 status=running 后进程中断，状态查询与管理页按钮不得永久禁用。"""
    import subprocess
    from local_webpage_access.lifecycle import instance_lock
    from local_webpage_access.logging import now_iso
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        Kind,
        ResourceProfile,
        Runtime,
        ServingMode,
        Status,
    )
    from local_webpage_access import status as status_mod

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    cfg = Config()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        m = InstanceManifest(
            id="demo",
            name="demo",
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.RUNNING,
            desiredState=DesiredState.RUNNING,
        )
        m.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(m)
        monkeypatch.setattr(
            status_mod,
            "_resolve_network_urls",
            lambda *a, **k: dict(
                lan_url=None,
                route_host=None,
                route_url=None,
                current_lan_ip=None,
                persisted_lan_ip=None,
                lan_address_stale=False,
                lan_url_source="test",
            ),
        )

        # 场景 1：带已退出 PID 的未收尾 restart → 读路径自动归一为 failed + finishedAt（不写库）
        dead_op = {
            "kind": "restart",
            "status": "running",
            "startedAt": now_iso(),
            "source": "restart",
            "pid": 99999999,
        }
        reg.update_last_operation("demo", dead_op)
        snap = status_mod.instance_status(ws, cfg, reg, "demo")
        assert snap.last_operation is not None
        assert snap.last_operation["status"] == "failed"
        assert snap.last_operation.get("finishedAt")
        # 保持读路径零写入副作用
        raw_after_read = json.loads(reg.get_instance("demo")["last_operation_json"])
        assert raw_after_read["status"] == "running" and "finishedAt" not in raw_after_read

        # 真实前端 helpers.js 验证：按钮不再 disabled，徽标不卡在「重启中…」
        helpers_path = (
            Path(__file__).resolve().parents[2]
            / "src"
            / "local_webpage_access"
            / "manager_static"
            / "helpers.js"
        )
        payload = json.dumps(snap.to_dict(), ensure_ascii=False)
        node_code = f"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert");
const ctx = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext(fs.readFileSync({json.dumps(str(helpers_path))}, "utf8"), ctx);
const L = ctx.window.LWA;
const row = {payload};
assert.strictEqual(L.activeOperation(row), null);
const html = L.rowHtml(row, {{}}, "lan", null);
assert.doesNotMatch(html, /重启中/);
assert.doesNotMatch(html, /data-op="restart"[^>]+disabled/);
assert.doesNotMatch(html, /data-op="rebuild"[^>]+disabled/);
assert.match(html, /badge-running[^>]*>运行中</);
assert.match(html, /最近一次重启 · 失败/);
"""
        proc = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr or proc.stdout

        # 场景 2：无 PID 历史格式，持锁期间仍为 running，释锁后自动释放
        legacy_op = {
            "kind": "restart",
            "status": "running",
            "startedAt": now_iso(),
            "source": "restart",
        }
        reg.update_last_operation("demo", legacy_op)
        with instance_lock(ws, "demo"):
            live_snap = status_mod.instance_status(ws, cfg, reg, "demo")
            assert live_snap.last_operation is not None
            assert live_snap.last_operation["status"] == "running"
            assert not live_snap.last_operation.get("finishedAt")
        unlocked_snap = status_mod.instance_status(ws, cfg, reg, "demo")
        assert unlocked_snap.last_operation is not None
        assert unlocked_snap.last_operation["status"] == "failed"
        assert unlocked_snap.last_operation.get("finishedAt")

        # 场景 3：sync_status 写路径会持久化回收该孤儿操作
        monkeypatch.setattr(
            "local_webpage_access.lifecycle.observe_status", lambda *a, **k: Status.RUNNING
        )
        status_mod.sync_status(ws, cfg, reg, "demo")
        persisted = json.loads(reg.get_instance("demo")["last_operation_json"])
        assert persisted["status"] == "failed"
        assert persisted.get("finishedAt")
    finally:
        reg.close()


# ---- BUG-1670：build_queue._operation_record 对 queued 不写 finishedAt -------


def test_bug1670_build_queue_queued_operation_record_has_no_finished_at_and_renders_in_ui() -> None:
    """BUG-1670：真实 _operation_record(status='queued') 不写 finishedAt，前端能识别排队并禁冲突按钮。"""
    import os
    import subprocess
    import time
    from local_webpage_access.build_queue import BuildTask, _operation_record

    task = BuildTask(instance_id="demo", status="queued", queued_at=time.time())
    queued = _operation_record(task, status="queued")
    assert queued["status"] == "queued"
    assert "finishedAt" not in queued
    assert queued["pid"] == os.getpid()

    # 终态仍正常携带 finishedAt 且不带 pid
    for term_status in ("succeeded", "failed", "cancelled"):
        term = _operation_record(task, status=term_status, error="e" if term_status != "succeeded" else None)
        assert term["status"] == term_status
        assert term.get("finishedAt")
        assert "pid" not in term

    helpers_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "local_webpage_access"
        / "manager_static"
        / "helpers.js"
    )
    row_payload = json.dumps(
        {
            "id": "demo",
            "name": "demo",
            "status": "running",
            "runtime": "docker-compose",
            "servingMode": "container",
            "lastOperation": queued,
        },
        ensure_ascii=False,
    )
    node_code = f"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert");
const ctx = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext(fs.readFileSync({json.dumps(str(helpers_path))}, "utf8"), ctx);
const L = ctx.window.LWA;
const row = {row_payload};
const active = L.activeOperation(row);
assert.ok(active && active.status === "queued");
const html = L.rowHtml(row, {{}}, "lan", null);
assert.match(html, /构建排队中/);
assert.match(html, /data-op="restart"[^>]+disabled/);
assert.match(html, /data-op="rebuild"[^>]+disabled/);
assert.match(html, /data-op="cancel-build"/);
"""
    proc = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
