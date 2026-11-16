"""issue #21 回归：liveness/活验证失败回滚不得丢失容器路径别名。

事故链路（2026-08-30，实例 prd-review-v0.35，V0.8.7）：
``lwa import --update`` → rebuild 探针失败 → 后续 start 的
``maybe_verify_alias_after_start`` 活验证失败（应用慢启动 / 入口临时 5xx /
根绝对资源）→ 旧代码把**已验证过**的别名当 deferred 别名清除
（``_rollback_deferred_alias_after_failed_live_verify``）：
``routeMode`` 重置 port、``routeHost`` 清空、别名片段删除、主 Caddyfile
不再 import——入口静默失效，且网关对未命中前缀返回 200 空体难以定位。

修复口径：
1. 已验证别名（``aliasLiveVerifiedFor`` 标记）或片段在本轮 start 前已在盘
   （存量实例旁证）→ 活验证失败仅警告 + 事件，保留别名与片段，不抛错；
2. deferred 别名（从未验证、无标记、片段系本轮生成）→ 维持 BUG-586
   清除行为（导入期设置的坏别名不得残留）；
3. 统一入口块加 ``respond 404`` 兜底，未命中别名路由不再返回空 200。
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from local_webpage_access.config import Config
from local_webpage_access.errors import RecognitionError
from local_webpage_access.importer import Importer
from local_webpage_access.models import (
    DesiredState,
    InstanceManifest,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.static_gateway import StaticGateway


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
