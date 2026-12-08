"""r6 验收 6 项缺陷回归测试（BUG-1061～1066）。"""

from __future__ import annotations

import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from local_webpage_access.build_diagnostics import (
    classify_build_failure,
    format_probe_failure,
)
from local_webpage_access.compose import generate_compose
from local_webpage_access.config import BuildProxy, Config, default_config
from local_webpage_access.docker_runtime import _error_summary_with_hint
from local_webpage_access.dockerfile_templates import generate_dockerfile
from local_webpage_access.models import (
    ContainerConfig,
    EntryConfig,
    InstanceManifest,
    Kind,
    Runtime,
    ServingMode,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.static_gateway import StaticGateway


def _node_manifest(instance_id: str = "demo-node") -> InstanceManifest:
    return InstanceManifest(
        id=instance_id,
        name=instance_id,
        version="0.1.0",
        kind=Kind.NODE,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        status=Status.PENDING,
        entry=EntryConfig(install="npm ci", build="npm run build", start="node server.js"),
        container=ContainerConfig(
            projectName=f"lwa-{instance_id}",
            composePath=f"apps/{instance_id}/docker/compose.yaml",
            dockerfilePath=f"apps/{instance_id}/docker/Dockerfile",
            internalPort=3000,
        ),
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ---- BUG-1061：nodeEnginesIgnore 覆盖 yarn 1 build 阶段 ----------------------


def test_bug1061_yarn1_command_helper_and_berry_exclusion() -> None:
    from local_webpage_access.hosting import _is_yarn1_command

    assert _is_yarn1_command("corepack yarn@1.22.22 workspace excalidraw-app run build") is True
    assert _is_yarn1_command("yarn run build") is True
    assert _is_yarn1_command("corepack yarn@4.1.0 run build") is False
    assert _is_yarn1_command("npm run build") is False
    assert _is_yarn1_command(None) is False


def test_bug1061_frontend_build_injects_yarn_ignore_engines_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """nodeEnginesIgnore=true + yarn 1 时，install 与 build 均收到 YARN_IGNORE_ENGINES=1。"""
    import local_webpage_access.hosting as hosting

    ws = Workspace(tmp_path)
    iid = "excalidraw"
    src = ws.app_current(iid)
    src.mkdir(parents=True)
    (src / "package.json").write_text(
        '{"name":"app","engines":{"node":"18.0.0 - 22.x.x"},"packageManager":"yarn@1.22.22"}',
        encoding="utf-8",
    )
    (src / "dist").mkdir()
    (src / "dist" / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")

    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="0.1.0",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        status=Status.PENDING,
        entry=EntryConfig(
            install="yarn install",
            build="yarn workspace excalidraw-app run build",
            outputDir="dist",
        ),
    )
    cfg = default_config().model_copy(update={"nodeEnginesIgnore": True})

    captured_envs: list[tuple[str, dict[str, str]]] = []

    class _StopAfterBuild(Exception):
        pass

    def _fake_run(cmd, *, cwd, log_path, env=None, timeout=None):
        captured_envs.append((cmd, dict(env or {})))
        if len(captured_envs) == 2:
            raise _StopAfterBuild()

    monkeypatch.setattr(hosting, "run_command", _fake_run)
    monkeypatch.setattr(
        "local_webpage_access.node_toolchain.host_node_version", lambda path=None: (24, 1, 0)
    )
    monkeypatch.setattr(hosting, "_frontend_needs_pm_shims", lambda *a, **kw: False)
    monkeypatch.setattr(hosting, "_record_stage", lambda *a, **kw: None)

    from unittest.mock import MagicMock

    reg = MagicMock()
    reg.get_instance.return_value = None
    reg.add_build.return_value = 1

    ws.app_manifest_path(iid).parent.mkdir(parents=True, exist_ok=True)
    ws.app_manifest_path(iid).write_text(manifest.model_dump_json(), encoding="utf-8")

    with pytest.raises(_StopAfterBuild):
        hosting.build_and_host_frontend(ws, cfg, reg, iid)
    assert len(captured_envs) == 2
    for cmd, env in captured_envs:
        assert env.get("YARN_IGNORE_ENGINES") == "1", f"{cmd} 缺少 YARN_IGNORE_ENGINES=1"


# ---- BUG-1062：buildProxy 注入 NODE_USE_ENV_PROXY=1 -------------------------


def test_bug1062_build_proxy_env_includes_node_use_env_proxy() -> None:
    proxy = BuildProxy(enabled=True, url="http://127.0.0.1:10808")
    assert proxy.proxy_env().get("NODE_USE_ENV_PROXY") == "1"
    assert proxy.container_proxy_env().get("NODE_USE_ENV_PROXY") == "1"

    disabled = BuildProxy(enabled=False, url="http://127.0.0.1:10808")
    assert disabled.proxy_env() == {}
    assert disabled.container_proxy_env() == {}


def test_bug1062_dockerfile_and_compose_pass_node_use_env_proxy_without_env_leak(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path)
    manifest = _node_manifest()
    src = ws.app_current(manifest.id)
    src.mkdir(parents=True)
    (src / "package.json").write_text('{"name":"demo"}', encoding="utf-8")

    cfg_proxy = default_config().model_copy(
        update={"buildProxy": BuildProxy(enabled=True, url="http://127.0.0.1:10808")}
    )
    df_path = generate_dockerfile(manifest, ws, config=cfg_proxy)
    df_text = df_path.read_text(encoding="utf-8")
    assert "ARG NODE_USE_ENV_PROXY" in df_text
    assert "ENV NODE_USE_ENV_PROXY" not in df_text

    compose_path = generate_compose(manifest, ws, host_port=28080, config=cfg_proxy)
    compose_text = compose_path.read_text(encoding="utf-8")
    assert 'NODE_USE_ENV_PROXY: "1"' in compose_text

    cfg_no_proxy = default_config()
    df_no_proxy = generate_dockerfile(manifest, ws, config=cfg_no_proxy).read_text(encoding="utf-8")
    assert df_no_proxy == df_text
    compose_no_proxy = generate_compose(
        manifest, ws, host_port=28080, config=cfg_no_proxy
    ).read_text(encoding="utf-8")
    assert "NODE_USE_ENV_PROXY" not in compose_no_proxy


# ---- BUG-1063：builtin 静态网关 SPA history 回退 ----------------------------


def test_bug1063_builtin_static_server_spa_fallback_real_http(tmp_path: Path) -> None:
    root = tmp_path / "site"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<html>SPA_INDEX</html>", encoding="utf-8")
    (root / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "local_webpage_access.builtin_static_server",
            str(port),
            "--directory",
            str(root),
            "--bind",
            "127.0.0.1",
            "--spa-fallback",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/index.html", timeout=1) as r:
                    if r.status == 200:
                        break
            except OSError:
                time.sleep(0.05)

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/assets/app.js", timeout=2) as r:
            assert r.status == 200
            assert "console.log('ok');" in r.read().decode("utf-8")

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/rooms/abc/123", timeout=2) as r:
            assert r.status == 200
            assert "SPA_INDEX" in r.read().decode("utf-8")
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_bug1063_start_builtin_passes_spa_fallback_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(tmp_path)
    gw = StaticGateway(ws, default_config())
    root = tmp_path / "pub"
    root.mkdir()
    captured: list[list[str]] = []

    class _DummyProc:
        pid = 99999

    def _fake_popen(cmd, **kwargs):
        captured.append(list(cmd))
        return _DummyProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    gw._start_builtin("spa1", 28101, root, spa_fallback=True)
    assert "local_webpage_access.builtin_static_server" in captured[-1]
    assert "--spa-fallback" in captured[-1]

    gw._start_builtin("plain1", 28102, root)
    assert "http.server" in captured[-1]
    assert "--spa-fallback" not in captured[-1]


# ---- BUG-1064：网络/BuildKit RPC 归因 + 无归因也清 BuildKit 回显与半行 -------


@pytest.mark.parametrize(
    ("blob", "expected_kind"),
    [
        (
            "#10 12.3 npm error code ECONNRESET\n#10 12.3 npm error network request failed\n"
            "#10 ERROR: process \"/bin/sh -c npm ci\" did not complete successfully: exit code: 1\n",
            "node_network",
        ),
        (
            "#8 [3/11] RUN apk add git\n"
            "failed to receive status: rpc error: code = Unavailable desc = error reading from server: EOF\n",
            "buildkit",
        ),
        (
            "#9 5.2 ➤ YN0001: │ Error: TLS connect error: Connection reset by peer\n"
            "#9 ERROR: process \"/bin/sh -c yarn install\" did not complete successfully: exit code: 1\n",
            "node_network",
        ),
        (
            "#9 3.1   syscall: 'connect',\n"
            "#9 ERROR: process \"/bin/sh -c corepack yarn\" did not complete successfully: exit code: 1\n",
            "node_network",
        ),
        (
            "ERROR: failed to solve: network mode \"host\" requires the network.host "
            "entitlement; use --allow network.host\n",
            "buildkit_network",
        ),
    ],
)
def test_bug1064_classify_network_and_buildkit_rpc(blob: str, expected_kind: str) -> None:
    hint = classify_build_failure(blob)
    assert hint is not None
    assert hint.kind == expected_kind


def test_bug1064_unclassified_buildkit_output_still_strips_echo_and_half_line() -> None:
    noise = "\n".join(f"#1 [internal] line {i} " + ("x" * 60) for i in range(40))
    blob = (
        f"Image lwa-demo-app Building\n{noise}\n"
        "#9 [4/5] RUN custom-tool build\n"
        "#9 1.20 custom error: missing config key\n"
        "#9 ERROR: process \"/bin/sh -c custom-tool build\" did not complete successfully: exit code: 1\n"
        "------\n"
        "Dockerfile:12\n"
        "--------------------\n"
        "  12 | >>> RUN custom-tool build\n"
        "--------------------\n"
        "failed to solve: process \"/bin/sh -c custom-tool build\" did not complete successfully: exit code: 1\n"
    )
    summary = _error_summary_with_hint(blob, limit=500)
    assert "custom error: missing config key" in summary
    assert "Dockerfile:12" not in summary
    assert not summary.startswith("x")


# ---- BUG-1065：format_probe_failure 按行截取并保留异常主因行 -----------------


def test_bug1065_format_probe_failure_keeps_error_line_and_no_half_first_line() -> None:
    frames = "\n".join(
        f"lwa-eval-a09  |     at Module.load{i} (node:internal/modules/cjs/loader:{1000 + i}:12)"
        for i in range(18)
    )
    logs = (
        "lwa-eval-a09  | node:internal/modules/cjs/loader:1247\n"
        "lwa-eval-a09  | Error: Cannot find module './config.json'\n"
        f"{frames}\n"
    )
    out = format_probe_failure(
        "基础存活探针超时",
        container_state="restarting",
        restart_count=8,
        logs=logs,
    )
    tail_section = out.split("容器日志尾部：\n", 1)[1]
    first_line = tail_section.splitlines()[0]
    assert first_line.startswith("lwa-eval-a09  |"), f"首行被截成半行：{first_line!r}"
    assert "Error: Cannot find module './config.json'" in tail_section


# ---- BUG-1066：git clone 超时可配置（配置 + 环境变量） ----------------------


def test_bug1066_git_clone_timeout_config_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_webpage_access import git_source

    assert Config().gitCloneTimeout == 180
    assert Config(gitCloneTimeout=600).gitCloneTimeout == 600

    monkeypatch.delenv("LWA_GIT_CLONE_TIMEOUT", raising=False)
    assert git_source.resolve_clone_timeout() == 180
    assert git_source.resolve_clone_timeout(420) == 420

    monkeypatch.setenv("LWA_GIT_CLONE_TIMEOUT", "900")
    assert git_source.resolve_clone_timeout(420) == 900

    monkeypatch.setenv("LWA_GIT_CLONE_TIMEOUT", "not-a-number")
    assert git_source.resolve_clone_timeout(300) == 300


# ---- BUG-1065（复验）：异常前存在超长上下文行时仍保留 Error 主因行 -------------


@pytest.mark.parametrize("prev_len", [765, 900, 2000])
def test_bug1065_long_line_before_error_still_keeps_error_line(prev_len: int) -> None:
    frames = "\n".join(
        f"    at Module.load{i} (node:internal/modules/cjs/loader:{1000 + i}:12)" for i in range(15)
    )
    logs = f"{'x' * prev_len}\nError: Cannot find module './config.json'\n{frames}\n"
    out = format_probe_failure("基础存活探针超时", container_state="restarting", logs=logs)
    tail_section = out.split("容器日志尾部：\n", 1)[1]
    assert "Error: Cannot find module './config.json'" in tail_section
    assert len(tail_section) <= 800
    # 紧随其后的堆栈行应被纳入，且只含整行
    assert "at Module.load0 " in tail_section
    for line in tail_section.splitlines():
        assert line.startswith(("x", "Error:", "    at Module.load"))


# ---- BUG-1067：Linux 回环代理 → build.network: host ---------------------------


def test_bug1067_build_proxy_network_validation_and_container_url() -> None:
    assert BuildProxy().network == ""
    assert BuildProxy(network="bridge").network == ""
    assert BuildProxy(network=" HOST ").network == "host"
    with pytest.raises(ValueError):
        BuildProxy(network="none")

    bridged = BuildProxy(enabled=True, url="http://127.0.0.1:10808")
    assert bridged.container_url() == "http://host.docker.internal:10808"
    host = BuildProxy(enabled=True, url="http://127.0.0.1:10808", network="host")
    assert host.container_url() == "http://127.0.0.1:10808"
    assert host.container_proxy_env()["HTTP_PROXY"] == "http://127.0.0.1:10808"
    # 代理未启用时 network 不生效
    assert not BuildProxy(network="host").uses_host_network()


def test_bug1067_compose_build_network_host_only_when_configured(tmp_path: Path) -> None:
    ws = Workspace(tmp_path)
    manifest = _node_manifest()
    src = ws.app_current(manifest.id)
    src.mkdir(parents=True)
    (src / "package.json").write_text('{"name":"demo"}', encoding="utf-8")

    def render(proxy: BuildProxy) -> str:
        cfg = default_config().model_copy(update={"buildProxy": proxy})
        return generate_compose(manifest, ws, host_port=28080, config=cfg).read_text(
            encoding="utf-8"
        )

    default_text = render(BuildProxy(enabled=True, url="http://127.0.0.1:10808"))
    assert "network: host" not in default_text
    assert "host.docker.internal:host-gateway" in default_text

    host_text = render(BuildProxy(enabled=True, url="http://127.0.0.1:10808", network="host"))
    assert "      network: host\n" in host_text
    assert "host-gateway" not in host_text
    assert "host.docker.internal" not in host_text
    assert 'HTTP_PROXY: "http://127.0.0.1:10808"' in host_text

    assert "network: host" not in render(BuildProxy(network="host"))


def test_bug1067_write_build_proxy_persists_network(tmp_path: Path) -> None:
    from local_webpage_access.build_proxy import write_build_proxy
    from local_webpage_access.config import load_config

    ws = Workspace(tmp_path)
    ws.root.mkdir(parents=True, exist_ok=True)
    write_build_proxy(
        ws.config_path,
        BuildProxy(enabled=True, url="http://127.0.0.1:10808", network="host"),
    )
    saved = load_config(ws).buildProxy
    assert (saved.enabled, saved.url, saved.network) == (True, "http://127.0.0.1:10808", "host")


# ---- BUG-1068：存量实例升级不因 ARG NODE_USE_ENV_PROXY 触发 full_rebuild ---------


def test_bug1068_node_proxy_arg_does_not_change_build_fingerprint(tmp_path: Path) -> None:
    from local_webpage_access.lifecycle import (
        _compute_build_config_fingerprint,
        _fingerprint_change_action,
    )

    ws = Workspace(tmp_path)
    manifest = _node_manifest()
    src = ws.app_current(manifest.id)
    src.mkdir(parents=True)
    (src / "package.json").write_text('{"name":"demo"}', encoding="utf-8")
    new_df = generate_dockerfile(manifest, ws, config=default_config())
    new_text = new_df.read_text(encoding="utf-8")
    assert "ARG NODE_USE_ENV_PROXY" in new_text

    # V0.10.3 生成的 Dockerfile 没有这行声明
    old_df = tmp_path / "old" / "Dockerfile"
    old_df.parent.mkdir()
    old_df.write_text(
        "".join(
            line for line in new_text.splitlines(keepends=True)
            if line.strip() != "ARG NODE_USE_ENV_PROXY"
        ),
        encoding="utf-8",
    )
    assert old_df.read_bytes() != new_df.read_bytes()
    old_fp = _compute_build_config_fingerprint(old_df)
    new_fp = _compute_build_config_fingerprint(new_df)
    assert old_fp == new_fp
    stored = {"buildConfigHash": old_fp, "runtimeConfigHash": "r"}
    assert _fingerprint_change_action(stored, dict(stored, buildConfigHash=new_fp)) == ("none", [])

    # 真实构建内容变化仍触发重建
    changed = tmp_path / "old" / "Dockerfile.changed"
    changed.write_text(new_text + "RUN echo changed\n", encoding="utf-8")
    assert _compute_build_config_fingerprint(changed) != new_fp
