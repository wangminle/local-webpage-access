from __future__ import annotations

import plistlib
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_webpage_access import autostart as asm
from local_webpage_access.config import Config
from local_webpage_access.paths import Workspace


def _decode_working_directory(unit: str) -> str:
    line = next(ln for ln in unit.splitlines() if ln.startswith("WorkingDirectory="))
    return asm._decode_systemd_path(line.split("=", 1)[1])


def _parse_exec_start(unit: str) -> list[str]:
    line = next(ln for ln in unit.splitlines() if ln.startswith("ExecStart="))
    raw = line[len("ExecStart=") :]
    return asm._unescape_systemd_args(shlex.split(raw))


def test_systemd_special_path_and_python_roundtrip(tmp_path: Path) -> None:
    root = tmp_path / 'ws space "quote" $€¥ 100%'
    root.mkdir()
    python_exe = '/opt/py "quoted" $money %cache/python3'
    unit = asm.build_systemd_unit(
        "daemon",
        python_exe=python_exe,
        workspace_root=root,
        caddy_dir='/opt/caddy "q" $/bin',
    )
    assert _decode_working_directory(unit) == str(root)
    assert _parse_exec_start(unit) == [
        python_exe,
        "-m",
        asm.SERVICE_MODULES["daemon"],
        "--workspace",
        str(root),
    ]
    # 生成文本不能让美元符号裸露给 systemd 展开，也不能出现 shell 单引号。
    exec_line = next(ln for ln in unit.splitlines() if ln.startswith("ExecStart="))
    assert "$$" in exec_line
    assert '"--workspace"' in exec_line and '"' in exec_line
    assert "'" not in exec_line


def test_systemd_unit_ownership_roundtrip_with_special_path(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "systemd_available", lambda: True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / 'workspace "quoted" $€ 50%'
    root.mkdir()
    backend = asm.select_backend(asm.PLATFORM_LINUX)
    unit_path = backend.unit_path("daemon")
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(
        asm.build_systemd_unit("daemon", python_exe="/py", workspace_root=root),
        encoding="utf-8",
    )
    assert asm.unit_points_to_workspace(backend, "daemon", root)
    near = tmp_path / 'workspace "quoted" $€ 50% other'
    near.mkdir()
    assert not asm.unit_points_to_workspace(backend, "daemon", near)


def test_launchd_special_paths_roundtrip_and_control_rejected(tmp_path: Path) -> None:
    root = tmp_path / 'plist space "quoted" $€¥ 100%'
    root.mkdir()
    python_exe = '/opt/py "q" $€/python3'
    caddy_dir = '/opt/caddy "dir" $€/bin'
    data = asm.build_launchd_plist(
        "manager", python_exe=python_exe, workspace_root=root, caddy_dir=caddy_dir
    )
    encoded = plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=False)
    parsed = plistlib.loads(encoded)
    assert parsed["ProgramArguments"] == [
        python_exe,
        "-m",
        asm.SERVICE_MODULES["manager"],
        "--workspace",
        str(root),
    ]
    assert parsed["WorkingDirectory"] == str(root)
    assert caddy_dir in parsed["EnvironmentVariables"]["PATH"]
    assert parsed["StandardOutPath"] == str(root / "logs" / "launchd-manager.out")

    with pytest.raises(ValueError):
        asm.build_launchd_plist(
            "daemon",
            python_exe="/py",
            workspace_root=Path("/tmp/line\nbreak"),
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"python_exe": "/py\nbad", "workspace_root": Path("/tmp/ok")},
        {"python_exe": "/py", "workspace_root": Path("/tmp/bad\r")},
        {"python_exe": "/py", "workspace_root": Path("/tmp/tab\tbad")},
        {"python_exe": "/py", "workspace_root": Path("/tmp/ok"), "caddy_dir": "/opt/nul\x00"},
    ],
)
def test_systemd_rejects_control_characters(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        asm.build_systemd_unit("daemon", **kwargs)


def test_wsl_script_quotes_distro_for_powershell_and_rejects_newline(monkeypatch) -> None:
    monkeypatch.setattr(asm, "wsl_distro", lambda: "My \"Distro\" O'Brien $HOME `tick")
    script = asm.render_wsl_windows_script(Workspace("/tmp/x"), Config())
    assert "$distro = 'My \"Distro\" O''Brien $HOME `tick'\n" in script
    assert "$distro = \"" not in script

    monkeypatch.setattr(asm, "wsl_distro", lambda: "Ubuntu\nNewLine")
    with pytest.raises(ValueError):
        asm.render_wsl_windows_script(Workspace("/tmp/x"), Config())


def test_python_version_uses_structured_json_output(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if "json.dumps" in cmd[-1]:
            return SimpleNamespace(returncode=0, stdout="[3, 14]\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(asm.subprocess, "run", fake_run)
    ok, msg = asm._python_version_ok("/usr/bin/python3")
    assert ok is True
    assert "3.14" in msg
    assert len(calls) == 2
    assert "json.dumps" in calls[0][-1]
    assert "eval" not in calls[0][-1]


@pytest.mark.parametrize(
    "stdout",
    [
        "(3, 14)\n",
        '["3", 14]\n',
        "[true, 14]\n",
        "[3, 14, 0]\n",
        "[3]\n",
        "3\n",
        "[]\n",
        "not-json\n",
    ],
)
def test_python_version_rejects_malformed_or_wrong_typed_output(
    monkeypatch, stdout: str
) -> None:
    def fake_run(cmd, **kwargs):
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(asm.subprocess, "run", fake_run)
    ok, msg = asm._python_version_ok("/usr/bin/python3")
    assert ok is False
    assert "无法解析版本" in msg


def test_python_version_rejects_old_python_from_structured_pair(monkeypatch) -> None:
    def fake_run(cmd, **kwargs):
        return SimpleNamespace(returncode=0, stdout="[3, 12]\n", stderr="")

    monkeypatch.setattr(asm.subprocess, "run", fake_run)
    ok, msg = asm._python_version_ok("/usr/bin/python3")
    assert ok is False
    assert "3.12 < 3.13" in msg


def test_systemd_working_directory_preserves_spaces_and_quotes_without_c_escapes(tmp_path: Path) -> None:
    root = tmp_path / 'ws space "quoted" \\ path'
    unit = asm.build_systemd_unit("daemon", python_exe="/py", workspace_root=root)
    line = next(ln for ln in unit.splitlines() if ln.startswith("WorkingDirectory="))
    assert line == f"WorkingDirectory={root}"
    assert '\\"' not in line and "\\\\" not in line


def test_enabled_state_probe_failures_are_unknown_not_enabled() -> None:
    systemd = asm.SystemdUserBackend()
    assert systemd.enabled_state("daemon", lambda *a, **k: SimpleNamespace(returncode=1, stdout="")) is None
    launchd = asm.MacLaunchdBackend()
    assert launchd.enabled_state("manager", lambda *a, **k: SimpleNamespace(returncode=1, stdout="")) is None
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
        monkeypatch.setattr(asm, "_linger_username", lambda: "tester")
        assert asm.linger_enabled_state(runner=lambda *a, **k: SimpleNamespace(returncode=1, stdout="")) is None
    finally:
        monkeypatch.undo()


def test_systemd_environment_path_roundtrip_decode(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(asm, "detect_platform", lambda: asm.PLATFORM_LINUX)
    monkeypatch.setattr(asm, "systemd_available", lambda: True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    caddy_dir = '/opt/caddy "q" $€ %bin'
    monkeypatch.setattr(asm, "_build_path_env", lambda *a, **k: f"/usr/bin:{caddy_dir}")
    backend = asm.select_backend(asm.PLATFORM_LINUX)
    path = backend.unit_path("daemon")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        asm.build_systemd_unit(
            "daemon",
            python_exe="/py",
            workspace_root=tmp_path / "ws",
            caddy_dir=caddy_dir,
        ),
        encoding="utf-8",
    )
    assert asm._unit_path_env("daemon", asm.PLATFORM_LINUX) == f"/usr/bin:{caddy_dir}"