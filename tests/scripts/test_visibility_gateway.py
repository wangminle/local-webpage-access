"""W04.01–W04.06：确定性路由清单、分面渲染、应用核实与回滚测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from local_webpage_access.config import Config, PortPool, new_workspace_config_text
from local_webpage_access.paths import Workspace
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.visibility_apply import (
    GatewayApplyError,
    apply_route_plan,
    read_apply_state,
    runtime_config_matches,
)
from local_webpage_access.visibility_policy import default_workspace_visibility
from local_webpage_access.visibility_routes import (
    RouteConflictError,
    RoutePlan,
    compile_route_plan,
    compile_workspace_plan,
    load_route_manifest,
    render_management_routes,
    render_plan_config,
    render_private_routes,
    render_public_routes,
    write_route_manifest,
)


def _entry(entry_id: str, **overrides) -> dict:
    base = dict(
        entry_id=entry_id,
        workspace_id="ws-1",
        scope="private",
        access_mode="lan",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=8080,
        protocol="http",
        upstream_host="127.0.0.1",
        upstream_port=21001,
        instance_id="app-a",
        instance_identity="id-a",
        policy_revision=1,
        route_version=1,
        aliases=("one",),
    )
    base.update(overrides)
    return base


class FakeGateway:
    def __init__(self, root: Path, *, owner: str | None = None) -> None:
        self.ws = Workspace(root)
        self.owner = owner or {
            "owner": "lwa_service_user",
            "workspace_match": True,
            "admin_alive": True,
            "pid": None,
            "process_user": "tester",
        }
        self.config = Config(
            staticGateway="caddy",
            portPool=PortPool(start=22000, end=22050),
            visibility=default_workspace_visibility(),
        )
        self.main_config_path = lambda: self.ws.static_gateway / "Caddyfile"
        self._main = self.main_config_path()
        self.reloads: list[str] = []

    def detect_backend(self) -> str:
        return "caddy"

    def inspect_caddy_owner(self) -> dict:
        return dict(self.owner)

    def _admin_base_url(self) -> str:
        return "http://127.0.0.1:19999"


def _current_runtime(gw: FakeGateway) -> dict[str, str]:
    text = gw._main.read_text(encoding="utf-8")
    marker = "# visibility-plan:"
    for line in text.splitlines():
        if line.startswith(marker):
            return {"digest": line.removeprefix(marker).strip()}
    return {}


def _runtime_with_first(gw: FakeGateway, first: dict[str, str]):
    calls = {"n": 0}

    def load() -> dict[str, str]:
        calls["n"] += 1
        if calls["n"] == 1:
            return first
        return _current_runtime(gw)

    return load


def _plan_with(entries: list[dict]) -> RoutePlan:
    return compile_route_plan("ws-1", entries)


def test_route_plan_is_deterministic_and_order_independent() -> None:
    a = _entry("app-a", aliases=("alpha", "beta"))
    b = _entry(
        "app-b",
        instance_id="app-b",
        instance_identity="id-b",
        upstream_port=21002,
        aliases=("gamma",),
        route_version=2,
    )
    plan1 = compile_route_plan("ws-1", [a, b])
    plan2 = compile_route_plan("ws-1", [b, a])
    assert plan1.digest() == plan2.digest()
    assert [r.entry_id for r in plan1.routes] == [r.entry_id for r in plan2.routes]
    assert plan1.to_dict() == plan2.to_dict()
    assert RoutePlan.from_dict(plan1.to_dict()).digest() == plan1.digest()


def test_route_conflicts_and_scope_isolation_render() -> None:
    private = _entry("app-a", aliases=("foo",))
    public = _entry(
        "public-a",
        scope="public",
        access_mode="loopback",
        listen_host="127.0.0.1",
        listen_port=41000,
        aliases=(),
        instance_id="app-a",
    )
    plan = _plan_with([private, public])
    assert render_private_routes(plan) == render_private_routes(plan)
    private_text = "\n".join(render_private_routes(plan))
    public_text = "\n".join(render_public_routes(plan))
    management_text = "\n".join(
        render_management_routes(
            _plan_with(
                [
                    _entry(
                        "management",
                        scope="management",
                        access_mode="lan",
                        listen_host="192.168.1.10",
                        listen_port=9443,
                        upstream_port=17800,
                        allowed_sources=("192.168.1.0/24",),
                        instance_id=None,
                        instance_identity=None,
                        aliases=(),
                    )
                ]
            )
        )
    )
    assert "handle_path /foo/*" in private_text
    assert "/foo/*" not in public_text
    assert "17800" in management_text
    assert "/foo/*" not in management_text
    assert "/assets/*" not in private_text + public_text
    # 私有别名混入公开入口必须被拒绝渲染
    with pytest.raises(RouteConflictError, match="复用别名"):
        _plan_with(
            [
                private,
                _entry(
                    "public-a",
                    scope="public",
                    access_mode="loopback",
                    listen_host="127.0.0.1",
                    listen_port=41000,
                    aliases=("foo",),
                    instance_id="app-b",
                    instance_identity="id-b",
                ),
            ]
        )

    # 前缀相似别名禁止同时发布
    with pytest.raises(RouteConflictError, match="前缀相似"):
        _plan_with(
            [
                _entry("app-a", aliases=("foo",)),
                _entry(
                    "app-b",
                    instance_id="app-b",
                    instance_identity="id-b",
                    upstream_port=21002,
                    aliases=("foo-bar",),
                ),
            ]
        )
    # 公网缺少实例身份拒绝
    with pytest.raises(RouteConflictError, match="实例身份"):
        _plan_with(
            [
                _entry(
                    "public",
                    scope="public",
                    access_mode="direct",
                    listen_host="203.0.113.10",
                    listen_port=41000,
                    aliases=(),
                    instance_identity=None,
                )
            ]
        )
    # 管理端口不能与应用共享
    with pytest.raises(RouteConflictError, match="管理端口"):
        _plan_with(
            [
                _entry(
                    "management",
                    scope="management",
                    access_mode="lan",
                    listen_host="192.168.1.10",
                    listen_port=17800,
                    upstream_port=17800,
                    allowed_sources=("192.168.1.0/24",),
                    instance_id=None,
                    instance_identity=None,
                    aliases=(),
                ),
                _entry("app-a", listen_port=17800),
            ]
        )


def test_workspace_plan_compiles_private_and_public_entries() -> None:
    plan = compile_workspace_plan(
        "ws-1",
        management={
            "scope": "local",
            "listenHost": "127.0.0.1",
            "listenPort": 17800,
            "upstreamPort": 17800,
        },
        apps=[
            {
                "instance_id": "app-a",
                "instance_identity": "id-a",
                "policy_revision": 2,
                "route_version": 3,
                "host_port": 21001,
                "alias": "alpha",
                "private": ["lan"],
                "private_bind": {"listenHost": "127.0.0.1", "listenPort": 8080},
                "public": {
                    "mode": "loopback",
                    "protocol": "http",
                    "addressFamily": "ipv4",
                    "listenHost": "127.0.0.1",
                    "listenPort": 42000,
                },
            }
        ],
    )
    scopes = [route.scope for route in plan.routes]
    assert scopes == ["private", "public"]
    assert plan.by_scope("management") == []  # local 管理保留回环直连，不生成自反代路由
    public = plan.by_scope("public")[0]
    assert public.instance_identity == "id-a"
    assert public.listen_port == 42000


def test_new_model_main_config_ignores_residual_conf_and_stale_manifest(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    from local_webpage_access.config import load_config

    config = load_config(ws)
    gw = StaticGateway(ws, config)
    # 残留旧站点/别名片段与旧 visibility-routes.json 均不得成为冷启动真源。
    ws.static_sites.mkdir(parents=True, exist_ok=True)
    ws.static_aliases.mkdir(parents=True, exist_ok=True)
    (ws.static_sites / "stale.conf").write_text(
        ":29999 { respond `STALE_SITE` }\n", encoding="utf-8"
    )
    (ws.static_aliases / "stale.conf").write_text(
        "handle_path /stale/* { respond `STALE_ALIAS` }\n", encoding="utf-8"
    )
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    write_route_manifest(ws, plan)
    text = gw._assemble_main_config()
    assert plan.digest_marker() not in text
    assert "STALE_SITE" not in text
    assert "STALE_ALIAS" not in text
    assert "/alpha/" not in text
    # 重复组装完全一致
    assert gw._assemble_main_config() == text


def test_apply_verifies_runtime_listeners_and_targets_then_records_state(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    calls: list[str] = []

    result = apply_route_plan(
        gw,
        plan,
        validator=lambda path, text: calls.append("validate") or True,
        reloader=lambda: calls.append("reload") or (True, ""),
        runtime_config_loader=lambda: {"_lwa_plan_digest": plan.digest()},
        listener_verifier=lambda p: calls.append("listener") or True,
        target_probes=[{"url": "http://127.0.0.1:8080/alpha/"}],
        probe_runner=lambda probe: calls.append("probe") or True,
    )
    assert result["ok"] is True
    assert result["status"] == "verified"
    assert calls == ["validate", "reload", "listener", "probe"]
    state = read_apply_state(gw.ws)
    assert state["status"] == "verified"
    assert state["applied_digest"] == plan.digest()
    assert "handle_path /alpha/*" in gw._main.read_text(encoding="utf-8")
    assert load_route_manifest(gw.ws).digest() == plan.digest()
    assert gw._main.with_name("Caddyfile.prev").exists() is False


def test_runtime_config_mismatch_rejects_wrong_digest_and_missing_routes() -> None:
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    ok, detail = runtime_config_matches({"digest": "wrong"}, plan)
    assert ok is False and "摘要不匹配" in detail
    ok, detail = runtime_config_matches({"routes": []}, plan)
    assert ok is False and "缺少" in detail
    ok, _ = runtime_config_matches({"digest": plan.digest()}, plan)
    assert ok is True


def test_candidate_validation_failure_leaves_main_untouched(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    gw._main.parent.mkdir(parents=True, exist_ok=True)
    gw._main.write_text("old-config\n", encoding="utf-8")
    plan = _plan_with([_entry("app-a")])
    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            plan,
            validator=lambda path, text: "bad syntax",
            reloader=lambda: (True, ""),
        )
    assert exc_info.value.stage == "validate"
    assert gw._main.read_text(encoding="utf-8") == "old-config\n"
    assert read_apply_state(gw.ws)["status"] == "failed"
    # 旧备份仍可恢复定位
    assert gw._main.with_name("Caddyfile.prev").read_text(encoding="utf-8") == "old-config\n"


def test_reload_failure_rolls_back_without_restoring_revoked_route(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    prev_plan = _plan_with(
        [
            _entry("app-a", aliases=("keepa",)),
            _entry(
                "app-b",
                instance_id="app-b",
                instance_identity="id-b",
                upstream_port=21002,
                aliases=("revoked",),
            ),
        ]
    )
    apply_route_plan(
        gw,
        prev_plan,
        validator=lambda path, text: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"digest": prev_plan.digest()},
        listener_verifier=lambda p: True,
    )
    # 收紧：撤回 app-b，同时新增 app-c；新配置首次 reload 失败，回滚不得恢复 revoked
    new_plan = _plan_with(
        [
            _entry("app-a", aliases=("keepa",)),
            _entry(
                "app-c",
                instance_id="app-c",
                instance_identity="id-c",
                upstream_port=21003,
                aliases=("newc",),
            ),
        ]
    )
    reload_calls = {"n": 0}

    def flaky_reload() -> tuple[bool, str]:
        reload_calls["n"] += 1
        if reload_calls["n"] == 1:
            return False, "simulated reload failure"
        return True, ""

    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            new_plan,
            validator=lambda path, text: True,
            reloader=flaky_reload,
            runtime_config_loader=lambda: _current_runtime(gw),
            listener_verifier=lambda p: True,
        )
    assert exc_info.value.rolled_back is True
    assert exc_info.value.stage == "reload"
    text = gw._main.read_text(encoding="utf-8")
    assert "handle_path /keepa/*" in text
    assert "/revoked/" not in text
    assert "/newc/" not in text
    state = read_apply_state(gw.ws)
    assert state["status"] == "rolled_back"
    assert state["block_reuse"] is False


def test_runtime_mismatch_and_probe_failure_rollback(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            plan,
            validator=lambda path, text: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=_runtime_with_first(gw, {"digest": "other"}),
            listener_verifier=lambda p: True,
        )
    assert exc_info.value.stage == "runtime_mismatch"
    assert exc_info.value.rolled_back is True

    probe_calls = {"n": 0}

    def fail_first_probe(probe: dict) -> bool:
        probe_calls["n"] += 1
        return probe_calls["n"] > 1

    gw2 = FakeGateway(tmp_path / "ws2")
    gw2.ws.ensure_workspace_dirs()
    with pytest.raises(GatewayApplyError) as exc_probe:
        apply_route_plan(
            gw2,
            plan,
            validator=lambda path, text: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=_runtime_with_first(gw2, {"digest": plan.digest()}),
            listener_verifier=lambda p: True,
            target_probes=[{"url": "http://example.invalid/"}],
            probe_runner=fail_first_probe,
        )
    assert exc_probe.value.stage == "probe"
    assert exc_probe.value.rolled_back is True


def test_rollback_failure_marks_unknown_and_blocks_reuse(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            plan,
            validator=lambda path, text: True,
            reloader=lambda: (False, "always fail"),
            runtime_config_loader=lambda: {"digest": plan.digest()},
            listener_verifier=lambda p: True,
        )
    assert exc_info.value.stage == "rollback_failed"
    state = read_apply_state(gw.ws)
    assert state["status"] == "unknown"
    assert state["block_reuse"] is True
    with pytest.raises(GatewayApplyError, match="阻止复用"):
        apply_route_plan(
            gw,
            plan,
            validator=lambda path, text: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"digest": plan.digest()},
            listener_verifier=lambda p: True,
        )


def test_stale_plan_is_rejected_before_write(tmp_path: Path) -> None:
    gw = FakeGateway(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    gw._main.parent.mkdir(parents=True, exist_ok=True)
    gw._main.write_text("old\n", encoding="utf-8")
    plan = _plan_with([_entry("app-a")])
    newer = _plan_with([_entry("app-a", route_version=2)])
    with pytest.raises(GatewayApplyError) as exc_info:
        apply_route_plan(
            gw,
            plan,
            reload_plan=lambda: newer,
            validator=lambda path, text: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"digest": plan.digest()},
            listener_verifier=lambda p: True,
        )
    assert exc_info.value.stage == "stale_plan"
    assert gw._main.read_text(encoding="utf-8") == "old\n"


def test_rendered_config_is_stable_and_contains_digest_marker() -> None:
    plan = _plan_with([_entry("app-a", aliases=("alpha",))])
    first = render_plan_config(plan, admin_port=18999)
    second = render_plan_config(plan, admin_port=18999)
    assert first == second
    assert plan.digest_marker() in first
    assert "admin 127.0.0.1:18999" in first
    assert "bind 127.0.0.1" in first
