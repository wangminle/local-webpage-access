"""W07 补充：direct / loopback 两种方式、无代理运行与双向切换测试。"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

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
from local_webpage_access.visibility_policy import VisibilityPolicyError
from local_webpage_access.visibility_publish import (
    apply_outlet_change,
    apply_publish,
    preview_outlet_change,
    preview_publish,
)
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    reserved_ports,
)


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


class FakeGateway:
    def __init__(self) -> None:
        self.fail = False
        self.applied: list[dict] = []
        self._lock = threading.Lock()

    def apply_visibility(self, plan: dict) -> dict:
        with self._lock:
            self.applied.append(plan)
        if self.fail:
            raise RuntimeError("gateway reload failed")
        return {"applied": True, "operation_id": plan["operation_id"]}

    def verify_visibility(self, plan: dict, result: dict) -> dict:
        return {"ok": True}

    def rollback_visibility(self, plan: dict) -> None:
        return None


@pytest.fixture()
def env(tmp_path: Path):
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    for iid, port in (("demo", 21001), ("blog", 21002)):
        reg.upsert_from_manifest(
            InstanceManifest(
                id=iid,
                name=iid.title(),
                version="1",
                kind=Kind.STATIC,
                runtime=Runtime.SHARED_STATIC,
                servingMode=ServingMode.SHARED_STATIC,
                resourceProfile=ResourceProfile.TINY,
                static=StaticConfig(hostPort=port),
                desiredState=DesiredState.STOPPED,
                status=Status.STOPPED,
            )
        )
        ensure_instance_identity(reg, iid, default_private=["lan"])
    gateway = FakeGateway()
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    yield ws, reg, gateway
    reg.close()


def test_direct_mode_uses_non_loopback_protocol_http_without_proxy(env, monkeypatch) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    # 无代理环境：即使代理变量不可用、网络探测函数被禁止，发布仍只依赖自身网关
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    import urllib.request

    def _forbidden(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("public publish must not probe proxies or external network")

    monkeypatch.setattr(urllib.request, "urlopen", _forbidden)
    preview = preview_publish(
        ws,
        reg,
        "demo",
        mode="direct",
        listen_host="203.0.113.10",
        listen_port=41000,
        config=config,
        gateway=gateway,
    )
    assert preview["blocked"] is False, preview["blocked_reasons"]
    assert preview["mode"] == "direct" and preview["protocol"] == "http"
    assert preview["address_family"] == "ipv4"
    assert "loopback_guide" not in preview
    assert any("不保证" in item or "不宣称" in item for item in preview["warnings"])
    assert preview["gateway_capability"]["proxyIndependent"] is True
    result = apply_publish(
        ws,
        reg,
        "demo",
        mode="direct",
        listen_host="203.0.113.10",
        listen_port=41000,
        preview_digest=preview["confirmation_digest"],
        confirmed=True,
        gateway=gateway,
        config=config,
    )
    assert result["mode"] == "direct" and result["protocol"] == "http"
    assert result["listen_host"] == "203.0.113.10" and result["listen_port"] == 41000
    assert result["address_family"] == "ipv4"
    assert "loopback_guide" not in result
    assert "不保证" in result["warning"]
    state = get_instance_state(reg, "demo")
    assert state["public_mode"] == "direct"
    # 网关替换参数仅使用显式非回环地址，不隐式增加 IPv6/全网卡
    assert gateway.applied and gateway.applied[-1]["target_binding"]["listen_host"] == "203.0.113.10"
    assert gateway.applied[-1]["target_binding"]["address_family"] == "ipv4"
    # direct 拒绝回环地址与通配地址；loopback 拒绝非回环地址
    with pytest.raises(ValueError):
        preview_publish(
            ws, reg, "demo", mode="direct", listen_host="127.0.0.1",
            listen_port=41001, config=config, gateway=gateway,
        )
    with pytest.raises(ValueError):
        preview_publish(
            ws, reg, "demo", mode="direct", listen_host="0.0.0.0",
            listen_port=41001, config=config, gateway=gateway,
        )
    with pytest.raises(ValueError):
        preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="192.168.1.10",
            listen_port=41001, config=config, gateway=gateway,
        )


def test_loopback_mode_guide_is_loopback_only_and_kept_available_without_proxy(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    preview = preview_publish(
        ws,
        reg,
        "blog",
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=41010,
        config=config,
        gateway=gateway,
    )
    assert preview["blocked"] is False, preview["blocked_reasons"]
    guide = preview["loopback_guide"]
    assert guide["origin"] == "http://127.0.0.1:41010"
    assert guide["detectProxy"] is False and guide["proxyRequired"] is False
    assert guide["externalConfigModified"] is False
    result = apply_publish(
        ws,
        reg,
        "blog",
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=41010,
        preview_digest=preview["confirmation_digest"],
        confirmed=True,
        gateway=gateway,
        config=config,
    )
    assert result["mode"] == "loopback" and result["protocol"] == "http"
    assert result["loopback_guide"]["origin"] == "http://127.0.0.1:41010"
    assert result["loopback_guide"]["detectProxy"] is False
    assert any("绝不自动转为直接对外" in note for note in result["loopback_guide"]["notes"])
    assert "不是互联网链接" in result["warning"]
    assert get_instance_state(reg, "blog")["public_mode"] == "loopback"
    # loopback 仅绑定明确回环地址，且其他实例不受影响
    assert gateway.applied[-1]["target_binding"]["listen_host"] == "127.0.0.1"
    assert get_instance_state(reg, "demo").get("public_mode") is None
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]


def test_switch_both_directions_failure_keeps_old_state_and_retry_succeeds(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    first = preview_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
        listen_port=41020, config=config, gateway=gateway,
    )
    apply_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
        listen_port=41020, preview_digest=first["confirmation_digest"],
        confirmed=True, gateway=gateway, config=config,
    )
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
    # loopback -> direct；注入网关失败：旧状态保留，不双开，旧端口/新端口保留
    gateway.fail = True
    second = preview_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.20",
        listen_port=41021, config=config, gateway=gateway,
    )
    assert second["blocked"] is False, second["blocked_reasons"]
    assert second["requires_confirmation"] is True
    with pytest.raises(Exception):
        apply_publish(
            ws, reg, "demo", mode="direct", listen_host="203.0.113.20",
            listen_port=41021, preview_digest=second["confirmation_digest"],
            confirmed=True, gateway=gateway, config=config,
        )
    state = get_instance_state(reg, "demo")
    # W07-1：撤旧失败后旧公网授权保留 revoking 状态，public_mode 仍为旧值供依赖/重试发现
    assert state["public_mode"] == "loopback"
    # 原生效端口 41020 保留；尚未进入新绑定阶段 41021 未占用
    assert 41020 in reserved_ports(reg)
    assert 41021 not in reserved_ports(reg)
    # 重试 direct（新端口）
    gateway.fail = False
    third = preview_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.20",
        listen_port=41022, config=config, gateway=gateway,
    )
    assert third["blocked"] is False, third["blocked_reasons"]
    result = apply_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.20",
        listen_port=41022, preview_digest=third["confirmation_digest"],
        confirmed=True, gateway=gateway, config=config,
    )
    assert result["mode"] == "direct"
    assert get_instance_state(reg, "demo")["public_mode"] == "direct"
    # direct -> loopback 再切回
    fourth = preview_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
        listen_port=41023, config=config, gateway=gateway,
    )
    assert fourth["requires_confirmation"] is True
    apply_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
        listen_port=41023, preview_digest=fourth["confirmation_digest"],
        confirmed=True, gateway=gateway, config=config,
    )
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
    # 明确 mode 缺失时预览被拒绝，禁止无方式自动直开
    with pytest.raises(VisibilityPolicyError):
        preview_publish(
            ws, reg, "demo", mode=None, listen_host="127.0.0.1",
            listen_port=41024, config=config, gateway=gateway,
        )


def test_two_instances_mixed_modes_and_single_revoke_preserve_other(env) -> None:
    from local_webpage_access.visibility_publish import revoke_public_instance

    ws, reg, gateway = env
    config = load_config(ws)
    for iid, mode, host, port in (
        ("demo", "direct", "203.0.113.30", 41030),
        ("blog", "loopback", "127.0.0.1", 41031),
    ):
        preview = preview_publish(
            ws, reg, iid, mode=mode, listen_host=host, listen_port=port,
            config=config, gateway=gateway,
        )
        apply_publish(
            ws, reg, iid, mode=mode, listen_host=host, listen_port=port,
            preview_digest=preview["confirmation_digest"], confirmed=True,
            gateway=gateway, config=config,
        )
    rev = preview_publish  # 复用导入避免未使用告警
    from local_webpage_access.visibility_publish import preview_revoke_public

    revoke_preview = preview_revoke_public(reg, "demo", config=config, gateway=gateway)
    revoke_public_instance(
        reg,
        "demo",
        preview_digest=revoke_preview["confirmation_digest"],
        confirmed=True,
        gateway=gateway,
        config=config,
    )
    assert get_instance_state(reg, "demo").get("public_mode") is None
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]
    assert get_instance_state(reg, "blog")["public_mode"] == "loopback"
    assert 41030 in set(reserved_ports(reg))
    assert rev is preview_publish
