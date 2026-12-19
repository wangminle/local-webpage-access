"""W12 审计修复回归：回滚、检查点脚本、启动/诊断、版本、脱敏、平台与台账护栏。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from local_webpage_access.config import Config, PortPool, load_config, new_workspace_config_text
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_policy import default_workspace_visibility


def _ws(tmp_path: Path, name: str = "ws") -> Workspace:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    return ws


# ---- P0-01 rollback loopback / reservations / route sync -------------------


def test_p0_01_rollback_restored_compose_loopback_validation(tmp_path: Path) -> None:
    from local_webpage_access.errors import HostingError
    from local_webpage_access.rollback import _validate_restored_compose_loopback

    ws = _ws(tmp_path)
    good_cfg = Config(
        staticGateway="caddy",
        instanceBindHost="127.0.0.1",
        visibility=default_workspace_visibility(),
    )
    bad_cfg = Config(
        staticGateway="caddy",
        instanceBindHost="0.0.0.0",
        visibility=default_workspace_visibility(),
    )
    good_compose = b"services:\n  app:\n    ports:\n      - '127.0.0.1:21001:80'\n"
    bad_compose = b"services:\n  app:\n    ports:\n      - '0.0.0.0:21001:80'\n"
    wildcard_compose = b"services:\n  app:\n    ports:\n      - '21001:80'\n"
    _validate_restored_compose_loopback(
        ws, good_cfg, "demo", files={"compose.yaml": good_compose}
    )
    from local_webpage_access.visibility_policy import VisibilityBlockedError

    with pytest.raises((HostingError, VisibilityBlockedError)):
        _validate_restored_compose_loopback(
            ws, bad_cfg, "demo", files={"compose.yaml": good_compose}
        )
    with pytest.raises(HostingError):
        _validate_restored_compose_loopback(
            ws, good_cfg, "demo", files={"compose.yaml": bad_compose}
        )
    with pytest.raises(HostingError):
        _validate_restored_compose_loopback(
            ws, good_cfg, "demo", files={"compose.yaml": wildcard_compose}
        )
    with pytest.raises(HostingError):
        _validate_restored_compose_loopback(ws, good_cfg, "demo", files={})


def test_p0_01_rollback_reservation_cleanup_and_route_sync(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access import rollback, static_gateway
    from local_webpage_access.errors import HostingError
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_store import (
        active_reservations,
        release_reservation,
        reserve_resource,
    )

    ws = _ws(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        # 之前已存在的保留（原因不同）不应被清理；临时回滚保留应释放并恢复旧保留。
        reserve_resource(
            reg,
            port=42001,
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="active public",
        )
        reserve_resource(
            reg,
            port=42002,
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="active public",
        )
        previous = active_reservations(reg)
        for row in previous:
            release_reservation(
                reg,
                port=int(row["port"]),
                address_family=row["address_family"],
                listen_host=row["listen_host"],
                alias=row.get("alias") or None,
                verified_clear=True,
                confirmed_by="rollback",
                release_reason="simulate rollback reservation",
                release_evidence={
                    "active_connections": 0,
                    "backend_clear": True,
                    "external_mapping": "confirmed_removed",
                },
            )
        reserve_resource(
            reg,
            port=42001,
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="version rollback in progress",
        )
        reserve_resource(
            reg,
            port=42002,
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="active public",
        )
        rollback._cleanup_rollback_reservations(
            reg, "demo", previous, outcome="succeeded"
        )
        rows = {int(r["port"]): r for r in active_reservations(reg)}
        assert rows[42001]["reason"] == "active public"
        assert rows[42002]["reason"] == "active public"

        # 没有先前记录的回滚保留直接释放。
        reserve_resource(
            reg,
            port=42003,
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="version rollback in progress",
        )
        rollback._cleanup_rollback_reservations(reg, "demo", previous, outcome="failed")
        assert 42003 not in {int(r["port"]) for r in active_reservations(reg)}

        # fail-closed：补偿未恢复原版本或前序保留快照不完整时不得释放临时保留。
        reserve_resource(
            reg,
            port=42004,
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="version rollback in progress",
        )
        rollback._cleanup_rollback_reservations(
            reg, "demo", previous, outcome="failed", restored=False
        )
        assert 42004 in {int(r["port"]) for r in active_reservations(reg)}

        reserve_resource(
            reg,
            port=42005,
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="version rollback in progress",
        )
        rollback._cleanup_rollback_reservations(
            reg, "demo", previous, outcome="failed", previous_complete=False
        )
        assert 42005 in {int(r["port"]) for r in active_reservations(reg)}

        # 有工作区上下文时必须把 workspace/config 交给存储层做真实核实。
        seen: list[dict] = []
        from local_webpage_access import visibility_store as store_mod

        real_release = store_mod.release_reservation

        def spy_release(registry, **kwargs):  # noqa: ANN001
            seen.append(kwargs)
            return real_release(registry, **kwargs)

        monkeypatch.setattr(store_mod, "release_reservation", spy_release)
        reserve_resource(
            reg,
            port=42006,
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="version rollback in progress",
        )
        ctx_ws = _ws(tmp_path / "ctx")
        ctx_cfg = Config(
            staticGateway="caddy",
            instanceBindHost="127.0.0.1",
            portPool=PortPool(start=21000, end=21050),
            visibility=default_workspace_visibility(),
        )
        rollback._cleanup_rollback_reservations(
            reg,
            "demo",
            previous,
            outcome="succeeded",
            workspace=ctx_ws,
            config=ctx_cfg,
        )
        assert seen and seen[-1]["workspace"] is ctx_ws and seen[-1]["config"] is ctx_cfg
    finally:
        reg.close()

    cfg = Config(
        staticGateway="caddy",
        instanceBindHost="127.0.0.1",
        portPool=PortPool(start=21000, end=21050),
        visibility=default_workspace_visibility(),
    )
    calls: list[str] = []

    monkeypatch.setattr(
        static_gateway.StaticGateway, "detect_backend", lambda self: "caddy"
    )

    def fake_sync(self, **kwargs):  # noqa: ANN001
        calls.append("caddy")
        return {"ok": True, "status": "verified"}

    monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", fake_sync)
    rollback._sync_visibility_routes_after_rollback(ws, cfg, None, "demo")
    assert calls == ["caddy"]

    def failed_sync(self, **kwargs):  # noqa: ANN001
        return {"ok": True, "status": "saved_not_effective"}

    monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", failed_sync)
    with pytest.raises(HostingError):
        rollback._sync_visibility_routes_after_rollback(ws, cfg, None, "demo")

    monkeypatch.setattr(
        static_gateway.StaticGateway, "detect_backend", lambda self: "builtin"
    )
    from local_webpage_access import visibility_routes

    monkeypatch.setattr(
        visibility_routes,
        "refresh_workspace_route_manifest",
        lambda workspace, config, registry: calls.append("builtin"),
    )
    rollback._sync_visibility_routes_after_rollback(ws, cfg, None, "demo")
    assert calls[-1] == "builtin"

    # routeMode=name 的别名回滚同样必须走网关同步，不得静默跳过。
    name_cfg = Config(
        staticGateway="caddy",
        instanceBindHost="127.0.0.1",
        portPool=PortPool(start=21000, end=21050),
        visibility=default_workspace_visibility(),
    )
    calls.clear()
    monkeypatch.setattr(
        static_gateway.StaticGateway, "detect_backend", lambda self: "caddy"
    )

    def fake_sync_name(self, **kwargs):  # noqa: ANN001
        calls.append("caddy-name")
        return {"ok": True, "status": "verified"}

    monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", fake_sync_name)
    rollback._sync_visibility_routes_after_rollback(ws, name_cfg, None, "demo")
    assert calls == ["caddy-name"]


# ---- P0-02 / P1-07 compact_checkpoint --------------------------------------


def _write_tsv_header(path: Path, rows: list[list[str]]) -> None:
    header = [
        "scenario",
        "sample",
        "task_id",
        "step",
        "status",
        "result",
        "local_status",
        "evidence",
        "detail",
        "notes",
        "host",
        "version",
    ]
    path.write_text(
        "\t".join(header)
        + "\n"
        + "\n".join("\t".join(row) for row in rows)
        + "\n",
        encoding="utf-8",
    )


def test_p0_02_raw_evidence_scanned_before_prune_and_bad_attempts_kept(tmp_path: Path) -> None:
    from scripts import compact_checkpoint as cc

    run = tmp_path / "run"
    evidence = run / "sub" / "evidence"
    evidence.mkdir(parents=True)
    _write_tsv_header(
        evidence / "results.tsv",
        [["A01", "S1", "T1", "step1", "PASS", "PASS", "local_pass", "ev", "ok", "", "h", "1"]],
    )
    (evidence / "SHA256SUMS").write_text("deadbeef  results.tsv\n", encoding="utf-8")
    bad_meta = evidence / "attempt-1" / "meta.json"
    bad_meta.parent.mkdir(parents=True)
    bad_meta.write_text("{not-json", encoding="utf-8")
    (bad_meta.parent / "stderr.log").write_text(
        "socks5://alice:pw@proxy.example:1080\n-----BEGIN PRIVATE KEY-----\nabc\n", encoding="utf-8"
    )

    passed = run / "sub" / "attempt-2"
    passed.mkdir(parents=True)
    (passed / "meta.json").write_text(json.dumps({"exitCode": False}), encoding="utf-8")
    rc = run / "sub" / "attempt-3"
    rc.mkdir(parents=True)
    (rc / "meta.json").write_text(json.dumps({"exitCode": 0}), encoding="utf-8")
    # 符号链接 meta 不得被当作通过或读取目标。
    target = tmp_path / "outside.json"
    target.write_text(json.dumps({"exitCode": 0}), encoding="utf-8")
    link_dir = run / "sub" / "attempt-4"
    link_dir.mkdir(parents=True)
    (link_dir / "meta.json").symlink_to(target)

    out = tmp_path / "out"
    rc_main = cc.main(
        [
            str(run),
            "--output",
            str(out),
            "--write-report",
            "--prune",
            "--prune-raw-evidence",
            "--prune-passed-attempts",
            "--json",
        ]
    )
    assert rc_main == 0
    assert not evidence.exists()
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    serialized = json.dumps(summary, ensure_ascii=False)
    assert "alice:pw@" not in serialized
    assert "BEGIN PRIVATE KEY" not in serialized
    failures = summary.get("failedAttempts") or []
    assert any("attempt-1" in str(item.get("path") or item.get("dir") or item) for item in failures)
    # false/损坏/符号链接都不算通过，也不被 --prune-passed-attempts 删除。
    assert passed.exists()
    assert link_dir.exists()
    assert not rc.exists()  # 真正 exitCode=0 的可清理
    # 12 列带表头 TSV 被按语义列映射。
    tsv_entries = summary.get("resultsTsv") or []
    assert tsv_entries and tsv_entries[0].get("rows")


def test_p1_07_source_archive_guards_in_place_backup_and_redaction(tmp_path: Path) -> None:
    from scripts import compact_checkpoint as cc

    repo = Path(__file__).resolve().parents[2]
    for forbidden in (
        repo,
        repo / "src",
        repo / "tests",
        repo / "docs",
        repo / ".git",
        repo / "local-eval",
    ):
        with pytest.raises(ValueError):
            cc.validate_safe_source(forbidden, repo_root=repo)
    src = tmp_path / "src-run"
    src.mkdir()
    with pytest.raises(ValueError):
        cc.validate_archive_path(src / "archive.tar.gz", repo_root=tmp_path, source=src)
    with pytest.raises(ValueError):
        cc.validate_archive_path(repo / "archive.tar.gz", repo_root=repo, source=src)

    # 就地覆写前备份已存在的 REPORT.md。
    (src / "results.tsv").write_text("scenario\tstatus\nA01\tPASS\n", encoding="utf-8")
    (src / "REPORT.md").write_text("old report\n", encoding="utf-8")
    assert (
        cc.main([str(src), "--output", str(src), "--write-report", "--json"]) == 0
    )
    assert (src / "REPORT.md.bak").read_text(encoding="utf-8") == "old report\n"
    assert (src / "SHA256SUMS").is_file()

    text = cc.redact_text(
        "socks5://u:p@host:1080 https://example.com/?token=abc123 "
        "sk-abcdef0123456789 /Users/alice/project/secret.txt "
        "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n"
    )
    assert "u:p@" not in text
    assert "sk-abcdef" not in text
    assert "/Users/alice" not in text
    assert "PRIVATE KEY" not in text
    assert "https://example.com/?token=" in text
    assert "abc123" not in text


def test_p1_07_tsv_column_mapping_missing_files_and_parent_child_dedupe(tmp_path: Path) -> None:
    from scripts import compact_checkpoint as cc

    tsv = tmp_path / "results.tsv"
    _write_tsv_header(
        tsv,
        [
            ["A01", "S", "T", "1", "PASS", "PASS", "local_pass", "node", "det", "note", "h", "v"],
            ["A02", "S", "T", "2", "FAIL", "FAIL", "partial", "node2", "err", "n2", "h", "v"],
        ],
    )
    parsed = cc._parse_results_tsv(tsv, "results.tsv")
    assert parsed["rows"] == 2
    assert parsed["failures"] and parsed["failures"][0]["sample"] == "A02"

    run = tmp_path / "dedupe"
    (run / "venv" / "nested" / "workspace").mkdir(parents=True)
    (run / "venv" / "nested" / "workspace" / "a.bin").write_bytes(b"x" * 100)
    report = cc.scan_source(run)
    rels = [c.rel_path for c in report.prune_candidates]
    assert rels == ["venv"]


# ---- P1-01 gateway compile + restart sync ----------------------------------


def test_p1_01_record_restart_sync_preserves_block_reuse_and_marks_unverified(tmp_path: Path) -> None:
    from local_webpage_access.visibility_apply import _write_state, read_apply_state, record_restart_sync
    from local_webpage_access.visibility_routes import compile_route_plan, load_route_manifest

    ws = _ws(tmp_path)
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "direct",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42050,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            }
        ],
    )
    result = record_restart_sync(ws, plan)
    assert result["status"] == "restart_unverified"
    state = read_apply_state(ws)
    assert state and state["status"] == "restart_unverified" and state["stage"] == "restart"
    manifest = load_route_manifest(ws)
    assert manifest is not None and manifest.digest() == plan.digest()

    # 已有 verified 且摘要一致时，重启重建保持 verified。
    _write_state(
        ws,
        {
            "status": "verified",
            "stage": "applied",
            "applied_digest": plan.digest(),
            "block_reuse": False,
        },
    )
    result2 = record_restart_sync(ws, plan)
    assert result2["status"] == "verified"
    assert read_apply_state(ws)["status"] == "verified"

    # block_reuse 不得被重启清除。
    _write_state(
        ws,
        {
            "status": "blocked",
            "stage": "blocked",
            "block_reuse": True,
            "error": "旧路由清理失败",
        },
    )
    result3 = record_restart_sync(ws, plan)
    assert result3.get("statePreserved") is True
    assert read_apply_state(ws)["block_reuse"] is True


# ---- P1-02/P1-03/P1-04 doctor semantics and redaction -----------------------


def test_p1_02_p1_03_doctor_recovery_fail_advisory_and_possibly_public(tmp_path: Path) -> None:
    from local_webpage_access.doctor import (
        CheckResult,
        DoctorReport,
        STATUS_OK,
        format_report,
    )
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        Kind,
        ResourceProfile,
        Runtime,
        ServingMode,
        StaticConfig,
        Status,
    )
    from local_webpage_access.visibility_status import (
        _doctor_instance_status,
        visibility_doctor_checks,
    )
    from local_webpage_access.visibility_store import ensure_instance_identity, mark_workspace_model_ready

    ws = _ws(tmp_path)
    cfg = load_config(ws)
    # registry 不可用：workspace_recovery 不得报 ok。
    report_none = visibility_doctor_checks(ws, config=cfg, registry=None)
    by_name = {c["name"]: c for c in report_none["checks"]}
    assert by_name["workspace_recovery"]["status"] != "ok"
    assert report_none["overall"] != "ok"

    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=21001),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        reg.upsert_from_manifest(manifest)
        ensure_instance_identity(reg, "demo", default_private=[])
        # 配置声明新模型但缺少模型标记且含旧实例 -> recovery_required 冲突态 fail。
        conflict = visibility_doctor_checks(ws, config=cfg, registry=reg)
        conflict_by = {c["name"]: c for c in conflict["checks"]}
        assert conflict_by["workspace_recovery"]["status"] == "fail"
        assert conflict["overall"] == "fail"

        mark_workspace_model_ready(reg)
        healthy = visibility_doctor_checks(ws, config=cfg, registry=reg)
        healthy_by = {c["name"]: c for c in healthy["checks"]}
        assert healthy_by["workspace_recovery"]["status"] == "ok"
        ext = healthy_by["external_reachability"]
        assert ext["status"] == "unknown" and ext.get("advisory") is True
        assert healthy["overall"] in ("ok", "unknown")
        assert not any(
            c["status"] == "fail"
            for c in healthy["checks"]
            if not c.get("advisory")
        )
    finally:
        reg.close()

    # 状态映射：possiblyPublic / block_reuse / retracted_pending 均为 fail。
    for kwargs in (
        {"status": "unknown", "possibly_public": True},
        {"status": "effective", "block_reuse": True},
        {"status": "retracted_pending"},
        {"status": "saved_not_effective"},
        {"status": "effective", "identity_state": "recovery_required"},
    ):
        status = kwargs.pop("status")
        assert _doctor_instance_status(status, **kwargs) == "fail"
    # advisory unknown 不阻断 overall=ok，且 fail > unknown > warn 顺序稳定。
    rep = DoctorReport(
        checks=[
            CheckResult("a", "unknown", "external", advisory=True),
            CheckResult("b", STATUS_OK, "fine"),
        ],
    )
    assert rep.overall == "ok"
    # 脱敏：模型/诊断格式输出不含密钥与本机绝对路径。
    secret_res = CheckResult(
        "secret",
        "unknown",
        f"path={ws.root}/local-web.yml token=Bearer supersecrettoken",
        detail="socks5://u:p@host:1080",
    )
    rendered = format_report(DoctorReport(checks=[secret_res]))
    assert "supersecrettoken" not in rendered
    assert "u:p@" not in rendered
    assert str(ws.root) not in rendered


def test_p1_04_p2_04_doctor_redaction_port_contention_and_health_host(
    tmp_path: Path, monkeypatch
) -> None:
    from local_webpage_access import doctor
    from local_webpage_access.visibility_routes import write_route_manifest, compile_route_plan
    from local_webpage_access.redaction import redact_text

    assert "sk-abcdef0123456789" not in redact_text("key sk-abcdef0123456789")
    assert "alice" not in redact_text("http://alice:pw@example.com/x")

    ws = _ws(tmp_path)
    cfg = Config(
        staticGateway="caddy",
        managerHost="127.0.0.1",
        managerPort=17800,
        gatewayTls="internal",
        gatewayTlsPort=18443,
        portPool=PortPool(start=21000, end=21050),
        visibility=default_workspace_visibility(),
    )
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
                "listen_port": 42111,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            },
            {
                "entry_id": "private:lan:demo",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 18123,
                "protocol": "http",
                "upstream_port": 21002,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "allowed_sources": ("192.168.1.0/24",),
            },
        ],
    )
    write_route_manifest(ws, plan)
    listeners_calls: list[int] = []
    listener_map: dict[int, list[tuple[str, str]]] = {}

    def fake_list_listeners(port: int):  # noqa: ANN001
        listeners_calls.append(port)
        return listener_map.get(port, [])

    monkeypatch.setattr(doctor, "_list_listeners", fake_list_listeners)
    for port in (42111, 18123):
        listener_map[port] = [("caddy", "1")]
    result = doctor.check_port_contention(ws, cfg)
    assert result.status == "ok"
    assert ":42111" in result.message and ":18123" in result.message
    # 非 caddy 监听者出现在可见范围专用入口即失败并标注用途。
    listener_map[18123] = [("python", "42")]
    bad = doctor.check_port_contention(ws, cfg)
    assert bad.status == "fail"
    assert ":18123" in bad.message and "可见范围专用/远程管理入口" in bad.message

    # 新模型 Caddy 缺失建议不再承诺降级 builtin 提供入口。
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    caddy_res = doctor.check_caddy(cfg)
    assert "不会把可见范围网关降级为 builtin 对外提供入口" in (
        caddy_res.suggestion or ""
    )

    # 健康版本读取优先使用 state.host（而非原始 managerHost）。
    seen_urls: list[str] = []

    class _Resp:
        def __enter__(self):  # noqa: ANN204
            return self

        def __exit__(self, *a):  # noqa: ANN002
            return False

        def read(self) -> bytes:
            return b'{"version":"0.10.11"}'

    def fake_urlopen(url, timeout=2.0):  # noqa: ANN001
        seen_urls.append(url)
        return _Resp()

    monkeypatch.setattr(
        "local_webpage_access.manager_service.read_state",
        lambda _ws: SimpleNamespace(port=17800, host="127.0.0.1"),
    )
    monkeypatch.setattr("local_webpage_access.probe.urlopen_direct", fake_urlopen)
    assert doctor._read_manager_health_version(ws, cfg) == "0.10.11"
    assert seen_urls and seen_urls[0].startswith("http://127.0.0.1:17800/")


# ---- P1-05 version info ----------------------------------------------------


def test_p1_05_version_prerelease_and_packaged_cwd_git_not_used(
    tmp_path: Path, monkeypatch
) -> None:
    from local_webpage_access import version_info

    assert version_info.version_from_subject("V0.10.12-rc1") == "0.10.12-rc1"
    assert version_info.version_from_subject("V0.10.12-rc1-Build9-20261220") == "0.10.12-rc1"
    assert version_info.version_from_subject("V1.2.3-beta.2") == "1.2.3-beta.2"
    assert version_info.version_from_subject("not a version") is None

    # 模拟 site-packages 安装：包目录不在 LWA 仓库内，且 CWD 是另一个 git 仓库。
    fake_pkg = tmp_path / "site-packages" / "local_webpage_access" / "__init__.py"
    fake_pkg.parent.mkdir(parents=True)
    fake_pkg.write_text("", encoding="utf-8")
    cwd_repo = tmp_path / "other-repo"
    cwd_repo.mkdir()
    (cwd_repo / "pyproject.toml").write_text(
        '[project]\nname = "local-webpage-access"\n', encoding="utf-8"
    )
    monkeypatch.setattr(version_info, "__file__", str(fake_pkg))
    monkeypatch.chdir(cwd_repo)
    assert version_info._repo_root() is None
    assert version_info.bind_process_revision() is None


# ---- P1-06 platform evidence ----------------------------------------------


def test_p1_06_w00_checkpoint_has_sha256_and_distro_matrix() -> None:
    from local_webpage_access import visibility_sources

    import hashlib

    cp = Path("design/5-checkpoints/2026-12-16-w00-tailscale")
    fixture = Path("tests/fixtures/visibility_samples/tailscale-platforms.json")
    digest = hashlib.sha256(fixture.read_bytes()).hexdigest()
    assert digest == "ce02b63674cae3f3193c85f245b0bfe4a85c4909344e40581619fbe0d78a3257"
    if cp.exists():
        checksums = (cp / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        assert f"{digest}  summary.json" in checksums
        for line in checksums:
            expected, filename = line.split(maxsplit=1)
            assert hashlib.sha256((cp / filename).read_bytes()).hexdigest() == expected
    assert visibility_sources.VERIFIED_TAILSCALE_LINUX_TARGETS == {"ubuntu": ("24.04",)}
    online = {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "reason": "",
        "interfaceVerified": True,
    }
    for distro_id, version in (("debian", "12"), ("fedora", "40"), ("ubuntu", "22.04")):
        decision = visibility_sources.tailscale_path_evidence(
            online, platform="linux", distro_id=distro_id, distro_version=version
        )
        assert decision.allowed is False
        assert decision.code == "tailscale_path_unverified"


# ---- BUG-1364 agent revoke preview/apply alias -----------------------------


def test_bug1364_agent_revoke_preview_accepts_alias_without_typeerror(
    tmp_path: Path, monkeypatch
) -> None:
    from local_webpage_access import visibility_agent

    calls: list[dict] = []

    def fake_preview(registry, instance_id, **kwargs):  # noqa: ANN001
        calls.append(kwargs)
        return {"instanceId": instance_id, "action": "revoke", "alias": kwargs.get("alias")}

    monkeypatch.setattr(
        "local_webpage_access.visibility_publish.preview_revoke_public", fake_preview
    )
    monkeypatch.setattr(
        "local_webpage_access.visibility_publish.revoke_public_instance",
        lambda registry, instance_id, **kw: {"ok": True, "instanceId": instance_id},
    )
    ws = _ws(tmp_path)
    cfg = load_config(ws)
    result = visibility_agent.agent_visibility_preview(
        ws,
        cfg,
        MagicMock(),
        action="revoke",
        instance_id="demo",
        alias="demo-alias",
    )
    assert calls and calls[0].get("alias") == "demo-alias"
    assert result["preview"]["alias"] == "demo-alias"


# ---- P2-05 autostart guard / DAO WAL ---------------------------------------


def test_p2_05_autostart_guard_blocks_recovery_required(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access import autostart as asm
    from local_webpage_access.visibility_policy import VisibilityBlockedError

    ws = _ws(tmp_path)
    cfg = load_config(ws)
    # 写入触发 recovery_required 的迁移日志。
    journal = ws.root / "run" / "visibility-migration-journal.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(json.dumps({"status": "in_progress"}), encoding="utf-8")
    with pytest.raises(VisibilityBlockedError):
        asm.install(ws, cfg, with_caddy=False, enable=False)
    with pytest.raises(VisibilityBlockedError):
        asm.enable(ws, cfg)


def test_p2_05_dao_wal_pending_uses_ro_not_immutable(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access.registry import dao as dao_mod

    ws = _ws(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    reg.close()
    wal = ws.db_path.with_name(ws.db_path.name + "-wal")
    wal.write_bytes(b"pending wal bytes")
    seen: list[str] = []
    real_connect = dao_mod.sqlite3.connect

    def fake_connect(database, *a, uri=False, **k):  # noqa: ANN001
        seen.append(str(database))
        return real_connect(database, *a, uri=uri, **k)

    monkeypatch.setattr(dao_mod.sqlite3, "connect", fake_connect)
    # 非空 WAL 旁路存在时必须以 mode=ro 读取最新提交（不能 immutable 漏读）。
    assert Registry._is_legacy_workspace_db(ws.db_path) is False
    assert any("mode=ro" in uri and "immutable=1" not in uri for uri in seen)


# ---- P2-06 init summary / full config comments ------------------------------


def test_p2_06_persist_full_config_preserves_comments_and_profile(tmp_path: Path) -> None:
    from local_webpage_access.host_bootstrap import _persist_full_config

    ws = _ws(tmp_path)
    original = ws.config_path.read_text(encoding="utf-8")
    with_comment = "# keep this comment\n" + original
    ws.config_path.write_text(with_comment, encoding="utf-8")
    _persist_full_config(ws.root, "lwa", ready=True)
    updated = ws.config_path.read_text(encoding="utf-8")
    assert updated.startswith("# keep this comment\n")
    data = yaml.safe_load(updated)
    assert data.get("serviceUser") == "lwa"
    assert data.get("profile") == "full"
    cfg = Config.from_dict(data)
    assert cfg.profile == "full"


def test_p2_06_init_summary_defers_manager_start_wording(tmp_path: Path) -> None:
    from local_webpage_access.init_workspace import _format_summary

    ws = _ws(tmp_path)
    cfg = load_config(ws)
    summary = _format_summary(
        ws,
        config=cfg,
        config_written=True,
        templates_written=[],
        skills_written=[],
        db_version=9,
        manager_deferred=True,
    )
    assert "将在本次安装步骤完成后自动启动" in summary


def test_p1_01_host_bootstrap_multiple_key_offsets_preserve_yaml(tmp_path: Path) -> None:
    from local_webpage_access.host_bootstrap import _persist_full_config
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path / "ws-bootstrap-offsets")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "# 顶部注释\n"
        "profile: default\n"
        "staticGateway: builtin\n"
        "serviceUser: short\n"
        "managerPort: 17800\n"
        "# 尾部注释\n",
        encoding="utf-8",
    )
    long_user = "a-very-long-service-user-name-for-offset-drift"
    _persist_full_config(ws.root, long_user, ready=True)
    text = ws.config_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(text)
    assert parsed["serviceUser"] == long_user
    assert parsed["profile"] == "full"
    assert parsed["staticGateway"] == "builtin"
    assert parsed["managerPort"] == 17800
    assert "# 顶部注释" in text and "# 尾部注释" in text

    # 两个键均缺失时追加，不得破坏已有 keys/注释。
    ws2 = Workspace(tmp_path / "ws-bootstrap-append")
    ws2.ensure_workspace_dirs()
    ws2.config_path.write_text(
        "# keep\nstaticGateway: builtin\nmanagerPort: 17800\n",
        encoding="utf-8",
    )
    _persist_full_config(ws2.root, long_user, ready=True)
    text2 = ws2.config_path.read_text(encoding="utf-8")
    parsed2 = yaml.safe_load(text2)
    assert parsed2["serviceUser"] == long_user
    assert parsed2["profile"] == "full"
    assert "# keep" in text2


def test_p1_02_compact_checkpoint_output_guards_and_non_inplace_backup(tmp_path: Path) -> None:
    from scripts import compact_checkpoint as cc

    repo = Path(__file__).resolve().parents[2]
    for forbidden in (repo, repo / "runtime", repo / "runtime" / "sub", repo / "src", repo / ".git", Path("/")):
        with pytest.raises(ValueError):
            cc.validate_safe_output(forbidden, repo_root=repo)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError):
        cc.validate_safe_output(link, repo_root=repo)

    out = tmp_path / "out"
    out.mkdir()
    (out / "REPORT.md").write_text("old\n", encoding="utf-8")
    backups = cc._write_four_piece(
        out,
        md_text="new\n",
        summary={"sourceName": "x", "sourceDir": "<PATH>", "outputDir": "<PATH>", "generatedAt": "t"},
        results_text="h\n",
        in_place=False,
    )
    assert backups and backups[0].name == "REPORT.md.bak"
    assert backups[0].read_text(encoding="utf-8") == "old\n"

    # 输出目录或目标文件为符号链接时拒绝写入。
    sym_out = tmp_path / "sym-out"
    sym_out.mkdir()
    (sym_out / "REPORT.md").symlink_to(tmp_path / "elsewhere.md")
    with pytest.raises(ValueError):
        cc._write_four_piece(
            sym_out, md_text="x", summary={}, results_text="x", in_place=False
        )

    # 来自 local-eval 的源路径与 metaError 不得泄漏凭据/绝对路径。
    run = tmp_path / "secret-run"
    run.mkdir()
    (run / "REPORT.md").write_text(
        "socks5://alice:pw@proxy.example:1080 /Users/alice/private\n", encoding="utf-8"
    )
    report = cc.scan_source(run)
    summary = cc.build_summary_dict(report, output_dir=tmp_path / "reports")
    serialized = json.dumps(summary, ensure_ascii=False)
    assert "alice:pw@" not in serialized
    assert "/Users/alice" not in serialized
    assert summary["sourceName"] == "secret-run"


def test_p1_03_doctor_missing_registry_still_redacts_workspace_path(tmp_path: Path) -> None:
    from local_webpage_access.config import load_config
    from local_webpage_access.doctor import run_doctor
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path / "ws-doc-redact")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "staticGateway: builtin\nmanagerPort: 17800\nmanagerHost: 127.0.0.1\n"
        "instanceBindHost: 127.0.0.1\n",
        encoding="utf-8",
    )
    assert not ws.db_path.is_file()
    cfg = load_config(ws)
    report = run_doctor(ws, cfg, instance_id="demo")
    rendered = "\n".join(
        f"{item.name} {item.message} {item.detail or ''}"
        for item in [*report.checks, *report.instance_checks]
    )
    assert "registry 不存在" in rendered
    assert str(ws.root) not in rendered
    assert str(tmp_path) not in rendered


def test_p1_04_autostart_load_workspace_is_read_only(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access.cli import autostart as cli_asm
    from local_webpage_access.config import new_workspace_config_text
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path / "ws-autostart-ro")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    monkeypatch.chdir(ws.root)
    loaded_ws, loaded_cfg = cli_asm._load_workspace()
    assert Path(loaded_ws.root) == ws.root
    assert loaded_cfg is not None
    assert not ws.db_path.exists()
    assert not list(ws.root.rglob("*.db"))


def test_p3_version_prefix_boundary_and_os_release_id_like(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_webpage_access import version_info, visibility_sources

    assert version_info.version_from_subject("V1.2.3.4") is None
    assert version_info.version_from_subject("V1.2.3-Build9-20261219") == "1.2.3"
    assert version_info.version_from_subject("V1.2.3-rc1") == "1.2.3-rc1"
    monkeypatch.setattr(
        visibility_sources,
        "_read_os_release",
        lambda: {"ID_LIKE": "ubuntu", "VERSION_ID": "24.04"},
    )
    ok, reason = visibility_sources._verified_linux_target()
    assert ok is False and "缺少" in reason


def test_autostart_check_docker_missing_db_is_read_only_and_compact_guards(
    tmp_path: Path,
) -> None:
    """验证 autostart._check_docker 缺库不建库，及 compact_checkpoint 完整输出护栏/SHA 备份/脱敏。"""
    import importlib.util

    from local_webpage_access import autostart as asm
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path / "ws-no-db")
    ws.ensure_workspace_dirs()
    assert not ws.db_path.exists()
    item = asm._check_docker(ws)
    assert item.status == "ok" and "跳过" in item.message
    assert not ws.db_path.exists()

    import sys

    spec = importlib.util.spec_from_file_location(
        "compact_checkpoint_mod_w12_final",
        Path(__file__).resolve().parents[2] / "scripts" / "compact_checkpoint.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    repo = tmp_path / "repo"
    for sub in ("tests", "docs", "scripts", "design/5-checkpoints", "local-eval"):
        (repo / sub).mkdir(parents=True, exist_ok=True)
    for bad in (
        repo / "tests",
        repo / "tests" / "sub",
        repo / "docs",
        repo / "scripts",
        repo / "design" / "5-checkpoints",
        repo / "local-eval",
    ):
        with pytest.raises(ValueError, match="安全护栏"):
            mod.validate_safe_output(bad, repo_root=repo)

    # 早退分支 metaError 必须脱敏
    attempt = tmp_path / "attempt-bad"
    attempt.mkdir()
    meta_fp = attempt / "meta.json"
    meta_fp.write_text("{bad sk-1234567890abcdef12345678", encoding="utf-8")
    failure = mod._extract_attempt_failure(meta_fp, tmp_path)
    assert failure is not None
    assert "sk-1234567890abcdef12345678" not in failure["metaError"]

    # SHA256SUMS 覆写留备份
    out_dir = repo / "design" / "5-checkpoints" / "run-1"
    out_dir.mkdir(parents=True)
    (out_dir / "SHA256SUMS").write_text("old-sha  REPORT.md\n", encoding="utf-8")
    summary = {
        "sourceName": "run-1",
        "generatedAt": "2026-12-19T00:00:00Z",
        "sourceDir": "local-eval/run-1",
        "outputDir": "design/5-checkpoints/run-1",
        "totals": {"files": 0, "bytes": 0, "humanSize": "0 B"},
        "reclaimable": {"files": 0, "bytes": 0, "humanSize": "0 B"},
        "resultsTsv": [],
        "failedAttempts": [],
        "statusFiles": [],
        "shaManifests": [],
        "pruneCandidates": [],
        "activePids": [],
    }
    backups = mod._write_four_piece(
        out_dir,
        md_text="# R\n",
        summary=summary,
        results_text="",
        in_place=True,
    )
    assert any("SHA256SUMS" in str(b) for b in backups)
