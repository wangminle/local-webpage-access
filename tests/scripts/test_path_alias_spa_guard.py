"""设路径别名时拦截 IMP-023（入口 HTML 含绝对路径资源）。"""

from __future__ import annotations

import pytest

from local_webpage_access.errors import RecognitionError
from local_webpage_access.models import DesiredState, InstanceManifest, Kind, Runtime, Status
from local_webpage_access.path_alias import (
    reject_alias_if_absolute_spa_assets,
    set_instance_path_alias,
)


def test_reject_alias_if_absolute_spa_assets_raises() -> None:
    html = (
        "<!DOCTYPE html><html><head>"
        '<script src="/assets/index-abc.js"></script>'
        '<link href="/assets/index-abc.css" rel="stylesheet">'
        "</head><body></body></html>"
    )
    with pytest.raises(RecognitionError, match="绝对路径资源") as ei:
        reject_alias_if_absolute_spa_assets(
            html=html, alias="home-bookshelf", instance_id="backend"
        )
    assert "IMP-023" in str(ei.value) or "白屏" in str(ei.value)
    assert "/assets/" in str(ei.value)


def test_reject_alias_if_absolute_spa_assets_allows_relative() -> None:
    html = (
        "<!DOCTYPE html><html><head>"
        '<script src="./assets/index-abc.js"></script>'
        '<link href="assets/index-abc.css" rel="stylesheet">'
        "</head><body></body></html>"
    )
    reject_alias_if_absolute_spa_assets(html=html, alias="ok-site", instance_id="demo")


def test_reject_alias_if_absolute_spa_assets_skips_empty_html() -> None:
    reject_alias_if_absolute_spa_assets(html=None, alias="x", instance_id="y")
    reject_alias_if_absolute_spa_assets(html="", alias="x", instance_id="y")


def test_set_alias_rejects_when_entrypoint_has_absolute_assets(
    workspace, registry, config, monkeypatch
) -> None:
    """shared-static 设别名前探活入口 HTML：含 /assets/… 则失败，不写别名、不 reload。"""
    from local_webpage_access import path_alias
    from local_webpage_access.models import (
        ResourceProfile,
        ServingMode,
        StaticConfig,
    )

    workspace.ensure_app_dirs("spa")
    (workspace.app_current("spa") / "index.html").write_text(
        '<script src="/assets/app.js"></script>'
    )
    manifest = InstanceManifest(
        id="spa",
        name="spa",
        version="1",
        kind=Kind.STATIC,
        stack=[],
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(
            hostPort=21099,
            enabled=True,
        ),
    )
    manifest.save(workspace.app_manifest_path("spa"))
    registry.upsert_from_manifest(manifest)

    calls = {"gen": 0, "reload": 0}

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def is_enabled(self, iid):
            return True

        def generate_alias_config(self, iid, alias, hp, **kwargs):
            calls["gen"] += 1

        def reload_all(self):
            calls["reload"] += 1

        def remove_alias_config(self, iid):
            pass

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)
    monkeypatch.setattr(
        path_alias,
        "_fetch_entrypoint_html_for_alias_guard",
        lambda **kwargs: (
            '<script src="/assets/app.js"></script><link href="/assets/app.css" rel="stylesheet">'
        ),
    )

    with pytest.raises(RecognitionError, match="绝对路径资源"):
        set_instance_path_alias(workspace, config, registry, "spa", "home-bookshelf")

    assert calls["gen"] == 0
    assert calls["reload"] == 0
    reloaded = InstanceManifest.load(workspace.app_manifest_path("spa"))
    assert reloaded.static is not None
    assert reloaded.static.routeHost is None


def test_set_alias_vite_rejection_includes_lwa_build_hint(
    workspace, registry, config, monkeypatch
) -> None:
    """DEV-132：Vite 前端实例的别名拒绝须附加 LWA 侧最短解法。

    stack 检出 vite 的 shared-static 实例，错误文案在 IMP-055 原文之后补充
    buildEnv 字段 / entry.build --base 注入 + lwa rebuild 的修复路径；
    非 Vite 实例错误文案保持不变（上方用例已覆盖——无 buildEnv 字样）。
    """
    from local_webpage_access import path_alias
    from local_webpage_access.models import (
        ResourceProfile,
        ServingMode,
        StaticConfig,
    )

    workspace.ensure_app_dirs("spa-vite")
    (workspace.app_current("spa-vite") / "index.html").write_text(
        '<script src="/assets/app.js"></script>'
    )
    manifest = InstanceManifest(
        id="spa-vite",
        name="spa-vite",
        version="1",
        kind=Kind.NODE,
        stack=["vite"],
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(
            hostPort=21097,
            enabled=True,
        ),
    )
    manifest.save(workspace.app_manifest_path("spa-vite"))
    registry.upsert_from_manifest(manifest)

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def is_enabled(self, iid):
            return True

        def generate_alias_config(self, iid, alias, hp, **kwargs):
            pass

        def reload_all(self):
            pass

        def remove_alias_config(self, iid):
            pass

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)
    monkeypatch.setattr(
        path_alias,
        "_fetch_entrypoint_html_for_alias_guard",
        lambda **kwargs: '<script src="/assets/app.js"></script>',
    )

    with pytest.raises(RecognitionError) as ei:
        set_instance_path_alias(
            workspace, config, registry, "spa-vite", "home-bookshelf"
        )
    msg = str(ei.value)
    # IMP-055 原文保留
    assert "绝对路径资源" in msg
    # LWA 侧解法：buildEnv 字段 + --base 注入 + rebuild
    assert "buildEnv" in msg
    assert "lwa configure spa-vite --build-env VITE_BASE=/home-bookshelf/" in msg
    assert "--base=/home-bookshelf/" in msg
    assert "lwa rebuild spa-vite" in msg


def test_set_alias_vite_rejection_hint_requires_disabling_follow_first(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-640：buildBaseFromAlias 已开启时，提示须先 --no-follow-alias-base。

    跟随开启时 effective_build_env() 以当前别名推导 VITE_BASE 并覆盖手动
    值，直接 `configure --build-env` + rebuild 无法迁移到新 base、再次设
    别名仍被拒——指引会陷入重复失败。须先关跟随，完成目标 base 构建与
    别名变更后再重新开启。
    """
    from local_webpage_access import path_alias
    from local_webpage_access.models import (
        ResourceProfile,
        ServingMode,
        StaticConfig,
    )

    workspace.ensure_app_dirs("spa-follow")
    (workspace.app_current("spa-follow") / "index.html").write_text(
        '<script src="/assets/app.js"></script>'
    )
    manifest = InstanceManifest(
        id="spa-follow",
        name="spa-follow",
        version="1",
        kind=Kind.NODE,
        stack=["vite"],
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        buildBaseFromAlias=True,
        static=StaticConfig(
            hostPort=21098,
            enabled=True,
        ),
    )
    manifest.save(workspace.app_manifest_path("spa-follow"))
    registry.upsert_from_manifest(manifest)

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def is_enabled(self, iid):
            return True

        def generate_alias_config(self, iid, alias, hp, **kwargs):
            pass

        def reload_all(self):
            pass

        def remove_alias_config(self, iid):
            pass

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)
    monkeypatch.setattr(
        path_alias,
        "_fetch_entrypoint_html_for_alias_guard",
        lambda **kwargs: '<script src="/assets/app.js"></script>',
    )

    with pytest.raises(RecognitionError) as ei:
        set_instance_path_alias(workspace, config, registry, "spa-follow", "home-bookshelf")
    msg = str(ei.value)
    # IMP-055 原文保留
    assert "绝对路径资源" in msg
    # 修复指引：先关跟随再设目标 base，迁移完成后重新开启
    assert (
        "lwa configure spa-follow --no-follow-alias-base"
        " --build-env VITE_BASE=/home-bookshelf/" in msg
    )
    assert "lwa rebuild spa-follow" in msg
    assert "lwa configure spa-follow --follow-alias-base" in msg
    # 不可再单独推荐会被当前别名覆盖的 --build-env 直设路径
    assert "lwa configure spa-follow --build-env" not in msg


def test_set_alias_blocks_absolute_assets_for_docker_compose(
    workspace, registry, config, monkeypatch
) -> None:
    """IMP-055：docker-compose 实例含绝对路径资源时同样硬拦截（撤销 BUG-465 豁免）。"""
    from local_webpage_access import path_alias
    from local_webpage_access.models import (
        ContainerConfig,
        ResourceProfile,
        ServingMode,
    )

    workspace.ensure_app_dirs("spa-dc")
    (workspace.app_current("spa-dc") / "main.py").write_text("app=None")
    manifest = InstanceManifest(
        id="spa-dc",
        name="spa-dc",
        version="1",
        kind=Kind.PYTHON,
        stack=["fastapi"],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName="lwa-spa-dc",
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            hostPort=21098,
            internalPort=8000,
            containerId="cid-spa-dc",
        ),
    )
    manifest.save(workspace.app_manifest_path("spa-dc"))
    registry.upsert_from_manifest(manifest)

    calls = {"gen": 0, "reload": 0}

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def is_enabled(self, iid):
            return False

        def generate_alias_config(self, iid, alias, hp, *, runtime=None, **kw):
            calls["gen"] += 1

        def reload_all(self):
            calls["reload"] += 1

        def remove_alias_config(self, iid):
            pass

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)
    monkeypatch.setattr(
        path_alias,
        "_fetch_entrypoint_html_for_alias_guard",
        lambda **kwargs: (
            '<script src="/assets/app.js"></script><link href="/assets/app.css" rel="stylesheet">'
        ),
    )

    # IMP-055：docker-compose 同样被硬拦截，不再豁免
    with pytest.raises(RecognitionError, match="绝对路径资源"):
        set_instance_path_alias(workspace, config, registry, "spa-dc", "my-app")

    assert calls["gen"] == 0
    assert calls["reload"] == 0


# ---- issue #10 回归：别名前缀豁免 / 路径段边界 / 提示型分类 / 截断顺序 ----


def test_issue10_alias_prefixed_load_resources_pass_guard() -> None:
    """issue #10 上报主诉：按 --base=/{alias}/ 构建的产物此前被守卫误杀。"""
    html = (
        "<!DOCTYPE html><html><head>"
        '<script src="/home-bookshelf/assets/index-abc.js"></script>'
        '<link href="/home-bookshelf/assets/index-abc.css" rel="stylesheet">'
        '<link href="/home-bookshelf/assets/preload-x.js" rel="modulepreload">'
        "</head><body></body></html>"
    )
    warns = reject_alias_if_absolute_spa_assets(
        html=html, alias="home-bookshelf", instance_id="backend"
    )
    # 加载型资源全部按别名前缀豁免 -> 不拦截，且无提示型警告。
    assert warns == ()


def test_issue10_alias_prefix_exemption_requires_segment_boundary() -> None:
    """前缀相同但路径段不同（/{alias}-other/...）不豁免，仍硬拦截。"""
    html = '<script src="/home-bookshelf-other/assets/app.js"></script>'
    with pytest.raises(RecognitionError, match="绝对路径资源"):
        reject_alias_if_absolute_spa_assets(
            html=html, alias="home-bookshelf", instance_id="backend"
        )


def test_issue10_alias_prefix_exemption_matches_bare_and_query() -> None:
    """/{alias}（裸）与 /{alias}/x?y#z（带查询/锚点）都按段边界豁免。"""
    html = (
        '<script src="/home-bookshelf"></script>'
        '<script src="/home-bookshelf/assets/app.js?v=1#h"></script>'
    )
    reject_alias_if_absolute_spa_assets(html=html, alias="home-bookshelf", instance_id="x")


def test_issue10_nav_and_icon_links_only_warn_not_fail() -> None:
    """导航链接 / canonical / favicon 是提示型引用：放行并返回警告路径。"""
    html = (
        "<!DOCTYPE html><html><head>"
        '<link rel="canonical" href="/page">'
        '<link rel="shortcut icon" href="/favicon.ico">'
        '<link rel="apple-touch-icon" href="/apple-touch-icon.png">'
        "</head><body>"
        '<a href="/docs">Docs</a>'
        "</body></html>"
    )
    warns = reject_alias_if_absolute_spa_assets(
        html=html, alias="docs-site", instance_id="static"
    )
    assert "/page" in warns
    assert "/favicon.ico" in warns
    assert "/apple-touch-icon.png" in warns
    assert "/docs" in warns


def test_issue10_img_src_is_load_type() -> None:
    """img 的 src 是渲染必需资源（加载型），绝对路径仍硬拦截。"""
    html = '<img src="/img/logo.png">'
    with pytest.raises(RecognitionError, match=r"logo\.png"):
        reject_alias_if_absolute_spa_assets(html=html, alias="x", instance_id="y")


def test_issue10_detection_not_truncated_by_sample_limit() -> None:
    """issue #10：先分类过滤、再抽样展示--前 6 条全部豁免、仅第 7 条危险时
    仍须拦截（此前截断发生在过滤之前，第 7 条根本进不了判断）。"""
    ok_scripts = "".join(
        f'<script src="/x/assets/ok-{i}.js"></script>' for i in range(6)
    )
    html = f"<html><head>{ok_scripts}<script src=\"/assets/bad.js\"></script></head></html>"
    with pytest.raises(RecognitionError, match=r"bad\.js") as ei:
        reject_alias_if_absolute_spa_assets(html=html, alias="x", instance_id="y")
    # 被豁免项不出现在报错样本里。
    assert "ok-0" not in str(ei.value)


def test_set_alias_python_host_build_follow_alias_hint_without_vite_in_stack(
    workspace, registry, config, monkeypatch
) -> None:
    """Python 容器（stack 无 vite）但开启 buildBaseFromAlias + hostBuild 时，
    换别名被守卫拦截须给出管理页「跳过兼容检查 + 重建」最简路径与 CLI --host-build 指引。"""
    from local_webpage_access import path_alias
    from local_webpage_access.models import ContainerConfig, ResourceProfile, ServingMode

    workspace.ensure_app_dirs("m5-demo")
    (workspace.app_current("m5-demo") / "main.py").write_text("app=None")
    manifest = InstanceManifest(
        id="m5-demo",
        name="m5-demo",
        version="1",
        kind=Kind.PYTHON,
        stack=["fastapi", "uvicorn"],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.MEDIUM,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        hostBuild="cd src/web && npm ci && npm run build",
        hostBuildPending=False,
        buildBaseFromAlias=True,
        container=ContainerConfig(
            projectName="lwa-m5-demo",
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            hostPort=21099,
            internalPort=8000,
            containerId="cid-m5-demo",
            routeMode="name",
            routeHost="translation-workbench-demo",
        ),
    )
    manifest.save(workspace.app_manifest_path("m5-demo"))
    registry.upsert_from_manifest(manifest)

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def is_enabled(self, iid):
            return True

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)
    monkeypatch.setattr(
        path_alias,
        "_fetch_entrypoint_html_for_alias_guard",
        lambda **kwargs: (
            '<script src="/translation-workbench-demo/assets/index.js"></script>'
            '<link rel="stylesheet" href="/translation-workbench-demo/assets/index.css">'
        ),
    )

    with pytest.raises(RecognitionError) as ei:
        set_instance_path_alias(
            workspace, config, registry, "m5-demo", "translation-workbench"
        )
    msg = str(ei.value)
    assert "跳过兼容检查" in msg
    assert "重建" in msg
    assert "lwa rebuild m5-demo --host-build" in msg
    assert "lwa configure m5-demo --no-follow-alias-base --build-env VITE_BASE=/translation-workbench/" in msg

    # 回归：提示中的预构建命令必须能被真实 CLI 解析（--host-build 曾不是 rebuild 参数）
    import click
    import typer

    from local_webpage_access.cli import app as cli_app

    cmd = typer.main.get_command(cli_app)
    group_ctx = click.Context(cmd, info_name="lwa")
    rebuild_cmd = cmd.get_command(group_ctx, "rebuild")
    assert rebuild_cmd is not None
    parsed = rebuild_cmd.make_context("rebuild", ["m5-demo", "--host-build"])
    assert parsed.params["host_build"] is True


def test_set_alias_skip_compat_check_bypasses_html_guard_and_arms_host_build_pending(
    workspace, registry, config, monkeypatch
) -> None:
    """skip_compat_check=True 跳过入口 HTML 守卫与活验证；对 buildBaseFromAlias + hostBuild
    容器自动置位 hostBuildPending=True 并返回 rebuild_recommended=True。"""
    from local_webpage_access import path_alias
    from local_webpage_access.models import ContainerConfig, ResourceProfile, ServingMode

    workspace.ensure_app_dirs("m5-skip")
    (workspace.app_current("m5-skip") / "main.py").write_text("app=None")
    manifest = InstanceManifest(
        id="m5-skip",
        name="m5-skip",
        version="1",
        kind=Kind.PYTHON,
        stack=["fastapi", "uvicorn"],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.MEDIUM,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        hostBuild="cd src/web && npm ci && npm run build",
        hostBuildPending=False,
        buildBaseFromAlias=True,
        container=ContainerConfig(
            projectName="lwa-m5-skip",
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            hostPort=21101,
            internalPort=8000,
            containerId="cid-m5-skip",
            routeMode="name",
            routeHost="translation-workbench-demo",
        ),
    )
    manifest.save(workspace.app_manifest_path("m5-skip"))
    registry.upsert_from_manifest(manifest)

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def is_enabled(self, iid):
            return True

        def generate_alias_config(self, iid, alias, hp, **kwargs):
            pass

        def reload_all(self):
            pass

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)
    monkeypatch.setattr(
        path_alias,
        "_fetch_entrypoint_html_for_alias_guard",
        lambda **kwargs: '<script src="/translation-workbench-demo/assets/index.js"></script>',
    )

    result = set_instance_path_alias(
        workspace,
        config,
        registry,
        "m5-skip",
        "translation-workbench",
        skip_compat_check=True,
    )
    assert result.alias == "translation-workbench"
    assert result.compat_check_skipped is True
    assert result.rebuild_recommended is True
    assert result.to_dict()["rebuildRecommended"] is True

    reloaded = InstanceManifest.load(workspace.app_manifest_path("m5-skip"))
    assert reloaded.container is not None
    assert reloaded.container.routeHost == "translation-workbench"
    assert reloaded.hostBuildPending is True
    assert reloaded.aliasGuardResult == "skipped(显式跳过)"
