from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "src" / "local_webpage_access" / "scripts" / "install-docker-linux.sh"
DEFAULT_MIRROR = "https://docker.m.daocloud.io"


def _write_exec(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _write_os_release(tmp_path: Path) -> Path:
    path = tmp_path / "os-release"
    path.write_text(
        'ID=ubuntu\nVERSION_ID="24.04"\nVERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n',
        encoding="utf-8",
    )
    return path


def _stub_bin(tmp_path: Path, *, fail_restart: bool = False) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands.log"
    fail_marker = tmp_path / "fail-restart"
    if fail_restart:
        fail_marker.write_text("1", encoding="utf-8")

    _write_exec(bin_dir / "id", 'if [ "${1:-}" = "-u" ]; then echo 1000; else echo 1000; fi\n')
    _write_exec(
        bin_dir / "docker",
        """case "$1" in
  version) echo "29.1.0" ;;
  compose)
    if [ "${2:-}" = "version" ] && [ "${3:-}" = "--short" ]; then
      echo "2.40.2"
    fi
    ;;
esac
exit 0
""",
    )
    _write_exec(
        bin_dir / "sudo",
        f"""printf 'sudo %s\\n' "$*" >> "{log}"
if [ "${{1:-}}" = "-n" ] || [ "${{1:-}}" = "-v" ]; then exit 0; fi
exec "$@"
""",
    )
    _write_exec(
        bin_dir / "systemctl",
        f"""printf 'systemctl %s\\n' "$*" >> "{log}"
if [ -f "{fail_marker}" ]; then exit 1; fi
exit 0
""",
    )
    _write_exec(
        bin_dir / "dpkg",
        f"""printf 'dpkg %s\\n' "$*" >> "{log}"
if [ "${{1:-}}" = "--print-architecture" ]; then echo amd64; fi
exit 0
""",
    )
    _write_exec(
        bin_dir / "apt-get",
        f"""printf 'apt-get %s\\n' "$*" >> "{log}"
exit 0
""",
    )
    _write_exec(
        bin_dir / "curl",
        f"""printf 'curl %s\\n' "$*" >> "{log}"
exit 0
""",
    )
    _write_exec(
        bin_dir / "dnf",
        f"""printf 'dnf %s\\n' "$*" >> "{log}"
exit 0
""",
    )
    _write_exec(
        bin_dir / "rpm",
        f"""printf 'rpm %s\\n' "$*" >> "{log}"
exit 0
""",
    )
    return bin_dir, log


def _run_main(
    tmp_path: Path,
    *,
    daemon_path: Path,
    os_release: Path,
    bin_dir: Path,
    fail_restart: bool = False,
    extra_env: dict[str, str] | None = None,
    args: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "LC_ALL": "C",
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "LWA_DOCKER_DAEMON_JSON_PATH": str(daemon_path),
        "LWA_OS_RELEASE_PATH": str(os_release),
        "LWA_SKIP_HELLO_WORLD": "1",
    }
    if extra_env and "LWA_DOCKER_REGISTRY_MIRRORS" in extra_env:
        env["LWA_DOCKER_REGISTRY_MIRRORS"] = extra_env["LWA_DOCKER_REGISTRY_MIRRORS"]
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
    )


def _run_with_stubs(
    source: str, stubs: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-s"],
        input=source + "\n" + stubs,
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
    )


def test_already_good_unchanged_makes_no_writes_or_commands(tmp_path: Path) -> None:
    bin_dir, log = _stub_bin(tmp_path)
    os_release = _write_os_release(tmp_path)
    daemon = tmp_path / "etc" / "daemon.json"
    daemon.parent.mkdir()
    original = json.dumps(
        {
            "registry-mirrors": ["https://custom.example", DEFAULT_MIRROR],
            "log-driver": "json-file",
        },
        ensure_ascii=False,
        indent=2,
    )
    daemon.write_text(original, encoding="utf-8")
    before_stat = daemon.stat()

    result = _run_main(
        tmp_path,
        daemon_path=daemon,
        os_release=os_release,
        bin_dir=bin_dir,
        extra_env={"LWA_DOCKER_REGISTRY_MIRRORS": DEFAULT_MIRROR},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "镜像配置无差异" in result.stdout
    assert "无需重装" in result.stdout
    assert "镜像选择" in result.stdout
    assert daemon.read_text(encoding="utf-8") == original
    assert daemon.stat().st_mtime_ns == before_stat.st_mtime_ns
    assert not (daemon.parent / "daemon.json.bak-lwa").exists()
    commands = log.read_text(encoding="utf-8") if log.exists() else ""
    for forbidden in ("systemctl", "apt-get", "dpkg", "dnf", "curl", "sudo"):
        assert forbidden not in commands, commands


def test_already_good_mirror_change_writes_backup_restarts_once_and_is_idempotent(
    tmp_path: Path,
) -> None:
    bin_dir, log = _stub_bin(tmp_path)
    os_release = _write_os_release(tmp_path)
    daemon = tmp_path / "etc" / "daemon.json"
    daemon.parent.mkdir()
    original_obj = {
        "registry-mirrors": ["https://old.example"],
        "log-driver": "json-file",
    }
    original = json.dumps(original_obj, ensure_ascii=False, indent=2)
    daemon.write_text(original, encoding="utf-8")

    result = _run_main(
        tmp_path,
        daemon_path=daemon,
        os_release=os_release,
        bin_dir=bin_dir,
        extra_env={"LWA_DOCKER_REGISTRY_MIRRORS": DEFAULT_MIRROR},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "已写入 daemon.json" in result.stdout
    assert "已重启 docker" in result.stdout
    data = json.loads(daemon.read_text(encoding="utf-8"))
    assert data["log-driver"] == "json-file"
    assert data["registry-mirrors"] == ["https://old.example", DEFAULT_MIRROR]
    backup = daemon.parent / "daemon.json.bak-lwa"
    assert backup.read_text(encoding="utf-8") == original
    commands = log.read_text(encoding="utf-8")
    assert commands.splitlines().count("systemctl restart docker") == 1
    for forbidden in ("apt-get", "dpkg", "dnf", "curl"):
        assert forbidden not in commands, commands

    after_first = daemon.stat().st_mtime_ns
    log.write_text("", encoding="utf-8")
    second = _run_main(
        tmp_path,
        daemon_path=daemon,
        os_release=os_release,
        bin_dir=bin_dir,
        extra_env={"LWA_DOCKER_REGISTRY_MIRRORS": DEFAULT_MIRROR},
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert "镜像配置无差异" in second.stdout
    assert daemon.stat().st_mtime_ns == after_first
    assert json.loads(daemon.read_text(encoding="utf-8")) == data
    assert log.read_text(encoding="utf-8") == ""


def test_already_good_missing_daemon_json_creates_and_restarts(tmp_path: Path) -> None:
    bin_dir, log = _stub_bin(tmp_path)
    os_release = _write_os_release(tmp_path)
    daemon = tmp_path / "new" / "etc" / "daemon.json"

    result = _run_main(
        tmp_path,
        daemon_path=daemon,
        os_release=os_release,
        bin_dir=bin_dir,
        extra_env={"LWA_DOCKER_REGISTRY_MIRRORS": DEFAULT_MIRROR},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(daemon.read_text(encoding="utf-8"))["registry-mirrors"] == [DEFAULT_MIRROR]
    assert not (daemon.parent / "daemon.json.bak-lwa").exists()
    commands = log.read_text(encoding="utf-8")
    assert commands.splitlines().count("systemctl restart docker") == 1


def test_invalid_daemon_json_refused_without_overwrite_or_restart(tmp_path: Path) -> None:
    bin_dir, log = _stub_bin(tmp_path)
    os_release = _write_os_release(tmp_path)
    daemon = tmp_path / "etc" / "daemon.json"
    daemon.parent.mkdir()
    original = "{ not json"
    daemon.write_text(original, encoding="utf-8")

    result = _run_main(
        tmp_path,
        daemon_path=daemon,
        os_release=os_release,
        bin_dir=bin_dir,
        extra_env={"LWA_DOCKER_REGISTRY_MIRRORS": DEFAULT_MIRROR},
    )

    assert result.returncode != 0
    assert "拒绝覆盖" in result.stderr
    assert daemon.read_text(encoding="utf-8") == original
    assert not (daemon.parent / "daemon.json.bak-lwa").exists()
    commands = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "systemctl" not in commands, commands


def test_restart_failure_restores_previous_daemon_json(tmp_path: Path) -> None:
    bin_dir, log = _stub_bin(tmp_path, fail_restart=True)
    os_release = _write_os_release(tmp_path)
    daemon = tmp_path / "etc" / "daemon.json"
    daemon.parent.mkdir()
    original = json.dumps({"registry-mirrors": ["https://old.example"]}, indent=2)
    daemon.write_text(original, encoding="utf-8")

    result = _run_main(
        tmp_path,
        daemon_path=daemon,
        os_release=os_release,
        bin_dir=bin_dir,
        fail_restart=True,
        extra_env={"LWA_DOCKER_REGISTRY_MIRRORS": DEFAULT_MIRROR},
    )

    assert result.returncode != 0
    assert "已恢复变更前 daemon.json" in result.stderr
    assert daemon.read_text(encoding="utf-8") == original
    assert (daemon.parent / "daemon.json.bak-lwa").read_text(encoding="utf-8") == original
    assert "restart docker" in log.read_text(encoding="utf-8")


def test_already_good_default_does_not_inject_mirror_or_restart(tmp_path: Path) -> None:
    bin_dir, log = _stub_bin(tmp_path)
    os_release = _write_os_release(tmp_path)
    daemon = tmp_path / "etc" / "daemon.json"

    result = _run_main(tmp_path, daemon_path=daemon, os_release=os_release, bin_dir=bin_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not daemon.exists()
    assert "无需重装" in result.stdout
    commands = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "restart docker" not in commands


def test_registry_mirror_requires_https_host(tmp_path: Path) -> None:
    bin_dir, _log = _stub_bin(tmp_path)
    os_release = _write_os_release(tmp_path)
    daemon = tmp_path / "etc" / "daemon.json"
    result = _run_main(
        tmp_path,
        daemon_path=daemon,
        os_release=os_release,
        bin_dir=bin_dir,
        extra_env={"LWA_DOCKER_REGISTRY_MIRRORS": "http://insecure.example"},
    )
    assert result.returncode != 0
    assert "仅允许 https://" in result.stderr
    assert not daemon.exists()


def test_docker_gpg_fingerprint_is_mandatory(tmp_path: Path) -> None:
    source = SCRIPT.read_text(encoding="utf-8").removesuffix('\nmain "$@"\n')
    stubs = r'''
gpg() {
  if [[ "${1:-}" == "--show-keys" ]]; then
    printf 'fpr:::::::::0123456789ABCDEF0123456789ABCDEF01234567:\n'
    exit 0
  fi
  exit 0
}
verify_docker_gpg_key /tmp/fake-key
'''
    result = _run_with_stubs(source, stubs, {**os.environ, "LC_ALL": "C"})
    assert result.returncode != 0
    assert "指纹不匹配" in result.stderr


def test_fresh_install_orchestration_writes_config_and_restarts_once(tmp_path: Path) -> None:
    bin_dir, log = _stub_bin(tmp_path)
    os_release = _write_os_release(tmp_path)
    daemon = tmp_path / "etc" / "daemon.json"

    source = SCRIPT.read_text(encoding="utf-8")
    assert source.endswith('\nmain "$@"\n')
    source = source.removesuffix('\nmain "$@"\n')
    overrides = r'''
already_good() { return 1; }
check_apt_pkg() { :; }
uninstall_conflicts_apt() { :; }
setup_apt_repo() { :; }
install_packages() { :; }
start_docker() { printf 'start_docker\n' >> "$LWA_TEST_COMMAND_LOG"; }
add_user_to_docker_group() { :; }
verify_install() { :; }
main
'''
    env = {
        **os.environ,
        "LC_ALL": "C",
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "LWA_DOCKER_DAEMON_JSON_PATH": str(daemon),
        "LWA_OS_RELEASE_PATH": str(os_release),
        "LWA_DOCKER_REGISTRY_MIRRORS": DEFAULT_MIRROR,
        "LWA_TEST_COMMAND_LOG": str(log),
    }
    result = _run_with_stubs(source, overrides, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(daemon.read_text(encoding="utf-8"))["registry-mirrors"] == [DEFAULT_MIRROR]
    commands = log.read_text(encoding="utf-8")
    assert "start_docker" in commands
    assert "systemctl restart docker" in commands
    assert commands.splitlines().count("systemctl restart docker") == 1

    # 再次运行（已达标且配置无差异）：安装/重启均不再发生。
    log.write_text("", encoding="utf-8")
    second = _run_main(tmp_path, daemon_path=daemon, os_release=os_release, bin_dir=bin_dir)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "start_docker" not in log.read_text(encoding="utf-8")


def test_already_good_empty_server_version_is_not_healthy(tmp_path: Path) -> None:
    source = SCRIPT.read_text(encoding="utf-8").removesuffix('\nmain "$@"\n')
    stubs = r'''
docker() {
  case "$*" in
    "version --format {{.Server.Version}}") exit 0 ;;
    "version --format {{.Client.Version}}") echo "29.1.0" ;;
    "compose version --short") echo "2.40.2" ;;
    *) exit 0 ;;
  esac
}
already_good
'''
    result = _run_with_stubs(source, stubs, {**os.environ, "LC_ALL": "C"})
    assert result.returncode != 0


def test_daemon_json_write_preserves_private_mode_and_validates_first(tmp_path: Path) -> None:
    bin_dir, _log = _stub_bin(tmp_path)
    os_release = _write_os_release(tmp_path)
    daemon = tmp_path / "etc" / "daemon.json"
    daemon.parent.mkdir()
    daemon.write_text('{"log-driver":"json-file"}', encoding="utf-8")
    daemon.chmod(0o600)
    source = SCRIPT.read_text(encoding="utf-8").removesuffix('\nmain "$@"\n')
    overrides = f'write_daemon_mirrors "{DEFAULT_MIRROR}"'
    env = {
        **os.environ,
        "LC_ALL": "C",
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "LWA_DOCKER_DAEMON_JSON_PATH": str(daemon),
        "LWA_OS_RELEASE_PATH": str(os_release),
        "LWA_DOCKER_REGISTRY_MIRRORS": DEFAULT_MIRROR,
    }
    result = _run_with_stubs(source, overrides, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert stat.S_IMODE(daemon.stat().st_mode) == 0o600
    backup = daemon.parent / "daemon.json.bak-lwa"
    assert backup.exists() and stat.S_IMODE(backup.stat().st_mode) == 0o600


def test_curl_downloads_enforce_https_protocol_and_redirect_policy() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    curl_lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if stripped.startswith("curl ") or stripped.startswith("run_sudo curl "):
            curl_lines.append(stripped)
        elif "trusted_curl " in stripped and not stripped.startswith("curl "):
            # 包装器调用必须在函数内已固定协议限制。
            assert "--proto '=https'" in text and "--proto-redir '=https'" in text
    assert any(line.startswith("curl ") for line in curl_lines)
    assert curl_lines
    for line in curl_lines:
        assert "--proto '=https'" in line, line
        assert "--proto-redir '=https'" in line, line

    # 非 https 的自定义仓库地址必须在任何下载前拒绝。
    source = text.removesuffix('\nmain "$@"\n')
    stubs = r'''
dpkg() { [[ "${1:-}" == "--print-architecture" ]] && echo amd64; }
run_sudo() { printf 'RUN %s\n' "$*" >> "$LWA_TEST_COMMAND_LOG"; }
apt_get() { printf 'APT %s\n' "$*" >> "$LWA_TEST_COMMAND_LOG"; }
setup_apt_repo ubuntu noble
'''
    cmd_log = Path(os.environ.get("TMPDIR", "/tmp")) / f"lwa-curl-test-{os.getpid()}.log"
    try:
        result = _run_with_stubs(
            source,
            stubs,
            {
                **os.environ,
                "LC_ALL": "C",
                "LWA_DOCKER_APT_MIRROR": "http://insecure.example/docker-ce",
                "LWA_TEST_COMMAND_LOG": str(cmd_log),
            },
        )
        assert result.returncode != 0
        assert "仅允许 https://" in result.stderr
        commands = cmd_log.read_text(encoding="utf-8") if cmd_log.exists() else ""
        assert "RUN" not in commands
        assert "APT" not in commands
    finally:
        cmd_log.unlink(missing_ok=True)


def test_conflict_package_impact_and_recovery_are_reported() -> None:
    source = SCRIPT.read_text(encoding="utf-8").removesuffix('\nmain "$@"\n')
    stubs = r'''
dpkg() {
  [[ "${1:-}" == "--get-selections" ]] || return 0
  printf 'docker.io\tinstall\npodman-docker\tinstall\n'
}
apt_get() { printf 'APT %s\n' "$*"; }
uninstall_conflicts_apt ubuntu
'''
    result = _run_with_stubs(source, stubs, {**os.environ, "LC_ALL": "C"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "docker.io" in result.stdout and "podman-docker" in result.stdout
    assert "影响" in result.stdout
    assert "恢复方式" in result.stdout
    assert "apt-get install -y docker.io podman-docker" in result.stdout
    assert "APT remove -y docker.io podman-docker" in result.stdout