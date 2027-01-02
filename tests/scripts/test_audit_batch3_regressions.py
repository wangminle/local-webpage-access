"""W13–W15 审计整改回归（第三批）。

覆盖：子进程流式输出隔离、进程身份核实与队列未核实保留、静态网关预检/句柄/身份、
Dockerfile 字段校验与可解析 COPY/CMD、ZIP 实际写入预算、工作区预算、预检包装参数。
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from local_webpage_access import build_process as bp
from local_webpage_access import build_queue as bq
from local_webpage_access import dockerfile_templates as dt
from local_webpage_access import node_toolchain as nt
from local_webpage_access import zip_processor as zp
from local_webpage_access.build_process import (
    BoundedOutputTail,
    ProcessKillVerdict,
    kill_pid_tree_verified,
    stream_process_output,
    verify_pid_ownership,
)
from local_webpage_access.build_queue import CrossProcessBuildGate
from local_webpage_access.config import Config
from local_webpage_access.errors import GatewayError
from local_webpage_access.models import EntryConfig, Kind
from local_webpage_access.paths import Workspace
from local_webpage_access.preflight import (
    AUTOFIXED,
    PASSED,
    WARNED,
    check_and_fix,
)
from local_webpage_access.scanner import DetectionResult
from local_webpage_access.static_gateway import (
    StaticGateway,
    _caddy_bind_tokens,
    _validate_new_model_bind,
)
from local_webpage_access.zip_processor import ZipImportError
from tests.scripts._helpers import make_container_manifest


def _spawn(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-u", "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **bp.popen_new_session_kwargs(),
    )


# ---- W13.1：流式输出有界 + 日志/回收隔离 ------------------------------------


def test_stream_output_keeps_bounded_tail_but_full_log() -> None:
    log = io.StringIO()
    proc = _spawn(
        "import sys\n"
        "sys.stdout.write('A' * 200000)\n"
        "sys.stdout.write('TAIL-MARKER\\n')\n"
        "sys.stdout.flush()\n"
    )
    result = stream_process_output(
        proc,
        fh=log,
        timeout=5,
        should_cancel=lambda: False,
        max_tail_chars=128,
    )
    assert result.returncode == 0
    assert not result.timed_out and not result.cancelled
    assert result.first_error is None
    assert len(result.tail) <= 128
    assert result.tail.endswith("TAIL-MARKER\n")
    assert len(log.getvalue()) > 200000
    assert "A" * 1000 in log.getvalue()


def test_bounded_tail_append_never_exceeds_limit() -> None:
    tail = BoundedOutputTail(16)
    tail.append("1234567890")
    tail.append("abcdefghij")
    assert len(tail.text()) <= 16
    assert tail.text().endswith("abcdefghij")
    tail.append("X" * 100)
    assert tail.text() == "X" * 16


def test_stream_log_write_failure_isolated_and_cleanup_continues() -> None:
    class BoomWriter:
        def write(self, _text: str) -> int:
            raise OSError("disk full")

        def flush(self) -> None:
            raise OSError("disk full")

    proc = _spawn(
        "import sys\n"
        "for i in range(50):\n"
        "    print('line-%d' % i, flush=True)\n"
    )
    result = stream_process_output(
        proc, fh=BoomWriter(), timeout=5, should_cancel=lambda: False
    )
    assert result.returncode == 0
    assert isinstance(result.log_error, OSError)
    assert result.first_error is result.log_error
    assert result.reader_error is None
    assert result.tail.endswith("line-49\n")


def test_stream_timeout_and_cancel_terminate_process() -> None:
    started = time.monotonic()
    proc = _spawn("import time; time.sleep(30)")
    result = stream_process_output(
        proc, fh=io.StringIO(), timeout=0.2, should_cancel=lambda: False
    )
    assert result.timed_out is True
    assert result.killed is True
    assert result.returncode is not None
    assert time.monotonic() - started < 5

    proc2 = _spawn("import time; time.sleep(30)")
    ticks = {"n": 0}

    def cancel() -> bool:
        ticks["n"] += 1
        return ticks["n"] >= 3

    result2 = stream_process_output(
        proc2, fh=io.StringIO(), timeout=10, should_cancel=cancel
    )
    assert result2.cancelled is True
    assert result2.killed is True
    assert result2.timed_out is False


def test_stream_reader_error_isolated_and_process_terminated(monkeypatch) -> None:
    proc = _spawn("import time; time.sleep(30)")

    def broken_read(_stream):
        raise OSError("pipe broken")

    monkeypatch.setattr(bp, "_read_output_chunk", broken_read)
    started = time.monotonic()
    result = stream_process_output(
        proc, fh=io.StringIO(), timeout=5, should_cancel=lambda: False
    )
    assert time.monotonic() - started < 5
    assert isinstance(result.reader_error, OSError)
    assert result.first_error is result.reader_error
    assert result.killed is True
    assert proc.poll() is not None


def test_terminate_verified_process_skips_signal_when_poll_unreadable(monkeypatch) -> None:
    killed: list[object] = []

    class _Unreadable:
        pid = 999999

        def poll(self):
            raise OSError("poll failed")

    monkeypatch.setattr(bp, "kill_process_tree", lambda *a, **k: killed.append(a))
    assert bp._terminate_verified_process(_Unreadable()) is False  # type: ignore[arg-type]
    assert killed == []


# ---- W13.3：PID 身份/启动标识/进程组核实 ------------------------------------


def _patch_identity(monkeypatch, *, alive=True, identity="worker identity", start="boot-1", pgid=100):
    monkeypatch.setattr(bp, "_pid_alive", lambda pid: alive)
    monkeypatch.setattr(bp, "_proc_identity", lambda pid: identity)
    monkeypatch.setattr(bp, "process_start_identity", lambda pid: start)
    monkeypatch.setattr(bp.os, "getpgid", lambda pid: pgid)


def test_verify_pid_ownership_rejects_missing_identity_and_start(monkeypatch) -> None:
    _patch_identity(monkeypatch, identity="")
    assert (
        verify_pid_ownership(
            100, expected_pgid=100, expected_identity="worker", expected_start_identity="boot-1"
        ).status
        == "unverified"
    )
    _patch_identity(monkeypatch, start="")
    assert (
        verify_pid_ownership(
            100, expected_pgid=100, expected_identity="worker", expected_start_identity="boot-1"
        ).status
        == "unverified"
    )
    _patch_identity(monkeypatch, start="boot-1")
    verdict = verify_pid_ownership(100, expected_pgid=100, expected_identity="worker")
    assert verdict.status == "unverified"
    assert verdict.safe_to_release is False


def test_verify_pid_ownership_pid_reuse_and_group_mismatch_are_safe(monkeypatch) -> None:
    _patch_identity(monkeypatch, start="boot-new", pgid=100)
    reuse = verify_pid_ownership(
        100, expected_pgid=100, expected_identity="worker", expected_start_identity="boot-old"
    )
    assert reuse.status == "identity_mismatch"
    assert reuse.safe_to_release is True

    _patch_identity(monkeypatch, start="boot-1", pgid=200)
    group = verify_pid_ownership(
        100, expected_pgid=100, expected_identity="worker", expected_start_identity="boot-1"
    )
    assert group.status == "pgid_mismatch"
    assert group.safe_to_release is True

    _patch_identity(monkeypatch, start="boot-1", pgid=100)
    ok = verify_pid_ownership(
        100, expected_pgid=100, expected_identity="worker", expected_start_identity="boot-1"
    )
    assert ok.status == "match"
    assert ok.safe_to_release is False


def test_verify_pid_ownership_getpgid_permission_keeps_unverified(monkeypatch) -> None:
    _patch_identity(monkeypatch)
    monkeypatch.setattr(
        bp.os,
        "getpgid",
        lambda pid: (_ for _ in ()).throw(PermissionError("denied")),
    )
    verdict = verify_pid_ownership(
        100, expected_pgid=100, expected_identity="worker", expected_start_identity="boot-1"
    )
    assert verdict.status == "unverified"
    assert verdict.safe_to_release is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 进程组语义")
def test_kill_pid_tree_verified_does_not_signal_unverified(monkeypatch) -> None:
    monkeypatch.setattr(
        bp,
        "verify_pid_ownership",
        lambda *a, **k: ProcessKillVerdict("identity_mismatch", reason="reused"),
    )
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(bp.os, "killpg", lambda pgid, sig: calls.append((pgid, sig)))
    verdict = kill_pid_tree_verified(
        100, expected_pgid=100, expected_identity="worker", expected_start_identity="boot-old"
    )
    assert verdict.status == "identity_mismatch"
    assert calls == []


def test_cancel_rejects_missing_generation_and_rechecks_before_sigkill(monkeypatch) -> None:
    hub = bp.BuildProcessHub()
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        hub.register("demo", proc, identity="verified", build_token=None)
        called = []
        monkeypatch.setattr(bp, "kill_process_tree", lambda *a, **k: called.append(1))
        assert hub.request_cancel("demo", expected_token="tok-1") is False
        assert called == []
    finally:
        proc.terminate()
        proc.wait(timeout=2)

    calls = iter([
        bp.ProcessKillVerdict("match"),
        bp.ProcessKillVerdict("identity_mismatch", reason="pid-reused"),
    ])
    monkeypatch.setattr(bp, "verify_pid_ownership", lambda *a, **k: next(calls))
    sent: list[tuple[int, int]] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        if int(sig) == 9:
            pytest.fail("不得向复用 PID 发 SIGKILL")
        sent.append((pgid, int(sig)))

    monkeypatch.setattr(bp.os, "killpg", fake_killpg)
    verdict = bp.kill_pid_tree_verified(
        4242,
        expected_pgid=4242,
        expected_identity="id",
        expected_start_identity="start",
        grace_seconds=0,
    )
    assert verdict.status == "identity_mismatch"
    assert sent == [(4242, 15)]


def test_queue_reclaim_unverified_worker_keeps_slot_and_task(tmp_path, monkeypatch) -> None:
    gate = CrossProcessBuildGate(tmp_path / "build-locks.db", 1)
    gate.upsert_build_task(
        instance_id="api",
        build_token="tok",
        status="building",
        owner_pid=1234,
        owner_identity="dead-owner",
        worker_pid=5678,
        worker_pgid=5678,
        worker_identity="",
        worker_start_identity="",
    )
    conn = gate._conn_or_open()  # noqa: SLF001
    conn.execute(
        "INSERT INTO build_slots(slot, instance_id, pid, acquired_at) VALUES (0, 'api', 1234, ?)",
        (time.time(),),
    )
    monkeypatch.setattr(bq, "_pid_alive", lambda pid: pid == 5678)
    monkeypatch.setattr(
        bq,
        "verify_pid_ownership",
        lambda *a, **k: ProcessKillVerdict("unverified", reason="缺少期望命令身份"),
    )
    kills: list[int] = []
    monkeypatch.setattr(
        bq, "kill_pid_tree_verified", lambda *a, **k: kills.append(a[0]) or ProcessKillVerdict("signaled")
    )

    assert gate.acquire("other", 0.0) is None
    assert kills == []
    slots = conn.execute("SELECT instance_id FROM build_slots WHERE slot=0").fetchall()
    assert [row["instance_id"] for row in slots] == ["api"]
    row = gate.get_build_task("api")
    assert row is not None and row["status"] == "building"
    assert row["worker_pid"] == 5678


def test_queue_reclaim_kill_failure_also_keeps_slot(tmp_path, monkeypatch) -> None:
    gate = CrossProcessBuildGate(tmp_path / "build-locks.db", 1)
    gate.upsert_build_task(
        instance_id="api",
        build_token="tok",
        status="building",
        owner_pid=1234,
        owner_identity="dead-owner",
        worker_pid=5678,
        worker_pgid=5678,
        worker_identity="worker",
        worker_start_identity="boot-1",
    )
    conn = gate._conn_or_open()  # noqa: SLF001
    conn.execute(
        "INSERT INTO build_slots(slot, instance_id, pid, acquired_at) VALUES (0, 'api', 1234, ?)",
        (time.time(),),
    )
    monkeypatch.setattr(bq, "_pid_alive", lambda pid: pid == 5678)
    monkeypatch.setattr(
        bq, "verify_pid_ownership", lambda *a, **k: ProcessKillVerdict("match")
    )
    monkeypatch.setattr(
        bq,
        "kill_pid_tree_verified",
        lambda *a, **k: ProcessKillVerdict("kill_failed", reason="permission denied"),
    )

    assert gate.acquire("other", 0.0) is None
    slots = conn.execute("SELECT instance_id FROM build_slots WHERE slot=0").fetchall()
    assert [row["instance_id"] for row in slots] == ["api"]
    row = gate.get_build_task("api")
    assert row is not None and row["status"] == "building"


# ---- W13.2：静态网关预检事务 / 日志句柄 / 身份 -------------------------------


@pytest.fixture()
def builtin_gateway(workspace: Workspace) -> StaticGateway:
    workspace.ensure_workspace_dirs()
    return StaticGateway(workspace, Config(staticGateway="builtin"))


def test_bind_parser_covers_inline_blocks_and_ignores_heredoc() -> None:
    from local_webpage_access.static_gateway import _caddy_bind_tokens, _validate_new_model_bind

    assert _caddy_bind_tokens("{ bind 0.0.0.0 }") == ["0.0.0.0"]
    with pytest.raises(GatewayError):
        _validate_new_model_bind("{ bind 0.0.0.0 }", instance_id="demo")
    text = "{\n bind 127.0.0.1\n}\n<<EOF\nbind 0.0.0.0\nEOF"
    assert _caddy_bind_tokens(text) == ["127.0.0.1"]
    _validate_new_model_bind(text, instance_id="demo")


def test_gateway_preflight_rejection_happens_before_stopping_old_service(
    builtin_gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    builtin_gateway.generate_site_config("demo", 18001, root)
    old_site = builtin_gateway.site_config_path("demo").read_text(encoding="utf-8")
    monkeypatch.setattr(builtin_gateway, "detect_backend", lambda: "builtin")
    stops: list[str] = []
    monkeypatch.setattr(
        builtin_gateway, "_stop_live_builtin_if_any", lambda iid: stops.append(iid) or False
    )

    def reject(*args, **kwargs):
        raise GatewayError("预检拒绝：非法模板或绑定")

    monkeypatch.setattr(builtin_gateway, "_render_site_config_content", reject)
    with pytest.raises(GatewayError, match="预检拒绝"):
        builtin_gateway.enable("demo", 18002, root)
    assert stops == []
    assert builtin_gateway.site_config_path("demo").read_text(encoding="utf-8") == old_site


def test_validate_new_model_bind_parses_directive_not_substrings() -> None:
    good = "{\n\tbind 127.0.0.1 [::1]\n\troot * /srv\n\trespond \"bind 0.0.0.0\" 200\n}\n"
    _validate_new_model_bind(good, instance_id="demo")
    tokens = _caddy_bind_tokens(good)
    assert tokens == ["127.0.0.1", "[::1]"]

    bad = "{\n\tbind 0.0.0.0\n}\n"
    with pytest.raises(GatewayError):
        _validate_new_model_bind(bad, instance_id="demo")

    missing = "{\n\t# bind 127.0.0.1\n\troot * /srv\n}\n"
    with pytest.raises(GatewayError):
        _validate_new_model_bind(missing, instance_id="demo")


def test_start_builtin_closes_log_handle_when_popen_fails(
    builtin_gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    from local_webpage_access import logs as logs_mod

    root = workspace.app_public("demo")
    root.mkdir(parents=True)
    tracker = io.StringIO()

    monkeypatch.setattr(logs_mod, "open_append", lambda path, **kw: tracker)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.subprocess.Popen",
        lambda *a, **k: (_ for _ in ()).throw(OSError("spawn failed")),
    )
    with pytest.raises(GatewayError, match="启动内置静态服务失败"):
        builtin_gateway._start_builtin("demo", 18001, root)  # noqa: SLF001
    assert tracker.closed is True


def test_kill_process_identity_mismatch_does_not_signal(
    builtin_gateway: StaticGateway, workspace: Workspace, monkeypatch
) -> None:
    monkeypatch.setattr(builtin_gateway, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.pid_cmdline_contains",
        lambda *a, **k: False,
    )
    signals: list[tuple] = []
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.os.killpg",
        lambda *a, **k: signals.append(a),
    )
    root = workspace.app_public("demo")
    assert builtin_gateway._kill_process(424242, proc=None, expected_path=root) is False  # noqa: SLF001
    assert signals == []


# ---- W14.1：Dockerfile 字段/COPY/CMD ---------------------------------------


def test_multiple_requirements_and_internal_port_are_validated(tmp_path: Path) -> None:
    from local_webpage_access.dockerfile_templates import generate_dockerfile
    from local_webpage_access.paths import Workspace
    from local_webpage_access.models import Kind

    ws = Workspace(tmp_path)
    ws.ensure_app_dirs("demo")
    manifest = make_container_manifest("demo")
    manifest.kind = Kind.PYTHON
    manifest.entry.install = (
        'pip install -r "requirements/nested dir/prod.txt" -r other.txt --requirement=third.txt'
    )
    generate_dockerfile(manifest, ws)
    text = ws.app_dockerfile_path("demo").read_text(encoding="utf-8")
    assert "RUN mkdir -p 'requirements/nested dir'" in text
    assert 'pip install -r "requirements/nested dir/prod.txt" -r other.txt --requirement=third.txt' in text
    assert 'COPY ["current/requirements/nested dir/prod.txt", "requirements/nested dir/prod.txt"]' in text
    assert "COPY current/other.txt other.txt" in text
    assert "COPY current/third.txt third.txt" in text

    manifest.container.internalPort = 0
    with pytest.raises(ValueError, match="internalPort"):
        generate_dockerfile(manifest, ws)

    manifest.container.internalPort = 8000
    manifest.entry.install = "pip install -r ../secret.txt -r other.txt"
    with pytest.raises(ValueError):
        generate_dockerfile(manifest, ws)


def test_dockerfile_rejects_invalid_fields_without_writing(
    workspace: Workspace,
) -> None:
    ws = workspace
    ws.ensure_workspace_dirs()
    m = make_container_manifest(
        "bad",
        entry=EntryConfig(install="pip install -r requirements.txt", start="python app.py\nRUN id"),
    )
    with pytest.raises(dt.DockerfileFieldError) as ei:
        dt.generate_dockerfile(m, ws)
    assert ei.value.field == "entry.start"
    assert not ws.app_dockerfile_path("bad").exists()
    assert not ws.app_dockerfile_path("bad4").exists()
    assert not ws.app_dockerfile_path("bad5").exists()

    m2 = make_container_manifest(
        "bad2",
        entry=EntryConfig(install="pip install -r ../outside.txt", start="python app.py"),
    )
    with pytest.raises(dt.DockerfileFieldError) as ei2:
        dt.generate_dockerfile(m2, ws)
    assert ei2.value.field == "entry.install"

    # 模型层已拒绝 ".."；用 model_copy 绕过构造期校验，验证渲染层纵深防御。
    m3 = make_container_manifest("bad3").model_copy(
        update={"sourceSubdir": "../escape"}
    )
    with pytest.raises(dt.DockerfileFieldError) as ei3:
        dt.generate_dockerfile(m3, ws)
    assert ei3.value.field == "sourceSubdir"

    m4 = make_container_manifest("bad4").model_copy(
        update={"buildEnv": {"BAD-NAME": "x"}}
    )
    with pytest.raises(dt.DockerfileFieldError) as ei4:
        dt.generate_dockerfile(m4, ws)
    assert ei4.value.field == "buildEnv"

    m5 = make_container_manifest("bad5", systemDeps=["curl"])
    m5 = m5.model_copy(update={"systemDeps": ["curl;rm -rf /"]})
    with pytest.raises(dt.DockerfileFieldError) as ei5:
        dt.generate_dockerfile(m5, ws)
    assert ei5.value.field == "systemDeps[0]"


def test_copy_instruction_uses_json_for_spaces_quotes_and_specials() -> None:
    plain = dt._copy_instruction("current/requirements.txt", "requirements.txt")
    assert plain == "COPY current/requirements.txt requirements.txt"
    spaced = dt._copy_instruction("current/dir with space/a.txt", "a.txt")
    assert spaced.startswith("COPY [")
    assert json.loads(spaced[len("COPY ") :]) == ["current/dir with space/a.txt", "a.txt"]
    quoted = dt._copy_instruction('current/a"b/c\\d', ".")
    assert json.loads(quoted[len("COPY ") :]) == ['current/a"b/c\\d', "."]


def test_generated_copy_lines_with_space_subdir_are_parseable(
    workspace: Workspace,
) -> None:
    ws = workspace
    ws.ensure_workspace_dirs()
    src = ws.app_current("demo") / "dir with space"
    src.mkdir(parents=True)
    (src / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    m = make_container_manifest(
        "demo",
        kind=Kind.PYTHON,
        sourceSubdir="dir with space",
        entry=EntryConfig(
            install="pip install -r requirements.txt",
            start="uvicorn app.main:app --host 0.0.0.0 --port 8000",
        ),
    )
    content = dt.generate_dockerfile(m, ws).read_text(encoding="utf-8")
    copy_lines = [ln for ln in content.splitlines() if ln.startswith("COPY ")]
    assert any("dir with space" in ln for ln in copy_lines)
    for line in copy_lines:
        rest = line[len("COPY ") :]
        if rest.startswith("["):
            parsed = json.loads(rest)
            assert isinstance(parsed, list) and all(isinstance(x, str) for x in parsed)
        else:
            assert "dir with space" not in rest


def test_cmd_line_always_json_parseable_for_operators_and_unclosed_quotes() -> None:
    m = make_container_manifest("demo", entry=EntryConfig(start='python app.py "unterminated'))
    line = dt._cmd_line(m, m.entry.start)
    assert line.startswith("[")
    parsed = json.loads(line)
    assert parsed[:2] == ["sh", "-c"]
    assert 'unterminated' in parsed[2]

    m2 = make_container_manifest("demo", entry=EntryConfig(start="a && b"))
    line2 = dt._cmd_line(m2, m2.entry.start)
    assert json.loads(line2) == ["sh", "-c", "a && b"]


# ---- W14.2：ZIP 实际写入预算 ------------------------------------------------


def _make_zip(path: Path, files: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)


def test_safe_extract_enforces_actual_member_budget_and_cleans(
    tmp_path: Path, monkeypatch
) -> None:
    zpath = tmp_path / "a.zip"
    _make_zip(zpath, {"index.html": b"x" * 100})
    monkeypatch.setattr(zp, "_MAX_ACTUAL_MEMBER_BYTES", 10)
    target = tmp_path / "out"
    with pytest.raises(ZipImportError, match="实际解压大小超限"):
        zp.safe_extract(zpath, target)
    assert not (target / "index.html").exists()


def test_safe_extract_enforces_actual_total_budget_and_cleans(
    tmp_path: Path, monkeypatch
) -> None:
    zpath = tmp_path / "b.zip"
    _make_zip(zpath, {"a.txt": b"x" * 6, "b.txt": b"y" * 6})
    monkeypatch.setattr(zp, "_MAX_ACTUAL_WRITE_BYTES", 10)
    target = tmp_path / "out"
    with pytest.raises(ZipImportError, match="实际解压总大小超限"):
        zp.safe_extract(zpath, target)
    assert not (target / "a.txt").exists()
    assert not (target / "b.txt").exists()


def test_extract_member_rejects_stream_exceeding_declared_size(tmp_path: Path) -> None:
    class _FakeZip:
        def open(self, member, mode="r"):
            return io.BytesIO(b"0123456789")

    info = zipfile.ZipInfo("a.txt")
    info.file_size = 5  # 声明 5，实际流 10
    work = (tmp_path / "work").resolve()
    work.mkdir()
    with pytest.raises(ZipImportError, match="超过声明大小"):
        zp._extract_member_bounded(  # noqa: SLF001
            _FakeZip(), info, work, total_written=[0]
        )
    assert not (work / "a.txt").exists()


def test_extract_member_rejects_short_stream_and_traversal(tmp_path: Path) -> None:
    class _ShortZip:
        def open(self, member, mode="r"):
            return io.BytesIO(b"abc")

    info = zipfile.ZipInfo("a.txt")
    info.file_size = 5
    work = (tmp_path / "work").resolve()
    work.mkdir()
    with pytest.raises(ZipImportError, match="与声明不一致"):
        zp._extract_member_bounded(_ShortZip(), info, work, total_written=[0])  # noqa: SLF001
    assert not (work / "a.txt").exists()

    bad = zipfile.ZipInfo("../evil.txt")
    bad.file_size = 3
    with pytest.raises(ZipImportError, match="路径穿越"):
        zp._extract_member_bounded(_ShortZip(), bad, work, total_written=[0])  # noqa: SLF001


def test_safe_extract_rejects_high_compression_ratio_and_cleans(tmp_path: Path) -> None:
    payload = b"\0" * (2 * 1024 * 1024)
    zpath = tmp_path / "high-ratio.zip"
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("bundle/payload.bin", payload)
    assert zpath.stat().st_size * 100 < len(payload)

    target = tmp_path / "out-high-ratio"
    with pytest.raises(ZipImportError, match="压缩比过高"):
        zp.safe_extract(zpath, target)
    assert not list(target.rglob("payload.bin"))


# ---- W14.3：工作区模式预算 --------------------------------------------------


def _workspace_project(tmp_path: Path, patterns: list[str], project: str = "packages/a") -> tuple[Path, Path]:
    root = tmp_path / "root"
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps({"workspaces": patterns}), encoding="utf-8"
    )
    proj = root / project
    proj.mkdir(parents=True, exist_ok=True)
    return root, proj


def test_workspace_pattern_length_budget_and_independent_calls(tmp_path: Path) -> None:
    long_pattern = "a" * (nt.WORKSPACE_PATTERN_MAX_LEN + 1)
    root, proj = _workspace_project(tmp_path / "one", [long_pattern])
    diagnostics: list[str] = []
    assert nt.workspace_contains(root, proj, diagnostics=diagnostics) is False
    assert diagnostics and "工作区模式预算终止" in diagnostics[0]
    assert "模式长度" in diagnostics[0]

    root2, proj2 = _workspace_project(tmp_path / "two", ["packages/*"])
    diags2: list[str] = []
    assert nt.workspace_contains(root2, proj2, diagnostics=diags2) is True
    assert diags2 == []


def test_workspace_pattern_combination_budget_terminates(tmp_path: Path) -> None:
    pattern = "{a,b,c,d,e}" * 5  # 5^5 > 2048 combinations，深度 5 未触深度上限
    root, proj = _workspace_project(tmp_path, [pattern], project="packages/zzz")
    diagnostics: list[str] = []
    assert nt.workspace_contains(root, proj, diagnostics=diagnostics) is False
    assert any("组合数" in d for d in diagnostics)
    # 单次调用预算独立：同类正常匹配仍可工作。
    root2, proj2 = _workspace_project(tmp_path / "other", ["{packages,apps}/a"])
    assert nt.workspace_contains(root2, proj2) is True


def test_workspace_pattern_depth_budget_terminates(tmp_path: Path) -> None:
    pattern = "{a," * 10 + "x,y" + "}" * 10
    root, proj = _workspace_project(tmp_path, [pattern])
    diagnostics: list[str] = []
    assert nt.workspace_contains(root, proj, diagnostics=diagnostics) is False
    assert diagnostics and "工作区模式预算终止" in diagnostics[0]


def test_workspace_contains_keeps_negative_exclusion_and_invalid_skip(tmp_path: Path) -> None:
    root, proj = _workspace_project(
        tmp_path, ["packages/*", "!packages/a"]
    )
    assert nt.workspace_contains(root, proj) is False
    root2, proj2 = _workspace_project(tmp_path / "x", ["../evil", "packages/*"])
    assert nt.workspace_contains(root2, proj2) is True


# ---- W14.4：预检包装与 cwd 编排 --------------------------------------------


def _preflight_result(start: str, source_subdir: str | None = None) -> DetectionResult:
    result = DetectionResult()
    result.kind = Kind.PYTHON
    result.form = "backend-container"
    result.confidence = "high"
    result.entry = EntryConfig(
        install="pip install -r requirements.txt", build=None, start=start
    )
    result.source_subdir = source_subdir
    return result


def test_preflight_preserves_quotes_and_spaces_in_encoded_wrapper(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    original = """python -c "print('a b')" && echo end"""
    result = _preflight_result(original)
    pre = check_and_fix(result, tmp_path)
    assert pre.status == AUTOFIXED
    assert result.entry.start.startswith("sh -c ")
    parsed = __import__("shlex").split(result.entry.start)
    assert parsed[:2] == ["sh", "-c"]
    assert parsed[2] == original
    # 再次预检幂等，不重复包裹
    second = _preflight_result(result.entry.start)
    pre2 = check_and_fix(second, tmp_path)
    assert pre2.status == PASSED
    assert second.entry.start == result.entry.start


def test_preflight_stops_auto_rewrite_on_unparseable_existing_wrapper(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    start = 'sh -c "echo hi && echo there'
    result = _preflight_result(start)
    pre = check_and_fix(result, tmp_path)
    assert result.entry.start == start
    assert pre.status == WARNED
    assert any("停止自动改写" in w for w in pre.warnings)


def test_preflight_alembic_injection_respects_quotes_and_other_operators(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    backend = tmp_path / "my backend"
    backend.mkdir()
    (backend / "alembic.ini").write_text("[alembic]\nscript_location = alembic\n")
    (backend / "alembic").mkdir()
    start = "sh -c 'alembic upgrade head && echo \"a && b\" && exec uvicorn app:app'"
    result = _preflight_result(start)
    pre = check_and_fix(result, tmp_path)
    v04 = next(c for c in pre.checks if c.check_id == "CHK-V04")
    parsed = __import__("shlex").split(result.entry.start)
    assert parsed[:2] == ["sh", "-c"]
    inner = parsed[2]
    assert "cd 'my backend'" in inner
    assert "cd /app" in inner
    # 内层引号与后续参数被保留
    assert 'echo "a && b"' in inner
    assert inner.endswith("exec uvicorn app:app")
    # 幂等
    second = _preflight_result(result.entry.start)
    check_and_fix(second, tmp_path)
    assert second.entry.start == result.entry.start
    assert v04.passed is True


def test_preflight_alembic_skips_unsafe_semicolon_separator(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "alembic.ini").write_text("[alembic]\nscript_location = alembic\n")
    start = "alembic upgrade head ; echo separate"
    result = _preflight_result(start)
    pre = check_and_fix(result, tmp_path)
    v04 = next(c for c in pre.checks if c.check_id == "CHK-V04")
    assert v04.autofixed is False
    assert result.entry.start == start or "cd backend" not in result.entry.start
    assert pre.status in (PASSED, AUTOFIXED, WARNED)


def test_alembic_cwd_injection_is_idempotent_for_single_and_quoted_subdir() -> None:
    from local_webpage_access.preflight import _inject_cwd_sequence

    once = _inject_cwd_sequence("alembic upgrade head", "sub")
    assert _inject_cwd_sequence(once, "sub") == once
    assert once.count("cd sub") == 1
    quoted = _inject_cwd_sequence("alembic upgrade head", "my dir")
    assert _inject_cwd_sequence(quoted, "my dir") == quoted
    assert quoted.count("cd 'my dir'") == 1
    double_quoted = 'cd "my dir" && alembic upgrade head && cd /app && exec uvicorn app:app'
    assert _inject_cwd_sequence(double_quoted, "my dir") == double_quoted
    spaced = "cd   sub && alembic upgrade head"
    assert _inject_cwd_sequence(spaced, "sub") == spaced


def test_shell_wrapper_can_preserve_interpreter() -> None:
    from local_webpage_access.preflight import _encode_shell_wrapper

    assert _encode_shell_wrapper("echo ok", shell="bash").startswith("bash -c")
    assert _encode_shell_wrapper("echo ok", shell="dash").startswith("dash -c")
    assert _encode_shell_wrapper("echo ok", shell="ash").startswith("ash -c")
    with pytest.raises(ValueError):
        _encode_shell_wrapper("echo ok", shell="python")


def test_preflight_handles_command_substitution_and_backticks(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("", encoding="utf-8")
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "alembic.ini").write_text("[alembic]\nscript_location = alembic\n")
    start = "alembic upgrade head && echo \"$(date && true)\" && echo `echo x && echo y`"
    result = _preflight_result(start)
    pre = check_and_fix(result, tmp_path)
    v04 = next(c for c in pre.checks if c.check_id == "CHK-V04")
    assert v04.passed is True
    assert pre.status == AUTOFIXED
    parsed = __import__("shlex").split(result.entry.start)
    assert parsed[:2] == ["sh", "-c"]
    inner = parsed[2]
    assert inner.startswith("cd backend && alembic upgrade head")
    assert "cd /app" in inner
    assert 'echo "$(date && true)"' in inner
    assert "echo `echo x && echo y`" in inner
    second = _preflight_result(result.entry.start)
    assert check_and_fix(second, tmp_path).status == PASSED
    assert second.entry.start == result.entry.start
