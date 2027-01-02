from __future__ import annotations

import builtins
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from local_webpage_access import host_bootstrap as hb
from local_webpage_access.cli import app


def _setup_report(*, ready: bool):
    return SimpleNamespace(
        platform="linux",
        ready=ready,
        items=[
            SimpleNamespace(
                to_dict=lambda: {
                    "name": "docker",
                    "status": "ok" if ready else "fail",
                    "message": "docker state",
                }
            )
        ],
    )


@pytest.mark.parametrize("interactive", [True, False], ids=["interactive", "pipe"])
def test_setup_json_default_never_reads_input_or_installs(
    monkeypatch, interactive: bool
) -> None:
    """W16.4/M41：交互与管道下 setup --json 默认均不询问、不安装，stdout 纯 JSON。"""
    calls: list[dict] = []

    def fake_setup(**kwargs):
        calls.append(kwargs)
        return _setup_report(ready=False)

    monkeypatch.setattr("local_webpage_access.setup.run_setup", fake_setup)
    monkeypatch.setattr(
        hb,
        "detect_docker_engine",
        lambda **k: hb.DockerEngineState(status="missing", detail="missing"),
    )
    monkeypatch.setattr(
        hb,
        "detect_caddy",
        lambda **k: hb.ComponentNeed(name="caddy", status="missing"),
    )
    monkeypatch.setattr(hb, "_stdin_is_interactive", lambda: interactive)

    def _forbid_input(*args, **kwargs):
        raise AssertionError("setup --json 不得读取 stdin")

    monkeypatch.setattr(builtins, "input", _forbid_input)

    result = CliRunner().invoke(app, ["setup", "--json"])

    assert result.exit_code == 1
    assert result.stdout.lstrip().startswith("{")
    assert result.stdout.rstrip().endswith("}")
    payload = json.loads(result.stdout)
    assert payload["ready"] is False
    assert payload["caddy_offer"]["status"] == "skipped"
    assert payload["caddy_offer"]["attempted"] is False
    assert payload["docker_offer"]["attempted"] is False
    assert any("已跳过 Docker 安装" in m for m in payload["docker_offer"]["messages"])
    assert any("已跳过 Caddy 安装" in m for m in payload["caddy_offer"]["messages"])
    stderr = result.stderr if hasattr(result, "stderr") else result.output
    assert "已跳过 Docker 安装" in stderr
    assert result.stdout.lstrip().startswith("{")
    # 仅执行检测，不因 JSON 默认安装而复检。
    assert len(calls) == 1


def test_full_bootstrap_non_interactive_never_reads_stdin(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        hb,
        "plan_full_install",
        lambda **kwargs: [
            hb.InstallPlanItem(kind="docker", script=Path("install-docker-linux.sh"), reason="missing")
        ],
    )
    monkeypatch.setattr(hb, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    result = hb.run_full_bootstrap(non_interactive=True, workspace_root=tmp_path)
    assert result.skipped_no_confirm is True
    assert result.ok is False
    assert any("非交互模式" in message for message in result.messages)


def test_setup_json_ready_exit_code_matches_detection(monkeypatch) -> None:
    monkeypatch.setattr(
        "local_webpage_access.setup.run_setup",
        lambda **k: _setup_report(ready=True),
    )
    monkeypatch.setattr(
        hb,
        "detect_docker_engine",
        lambda **k: hb.DockerEngineState(status="ok", version="29.1.0"),
    )
    monkeypatch.setattr(
        hb,
        "detect_caddy",
        lambda **k: hb.ComponentNeed(
            name="caddy", status="ok", version="v2.11.9", recommended=True
        ),
    )
    monkeypatch.setattr(hb, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(
        builtins, "input", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    result = CliRunner().invoke(app, ["setup", "--json", "--static-gateway", "builtin"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ready"] is True


def test_setup_script_and_autostart_json_are_structured(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access import autostart as asm
    from local_webpage_access.config import Config
    from local_webpage_access.paths import Workspace

    runner = CliRunner()
    script_result = runner.invoke(app, ["setup", "--script", "--json"])
    assert script_result.exit_code == 0, script_result.output
    script_payload = json.loads(script_result.stdout)
    assert script_payload["ok"] is True
    assert "catalog" in script_payload and "referenceScript" in script_payload

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    config = Config(staticGateway="builtin")
    monkeypatch.setattr(
        "local_webpage_access.cli.system.open_workspace_registry",
        lambda: (ws, config, None),
    )
    monkeypatch.setattr(
        asm,
        "install",
        lambda *args, **kwargs: SimpleNamespace(
            enable_ok=True,
            written=[SimpleNamespace(name="daemon", path=tmp_path / "daemon.service")],
        ),
    )
    result = runner.invoke(app, ["setup", "--autostart", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["written"][0]["name"] == "daemon"


def test_setup_json_explicit_docker_install_runs_and_keeps_stdout_pure(
    monkeypatch,
) -> None:
    """显式 --install-docker 在 JSON 模式下仍执行；安装输出走 stderr，stdout 单对象。"""
    setup_calls = {"n": 0}

    def fake_setup(**kwargs):
        setup_calls["n"] += 1
        return _setup_report(ready=setup_calls["n"] > 1)

    monkeypatch.setattr("local_webpage_access.setup.run_setup", fake_setup)
    detect_calls = {"n": 0}

    def fake_detect_docker(**kwargs):
        detect_calls["n"] += 1
        if detect_calls["n"] == 1:
            return hb.DockerEngineState(status="missing")
        return hb.DockerEngineState(status="ok", version="29.1.0")

    monkeypatch.setattr(hb, "detect_docker_engine", fake_detect_docker)
    monkeypatch.setattr(
        hb,
        "detect_docker_compose",
        lambda **k: hb.ComponentNeed(name="compose", status="ok", version="2.40.2"),
    )
    monkeypatch.setattr(hb, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(
        builtins, "input", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )

    def fake_runner(cmd, **kwargs):
        print("script-progress-line")
        return subprocess.CompletedProcess(cmd, 0, stdout="script-progress-line", stderr="")

    monkeypatch.setattr(hb, "_default_subprocess_run", fake_runner)

    result = CliRunner().invoke(
        app,
        ["setup", "--json", "--install-docker", "--static-gateway", "builtin"],
    )

    assert result.exit_code == 0, result.output
    assert result.stdout.lstrip().startswith("{")
    assert result.stdout.rstrip().endswith("}")
    payload = json.loads(result.stdout)
    assert payload["docker_offer"]["attempted"] is True
    assert payload["docker_offer"]["script_ok"] is True
    assert payload["docker_offer"]["recheck_ok"] is True
    assert setup_calls["n"] == 2
    assert "script-progress-line" not in result.stdout
    stderr = result.stderr if hasattr(result, "stderr") else result.output
    assert "script-progress-line" in stderr


def test_setup_json_explicit_docker_install_failure_exit_nonzero(monkeypatch) -> None:
    monkeypatch.setattr(
        "local_webpage_access.setup.run_setup",
        lambda **k: _setup_report(ready=False),
    )
    monkeypatch.setattr(
        hb,
        "detect_docker_engine",
        lambda **k: hb.DockerEngineState(status="missing"),
    )
    monkeypatch.setattr(hb, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(
        builtins, "input", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )

    def fake_runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="install failed")

    monkeypatch.setattr(hb, "_default_subprocess_run", fake_runner)
    result = CliRunner().invoke(
        app,
        ["setup", "--json", "--install-docker", "--static-gateway", "builtin"],
    )
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["docker_offer"]["attempted"] is True
    assert payload["docker_offer"]["script_ok"] is False
    stderr = result.stderr if hasattr(result, "stderr") else result.output
    assert "install failed" in stderr
    assert result.stdout.lstrip().startswith("{")