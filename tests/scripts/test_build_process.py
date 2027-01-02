"""``build_process`` 工具单测（IMP-039 / BUG-273 回归）。"""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from local_webpage_access.build_process import wait_with_cancel


def _spawn(prog: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", prog],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 时序")
def test_wait_with_cancel_success_no_duplicate() -> None:
    """BUG-273：成功返回时 stdout 不应重复。

    communicate(timeout=) 超时时 TimeoutExpired.stdout 是累计 partial，重试
    成功时 communicate 返回全量（含 partial）；两边都 append 会翻倍。
    """
    prog = (
        "import sys,time;"
        "sys.stdout.write('AAA');sys.stdout.flush();"
        "time.sleep(0.3);"
        "sys.stdout.write('BBBB');sys.stdout.flush()"
    )
    proc = _spawn(prog)
    out = wait_with_cancel(proc, timeout=3.0, should_cancel=lambda: False, poll_interval=0.1)
    assert out == "AAABBBB", f"stdout 被重复收集：{out!r}"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 时序")
def test_wait_with_cancel_returns_partial_on_cancel() -> None:
    """取消时返回已收集的 partial（进程仍在跑，至少跑过一次 communicate）。"""
    prog = "import sys,time;sys.stdout.write('PART');sys.stdout.flush();time.sleep(10)"
    proc = _spawn(prog)
    start = time.monotonic()

    def should_cancel() -> bool:
        # 让首次 communicate 有机会超时并收集 partial
        return time.monotonic() - start > 0.3

    out = wait_with_cancel(proc, timeout=5.0, should_cancel=should_cancel, poll_interval=0.1)
    proc.kill()
    assert "PART" in out, f"未收集到 partial：{out!r}"


def test_hub_context_and_identity_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 BuildProcessHub、线程上下文、身份令牌与 _pid_alive 的所有分支。"""
    import types

    from local_webpage_access import build_process as bp

    hub = bp.BuildProcessHub()

    class _FakeProc:
        def __init__(self, pid: int = 4242) -> None:
            self.pid = pid

        def poll(self):
            return 0

    p1 = _FakeProc(1001)
    p2 = _FakeProc(1002)

    assert hub.get("i1") is None
    assert hub.request_cancel("i1") is False
    assert hub.is_cancel_requested("i1") is True
    hub.clear_cancel("i1")
    assert hub.is_cancel_requested("i1") is False

    # unregister 不存在的实例与不匹配的 proc
    hub.unregister("missing")
    hub.register("i1", p1, identity="npm run build")
    assert hub.get("i1") is not None
    hub.unregister("i1", proc=p2)
    assert hub.get("i1") is not None
    hub.unregister("i1", proc=p1)
    assert hub.get("i1") is None

    # request_cancel 命中已登记进程
    killed: list[int] = []
    monkeypatch.setattr(bp, "kill_process_tree", lambda proc, **kw: killed.append(proc.pid))
    hub.register("i1", p1, identity="npm")
    assert hub.request_cancel("i1") is True
    assert killed == [1001]
    hub.clear("i1")
    assert hub.get("i1") is None

    # 线程上下文：不匹配 instance_id 不清 TLS；None 清 TLS 不清 hub
    bp.enter_build_context("inst-a", build_token="tok-a")
    assert bp.current_build_instance_id() == "inst-a"
    assert bp.current_build_token() == "tok-a"
    bp.exit_build_context("inst-other")
    assert bp.current_build_instance_id() == "inst-a"
    bp.exit_build_context(None)
    assert bp.current_build_instance_id() is None
    assert bp.current_build_token() is None
    bp.enter_build_context("inst-b", build_token="tok-b")
    bp.exit_build_context("inst-b")
    assert bp.current_build_instance_id() is None

    # popen_new_session_kwargs：POSIX 与 Windows 双分支
    monkeypatch.setattr(bp.sys, "platform", "darwin")
    assert bp.popen_new_session_kwargs() == {"start_new_session": True}
    monkeypatch.setattr(bp.sys, "platform", "win32")
    monkeypatch.setattr(bp.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    assert bp.popen_new_session_kwargs() == {"creationflags": 0x200}

    # _proc_identity / worker_identity_token
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda _pid: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert bp._proc_identity(123) == ""
    assert bp.worker_identity_token("") == ""
    assert len(bp.worker_identity_token("x" * 200)) == 120

    # _pid_alive：非法 pid、POSIX 各异常、Windows nt 成功/失败/异常
    assert bp._pid_alive(0) is False
    monkeypatch.setattr(bp.os, "name", "posix")
    monkeypatch.setattr(bp.os, "kill", lambda pid, sig: None)
    assert bp._pid_alive(123) is True
    monkeypatch.setattr(bp.os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))
    assert bp._pid_alive(123) is False
    monkeypatch.setattr(bp.os, "kill", lambda pid, sig: (_ for _ in ()).throw(PermissionError()))
    assert bp._pid_alive(123) is True
    monkeypatch.setattr(bp.os, "kill", lambda pid, sig: (_ for _ in ()).throw(OverflowError()))
    assert bp._pid_alive(123) is False

    monkeypatch.setattr(bp.os, "name", "nt")
    closed: list[int] = []
    fake_k32 = types.SimpleNamespace(
        OpenProcess=lambda *_a: 99,
        CloseHandle=lambda h: closed.append(h),
    )
    monkeypatch.setitem(sys.modules, "ctypes", types.SimpleNamespace(windll=types.SimpleNamespace(kernel32=fake_k32)))
    assert bp._pid_alive(123) is True
    assert closed == [99]
    fake_k32.OpenProcess = lambda *_a: 0
    assert bp._pid_alive(123) is False
    fake_k32.OpenProcess = lambda *_a: (_ for _ in ()).throw(OSError("denied"))
    assert bp._pid_alive(123) is False


def test_kill_process_tree_posix_and_windows_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 kill_process_tree 在已退出、Windows、POSIX 各种异常与回退路径。"""
    from local_webpage_access import build_process as bp

    class _Proc:
        def __init__(self, *, exited: bool = False, wait_side_effects=None, kill_exc=None) -> None:
            self.pid = 777
            self._exited = exited
            self._waits = list(wait_side_effects or [None])
            self._kill_exc = kill_exc
            self.killed = False

        def poll(self):
            return 0 if self._exited else None

        def wait(self, timeout=None):
            item = self._waits.pop(0) if self._waits else None
            if isinstance(item, Exception):
                raise item
            return 0

        def kill(self) -> None:
            self.killed = True
            if self._kill_exc:
                raise self._kill_exc

    # 已退出直接返回
    p_done = _Proc(exited=True)
    bp.kill_process_tree(p_done)
    assert not p_done.killed

    # Windows：优雅退出 & 超时强制 /F
    win_cmds: list[list[str]] = []
    monkeypatch.setattr(bp.sys, "platform", "win32")
    monkeypatch.setattr(
        bp.subprocess,
        "run",
        lambda cmd, **kw: (win_cmds.append(cmd), subprocess.CompletedProcess(cmd, 0))[1],
    )
    bp.kill_process_tree(_Proc(wait_side_effects=[None]))
    assert win_cmds == [["taskkill", "/PID", "777", "/T"]]

    win_cmds.clear()
    bp.kill_process_tree(
        _Proc(
            wait_side_effects=[
                subprocess.TimeoutExpired("taskkill", 1),
                subprocess.TimeoutExpired("taskkill", 5),
            ]
        )
    )
    assert win_cmds == [
        ["taskkill", "/PID", "777", "/T"],
        ["taskkill", "/PID", "777", "/T", "/F"],
    ]

    # POSIX：getpgid 失败、killpg ProcessLookupError、超时升 SIGKILL、PermissionError 走兜底、意外异常
    monkeypatch.setattr(bp.sys, "platform", "darwin")
    monkeypatch.setattr(bp.os, "getpgid", lambda _pid: (_ for _ in ()).throw(ProcessLookupError()))
    p_gone = _Proc()
    bp.kill_process_tree(p_gone)
    assert not p_gone.killed

    monkeypatch.setattr(bp.os, "getpgid", lambda _pid: 777)
    monkeypatch.setattr(bp.os, "killpg", lambda _g, _s: (_ for _ in ()).throw(ProcessLookupError()))
    p_lookup = _Proc()
    bp.kill_process_tree(p_lookup)
    assert not p_lookup.killed

    sigs: list[int] = []
    monkeypatch.setattr(bp.os, "killpg", lambda _g, sig: sigs.append(sig))
    p_escalate = _Proc(wait_side_effects=[subprocess.TimeoutExpired("cmd", 1), None])
    bp.kill_process_tree(p_escalate, grace_seconds=0.01)
    assert len(sigs) == 2 and not p_escalate.killed

    monkeypatch.setattr(bp.os, "killpg", lambda _g, _s: (_ for _ in ()).throw(PermissionError()))
    p_perm = _Proc(kill_exc=OSError("still denied"))
    bp.kill_process_tree(p_perm)
    assert p_perm.killed is True

    monkeypatch.setattr(bp.os, "getpgid", lambda _pid: (_ for _ in ()).throw(RuntimeError("weird")))
    p_err = _Proc()
    bp.kill_process_tree(p_err)
    assert p_err.killed is True


def test_kill_pid_tree_verified_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """M32：只有身份/启动标识/进程组全部核实匹配才发信号，其余保留未核实。"""
    from local_webpage_access import build_process as bp

    monkeypatch.setattr(bp.time, "sleep", lambda _s: None)
    monkeypatch.setattr(bp.sys, "platform", "darwin")

    # 非法/已死
    assert bp.kill_pid_tree_if_matches(0, expected_pgid=0, expected_identity="x") is False
    monkeypatch.setattr(bp, "_pid_alive", lambda _pid: False)
    verdict = bp.kill_pid_tree_verified(500, expected_pgid=500, expected_identity="npm")
    assert verdict.status == "already_gone" and verdict.safe_to_release

    monkeypatch.setattr(bp, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(bp, "_proc_identity", lambda _pid: "npm run build")
    monkeypatch.setattr(bp, "process_start_identity", lambda _pid: "start-1")

    # 缺命令身份 / 缺启动标识 / 缺进程组 / 无法读取 → 均不核实，不发信号
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(bp.os, "killpg", lambda g, sig: killpg_calls.append((g, sig)))
    for kwargs in (
        {"expected_pgid": 500, "expected_identity": "", "expected_start_identity": ""},
        {"expected_pgid": 500, "expected_identity": "npm", "expected_start_identity": ""},
        {"expected_pgid": None, "expected_identity": "npm", "expected_start_identity": "start-1"},
    ):
        v = bp.kill_pid_tree_verified(500, **kwargs)
        assert v.status == "unverified", (kwargs, v)
        assert not v.signaled and not v.safe_to_release
    assert killpg_calls == []

    monkeypatch.setattr(bp, "process_start_identity", lambda _pid: None)
    v = bp.kill_pid_tree_verified(
        500, expected_pgid=500, expected_identity="npm", expected_start_identity="start-1"
    )
    assert v.status == "unverified"
    monkeypatch.setattr(bp, "process_start_identity", lambda _pid: "start-1")

    # PID 复用：启动标识不同 → 身份不匹配，不发信号
    v = bp.kill_pid_tree_verified(
        500, expected_pgid=500, expected_identity="npm", expected_start_identity="old-start"
    )
    assert v.status == "identity_mismatch" and v.safe_to_release
    assert killpg_calls == []

    # 命令身份不匹配
    v = bp.kill_pid_tree_verified(
        500, expected_pgid=500, expected_identity="other", expected_start_identity="start-1"
    )
    assert v.status == "identity_mismatch" and not v.signaled

    # getpgid 失败 / 权限不足 / 组不符 → 不发信号
    monkeypatch.setattr(
        bp.os, "getpgid", lambda _pid: (_ for _ in ()).throw(ProcessLookupError())
    )
    v = bp.kill_pid_tree_verified(
        500, expected_pgid=500, expected_identity="npm", expected_start_identity="start-1"
    )
    assert v.status == "already_gone"
    monkeypatch.setattr(
        bp.os, "getpgid", lambda _pid: (_ for _ in ()).throw(PermissionError())
    )
    v = bp.kill_pid_tree_verified(
        500, expected_pgid=500, expected_identity="npm", expected_start_identity="start-1"
    )
    assert v.status == "unverified"
    monkeypatch.setattr(bp.os, "getpgid", lambda _pid: 999)
    v = bp.kill_pid_tree_verified(
        500, expected_pgid=500, expected_identity="npm", expected_start_identity="start-1"
    )
    assert v.status == "pgid_mismatch" and v.safe_to_release and not v.signaled
    assert killpg_calls == []

    # 正常取消：核实匹配后 TERM，退出即成功
    monkeypatch.setattr(bp.os, "getpgid", lambda _pid: 500)
    alive = iter([True, False])
    monkeypatch.setattr(bp, "_pid_alive", lambda _pid: next(alive, False))
    monkeypatch.setattr(bp.os, "killpg", lambda g, sig: killpg_calls.append((g, sig)))
    monkeypatch.setattr(bp.os, "waitpid", lambda _p, _f: 0)
    v = bp.kill_pid_tree_verified(
        500,
        expected_pgid=500,
        expected_identity="npm",
        expected_start_identity="start-1",
        grace_seconds=0.5,
    )
    assert v.signaled and v.status == "signaled"
    assert killpg_calls == [(500, bp.signal.SIGTERM)]

    # killpg 发现组已消失：未实际发信号但可安全释放
    killpg_calls.clear()
    monkeypatch.setattr(
        bp, "_pid_alive", lambda _pid: True
    )  # 初次 verify alive；第二次 getpgid
    monkeypatch.setattr(bp.os, "getpgid", lambda _pid: 500)
    calls = {"n": 0}

    def killpg_lookup(_g, _s):
        calls["n"] += 1
        raise ProcessLookupError()

    monkeypatch.setattr(bp.os, "killpg", killpg_lookup)
    v = bp.kill_pid_tree_verified(
        500, expected_pgid=500, expected_identity="npm", expected_start_identity="start-1"
    )
    assert v.status == "already_gone" and v.safe_to_release and not v.signaled

    # 权限不足 → kill_failed，不提前释放
    def killpg_perm(_g, _s):
        raise PermissionError()

    monkeypatch.setattr(bp.os, "killpg", killpg_perm)
    v = bp.kill_pid_tree_verified(
        500, expected_pgid=500, expected_identity="npm", expected_start_identity="start-1"
    )
    assert v.status == "kill_failed" and not v.safe_to_release

    # TERM 后超时 → SIGKILL；仍存活则 kill_failed
    sigs: list[int] = []
    ticks = iter([0.0, 0.01, 10.0, 20.0, 30.0, 40.0])
    monkeypatch.setattr(bp.os, "killpg", lambda _g, sig: sigs.append(sig))
    monkeypatch.setattr(bp.time, "monotonic", lambda: next(ticks, 100.0))
    monkeypatch.setattr(bp, "_pid_alive", lambda _pid: True)
    v = bp.kill_pid_tree_verified(
        500, expected_pgid=500, expected_identity="npm", expected_start_identity="start-1", grace_seconds=0.01
    )
    assert sigs == [bp.signal.SIGTERM, bp.signal.SIGKILL]
    assert v.status == "kill_failed"

    # Windows：身份/启动标识核实后 taskkill；成功/失败
    monkeypatch.setattr(bp.sys, "platform", "win32")
    monkeypatch.setattr(bp, "_proc_identity", lambda _pid: "npm run build")
    monkeypatch.setattr(bp, "process_start_identity", lambda _pid: "start-win")
    win_cmds: list[list[str]] = []
    dead = iter([True, False])
    monkeypatch.setattr(bp, "_pid_alive", lambda _pid: next(dead, False))
    monkeypatch.setattr(
        bp.subprocess,
        "run",
        lambda cmd, **kw: (win_cmds.append(cmd), subprocess.CompletedProcess(cmd, 0))[1],
    )
    v = bp.kill_pid_tree_verified(
        500,
        expected_pgid=None,
        expected_identity="npm",
        expected_start_identity="start-win",
    )
    assert v.signaled and win_cmds == [["taskkill", "/PID", "500", "/T", "/F"]]
    monkeypatch.setattr(bp, "_pid_alive", lambda _pid: True)
    v = bp.kill_pid_tree_verified(
        500,
        expected_pgid=None,
        expected_identity="npm",
        expected_start_identity="start-win",
    )
    assert v.status == "kill_failed" and not v.signaled
def test_wait_with_cancel_timeout_and_bytes_partial() -> None:
    """覆盖 wait_with_cancel 的剩余超时退出、空 stdout 与 bytes partial 解码分支。"""

    class _FakeProc:
        def __init__(self, effects) -> None:
            self._effects = list(effects)

        def communicate(self, timeout=None):
            item = self._effects.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    # 超时为 0 时直接返回空串
    assert wait_with_cancel(_FakeProc([]), timeout=0.0, should_cancel=lambda: False) == ""

    # TimeoutExpired(stdout=None) + TimeoutExpired(stdout=b"chunk") 然后取消
    calls = 0

    def cancel_after_two() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 3

    proc = _FakeProc(
        [
            subprocess.TimeoutExpired("cmd", 0.1, output=None),
            subprocess.TimeoutExpired("cmd", 0.1, output=b"bytes-chunk"),
        ]
    )
    out = wait_with_cancel(proc, timeout=5.0, should_cancel=cancel_after_two, poll_interval=0.01)
    assert out == "bytes-chunk"
