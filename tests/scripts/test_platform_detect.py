"""``platform_detect`` 全分支单测（macOS / Linux / WSL / Windows / unknown）。"""

from __future__ import annotations

import builtins
import io

import pytest

from local_webpage_access import platform_detect as pd


def test_read_proc_version_and_is_wsl(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 _read_proc_version（成功/OSError）与 is_wsl 全路径。"""
    real_open = builtins.open

    def fake_open_ok(path, *args, **kwargs):
        if str(path) == "/proc/version":
            return io.StringIO("Linux version 5.15.167-Microsoft-standard-WSL2")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open_ok)
    assert "microsoft" in pd._read_proc_version()

    def fake_open_err(path, *args, **kwargs):
        if str(path) == "/proc/version":
            raise OSError("missing")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open_err)
    assert pd._read_proc_version() == ""

    # 非 Linux 直接 False
    monkeypatch.setattr(pd.platform, "system", lambda: "Darwin")
    assert pd.is_wsl() is False

    # Linux + WSL_INTEROP / /run/WSL / /proc/version 回退
    monkeypatch.setattr(pd.platform, "system", lambda: "Linux")
    monkeypatch.setenv("WSL_INTEROP", "/run/WSL/1_interop")
    monkeypatch.setattr(pd.os.path, "isdir", lambda _p: False)
    assert pd.is_wsl() is True

    monkeypatch.delenv("WSL_INTEROP", raising=False)
    monkeypatch.setattr(pd.os.path, "isdir", lambda p: str(p) == "/run/WSL")
    assert pd.is_wsl() is True

    monkeypatch.setattr(pd.os.path, "isdir", lambda _p: False)
    monkeypatch.setattr(pd, "_read_proc_version", lambda: "linux 6.1 microsoft wsl2")
    assert pd.is_wsl() is True
    monkeypatch.setattr(pd, "_read_proc_version", lambda: "linux 6.8 generic")
    assert pd.is_wsl() is False


def test_wsl_distro_all_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 wsl_distro：非 WSL、环境变量、os-release 命中/无 NAME/OSError。"""
    monkeypatch.setattr(pd, "is_wsl", lambda: False)
    assert pd.wsl_distro() is None

    monkeypatch.setattr(pd, "is_wsl", lambda: True)
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    assert pd.wsl_distro() == "Ubuntu-24.04"

    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    real_open = builtins.open

    def open_with_name(path, *args, **kwargs):
        if str(path) == "/etc/os-release":
            return io.StringIO('ID=ubuntu\nNAME="Ubuntu"\nVERSION_ID="24.04"\n')
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_with_name)
    assert pd.wsl_distro() == "Ubuntu"

    def open_without_name(path, *args, **kwargs):
        if str(path) == "/etc/os-release":
            return io.StringIO('ID=ubuntu\nVERSION_ID="24.04"\n')
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_without_name)
    assert pd.wsl_distro() == "unknown"

    def open_oserror(path, *args, **kwargs):
        if str(path) == "/etc/os-release":
            raise OSError("no os-release")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_oserror)
    assert pd.wsl_distro() == "unknown"


def test_detect_platform_unix_systemd_and_hidden_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 detect_platform、is_unix_like、systemd_available 与 subprocess_hidden_kwargs。"""
    monkeypatch.setattr(pd.platform, "system", lambda: "Darwin")
    assert pd.detect_platform() == pd.PLATFORM_MACOS
    assert pd.is_unix_like() is True
    assert pd.systemd_available() is False

    monkeypatch.setattr(pd.platform, "system", lambda: "Linux")
    monkeypatch.setattr(pd, "is_wsl", lambda: True)
    assert pd.detect_platform() == pd.PLATFORM_WSL
    assert pd.is_unix_like() is True

    monkeypatch.setattr(pd, "is_wsl", lambda: False)
    assert pd.detect_platform() == pd.PLATFORM_LINUX
    monkeypatch.setattr(pd.shutil, "which", lambda _name: None)
    assert pd.systemd_available() is False
    monkeypatch.setattr(pd.shutil, "which", lambda _name: "/usr/bin/systemctl")
    monkeypatch.setattr(pd.os.path, "isdir", lambda p: str(p) == "/run/systemd/system")
    assert pd.systemd_available() is True
    monkeypatch.setattr(pd.os.path, "isdir", lambda _p: False)
    assert pd.systemd_available() is False

    monkeypatch.setattr(pd.platform, "system", lambda: "Windows")
    assert pd.detect_platform() == pd.PLATFORM_WINDOWS
    assert pd.is_unix_like() is False

    monkeypatch.setattr(pd.platform, "system", lambda: "SunOS")
    assert pd.detect_platform() == pd.PLATFORM_UNKNOWN
    assert pd.is_unix_like() is False

    monkeypatch.setattr(pd.sys, "platform", "win32")
    assert "creationflags" in pd.subprocess_hidden_kwargs()
    monkeypatch.setattr(pd.sys, "platform", "darwin")
    assert pd.subprocess_hidden_kwargs() == {}
