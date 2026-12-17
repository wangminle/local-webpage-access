"""W08 独立复核后的补充修复回归（第二位修复方）。

覆盖两处对方轮次未钉住的残留：
* 空必需监听时，无法归属的撤回/监听失败与未识别状态值不得洗白成 ok；
* 带别名的私网入口在 manifest 确有别名时只探测一次（对方用例的清单没有别名，
  路由探测分支未执行，钉不住重复探测）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from local_webpage_access import access as access_mod
from local_webpage_access.access import UrlProbe, _review_instance
from local_webpage_access.config import load_config, new_workspace_config_text
from local_webpage_access.models import (
    DesiredState,
    InstanceManifest,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
    StaticConfig,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_routes import compile_route_plan
from local_webpage_access.visibility_status import (
    _normalize_listener_result,
    _scope_required_listener_evidence,
)
from local_webpage_access.visibility_store import ensure_instance_identity


@pytest.fixture(autouse=True)
def host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host"))


def _scope(raw_result, plan):
    evidence = _normalize_listener_result(raw_result, plan)
    return _scope_required_listener_evidence(evidence, plan)


def test_empty_required_missing_with_text_token_stays_missing() -> None:
    """核验器明确报 missing 却只给出文字说明时，不能当作“缺的都是残留端点”。"""
    empty = compile_route_plan("ws", [])
    scoped = _scope({"status": "missing"}, empty)
    assert scoped["status"] == "missing"
    assert scoped["missing"]


def test_empty_required_residual_endpoint_missing_is_ok() -> None:
    """缺失项是可解析的非必需端点（应关闭的残留入口）时，全局监听仍算健康。"""
    empty = compile_route_plan("ws", [])
    scoped = _scope(["127.0.0.1:42000"], empty)
    assert scoped["status"] == "ok"
    assert scoped["missing"] == []


@pytest.mark.parametrize("raw_status", ["weird", False, ""])
def test_empty_required_unrecognized_status_is_unknown(raw_status) -> None:
    """未识别的状态值只能落到 unknown，绝不能落成 ok。"""
    empty = compile_route_plan("ws", [])
    evidence = {
        "available": True,
        "status": raw_status,
        "missing": [],
        "error": "",
        "endpoints": {},
    }
    scoped = _scope_required_listener_evidence(evidence, empty)
    assert scoped["status"] == "unknown"


def _seed_alias_instance(reg: Registry, ws: Workspace, iid: str, *, host_port: int, alias: str) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(
            hostPort=host_port,
            enabled=True,
            routeMode="name",
            routeHost=alias,
        ),
        desiredState=DesiredState.RUNNING,
        status=Status.RUNNING,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=["lan"])


def test_alias_private_entry_probed_once_with_alias_manifest(tmp_path: Path, monkeypatch) -> None:
    """清单里确有别名时，LAN 探测与别名入口探测指向同一地址，只应请求一次。"""
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed_alias_instance(reg, ws, "demo", host_port=21001, alias="demo")
        row = reg.get_instance("demo")
        calls: list[str] = []

        def fake_get(url: str, **_kwargs) -> UrlProbe:
            calls.append(url)
            return UrlProbe(url=url, status_code=200, content_length=1, ok=True)

        monkeypatch.setattr(access_mod, "_http_get", fake_get)
        monkeypatch.setattr(access_mod, "_fetch_text", lambda *_a, **_k: None)
        monkeypatch.setattr(access_mod, "_fill_port_listener", lambda *_a: None)
        url = "http://192.168.1.10:8080/demo/"
        report = _review_instance(
            ws,
            config,
            reg,
            row,
            None,
            None,
            "caddy",
            visibility_model=True,
            visibility_entry={
                "recommendedUrls": [
                    {
                        "kind": "private-lan",
                        "url": url,
                        "note": "仅别名路径 /demo/ 可用，根路径 / 返回 404",
                    }
                ]
            },
            visibility_snapshot={},
        )
        assert report.lan_url == url and report.route_url == url
        assert calls.count(url) == 1, calls
        # LAN 探测结果复用别名入口那一次，报告字段不缺。
        assert report.lan_probe is report.route_probe
        assert report.lan_probe is not None and report.lan_probe.ok
    finally:
        reg.close()
