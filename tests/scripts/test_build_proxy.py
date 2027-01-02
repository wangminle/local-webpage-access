"""工作区构建代理：配置、管理页、Compose 构建参数与构建子进程环境。"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from local_webpage_access import build_proxy
from local_webpage_access.build_proxy import (
    merge_into,
    subprocess_env,
    write_build_proxy,
)
from local_webpage_access.compose import generate_compose
from local_webpage_access.config import BuildProxy, Config, example_config_text, load_config
from local_webpage_access.docker_runtime import ComposeResult, DockerRuntime
from local_webpage_access.dockerfile_templates import generate_dockerfile
from local_webpage_access.errors import ConfigError
from local_webpage_access.manager_api import create_app, ensure_token
from local_webpage_access.models import (
    ContainerConfig,
    EntryConfig,
    InstanceManifest,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
)
from local_webpage_access.paths import Workspace

# ---- merged imports ----
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from local_webpage_access.build_diagnostics import classify_build_failure
from local_webpage_access.build_diagnostics import format_probe_failure
from local_webpage_access.config import default_config
from local_webpage_access.docker_runtime import _error_summary_with_hint
from local_webpage_access.models import Status
from local_webpage_access.static_gateway import StaticGateway
import stat
import threading
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner
from local_webpage_access import host_build as host_build_module
from local_webpage_access.cli import app
from local_webpage_access.errors import BuildError
from local_webpage_access.host_build import configured_host_build
from local_webpage_access.host_build import run_host_build
from local_webpage_access.instance_settings import update_instance_settings
from local_webpage_access.lifecycle import rebuild_instance
from local_webpage_access.models import DesiredState
from local_webpage_access.models import StaticConfig
from local_webpage_access.registry import Registry
import json
from local_webpage_access.scanner import Scanner
from local_webpage_access.errors import DestructiveBuildHooksError
from tests.scripts._helpers import make_container_manifest


def _proxy_config(url: str = "http://user:secret@127.0.0.1:10812") -> Config:
    return Config(buildProxy=BuildProxy(enabled=True, url=url))


def _node_manifest() -> InstanceManifest:
    return InstanceManifest(
        id="api",
        name="api",
        version="1",
        kind=Kind.NODE,
        stack=["express"],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName="lwa-api",
            internalPort=3000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        entry=EntryConfig(install="npm ci", start="npm run start"),
    )


def test_disabled_proxy_is_a_no_op() -> None:
    config = Config()
    assert config.buildProxy.proxy_env() == {}
    assert config.buildProxy.container_proxy_env() == {}
    assert subprocess_env(config) is None
    assert merge_into({"HTTP_PROXY": "http://ambient"}, config) == {
        "HTTP_PROXY": "http://ambient"
    }


def test_enabled_proxy_requires_a_url() -> None:
    with pytest.raises(ValueError, match="必须填写代理地址"):
        BuildProxy(enabled=True, url="")
    with pytest.raises(ValueError, match="http://"):
        BuildProxy(enabled=True, url="127.0.0.1:10812")


def test_rejects_illegal_or_out_of_range_ports() -> None:
    """BUG-972：非法端口必须在保存前被拒绝，而不是构建期在 redacted_url 炸开。"""
    with pytest.raises(ValueError, match="端口非法"):
        BuildProxy(enabled=True, url="http://127.0.0.1:bad")
    with pytest.raises(ValueError, match="1-65535"):
        BuildProxy(enabled=True, url="http://127.0.0.1:99999")
    with pytest.raises(ValueError, match="1-65535"):
        BuildProxy(enabled=True, url="http://127.0.0.1:0")
    assert BuildProxy(enabled=True, url="http://127.0.0.1:10812").redacted_url()


def test_proxy_env_sets_build_variables_and_bypasses_loopback() -> None:
    env = _proxy_config().buildProxy.proxy_env()
    assert env["HTTP_PROXY"] == "http://user:secret@127.0.0.1:10812"
    assert env["http_proxy"] == env["HTTP_PROXY"]
    assert env["HTTPS_PROXY"] == env["HTTP_PROXY"]
    assert "127.0.0.1" in env["NO_PROXY"]
    assert "localhost" in env["no_proxy"]
    assert _proxy_config().buildProxy.redacted_url() == "http://127.0.0.1:10812"


def test_container_env_rewrites_loopback_but_host_env_keeps_it() -> None:
    """BUG-968：构建容器里的 127.0.0.1 指向容器自身，容器视角改指宿主网关。"""
    proxy = _proxy_config().buildProxy
    assert proxy.uses_loopback_host() is True
    assert proxy.proxy_env()["HTTP_PROXY"] == "http://user:secret@127.0.0.1:10812"
    container_env = proxy.container_proxy_env()
    assert (
        container_env["HTTP_PROXY"]
        == "http://user:secret@host.docker.internal:10812"
    )
    assert container_env["HTTPS_PROXY"] == container_env["HTTP_PROXY"]
    assert "127.0.0.1" in container_env["NO_PROXY"]

    lan = _proxy_config("http://192.168.1.10:8080").buildProxy
    assert lan.uses_loopback_host() is False
    assert lan.container_proxy_env()["HTTP_PROXY"] == "http://192.168.1.10:8080"


def test_merge_into_lets_later_instance_env_override_the_workspace_proxy() -> None:
    config = _proxy_config("http://127.0.0.1:10808")
    merged = merge_into({"PATH": "/usr/bin", "HTTP_PROXY": "http://ambient"}, config)
    assert merged["PATH"] == "/usr/bin"
    assert merged["HTTP_PROXY"] == "http://127.0.0.1:10808"
    merged.update({"HTTP_PROXY": "http://instance"})
    assert merged["HTTP_PROXY"] == "http://instance"


def test_subprocess_env_copies_the_parent_and_adds_the_proxy() -> None:
    env = subprocess_env(_proxy_config("http://127.0.0.1:10812"))
    assert env is not None
    assert env["PATH"] == os.environ["PATH"]
    assert env["HTTP_PROXY"] == "http://127.0.0.1:10812"


def test_dockerfile_never_declares_proxy_args(workspace: Workspace) -> None:
    """BUG-969：显式 ARG 会把代理地址与凭据留在 docker history。

    代理只经 compose build.args 以 Docker 内置代理构建参数传入，Dockerfile
    不得出现代理 ARG/ENV，也不得出现地址本身。
    """
    dockerfile = generate_dockerfile(
        _node_manifest(), workspace, config=_proxy_config()
    ).read_text(encoding="utf-8")
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy"):
        assert f"ARG {key}" not in dockerfile
        assert f"ENV {key}" not in dockerfile
    assert "10812" not in dockerfile
    assert "secret" not in dockerfile


def test_generate_dockerfile_and_compose_keep_proxy_out_of_the_running_container(
    workspace: Workspace,
) -> None:
    config = _proxy_config("http://127.0.0.1:10812")
    dockerfile = generate_dockerfile(_node_manifest(), workspace, config=config).read_text(
        encoding="utf-8"
    )
    assert "ARG HTTP_PROXY" not in dockerfile
    assert "ENV HTTP_PROXY" not in dockerfile
    assert "10812" not in dockerfile

    compose = generate_compose(
        _node_manifest(), workspace, host_port=39000, config=config
    ).read_text(encoding="utf-8")
    build_section, runtime_section = compose.split("container_name:", 1)
    assert "HTTP_PROXY:" in build_section
    # BUG-968：回环地址在构建参数里改写为宿主网关名，并注入 host-gateway 映射
    assert "host.docker.internal" in build_section
    assert "10812" in build_section
    assert "://user:secret@127.0.0.1" not in build_section
    assert "host.docker.internal:host-gateway" in build_section
    assert "HTTP_PROXY" not in runtime_section
    assert "10812" not in runtime_section


def test_compose_build_args_keep_lan_proxy_without_extra_hosts(
    workspace: Workspace,
) -> None:
    """非回环代理不改写地址，也不需要 host-gateway 映射（BUG-968）。"""
    compose = generate_compose(
        _node_manifest(),
        workspace,
        host_port=39000,
        config=_proxy_config("http://192.168.1.10:8080"),
    ).read_text(encoding="utf-8")
    assert "http://192.168.1.10:8080" in compose
    assert "host.docker.internal" not in compose


def test_generate_without_proxy_omits_build_args(workspace: Workspace) -> None:
    dockerfile = generate_dockerfile(_node_manifest(), workspace).read_text(encoding="utf-8")
    compose = generate_compose(_node_manifest(), workspace, host_port=39000).read_text(
        encoding="utf-8"
    )
    assert "ARG HTTP_PROXY" not in dockerfile
    assert "HTTP_PROXY" not in compose
    assert "host.docker.internal" not in compose


def test_write_build_proxy_replaces_only_its_block(workspace: Workspace) -> None:
    path = workspace.config_path
    path.write_text(
        "managerPort: 17800\n"
        "# 保留这行注释\n"
        "buildProxy:\n"
        "  enabled: false\n"
        "  url: \"\"\n"
        "buildMirrors:\n"
        "  enabled: true\n",
        encoding="utf-8",
    )
    write_build_proxy(path, BuildProxy(enabled=True, url=r"http://127.0.0.1:10812"))
    text = path.read_text(encoding="utf-8")
    assert "managerPort: 17800" in text
    assert "# 保留这行注释" in text
    assert "buildMirrors:" in text
    loaded = load_config(workspace)
    assert loaded.buildProxy.enabled is True
    assert loaded.buildProxy.url == "http://127.0.0.1:10812"
    assert loaded.managerPort == 17800


def test_write_build_proxy_replaces_across_blank_lines(workspace: Workspace) -> None:
    """BUG-970：节点内空行不能截断替换范围，旧 url 不得残留。"""
    path = workspace.config_path
    original = (
        "managerPort: 17800\n"
        "buildProxy:\n"
        "  enabled: false\n"
        "\n"
        "  url: \"\"\n"
        "buildMirrors:\n"
        "  enabled: true\n"
    )
    path.write_text(original, encoding="utf-8")
    write_build_proxy(path, BuildProxy(enabled=True, url=r"http://127.0.0.1:10812"))
    text = path.read_text(encoding="utf-8")
    assert text.count("url:") == 1
    assert "buildMirrors:" in text
    loaded = load_config(workspace)
    assert loaded.buildProxy.enabled is True
    assert loaded.buildProxy.url == "http://127.0.0.1:10812"


def test_write_build_proxy_rejects_duplicate_sections_without_touching_disk(
    workspace: Workspace,
) -> None:
    """BUG-970：残留重复 buildProxy 段时拒绝写入，磁盘保持原样。"""
    path = workspace.config_path
    original = (
        "buildProxy:\n"
        "  enabled: false\n"
        "  url: \"\"\n"
        "buildProxy:\n"
        "  enabled: false\n"
        "  url: \"http://stale:1\"\n"
    )
    path.write_text(original, encoding="utf-8")
    with pytest.raises(ConfigError, match="重复的 buildProxy 段"):
        write_build_proxy(path, BuildProxy(enabled=True, url=r"http://127.0.0.1:10812"))
    assert path.read_text(encoding="utf-8") == original


def test_docker_build_passes_proxy_env_only_when_enabled(workspace: Workspace, monkeypatch) -> None:
    calls: list[dict] = []

    def fake_execute(args, *, cwd, log_path=None, timeout=60, env=None):
        calls.append({"args": list(args), "env": env})
        return ComposeResult(args=list(args), returncode=0, stdout="", stderr="")

    monkeypatch.setattr("local_webpage_access.docker_runtime._execute", fake_execute)
    DockerRuntime(workspace).build("api")
    assert calls[-1]["env"] is None

    write_build_proxy(
        workspace.config_path,
        BuildProxy(enabled=True, url="http://127.0.0.1:10808"),
    )
    DockerRuntime(workspace).build("api")
    assert calls[-1]["env"]["HTTP_PROXY"] == "http://127.0.0.1:10808"
    assert "build" in calls[-1]["args"]


def test_manager_dialog_api_persists_and_rejects_a_bad_url(
    workspace: Workspace, registry
) -> None:
    workspace.config_path.write_text(example_config_text(), encoding="utf-8")
    config = load_config(workspace)
    token = ensure_token(workspace)
    app = create_app(workspace, config, registry, token=token)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        current = client.get("/api/build-proxy", headers=headers)
        assert current.status_code == 200
        assert current.json() == {"enabled": False, "url": "", "network": ""}

        rejected = client.put(
            "/api/build-proxy",
            headers=headers,
            json={"enabled": True, "url": "ftp://127.0.0.1:10812"},
        )
        assert rejected.status_code == 400

        # BUG-972：非法端口同样在保存前 400，且配置文件不被改动
        before = workspace.config_path.read_text(encoding="utf-8")
        bad_port = client.put(
            "/api/build-proxy",
            headers=headers,
            json={"enabled": True, "url": "http://127.0.0.1:bad"},
        )
        assert bad_port.status_code == 400
        assert workspace.config_path.read_text(encoding="utf-8") == before

        saved = client.put(
            "/api/build-proxy",
            headers=headers,
            json={"enabled": True, "url": " http://127.0.0.1:10812 "},
        )
        assert saved.status_code == 200
        assert saved.json()["enabled"] is True
        assert saved.json()["url"] == "http://127.0.0.1:10812"

    reloaded = load_config(workspace)
    assert reloaded.buildProxy.proxy_env()["HTTP_PROXY"] == "http://127.0.0.1:10812"
    assert app.state.config.buildProxy.enabled is True


@pytest.mark.parametrize(
    ("proxies", "expected"),
    [
        ({"http": "127.0.0.1:7890", "https": "http://other:8080"}, "http://127.0.0.1:7890"),
        ({"http": "socks5://localhost:1080", "https": "http://localhost:7891"}, "http://localhost:7891"),
        ({"http": "http://localhost:bad"}, ""),
        ({"all": "socks5://localhost:1080"}, ""),
        ({}, ""),
    ],
)
def test_detect_system_build_proxy_without_saving(
    workspace: Workspace, registry, monkeypatch, proxies: dict, expected: str
) -> None:
    import urllib.request

    monkeypatch.setattr(urllib.request, "getproxies", lambda: proxies)
    workspace.config_path.write_text(example_config_text(), encoding="utf-8")
    before = workspace.config_path.read_text(encoding="utf-8")
    token = ensure_token(workspace)
    app = create_app(workspace, load_config(workspace), registry, token=token)
    with TestClient(app) as client:
        response = client.get(
            "/api/build-proxy/detect", headers={"Authorization": f"Bearer {token}"}
        )
    assert response.status_code == 200
    assert response.json() == {"url": expected}
    assert workspace.config_path.read_text(encoding="utf-8") == before


def test_manager_build_proxy_rejects_string_bool(workspace: Workspace, registry) -> None:
    """字符串 "false" 不得被 bool(...) 当成 True：严格解析，非 bool 直接 400。"""
    workspace.config_path.write_text(example_config_text(), encoding="utf-8")
    config = load_config(workspace)
    token = ensure_token(workspace)
    app = create_app(workspace, config, registry, token=token)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        resp = client.put(
            "/api/build-proxy",
            headers=headers,
            json={"enabled": "false", "url": "http://127.0.0.1:10812"},
        )
        assert resp.status_code == 400
        current = client.get("/api/build-proxy", headers=headers)
        assert current.json() == {"enabled": False, "url": "", "network": ""}


def test_manager_build_proxy_get_reflects_cli_disk_changes(
    workspace: Workspace, registry
) -> None:
    """CLI 直接改 config.json 后内存配置已过期；GET 须读磁盘最新值。"""
    workspace.config_path.write_text(example_config_text(), encoding="utf-8")
    config = load_config(workspace)
    token = ensure_token(workspace)
    app = create_app(workspace, config, registry, token=token)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        assert client.get("/api/build-proxy", headers=headers).json() == {
            "enabled": False,
            "url": "",
            "network": "",
        }
        # 模拟 CLI 直接写 config.json（未经过 API，内存 app.state 保持旧值）。
        write_build_proxy(
            workspace.config_path,
            BuildProxy(enabled=True, url="http://127.0.0.1:10812"),
        )
        assert app.state.config.buildProxy.enabled is False
        current = client.get("/api/build-proxy", headers=headers)
        assert current.json() == {
            "enabled": True,
            "url": "http://127.0.0.1:10812",
            "network": "",
        }


@pytest.mark.parametrize("initial, explicit", [("", "host"), ("host", ""), ("host", None)])
def test_legacy_build_proxy_save_preserves_concurrent_network_change(
    workspace: Workspace, registry, monkeypatch, initial: str, explicit: str | None
) -> None:
    """BUG-1069：旧请求省略 network，并发设置或清除后应保留磁盘最新值。"""
    workspace.config_path.write_text(example_config_text(), encoding="utf-8")
    write_build_proxy(workspace.config_path, BuildProxy(network=initial))
    token = ensure_token(workspace)
    app = create_app(workspace, load_config(workspace), registry, token=token)
    headers = {"Authorization": f"Bearer {token}"}
    legacy_url = "http://127.0.0.1:10812"
    explicit_url = "http://127.0.0.1:10813"
    legacy_ready = Event()
    resume_legacy = Event()

    def pause_before_save(path, proxy, **kwargs):
        if proxy.url == legacy_url:
            legacy_ready.set()
            assert resume_legacy.wait(10)
        return write_build_proxy(path, proxy, **kwargs)

    monkeypatch.setattr(build_proxy, "write_build_proxy", pause_before_save)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as executor:
        legacy = executor.submit(
            client.put,
            "/api/build-proxy",
            headers=headers,
            json={"enabled": True, "url": legacy_url},
        )
        try:
            assert legacy_ready.wait(10)
            response = client.put(
                "/api/build-proxy",
                headers=headers,
                json={"enabled": True, "url": explicit_url, "network": explicit},
            )
            assert response.status_code == 200
            assert response.json()["network"] == (explicit or "")
        finally:
            resume_legacy.set()
        legacy_response = legacy.result(timeout=10)

    assert legacy_response.status_code == 200
    assert legacy_response.json()["network"] == (explicit or "")
    saved = load_config(workspace).buildProxy
    assert (saved.enabled, saved.url, saved.network) == (True, legacy_url, explicit or "")


def test_proxy_save_does_not_recreate_the_running_container(
    workspace: Workspace, registry, config: Config
) -> None:
    """BUG-976：仅保存/修改构建代理，下一次 start/restart/recover 不得重建容器。

    复现审查探针的路径：部署后记录指纹 → 保存代理 → _deployed_action 决策
    必须仍为 none（运行指纹已排除 Compose build 段）。
    """
    from local_webpage_access.compose import generate_env
    from local_webpage_access.lifecycle import (
        _compute_deployment_fingerprints,
        _deployed_action,
    )

    manifest = _node_manifest()
    workspace.ensure_app_dirs(manifest.id)
    manifest.container.hostPort = 39000
    manifest.container.composePath = str(workspace.app_compose_path(manifest.id))
    manifest.container.dockerfilePath = str(workspace.app_dockerfile_path(manifest.id))
    generate_dockerfile(manifest, workspace, config=config)
    generate_compose(manifest, workspace, host_port=39000, config=config)
    generate_env(manifest, workspace, host_port=39000)
    manifest.deploymentFingerprints = _compute_deployment_fingerprints(workspace, manifest)
    manifest.save(workspace.app_manifest_path(manifest.id))
    registry.upsert_from_manifest(manifest)

    assert _deployed_action(workspace, config, registry, manifest.id, manifest) == ("none", [])

    write_build_proxy(
        workspace.config_path,
        BuildProxy(enabled=True, url="http://10.0.0.1:1080"),
    )
    # _deployed_action 会先按最新代理重渲染 compose（build.args 变化），
    # 但运行决策不得因此重建容器
    assert _deployed_action(workspace, config, registry, manifest.id, manifest) == ("none", [])
    compose = workspace.app_compose_path(manifest.id).read_text(encoding="utf-8")
    assert "10.0.0.1:1080" in compose


def test_rejects_socks_proxy_urls() -> None:
    """默认 Python 构建没有 PySocks，pip 遇到 socks5 会在装依赖前失败。"""
    for url in ("socks5://127.0.0.1:10808", "socks5h://127.0.0.1:10808"):
        with pytest.raises(ValueError, match="http://"):
            BuildProxy(enabled=True, url=url)


def test_instance_uppercase_proxy_replaces_lowercase_workspace_value(
    workspace: Workspace,
) -> None:
    """pip 优先读小写 http_proxy。实例只改大写时，小写不能继续留工作区地址。"""
    manifest = _node_manifest()
    manifest.buildEnv = {
        "HTTP_PROXY": "http://10.1.2.3:9",
        "HTTPS_PROXY": "http://10.1.2.3:9",
    }
    compose = generate_compose(
        manifest,
        workspace,
        host_port=39000,
        config=_proxy_config("http://127.0.0.1:10812"),
    ).read_text(encoding="utf-8")
    assert 'HTTP_PROXY: "http://10.1.2.3:9"' in compose
    assert 'http_proxy: "http://10.1.2.3:9"' in compose
    assert 'HTTPS_PROXY: "http://10.1.2.3:9"' in compose
    assert 'https_proxy: "http://10.1.2.3:9"' in compose
    assert "10812" not in compose


def test_frontend_build_reloads_proxy_and_aligns_case(
    workspace: Workspace, registry, config: Config, monkeypatch
) -> None:
    """daemon 持有启动时的 Config。保存代理后的下一次前端构建必须读盘。"""
    from local_webpage_access.hosting import build_and_host_frontend, stop_instance
    from local_webpage_access.importer import build_manifest_from_detection
    from local_webpage_access.models import EntryConfig
    from local_webpage_access.scanner import DetectionResult

    workspace.ensure_app_dirs("spa")
    current = workspace.app_current("spa")
    (current / "package.json").write_text(
        '{"scripts":{"build":"vite build"}}', encoding="utf-8"
    )
    detection = DetectionResult(
        kind=Kind.NODE,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        form="frontend-static",
        confidence="high",
        stack=["react"],
        entry=EntryConfig(install="npm ci", build="npm run build"),
    )
    manifest = build_manifest_from_detection(
        instance_id="spa",
        display_name="Spa",
        detection=detection,
        workspace=workspace,
    )
    manifest.buildEnv = {"HTTP_PROXY": "http://10.1.2.3:9", "HTTPS_PROXY": "http://10.1.2.3:9"}
    manifest.save(workspace.app_manifest_path("spa"))
    registry.upsert_from_manifest(manifest)

    stale = config.model_copy(update={"buildProxy": BuildProxy()})
    write_build_proxy(
        workspace.config_path,
        BuildProxy(enabled=True, url="http://127.0.0.1:10812"),
    )
    seen: list[dict[str, str]] = []

    def fake_run(cmd, *, cwd, log_path, env=None, **kw):
        seen.append(env or {})
        if "build" in cmd:
            dist = Path(cwd) / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("<html>built</html>", encoding="utf-8")
        from subprocess import CompletedProcess

        return CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)
    try:
        build_and_host_frontend(workspace, stale, registry, "spa")
    finally:
        stop_instance(workspace, config, registry, "spa")

    assert seen
    for env in seen:
        assert env["HTTP_PROXY"] == "http://10.1.2.3:9"
        assert env["http_proxy"] == "http://10.1.2.3:9"
        assert env["HTTPS_PROXY"] == "http://10.1.2.3:9"
        assert env["https_proxy"] == "http://10.1.2.3:9"
        assert "10812" not in env["http_proxy"]


def test_container_render_reloads_proxy_saved_after_startup(
    workspace: Workspace, registry, config: Config
) -> None:
    """保存代理后，daemon 内存里的旧 Config 不能继续生成 Compose 构建参数。"""
    from local_webpage_access.hosting import _ContainerDeploy, _render_container_artifacts

    manifest = _node_manifest()
    manifest.save(workspace.app_manifest_path(manifest.id))
    registry.upsert_from_manifest(manifest)
    workspace.ensure_app_dirs(manifest.id)
    stale = config.model_copy(update={"buildProxy": BuildProxy()})
    write_build_proxy(
        workspace.config_path,
        BuildProxy(enabled=True, url="http://127.0.0.1:10812"),
    )
    ctx = _ContainerDeploy(
        workspace=workspace,
        config=stale,
        registry=registry,
        instance_id=manifest.id,
        manifest=manifest,
        runtime=None,  # type: ignore[arg-type]
        build_id=1,
        op_started_at="2026-10-23T00:00:00",
        operation_kind="deploy",
        txn=False,
    )
    _render_container_artifacts(ctx)
    compose = workspace.app_compose_path(manifest.id).read_text(encoding="utf-8")
    assert "host.docker.internal:10812" in compose
    assert ctx.config.buildProxy.enabled is True


# ---- merged from test_bug1061_1066_r6_fixes.py ----

def _node_manifest__bug1061_1066_r6_fixes(instance_id: str = "demo-node") -> InstanceManifest:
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
    manifest = _node_manifest__bug1061_1066_r6_fixes()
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
    # H3：统一受限读取内置服务，不再回退标准库 http.server
    assert "local_webpage_access.builtin_static_server" in captured[-1]
    assert "http.server" not in captured[-1]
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
    manifest = _node_manifest__bug1061_1066_r6_fixes()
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
    manifest = _node_manifest__bug1061_1066_r6_fixes()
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


# ---- merged from test_bug999_1000_build_proxy_save.py ----

def _config_file(tmp_path: Path, mode: int = 0o600) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(example_config_text(), encoding="utf-8")
    path.chmod(mode)
    return path


def _save(path: Path, url: str) -> None:
    build_proxy.write_build_proxy(path, BuildProxy(enabled=True, url=url))


def test_existing_0600_config_keeps_mode_under_umask_022(tmp_path: Path) -> None:
    path = _config_file(tmp_path)
    old_mask = os.umask(0o022)
    try:
        _save(path, "http://user:secret@proxy.invalid:8080")
    finally:
        os.umask(old_mask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp-*"))


def test_new_config_defaults_to_0600(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    old_mask = os.umask(0o022)
    try:
        _save(path, "http://user:secret@proxy.invalid:8080")
    finally:
        os.umask(old_mask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp-*"))


@pytest.mark.parametrize("original, expected", [(0o644, 0o600), (0o640, 0o600), (0o400, 0o400)])
def test_existing_config_is_restricted_before_credentials_are_written(
    tmp_path: Path, monkeypatch, original: int, expected: int
) -> None:
    path = _config_file(tmp_path, original)
    real_replace = os.replace
    observed = []

    def replace(source, destination):
        # 替换前检查已经写入凭据的临时文件，排除「写完再 chmod」窗口。
        observed.append(stat.S_IMODE(Path(source).stat().st_mode))
        real_replace(source, destination)

    monkeypatch.setattr(build_proxy.os, "replace", replace)
    old_mask = os.umask(0o022)
    try:
        _save(path, "http://user:secret@proxy.invalid:8080")
    finally:
        os.umask(old_mask)
    assert observed == [expected]
    assert stat.S_IMODE(path.stat().st_mode) == expected


def test_concurrent_saves_are_serialized(tmp_path: Path) -> None:
    """两线程真实并发保存（不打补丁）：全部成功、无 FileNotFoundError、
    最终 YAML 可解析且为其中一方的完整值，其余键保留。"""
    path = _config_file(tmp_path)
    errors: list[BaseException] = []

    def worker(port: int) -> None:
        for round_ in range(10):
            try:
                _save(path, f"http://proxy-{port}.invalid:{port}/r{round_}")
            except BaseException as exc:  # noqa: BLE001 — 收集后统一断言
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(port,)) for port in (8080, 8081)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    expected = {
        f"http://proxy-{port}.invalid:{port}/r{round_}"
        for port in (8080, 8081)
        for round_ in range(10)
    }
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["buildProxy"]["enabled"] is True
    assert raw["buildProxy"]["url"] in expected
    assert not list(tmp_path.glob("*.tmp-*"))


def test_duplicate_block_rejected_without_disk_damage(tmp_path: Path) -> None:
    """校验失败（残留第二个 buildProxy 段）抛 ConfigError，磁盘保持原样、
    不留临时文件。"""
    path = _config_file(tmp_path)
    original = path.read_text(encoding="utf-8")
    path.write_text(
        original + '\nbuildProxy:\n  enabled: false\n  url: ""\n', encoding="utf-8"
    )
    before = path.read_text(encoding="utf-8")

    with pytest.raises(ConfigError, match="重复的 buildProxy 段"):
        _save(path, "http://proxy.invalid:8080")

    assert path.read_text(encoding="utf-8") == before
    assert not list(tmp_path.glob("*.tmp-*"))


# ---- merged from test_dev170_host_build.py ----

def _container_manifest(**overrides) -> InstanceManifest:
    kwargs: dict = dict(
        id="demo",
        name="demo",
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName="demo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    kwargs.update(overrides)
    return InstanceManifest(**kwargs)


def _seed(workspace: Workspace, registry: Registry, manifest: InstanceManifest) -> None:
    workspace.ensure_app_dirs(manifest.id)
    current = workspace.app_current(manifest.id)
    current.mkdir(parents=True, exist_ok=True)
    (current / "manage.py").write_text("app=None\n", encoding="utf-8")
    manifest.appPath = str(current)
    manifest.save(workspace.app_manifest_path(manifest.id))
    registry.upsert_from_manifest(manifest)


def _cli_env(monkeypatch, workspace, config) -> None:
    def open_env():
        reg = Registry(workspace.db_path)
        reg.open()
        return workspace, config, reg

    monkeypatch.setattr("local_webpage_access.cli.configure.open_workspace_registry", open_env)


# ---- manifest 字段 ----------------------------------------------------------


@pytest.mark.parametrize("value", ["npm run build\necho pwned", "npm run build\r", "x\0y"])
def test_host_build_rejects_newline_and_nul(value: str) -> None:
    with pytest.raises(ValidationError):
        _container_manifest(hostBuild=value)
    with pytest.raises(ValidationError):
        _container_manifest(preSync=value)


def test_host_build_and_pre_sync_are_mutually_exclusive() -> None:
    with pytest.raises(ValidationError, match="只能配置一个"):
        _container_manifest(hostBuild="npm run build", preSync="npm run build")


def test_host_build_only_for_container_runtime() -> None:
    with pytest.raises(ValidationError, match="docker-compose"):
        InstanceManifest(
            id="web",
            name="web",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            static=StaticConfig(hostPort=21001),
            hostBuild="npm run build",
        )


def test_blank_host_build_normalizes_to_none() -> None:
    assert _container_manifest(hostBuild="   ").hostBuild is None
    assert configured_host_build(_container_manifest(hostBuild="  npm run build  ")) == (
        "npm run build"
    )


# ---- configure CLI ----------------------------------------------------------


def test_configure_cli_sets_and_clears_host_build(
    workspace, registry, config, monkeypatch
) -> None:
    _seed(workspace, registry, _container_manifest())
    _cli_env(monkeypatch, workspace, config)
    runner = CliRunner()

    result = runner.invoke(
        app, ["configure", "demo", "--host-build", "cd frontend && npm run build"]
    )
    assert result.exit_code == 0, result.output
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.hostBuild == "cd frontend && npm run build"
    assert saved.preSync is None
    assert "hostBuild" in result.output

    result = runner.invoke(app, ["configure", "demo", "--pre-sync", "make frontend"])
    assert result.exit_code == 0, result.output
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.hostBuild is None
    assert saved.preSync == "make frontend"

    result = runner.invoke(app, ["configure", "demo", "--clear-host-build"])
    assert result.exit_code == 0, result.output
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.hostBuild is None and saved.preSync is None

    result = runner.invoke(
        app, ["configure", "demo", "--host-build", "a", "--pre-sync", "b"]
    )
    assert result.exit_code != 0
    assert "互斥" in result.output


def test_configure_cli_rejects_host_build_on_static(
    workspace, registry, config, monkeypatch
) -> None:
    static = InstanceManifest(
        id="web",
        name="web",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        static=StaticConfig(hostPort=21001),
        status=Status.STOPPED,
    )
    workspace.ensure_app_dirs("web")
    static.save(workspace.app_manifest_path("web"))
    registry.upsert_from_manifest(static)
    _cli_env(monkeypatch, workspace, config)

    result = CliRunner().invoke(app, ["configure", "web", "--host-build", "npm run build"])
    assert result.exit_code != 0
    assert "docker-compose" in result.output


def test_update_instance_settings_accepts_host_build(workspace, registry) -> None:
    _seed(workspace, registry, _container_manifest())
    updated = update_instance_settings(
        workspace, registry, "demo", {"hostBuild": "npm run build"}
    )
    assert updated.hostBuild == "npm run build"
    cleared = update_instance_settings(
        workspace, registry, "demo", {"hostBuild": None, "preSync": None}
    )
    assert cleared.hostBuild is None and cleared.preSync is None


# ---- 执行器 -----------------------------------------------------------------


def test_run_host_build_uses_current_root_env_and_proxy(
    workspace, registry, config, monkeypatch
) -> None:
    proxy_config = config.model_copy(
        update={"buildProxy": BuildProxy(enabled=True, url="http://127.0.0.1:7890")}
    )
    monkeypatch.setattr(
        host_build_module,
        "config_with_latest_build_proxy",
        lambda _workspace, cfg: cfg,
    )
    manifest = _container_manifest(
        hostBuild=(
            'printf "%s\\n" "$VITE_BASE" "$BASE_URL" "$PUBLIC_URL" '
            '"$HTTP_PROXY" "$npm_config_cache" > env.txt'
        ),
        buildBaseFromAlias=True,
    )
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "funasr"
    _seed(workspace, registry, manifest)

    result = run_host_build(workspace, proxy_config, registry, manifest)

    assert result is not None
    assert result.cwd == workspace.app_current("demo")
    current = workspace.app_current("demo")
    assert (current / "env.txt").is_file()
    lines = (current / "env.txt").read_text(encoding="utf-8").splitlines()
    assert lines[:3] == ["/funasr/", "/funasr/", "/funasr/"]
    assert lines[3] == "http://127.0.0.1:7890"
    assert "pkg-cache" in lines[4]
    assert (workspace.app_logs("demo") / "build.log").is_file()

    events = [e for e in registry.list_events("demo") if e.get("event_type") == "host_build"]
    assert events
    assert any("宿主预构建完成" in e.get("message", "") for e in events)


def test_run_host_build_noop_when_not_configured(workspace, registry, config) -> None:
    manifest = _container_manifest()
    assert run_host_build(workspace, config, registry, manifest) is None


def test_run_host_build_failure_raises_with_log(
    workspace, registry, config
) -> None:
    manifest = _container_manifest(hostBuild="exit 9")
    _seed(workspace, registry, manifest)

    with pytest.raises(BuildError, match="exit 9"):
        run_host_build(workspace, config, registry, manifest)
    events = [e for e in registry.list_events("demo") if e.get("event_type") == "host_build_failed"]
    assert events


def test_run_host_build_timeout(
    workspace, registry, config, monkeypatch
) -> None:
    manifest = _container_manifest(hostBuild="sleep 2")
    _seed(workspace, registry, manifest)
    monkeypatch.setattr(host_build_module, "host_build_timeout", lambda *a, **k: 1)

    with pytest.raises(BuildError, match="命令超时"):
        run_host_build(workspace, config, registry, manifest)


def test_run_host_build_requires_current_dir(workspace, registry, config) -> None:
    manifest = _container_manifest(id="missing", hostBuild="echo ok")
    workspace.ensure_app_dirs("missing")
    # app_current 目录被移除后，执行器必须明确拒绝而不是在别处跑命令。
    current = workspace.app_current("missing")
    if current.exists():
        current.rmdir()
    with pytest.raises(BuildError, match="缺少源码目录"):
        run_host_build(workspace, config, registry, manifest)


# ---- rebuild 集成 -----------------------------------------------------------


def test_rebuild_with_host_build_runs_before_host_container(
    workspace, registry, config, monkeypatch
) -> None:
    seen: dict = {}

    def fake_host_container(ws, cfg, reg, iid, **kw):
        current = ws.app_current(iid)
        seen["artifact"] = (current / "frontend-built.txt").read_text(encoding="utf-8")
        manifest = InstanceManifest.load(ws.app_manifest_path(iid))
        manifest.status = Status.RUNNING
        manifest.save(ws.app_manifest_path(iid))
        return manifest

    monkeypatch.setattr("local_webpage_access.hosting.host_container", fake_host_container)
    manifest = _container_manifest(
        status=Status.RUNNING,
        hostBuild="echo fresh-frontend > frontend-built.txt",
    )
    _seed(workspace, registry, manifest)

    rebuilt = rebuild_instance(
        workspace, config, registry, "demo", host_build=True
    )

    assert rebuilt.status == Status.RUNNING
    assert seen["artifact"].strip() == "fresh-frontend"
    assert (workspace.app_current("demo") / "frontend-built.txt").is_file()


def test_rebuild_failure_keeps_old_service_running(
    workspace, registry, config, monkeypatch
) -> None:
    calls: list[str] = []

    def fake_host_container(ws, cfg, reg, iid, **kw):
        calls.append(iid)
        raise AssertionError("宿主预构建失败时不应进入 host_container")

    monkeypatch.setattr("local_webpage_access.hosting.host_container", fake_host_container)
    manifest = _container_manifest(
        status=Status.RUNNING,
        hostBuild="echo broken && exit 3",
    )
    _seed(workspace, registry, manifest)
    registry.update_status("demo", Status.RUNNING.value)

    with pytest.raises(BuildError):
        rebuild_instance(workspace, config, registry, "demo", host_build=True)

    assert calls == []
    row = registry.get_instance("demo")
    assert row is not None and row["status"] == Status.RUNNING.value
    reloaded = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert reloaded.status == Status.RUNNING


def test_rebuild_without_flag_does_not_run_host_build(
    workspace, registry, config, monkeypatch
) -> None:
    calls: list[str] = []

    def fake_host_container(ws, cfg, reg, iid, **kw):
        calls.append(iid)
        manifest = InstanceManifest.load(ws.app_manifest_path(iid))
        manifest.status = Status.RUNNING
        manifest.save(ws.app_manifest_path(iid))
        return manifest

    monkeypatch.setattr("local_webpage_access.hosting.host_container", fake_host_container)
    manifest = _container_manifest(
        status=Status.RUNNING,
        hostBuild="touch should-not-exist.txt",
    )
    _seed(workspace, registry, manifest)

    rebuild_instance(workspace, config, registry, "demo")

    assert calls == ["demo"]
    assert not (workspace.app_current("demo") / "should-not-exist.txt").exists()


def test_rebuild_cli_only_enables_host_build_with_sync(
    workspace, config, monkeypatch
) -> None:
    seen: list[bool] = []

    def fake_rebuild(ws, cfg, reg, iid, **kwargs):
        seen.append(bool(kwargs.get("host_build")))
        return None

    monkeypatch.setattr("local_webpage_access.lifecycle.rebuild_instance", fake_rebuild)
    monkeypatch.setattr(
        "local_webpage_access.cli.lifecycle._sync_source_before_rebuild",
        lambda *a, **k: None,
    )

    def open_env():
        reg = Registry(workspace.db_path)
        reg.open()
        return workspace, config, reg

    monkeypatch.setattr("local_webpage_access.cli.lifecycle.open_workspace_registry", open_env)
    runner = CliRunner()

    result = runner.invoke(app, ["rebuild", "demo", "--sync"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(app, ["rebuild", "demo"])
    assert result.exit_code == 0, result.output
    assert seen == [True, False]


# ---- merged from test_bug788_monorepo_synthesis.py ----

# 仿 packages/webpage 的 server 入口：只读 process.env.PORT（无字面回退），
# 端口完全由 compose 注入的环境决定。
_WEBPAGE_SERVER_ENV_ONLY_TS = """\
import { createServer } from "node:http";

const port = Number(process.env.PORT);

const server = createServer((req, res) => {
  res.end("ok");
});

server.listen(port, () => {
  console.log(`listening on ${port}`);
});
"""

# 带字面回退端口的形式：推断可靠（internalPortGuessed 应为 False）。
_WEBPAGE_SERVER_WITH_FALLBACK_TS = """\
import { createServer } from "node:http";

const PORT = Number(process.env.PORT || 3210);

const server = createServer((req, res) => {
  res.end("ok");
});

server.listen(PORT, () => {
  console.log(`listening on ${PORT}`);
});
"""


def _write_pkg(path: Path, data: dict) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "package.json").write_text(json.dumps(data), encoding="utf-8")


def _write_tsconfig(path: Path, out_dir: str = "dist") -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": out_dir}}), encoding="utf-8"
    )


def _write_patent_incident_monorepo(
    root: Path,
    *,
    root_scripts: dict | None = None,
    webpage_start: str = "tsx watch src/server.ts",
    webpage_entry_source: str = _WEBPAGE_SERVER_ENV_ONLY_TS,
    webpage_entry_name: str = "src/server.ts",
    lockfile: str = "package-lock.json",
) -> None:
    """仿 BUG-788 实案的 workspaces monorepo（core + webpage + desktop）。"""
    root_pkg: dict = {
        "name": "patent-disclosure-workflow-v1",
        "private": True,
        "workspaces": ["packages/*"],
    }
    if root_scripts is not None:
        root_pkg["scripts"] = root_scripts
    _write_pkg(root, root_pkg)
    if lockfile:
        (root / lockfile).write_text("{}", encoding="utf-8")
    if root_scripts and "ensure-electron-mirror.mjs" in json.dumps(root_scripts):
        scripts_dir = root / "scripts"
        scripts_dir.mkdir(exist_ok=True)
        (scripts_dir / "ensure-electron-mirror.mjs").write_text(
            "// 依赖宿主机环境的镜像配置脚本，容器内执行必败\n", encoding="utf-8"
        )

    # packages/core：library，有 build 脚本，被 webpage 依赖
    core = root / "packages" / "core"
    _write_pkg(
        core,
        {
            "name": "@patent-disclosure/core",
            "version": "1.0.0",
            "main": "dist/index.js",
            "scripts": {"build": "tsc"},
        },
    )
    _write_tsconfig(core)
    (core / "src").mkdir(parents=True)
    (core / "src" / "index.ts").write_text(
        "export function handleRequest(req: any, res: any): void { res.end('ok'); }\n",
        encoding="utf-8",
    )

    # packages/webpage：node:http 服务，dev 形态 start（tsx watch）
    webpage = root / "packages" / "webpage"
    _write_pkg(
        webpage,
        {
            "name": "@patent-disclosure/webpage",
            "version": "1.0.0",
            "dependencies": {"@patent-disclosure/core": "*"},
            "scripts": {
                "build": "tsc",
                "dev": webpage_start,
                "start": webpage_start,
            },
        },
    )
    _write_tsconfig(webpage)
    (webpage / "src").mkdir(parents=True)
    (webpage / webpage_entry_name).write_text(webpage_entry_source, encoding="utf-8")

    # packages/desktop：electron_desktop，不参与部署
    desktop = root / "packages" / "desktop"
    _write_pkg(
        desktop,
        {
            "name": "@patent-disclosure/desktop",
            "version": "1.0.0",
            "devDependencies": {"electron": "^37.0.0"},
        },
    )


# ---- 问题 1：install 补 --ignore-scripts -------------------------------------


def test_monorepo_install_ignores_scripts_when_root_has_preinstall(tmp_path: Path) -> None:
    """root 有 preinstall（依赖宿主机环境）时 install 应补 --ignore-scripts。"""
    _write_patent_incident_monorepo(
        tmp_path,
        root_scripts={"preinstall": "node scripts/ensure-electron-mirror.mjs"},
    )

    result = Scanner().detect(tmp_path)

    assert result.pending is False
    assert result.kind == Kind.NODE
    assert result.primary_package == "packages/webpage"
    assert result.entry.install == "npm ci --ignore-scripts"
    assert any("--ignore-scripts" in n for n in result.notes)


def test_monorepo_install_unchanged_without_lifecycle_scripts(tmp_path: Path) -> None:
    """root 无 install 生命周期脚本时 install 保持 npm ci，不加参数。"""
    _write_patent_incident_monorepo(tmp_path, root_scripts={"build": "tsc"})

    result = Scanner().detect(tmp_path)

    assert result.entry.install == "npm ci"


def test_monorepo_install_guard_covers_postinstall_and_prepare(tmp_path: Path) -> None:
    """postinstall / prepare 同属 install 生命周期，也要补 --ignore-scripts。"""
    _write_patent_incident_monorepo(
        tmp_path,
        root_scripts={"prepare": "husky install"},
    )

    result = Scanner().detect(tmp_path)

    assert result.entry.install == "npm ci --ignore-scripts"


def test_monorepo_install_guard_covers_pnpm_lockfile(tmp_path: Path) -> None:
    """pnpm 项目（corepack && 链）追加参数只影响末尾安装子命令。"""
    _write_patent_incident_monorepo(
        tmp_path,
        root_scripts={"preinstall": "node scripts/ensure-electron-mirror.mjs"},
        lockfile="pnpm-lock.yaml",
    )

    result = Scanner().detect(tmp_path)

    assert result.entry.install == "corepack enable && pnpm install --frozen-lockfile --ignore-scripts"


def test_monorepo_install_not_double_guarded(tmp_path: Path) -> None:
    """root 脚本自己已带 --ignore-scripts 时不得重复追加。"""
    _write_patent_incident_monorepo(
        tmp_path,
        root_scripts={"preinstall": "node scripts/ensure-electron-mirror.mjs"},
    )
    # 预先在 root scripts 里塞一个含 --ignore-scripts 的 install（防御重复追加）
    pkg_path = tmp_path / "package.json"
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    pkg["scripts"]["install"] = "npm ci --ignore-scripts"
    pkg_path.write_text(json.dumps(pkg), encoding="utf-8")

    result = Scanner().detect(tmp_path)

    assert result.entry.install == "npm ci --ignore-scripts"


def test_flat_node_install_guarded_on_postinstall(tmp_path: Path) -> None:
    """扁平 Node 项目同样适用：root postinstall -> npm ci --ignore-scripts。"""
    _write_pkg(
        tmp_path,
        {
            "name": "flat-node",
            "dependencies": {"express": "^4.18.0"},
            "scripts": {
                "postinstall": "node ./scripts/host-only.mjs",
                "start": "node server.js",
            },
        },
    )
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")

    result = Scanner().detect(tmp_path)

    assert result.pending is False
    assert result.entry.install == "npm ci --ignore-scripts"


# ---- 问题 2：start 排除 watch/dev 类入口 -------------------------------------


def test_monorepo_start_skips_tsx_watch_flag(tmp_path: Path) -> None:
    """``tsx watch src/server.ts`` 不得把 watch 当入口合成 dist/watch。"""
    _write_patent_incident_monorepo(tmp_path, webpage_start="tsx watch src/server.ts")

    result = Scanner().detect(tmp_path)

    assert result.entry.start == "node packages/webpage/dist/server.js"


def test_monorepo_start_prefers_server_entry_over_devish_file(tmp_path: Path) -> None:
    """入口名含 dev（src/dev.ts）时优先回退到 server/index/main 生产入口。"""
    _write_patent_incident_monorepo(tmp_path, webpage_start="tsx src/dev.ts")
    (tmp_path / "packages" / "webpage" / "src" / "dev.ts").write_text(
        "console.log('dev helper');\n", encoding="utf-8"
    )

    result = Scanner().detect(tmp_path)

    assert result.entry.start == "node packages/webpage/dist/server.js"


def test_monorepo_start_prefers_main_when_no_server_entry(tmp_path: Path) -> None:
    """无 server 入口时按 server -> main -> index 顺序选生产入口。"""
    _write_patent_incident_monorepo(
        tmp_path,
        webpage_start="tsx src/hot-reload.ts",
        webpage_entry_name="src/hot-reload.ts",
    )
    (tmp_path / "packages" / "webpage" / "src" / "main.ts").write_text(
        _WEBPAGE_SERVER_ENV_ONLY_TS, encoding="utf-8"
    )

    result = Scanner().detect(tmp_path)

    assert result.entry.start == "node packages/webpage/dist/main.js"


def test_monorepo_start_keeps_devish_entry_when_no_alternative(tmp_path: Path) -> None:
    """入口名含 dev 且无更优入口时沿用原推断（不无故回退 dev 模式）。"""
    _write_patent_incident_monorepo(
        tmp_path,
        webpage_start="tsx src/dev.ts",
        webpage_entry_name="src/dev.ts",
    )

    result = Scanner().detect(tmp_path)

    assert result.entry.start == "node packages/webpage/dist/dev.js"


# ---- 问题 3：internalPort 弱信号标注 -----------------------------------------


def test_monorepo_env_only_port_marked_guessed(tmp_path: Path) -> None:
    """应用只读 process.env.PORT（无字面回退）时 internalPortGuessed=True。"""
    _write_patent_incident_monorepo(
        tmp_path, webpage_entry_source=_WEBPAGE_SERVER_ENV_ONLY_TS
    )

    result = Scanner().detect(tmp_path)

    assert result.internalPort == 3000  # 兜底默认
    assert result.internalPortGuessed is True
    assert any("保留 manifest 既有端口" in n for n in result.notes)


def test_monorepo_port_with_literal_fallback_not_guessed(tmp_path: Path) -> None:
    """``process.env.PORT || 3210`` 有字面回退，推断可靠，不标 guessed。"""
    _write_patent_incident_monorepo(
        tmp_path, webpage_entry_source=_WEBPAGE_SERVER_WITH_FALLBACK_TS
    )

    result = Scanner().detect(tmp_path)

    assert result.internalPort == 3210
    assert result.internalPortGuessed is False


def test_flat_stdlib_env_only_port_marked_guessed(tmp_path: Path) -> None:
    """扁平 node-stdlib-http 项目同样标注 env-only 端口推断。"""
    _write_pkg(
        tmp_path,
        {
            "name": "flat-node-http",
            "dependencies": {},
            "scripts": {},
        },
    )
    (tmp_path / "server.js").write_text(
        "const http = require('node:http');\n"
        "const port = Number(process.env.PORT);\n"
        "http.createServer((q, s) => s.end('ok')).listen(port);\n",
        encoding="utf-8",
    )

    result = Scanner().detect(tmp_path)

    assert result.pending is False
    assert result.internalPort == 3000
    assert result.internalPortGuessed is True


# ---- BUG-793：--ignore-scripts 收窄（原生构建反例） --------------------------


def test_monorepo_install_keeps_scripts_for_native_build_postinstall(tmp_path: Path) -> None:
    """BUG-793 反例：postinstall 做原生构建（node-gyp）时不得补
    --ignore-scripts——忽略脚本会让原生模块未编译即用、装不起来。"""
    _write_patent_incident_monorepo(
        tmp_path,
        root_scripts={"postinstall": "node-gyp rebuild"},
    )

    result = Scanner().detect(tmp_path)

    assert result.entry.install == "npm ci"
    assert not any("--ignore-scripts" in n for n in result.notes)


def test_monorepo_install_keeps_scripts_for_mixed_mirror_and_native(tmp_path: Path) -> None:
    """镜像脚本 + 原生构建并存：单一开关无法两全，保守不补，交给用户手改。"""
    _write_patent_incident_monorepo(
        tmp_path,
        root_scripts={
            "preinstall": "node scripts/ensure-electron-mirror.mjs",
            "postinstall": "node-gyp rebuild",
        },
    )

    result = Scanner().detect(tmp_path)

    assert result.entry.install == "npm ci"


def test_monorepo_install_still_ignores_harmless_lifecycle_scripts(tmp_path: Path) -> None:
    """忽略无害类（husky 等非构建脚本）维持 BUG-788 的补参保护。"""
    _write_patent_incident_monorepo(
        tmp_path,
        root_scripts={"prepare": "husky install"},
    )

    result = Scanner().detect(tmp_path)

    assert result.entry.install == "npm ci --ignore-scripts"


# ---- merged from test_bug951_build_hooks.py ----

_LEGACY_HOOK = (
    "rm -rf /app/static && mkdir -p /app/static && cp -a /app/frontend/dist/. /app/static/"
)


def _seed_python_container(workspace, registry, *, hooks: list[str], iid: str = "bookshelf"):
    workspace.ensure_app_dirs(iid)
    current = workspace.app_current(iid)
    backend = current / "backend"
    backend.mkdir(parents=True, exist_ok=True)
    (backend / "app.py").write_text("app=1\n", encoding="utf-8")
    (backend / "requirements.txt").write_text("flask\n", encoding="utf-8")
    (backend / "static").mkdir(exist_ok=True)
    (backend / "static" / "skills").mkdir(exist_ok=True)
    (backend / "static" / "skills" / "index.json").write_text("[]\n", encoding="utf-8")
    manifest = make_container_manifest(
        iid,
        kind=Kind.PYTHON,
        servingMode=ServingMode.CONTAINER,
        status=Status.STOPPED,
        sourceSubdir="backend",
        buildHooks=hooks,
        container=ContainerConfig(
            projectName=f"lwa-{iid}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    return manifest


def test_legacy_rm_rf_static_hook_is_detected(workspace, registry) -> None:
    from local_webpage_access.dockerfile_templates import destructive_artifact_copy_hooks

    manifest = _seed_python_container(workspace, registry, hooks=[_LEGACY_HOOK])
    hits = destructive_artifact_copy_hooks(manifest, workspace)
    assert hits == [_LEGACY_HOOK]


def test_unrelated_rm_hook_is_not_flagged(workspace, registry) -> None:
    from local_webpage_access.dockerfile_templates import destructive_artifact_copy_hooks

    manifest = _seed_python_container(
        workspace, registry, hooks=["rm -rf /tmp/cache", "python scripts/build_skills_bundle.py"]
    )
    assert destructive_artifact_copy_hooks(manifest, workspace) == []


def test_rm_temp_then_copy_static_is_not_flagged(workspace, registry) -> None:
    """rm 的操作数是临时目录、static 只出现在 cp 时，不得整段误拦。"""
    from local_webpage_access.dockerfile_templates import destructive_artifact_copy_hooks

    manifest = _seed_python_container(
        workspace,
        registry,
        hooks=[
            "rm -rf /tmp/build-cache && cp -a /app/frontend/dist/. /app/static/"
        ],
    )
    assert destructive_artifact_copy_hooks(manifest, workspace) == []


def test_generate_dockerfile_still_renders_legacy_hook(workspace, registry) -> None:
    """不得擅自删除用户钩子：模板仍原样渲染，由重建门禁告警。"""
    from local_webpage_access.dockerfile_templates import generate_dockerfile

    manifest = _seed_python_container(workspace, registry, hooks=[_LEGACY_HOOK])
    docker = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert f"RUN {_LEGACY_HOOK}" in docker
    assert "mkdir -p /app/static && cp -a /app/frontend/dist/. /app/static/" in docker


def test_rebuild_refuses_legacy_hook_without_force(workspace, registry, config) -> None:
    from local_webpage_access.lifecycle import rebuild_instance

    _seed_python_container(workspace, registry, hooks=[_LEGACY_HOOK])
    with pytest.raises(DestructiveBuildHooksError, match="clear-build-hooks") as ei:
        rebuild_instance(workspace, config, registry, "bookshelf")
    assert ei.value.code == "destructive_build_hooks"
    assert "--force" in str(ei.value)


def test_rebuild_force_allows_legacy_hook_and_records_event(
    workspace, registry, config, monkeypatch
) -> None:
    from local_webpage_access import hosting
    from local_webpage_access.lifecycle import rebuild_instance

    manifest = _seed_python_container(workspace, registry, hooks=[_LEGACY_HOOK])
    monkeypatch.setattr(
        hosting, "host_container", lambda *a, **k: manifest
    )
    rebuilt = rebuild_instance(
        workspace, config, registry, "bookshelf", force_hooks=True
    )
    assert rebuilt.id == "bookshelf"
    events = registry.list_events("bookshelf")
    assert any("产物目录" in (e.get("message") or "") for e in events)


def test_doctor_warns_on_legacy_artifact_hook(workspace, registry) -> None:
    from local_webpage_access.doctor import STATUS_WARN, check_build_hooks_artifact_conflict

    _seed_python_container(workspace, registry, hooks=[_LEGACY_HOOK])
    result = check_build_hooks_artifact_conflict(workspace, registry)
    assert result.status == STATUS_WARN
    assert "clear-build-hooks" in (result.suggestion or "")
    assert "bookshelf" in result.message


def test_cli_rebuild_force_forwards_force_hooks(
    workspace, registry, config, monkeypatch
) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    captured: dict[str, object] = {}
    manifest = _seed_python_container(workspace, registry, hooks=[_LEGACY_HOOK])
    monkeypatch.setattr(
        "local_webpage_access.cli.lifecycle.open_workspace_registry",
        lambda: (workspace, config, registry),
    )
    monkeypatch.setattr(registry, "close", lambda: None)

    def _fake_rebuild(
        ws, cfg, reg, iid, *, out=None, ignore_alias_guard=False, force_hooks=False
    ):
        captured["force_hooks"] = force_hooks
        return manifest

    monkeypatch.setattr(
        "local_webpage_access.lifecycle.rebuild_instance", _fake_rebuild
    )
    result = CliRunner().invoke(app, ["rebuild", "bookshelf", "--force"])
    assert result.exit_code == 0, result.output
    assert captured.get("force_hooks") is True


def test_destructive_build_hooks_maps_to_http_409() -> None:
    """管理 API 将 DestructiveBuildHooksError 映射为 409，而不是通用 lifecycle internal。"""
    from local_webpage_access.manager_api import _ERROR_STATUS, _lwa_error_code

    exc = DestructiveBuildHooksError("hook would wipe static", instance_id="bookshelf")
    assert _lwa_error_code(exc) == "destructive_build_hooks"
    assert _ERROR_STATUS["destructive_build_hooks"] == 409
    from local_webpage_access.errors import LifecycleError

    assert _lwa_error_code(LifecycleError("other lifecycle")) == "internal"


@pytest.mark.parametrize("hook", [
    "rm -rf /tmp/build-cache > /app/static/cleanup.log",
    "rm -rf /tmp/build-cache 2>>/app/static/cleanup.log",
    "rm -rf /tmp/build-cache | tee /app/static/cleanup.log",
    "rm -rf /tmp/build-cache &> /app/static/cleanup.log",
    'echo "step; rm -rf /app/static"',
    'rm -rf "/tmp/cache && cp -a /app/static/"',
    "rm -rf /app/static/../cache",
    "rm -rf /tmp/cache > /app/static/log # don't fail",
])
def test_non_destructive_shell_targets_are_not_rm_operands(workspace, registry, hook) -> None:
    from local_webpage_access.dockerfile_templates import destructive_artifact_copy_hooks

    manifest = _seed_python_container(workspace, registry, hooks=[hook])
    assert destructive_artifact_copy_hooks(manifest, workspace) == []


@pytest.mark.parametrize("hook", [
    "rm -rf /tmp/cache > /tmp/log /app/static",
    "rm -rf /app/static | tee /tmp/log",
    "echo ready | rm -rf /app/static",
    'rm -rf ">" /app/static',
    'rm -rf /app/"sta"tic',
    "echo ready;>/tmp/log rm -rf /app/static",
    "rm -rf /app/./static",
    "rm -rf /app/static # don't keep old assets",
    "rm -rf /app/static 2>/tmp/log && cp -a /app/frontend/dist/. /app/static/",
])
def test_actual_static_delete_remains_blocked_with_shell_operators(
    workspace, registry, hook
) -> None:
    from local_webpage_access.dockerfile_templates import destructive_artifact_copy_hooks

    manifest = _seed_python_container(workspace, registry, hooks=[hook])
    assert destructive_artifact_copy_hooks(manifest, workspace) == [hook]
