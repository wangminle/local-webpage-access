"""Visibility 测试共享夹具工厂（非测试模块，不被 pytest 直接收集）。"""

from __future__ import annotations

import threading
from pathlib import Path

from local_webpage_access.paths import Workspace


class FakeVisibilityGateway:
    """可配置的可见范围网关替身，统一记录 apply/verify/rollback/管理路由调用。"""

    def __init__(
        self,
        *,
        fail: bool = False,
        verify_ok: bool = True,
        record_on_fail: bool = False,
        fail_message: str = "gateway failure injected",
    ) -> None:
        self.fail = fail
        self.verify_ok = verify_ok
        self.record_on_fail = record_on_fail
        self.fail_message = fail_message
        self.applied: list[dict] = []
        self.verified: list[dict] = []
        self.rolled_back: list[dict] = []
        self.recover_error: Exception | None = None
        self._lock = threading.Lock()

    def apply_visibility(self, plan: dict) -> dict:
        if self.fail:
            if self.record_on_fail:
                with self._lock:
                    self.applied.append(plan)
            raise RuntimeError(self.fail_message)
        with self._lock:
            self.applied.append(plan)
        return {"applied": True, "operation_id": plan.get("operation_id")}

    def verify_visibility(self, plan: dict, result: dict) -> dict:
        with self._lock:
            self.verified.append({"plan": plan, "result": result})
        return {"ok": self.verify_ok}

    def rollback_visibility(self, plan: dict) -> dict:
        with self._lock:
            self.rolled_back.append(plan)
        return {"ok": True, "verified": True, "rolledBack": True}

    def apply_management_route(self, *, target_policy=None) -> dict:
        scope = (
            getattr(target_policy, "scope", None)
            or (target_policy.get("scope") if isinstance(target_policy, dict) else None)
            or "local"
        )
        self.applied.append({"kind": "management", "scope": scope})
        return {
            "applied": True,
            "newEntryVerified": True,
            "oldEntryCleanup": "verified_removed",
            "planDigest": "fake",
        }

    def recover_blocked_routes(self, **kwargs) -> dict:  # noqa: ARG002
        if self.recover_error is not None:
            raise self.recover_error
        return {"recovered": True}


def make_legacy_workspace(
    tmp_path: Path,
    name: str = "legacy-ws",
    *,
    config_text: str | None = None,
) -> Workspace:
    """创建没有 visibility 配置段的旧模型工作区（仅目录与配置）。"""
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        config_text
        or "staticGateway: builtin\nmanagerPort: 17800\nmanagerHost: 0.0.0.0\n"
        "instanceBindHost: 0.0.0.0\n",
        encoding="utf-8",
    )
    return ws


def publish_instance(
    workspace,
    registry,
    instance_id: str = "demo",
    *,
    private: list[str] | None = None,
    mode: str = "loopback",
    listen_host: str = "127.0.0.1",
    listen_port: int = 41000,
    gateway=None,
):
    """通过服务层完成实例公网发布（预览 + 确认应用），返回应用结果。"""
    from local_webpage_access.config import load_config
    from local_webpage_access.visibility_publish import apply_publish, preview_publish

    config = load_config(workspace)
    preview = preview_publish(
        workspace,
        registry,
        instance_id,
        mode=mode,
        listen_host=listen_host,
        listen_port=listen_port,
        private=list(private) if private is not None else None,
        config=config,
        gateway=gateway,
    )
    return apply_publish(
        workspace,
        registry,
        instance_id,
        mode=mode,
        listen_host=listen_host,
        listen_port=listen_port,
        private=list(private) if private is not None else None,
        preview_digest=preview["confirmation_digest"],
        confirmed=True,
        config=config,
        gateway=gateway,
    )
