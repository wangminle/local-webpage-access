"""存量别名片段重写测试（PLN-052 S1-01 / N1）。

旧版片段 ``redir /<alias>/ permanent`` 被 Caddy 解析成路径匹配器，无斜杠访问返回 200 空体。
``rewrite_alias_fragments`` 负责把磁盘上的旧片段改写为当前模板，并在网关在线时统一 reload。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from local_webpage_access.config import Config
from local_webpage_access.gateway_switch import rewrite_alias_fragments
from local_webpage_access.importer import build_manifest_from_detection
from local_webpage_access.models import (
    ContainerConfig,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.scanner import DetectionResult
from local_webpage_access.static_gateway import StaticGateway
from tests.scripts._helpers import make_container_manifest

# ---- merged imports ----
import zipfile
from local_webpage_access.errors import RecognitionError
from local_webpage_access.importer import Importer
from local_webpage_access.models import DesiredState
from local_webpage_access.models import InstanceManifest
from local_webpage_access.models import Status
from local_webpage_access import path_alias
from local_webpage_access.errors import ZipImportError
from local_webpage_access.models import EntryConfig
from local_webpage_access.models import RouteMode
from local_webpage_access.models import StaticConfig
from local_webpage_access.path_alias import _classify_probe_failure
from local_webpage_access.path_alias import _collect_alias_live_probe_paths_with_coverage
from local_webpage_access.path_alias import alias_guard_exit_code
from local_webpage_access.path_alias import alias_guard_summary_line
from local_webpage_access.path_alias import maybe_verify_alias_after_start
from local_webpage_access.path_alias import verify_alias_live
from tests.scripts._helpers import make_static_manifest
from local_webpage_access.path_alias import _collect_alias_live_probe_paths
import json
from local_webpage_access.instance_settings import effective_build_env
from tests.scripts.test_lifecycle import manifest as manifest__bug985_alias_base_env
from typer.testing import CliRunner
from local_webpage_access.instance_settings import update_instance_settings
from tests.scripts.test_git_source import GitEnv
import os
import shutil
import subprocess
from local_webpage_access.build_diagnostics import classify_build_failure
from tests.scripts.test_dockerfile_templates import _seed_python_container as _seed_python_container__bug678_683

STALE_FRAGMENT = (
    "handle /voiceprint {\n"
    "\tredir /voiceprint/ permanent\n"
    "}\n"
)


def _seed_alias_instance(
    workspace: Workspace, registry: Registry, iid: str, alias: str, host_port: int = 18000
) -> None:
    workspace.ensure_app_dirs(iid)
    (workspace.app_current(iid) / "index.html").write_text("<html><body>hi</body></html>")
    detection = DetectionResult(
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        form="static",
        confidence="high",
    )
    manifest = build_manifest_from_detection(
        instance_id=iid,
        display_name="Demo",
        detection=detection,
        workspace=workspace,
        path_alias=alias,
    )
    manifest.static.hostPort = host_port
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)


@pytest.fixture()
def caddy_config(workspace_root: Path) -> Config:
    return Config(staticGateway="caddy", staticGatewayPort=8080)


def test_rewrite_replaces_stale_redir_fragment(
    workspace: Workspace, registry: Registry, caddy_config: Config
) -> None:
    _seed_alias_instance(workspace, registry, "demo", "voiceprint")
    fragment = workspace.app_alias_config("demo")
    fragment.parent.mkdir(parents=True, exist_ok=True)
    fragment.write_text(
        "handle_path /voiceprint/* {\n\treverse_proxy 127.0.0.1:18000\n}\n" + STALE_FRAGMENT,
        encoding="utf-8",
    )

    rewritten = rewrite_alias_fragments(workspace, registry, caddy_config, reload_if_running=False)

    assert rewritten == ["demo"]
    text = fragment.read_text(encoding="utf-8")
    assert "redir * /voiceprint/ permanent" in text
    assert "redir /voiceprint/ permanent" not in text


def test_rewrite_leaves_current_fragment_untouched(
    workspace: Workspace, registry: Registry, caddy_config: Config
) -> None:
    _seed_alias_instance(workspace, registry, "demo", "voiceprint")
    gateway = StaticGateway(workspace, caddy_config)
    fragment = gateway.generate_alias_config("demo", "voiceprint", 18000)
    before = fragment.read_text(encoding="utf-8")

    rewritten = rewrite_alias_fragments(workspace, registry, caddy_config, reload_if_running=False)

    assert rewritten == []
    assert fragment.read_text(encoding="utf-8") == before


def test_rewrite_does_not_recreate_missing_fragment(
    workspace: Workspace, registry: Registry, caddy_config: Config
) -> None:
    _seed_alias_instance(workspace, registry, "demo", "voiceprint")
    fragment = workspace.app_alias_config("demo")
    assert not fragment.exists()

    rewritten = rewrite_alias_fragments(workspace, registry, caddy_config, reload_if_running=False)

    assert rewritten == []
    assert not fragment.exists()


def test_rewrite_reloads_once_only_when_gateway_running(
    workspace: Workspace,
    registry: Registry,
    caddy_config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_alias_instance(workspace, registry, "demo", "voiceprint")
    _seed_alias_instance(workspace, registry, "other", "other-app", host_port=18001)

    def write_stale() -> None:
        for iid, alias in (("demo", "voiceprint"), ("other", "other-app")):
            path = workspace.app_alias_config(iid)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(STALE_FRAGMENT.replace("voiceprint", alias), encoding="utf-8")

    reloads: list[int] = []
    monkeypatch.setattr(StaticGateway, "reload_all", lambda self: reloads.append(1))

    write_stale()
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **kw: False)
    assert sorted(rewrite_alias_fragments(workspace, registry, caddy_config)) == ["demo", "other"]
    assert reloads == []

    write_stale()
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **kw: True)
    assert sorted(rewrite_alias_fragments(workspace, registry, caddy_config)) == ["demo", "other"]
    assert reloads == [1]


# ---- BUG-762 / F01：容器实例存量别名片段同样进入重写 -------------------------


def _seed_container_alias_instance(
    workspace: Workspace, registry: Registry, iid: str, alias: str, host_port: int = 18000
) -> None:
    workspace.ensure_app_dirs(iid)
    manifest = make_container_manifest(
        iid,
        container=ContainerConfig(
            projectName=f"lwa-{iid}",
            internalPort=8000,
            hostPort=host_port,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            routeMode="name",
            routeHost=alias,
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)


CONTAINER_STALE_FRAGMENT = (
    "handle_path /bookshelf/* {\n"
    "\treverse_proxy 127.0.0.1:18000\n}\n"
    "handle /bookshelf {\n"
    "\tredir /bookshelf/ permanent\n}\n"
)


def test_rewrite_replaces_stale_container_fragment(
    workspace: Workspace, registry: Registry, caddy_config: Config
) -> None:
    _seed_container_alias_instance(workspace, registry, "bookshelf", "bookshelf")
    fragment = workspace.app_alias_config("bookshelf")
    fragment.parent.mkdir(parents=True, exist_ok=True)
    fragment.write_text(CONTAINER_STALE_FRAGMENT, encoding="utf-8")

    rewritten = rewrite_alias_fragments(workspace, registry, caddy_config, reload_if_running=False)

    assert rewritten == ["bookshelf"]
    text = fragment.read_text(encoding="utf-8")
    assert "redir * /bookshelf/ permanent" in text
    assert "redir /bookshelf/ permanent" not in text
    assert "reverse_proxy 127.0.0.1:18000" in text


def test_rewrite_leaves_current_container_fragment_untouched(
    workspace: Workspace, registry: Registry, caddy_config: Config
) -> None:
    _seed_container_alias_instance(workspace, registry, "bookshelf", "bookshelf")
    gateway = StaticGateway(workspace, caddy_config)
    fragment = gateway.generate_alias_config("bookshelf", "bookshelf", 18000)
    before = fragment.read_text(encoding="utf-8")

    rewritten = rewrite_alias_fragments(workspace, registry, caddy_config, reload_if_running=False)

    assert rewritten == []
    assert fragment.read_text(encoding="utf-8") == before


def test_rewrite_does_not_recreate_missing_container_fragment(
    workspace: Workspace, registry: Registry, caddy_config: Config
) -> None:
    _seed_container_alias_instance(workspace, registry, "bookshelf", "bookshelf")
    fragment = workspace.app_alias_config("bookshelf")
    assert not fragment.exists()

    rewritten = rewrite_alias_fragments(workspace, registry, caddy_config, reload_if_running=False)

    assert rewritten == []
    assert not fragment.exists()


def test_rewrite_static_and_container_share_single_reload(
    workspace: Workspace,
    registry: Registry,
    caddy_config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_alias_instance(workspace, registry, "demo", "voiceprint")
    _seed_container_alias_instance(workspace, registry, "bookshelf", "bookshelf", host_port=18001)
    workspace.app_alias_config("demo").parent.mkdir(parents=True, exist_ok=True)
    workspace.app_alias_config("demo").write_text(STALE_FRAGMENT, encoding="utf-8")
    workspace.app_alias_config("bookshelf").write_text(
        CONTAINER_STALE_FRAGMENT.replace("18000", "18001"), encoding="utf-8"
    )

    reloads: list[int] = []
    monkeypatch.setattr(StaticGateway, "reload_all", lambda self: reloads.append(1))
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **kw: True)

    rewritten = rewrite_alias_fragments(workspace, registry, caddy_config)

    assert sorted(rewritten) == ["bookshelf", "demo"]
    assert reloads == [1]
    assert "redir * /bookshelf/ permanent" in workspace.app_alias_config("bookshelf").read_text(
        encoding="utf-8"
    )
    assert "redir * /voiceprint/ permanent" in workspace.app_alias_config("demo").read_text(
        encoding="utf-8"
    )


# ---- merged from test_issue21_alias_preservation.py ----

# ---- fixtures --------------------------------------------------------------


@pytest.fixture()
def ws(tmp_path: Path) -> Workspace:
    w = Workspace(tmp_path / "ws")
    w.ensure_workspace_dirs()
    return w


@pytest.fixture()
def cfg() -> Config:
    from local_webpage_access.config import PortPool

    return Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050))


@pytest.fixture()
def reg(ws: Workspace) -> Registry:
    ws.root.joinpath("registry").mkdir(parents=True, exist_ok=True)
    r = Registry(ws.root / "registry" / "local-web.db")
    r.open()
    yield r
    r.close()


@pytest.fixture()
def container_instance(
    ws: Workspace, cfg: Config, reg: Registry, tmp_path: Path
) -> tuple[str, Path]:
    """导入一个带别名（routeMode=name）的容器实例，返回 (iid, manifest_path)。"""
    zp = tmp_path / "api.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("requirements.txt", "fastapi\nuvicorn\n")
        zf.writestr("main.py", "app=1\n")
    importer = Importer(ws, cfg, reg)
    result = importer.import_zip(zp)
    iid = result.instance_id
    mpath = ws.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    assert manifest.container is not None
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "prd-review"
    manifest.container.hostPort = 18004
    manifest.status = Status.RUNNING
    manifest.desiredState = DesiredState.RUNNING
    manifest.save(mpath)
    reg.upsert_from_manifest(manifest)
    reg.update_status(iid, Status.RUNNING.value, desired_state=DesiredState.RUNNING.value)
    # 别名片段在盘（历史部署周期生成）
    alias_conf = ws.app_alias_config(iid)
    alias_conf.parent.mkdir(parents=True, exist_ok=True)
    alias_conf.write_text(
        "handle_path /prd-review/* {\n\treverse_proxy 127.0.0.1:18004\n}\n",
        encoding="utf-8",
    )
    return iid, mpath


class _CaddyFakeGW:
    """Caddy 替身：detect_backend=caddy，reload 空操作。"""

    def __init__(self, workspace, config) -> None:
        self.ws = workspace
        self.config = config

    def detect_backend(self) -> str:
        return "caddy"

    def is_enabled(self, iid) -> bool:
        return True

    def generate_alias_config(self, iid, alias, hp, **kwargs) -> None:
        p = self.ws.app_alias_config(iid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# alias {alias}\n", encoding="utf-8")

    def reload_all(self) -> None:
        return None

    def remove_alias_config(self, iid) -> None:
        p = self.ws.app_alias_config(iid)
        if p.is_file():
            p.unlink()


def _fail_verify(monkeypatch, message: str = "别名入口活验证失败（HTTP 503）") -> None:
    from local_webpage_access import path_alias as pa

    def boom(*args, **kwargs):
        raise RecognitionError(message)

    monkeypatch.setattr(pa, "verify_alias_live", boom)
    monkeypatch.setattr(pa, "StaticGateway", _CaddyFakeGW)
    monkeypatch.setattr(pa, "_fetch_entrypoint_html_for_alias_guard", lambda **kw: None)


# ---- 已验证别名：活验证失败保留 --------------------------------------------


def test_verified_alias_survives_live_verify_failure(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """issue #21：带验证标记的别名，启动后活验证失败不得清除。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    manifest.aliasLiveVerifiedAt = "2026-08-30T00:00:00Z"
    manifest.aliasLiveVerifiedFor = "prd-review"
    manifest.save(mpath)

    _fail_verify(monkeypatch)

    # 不抛错（应用本身在跑，别名是用户资产）
    result = pa.maybe_verify_alias_after_start(ws, cfg, reg, iid, manifest)
    assert result is False

    reloaded = InstanceManifest.load(mpath)
    assert reloaded.container is not None
    assert reloaded.container.routeMode == "name"
    assert reloaded.container.routeHost == "prd-review"
    assert ws.app_alias_config(iid).is_file()
    # registry 不被清
    row = reg.get_container(iid)
    assert row is not None and row.get("route_host") == "prd-review"
    # 事件透出失败事实
    events = [e for e in reg.list_events(iid, limit=20) if e.get("event_type") == "path-alias"]
    assert any("已保留别名配置" in (e.get("message") or "") for e in events)


def test_legacy_alias_fragment_preexisting_survives_verify_failure(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """issue #21：存量实例（无标记、片段本轮前已在盘）同样保留。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    assert manifest.aliasLiveVerifiedAt is None  # 存量无标记

    _fail_verify(monkeypatch)

    result = pa.maybe_verify_alias_after_start(
        ws, cfg, reg, iid, manifest, alias_fragment_preexisting=True
    )
    assert result is False

    reloaded = InstanceManifest.load(mpath)
    assert reloaded.container is not None
    assert reloaded.container.routeMode == "name"
    assert reloaded.container.routeHost == "prd-review"
    assert ws.app_alias_config(iid).is_file()


def test_verified_alias_survives_verify_exception(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """issue #21：活验证抛非 RecognitionError 异常（如连接拒绝）同样保留。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    manifest.aliasLiveVerifiedAt = "2026-08-30T00:00:00Z"
    manifest.aliasLiveVerifiedFor = "prd-review"
    manifest.save(mpath)

    def boom(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(pa, "verify_alias_live", boom)
    monkeypatch.setattr(pa, "StaticGateway", _CaddyFakeGW)
    monkeypatch.setattr(pa, "_fetch_entrypoint_html_for_alias_guard", lambda **kw: None)

    result = pa.maybe_verify_alias_after_start(ws, cfg, reg, iid, manifest)
    assert result is False

    reloaded = InstanceManifest.load(mpath)
    assert reloaded.container is not None
    assert reloaded.container.routeHost == "prd-review"
    assert ws.app_alias_config(iid).is_file()


# ---- deferred 别名：维持 BUG-586 清除 --------------------------------------


def test_deferred_alias_without_marker_still_rolls_back(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """deferred 别名（无标记、片段非本轮前在盘）维持 BUG-586 清除行为。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    assert manifest.aliasLiveVerifiedAt is None

    _fail_verify(monkeypatch)

    with pytest.raises(RecognitionError):
        pa.maybe_verify_alias_after_start(
            ws, cfg, reg, iid, manifest, alias_fragment_preexisting=False
        )

    reloaded = InstanceManifest.load(mpath)
    assert reloaded.container is not None
    assert reloaded.container.routeMode == "port"
    assert reloaded.container.routeHost is None
    assert not ws.app_alias_config(iid).is_file()
    # issue #35：当前别名回滚后仍保留期望别名，供部署成功后自动补登记。
    assert reloaded.desiredAlias == "prd-review"


def _alias_state(ws, reg, iid, mpath) -> tuple[str | None, bool, str | None]:
    """(manifest 落盘 routeHost, 片段是否在盘, registry containers.routeHost)。"""
    on_disk = InstanceManifest.load(mpath)
    assert on_disk.container is not None
    row = reg.get_container(iid)
    reg_host = row.get("route_host") if row else None
    return on_disk.container.routeHost, ws.app_alias_config(iid).is_file(), reg_host


def test_bug1031_deferred_rollback_manifest_save_failure_keeps_state_consistent(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """BUG-1031 / #157 C4：deferred 回滚时 manifest 落盘失败，不得留下「片段已删、落盘仍是旧别名」。

    持久化先于网关清理：落盘失败时片段保持在盘，与 manifest/registry 同为「别名仍在」；
    原活验证错误照常抛出，回滚失败只告警，不吞掉真正的失败原因。
    """
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    before = _alias_state(ws, reg, iid, mpath)
    assert before[0] == "prd-review" and before[1] is True

    _fail_verify(monkeypatch)

    def save_boom(self, *a, **kw):
        raise OSError("disk full (injected)")

    monkeypatch.setattr(InstanceManifest, "save", save_boom)

    with pytest.raises(RecognitionError, match="活验证失败"):
        pa.maybe_verify_alias_after_start(
            ws, cfg, reg, iid, manifest, alias_fragment_preexisting=False
        )

    monkeypatch.undo()
    after = _alias_state(ws, reg, iid, mpath)
    assert after[0] == before[0], "落盘别名被半途改动"
    assert after[1] is True, "manifest 保存失败时不应已删除别名片段"
    assert after[2] == before[2], "registry 与落盘状态不一致"


def test_bug1031_deferred_rollback_registry_failure_restores_manifest_and_fragment(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """registry 写入失败时，已落盘的 manifest 被恢复为原样，片段仍在盘。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    before = _alias_state(ws, reg, iid, mpath)

    _fail_verify(monkeypatch)

    def reg_boom(*a, **kw):
        raise RuntimeError("registry write failed (injected)")

    monkeypatch.setattr(reg, "upsert_container", reg_boom)

    with pytest.raises(RecognitionError, match="活验证失败"):
        pa.maybe_verify_alias_after_start(
            ws, cfg, reg, iid, manifest, alias_fragment_preexisting=False
        )

    monkeypatch.undo()
    after = _alias_state(ws, reg, iid, mpath)
    assert after == before


def test_bug1031_deferred_rollback_event_write_failure_keeps_original_error(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """回滚成功后写审计事件失败，不得吞掉原本的活验证 RecognitionError。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    _fail_verify(monkeypatch)

    def event_boom(*a, **kw):
        raise RuntimeError("sqlite locked (injected)")

    monkeypatch.setattr(reg, "add_event", event_boom)

    with pytest.raises(RecognitionError, match="活验证失败"):
        pa.maybe_verify_alias_after_start(
            ws, cfg, reg, iid, manifest, alias_fragment_preexisting=False
        )

    monkeypatch.undo()
    assert _alias_state(ws, reg, iid, mpath) == (None, False, None)


def test_maybe_restore_desired_alias_after_start(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """issue #35：期望别名与当前 routeHost 不一致时自动补登记。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    assert manifest.container is not None
    manifest.container.routeMode = "port"
    manifest.container.routeHost = None
    manifest.desiredAlias = "prd-review"
    manifest.save(mpath)

    calls: list[str] = []

    def fake_set(workspace, config, registry, instance_id, alias, **kwargs):
        calls.append(alias)
        m = InstanceManifest.load(workspace.app_manifest_path(instance_id))
        assert m.container is not None
        m.container.routeMode = "name"
        m.container.routeHost = alias
        m.desiredAlias = alias
        m.save(workspace.app_manifest_path(instance_id))
        return pa.PathAliasResult(
            instance_id=instance_id,
            alias=alias,
            route_url=None,
            alias_entry_enabled=True,
            gateway_reloaded=False,
            unchanged=False,
            live_verified=True,
        )

    monkeypatch.setattr(pa, "set_instance_path_alias", fake_set)
    assert pa.maybe_restore_desired_alias_after_start(ws, cfg, reg, iid, manifest) is True
    assert calls == ["prd-review"]
    reloaded = InstanceManifest.load(mpath)
    assert reloaded.container is not None
    assert reloaded.container.routeHost == "prd-review"


def test_maybe_restore_noop_when_alias_already_matches(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    manifest.desiredAlias = "prd-review"
    manifest.save(mpath)
    monkeypatch.setattr(
        pa,
        "set_instance_path_alias",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应补登记")),
    )
    assert pa.maybe_restore_desired_alias_after_start(ws, cfg, reg, iid, manifest) is False


def test_maybe_restore_failure_stamps_guard_result(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """BUG-785：补登记失败须盖章 failed(...) 落盘，摘要行可见而非仅 WARN。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    manifest.container.routeMode = "port"
    manifest.container.routeHost = None
    manifest.desiredAlias = "prd-review"
    manifest.save(mpath)

    def boom(*a, **k):
        raise pa.RecognitionError("live verify failed", kind="content")

    monkeypatch.setattr(pa, "set_instance_path_alias", boom)
    assert pa.maybe_restore_desired_alias_after_start(ws, cfg, reg, iid, manifest) is False
    reloaded = InstanceManifest.load(mpath)
    assert reloaded.aliasGuardResult == "failed(content)"
    assert reloaded.aliasGuardCheckedAt
    assert "live verify failed" in (reloaded.aliasGuardError or "")
    assert reloaded.desiredAlias == "prd-review"
    # 摘要行对「未登记」的期望别名可见，且 content 级给退出码 4
    assert pa.alias_guard_summary_line(reloaded) == "别名 /prd-review/:failed(content)（未登记）"
    assert pa.alias_guard_exit_code(reloaded) == 4


def test_maybe_restore_infra_failure_stamps_register_kind(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """BUG-785：非内容级失败（无 kind）记 failed(register)，不给退出码 4。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    manifest.container.routeMode = "port"
    manifest.container.routeHost = None
    manifest.desiredAlias = "prd-review"
    manifest.save(mpath)

    def boom(*a, **k):
        raise RuntimeError("gateway reload 失败")

    monkeypatch.setattr(pa, "set_instance_path_alias", boom)
    assert pa.maybe_restore_desired_alias_after_start(ws, cfg, reg, iid, manifest) is False
    reloaded = InstanceManifest.load(mpath)
    assert reloaded.aliasGuardResult == "failed(register)"
    assert pa.alias_guard_summary_line(reloaded) == "别名 /prd-review/:failed(register)（未登记）"
    assert pa.alias_guard_exit_code(reloaded) == 0


def test_alias_clear_stops_auto_restore(ws, cfg, reg, container_instance, monkeypatch) -> None:
    """CHK-326：用户 alias clear 后不得凭历史期望别名自动挂回。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    manifest.desiredAlias = None
    if manifest.container is not None:
        manifest.container.routeHost = None
        manifest.container.routeMode = "port"
    manifest.save(mpath)
    cleared = InstanceManifest.load(mpath)
    assert cleared.desiredAlias is None
    monkeypatch.setattr(
        pa,
        "set_instance_path_alias",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("clear 后不应自动恢复")),
    )
    assert pa.maybe_restore_desired_alias_after_start(ws, cfg, reg, iid, cleared) is False


def test_alias_clear_clears_desired_even_when_route_already_empty(
    ws, cfg, reg, container_instance
) -> None:
    """BUG-662：当前无别名时 clear 仍须清掉 desiredAlias。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    assert manifest.container is not None
    manifest.container.routeMode = "port"
    manifest.container.routeHost = None
    manifest.desiredAlias = "prd-review"
    manifest.save(mpath)
    result = pa.set_instance_path_alias(ws, cfg, reg, iid, None)
    after = InstanceManifest.load(mpath)
    assert after.desiredAlias is None
    assert result.alias is None


def test_alias_same_as_current_backfills_desired_alias(
    ws, cfg, reg, container_instance
) -> None:
    """BUG-673：存量实例 alias==current 早退时仍须补登记 desiredAlias。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    assert manifest.container is not None
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "prd-review"
    manifest.desiredAlias = None
    manifest.save(mpath)
    result = pa.set_instance_path_alias(ws, cfg, reg, iid, "prd-review")
    assert result.unchanged is True
    after = InstanceManifest.load(mpath)
    assert after.desiredAlias == "prd-review"


def test_restore_aborts_if_desired_cleared_under_lock(
    ws, cfg, reg, container_instance
) -> None:
    """BUG-673：锁内发现 desiredAlias 已变则不得补登记。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    assert manifest.container is not None
    manifest.container.routeMode = "port"
    manifest.container.routeHost = None
    manifest.desiredAlias = None
    manifest.save(mpath)
    result = pa.set_instance_path_alias(
        ws, cfg, reg, iid, "prd-review", require_desired_alias="prd-review"
    )
    assert result.unchanged is True
    after = InstanceManifest.load(mpath)
    assert after.desiredAlias is None
    assert after.container is not None
    assert after.container.routeHost is None


def test_maybe_restore_rereads_desired_alias_from_disk(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """BUG-662：自动恢复必须重读磁盘意图，不得用解锁前快照把已 clear 的别名挂回。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    stale = InstanceManifest.load(mpath)
    stale.desiredAlias = "prd-review"
    if stale.container is not None:
        stale.container.routeMode = "port"
        stale.container.routeHost = None
    disk = InstanceManifest.load(mpath)
    disk.desiredAlias = None
    if disk.container is not None:
        disk.container.routeMode = "port"
        disk.container.routeHost = None
    disk.save(mpath)
    calls: list[object] = []

    def fake_set(*a, **k):
        calls.append(a[4] if len(a) > 4 else k.get("alias"))
        raise AssertionError("磁盘已 clear，不应补登记")

    monkeypatch.setattr(pa, "set_instance_path_alias", fake_set)
    assert pa.maybe_restore_desired_alias_after_start(ws, cfg, reg, iid, stale) is False
    assert calls == []


def test_marker_for_other_alias_does_not_protect(
    ws, cfg, reg, container_instance, monkeypatch
) -> None:
    """标记属于旧别名（换名后未再验证）不得保护当前别名。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    manifest.aliasLiveVerifiedAt = "2026-08-30T00:00:00Z"
    manifest.aliasLiveVerifiedFor = "old-alias"  # ≠ prd-review
    manifest.save(mpath)

    _fail_verify(monkeypatch)

    with pytest.raises(RecognitionError):
        pa.maybe_verify_alias_after_start(
            ws, cfg, reg, iid, manifest, alias_fragment_preexisting=False
        )


# ---- 标记写入与清除 ---------------------------------------------------------


def test_verify_success_writes_marker(ws, cfg, reg, container_instance, monkeypatch) -> None:
    """活验证通过 → 落 aliasLiveVerifiedAt/For 标记。"""
    from local_webpage_access import path_alias as pa

    iid, mpath = container_instance
    manifest = InstanceManifest.load(mpath)

    monkeypatch.setattr(pa, "verify_alias_live", lambda *a, **k: None)
    monkeypatch.setattr(pa, "StaticGateway", _CaddyFakeGW)
    monkeypatch.setattr(pa, "_fetch_entrypoint_html_for_alias_guard", lambda **kw: None)

    assert pa.maybe_verify_alias_after_start(ws, cfg, reg, iid, manifest) is True

    reloaded = InstanceManifest.load(mpath)
    assert reloaded.aliasLiveVerifiedAt is not None
    assert reloaded.aliasLiveVerifiedFor == "prd-review"


def test_apply_manifest_alias_clears_stale_marker(ws, cfg, container_instance) -> None:
    """换别名/清别名时旧标记失效（_apply_manifest_alias）。"""
    from local_webpage_access.path_alias import _apply_manifest_alias

    _, mpath = container_instance
    manifest = InstanceManifest.load(mpath)
    manifest.aliasLiveVerifiedAt = "2026-08-30T00:00:00Z"
    manifest.aliasLiveVerifiedFor = "prd-review"

    _apply_manifest_alias(manifest, cfg, "new-alias")
    assert manifest.aliasLiveVerifiedAt is None
    assert manifest.aliasLiveVerifiedFor is None

    # 同名重设不清除标记
    manifest.aliasLiveVerifiedAt = "2026-08-30T00:00:00Z"
    manifest.aliasLiveVerifiedFor = "prd-review"
    _apply_manifest_alias(manifest, cfg, "prd-review")
    assert manifest.aliasLiveVerifiedAt == "2026-08-30T00:00:00Z"


# ---- 统一入口 404 兜底 ------------------------------------------------------


def test_main_config_alias_block_has_404_fallback(ws, cfg) -> None:
    """issue #21：统一入口块尾部有 respond 404 兜底 handle。"""
    gw = StaticGateway(ws, cfg)
    gw.generate_alias_config("demo", "voiceprint", 18001)

    content = gw._assemble_main_config()
    assert "\thandle {" in content
    assert "\t\trespond 404" in content
    # 兜底 handle 必须在别名 import 之后（Caddy handle 按出现顺序互斥执行）
    lines = content.splitlines()
    last_import_idx = max(
        i for i, ln in enumerate(lines) if ln.startswith("\timport ")
    )
    fallback_idx = next(i for i, ln in enumerate(lines) if ln.strip() == "respond 404")
    assert fallback_idx > last_import_idx


def test_main_config_no_fallback_without_alias_block(ws, cfg) -> None:
    """无别名片段时无统一入口块，也无 404 兜底（行为不变）。"""
    gw = StaticGateway(ws, cfg)
    content = gw._assemble_main_config()
    assert "respond 404" not in content


# ---- merged from test_bug744_752_758_alias_guard.py ----

def _seed_aliased_static(workspace, registry, iid: str = "demo"):
    """已设别名（routeMode=name）的静态实例（存量：片段已在盘）。"""
    workspace.ensure_app_dirs(iid)
    current = workspace.app_current(iid)
    current.mkdir(parents=True, exist_ok=True)
    (current / "index.html").write_text("<!doctype html><title>old</title>", encoding="utf-8")
    manifest = make_static_manifest(
        iid,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(
            hostPort=21001,
            routeMode=RouteMode.NAME.value,
            routeHost=iid,
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    return manifest


def _write_zip(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    zp = tmp_path / name
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)
    return zp


# ---- #52（BUG-744）：故障分类与三态 ------------------------------------------


def test_52_existing_alias_content_failure_keeps_config_and_marks_failed_content(
    workspace, registry, config, monkeypatch
):
    """翻转 repro test_52_existing_alias_failure_returns_false：content 级失败
    记 failed(content)（退出码 4 的信号），别名配置保留。"""
    manifest = _seed_aliased_static(workspace, registry)
    iid = manifest.id
    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyFakeGW)
    monkeypatch.setattr(
        path_alias, "_fetch_entrypoint_html_for_alias_guard", lambda **_k: None
    )

    def fail(*a, **k):
        raise RecognitionError("确定性的资源错误", kind="content")

    monkeypatch.setattr(path_alias, "verify_alias_live", fail)
    config.staticGatewayPort = 8080
    assert not maybe_verify_alias_after_start(
        workspace, config, registry, iid, manifest, alias_fragment_preexisting=True
    )
    assert manifest.aliasGuardResult == "failed(content)"
    assert manifest.aliasGuardError
    assert manifest.aliasGuardCheckedAt
    # issue #21 保留策略：别名与已验证标记不被清除。
    assert manifest.static is not None
    assert manifest.static.routeHost == iid


def test_52_existing_alias_transient_failure_only_marks_failed_transient(
    workspace, registry, config, monkeypatch
):
    """transient（连接拒绝 / 5xx / 超时）维持 issue #21 只告警：记
    failed(transient)（不触发退出码 4），别名保留。"""
    manifest = _seed_aliased_static(workspace, registry)
    iid = manifest.id
    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyFakeGW)
    monkeypatch.setattr(
        path_alias, "_fetch_entrypoint_html_for_alias_guard", lambda **_k: None
    )

    def fail(*a, **k):
        raise RecognitionError("入口临时 5xx", kind="transient")

    monkeypatch.setattr(path_alias, "verify_alias_live", fail)
    config.staticGatewayPort = 8080
    assert not maybe_verify_alias_after_start(
        workspace, config, registry, iid, manifest, alias_fragment_preexisting=True
    )
    assert manifest.aliasGuardResult == "failed(transient)"
    assert alias_guard_exit_code(manifest) == 0
    assert manifest.static is not None
    assert manifest.static.routeHost == iid


def test_52_no_direct_html_still_checks_live_entry(config, monkeypatch):
    """活验证以别名入口实际响应为准：直达 HTML 缺失仍检查 live 入口的
    加载型绝对路径（content 级）。"""
    html = b'<html><link rel="stylesheet" href="/bad.css"></html>'
    monkeypatch.setattr(
        path_alias, "_http_probe_alias_resource", lambda *a, **k: (True, 200, "text/html", html)
    )
    config.staticGatewayPort = 8080
    with pytest.raises(RecognitionError, match="加载型绝对路径") as exc_info:
        verify_alias_live(config, "demo", entry_html=None, instance_id="demo")
    assert exc_info.value.kind == "content"


def test_probe_failure_classification() -> None:
    """连接错误 / 5xx / 超时 → transient；4xx 等 → content。"""
    assert _classify_probe_failure(None) == "transient"
    assert _classify_probe_failure(503) == "transient"
    assert _classify_probe_failure(404) == "content"


# ---- #58（BUG-752）：采样覆盖 -------------------------------------------------


def test_58_relative_stylesheet_modulepreload_img_collected() -> None:
    """翻转 repro test_58：相对 stylesheet / modulepreload / img 参与采样，
    拼别名前缀探测。"""
    html = (
        '<link rel="stylesheet" href="style.css">'
        '<link rel="modulepreload" href="m.js">'
        '<img src="img/a.png">'
    )
    paths, coverage = _collect_alias_live_probe_paths_with_coverage(html, "demo")
    assert paths == ["/demo/style.css", "/demo/m.js", "/demo/img/a.png"]
    assert coverage.checked == 3
    assert coverage.found == 3
    assert not coverage.truncated


def test_58_absolute_alias_prefixed_included_unprefixed_excluded() -> None:
    """带别名前缀的绝对资源参与探测；不带前缀的绝对加载型资源被守卫拦截，
    不参与采样（也不计入 found）。"""
    html = (
        '<link rel="stylesheet" href="/demo/style.css">'
        '<script src="/assets/bad.js"></script>'
    )
    paths, coverage = _collect_alias_live_probe_paths_with_coverage(html, "demo")
    assert paths == ["/demo/style.css"]
    assert coverage.found == 1


def test_58_limit_20_with_truncation_coverage() -> None:
    """采样上限由 6 提高到 20；超出时 truncated 标记并保留 found 计数。"""
    html = "".join(f'<script src="s{i}.js"></script>' for i in range(22))
    paths, coverage = _collect_alias_live_probe_paths_with_coverage(html, "demo")
    assert len(paths) == 20
    assert coverage.checked == 20
    assert coverage.found == 22
    assert coverage.truncated


def test_58_external_refs_skipped_and_counted() -> None:
    """外部 / 协议相对引用不占样本名额，计入 skippedExternal（#49 口径保留）。"""
    html = (
        '<script src="https://cdn.example/a.js"></script>'
        '<script src="//cdn.example/b.js"></script>'
        '<script src="local.js"></script>'
    )
    paths, coverage = _collect_alias_live_probe_paths_with_coverage(html, "demo")
    assert paths == ["/demo/local.js"]
    assert coverage.skippedExternal == 2
    assert coverage.found == 1


# ---- N5（BUG-758）：纯 API 契约（D7） -----------------------------------------


def test_n5_api_only_contract_passes_without_html(config, monkeypatch):
    """翻转 repro test_n5：servesUi=false（纯 API 服务）入口返回任意非 5xx
    即通过，跳过 HTML 与资源探针，记 passed(api-only)。"""
    monkeypatch.setattr(
        path_alias,
        "_http_probe_alias_resource",
        lambda *a, **k: (True, 200, "application/json", b'{"ok": true}'),
    )
    config.staticGatewayPort = 8080
    result = verify_alias_live(
        config, "demo", entry_html=None, instance_id="demo", serves_ui=False
    )
    assert result.api_only is True
    assert result.coverage.checked == 0


def test_n5_html_entry_still_required_when_serves_ui(config, monkeypatch):
    """servesUi 缺省为 True：入口未返回 HTML 仍是 content 级失败（行为不回退）。"""
    monkeypatch.setattr(
        path_alias,
        "_http_probe_alias_resource",
        lambda *a, **k: (True, 200, "application/json", b'{"ok": true}'),
    )
    config.staticGatewayPort = 8080
    with pytest.raises(RecognitionError, match="未返回 HTML") as exc_info:
        verify_alias_live(config, "demo", entry_html=None, instance_id="demo")
    assert exc_info.value.kind == "content"


def test_maybe_verify_marks_passed_api_only(workspace, registry, config, monkeypatch):
    """纯 API 实例启动后守卫记 passed(api-only) 并写采样覆盖。"""
    manifest = _seed_aliased_static(workspace, registry)
    iid = manifest.id
    manifest.capabilityContract = {"servesUi": False, "servesApi": True}
    manifest.save(workspace.app_manifest_path(iid))
    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyFakeGW)
    monkeypatch.setattr(
        path_alias, "_fetch_entrypoint_html_for_alias_guard", lambda **_k: None
    )
    monkeypatch.setattr(
        path_alias,
        "_http_probe_alias_resource",
        lambda *a, **k: (True, 200, "application/json", b'{"ok": true}'),
    )
    config.staticGatewayPort = 8080
    assert maybe_verify_alias_after_start(
        workspace, config, registry, iid, manifest, alias_fragment_preexisting=True
    )
    assert manifest.aliasGuardResult == "passed(api-only)"
    assert manifest.aliasLiveVerifiedAt
    assert manifest.aliasProbeCoverage == {
        "checked": 0,
        "found": 0,
        "truncated": False,
        "skippedExternal": 0,
    }


# ---- 收口摘要与退出码（D2） ---------------------------------------------------


def test_alias_guard_exit_code_4_only_for_content_failure() -> None:
    manifest = make_static_manifest(
        "demo",
        static=StaticConfig(routeMode=RouteMode.NAME.value, routeHost="demo"),
    )
    for result, expected in [
        ("passed", 0),
        ("passed(api-only)", 0),
        ("failed(content)", 4),
        ("failed(transient)", 0),
        ("skipped(非 Caddy 后端)", 0),
        ("skipped(显式跳过)", 0),
        ("skipped(实例未运行)", 0),
        (None, 0),
    ]:
        manifest.aliasGuardResult = result
        assert alias_guard_exit_code(manifest) == expected, result


def test_alias_guard_summary_line_format() -> None:
    manifest = make_static_manifest(
        "demo",
        static=StaticConfig(routeMode=RouteMode.NAME.value, routeHost="demo"),
    )
    manifest.aliasGuardResult = "failed(content)"
    assert alias_guard_summary_line(manifest) == "别名 /demo/:failed(content)"
    # 无别名：无摘要行。
    manifest.static = StaticConfig(routeMode=RouteMode.PORT.value)
    assert alias_guard_summary_line(manifest) is None


def test_maybe_verify_skip_compat_check_stamps_explicit_skip_and_audits(
    workspace, registry, config, monkeypatch
):
    """--ignore-alias-guard（skip_compat_check）记 skipped(显式跳过) 并写审计事件。"""
    manifest = _seed_aliased_static(workspace, registry)
    iid = manifest.id
    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyFakeGW)
    config.staticGatewayPort = 8080
    assert not maybe_verify_alias_after_start(
        workspace,
        config,
        registry,
        iid,
        manifest,
        skip_compat_check=True,
        alias_fragment_preexisting=True,
    )
    assert manifest.aliasGuardResult == "skipped(显式跳过)"
    events = registry.list_events(iid)
    assert any("ignore-alias-guard" in (e.get("message") or "") for e in events)


# ---- D3（BUG-744）：--update 更新前守卫 ---------------------------------------


def test_update_refuses_before_swap_when_existing_alias_and_new_content_fails_guard(
    workspace, registry, config, tmp_path
):
    """D3：实例已有别名、--update 未显式传 --path-alias 时，新内容在换入前
    过同一道守卫；未通过即拒绝且 current/ 零副作用，拒绝文案给出补救命令。"""
    manifest = _seed_aliased_static(workspace, registry)
    iid = manifest.id
    old_html = (workspace.app_current(iid) / "index.html").read_text(encoding="utf-8")
    new_zip = _write_zip(
        tmp_path,
        "new.zip",
        {
            "index.html": (
                '<!doctype html><script type="module" src="/assets/index.js"></script>'
            ),
            "assets/index.js": "console.log(1)",
        },
    )
    importer = Importer(workspace, config, registry)
    with pytest.raises(ZipImportError, match="别名守卫") as exc_info:
        importer.update_zip(new_zip, iid, restart=False)
    assert "--ignore-alias-guard" in str(exc_info.value)
    assert "--base=/demo/" in str(exc_info.value)
    # 换入前拒绝：current/ 未被修改，别名保留。
    assert (workspace.app_current(iid) / "index.html").read_text(encoding="utf-8") == old_html
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.static is not None
    assert reloaded.static.routeHost == iid


def test_update_alias_guard_passes_clean_content(workspace, registry, config, tmp_path):
    """新内容不含未前缀绝对资源时，D3 守卫放行，更新成功且别名保留。"""
    manifest = _seed_aliased_static(workspace, registry)
    iid = manifest.id
    new_zip = _write_zip(
        tmp_path,
        "new.zip",
        {
            "index.html": (
                '<!doctype html><script type="module" src="/demo/assets/index.js"></script>'
            ),
            "assets/index.js": "console.log(1)",
        },
    )
    importer = Importer(workspace, config, registry)
    result = importer.update_zip(new_zip, iid, restart=False)
    assert not result.skipped
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.static is not None
    assert reloaded.static.routeHost == iid


def test_update_ignore_alias_guard_overrides_and_audits(
    workspace, registry, config, tmp_path
):
    """--ignore-alias-guard 越过更新前守卫（记审计事件），更新照常完成。"""
    manifest = _seed_aliased_static(workspace, registry)
    iid = manifest.id
    new_zip = _write_zip(
        tmp_path,
        "new.zip",
        {
            "index.html": (
                '<!doctype html><script type="module" src="/assets/index.js"></script>'
            ),
            "assets/index.js": "console.log(1)",
        },
    )
    importer = Importer(workspace, config, registry)
    result = importer.update_zip(new_zip, iid, restart=False, ignore_alias_guard=True)
    assert not result.skipped
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.static is not None
    assert reloaded.static.routeHost == iid
    events = registry.list_events(iid)
    assert any(
        "--ignore-alias-guard" in (e.get("message") or "") for e in events
    )


# ---- BUG-862：构建型前端 buildEnv base 注入豁免 ---------------------------------


def _seed_aliased_build_frontend(workspace, registry, build_env, iid: str = "demo"):
    """已改造（CONFIGURED）的构建型前端实例：别名 + entry.build 非空 +
    正式配置通道的顶层 manifest.buildEnv（lwa configure --build-env 落点）。"""
    manifest = _seed_aliased_static(workspace, registry, iid)
    manifest.entry = EntryConfig(
        install="npm ci",
        build="npm run build",
        buildOutputDir="dist",
    )
    manifest.buildEnv = build_env
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    return manifest


_SOURCE_SPA_INDEX = '<!doctype html><script type="module" src="/src/main.ts"></script>'


def test_update_alias_guard_exempts_build_frontend_with_base_build_env(
    workspace, registry, config, tmp_path
):
    """BUG-862：buildEnv 注入 /<alias>/ 的构建型前端，更新不再被源码扫描误拦
    （A02 场景：源码 index.html 恒引用 /src/main.ts，守卫扫它必然失败）。"""
    manifest = _seed_aliased_build_frontend(workspace, registry, {"BASE_URL": "/demo/"})
    iid = manifest.id
    new_zip = _write_zip(
        tmp_path,
        "new.zip",
        {"index.html": _SOURCE_SPA_INDEX, "src/main.ts": "console.log(1)"},
    )
    importer = Importer(workspace, config, registry)
    result = importer.update_zip(new_zip, iid, restart=False)
    assert not result.skipped
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.static is not None
    assert reloaded.static.routeHost == iid
    events = registry.list_events(iid)
    assert any("别名守卫豁免" in (e.get("message") or "") for e in events)


def test_update_alias_guard_exempts_base_build_env_without_trailing_slash(
    workspace, registry, config, tmp_path
):
    """BUG-862：buildEnv 值为 /<alias>（无尾斜杠）同样豁免。"""
    manifest = _seed_aliased_build_frontend(workspace, registry, {"VITE_BASE_URL": "/demo"})
    iid = manifest.id
    new_zip = _write_zip(
        tmp_path,
        "new.zip",
        {"index.html": _SOURCE_SPA_INDEX, "src/main.ts": "console.log(1)"},
    )
    importer = Importer(workspace, config, registry)
    result = importer.update_zip(new_zip, iid, restart=False)
    assert not result.skipped
    events = registry.list_events(iid)
    assert any("别名守卫豁免" in (e.get("message") or "") for e in events)


def test_update_alias_guard_not_exempt_when_build_env_misses_alias(
    workspace, registry, config, tmp_path
):
    """BUG-862：构建型前端但 buildEnv 未指向别名——守卫照旧拦截。"""
    manifest = _seed_aliased_build_frontend(workspace, registry, {"NODE_ENV": "production"})
    iid = manifest.id
    new_zip = _write_zip(
        tmp_path,
        "new.zip",
        {"index.html": _SOURCE_SPA_INDEX, "src/main.ts": "console.log(1)"},
    )
    importer = Importer(workspace, config, registry)
    with pytest.raises(ZipImportError, match="别名守卫"):
        importer.update_zip(new_zip, iid, restart=False)


def test_update_alias_guard_not_exempt_without_build_command(
    workspace, registry, config, tmp_path
):
    """BUG-862：entry.build 为空（非构建型）即使 buildEnv 指别名也不豁免——
    静态产物以源码为最终服务内容，守卫扫描仍然有效。"""
    manifest = _seed_aliased_static(workspace, registry)
    iid = manifest.id
    manifest.buildEnv = {"BASE_URL": "/demo/"}
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    new_zip = _write_zip(
        tmp_path,
        "new.zip",
        {
            "index.html": (
                '<!doctype html><script type="module" src="/assets/index.js"></script>'
            ),
            "assets/index.js": "console.log(1)",
        },
    )
    importer = Importer(workspace, config, registry)
    with pytest.raises(ZipImportError, match="别名守卫"):
        importer.update_zip(new_zip, iid, restart=False)


def test_update_alias_guard_exempts_build_base_from_alias(
    workspace, registry, config, tmp_path
):
    """BUG-862：buildBaseFromAlias=True（别名 base 自动跟随派生 VITE_BASE）
    的构建型前端同样豁免——生效环境由 effective_build_env 派生，无需手写
    buildEnv。"""
    manifest = _seed_aliased_build_frontend(workspace, registry, None)
    iid = manifest.id
    manifest.buildBaseFromAlias = True
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    new_zip = _write_zip(
        tmp_path,
        "new.zip",
        {"index.html": _SOURCE_SPA_INDEX, "src/main.ts": "console.log(1)"},
    )
    importer = Importer(workspace, config, registry)
    result = importer.update_zip(new_zip, iid, restart=False)
    assert not result.skipped
    events = registry.list_events(iid)
    assert any("别名守卫豁免" in (e.get("message") or "") for e in events)


# ---- 管理页 API 透出 -----------------------------------------------------------


def test_status_exposes_alias_guard_fields(workspace, registry, config, monkeypatch):
    """status 快照（管理页 /api/instances 与 lwa status 共用）透出守卫三态、
    最近失败原因、活验证时间与采样覆盖。"""
    from local_webpage_access.status import instance_status

    manifest = _seed_aliased_static(workspace, registry)
    iid = manifest.id
    manifest.aliasGuardResult = "failed(content)"
    manifest.aliasGuardCheckedAt = "2026-10-13T10:00:00+08:00"
    manifest.aliasGuardError = "别名资源 /demo/a.js 返回了 HTML"
    manifest.aliasLiveVerifiedAt = "2026-10-01T00:00:00+08:00"
    manifest.aliasProbeCoverage = {
        "checked": 3,
        "found": 5,
        "truncated": True,
        "skippedExternal": 2,
    }
    manifest.save(workspace.app_manifest_path(iid))
    monkeypatch.setattr(
        "local_webpage_access.status._resolve_network_urls",
        lambda *a, **k: dict(
            lan_url=None,
            route_host=iid,
            route_url=None,
            current_lan_ip=None,
            persisted_lan_ip=None,
            lan_address_stale=False,
            lan_url_source="test",
        ),
    )
    payload = instance_status(workspace, config, registry, iid).to_dict()
    assert payload["aliasGuardResult"] == "failed(content)"
    assert payload["aliasGuardCheckedAt"] == "2026-10-13T10:00:00+08:00"
    assert payload["aliasGuardError"]
    assert payload["aliasLiveVerifiedAt"]
    assert payload["aliasProbeCoverage"]["truncated"] is True


# ---- merged from test_issue37_38_alias.py ----

_ABS_HTML = (
    '<script type="module" crossorigin src="/assets/index-C96cczuG.js"></script>\n'
    '<link rel="stylesheet" crossorigin href="/assets/index-BjfrsFYa.css">'
)


def _seed_aliased(workspace, registry, iid: str = "funasr-workbench"):
    workspace.app_dir(iid).mkdir(parents=True, exist_ok=True)
    manifest = make_static_manifest(
        iid,
        status=Status.RUNNING,
        static=StaticConfig(
            hostPort=21001,
            routeMode=RouteMode.NAME.value,
            routeHost=iid,
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    return manifest


def test_collect_probes_empty_for_absolute_assets() -> None:
    assert _collect_alias_live_probe_paths(_ABS_HTML, "funasr-workbench") == []


def test_verify_alias_live_rejects_absolute_assets_empty_probes(config, monkeypatch) -> None:
    from local_webpage_access import path_alias

    def fake_probe(url, *, timeout=3.0, ssl_context=None):  # W08：探活签名新增 ssl_context
        if url.rstrip("/").endswith("funasr-workbench"):
            return True, 200, "text/html", ("<!doctype html>" + _ABS_HTML).encode()
        return True, 200, "application/javascript", b"ok"

    monkeypatch.setattr(path_alias, "_http_probe_alias_resource", fake_probe)
    config.staticGatewayPort = 8080
    with pytest.raises(RecognitionError, match="绝对路径|白屏"):
        verify_alias_live(
            config, "funasr-workbench", entry_html=_ABS_HTML, instance_id="funasr-workbench"
        )


def test_verify_alias_live_plain_html_without_assets_still_passes(config, monkeypatch) -> None:
    from local_webpage_access import path_alias

    html = "<!doctype html><html><body><h1>hi</h1></body></html>"

    def fake_probe(url, *, timeout=3.0, ssl_context=None):  # W08：探活签名新增 ssl_context
        return True, 200, "text/html", html.encode()

    monkeypatch.setattr(path_alias, "_http_probe_alias_resource", fake_probe)
    config.staticGatewayPort = 8080
    verify_alias_live(config, "plain", entry_html=html, instance_id="plain")


def test_maybe_verify_after_start_runs_guard_and_does_not_stamp(
    workspace, registry, config, monkeypatch
) -> None:
    from local_webpage_access import path_alias
    from local_webpage_access.models import InstanceManifest

    manifest = _seed_aliased(workspace, registry)
    iid = manifest.id
    monkeypatch.setattr(
        path_alias,
        "_fetch_entrypoint_html_for_alias_guard",
        lambda **_k: _ABS_HTML,
    )
    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyFakeGW)
    monkeypatch.setattr(
        path_alias,
        "_http_probe_alias_resource",
        lambda *_a, **_k: (True, 200, "text/html", b"<!doctype html>"),
    )
    config.staticGatewayPort = 8080
    with pytest.raises(RecognitionError, match="绝对路径|白屏"):
        maybe_verify_alias_after_start(
            workspace, config, registry, iid, manifest, alias_fragment_preexisting=False
        )
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.aliasLiveVerifiedAt is None
    assert reloaded.aliasGuardResult == "failed(content)"


def test_set_alias_records_skipped_guard_when_html_missing(
    workspace, registry, config, monkeypatch
) -> None:
    from local_webpage_access import path_alias
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.path_alias import set_instance_path_alias

    manifest = _seed_aliased(workspace, registry)
    iid = manifest.id
    # 清掉已有别名，模拟首次设置且探不到 HTML。
    manifest.static.routeMode = "port"
    manifest.static.routeHost = None
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    monkeypatch.setattr(
        path_alias, "_fetch_entrypoint_html_for_alias_guard", lambda **_k: None
    )
    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyFakeGW)
    config.staticGatewayPort = 8080
    result = set_instance_path_alias(
        workspace, config, registry, iid, "funasr-workbench", skip_compat_check=True
    )
    assert result.live_verified is False
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.aliasGuardResult == "skipped(显式跳过)"
    assert reloaded.aliasGuardCheckedAt
    assert reloaded.aliasLiveVerifiedAt is None


# ---- merged from test_bug952_import_alias_guard.py ----

_SOURCE_INDEX = (
    "<!doctype html><html><head>"
    '<script type="module" src="/src/main.ts"></script>'
    "</head><body>app</body></html>"
)
_BUILT_ABSOLUTE_INDEX = (
    "<!doctype html><html><head>"
    '<script type="module" src="/assets/app.js"></script>'
    "</head><body>spa</body></html>"
)


def _write_zip__bug952_import_alias_guard(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    zp = tmp_path / name
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)
    return zp


def _vite_python_files() -> dict[str, str]:
    return {
        "backend/app.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "frontend/index.html": _SOURCE_INDEX,
        "frontend/src/main.ts": "console.log(1)\n",
        "frontend/package.json": json.dumps(
            {
                "name": "web",
                "scripts": {"build": "vite build"},
                "devDependencies": {"vite": "^5.0.0"},
                "dependencies": {"vue": "^3.0.0"},
            }
        ),
        "frontend/package-lock.json": '{"lockfileVersion":3}',
        "frontend/vite.config.ts": (
            "export default { base: process.env.VITE_BASE ?? '/' }\n"
        ),
    }


def test_import_path_alias_allows_vite_source_entry(
    workspace, registry, config, tmp_path, monkeypatch
) -> None:
    """issue #142：全新 clone 只有 frontend/index.html（/src/main.ts），import --path-alias 不得误拦。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.detect_backend",
        lambda self: "caddy",
    )
    zip_path = _write_zip__bug952_import_alias_guard(tmp_path, "workbench.zip", _vite_python_files())
    importer = Importer(workspace, config, registry)
    result = importer.import_zip(zip_path, path_alias="funasr-workbench")
    assert result.manifest.runtime == Runtime.DOCKER_COMPOSE
    assert result.manifest.container is not None
    assert result.manifest.container.routeHost == "funasr-workbench"
    assert result.manifest.buildBaseFromAlias is True
    events = registry.list_events(result.instance_id)
    assert any("别名守卫豁免" in (e.get("message") or "") for e in events)


def test_import_path_alias_rejects_prebuilt_assets_even_with_build_script(
    workspace, registry, config, tmp_path, monkeypatch
) -> None:
    """预构建 /assets/ 入口即使同时有 package.json build，也不得因自动 buildBaseFromAlias 放行。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.detect_backend",
        lambda self: "caddy",
    )
    zip_path = _write_zip__bug952_import_alias_guard(
        tmp_path,
        "prebuilt-with-build.zip",
        {
            "index.html": _BUILT_ABSOLUTE_INDEX,
            "assets/app.js": "console.log(1);",
            "package.json": json.dumps(
                {
                    "name": "prebuilt",
                    "scripts": {"build": "vite build"},
                    "devDependencies": {"vite": "^5.0.0"},
                }
            ),
        },
    )
    importer = Importer(workspace, config, registry)
    with pytest.raises(RecognitionError, match="绝对路径资源|白屏|IMP-023"):
        importer.import_zip(zip_path, path_alias="prebuilt-spa")
    assert not workspace.app_dir("prebuilt-with-build").exists()


def test_import_path_alias_still_rejects_prebuilt_absolute_spa(
    workspace, registry, config, tmp_path, monkeypatch
) -> None:
    """预构建产物已含绝对 /assets/ 时，导入期硬守卫仍拒绝（不能全局取消）。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.detect_backend",
        lambda self: "caddy",
    )
    zip_path = _write_zip__bug952_import_alias_guard(
        tmp_path,
        "spa.zip",
        {
            "index.html": _BUILT_ABSOLUTE_INDEX,
            "assets/app.js": "console.log(1);",
        },
    )
    importer = Importer(workspace, config, registry)
    with pytest.raises(RecognitionError, match="绝对路径资源|白屏|IMP-023"):
        importer.import_zip(zip_path, path_alias="broken-spa")
    assert not workspace.app_dir("spa").exists()


@pytest.mark.parametrize("marker", [
    "<!-- original source: /src/main.ts -->",
    "<p>original source: /src/main.ts</p>",
    '<script>const original = "/src/main.ts";</script>',
    '<img src="/src/main.ts">',
])
def test_prebuilt_source_marker_does_not_bypass_alias_guard(
    workspace, registry, config, tmp_path, monkeypatch, marker
) -> None:
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.detect_backend", lambda self: "caddy"
    )
    files = _vite_python_files()
    files["frontend/index.html"] = marker + _BUILT_ABSOLUTE_INDEX
    files["frontend/assets/app.js"] = "console.log(1)"
    archive = _write_zip__bug952_import_alias_guard(tmp_path, "marker.zip", files)
    with pytest.raises(RecognitionError, match="绝对路径资源|白屏|IMP-023"):
        Importer(workspace, config, registry).import_zip(archive, path_alias="demo")
    assert not workspace.app_dir("marker").exists()


@pytest.mark.parametrize("extra", [
    '<script type="module" src="/assets/app.js"></script>',
    '<link rel="stylesheet" href="/assets/app.css">',
])
def test_source_entry_does_not_exempt_other_absolute_resources(
    workspace, registry, config, tmp_path, monkeypatch, extra
) -> None:
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.detect_backend", lambda self: "caddy"
    )
    files = _vite_python_files()
    files["frontend/index.html"] = _SOURCE_INDEX + extra
    archive = _write_zip__bug952_import_alias_guard(tmp_path, "mixed.zip", files)
    with pytest.raises(RecognitionError, match="绝对路径资源|白屏|IMP-023"):
        Importer(workspace, config, registry).import_zip(archive, path_alias="demo")


def test_source_exemption_requires_existing_source_file(
    workspace, registry, config, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.detect_backend", lambda self: "caddy"
    )
    files = _vite_python_files()
    del files["frontend/src/main.ts"]
    archive = _write_zip__bug952_import_alias_guard(tmp_path, "missing.zip", files)
    with pytest.raises(RecognitionError, match="绝对路径资源|白屏|IMP-023"):
        Importer(workspace, config, registry).import_zip(archive, path_alias="demo")


# ---- merged from test_bug985_alias_base_env.py ----

def test_alias_base_injected_into_all_common_keys() -> None:
    m = manifest__bug985_alias_base_env(
        buildBaseFromAlias=True,
        static=StaticConfig(routeMode="name", routeHost="it-tools"),
    )
    env = effective_build_env(m)
    assert env["VITE_BASE"] == "/it-tools/"
    assert env["BASE_URL"] == "/it-tools/"
    assert env["PUBLIC_URL"] == "/it-tools/"


def test_alias_base_keys_follow_alias_and_root_fallback() -> None:
    m = manifest__bug985_alias_base_env(
        buildBaseFromAlias=True,
        static=StaticConfig(routeMode="name", routeHost="first"),
    )
    assert effective_build_env(m)["BASE_URL"] == "/first/"
    m.static.routeHost = "second"
    assert effective_build_env(m)["BASE_URL"] == "/second/"
    m.static.routeMode = "port"
    env = effective_build_env(m)
    assert env["VITE_BASE"] == env["BASE_URL"] == env["PUBLIC_URL"] == "/"


def test_derived_keys_still_override_manual_and_env_not_mutated() -> None:
    """BUG-640 语义不变：跟随开启时派生值覆盖手动值；manifest.buildEnv 不被改写。"""
    m = manifest__bug985_alias_base_env(
        buildEnv={"CUSTOM": "yes", "VITE_BASE": "/manual/", "BASE_URL": "/manual/"},
        buildBaseFromAlias=True,
        static=StaticConfig(routeMode="name", routeHost="it-tools"),
    )
    env = effective_build_env(m)
    assert env["VITE_BASE"] == env["BASE_URL"] == env["PUBLIC_URL"] == "/it-tools/"
    assert env["CUSTOM"] == "yes"
    assert m.buildEnv == {"CUSTOM": "yes", "VITE_BASE": "/manual/", "BASE_URL": "/manual/"}


def test_follow_disabled_leaves_keys_untouched() -> None:
    m = manifest__bug985_alias_base_env(
        buildEnv={"BASE_URL": "/manual/"},
        static=StaticConfig(routeMode="name", routeHost="it-tools"),
    )
    env = effective_build_env(m)
    assert env["BASE_URL"] == "/manual/"
    assert "VITE_BASE" not in env
    assert "PUBLIC_URL" not in env


# ---- merged from test_bug1013_1014_host_build_alias.py ----

_SOURCE_INDEX__bug1013_1014_host_build_alias = '<!doctype html><script type="module" src="/src/main.ts"></script>'
_BUILT_INDEX = '<!doctype html><script type="module" src="/assets/app.js"></script>'


def _files(revision="v1"):
    return {
        "backend/app.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "backend/requirements.txt": "fastapi\nuvicorn\n",
        "ui/index.html": _SOURCE_INDEX__bug1013_1014_host_build_alias,
        "ui/src/main.ts": f"console.log('{revision}')\n",
        "ui/package.json": json.dumps({"scripts": {"build": "vite build"}}),
        "ui/vite.config.ts": "export default { base: process.env.VITE_BASE ?? '/' }\n",
    }


def _source_case(workspace, registry, config, tmp_path, monkeypatch, source_kind):
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.detect_backend", lambda self: "caddy"
    )
    importer = Importer(workspace, config, registry)
    source = tmp_path / "upstream"
    env = None
    if source_kind == "git":
        env = GitEnv(tmp_path / "git")
        source = env.seed
        (source / "index.html").unlink()
        (source / "about.html").unlink()
    source.mkdir(parents=True, exist_ok=True)

    def write(files):
        for rel, content in files.items():
            path = source / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        if env:
            env.push_commit("ui/src/main.ts", files["ui/src/main.ts"], "更新 Vite 源码")

    write(_files())
    if source_kind == "zip":
        imported = importer.import_zip(_write_zip__bug952_import_alias_guard(tmp_path, "old.zip", _files()), path_alias="demo")
    elif source_kind == "folder":
        imported = importer.import_from_dir(source, path_alias="demo")
    else:
        imported = importer.import_from_git(
            "https://github.com/acme/workbench", path_alias="demo", clone_url=str(env.remote)
        )
    iid = imported.instance_id
    assert imported.manifest.runtime == Runtime.DOCKER_COMPOSE
    assert imported.manifest.entry.build is None

    def update(files):
        write(files)
        if source_kind == "zip":
            return importer.update_zip(_write_zip__bug952_import_alias_guard(tmp_path, "new.zip", files), iid, restart=False)
        if source_kind == "folder":
            return importer.update_from_dir(iid, restart=False)
        return importer.update_from_git(iid, clone_url=str(env.remote), restart=False)

    return iid, write, update, env


@pytest.mark.parametrize("source_kind", ["zip", "folder", "git"])
@pytest.mark.parametrize("command_field", ["hostBuild", "preSync"])
@pytest.mark.parametrize("base_mode", ["follow", "manual"])
def test_host_build_alias_update_allows_proven_vite_source(
    workspace, registry, config, tmp_path, monkeypatch, source_kind, command_field, base_mode
):
    iid, _, update, _ = _source_case(
        workspace, registry, config, tmp_path, monkeypatch, source_kind
    )
    changes = {
        command_field: "cd ui && npm ci && npm run build:pack",
        "buildBaseFromAlias": base_mode == "follow",
        "buildEnv": {"VITE_BASE": "/demo/"} if base_mode == "manual" else None,
    }
    update_instance_settings(workspace, registry, iid, changes)

    result = update(_files("v2"))

    assert not result.skipped
    assert "v2" in (workspace.app_current(iid) / "ui/src/main.ts").read_text()
    actual = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert actual.entry.build is None
    assert getattr(actual, command_field) == changes[command_field]
    assert actual.hostBuildPending is True
    assert any("别名守卫豁免" in e["message"] for e in registry.list_events(iid))


@pytest.mark.parametrize(
    "boundary",
    [
        "no-command",
        "wrong-base",
        "no-base",
        "prebuilt",
        "missing-module",
        "mixed-assets",
        "fake-source",
    ],
)
def test_host_build_does_not_bypass_unproven_or_broken_alias_input(
    workspace, registry, config, tmp_path, monkeypatch, boundary
):
    iid, _, update, _ = _source_case(workspace, registry, config, tmp_path, monkeypatch, "zip")
    changes = {"hostBuild": "cd ui && npm run build", "buildBaseFromAlias": True}
    files = _files("v2")
    if boundary == "no-command":
        changes["hostBuild"] = None
    elif boundary in {"wrong-base", "no-base"}:
        changes.update(
            buildBaseFromAlias=False,
            buildEnv={"VITE_BASE": "/wrong/"} if boundary == "wrong-base" else None,
        )
    elif boundary == "prebuilt":
        files["ui/index.html"] = _BUILT_INDEX
        files["ui/assets/app.js"] = "console.log('built')"
    elif boundary == "missing-module":
        files.pop("ui/src/main.ts")
    elif boundary == "mixed-assets":
        files["ui/index.html"] += '<link rel="stylesheet" href="/assets/app.css">'
        files["ui/assets/app.css"] = "body{}"
    else:
        files["ui/index.html"] = "<p>/src/main.ts</p>" + _BUILT_INDEX
        files["ui/assets/app.js"] = "console.log('built')"
    update_instance_settings(workspace, registry, iid, changes)
    before = workspace.app_manifest_path(iid).read_bytes()

    with pytest.raises(ZipImportError, match="别名守卫"):
        update(files)

    assert workspace.app_manifest_path(iid).read_bytes() == before
    assert "v1" in (workspace.app_current(iid) / "ui/src/main.ts").read_text()


@pytest.mark.parametrize("source_kind", ["folder", "git"])
@pytest.mark.parametrize("ignore_guard", [False, True])
def test_rebuild_sync_propagates_explicit_guard_choice_to_real_importer(
    workspace, registry, config, tmp_path, monkeypatch, source_kind, ignore_guard
):
    iid, write, _, env = _source_case(
        workspace, registry, config, tmp_path, monkeypatch, source_kind
    )
    update_instance_settings(workspace, registry, iid, {"hostBuild": "cd ui && npm run build"})
    files = _files("v2")
    files["ui/index.html"] = _BUILT_INDEX
    files["ui/assets/app.js"] = "console.log('new built output')"
    write(files)
    if env:
        original = Importer.update_from_git

        def local_git(self, instance_id, **kwargs):
            return original(self, instance_id, clone_url=str(env.remote), **kwargs)

        monkeypatch.setattr(Importer, "update_from_git", local_git)
    monkeypatch.setattr(
        "local_webpage_access.cli.lifecycle.open_workspace_registry",
        lambda: (workspace, config, registry),
    )
    monkeypatch.setattr(registry, "close", lambda: None)
    rebuilt = []

    def rebuild(ws, cfg, reg, instance_id, **kwargs):
        rebuilt.append(kwargs)
        return InstanceManifest.load(ws.app_manifest_path(instance_id))

    monkeypatch.setattr("local_webpage_access.lifecycle.rebuild_instance", rebuild)
    from local_webpage_access.cli import app

    args = ["rebuild", iid, "--sync"]
    if ignore_guard:
        args.append("--ignore-alias-guard")
    result = CliRunner().invoke(app, args)

    assert result.exit_code == (0 if ignore_guard else 1), result.output
    if ignore_guard:
        assert len(rebuilt) == 1
        assert rebuilt[0]["ignore_alias_guard"] is True
        assert rebuilt[0]["host_build"] is True
        assert (workspace.app_current(iid) / "ui/index.html").read_text() == _BUILT_INDEX
        assert any("--ignore-alias-guard 越过" in e["message"] for e in registry.list_events(iid))
    else:
        assert rebuilt == []
        assert (workspace.app_current(iid) / "ui/index.html").read_text() == _SOURCE_INDEX__bug1013_1014_host_build_alias


# ---- merged from test_bug678_683.py ----

_GOOD_HTML = "<!doctype html><html><body><h1>ok</h1></body></html>"


def test_verify_alias_live_uses_alias_http_body_not_entry_html(config, monkeypatch) -> None:
    """BUG-678：别名实际返回坏 HTML 时，不得因传入的直达 HTML 而通过。"""
    from local_webpage_access import path_alias

    def fake_probe(url, *, timeout=3.0, ssl_context=None):  # W08：探活签名新增 ssl_context
        if url.rstrip("/").endswith("funasr-workbench"):
            return True, 200, "text/html", ("<!doctype html>" + _ABS_HTML).encode()
        return True, 200, "application/javascript", b"ok"

    monkeypatch.setattr(path_alias, "_http_probe_alias_resource", fake_probe)
    config.staticGatewayPort = 8080
    with pytest.raises(RecognitionError, match="绝对路径|白屏"):
        verify_alias_live(
            config,
            "funasr-workbench",
            entry_html=_GOOD_HTML,
            instance_id="funasr-workbench",
        )


def test_restart_records_alias_guard_result(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-679：restart 必须跑守卫并写入本次 aliasGuardResult。"""
    from local_webpage_access import lifecycle, path_alias
    from local_webpage_access.models import InstanceManifest

    manifest = _seed_aliased(workspace, registry)
    iid = manifest.id
    manifest.aliasGuardResult = "passed"
    manifest.aliasLiveVerifiedAt = "2026-09-15T00:00:00+08:00"
    manifest.aliasLiveVerifiedFor = iid
    manifest.save(workspace.app_manifest_path(iid))

    monkeypatch.setattr("local_webpage_access.hosting.stop_instance", lambda *a, **k: None)

    def fake_host(*a, **k):
        return InstanceManifest.load(workspace.app_manifest_path(iid))

    monkeypatch.setattr("local_webpage_access.hosting.host_instance", fake_host)
    monkeypatch.setattr(lifecycle, "_sync_alias_port", lambda *a, **k: False)
    monkeypatch.setattr(path_alias, "StaticGateway", path_alias.StaticGateway)
    from tests.scripts.test_alias_fragment_rewrite import _CaddyFakeGW

    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyFakeGW)
    monkeypatch.setattr(
        path_alias, "_fetch_entrypoint_html_for_alias_guard", lambda **_k: _ABS_HTML
    )
    monkeypatch.setattr(
        path_alias,
        "_http_probe_alias_resource",
        lambda *_a, **_k: (True, 200, "text/html", ("<!doctype html>" + _ABS_HTML).encode()),
    )
    config.staticGatewayPort = 8080
    restarted = lifecycle.restart_instance(workspace, config, registry, iid)
    reloaded = InstanceManifest.load(workspace.app_manifest_path(restarted.id))
    assert reloaded.aliasGuardResult == "failed(content)"
    assert reloaded.static is not None
    assert reloaded.static.routeHost == iid


def test_rebuild_caddy_aliases_records_guard(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-679：网关切换重建别名后必须记录本次守卫结果。"""
    from local_webpage_access import gateway_switch, path_alias
    from local_webpage_access.models import InstanceManifest
    from tests.scripts.test_alias_fragment_rewrite import _CaddyFakeGW

    manifest = _seed_aliased(workspace, registry)
    iid = manifest.id
    manifest.aliasGuardResult = "passed"
    manifest.save(workspace.app_manifest_path(iid))
    gw = _CaddyFakeGW(workspace, config)
    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyFakeGW)
    monkeypatch.setattr(
        path_alias, "_fetch_entrypoint_html_for_alias_guard", lambda **_k: _ABS_HTML
    )
    monkeypatch.setattr(
        path_alias,
        "_http_probe_alias_resource",
        lambda *_a, **_k: (True, 200, "text/html", ("<!doctype html>" + _ABS_HTML).encode()),
    )
    config.staticGatewayPort = 8080
    rebuilt = gateway_switch._rebuild_caddy_aliases(workspace, registry, gw)
    assert iid in rebuilt
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.aliasGuardResult == "failed(content)"


def test_build_env_rejects_managed_host_port(workspace, registry) -> None:
    """BUG-680：不得用 buildEnv 改写 LWA 分配的 HOST_PORT。"""
    from local_webpage_access.instance_settings import update_instance_settings

    _seed_python_container__bug678_683(workspace, registry)
    with pytest.raises(ValueError, match="HOST_PORT"):
        update_instance_settings(
            workspace, registry, "funasr", {"buildEnv": {"HOST_PORT": "19999"}}
        )


def test_build_env_does_not_override_allocated_port_in_env(workspace, registry) -> None:
    """BUG-680：即使 manifest 带上 HOST_PORT，.env 仍用 LWA 分配端口。"""
    from local_webpage_access.compose import generate_env
    from local_webpage_access.models import InstanceManifest

    _seed_python_container__bug678_683(workspace, registry)
    path = workspace.app_manifest_path("funasr")
    manifest = InstanceManifest.load(path)
    manifest.buildEnv = {"HOST_PORT": "19999", "VITE_BASE": "/funasr/"}
    manifest.save(path)
    env = generate_env(manifest, workspace, host_port=18006).read_text(encoding="utf-8")
    assert "HOST_PORT=18006" in env
    assert "HOST_PORT=19999" not in env
    assert "VITE_BASE=" not in env


def _compose_published_port(compose_dir: Path, *, env: dict[str, str] | None = None) -> int:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("需要 docker compose 解析最终端口")
    cmd_env = {**os.environ, **(env or {})}
    for key in ("HOST_PORT", "INTERNAL_PORT", "MEMORY_LIMIT", "CPU_LIMIT"):
        if not env or key not in env:
            cmd_env.pop(key, None)
    proc = subprocess.run(
        [docker, "compose", "-f", "compose.yaml", "config", "--format", "json"],
        cwd=compose_dir,
        capture_output=True,
        text=True,
        env=cmd_env,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"docker compose config 不可用：{proc.stderr[-300:]}")
    data = json.loads(proc.stdout)
    service = next(iter(data["services"].values()))
    published = service["ports"][0]["published"]
    return int(published)


def test_compose_config_keeps_allocated_host_port(workspace, registry) -> None:
    """BUG-680：Compose 最终解析端口等于 LWA 分配值。"""
    from local_webpage_access.compose import generate_compose, generate_env
    from local_webpage_access.models import InstanceManifest

    _seed_python_container__bug678_683(workspace, registry)
    path = workspace.app_manifest_path("funasr")
    manifest = InstanceManifest.load(path)
    manifest.buildEnv = {"HOST_PORT": "19999", "VITE_BASE": "/funasr/"}
    manifest.save(path)
    generate_compose(manifest, workspace, host_port=18006)
    generate_env(manifest, workspace, host_port=18006)
    published = _compose_published_port(workspace.app_dir("funasr") / "docker")
    assert published == 18006


def test_build_args_literal_survives_host_env_and_dollar(workspace, registry, monkeypatch) -> None:
    """BUG-681：构建参数按 manifest 字面值渲染，不受宿主同名变量与 $ 二次展开影响。"""
    from local_webpage_access.compose import generate_compose, generate_env
    from local_webpage_access.instance_settings import update_instance_settings
    from local_webpage_access.models import InstanceManifest

    _seed_python_container__bug678_683(workspace, registry)
    update_instance_settings(
        workspace,
        registry,
        "funasr",
        {"buildEnv": {"VITE_BASE": "/right/", "FLAG": "prefix$LWA_REVIEW_MISSING"}},
    )
    manifest = InstanceManifest.load(workspace.app_manifest_path("funasr"))
    compose_path = generate_compose(manifest, workspace, host_port=18006)
    generate_env(manifest, workspace, host_port=18006)
    text = compose_path.read_text(encoding="utf-8")
    assert "${VITE_BASE}" not in text
    assert "/right/" in text
    assert "$$LWA_REVIEW_MISSING" in text or "prefix$LWA_REVIEW_MISSING" in text

    docker = shutil.which("docker")
    if docker is None:
        return
    proc = subprocess.run(
        [docker, "compose", "-f", "compose.yaml", "config", "--format", "json"],
        cwd=workspace.app_dir("funasr") / "docker",
        capture_output=True,
        text=True,
        env={**os.environ, "VITE_BASE": "/wrong/", "LWA_REVIEW_MISSING": "SHOULD_NOT_EXPAND"},
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"docker compose config 不可用：{proc.stderr[-300:]}")
    data = json.loads(proc.stdout)
    service = next(iter(data["services"].values()))
    args = service["build"]["args"]
    assert args["VITE_BASE"] == "/right/"
    # Compose v5 的 config JSON 会把字面 $ 再写成 $$；实际值仍是单美元。
    flag = str(args["FLAG"]).replace("$$", "$")
    assert flag == "prefix$LWA_REVIEW_MISSING"
    assert "SHOULD_NOT_EXPAND" not in str(args["FLAG"])


def test_classify_success_registry_then_apt_is_apt() -> None:
    """BUG-682：成功拉取 registry token 后的 apt 失败不得判 registry。"""
    text = (
        "#5 [auth] library/python:pull token for registry-1.docker.io\n"
        "#5 DONE 0.1s\n"
        "#8 213.6 Err:4 http://mirrors.aliyun.com/debian trixie/main arm64 Packages\n"
        "#8 ERROR: process \"/bin/sh -c apt-get install\" did not complete successfully\n"
        "E: Unable to fetch some archives, maybe run apt-get update\n"
        "failed to solve: process did not complete successfully\n"
    )
    hint = classify_build_failure(text)
    assert hint is not None
    assert hint.kind == "apt"


def test_classify_success_registry_then_disk_is_disk() -> None:
    """BUG-682：成功 registry 日志后的磁盘错误按 disk 归因。"""
    text = (
        "#5 [auth] library/python:pull token for registry-1.docker.io\n"
        "#5 DONE\n"
        "#8 ERROR: write /var/cache/apt: No space left on device\n"
        "failed to solve: No space left on device\n"
    )
    hint = classify_build_failure(text)
    assert hint is not None
    assert hint.kind == "disk"


def test_python_vite_hint_does_not_recommend_entry_build(workspace, registry) -> None:
    """BUG-683：Python 容器不得建议改 entry.build；须说明预编译产物与 buildHooks。"""
    from local_webpage_access.errors import RecognitionError
    from local_webpage_access.path_alias import _append_lwa_build_hint

    manifest = _seed_python_container__bug678_683(workspace, registry)
    manifest.stack = ["fastapi", "vite"]
    exc = RecognitionError("入口 HTML 含未带别名前缀的加载型绝对路径资源")
    hinted = _append_lwa_build_hint(exc, manifest, "funasr")
    assert "entry.build" not in hinted.message
    assert "buildHooks" in hinted.message
    assert "预编译" in hinted.message or "不会改写" in hinted.message


def test_python_frontend_build_step_uses_vite_base(workspace, registry) -> None:
    """BUG-683：存在 frontend/ 时 Dockerfile 必须执行前端构建并消费 VITE_BASE。"""
    from local_webpage_access.dockerfile_templates import generate_dockerfile
    from local_webpage_access.instance_settings import update_instance_settings
    from local_webpage_access.models import InstanceManifest

    _seed_python_container__bug678_683(workspace, registry)
    frontend = workspace.app_current("funasr") / "frontend"
    frontend.mkdir()
    (frontend / "package.json").write_text(
        '{"scripts":{"build":"node build.mjs"}}', encoding="utf-8"
    )
    # BUG-684：npm ci 需要 npm 锁文件；契约完整才自动构建。
    (frontend / "package-lock.json").write_text('{"lockfileVersion":3}', encoding="utf-8")
    (frontend / "build.mjs").write_text(
        "const fs=require('fs');const path=require('path');\n"
        "const base=process.env.VITE_BASE||'/';\n"
        "const out=path.join('..','backend','static');\n"
        "fs.mkdirSync(out,{recursive:true});\n"
        "fs.writeFileSync(path.join(out,'index.html'),"
        "`<script src=\"${base}assets/app.js\"></script>`);\n"
        "fs.mkdirSync(path.join(out,'assets'),{recursive:true});\n"
        "fs.writeFileSync(path.join(out,'assets','app.js'),'console.log(1)');\n",
        encoding="utf-8",
    )
    update_instance_settings(
        workspace, registry, "funasr", {"buildEnv": {"VITE_BASE": "/funasr/"}}
    )
    manifest = InstanceManifest.load(workspace.app_manifest_path("funasr"))
    docker = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "frontend" in docker
    assert "npm run build" in docker
    assert "VITE_BASE" in docker


def test_frontend_source_build_alias_assets_e2e(monkeypatch) -> None:
    """端到端：源码构建产出带别名前缀的 HTML/JS，活验证探针可达。"""
    import tempfile

    from local_webpage_access import path_alias
    from local_webpage_access.config import Config

    tmp = Path(tempfile.mkdtemp())
    frontend = tmp / "frontend"
    frontend.mkdir()
    backend_static = tmp / "backend" / "static"
    (frontend / "build.cjs").write_text(
        "const fs=require('fs');const path=require('path');\n"
        "const base=process.env.VITE_BASE||'/';\n"
        "const out=path.join('..','backend','static');\n"
        "fs.mkdirSync(path.join(out,'assets'),{recursive:true});\n"
        "fs.writeFileSync(path.join(out,'index.html'),"
        "`<!doctype html><script src=\"${base}assets/app.js\"></script>`);\n"
        "fs.writeFileSync(path.join(out,'assets','app.js'),'export default 1');\n",
        encoding="utf-8",
    )
    env = {**os.environ, "VITE_BASE": "/funasr/"}
    proc = subprocess.run(
        ["node", "build.cjs"], cwd=frontend, env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    html = (backend_static / "index.html").read_text(encoding="utf-8")
    js = (backend_static / "assets" / "app.js").read_bytes()
    assert "/funasr/assets/app.js" in html
    assert b"export default 1" in js

    def fake_probe(url, *, timeout=3.0, ssl_context=None):  # W08：探活签名新增 ssl_context
        if url.rstrip("/").endswith("funasr"):
            return True, 200, "text/html", html.encode()
        if url.endswith("/funasr/assets/app.js"):
            return True, 200, "application/javascript", js
        return False, 404, None, b""

    monkeypatch.setattr(path_alias, "_http_probe_alias_resource", fake_probe)
    cfg = Config()
    cfg.staticGatewayPort = 8080
    verify_alias_live(cfg, "funasr", entry_html=None, instance_id="funasr")


# ---- BUG-684：前端自动构建契约门禁 ----


def _render_python_frontend(
    workspace, registry, *, lock: str | None, build_script: str | None = "node build.mjs"
) -> str:
    from local_webpage_access.dockerfile_templates import generate_dockerfile
    from local_webpage_access.models import InstanceManifest

    _seed_python_container__bug678_683(workspace, registry)
    frontend = workspace.app_current("funasr") / "frontend"
    frontend.mkdir(parents=True, exist_ok=True)
    pkg = {"scripts": {"build": build_script}} if build_script else {"name": "x"}
    (frontend / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    if lock:
        (frontend / lock).write_text("{}", encoding="utf-8")
    manifest = InstanceManifest.load(workspace.app_manifest_path("funasr"))
    return generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")


@pytest.mark.parametrize("lock", [None, "pnpm-lock.yaml", "yarn.lock"])
def test_python_frontend_auto_build_skipped_without_npm_contract(
    workspace, registry, lock
) -> None:
    """BUG-684：无 npm 锁文件 / pnpm·yarn 项目不得强制 npm ci（无锁必失败）。"""
    docker = _render_python_frontend(workspace, registry, lock=lock)
    assert "前端自动构建跳过" in docker
    assert "RUN npm ci" not in docker


def test_python_frontend_auto_build_skipped_without_build_script(
    workspace, registry
) -> None:
    """BUG-684：无 build 脚本的 frontend 只作为静态依赖，不自动构建。"""
    docker = _render_python_frontend(
        workspace, registry, lock="package-lock.json", build_script=None
    )
    assert "前端自动构建跳过" in docker
    assert "无 build 脚本" in docker
    assert "npm ci" not in docker


def test_python_frontend_auto_build_accepts_npm_shrinkwrap(workspace, registry) -> None:
    """BUG-684：npm-shrinkwrap.json 同为 npm 锁文件，契约完整则构建。"""
    docker = _render_python_frontend(workspace, registry, lock="npm-shrinkwrap.json")
    assert "RUN npm ci" in docker
    assert "npm run build" in docker


# ---- BUG-685：Python 提示的别名跟随迁移顺序 ----


def test_python_vite_hint_follow_alias_migration_order(workspace, registry) -> None:
    """BUG-685：开跟随时手动 VITE_BASE 被覆盖，提示须先关跟随再设 base。"""
    from local_webpage_access.instance_settings import effective_build_env
    from local_webpage_access.path_alias import _append_lwa_build_hint

    manifest = _seed_python_container__bug678_683(workspace, registry)
    manifest.stack = ["fastapi", "vite"]
    manifest.buildBaseFromAlias = True
    manifest.buildEnv = {"VITE_BASE": "/new/"}
    # 陷阱实证：当前无别名时跟随把 effective VITE_BASE 覆盖为 /。
    assert effective_build_env(manifest)["VITE_BASE"] == "/"
    exc = RecognitionError("入口 HTML 含未带别名前缀的加载型绝对路径资源")
    msg = _append_lwa_build_hint(exc, manifest, "target").message
    assert "--no-follow-alias-base" in msg
    assert "被当前别名或 / 覆盖" in msg
    assert msg.index("--no-follow-alias-base") < msg.index("lwa rebuild")
    assert msg.index("lwa rebuild") < msg.index("--follow-alias-base")


def test_python_vite_hint_without_follow_keeps_short_steps(workspace, registry) -> None:
    """BUG-685：未开跟随时保持短指引，不引入多余迁移步骤。"""
    from local_webpage_access.path_alias import _append_lwa_build_hint

    manifest = _seed_python_container__bug678_683(workspace, registry)
    manifest.stack = ["fastapi", "vite"]
    exc = RecognitionError("入口 HTML 含未带别名前缀的加载型绝对路径资源")
    msg = _append_lwa_build_hint(exc, manifest, "target").message
    assert "--build-env VITE_BASE=/target/" in msg
    assert "--no-follow-alias-base" not in msg


# ---- BUG-686：切 builtin 记录本次守卫结果 ----


def test_enable_running_builtin_records_skipped_guard(
    workspace, registry, config
) -> None:
    """BUG-686：Caddy→builtin 后不得沿用旧 passed；记 skipped + 本次时间。"""
    from local_webpage_access import gateway_switch
    from local_webpage_access.models import InstanceManifest

    manifest = _seed_aliased(workspace, registry)
    iid = manifest.id
    old_checked = "2026-09-01T00:00:00+08:00"
    manifest.aliasGuardResult = "passed"
    manifest.aliasGuardCheckedAt = old_checked
    manifest.save(workspace.app_manifest_path(iid))

    class _FakeBuiltinGW:
        def __init__(self) -> None:
            self.enabled: list[tuple[str, int, str | None]] = []

        def enable(
            self, iid_, port, public, *, wait_health=True, alias=None, spa_fallback=False
        ) -> None:
            self.enabled.append((iid_, port, alias))

    gw = _FakeBuiltinGW()
    enabled = gateway_switch._enable_running_builtin(workspace, config, registry, gw)
    assert iid in enabled
    assert gw.enabled and gw.enabled[0][2] == iid
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.aliasGuardResult == "skipped(非 Caddy 后端)"
    assert reloaded.aliasGuardCheckedAt not in (None, old_checked)


# ---- BUG-687：失败特征位于 ERROR 行之前 ----


def test_classify_killed_before_error_is_killed_uncertain() -> None:
    """BUG-687（复核复现）：Killed 在同步骤 ERROR 前不得被截掉。"""
    text = (
        "#8 1.0 /bin/sh: 1: Killed\n"
        '#8 ERROR: process "/bin/sh -c npm run build" did not complete successfully:'
        " exit code: 137\n"
        'failed to solve: process "/bin/sh -c npm run build" did not complete'
        " successfully: exit code: 137\n"
    )
    hint = classify_build_failure(text)
    assert hint is not None
    assert hint.kind == "killed"
    assert hint.confidence == "uncertain"
    assert "Killed" in (hint.evidence or "")


def test_classify_feature_before_error_still_matched() -> None:
    """BUG-687：oom / disk / apt 特征位于 ERROR 前同样归因正确。"""
    oom = (
        "#8 5.5 /bin/sh: 1: cannot allocate memory\n"
        "#8 ERROR: process did not complete successfully: exit code: 1\n"
        "failed to solve: process did not complete successfully\n"
    )
    assert classify_build_failure(oom).kind == "oom"
    disk = (
        "#8 9.9 write build/index.js: No space left on device\n"
        "#8 ERROR: process did not complete successfully: exit code: 1\n"
        "failed to solve: process did not complete successfully\n"
    )
    assert classify_build_failure(disk).kind == "disk"
    apt = (
        "#8 213.6 Err:4 http://mirrors.aliyun.com/debian trixie/main arm64 Packages\n"
        "#8 ERROR: process \"/bin/sh -c apt-get install\" did not complete successfully\n"
        "failed to solve: process did not complete successfully\n"
    )
    assert classify_build_failure(apt).kind == "apt"


def test_failure_region_excludes_other_step_registry_noise() -> None:
    """BUG-682 回归：仅保留失败步骤前文，其它步骤的 registry 日志仍被排除。"""
    from local_webpage_access.build_diagnostics import _failure_region

    blob = (
        "#5 [auth] library/python:pull token for registry-1.docker.io\n"
        "#5 DONE 0.1s\n"
        "#8 1.0 /bin/sh: 1: Killed\n"
        "#8 ERROR: process failed: exit code: 137\n"
        "failed to solve: process failed\n"
    )
    region = _failure_region(blob)
    assert "Killed" in region
    assert "registry-1.docker.io" not in region
