"""W03.06 Caddy 默认推荐安装、独立复检与服务保护测试。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from local_webpage_access import host_bootstrap
from local_webpage_access.host_bootstrap import (
    CaddyOfferResult,
    ComponentNeed,
    DockerOfferResult,
    maybe_offer_caddy_install,
)
from local_webpage_access.version_requirements import MIN_CADDY_VERSION


def _proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_caddy_ok_skips_install_and_reports_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        host_bootstrap,
        "detect_caddy",
        lambda **_: ComponentNeed(name="caddy", status="ok", version="2.11.4"),
    )
    monkeypatch.setattr(
        host_bootstrap.shutil, "which", lambda name: "/opt/caddy" if name == "caddy" else None
    )
    called: list = []
    result = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=None,
        confirm=lambda prompt: called.append(prompt) or True,
        runner=lambda cmd: called.append(cmd),
    )
    assert result.status == "ok"
    assert result.attempted is False
    assert result.binary == "/opt/caddy"
    assert called == []


def test_caddy_missing_noninteractive_default_no_prompt_no_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        host_bootstrap, "detect_caddy", lambda **_: ComponentNeed(name="caddy", status="missing")
    )
    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: False)
    monkeypatch.setattr(host_bootstrap.shutil, "which", lambda name: None)
    called: list = []
    result = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=None,
        confirm=lambda prompt: called.append(prompt) or True,
        runner=lambda cmd: called.append(cmd),
    )
    assert result.status == "skipped"
    assert result.attempted is False
    assert result.restricted is True
    assert called == []
    assert any("非交互" in msg for msg in result.messages)


def test_caddy_missing_interactive_prompt_defaults_yes_and_rechecks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = [
        ComponentNeed(name="caddy", status="missing"),
        ComponentNeed(name="caddy", status="ok", version=MIN_CADDY_VERSION),
    ]
    monkeypatch.setattr(host_bootstrap, "detect_caddy", lambda **_: states.pop(0))
    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(host_bootstrap, "_system_caddy_service_active", lambda *a, **k: None)
    monkeypatch.setattr(
        host_bootstrap.shutil,
        "which",
        lambda name: "/usr/local/bin/caddy" if name == "caddy" else None,
    )
    prompts: list[str] = []
    commands: list[list[str]] = []

    def confirm(prompt: str) -> bool:
        prompts.append(prompt)
        return True

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        return _proc(0)

    result = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=None,
        confirm=confirm,
        runner=fake_run,
    )
    assert prompts == [
        "强烈推荐安装 Caddy，以使用路径别名、HTTPS 和远程访问控制。现在安装吗？[Y/n] "
    ]
    assert len(commands) == 1
    assert commands[0][0] == "bash"
    assert result.status == "installed"
    assert result.attempted is True
    assert result.script_ok is True
    assert result.recheck_ok is True


def test_caddy_prompt_enter_accepts_and_explicit_flags_skip_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = [
        ComponentNeed(name="caddy", status="missing"),
        ComponentNeed(name="caddy", status="ok", version="2.11.4"),
    ]
    monkeypatch.setattr(
        host_bootstrap,
        "detect_caddy",
        lambda **_: (
            states.pop(0) if states else ComponentNeed(name="caddy", status="ok", version="2.11.4")
        ),
    )
    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(host_bootstrap, "_system_caddy_service_active", lambda *a, **k: None)
    monkeypatch.setattr(
        host_bootstrap.shutil,
        "which",
        lambda name: "/usr/local/bin/caddy" if name == "caddy" else None,
    )
    calls: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: calls.append(prompt) or "")
    result = maybe_offer_caddy_install(platform="macos", runner=lambda cmd: _proc(0))
    assert result.status == "installed"
    assert len(calls) == 1

    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(
        host_bootstrap, "detect_caddy", lambda **_: ComponentNeed(name="caddy", status="missing")
    )
    prompts: list[str] = []
    skipped = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=False,
        confirm=lambda p: prompts.append(p) or True,
    )
    assert skipped.status == "skipped"
    assert prompts == []

    states[:] = [
        ComponentNeed(name="caddy", status="missing"),
        ComponentNeed(name="caddy", status="ok", version="2.11.4"),
    ]
    monkeypatch.setattr(host_bootstrap, "detect_caddy", lambda **_: states.pop(0))
    installed = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=True,
        confirm=lambda p: prompts.append(p) or False,
        runner=lambda cmd: _proc(0),
    )
    assert installed.status == "installed"
    assert prompts == []


def test_caddy_outdated_separate_confirmation_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        host_bootstrap,
        "detect_caddy",
        lambda **_: ComponentNeed(name="caddy", status="outdated", version="2.6.0"),
    )
    monkeypatch.setattr(
        host_bootstrap.shutil, "which", lambda name: "/usr/bin/caddy" if name == "caddy" else None
    )
    monkeypatch.setattr(host_bootstrap, "_stdin_is_interactive", lambda: True)
    prompts: list[str] = []
    skipped = maybe_offer_caddy_install(
        platform="macos",
        confirm=lambda prompt: prompts.append(prompt) or False,
    )
    assert skipped.status == "skipped"
    assert len(prompts) == 1
    assert "升级可能影响" in prompts[0]
    assert "[y/N]" in prompts[0]

    states = [
        ComponentNeed(name="caddy", status="missing"),
        ComponentNeed(name="caddy", status="missing"),
    ]
    monkeypatch.setattr(host_bootstrap, "detect_caddy", lambda **_: states.pop(0))
    monkeypatch.setattr(host_bootstrap, "_system_caddy_service_active", lambda *a, **k: None)
    failed = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=True,
        runner=lambda cmd: _proc(1, stderr="brew failed"),
    )
    assert failed.status == "failed"
    assert failed.script_ok is False
    assert failed.recheck_ok is False
    assert any("brew failed" in msg for msg in failed.messages)

    # 安装后复检失败与脚本失败可区分
    monkeypatch.setattr(
        host_bootstrap, "detect_caddy", lambda **_: ComponentNeed(name="caddy", status="missing")
    )
    recheck_failed = maybe_offer_caddy_install(
        platform="macos",
        install_caddy=True,
        runner=lambda cmd: _proc(0),
    )
    assert recheck_failed.status == "failed"
    assert recheck_failed.script_ok is True
    assert recheck_failed.recheck_ok is False


def test_caddy_install_stops_when_system_service_exists_and_preserve_script_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        host_bootstrap, "detect_caddy", lambda **_: ComponentNeed(name="caddy", status="missing")
    )
    monkeypatch.setattr(
        host_bootstrap.shutil, "which", lambda name: "/usr/bin/caddy" if name == "caddy" else None
    )
    commands: list[list[str]] = []
    monkeypatch.setattr(
        host_bootstrap,
        "_system_caddy_service_active",
        lambda *a, **k: "检测到已有系统 caddy.service（is-active=active）",
    )
    result = maybe_offer_caddy_install(
        platform="linux",
        install_caddy=True,
        runner=lambda cmd: commands.append(cmd),
    )
    assert result.status == "failed"
    assert result.attempted is False
    assert commands == []
    assert any("系统 caddy.service" in msg for msg in result.messages)

    scripts = Path(__file__).resolve().parents[2] / "src/local_webpage_access/scripts"
    linux = (scripts / "install-caddy-linux.sh").read_text(encoding="utf-8")
    assert "LWA_CADDY_PRESERVE_SYSTEM_SERVICE" in linux
    assert "默认推荐流程不接管/停止已有服务" in linux
    mac = (scripts / "install-caddy-macos.sh").read_text(encoding="utf-8")
    assert "LWA_CADDY_PRESERVE_SYSTEM_SERVICE" in mac


def _stub_init_cli(monkeypatch: pytest.MonkeyPatch) -> dict:
    from local_webpage_access import autostart as asm

    captured: dict = {"caddy": [], "docker": []}
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.existing_foreign_manager_hint", lambda *a, **k: None
    )
    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_caddy_install",
        lambda **kwargs: (
            captured["caddy"].append(kwargs)
            or CaddyOfferResult(messages=["caddy-offer"], status="ok")
        ),
    )
    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_docker_install",
        lambda **kwargs: captured["docker"].append(kwargs) or DockerOfferResult(messages=[]),
    )
    monkeypatch.setattr(
        asm,
        "maybe_offer_autostart_install",
        lambda *a, **k: type("R", (), {"messages": [], "attempted": False, "ok": True})(),
    )
    return captured


def test_init_cli_caddy_flags_and_gateway_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.cli import app

    captured = _stub_init_cli(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(app, ["init", "--workspace", str(tmp_path / "a")])
    assert result.exit_code == 0, result.output
    assert len(captured["caddy"]) == 1
    assert captured["caddy"][0]["install_caddy"] is None
    assert len(captured["docker"]) == 1

    captured = _stub_init_cli(monkeypatch)
    result = runner.invoke(
        app, ["init", "--workspace", str(tmp_path / "b"), "--install-caddy", "--no-install-docker"]
    )
    assert result.exit_code == 0, result.output
    assert captured["caddy"][0]["install_caddy"] is True

    captured = _stub_init_cli(monkeypatch)
    result = runner.invoke(
        app,
        [
            "init",
            "--workspace",
            str(tmp_path / "c"),
            "--static-gateway",
            "builtin",
            "--no-install-docker",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["caddy"] == []

    result = runner.invoke(
        app, ["init", "--workspace", str(tmp_path / "d"), "--install-caddy", "--no-install-caddy"]
    )
    assert result.exit_code == 2
    assert "互斥" in result.output

    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_caddy_install",
        lambda **kwargs: CaddyOfferResult(
            messages=["failed"], status="failed", attempted=True, script_ok=False, recheck_ok=False
        ),
    )
    result = runner.invoke(app, ["init", "--workspace", str(tmp_path / "e"), "--no-install-docker"])
    assert result.exit_code == 1


def test_setup_cli_caddy_offer_json_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_webpage_access.cli import app
    from local_webpage_access.setup import SetupReport

    calls: list[dict] = []
    monkeypatch.setattr(
        "local_webpage_access.setup.run_setup",
        lambda **kwargs: SetupReport(platform="macos", items=[]),
    )
    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_docker_install",
        lambda **kwargs: DockerOfferResult(messages=[]),
    )

    def fake_caddy(**kwargs):
        calls.append(kwargs)
        return CaddyOfferResult(messages=["caddy-msg"], status="skipped", restricted=True)

    monkeypatch.setattr(host_bootstrap, "maybe_offer_caddy_install", fake_caddy)
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["caddy_offer"]["status"] == "skipped"
    assert data["caddy_offer"]["restricted"] is True
    assert calls[0]["install_caddy"] is False  # JSON 默认不安装

    calls.clear()
    result = runner.invoke(app, ["setup", "--no-install-caddy"])
    assert result.exit_code == 0, result.output
    assert calls[0]["install_caddy"] is False

    result = runner.invoke(app, ["setup", "--install-caddy", "--no-install-caddy"])
    assert result.exit_code == 2
    assert "互斥" in result.output

    monkeypatch.setattr(
        host_bootstrap,
        "maybe_offer_caddy_install",
        lambda **kwargs: CaddyOfferResult(
            messages=["failed"], status="failed", attempted=True, script_ok=False, recheck_ok=False
        ),
    )
    result = runner.invoke(app, ["setup", "--install-caddy"])
    assert result.exit_code == 1


def test_linux_preserve_mode_disables_only_newly_enabled_service(tmp_path: Path) -> None:
    script = (
        Path(__file__).resolve().parents[2]
        / "src/local_webpage_access/scripts/install-caddy-linux.sh"
    ).read_text(encoding="utf-8")
    script = script.rsplit('\nmain "$@"', 1)[0]
    sourced = tmp_path / "install-functions.sh"
    sourced.write_text(script, encoding="utf-8")
    state = tmp_path / "service-state"
    harness = r'''
set -euo pipefail
source "$1"
STATE="$2"
systemctl() {
  local action="$1"
  if [[ "$action" == "disable" ]]; then
    printf 'active=inactive\nenabled=disabled\n' > "$STATE"
    return 0
  fi
  active="inactive"
  enabled="disabled"
  if [[ -f "$STATE" ]]; then
    source "$STATE"
  fi
  if [[ "$action" == "is-active" ]]; then
    printf '%s\n' "$active"
    [[ "$active" == "active" ]]
    return
  fi
  if [[ "$action" == "is-enabled" ]]; then
    printf '%s\n' "$enabled"
    [[ "$enabled" == "enabled" || "$enabled" == "enabled-runtime" ]]
    return
  fi
  return 0
}
run_sudo() { "$@"; }
export LWA_CADDY_PRESERVE_SYSTEM_SERVICE=1
printf 'active=inactive\nenabled=disabled\n' > "$STATE"
preserve_preexisting_service_state
printf 'active=active\nenabled=enabled\n' > "$STATE"
disable_system_caddy_service
grep -q 'active=inactive' "$STATE"
grep -q 'enabled=disabled' "$STATE"
printf 'active=active\nenabled=enabled\n' > "$STATE"
if (preserve_preexisting_service_state); then
  echo 'preexisting service was not rejected' >&2
  exit 9
fi
'''
    result = subprocess.run(
        ["bash", "-c", harness, "bash", str(sourced), str(state)],
        capture_output=True,
        check=False,
    )
    output = result.stdout.decode("utf-8", "replace") + result.stderr.decode(
        "utf-8", "replace"
    )
    assert result.returncode == 0, output
    assert "停用本次安装新启用" in output
    assert "默认推荐流程不接管/停止已有服务" in output
