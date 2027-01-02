"""管理页后端 API 测试（WBS-22）。

使用 FastAPI TestClient（基于 httpx）进行端到端 API 验证：
token 鉴权、统计、列表、详情、日志、端口池、pending、操作。
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from local_webpage_access.config import Config, PortPool
from local_webpage_access.manager_api import (
    create_app,
    ensure_token,
    read_token,
    token_path,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry


# ---- 夹具 -------------------------------------------------------------------


def _write_config(ws: Workspace) -> None:
    from local_webpage_access.config import example_config_text

    if not ws.config_path.is_file():
        ws.config_path.write_text(example_config_text(), encoding="utf-8")


def _make_static_zip(path: Path, html: str = "<h1>hello</h1>") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("index.html", html)


@pytest.fixture()
def manager_env(workspace_root: Path):
    """创建一个带静态实例的管理页环境。

    返回 ``(workspace, config, registry, app, client, token, instance_id)``。
    """
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    _write_config(ws)
    config = Config(
        staticGateway="builtin",
        portPool=PortPool(start=21000, end=21050),
    )

    reg = Registry(ws.db_path)
    reg.open()

    # 导入一个静态实例
    from local_webpage_access.importer import Importer

    zip_path = ws.inbox / "static.zip"
    _make_static_zip(zip_path)
    importer = Importer(ws, config, reg)
    result = importer.import_zip(str(zip_path))
    instance_id = result.instance_id

    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    # BUG-171：须以 context manager 进入 lifespan，teardown 才会关闭 registry
    with TestClient(app) as client:
        yield EnvBundle(
            workspace=ws,
            config=config,
            registry=reg,
            app=app,
            client=client,
            token=token,
            instance_id=instance_id,
        )


class EnvBundle:
    """打包 manager 测试环境。"""

    def __init__(
        self,
        *,
        workspace: Workspace,
        config: Config,
        registry: Registry,
        app: Any,
        client: TestClient,
        token: str,
        instance_id: str,
    ) -> None:
        self.workspace = workspace
        self.config = config
        self.registry = registry
        self.app = app
        self.client = client
        self.token = token
        self.instance_id = instance_id

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


# ---- token 机制（WBS-22.12）-------------------------------------------------


def test_ensure_token_generates_and_persists(workspace: Workspace) -> None:
    token = ensure_token(workspace)
    assert token
    assert read_token(workspace) == token
    assert token_path(workspace).is_file()


def test_ensure_token_idempotent(workspace: Workspace) -> None:
    t1 = ensure_token(workspace)
    t2 = ensure_token(workspace)
    assert t1 == t2  # 幂等


def test_rotate_token_replaces_existing(workspace: Workspace) -> None:
    """BUG-118：rotate_token 生成新 token 并覆盖旧文件。"""
    from local_webpage_access.manager_api import rotate_token

    old = ensure_token(workspace)
    new = rotate_token(workspace)
    assert new != old
    assert read_token(workspace) == new
    assert token_path(workspace).stat().st_mode & 0o777 == 0o600


def test_write_token_creates_file_with_mode_600_via_os_open(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-334 / BUG-447：token 以 0o600 写临时文件后 os.replace 原子替换。"""
    import os

    from local_webpage_access.manager_api import rotate_token

    ensure_token(workspace)
    opens: list[dict[str, object]] = []
    replaces: list[tuple[str, str]] = []
    real_open = os.open
    real_replace = os.replace

    def tracking_open(
        path: str | bytes | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *args: object,
        **kwargs: object,
    ) -> int:
        opens.append({"path": str(path), "flags": flags, "mode": mode})
        return real_open(path, flags, mode, *args, **kwargs)

    def tracking_replace(
        src: str | bytes | os.PathLike[str], dst: str | bytes | os.PathLike[str]
    ) -> None:
        replaces.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "replace", tracking_replace)
    rotate_token(workspace)
    final = token_path(workspace)
    # 临时文件以 0o600 创建（不再直接 O_TRUNC 目标文件）
    tmp_opens = [
        c
        for c in opens
        if Path(str(c["path"])).parent == final.parent
        and Path(str(c["path"])).name != final.name
        and ".manager-token." in Path(str(c["path"])).name
    ]
    assert tmp_opens, "token 应先写到临时文件"
    assert tmp_opens[0]["mode"] == 0o600
    assert any(Path(dst) == final for _src, dst in replaces), "须 os.replace 到最终路径"
    assert final.stat().st_mode & 0o777 == 0o600
    assert read_token(workspace)  # 内容完整可读


def test_run_manager_does_not_log_full_token(workspace: Workspace, config, monkeypatch) -> None:
    """BUG-118：run_manager 不得把完整 token 写入日志。"""
    from local_webpage_access import manager_api as ma

    workspace.ensure_workspace_dirs()
    _write_config(workspace)
    token = ensure_token(workspace)
    logged: list[str] = []

    class _FakeServer:
        def run(self):
            return None

    real_info = ma.log.info

    def capture_info(msg, *args, **kwargs):  # noqa: ANN001
        logged.append(msg % args if args else str(msg))
        return real_info(msg, *args, **kwargs)

    monkeypatch.setattr(ma.log, "info", capture_info)
    monkeypatch.setattr("uvicorn.Config", lambda *a, **kw: object())
    monkeypatch.setattr("uvicorn.Server", lambda *a, **kw: _FakeServer())
    ma.run_manager(workspace, config)
    joined = "\n".join(logged)
    assert token not in joined
    assert any("管理页已就绪" in line for line in logged)


def test_read_token_none_when_absent(workspace: Workspace) -> None:
    assert read_token(workspace) is None


# ---- Token 自动轮换（IMP-046）------------------------------------------------


def test_read_token_metadata_returns_token_and_created_at(
    workspace: Workspace,
) -> None:
    """046.01：read_token_metadata 返回 token + createdAt。"""
    from local_webpage_access.manager_api import read_token_metadata

    ensure_token(workspace)
    meta = read_token_metadata(workspace)
    assert meta["token"] is not None
    assert meta["createdAt"] is not None  # _write_token 总是写 createdAt


def test_read_token_metadata_none_when_absent(workspace: Workspace) -> None:
    """046.01：文件不存在时返回 None。"""
    from local_webpage_access.manager_api import read_token_metadata

    meta = read_token_metadata(workspace)
    assert meta["token"] is None
    assert meta["createdAt"] is None


def test_read_token_metadata_handles_missing_created_at(
    workspace: Workspace,
) -> None:
    """046.01：旧文件缺 createdAt 时 token 有值、createdAt 为 None。"""
    import json

    from local_webpage_access.manager_api import read_token_metadata, token_path

    ensure_token(workspace)
    path = token_path(workspace)
    # 模拟旧文件：只有 token，没有 createdAt
    path.write_text(json.dumps({"token": "old-token-xyz"}), encoding="utf-8")
    meta = read_token_metadata(workspace)
    assert meta["token"] == "old-token-xyz"
    assert meta["createdAt"] is None


def test_should_rotate_token_returns_true_for_none_created(
    workspace: Workspace,
) -> None:
    """046.02：created_at=None -> 需要轮换。"""
    from local_webpage_access.manager_api import should_rotate_token
    from local_webpage_access.logging import now_iso

    assert should_rotate_token(None, now=now_iso()) is True


def test_should_rotate_token_returns_true_for_invalid_time(
    workspace: Workspace,
) -> None:
    """046.02：非法时间 -> 需要轮换。"""
    from local_webpage_access.manager_api import should_rotate_token
    from local_webpage_access.logging import now_iso

    assert should_rotate_token("not-a-date", now=now_iso()) is True


def test_should_rotate_token_returns_false_before_expiry(
    workspace: Workspace,
) -> None:
    """046.02：未到期 -> False（差 1 秒也不轮换）。"""
    from datetime import datetime, timedelta

    from local_webpage_access.manager_api import should_rotate_token

    now = datetime.now().astimezone()
    created = now - timedelta(hours=167, minutes=59, seconds=59)
    assert (
        should_rotate_token(
            created.isoformat(timespec="seconds"), now=now.isoformat(timespec="seconds")
        )
        is False
    )


def test_should_rotate_token_returns_true_at_expiry(
    workspace: Workspace,
) -> None:
    """046.02：正好 168h -> True。"""
    from datetime import datetime, timedelta

    from local_webpage_access.manager_api import should_rotate_token

    now = datetime.now().astimezone()
    created = now - timedelta(hours=168)
    assert (
        should_rotate_token(
            created.isoformat(timespec="seconds"), now=now.isoformat(timespec="seconds")
        )
        is True
    )


def test_should_rotate_token_custom_hours(workspace: Workspace) -> None:
    """046.02：自定义 hours 参数。"""
    from datetime import datetime, timedelta

    from local_webpage_access.manager_api import should_rotate_token

    now = datetime.now().astimezone()
    created = now - timedelta(hours=2)
    # hours=1 -> 已过期
    assert (
        should_rotate_token(
            created.isoformat(timespec="seconds"),
            now=now.isoformat(timespec="seconds"),
            hours=1,
        )
        is True
    )
    # hours=3 -> 未过期
    assert (
        should_rotate_token(
            created.isoformat(timespec="seconds"),
            now=now.isoformat(timespec="seconds"),
            hours=3,
        )
        is False
    )


def test_maybe_rotate_token_no_rotation_when_not_expired(
    workspace: Workspace,
) -> None:
    """046.03：未到期不轮换。"""
    from local_webpage_access.manager_api import maybe_rotate_token

    token = ensure_token(workspace)
    result = maybe_rotate_token(workspace, hours=168)
    assert result["rotated"] is False
    assert result["token"] == token
    assert result["createdAt"] is not None


def test_maybe_rotate_token_rotates_when_expired(workspace: Workspace) -> None:
    """046.03：到期轮换新 token。"""
    import json
    from datetime import datetime, timedelta

    from local_webpage_access.manager_api import (
        maybe_rotate_token,
        read_token,
        token_path,
    )

    old_token = ensure_token(workspace)
    # 伪造过期 createdAt
    past = (datetime.now().astimezone() - timedelta(hours=200)).isoformat(timespec="seconds")
    path = token_path(workspace)
    path.write_text(json.dumps({"token": old_token, "createdAt": past}), encoding="utf-8")

    result = maybe_rotate_token(workspace, hours=168)
    assert result["rotated"] is True
    assert result["token"] != old_token
    assert read_token(workspace) == result["token"]


def test_maybe_rotate_token_backfills_missing_created_at(
    workspace: Workspace,
) -> None:
    """046.03：createdAt 缺失 -> 补写但不换 token。"""
    import json

    from local_webpage_access.manager_api import (
        maybe_rotate_token,
        read_token_metadata,
        token_path,
    )

    token = ensure_token(workspace)
    # 模拟旧文件：只有 token
    path = token_path(workspace)
    path.write_text(json.dumps({"token": token}), encoding="utf-8")

    result = maybe_rotate_token(workspace, hours=168)
    assert result["rotated"] is False
    assert result["token"] == token
    assert result["createdAt"] is not None  # 补写了 createdAt

    # 文件现在有 createdAt
    meta = read_token_metadata(workspace)
    assert meta["token"] == token
    assert meta["createdAt"] is not None


def test_maybe_rotate_token_generates_when_absent(workspace: Workspace) -> None:
    """046.03：token 不存在 -> 颁发。"""
    from local_webpage_access.manager_api import maybe_rotate_token, read_token

    # 确保文件不存在
    assert read_token(workspace) is None
    result = maybe_rotate_token(workspace, hours=168)
    assert result["rotated"] is True
    assert result["token"] is not None
    assert read_token(workspace) == result["token"]


def test_maybe_rotate_token_injected_now(workspace: Workspace) -> None:
    """046.03：now 参数注入用于测试。"""
    from datetime import datetime, timedelta

    from local_webpage_access.manager_api import maybe_rotate_token

    ensure_token(workspace)
    # 注入一个未来的 now，使 token 看起来未过期
    future = (datetime.now().astimezone() + timedelta(hours=1)).isoformat(timespec="seconds")
    result = maybe_rotate_token(workspace, hours=168, now=future)
    assert result["rotated"] is False


def test_config_has_manager_token_rotate_hours() -> None:
    """046.07：Config 有 managerTokenRotateHours 字段，默认 168。"""
    from local_webpage_access.config import Config

    cfg = Config()
    assert cfg.managerTokenRotateHours == 168


def test_config_manager_token_rotate_hours_validation() -> None:
    """046.07：非法值被拒绝。"""
    from local_webpage_access.config import Config

    with pytest.raises(ValueError):
        Config(managerTokenRotateHours=0)
    with pytest.raises(ValueError):
        Config(managerTokenRotateHours=-1)
    with pytest.raises(ValueError):
        Config(managerTokenRotateHours=10000)  # > 8760 (1 year)


def test_token_rotation_in_lifespan_starts_and_stops_cleanly(workspace: Workspace, config) -> None:
    """046.04/05：lifespan 启动 token 轮换线程并在退出时清理。"""
    from local_webpage_access.manager_api import create_app, ensure_token
    from local_webpage_access.registry import Registry

    ws = workspace
    ws.ensure_workspace_dirs()
    _write_config(ws)
    ensure_token(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        app = create_app(ws, config, reg, token="test")
        with TestClient(app) as client:
            # 线程应已启动
            assert hasattr(app.state, "token_rotate_thread")
            assert app.state.token_rotate_thread.is_alive()
            # 管理页正常响应
            resp = client.get("/api/health")
            assert resp.status_code == 200
        # 退出后线程应已停止
        assert not app.state.token_rotate_thread.is_alive()
    finally:
        reg.close()


def test_lifespan_sync_rotates_expired_token_before_ready(
    workspace: Workspace, config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-446：lifespan yield 前须在主线程同步 maybe_rotate。"""
    import json
    import threading
    from datetime import datetime, timedelta

    import local_webpage_access.manager_api as ma
    from local_webpage_access.manager_api import (
        create_app,
        ensure_token,
        read_token,
        token_path,
    )
    from local_webpage_access.registry import Registry

    ws = workspace
    ws.ensure_workspace_dirs()
    _write_config(ws)
    old_token = ensure_token(ws)
    expired_at = (datetime.now().astimezone() - timedelta(days=8)).isoformat(timespec="seconds")
    token_path(ws).write_text(
        json.dumps({"token": old_token, "createdAt": expired_at}, indent=2) + "\n",
        encoding="utf-8",
    )

    rotate_threads: list[str] = []
    real_maybe = ma.maybe_rotate_token

    def tracking_maybe(*args: object, **kwargs: object) -> dict:
        rotate_threads.append(threading.current_thread().name)
        return real_maybe(*args, **kwargs)

    monkeypatch.setattr(ma, "maybe_rotate_token", tracking_maybe)

    reg = Registry(ws.db_path)
    reg.open()
    try:
        app = create_app(ws, config, reg, token="test")
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            assert rotate_threads, "须调用 maybe_rotate_token"
            # 首次轮换必须在 lifespan 同步路径（TestClient 可能在 portal 线程），
            # 不能只靠后台 lwa-token-rotate 竞态。
            assert rotate_threads[0] != "lwa-token-rotate", (
                f"首次轮换不得落在后台线程，实际={rotate_threads[0]!r}"
            )
            current = read_token(ws)
            assert current is not None
            assert current != old_token
    finally:
        reg.close()


def test_cli_manager_start_prints_rotated_token(
    workspace: Workspace, config, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """BUG-446：manager start 打印前须先轮换，避免打印已失效 token。"""
    import json
    from datetime import datetime, timedelta

    from local_webpage_access.cli import manager as manager_cli
    from local_webpage_access.manager_api import ensure_token, read_token, token_path

    ws = workspace
    ws.ensure_workspace_dirs()
    old_token = ensure_token(ws)
    expired_at = (datetime.now().astimezone() - timedelta(days=8)).isoformat(timespec="seconds")
    token_path(ws).write_text(
        json.dumps({"token": old_token, "createdAt": expired_at}, indent=2) + "\n",
        encoding="utf-8",
    )

    class _FakeReg:
        def close(self) -> None:
            return None

    monkeypatch.setattr(manager_cli, "open_workspace_registry_readonly", lambda: (ws, config, _FakeReg()))
    monkeypatch.setattr(
        "local_webpage_access.manager_api.run_manager",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.security.validate_manager_binding",
        lambda *a, **k: [],
    )

    manager_cli.manager_start()
    out = capsys.readouterr().out
    current = read_token(ws)
    assert current is not None
    assert current != old_token
    assert current in out
    assert old_token not in out


def test_old_token_fails_after_rotation(manager_env: EnvBundle) -> None:
    """046.06：轮换后旧 token -> 401，新 token -> 200。"""
    from local_webpage_access.manager_api import rotate_token

    old_token = manager_env.token
    # 轮换
    new_token = rotate_token(manager_env.workspace)
    assert new_token != old_token

    # 旧 token -> 401（用非 loopback 模拟 LAN）
    resp = manager_env.client.get(
        "/api/instances",
        headers={"Authorization": f"Bearer {old_token}"},
    )
    assert resp.status_code == 401

    # 新 token -> 200
    resp = manager_env.client.get(
        "/api/instances",
        headers={"Authorization": f"Bearer {new_token}"},
    )
    assert resp.status_code == 200


def test_api_rejects_missing_token(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/instances")
    assert resp.status_code == 401
    body = resp.json()
    assert body["error"]["code"] == "unauthorized"


def test_loopback_rejects_cross_site_unsafe_request(manager_env: EnvBundle) -> None:
    """BUG-295：回环免 token 不能放行浏览器跨站 POST。"""
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as local_client:
        resp = local_client.post(
            f"/api/instances/{manager_env.instance_id}/remove",
            headers={
                "Origin": "https://evil.example",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert manager_env.registry.get_instance(manager_env.instance_id) is not None

    assert resp.status_code == 403


def test_loopback_rejects_form_post_without_csrf_headers(
    manager_env: EnvBundle,
) -> None:
    """BUG-295：简单跨站 form POST（无自定义头）在回环亦须拒绝。"""
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as local_client:
        resp = local_client.post(
            f"/api/instances/{manager_env.instance_id}/remove",
        )
        assert manager_env.registry.get_instance(manager_env.instance_id) is not None

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "csrf_forbidden"


def test_loopback_allows_mutating_with_x_lwa_token(manager_env: EnvBundle) -> None:
    """BUG-295：管理页经 X-LWA-Token 发起的写请求仍可通过。"""
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as local_client:
        resp = local_client.post(
            f"/api/instances/{manager_env.instance_id}/stop",
            headers={"X-LWA-Token": manager_env.token},
        )

    assert resp.status_code != 403


def test_loopback_rejects_forged_same_origin_without_token(manager_env: EnvBundle) -> None:
    """BUG-1363：回环写请求不再信任可伪造的 Origin/Sec-Fetch-Site，必须携带 token。"""
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as local_client:
        resp = local_client.post(
            f"/api/instances/{manager_env.instance_id}/stop",
            headers={"Sec-Fetch-Site": "same-origin", "Origin": "http://127.0.0.1"},
        )

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "csrf_forbidden"


def test_api_localhost_bypass_without_token(manager_env: EnvBundle) -> None:
    """IMP-003：本机 loopback 的安全方法（GET）免 token。"""
    from unittest.mock import Mock

    from fastapi import HTTPException

    from local_webpage_access.manager_api import _is_localhost_client, require_token

    for host in ("127.0.0.1", "::1", "localhost"):
        request = Mock()
        request.client = Mock(host=host)
        request.method = "GET"
        request.headers = {"host": "127.0.0.1"}  # 评审-组4：loopback 判定含 Host 校验
        request.query_params = Mock(get=lambda _k, default=None: default)
        assert _is_localhost_client(request) is True
        require_token(request)  # 不应抛错

    request = Mock()
    request.client = Mock(host="10.0.0.8")
    request.method = "GET"
    request.app = manager_env.app
    request.headers = Mock(get=lambda _k, default="": default)
    request.query_params = Mock(get=lambda _k: None)
    with pytest.raises(HTTPException) as exc:
        require_token(request)
    assert exc.value.status_code == 401


def test_portproxy_lan_host_does_not_inherit_loopback_exemption(
    manager_env: EnvBundle,
) -> None:
    """BUG-923：peer 为 127.0.0.1 但 Host 是 Windows 局域网 IP 时不得免 token。"""
    from unittest.mock import Mock

    from fastapi import HTTPException

    from local_webpage_access.manager_api import _is_localhost_client, require_token

    request = Mock()
    request.client = Mock(host="127.0.0.1")
    request.method = "GET"
    request.app = manager_env.app
    request.headers = {"host": "10.180.105.74:17800"}
    request.query_params = Mock(get=lambda _k: None)
    assert _is_localhost_client(request) is False
    with pytest.raises(HTTPException) as exc:
        require_token(request)
    assert exc.value.status_code == 401


def test_api_rejects_wrong_token(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/instances", headers={"Authorization": "Bearer wrong-token"})
    assert resp.status_code == 401


def test_api_non_ascii_token_returns_401_not_500(manager_env: EnvBundle) -> None:
    """BUG-281：Authorization 含西里尔字母时须 401，不得因 hmac TypeError 变 500。

    httpx TestClient 拒绝非 ASCII header；用 ASGI scope 模拟 curl 把 UTF-8
    字节放进 Authorization、Starlette 按 latin-1 解码后的真实路径。
    """
    from fastapi import HTTPException
    from starlette.requests import Request

    from local_webpage_access.manager_api import _verify_token, require_token

    # 西里尔 І（U+0406），与拉丁 I 外形相似
    bad = "0XU8tCRDIJKQKfxGLv7Іjc9qk0P7Ym3k"
    assert _verify_token(manager_env.workspace, bad) is False

    auth_bytes = f"Bearer {bad}".encode("utf-8")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/stats",
        "raw_path": b"/api/stats",
        "query_string": b"",
        "headers": [(b"authorization", auth_bytes)],
        "client": ("10.181.224.39", 54321),
        "server": ("testserver", 80),
        "app": manager_env.app,
    }
    request = Request(scope)

    with pytest.raises(HTTPException) as exc:
        require_token(request)
    assert exc.value.status_code == 401
    detail = exc.value.detail
    assert isinstance(detail, dict)
    assert detail.get("error", {}).get("code") == "unauthorized"


def test_verify_token_accepts_matching_unicode_via_bytes(
    manager_env: EnvBundle,
) -> None:
    """BUG-281：合法 token 经 UTF-8 bytes 比较仍应通过（含仅 ASCII 的正常路径）。"""
    from local_webpage_access.manager_api import _verify_token

    assert _verify_token(manager_env.workspace, manager_env.token) is True
    assert _verify_token(manager_env.workspace, None) is False
    assert _verify_token(manager_env.workspace, "") is False


def test_api_accepts_bearer_token(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    assert resp.status_code == 200


def test_api_accepts_query_token(manager_env: EnvBundle) -> None:
    """前端在打开新标签时可能用 ?token= 传递。"""
    resp = manager_env.client.get(f"/api/stats?token={manager_env.token}")
    assert resp.status_code == 200


def test_api_accepts_x_lwa_token_header(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/stats", headers={"X-LWA-Token": manager_env.token})
    assert resp.status_code == 200


def test_health_endpoint_no_auth(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert "version" in body
    # TestClient 默认 client host 为 testclient（非回环）→ 不泄露路径（BUG-169）
    assert "workspaceRoot" not in body


def test_host_header_is_local_accepts_ipv6_loopback_with_port() -> None:
    """BUG-657：Host: [::1]:17800 是标准 IPv6 回环，不得按首个冒号切开后判为远程。"""
    from starlette.requests import Request

    from local_webpage_access.manager_api import _host_header_is_local

    def req(host_header: str) -> Request:
        return Request(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/",
                "raw_path": b"/",
                "query_string": b"",
                "headers": [(b"host", host_header.encode())],
                "client": ("::1", 54321),
                "server": ("::1", 17800),
            }
        )

    for header in ("[::1]:17800", "[::1]", "::1", "localhost:17800", "127.0.0.1:17800"):
        assert _host_header_is_local(req(header)) is True, header
    assert _host_header_is_local(req("evil.example")) is False


def test_is_loopback_host_handles_ipv4_mapped_ipv6() -> None:
    """BUG-194：::ffff:127.0.0.1 与整个 127.x 段都判为回环，不再仅认字面集合。"""
    from local_webpage_access.manager_api import _is_loopback_host

    for h in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "127.0.0.2", "localhost"):
        assert _is_loopback_host(h) is True, h
    for h in ("10.0.0.8", "192.168.1.5", "::ffff:10.0.0.8", ""):
        assert _is_loopback_host(h) is False, h


def test_is_localhost_client_recognizes_mapped_loopback() -> None:
    """BUG-194：双栈 :: 监听下 IPv4 回环 client.host=::ffff:127.0.0.1 视为本机，
    使 /api/health 仍回 workspaceRoot 供 manager_service 归属校验。"""
    from unittest.mock import Mock

    from local_webpage_access.manager_api import _is_localhost_client

    request = Mock()
    request.client = Mock(host="::ffff:127.0.0.1")
    request.headers = {"host": "127.0.0.1"}
    assert _is_localhost_client(request) is True


def test_is_self_connection_matches_lan_bind_host() -> None:
    """BUG-194：managerHost=LAN IP 时，本机自连（client.host==bind）判为自连；
    他机 LAN 源 IP 不匹配；通配绑定交由 localhost 判定。"""
    from unittest.mock import Mock

    from local_webpage_access.manager_api import _is_self_connection

    cfg_lan = Config(managerHost="192.168.1.10", portPool=PortPool(start=21000, end=21050))
    req_self = Mock()
    req_self.client = Mock(host="192.168.1.10")
    assert _is_self_connection(req_self, cfg_lan) is True

    req_other = Mock()
    req_other.client = Mock(host="192.168.1.55")
    assert _is_self_connection(req_other, cfg_lan) is False

    cfg_wild = Config(managerHost="0.0.0.0", portPool=PortPool(start=21000, end=21050))
    req_wild = Mock()
    req_wild.client = Mock(host="0.0.0.0")
    assert _is_self_connection(req_wild, cfg_wild) is False


def test_health_workspace_root_only_for_localhost(manager_env: EnvBundle) -> None:
    """BUG-169：仅本机回环客户端可见 workspaceRoot。"""
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as local_client:
        body = local_client.get("/api/health").json()
        assert body["ok"] is True
        assert body["workspaceRoot"] == str(manager_env.workspace.root.resolve())

    with TestClient(manager_env.app, client=("10.0.0.8", 50000)) as lan_client:
        body = lan_client.get("/api/health").json()
        assert body["ok"] is True
        assert "workspaceRoot" not in body


def test_health_capabilities_for_authenticated_lan(manager_env: EnvBundle) -> None:
    """BUG-236：已鉴权局域网客户端应拿到完整 capabilities，未鉴权仅 overall。"""
    # BUG-254：health 读启动缓存；预置片段供鉴权客户端读取
    manager_env.app.state.capability_fragment = {
        "profile": "default",
        "overall": "ready",
        "serviceUser": "tester",
        "capabilities": {"managerDockerAccess": "ready"},
        "action": None,
    }
    with TestClient(manager_env.app, client=("10.0.0.8", 50000)) as lan_client:
        bare = lan_client.get("/api/health").json()
        assert bare["ok"] is True
        assert "capabilities" not in bare
        assert "overall" in bare

        authed = lan_client.get("/api/health", headers=manager_env.auth_headers()).json()
        assert authed["ok"] is True
        assert "capabilities" in authed
        assert "workspaceRoot" not in authed  # 路径仍仅本机可见


def test_health_does_not_call_collect_capability(manager_env: EnvBundle, monkeypatch) -> None:
    """BUG-254：/api/health 不得同步跑昂贵 collect_capability_report。"""
    # 等启动探测退出后再注入固定缓存，避免后台首轮刷新与本用例的写入竞争。
    state = manager_env.app.state
    state.capability_stop_event.set()
    state.capability_probe_thread.join(timeout=5)
    assert not state.capability_probe_thread.is_alive()

    calls: list[str] = []

    def boom(**kwargs):  # noqa: ANN003
        calls.append("collect")
        raise AssertionError("health 不应同步探测")

    monkeypatch.setattr("local_webpage_access.capability.collect_capability_report", boom)
    manager_env.app.state.capability_fragment = {
        "profile": "full",
        "overall": "degraded",
        "capabilities": {"managerDockerAccess": "permission_denied"},
        "action": "resume",
    }
    resp = manager_env.client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["overall"] == "degraded"
    assert calls == []


def test_manager_capability_probe_refreshes_periodically(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """BUG-379：manager lifespan 须周期刷新完整能力，并用停止事件收尾。"""
    import threading
    import time

    import local_webpage_access.manager_api as api_mod

    calls: list[float] = []
    ready = threading.Event()

    def fake_collect(**kwargs):  # noqa: ANN003
        from local_webpage_access.capability import CapabilityReport

        calls.append(time.monotonic())
        if len(calls) >= 3:
            ready.set()
        return CapabilityReport(
            profile="full",
            overall="ready",
            caddy_runtime="ready" if len(calls) >= 2 else "admin_unavailable",
            caddy_owner="ready" if len(calls) >= 2 else "unknown",
            caddy_workspace_access="ready" if len(calls) >= 2 else "unknown",
            manager_docker_access="ready",
            gateway_access="ready",
        )

    monkeypatch.setattr(api_mod, "_CAPABILITY_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(api_mod, "_CAPABILITY_REFRESH_INTERVAL", 0.05)
    monkeypatch.setattr("local_webpage_access.capability.collect_capability_report", fake_collect)
    monkeypatch.setattr(
        "local_webpage_access.capability.write_capability_cache", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.log_capability_probe", lambda *a, **k: None
    )

    # 重新创建 app，使 lifespan 使用缩短后的周期
    app = create_app(
        manager_env.workspace,
        manager_env.config,
        manager_env.registry,
        token=manager_env.token,
    )
    with TestClient(app):
        assert ready.wait(timeout=2.0), f"应至少刷新 3 次，实际 {len(calls)}"
        frag = app.state.capability_fragment
        assert frag["capabilities"]["caddyRuntime"] == "ready"
        # lifespan 退出后停止事件应终止后台线程，不再无限增长
        before = len(calls)
    time.sleep(0.25)
    assert len(calls) <= before + 1


def test_capability_refresh_interval_defaults_to_300() -> None:
    """§23.4.1：默认周期应为 300 秒，避免过密探测。"""
    import local_webpage_access.manager_api as api_mod

    assert api_mod._CAPABILITY_REFRESH_INTERVAL == 300.0
    assert api_mod._CAPABILITY_INITIAL_DELAY == 15.0


def test_capability_retry_backoff_defaults() -> None:
    """issue #29：短退避快探缺省 10s 起、封顶 60s。"""
    import local_webpage_access.manager_api as api_mod

    assert api_mod._CAPABILITY_RETRY_BASE == 10.0
    assert api_mod._CAPABILITY_RETRY_MAX == 60.0


def test_capability_fragment_docker_pending() -> None:
    """issue #29：片段判据覆盖 manager 自身与合并的 daemon 缓存字段。"""
    from local_webpage_access.manager_api import _capability_fragment_docker_pending

    assert _capability_fragment_docker_pending(None) is False
    assert _capability_fragment_docker_pending({}) is False
    assert _capability_fragment_docker_pending({"capabilities": {}}) is False
    ready = {"capabilities": {"dockerAccess": "ready", "daemonDockerAccess": "ready"}}
    assert _capability_fragment_docker_pending(ready) is False
    # unknown 不算 pending（服务未起/缓存缺失维持长周期，不空转快探）
    unknown = {"capabilities": {"daemonDockerAccess": "unknown"}}
    assert _capability_fragment_docker_pending(unknown) is False
    for key in ("dockerAccess", "managerDockerAccess", "daemonDockerAccess"):
        frag = {"capabilities": {key: "daemon_unavailable"}}
        assert _capability_fragment_docker_pending(frag) is True
        frag = {"capabilities": {key: "unavailable"}}
        assert _capability_fragment_docker_pending(frag) is True


def test_manager_capability_fast_retry_when_docker_pending(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """issue #29：Docker 未就绪时短退避快探，恢复 ready 后回到长周期。"""
    import threading
    import time

    import local_webpage_access.manager_api as api_mod
    from local_webpage_access.capability import CapabilityReport

    calls = {"n": 0}
    became_ready = threading.Event()

    def fake_collect(**kwargs):  # noqa: ANN003
        calls["n"] += 1
        pending = calls["n"] < 5
        if not pending:
            became_ready.set()
        state = "daemon_unavailable" if pending else "ready"
        return CapabilityReport(
            profile="full",
            overall="unready" if pending else "ready",
            docker_access=state,
            manager_docker_access=state,
            daemon_docker_access=state,
            caddy_binary="ready",
            caddy_runtime="ready",
            caddy_owner="lwa_service_user",
            caddy_workspace_access="ready",
            gateway_access="ready",
            details={"role": "manager"},
        )

    monkeypatch.setattr(api_mod, "_CAPABILITY_INITIAL_DELAY", 0.05)
    monkeypatch.setattr(api_mod, "_CAPABILITY_REFRESH_INTERVAL", 60.0)
    monkeypatch.setattr(api_mod, "_CAPABILITY_RETRY_BASE", 0.05)
    monkeypatch.setattr(api_mod, "_CAPABILITY_RETRY_MAX", 0.1)
    monkeypatch.setattr("local_webpage_access.capability.collect_capability_report", fake_collect)
    monkeypatch.setattr(
        "local_webpage_access.capability.write_capability_cache", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.log_capability_probe", lambda *a, **k: None
    )

    # 重新创建 app，使 lifespan 使用缩短后的退避参数
    app = create_app(
        manager_env.workspace,
        manager_env.config,
        manager_env.registry,
        token=manager_env.token,
    )
    with TestClient(app):
        # 未就绪期间走短退避：若仍是 60s 长周期，3s 内绝无可能探满 5 次
        assert became_ready.wait(timeout=3.0), f"快探未生效，实际 {calls['n']} 次"
        assert calls["n"] >= 5
        # ready 后回到 60s 长周期：至多再补一次按旧退避排好的探测
        time.sleep(0.5)
        assert calls["n"] <= 6


def test_manager_capability_backoff_takes_effect_immediately_after_transition(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """BUG-627：ready→unavailable 的那一轮探测后，下一次等待立即走短退避。

    旧实现先 wait(旧 delay) 再按本轮结果更新 delay——转换被发现后仍先
    空等一个长周期（生产 300s），短退避滞后一轮才生效。本测试把长周期缩到
    2s：第 3 轮发现 unavailable 后，第 4 轮必须在 1s 内到达。
    """
    import threading
    import time

    import local_webpage_access.manager_api as api_mod
    from local_webpage_access.capability import CapabilityReport

    calls = {"n": 0}
    third_seen = threading.Event()
    fourth_seen = threading.Event()
    t_third = {"v": None}

    def fake_collect(**kwargs):  # noqa: ANN003
        calls["n"] += 1
        if calls["n"] == 3:
            t_third["v"] = time.monotonic()
            third_seen.set()
        if calls["n"] >= 4:
            fourth_seen.set()
        state = "ready" if calls["n"] < 3 else "daemon_unavailable"
        return CapabilityReport(
            profile="full",
            overall="ready" if state == "ready" else "unready",
            docker_access=state,
            manager_docker_access=state,
            daemon_docker_access=state,
            caddy_binary="ready",
            caddy_runtime="ready",
            caddy_owner="lwa_service_user",
            caddy_workspace_access="ready",
            gateway_access="ready",
            details={"role": "manager"},
        )

    monkeypatch.setattr(api_mod, "_CAPABILITY_INITIAL_DELAY", 0.02)
    monkeypatch.setattr(api_mod, "_CAPABILITY_REFRESH_INTERVAL", 2.0)
    monkeypatch.setattr(api_mod, "_CAPABILITY_RETRY_BASE", 0.02)
    monkeypatch.setattr(api_mod, "_CAPABILITY_RETRY_MAX", 0.05)
    monkeypatch.setattr("local_webpage_access.capability.collect_capability_report", fake_collect)
    monkeypatch.setattr(
        "local_webpage_access.capability.write_capability_cache", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.log_capability_probe", lambda *a, **k: None
    )

    app = create_app(
        manager_env.workspace,
        manager_env.config,
        manager_env.registry,
        token=manager_env.token,
    )
    with TestClient(app):
        # probe1 --0.02--> probe2(ready) --2.0--> probe3：前两次 ready，第三次 unavailable
        assert third_seen.wait(timeout=3.0), f"前序探测未按期发生（{calls['n']} 次）"
        assert fourth_seen.wait(timeout=1.0), (
            f"转换后短退避未立即生效（{calls['n']} 次）"
        )
        assert time.monotonic() - (t_third["v"] or 0.0) < 1.0


def test_manager_capability_tracks_caddy_ready_then_unready(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """BUG-379：周期刷新须反映 Caddy 后续恢复与掉线。"""
    import threading

    import local_webpage_access.manager_api as api_mod

    seq = {"n": 0}
    saw_ready = threading.Event()
    saw_unready = threading.Event()

    def fake_collect(**kwargs):  # noqa: ANN003
        from local_webpage_access.capability import CapabilityReport

        seq["n"] += 1
        # 1: unready → 2: ready → 3+: unready
        ready = seq["n"] == 2
        if ready:
            saw_ready.set()
        elif seq["n"] >= 3:
            saw_unready.set()
        return CapabilityReport(
            profile="full",
            overall="ready" if ready else "unready",
            caddy_runtime="ready" if ready else "admin_unavailable",
            caddy_owner="ready" if ready else "unknown",
            caddy_workspace_access="ready" if ready else "unknown",
            manager_docker_access="ready",
            gateway_access="ready" if ready else "admin_unavailable",
        )

    monkeypatch.setattr(api_mod, "_CAPABILITY_INITIAL_DELAY", 0.04)
    monkeypatch.setattr(api_mod, "_CAPABILITY_REFRESH_INTERVAL", 0.04)
    monkeypatch.setattr("local_webpage_access.capability.collect_capability_report", fake_collect)
    monkeypatch.setattr(
        "local_webpage_access.capability.write_capability_cache", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.log_capability_probe", lambda *a, **k: None
    )

    app = create_app(
        manager_env.workspace,
        manager_env.config,
        manager_env.registry,
        token=manager_env.token,
    )
    with TestClient(app):
        assert saw_ready.wait(timeout=2.0)
        assert app.state.capability_fragment["capabilities"]["caddyRuntime"] == "ready"
        assert saw_unready.wait(timeout=2.0)
        assert app.state.capability_fragment["capabilities"]["caddyRuntime"] == "admin_unavailable"


def test_capability_refresh_single_flight(manager_env: EnvBundle, monkeypatch) -> None:
    """BUG-379：并发 refresh 只跑一次探测，共享结果。"""
    import threading
    import time

    from local_webpage_access.capability import CapabilityReport

    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def slow_collect(**kwargs):  # noqa: ANN003
        calls["n"] += 1
        started.set()
        assert release.wait(timeout=2.0)
        time.sleep(0.02)
        return CapabilityReport(
            profile="full",
            overall="ready",
            manager_docker_access="ready",
            caddy_runtime="ready",
            gateway_access="ready",
        )

    monkeypatch.setattr("local_webpage_access.capability.collect_capability_report", slow_collect)
    monkeypatch.setattr(
        "local_webpage_access.capability.write_capability_cache", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.log_capability_probe", lambda *a, **k: None
    )
    # 禁止 lifespan 后台抢先探测，专注单飞语义
    import local_webpage_access.manager_api as api_mod

    monkeypatch.setattr(api_mod, "_CAPABILITY_INITIAL_DELAY", 60.0)
    monkeypatch.setattr(api_mod, "_CAPABILITY_REFRESH_INTERVAL", 60.0)

    app = create_app(
        manager_env.workspace,
        manager_env.config,
        manager_env.registry,
        token=manager_env.token,
    )
    refresh = app.state.refresh_capability_cache
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(refresh())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    with TestClient(app):
        # 等 lifespan 首次探测进入 slow_collect 或直接发起并发
        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        assert started.wait(timeout=2.0)
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

    assert errors == []
    assert len(results) == 2
    assert calls["n"] == 1
    assert results[0]["capabilities"]["caddyRuntime"] == "ready"
    assert results[1]["capabilities"]["caddyRuntime"] == "ready"


def test_capability_probe_failure_keeps_disk_cache(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """BUG-379：探测失败不覆盖磁盘快照，内存 overall 须降为 unknown。"""
    import time

    from local_webpage_access.capability import CapabilityReport, write_capability_cache
    import local_webpage_access.manager_api as api_mod

    # 只启动被测 app，避免 manager_env 的另一条后台探测覆盖同一磁盘快照。
    write_capability_cache(
        workspace.root,
        "manager",
        CapabilityReport(
            profile="full",
            overall="ready",
            manager_docker_access="ready",
            caddy_runtime="ready",
            gateway_access="ready",
        ),
    )
    cache_path = workspace.root / "run" / "capability-manager.json"
    before = cache_path.read_text(encoding="utf-8")

    def boom(**kwargs):  # noqa: ANN003
        raise RuntimeError("probe down")

    monkeypatch.setattr("local_webpage_access.capability.collect_capability_report", boom)
    monkeypatch.setattr(api_mod, "_CAPABILITY_INITIAL_DELAY", 60.0)
    monkeypatch.setattr(api_mod, "_CAPABILITY_REFRESH_INTERVAL", 60.0)

    app = create_app(
        workspace,
        config,
        registry,
        token=ensure_token(workspace),
    )
    with TestClient(app):
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if app.state.capability_fragment.get("overall") == "unknown":
                break
            time.sleep(0.02)
        assert app.state.capability_fragment.get("overall") == "unknown"
        assert "capability_probe_failed" in str(app.state.capability_fragment.get("action") or "")
        assert cache_path.read_text(encoding="utf-8") == before


def test_health_overlays_fresh_gateway_access_from_cache(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """BUG-277：health 启动缓存 gatewayAccess 陈旧时，应廉价合并新鲜 gateway 缓存。"""
    from local_webpage_access.capability import CapabilityReport, write_capability_cache

    calls: list[str] = []

    def boom(**kwargs):  # noqa: ANN003
        calls.append("collect")
        raise AssertionError("health 不应同步探测")

    monkeypatch.setattr("local_webpage_access.capability.collect_capability_report", boom)
    # 跳过「gateway 进程存活」检查，专注缓存合并语义
    monkeypatch.setattr(
        "local_webpage_access.capability._backend_role_alive", lambda *_a, **_k: True
    )

    manager_env.app.state.capability_fragment = {
        "profile": "default",
        "overall": "ready",
        "serviceUser": "tester",
        "capabilities": {
            "managerDockerAccess": "ready",
            "gatewayAccess": "admin_unavailable",
        },
        "action": None,
    }
    write_capability_cache(
        manager_env.workspace.root,
        "gateway",
        CapabilityReport(gateway_access="ready", overall="ready"),
    )

    # TestClient 默认 host=testclient（非回环）；需鉴权才返回 capabilities
    body = manager_env.client.get("/api/health", headers=manager_env.auth_headers()).json()
    assert body["ok"] is True
    assert body["capabilities"]["gatewayAccess"] == "ready"
    assert calls == []


def test_capability_refresh_merges_daemon_and_gateway_caches(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """BUG-271：GET /api/capability?refresh=true 应汇总 daemon/gateway 能力缓存。"""
    from local_webpage_access.capability import CapabilityReport, write_capability_cache

    ws = manager_env.workspace
    write_capability_cache(
        ws.root,
        "daemon",
        CapabilityReport(daemon_docker_access="ready"),
    )
    write_capability_cache(
        ws.root,
        "gateway",
        CapabilityReport(gateway_access="ready"),
    )
    monkeypatch.setattr(
        "local_webpage_access.capability._backend_role_alive",
        lambda _root, role: role in ("daemon", "gateway"),
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.probe_docker_access_state",
        lambda: "ready",
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.probe_caddy_binary_state",
        lambda: "ready",
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.probe_caddy_runtime_fields",
        lambda _root: ("ready", "lwa_service_user", "fenix", "ready"),
    )

    def _refresh():
        return manager_env.client.get(
            "/api/capability",
            params={"refresh": "true"},
            headers=manager_env.auth_headers(),
        )

    # 管理页启动时的后台探测可能已在 monkeypatch 之前进入单飞。
    # 第一次 refresh 可能共享那次真实 Docker 结果（CI 上 Engine 28 为
    # version_unsupported）；等它结束后再刷新，才断言补丁后的 manager 探测。
    drained = _refresh()
    assert drained.status_code == 200, drained.text
    resp = _refresh()
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    caps = body["capabilities"]
    assert caps["daemonDockerAccess"] == "ready"
    assert caps["gatewayAccess"] == "ready"
    assert caps["managerDockerAccess"] == "ready"


def test_container_lifecycle_blocked_when_docker_permission_denied(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """BUG-237：Docker 能力降级时后端拒绝容器 start/stop，不可仅靠前端阻断。"""
    from local_webpage_access.capability import CapabilityReport
    from tests.scripts._helpers import make_container_manifest

    ws = manager_env.workspace
    cid = "api-cap-block"
    ws.ensure_app_dirs(cid)
    manifest = make_container_manifest(cid)
    manifest.container.hostPort = 21101
    manifest.save(ws.app_manifest_path(cid))
    manager_env.registry.upsert_from_manifest(manifest)

    denied = CapabilityReport(
        profile="full",
        overall="unready",
        docker_access="permission_denied",
        manager_docker_access="permission_denied",
        daemon_docker_access="permission_denied",
        cli_docker_access="ready",
        action="newgrp docker",
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **kwargs: denied,
    )
    called: list[str] = []
    monkeypatch.setattr(
        "local_webpage_access.lifecycle.start_instance",
        lambda *a, **k: called.append("start"),
    )
    resp = manager_env.client.post(
        f"/api/instances/{cid}/start",
        headers=manager_env.auth_headers(),
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "capability_denied"
    assert called == []

    # 静态实例不受 Docker 权限阻断
    monkeypatch.setattr(
        "local_webpage_access.lifecycle.start_instance",
        lambda *a, **k: called.append("static-start"),
    )
    resp_static = manager_env.client.post(
        f"/api/instances/{manager_env.instance_id}/start",
        headers=manager_env.auth_headers(),
    )
    assert resp_static.status_code == 200, resp_static.text
    assert called == ["static-start"]


def test_container_lifecycle_ignores_stale_instance_permission_when_live_ready(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """BUG-247：manager 实时 Docker 已恢复时，陈旧 runtimeAccess 不再 409。"""
    from local_webpage_access.capability import CapabilityReport
    from tests.scripts._helpers import make_container_manifest

    ws = manager_env.workspace
    iid = "api-cap-recovered"
    ws.ensure_app_dirs(iid)
    manifest = make_container_manifest(iid)
    manifest.container.hostPort = 21102
    manifest.save(ws.app_manifest_path(iid))
    manager_env.registry.upsert_from_manifest(manifest)
    manager_env.registry.update_status(
        iid,
        "stopped",
        observation_error="permission_denied",
        runtime_access="permission_denied",
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **_: CapabilityReport(
            profile="full",
            overall="ready",
            docker_access="ready",
            manager_docker_access="ready",
            daemon_docker_access="permission_denied",
        ),
    )
    called: list[str] = []
    monkeypatch.setattr(
        "local_webpage_access.lifecycle.start_instance",
        lambda *a, **k: called.append("start"),
    )
    monkeypatch.setattr("local_webpage_access.status.sync_status", lambda *a, **k: None)
    response = manager_env.client.post(
        f"/api/instances/{iid}/start", headers=manager_env.auth_headers()
    )
    assert response.status_code == 200, response.text
    assert called == ["start"]


# ---- 统计（WBS-22.05/06）----------------------------------------------------


def test_stats_returns_counts_and_host(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/stats", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["counts"]["total"] >= 1
    assert "static" in body["typeDistribution"]
    assert "host" in body
    assert "portPool" in body
    pp = body["portPool"]
    assert pp["start"] == 21000
    assert pp["end"] == 21050


def test_stats_includes_recoverable_status_counts(manager_env: EnvBundle, monkeypatch) -> None:
    """BUG-081：/api/stats counts 应含 gateway_down / config_invalid 可恢复态。"""
    from local_webpage_access.models import Status

    # 先置为非 pending/queued，确保 sync_status 会调用 observe_status
    manager_env.registry.update_status(manager_env.instance_id, "stopped")

    def fake_observe(ws, cfg, reg, iid):
        reg.update_status(iid, "gateway_down")
        return Status.GATEWAY_DOWN

    monkeypatch.setattr("local_webpage_access.lifecycle.observe_status", fake_observe)
    resp = manager_env.client.get("/api/stats", headers=manager_env.auth_headers())
    body = resp.json()
    assert body["counts"]["gateway_down"] >= 1
    assert "config_invalid" in body["counts"]


# ---- 实例列表（WBS-22.03）---------------------------------------------------


def test_list_instances(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    instances = resp.json()["instances"]
    assert any(i["id"] == manager_env.instance_id for i in instances)


def test_list_instances_includes_stack_database_serving_and_resources(
    manager_env: EnvBundle,
) -> None:
    """BUG-028/035：列表 API 应提供前端列所需字段。"""
    manager_env.registry.upsert_resources(
        manager_env.instance_id,
        source_size_bytes=10,
        public_size_bytes=20,
        data_size_bytes=30,
        last_memory_bytes=4096,
        last_cpu_percent=1.25,
    )
    resp = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    row = next(i for i in resp.json()["instances"] if i["id"] == manager_env.instance_id)
    assert "stack" in row
    assert "database" in row
    assert row["servingMode"] == "shared-static"
    assert row["lastMemoryBytes"] == 4096
    assert row["lastCpuPercent"] == 1.25


# ---- 实例详情（WBS-22.04）---------------------------------------------------


def test_instance_detail(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get(
        f"/api/instances/{manager_env.instance_id}",
        headers=manager_env.auth_headers(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["instance"]["id"] == manager_env.instance_id
    assert body["manifest"] is not None
    assert "builds" in body
    assert "events" in body


def test_instance_detail_exposes_imp066_dev_server_warning(manager_env: EnvBundle) -> None:
    from local_webpage_access.models import EntryConfig
    from tests.scripts._helpers import make_container_manifest

    instance_id = "imp066-fallback"
    manifest = make_container_manifest(
        instance_id,
        entry=EntryConfig(start="flask --app app run"),
        preflightSummary="[预检警告] IMP-066：入口不可证明",
    )
    manifest.save(manager_env.workspace.app_manifest_path(instance_id))
    manager_env.registry.upsert_from_manifest(manifest)

    resp = manager_env.client.get(
        f"/api/instances/{instance_id}", headers=manager_env.auth_headers()
    )
    assert resp.status_code == 200
    warning = resp.json()["devServerWarning"]
    assert "IMP-066" in warning
    assert "开发服务器" in warning

    manifest.entry = EntryConfig(start="gunicorn app:app")
    manifest.save(manager_env.workspace.app_manifest_path(instance_id))
    resp = manager_env.client.get(
        f"/api/instances/{instance_id}", headers=manager_env.auth_headers()
    )
    assert resp.json()["devServerWarning"] is None


def test_instance_detail_returns_camel_case_builds_and_events(
    manager_env: EnvBundle,
) -> None:
    """BUG-043：详情接口字段应与前端读取的 camelCase 匹配。"""
    build_id = manager_env.registry.add_build(
        manager_env.instance_id, status="running", started_at="2026-07-06T01:00:00"
    )
    manager_env.registry.finish_build(build_id, status="failed", error_summary="boom")
    manager_env.registry.add_event(manager_env.instance_id, "scan", "done")

    resp = manager_env.client.get(
        f"/api/instances/{manager_env.instance_id}",
        headers=manager_env.auth_headers(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["builds"][0]["startedAt"]
    assert body["builds"][0]["errorSummary"] == "boom"
    scan_event = next(ev for ev in body["events"] if ev["eventType"] == "scan")
    assert scan_event["createdAt"]


def test_instance_detail_not_found(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get(
        "/api/instances/nonexistent-id", headers=manager_env.auth_headers()
    )
    assert resp.status_code == 404


def test_instance_detail_rejects_invalid_id(manager_env: EnvBundle) -> None:
    """非法 slug 应被 validate_instance_id 拦截（BUG-025）。"""
    resp = manager_env.client.get("/api/instances/..%2Fetc", headers=manager_env.auth_headers())
    assert resp.status_code in (400, 404)


def test_instance_detail_rejects_invalid_id_with_400(
    manager_env: EnvBundle,
) -> None:
    """BUG-044：非法实例 ID 应返回 400，而不是 500。"""
    resp = manager_env.client.get("/api/instances/Bad_ID", headers=manager_env.auth_headers())
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_request"


# ---- 日志（WBS-22.07）-------------------------------------------------------


def test_logs_returns_available_and_content(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get(
        f"/api/instances/{manager_env.instance_id}/logs?category=run&tail=50",
        headers=manager_env.auth_headers(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["instanceId"] == manager_env.instance_id
    assert body["category"] == "run"
    assert "available" in body
    assert "content" in body


def test_logs_rejects_invalid_category(manager_env: EnvBundle) -> None:
    """BUG-040：日志分类不得允许路径穿越。"""
    resp = manager_env.client.get(
        f"/api/instances/{manager_env.instance_id}/logs?category=..%2F..%2Fsecret",
        headers=manager_env.auth_headers(),
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_request"


# ---- 资源（WBS-22.06）-------------------------------------------------------


def test_instance_resources(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get(
        f"/api/instances/{manager_env.instance_id}/resources",
        headers=manager_env.auth_headers(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["instanceId"] == manager_env.instance_id
    assert "resources" in body


# ---- pending 列表（WBS-22.09）-----------------------------------------------


def test_pending_list(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/pending", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert "pending" in body
    assert "failed" in body
    # 导入的静态实例默认不是 pending（determinable），但也可能未被启动；
    # 这里只验证结构，不强断言内容


def test_stats_syncs_status_before_counting(manager_env: EnvBundle, monkeypatch) -> None:
    """BUG-030：/api/stats 读取前应先 sync_status。"""
    from local_webpage_access.models import Status

    manager_env.registry.update_status(manager_env.instance_id, "running")

    def fake_observe(ws, cfg, reg, iid):
        reg.update_status(iid, "stopped")
        return Status.STOPPED

    monkeypatch.setattr("local_webpage_access.lifecycle.observe_status", fake_observe)
    resp = manager_env.client.get("/api/stats", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    assert resp.json()["counts"]["stopped"] >= 1


def test_pending_syncs_status_before_listing(manager_env: EnvBundle, monkeypatch) -> None:
    """BUG-030：/api/pending 读取前应先 sync_status。"""
    from local_webpage_access.models import Status

    manager_env.registry.update_status(manager_env.instance_id, "running")

    def fake_observe(ws, cfg, reg, iid):
        reg.update_status(iid, "failed")
        return Status.FAILED

    monkeypatch.setattr("local_webpage_access.lifecycle.observe_status", fake_observe)
    resp = manager_env.client.get("/api/pending", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert any(i["id"] == manager_env.instance_id for i in body["failed"])


# ---- 端口池（WBS-22.10）-----------------------------------------------------


def test_port_pool(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/port-pool", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    pp = resp.json()["portPool"]
    assert pp["start"] == 21000
    assert pp["end"] == 21050
    assert pp["total"] == 51
    assert pp["allocated"] >= 0
    assert "ports" in pp


def test_bug1572_port_pool_conflicts_exclude_normal_allocations_and_reservations(
    manager_env: EnvBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1572：正常登记/保留端口不算冲突，仅系统占用/未知进入 conflicts。"""
    manager_env.registry.allocate_port(manager_env.instance_id, 21000)
    base = manager_env.client.get("/api/port-pool", headers=manager_env.auth_headers())
    assert base.status_code == 200
    pool = base.json()["portPool"]
    assert pool["registryPorts"] == [21000]
    assert pool["conflicts"] == []

    from types import SimpleNamespace

    import local_webpage_access.ports as ports_mod

    def fake_capacity(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            reserved_ledger_error=None,
            to_dict=lambda: {
                "poolStart": 21000,
                "poolEnd": 21050,
                "total": 51,
                "registryPorts": [21000],
                "reservedPorts": [21001],
                "occupiedPorts": [21000, 21001],
                "bookedFree": 49,
                "systemInUse": [21002],
                "systemUnknown": [21003],
                "bindable": 47,
                "probeEnabled": True,
                "reservedLedgerError": None,
            },
        )

    monkeypatch.setattr(ports_mod, "inspect_port_pool_capacity", fake_capacity)
    resp = manager_env.client.get("/api/port-pool?probe=1", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    probed = resp.json()["portPool"]
    assert probed["conflicts"] == [
        {"port": 21002, "reasons": ["system_in_use"], "instanceId": None},
        {"port": 21003, "reasons": ["system_unknown"], "instanceId": None},
    ]
    assert all(
        reason not in ("registry_allocated", "reserved_ledger")
        for item in probed["conflicts"]
        for reason in item["reasons"]
    )


def test_bug1572_unreadable_ledger_is_reported_once_not_as_per_port_conflicts(
    manager_env: EnvBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1572：保留账本不可读只整体报错，不把每个候选端口都列为冲突。"""
    import local_webpage_access.visibility_store as store_mod

    def broken_ledger(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("ledger broken")

    monkeypatch.setattr(store_mod, "reserved_ports", broken_ledger)
    resp = manager_env.client.get("/api/port-pool", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    pool = resp.json()["portPool"]
    assert "ledger broken" in pool["reservedLedgerError"]
    assert pool["bindable"] == 0
    assert pool["occupancy"]["systemUnknown"]
    assert pool["conflicts"] == []


# ---- 操作（WBS-22.08）调用同一套 lifecycle --------------------------------


def test_start_operation_calls_lifecycle(manager_env: EnvBundle) -> None:
    """start API 应调用 lifecycle.start_instance（不真正起 Docker）。"""
    with pytest.MonkeyPatch.context() as mp:
        called: list[str] = []

        def fake_start(ws, cfg, reg, iid, **kwargs):
            called.append(iid)
            from local_webpage_access.models import InstanceManifest

            return InstanceManifest.load(ws.app_manifest_path(iid))

        mp.setattr("local_webpage_access.lifecycle.start_instance", fake_start)
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/start",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200, resp.text
    assert called == [manager_env.instance_id]
    assert resp.json()["action"] == "start"


# ---- C.R03：降级确认交互 ------------------------------------------------------


def test_start_returns_pending_confirmation(manager_env: EnvBundle) -> None:
    """C.R03：confirm 策略下 top-1 失败 -> 返回 pendingConfirmation 结构。"""

    def fake_start_confirm(ws, cfg, reg, iid, **kwargs):
        if kwargs.get("fallback_policy", "confirm") == "confirm":
            from local_webpage_access.lifecycle import FallbackConfirmationRequired

            raise FallbackConfirmationRequired(
                iid,
                primary_failure="build failed",
                equivalent_candidates=[
                    {"index": 2, "kind": "python", "confidenceTier": "fallback"},
                ],
            )
        from local_webpage_access.models import InstanceManifest

        return InstanceManifest.load(ws.app_manifest_path(iid))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("local_webpage_access.lifecycle.start_instance", fake_start_confirm)
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/start",
            headers=manager_env.auth_headers(),
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["pendingConfirmation"] is True
    assert body["instanceId"] == manager_env.instance_id
    assert "build failed" in body["primaryFailure"]
    assert len(body["equivalentCandidates"]) == 1


def test_confirm_fallback_endpoint_uses_auto_equivalent(
    manager_env: EnvBundle,
) -> None:
    """C.R03：confirm-fallback 端点以 auto-equivalent 策略重试。"""
    policy_used: list[str] = []

    def fake_start_track(ws, cfg, reg, iid, **kwargs):
        policy_used.append(kwargs.get("fallback_policy", "confirm"))
        from local_webpage_access.models import InstanceManifest

        return InstanceManifest.load(ws.app_manifest_path(iid))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("local_webpage_access.lifecycle.start_instance", fake_start_track)
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/confirm-fallback",
            headers=manager_env.auth_headers(),
        )

    assert resp.status_code == 200
    assert resp.json()["action"] == "start"
    assert policy_used == ["auto-equivalent"]


def test_start_accepts_fallback_policy_query_param(
    manager_env: EnvBundle,
) -> None:
    """C.R03：start API 接受 fallback_policy 查询参数并透传给 lifecycle。"""
    policy_used: list[str] = []

    def fake_start_track(ws, cfg, reg, iid, **kwargs):
        policy_used.append(kwargs.get("fallback_policy", "confirm"))
        from local_webpage_access.models import InstanceManifest

        return InstanceManifest.load(ws.app_manifest_path(iid))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("local_webpage_access.lifecycle.start_instance", fake_start_track)
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/start?fallback_policy=auto-equivalent",
            headers=manager_env.auth_headers(),
        )

    assert resp.status_code == 200
    assert policy_used == ["auto-equivalent"]


def test_stop_operation_calls_lifecycle(manager_env: EnvBundle) -> None:
    with pytest.MonkeyPatch.context() as mp:
        called: list[str] = []
        mp.setattr(
            "local_webpage_access.lifecycle.stop_instance_op",
            lambda ws, cfg, reg, iid: called.append(iid),
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/stop",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200
    assert called == [manager_env.instance_id]


def test_restart_operation_calls_lifecycle(manager_env: EnvBundle) -> None:
    with pytest.MonkeyPatch.context() as mp:
        called: list[str] = []
        mp.setattr(
            "local_webpage_access.lifecycle.restart_instance",
            lambda ws, cfg, reg, iid: called.append(iid),
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/restart",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200
    assert called == [manager_env.instance_id]


def test_rebuild_operation_force_true_forwards_force_hooks(
    manager_env: EnvBundle,
) -> None:
    captured: dict[str, object] = {}

    def _fake_rebuild(ws, cfg, reg, iid, out=None, force_hooks=False):
        captured["force_hooks"] = force_hooks

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "local_webpage_access.lifecycle.rebuild_instance", _fake_rebuild
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/rebuild?force=true",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200, resp.text
    assert captured.get("force_hooks") is True


def test_rebuild_operation_calls_lifecycle(manager_env: EnvBundle) -> None:
    with pytest.MonkeyPatch.context() as mp:
        called: list[str] = []
        mp.setattr(
            "local_webpage_access.lifecycle.rebuild_instance",
            # issue #8：rebuild_instance 新增可选 out 参数透出源码陈旧警告
            lambda ws, cfg, reg, iid, out=None: called.append(iid),
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/rebuild",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200
    assert called == [manager_env.instance_id]
    assert "sourceStaleWarnings" not in resp.json()


def test_rebuild_operation_forwards_expected_desired_state(
    manager_env: EnvBundle,
) -> None:
    captured: dict[str, object] = {}

    def _fake_rebuild(ws, cfg, reg, iid, out=None, expected_desired_state=None):
        captured["expected_desired_state"] = expected_desired_state

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "local_webpage_access.lifecycle.rebuild_instance", _fake_rebuild
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/rebuild?expectedDesiredState=running",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200, resp.text
    assert captured.get("expected_desired_state") == "running"


def test_rebuild_state_conflict_maps_409(manager_env: EnvBundle) -> None:
    from local_webpage_access.errors import LifecycleError

    def _conflict(ws, cfg, reg, iid, out=None, expected_desired_state=None):
        raise LifecycleError(
            "运行状态已变化",
            code="state_conflict",
            expected=expected_desired_state,
            actual="stopped",
        )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "local_webpage_access.lifecycle.rebuild_instance", _conflict
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/rebuild?expectedDesiredState=running",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 409, resp.text
    error = resp.json()["error"]
    assert error["code"] == "state_conflict"
    assert error.get("detail") == {"expected": "running", "actual": "stopped"}


# ---- 评审 1/2/4/5/6/7/9/10/11 的其余回归见 test_review_fixes_v0119.py ----

def test_rebuild_operation_surfaces_staleness_warnings(manager_env: EnvBundle) -> None:
    """issue #8：rebuild 响应携带源码陈旧警告字段（不阻断重建）。"""

    def _fake_rebuild(ws, cfg, reg, iid, out=None):
        if out is not None:
            out.append("源码目录与 current/ 不一致（上次同步后源码已变更）")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "local_webpage_access.lifecycle.rebuild_instance", _fake_rebuild
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/rebuild",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200
    assert resp.json()["sourceStaleWarnings"] == [
        "源码目录与 current/ 不一致（上次同步后源码已变更）"
    ]


def test_cancel_build_operation_returns_outcome(manager_env: EnvBundle) -> None:
    """IMP-039：cancel-build API 返回结构化 outcome，不假报成功。"""
    from local_webpage_access.build_queue import CancelResult

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "local_webpage_access.lifecycle.cancel_build",
            lambda ws, cfg, reg, iid: CancelResult(
                instance_id=iid,
                outcome="noop",
                message="无活动构建",
            ),
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/cancel-build",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["action"] == "cancel-build"
    assert body["outcome"] == "noop"


def test_cancel_build_failed_returns_409(manager_env: EnvBundle) -> None:
    from local_webpage_access.build_queue import CancelResult

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "local_webpage_access.lifecycle.cancel_build",
            lambda ws, cfg, reg, iid: CancelResult(
                instance_id=iid,
                outcome="cancel_failed",
                message="取消超时",
            ),
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/cancel-build",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "cancel_failed"


def test_recover_operation_calls_lifecycle(manager_env: EnvBundle) -> None:
    """DEV-043：recover API 应调用 lifecycle.recover_instance（一键恢复网关不可达实例）。"""
    with pytest.MonkeyPatch.context() as mp:
        called: list[str] = []
        mp.setattr(
            "local_webpage_access.lifecycle.recover_instance",
            lambda ws, cfg, reg, iid: called.append(iid),
        )
        resp = manager_env.client.post(
            f"/api/instances/{manager_env.instance_id}/recover",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200, resp.text
    assert called == [manager_env.instance_id]
    assert resp.json()["action"] == "recover"


def test_operation_not_found(manager_env: EnvBundle) -> None:
    resp = manager_env.client.post(
        "/api/instances/no-such-id/start", headers=manager_env.auth_headers()
    )
    assert resp.status_code == 404


# ---- IMP-009：实例 zip 原地更新（管理页 API）----------------------------------


def test_update_endpoint_replaces_content(manager_env: EnvBundle) -> None:
    """POST /api/instances/{id}/update：原地覆盖 current/，返回 rebuilt=True。"""
    iid = manager_env.instance_id
    # 在 inbox 放一个 v2 zip
    v2_zip = manager_env.workspace.inbox / "v2.zip"
    _make_static_zip(v2_zip, html="<h1>v2 from api</h1>")

    resp = manager_env.client.post(
        f"/api/instances/{iid}/update",
        headers=manager_env.auth_headers(),
        json={"zipPath": "v2.zip"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["action"] == "update"
    assert body["skipped"] is False
    assert body["rebuilt"] is True
    assert body["restarted"] is False  # 实例未 running，无需 restart
    # current/ 内容已更新
    idx = manager_env.workspace.app_current(iid) / "index.html"
    assert "v2 from api" in idx.read_text()


def test_update_endpoint_same_hash_skips(manager_env: EnvBundle) -> None:
    """相同 hash 的 zip → skipped=True，不 rebuild。"""
    iid = manager_env.instance_id
    # 用与导入时相同的 zip 内容（inbox/static.zip 已存在）
    resp = manager_env.client.post(
        f"/api/instances/{iid}/update",
        headers=manager_env.auth_headers(),
        json={"zipPath": "static.zip"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["skipped"] is True
    assert body["rebuilt"] is False


def test_update_endpoint_missing_zippath_400(manager_env: EnvBundle) -> None:
    """缺少 zipPath → 400。"""
    iid = manager_env.instance_id
    resp = manager_env.client.post(
        f"/api/instances/{iid}/update",
        headers=manager_env.auth_headers(),
        json={},
    )
    assert resp.status_code == 400


def test_update_endpoint_rejects_relative_path_escape(
    manager_env: EnvBundle,
) -> None:
    """相对 zipPath 只能解析到 inbox/ 内，../ 逃逸应返回 400。"""
    iid = manager_env.instance_id
    outside_inbox = manager_env.workspace.root / "escape.zip"
    _make_static_zip(outside_inbox, html="<h1>escaped</h1>")

    before = (manager_env.workspace.app_current(iid) / "index.html").read_text()
    resp = manager_env.client.post(
        f"/api/instances/{iid}/update",
        headers=manager_env.auth_headers(),
        json={"zipPath": "../escape.zip"},
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_request"
    assert (manager_env.workspace.app_current(iid) / "index.html").read_text() == before


def test_update_endpoint_rejects_absolute_path_outside_inbox(
    manager_env: EnvBundle, tmp_path: Path
) -> None:
    """绝对 zipPath 也必须位于 inbox/ 内，不能更新任意本机 zip。"""
    iid = manager_env.instance_id
    external_zip = tmp_path / "outside.zip"
    _make_static_zip(external_zip, html="<h1>absolute outside</h1>")

    before = (manager_env.workspace.app_current(iid) / "index.html").read_text()
    resp = manager_env.client.post(
        f"/api/instances/{iid}/update",
        headers=manager_env.auth_headers(),
        json={"zipPath": str(external_zip)},
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_request"
    assert (manager_env.workspace.app_current(iid) / "index.html").read_text() == before


def test_update_endpoint_not_found(manager_env: EnvBundle) -> None:
    """更新不存在的实例 → 404。"""
    v2_zip = manager_env.workspace.inbox / "v2.zip"
    _make_static_zip(v2_zip, html="<h1>v2</h1>")
    resp = manager_env.client.post(
        "/api/instances/no-such-id/update",
        headers=manager_env.auth_headers(),
        json={"zipPath": "v2.zip"},
    )
    assert resp.status_code == 404


def test_update_endpoint_restart_when_running(manager_env: EnvBundle) -> None:
    """实例 running 时更新 → API 自动 restart（restarted=True）。"""
    from local_webpage_access.models import DesiredState, InstanceManifest

    iid = manager_env.instance_id
    # 模拟已启动：manifest desiredState=running
    mpath = manager_env.workspace.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    m.desiredState = DesiredState.RUNNING
    m.save(mpath)

    v2_zip = manager_env.workspace.inbox / "v2.zip"
    _make_static_zip(v2_zip, html="<h1>v2 running</h1>")

    with pytest.MonkeyPatch.context() as mp:
        restarted: list[str] = []
        mp.setattr(
            "local_webpage_access.lifecycle.restart_instance",
            lambda ws, cfg, reg, _iid: restarted.append(_iid),
        )
        resp = manager_env.client.post(
            f"/api/instances/{iid}/update",
            headers=manager_env.auth_headers(),
            json={"zipPath": "v2.zip"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["restarted"] is True
    assert body.get("rebuiltRuntime") is False
    assert restarted == [iid]


def test_update_endpoint_container_rebuild_when_running(
    manager_env: EnvBundle,
) -> None:
    """DEV-067：容器 running 更新 → API 走 rebuild，不走轻量 restart。"""
    from local_webpage_access.importer import Importer
    from local_webpage_access.models import DesiredState, InstanceManifest

    # 导入一个 python 容器实例
    api_zip = manager_env.workspace.inbox / "api.zip"
    with zipfile.ZipFile(api_zip, "w") as zf:
        zf.writestr("requirements.txt", "fastapi\nuvicorn\n")
        zf.writestr("main.py", "app=1\n")
    importer = Importer(manager_env.workspace, manager_env.config, manager_env.registry)
    iid = importer.import_zip(api_zip, name="api-upd").instance_id
    mpath = manager_env.workspace.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    m.desiredState = DesiredState.RUNNING
    assert m.container is not None
    m.container.containerId = "c-old"
    m.save(mpath)
    manager_env.registry.upsert_from_manifest(m)

    v2 = manager_env.workspace.inbox / "api-v2.zip"
    with zipfile.ZipFile(v2, "w") as zf:
        zf.writestr("requirements.txt", "fastapi\nuvicorn\n")
        zf.writestr("main.py", "app=2\n")

    with pytest.MonkeyPatch.context() as mp:
        rebuilt: list[tuple[str, bool]] = []
        restarted: list[str] = []

        def _fake_rebuild(ws, cfg, reg, _iid, **kwargs):
            # DEV-170：API 源码更新与 import --update 同口径，重建前执行宿主预构建。
            rebuilt.append((_iid, bool(kwargs.get("host_build"))))

        mp.setattr(
            "local_webpage_access.lifecycle.rebuild_instance", _fake_rebuild
        )
        mp.setattr(
            "local_webpage_access.lifecycle.restart_instance",
            lambda ws, cfg, reg, _iid: restarted.append(_iid),
        )
        resp = manager_env.client.post(
            f"/api/instances/{iid}/update",
            headers=manager_env.auth_headers(),
            json={"zipPath": "api-v2.zip"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rebuiltRuntime"] is True
    assert body["restarted"] is False
    assert body["needsRebuild"] is True
    assert rebuilt == [(iid, True)]
    assert restarted == []


# ---- 路径别名 API（IMP-006 / WBS-006.08~006.10）----------------------------


@pytest.fixture
def caddy_alias_gateway(monkeypatch):
    """用 Caddy 替身替换 ``path_alias.StaticGateway``（IMP-022）。

    别名设置类用例不依赖本机已安装/运行 caddy——无 caddy 的 CI 上
    ``detect_backend()`` 会回 builtin 触发 400，使本应成功的用例误报失败。
    此 fixture 强制走 caddy 分支并桩掉 reload，保持用例可移植。
    """
    from local_webpage_access import path_alias

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def is_enabled(self, iid):
            return False

        def generate_alias_config(self, iid, alias, hp, **kwargs):
            p = self.ws.app_alias_config(iid)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"reverse_proxy 127.0.0.1:{hp}\n", encoding="utf-8")

        def reload_all(self):
            return None

        def remove_alias_config(self, iid):
            p = self.ws.app_alias_config(iid)
            if p.is_file():
                p.unlink()

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)
    monkeypatch.setattr(path_alias, "verify_alias_live", lambda *a, **k: None)


def test_path_alias_set_and_clear(manager_env: EnvBundle, caddy_alias_gateway) -> None:
    """PATCH path-alias：设置与清除别名，写入 manifest 与 API 响应。"""
    from local_webpage_access.models import InstanceManifest, RouteMode

    iid = manager_env.instance_id
    resp = manager_env.client.patch(
        f"/api/instances/{iid}/path-alias",
        headers=manager_env.auth_headers(),
        json={"alias": "demo-alias"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["alias"] == "demo-alias"
    assert body["action"] == "path-alias"
    assert body["instance"]["routeHost"] == "demo-alias"

    manifest = InstanceManifest.load(manager_env.workspace.app_manifest_path(iid))
    assert manifest.static is not None
    assert manifest.static.routeMode == RouteMode.NAME.value
    assert manifest.static.routeHost == "demo-alias"
    assert manifest.network is not None
    assert manifest.network.routeHost == "demo-alias"

    resp2 = manager_env.client.patch(
        f"/api/instances/{iid}/path-alias",
        headers=manager_env.auth_headers(),
        json={"alias": None},
    )
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["alias"] is None
    manifest = InstanceManifest.load(manager_env.workspace.app_manifest_path(iid))
    assert manifest.static.routeMode == RouteMode.PORT.value
    assert manifest.static.routeHost is None


def test_path_alias_rejects_reserved_slug(manager_env: EnvBundle) -> None:
    resp = manager_env.client.patch(
        f"/api/instances/{manager_env.instance_id}/path-alias",
        headers=manager_env.auth_headers(),
        json={"alias": "api"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_request"


def test_path_alias_rejects_duplicate_slug(manager_env: EnvBundle, caddy_alias_gateway) -> None:
    from local_webpage_access.importer import Importer

    zip2 = manager_env.workspace.inbox / "static2.zip"
    _make_static_zip(zip2, html="<h1>two</h1>")
    importer = Importer(manager_env.workspace, manager_env.config, manager_env.registry)
    second_id = importer.import_zip(str(zip2)).instance_id

    resp1 = manager_env.client.patch(
        f"/api/instances/{manager_env.instance_id}/path-alias",
        headers=manager_env.auth_headers(),
        json={"alias": "shared-slug"},
    )
    assert resp1.status_code == 200

    resp2 = manager_env.client.patch(
        f"/api/instances/{second_id}/path-alias",
        headers=manager_env.auth_headers(),
        json={"alias": "shared-slug"},
    )
    assert resp2.status_code == 400
    assert "占用" in resp2.json()["error"]["message"]


def test_path_alias_accepts_container_instance(manager_env: EnvBundle, caddy_alias_gateway) -> None:
    """IMP-014：容器实例（docker-compose）也可设置路径别名，写入 container.routeHost。"""
    from local_webpage_access.models import InstanceManifest
    from tests.scripts._helpers import make_container_manifest

    ws = manager_env.workspace
    cid = "api-alias-test"
    ws.ensure_app_dirs(cid)
    manifest = make_container_manifest(cid)
    # 容器需有 hostPort，别名 reverse_proxy 才有目标端口
    manifest.container.hostPort = 21100
    manifest.save(ws.app_manifest_path(cid))
    manager_env.registry.upsert_from_manifest(manifest)

    resp = manager_env.client.patch(
        f"/api/instances/{cid}/path-alias",
        headers=manager_env.auth_headers(),
        json={"alias": "api-alias"},
    )
    assert resp.status_code == 200
    # 别名已落 manifest.container.routeMode/routeHost（IMP-014）
    reloaded = InstanceManifest.load(ws.app_manifest_path(cid))
    assert reloaded.container is not None
    assert reloaded.container.routeMode == "name"
    assert reloaded.container.routeHost == "api-alias"


def test_path_alias_missing_field(manager_env: EnvBundle) -> None:
    resp = manager_env.client.patch(
        f"/api/instances/{manager_env.instance_id}/path-alias",
        headers=manager_env.auth_headers(),
        json={},
    )
    assert resp.status_code == 400


def test_path_alias_running_triggers_gateway_reload(
    manager_env: EnvBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """running 实例改别名应 regenerate 别名片段并 reload（mock gateway）。"""
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        NetworkConfig,
        StaticConfig,
    )

    iid = manager_env.instance_id
    mpath = manager_env.workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    manifest.desiredState = DesiredState.RUNNING
    manifest.static = StaticConfig(hostPort=21001, enabled=True)
    manifest.network = NetworkConfig(hostPort=21001)
    manifest.save(mpath)

    reloaded: list[bool] = []
    generated: list[tuple[str, str, int]] = []

    monkeypatch.setattr(
        "local_webpage_access.path_alias.StaticGateway.is_enabled",
        lambda self, instance_id: instance_id == iid,
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.StaticGateway.detect_backend",
        lambda self: "caddy",
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.StaticGateway.generate_alias_config",
        lambda self, instance_id, alias, host_port, **kw: generated.append(
            (instance_id, alias, host_port)
        ),
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.StaticGateway.reload_all",
        lambda self: reloaded.append(True),
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.verify_alias_live",
        lambda *a, **k: None,
    )

    resp = manager_env.client.patch(
        f"/api/instances/{iid}/path-alias",
        headers=manager_env.auth_headers(),
        json={"alias": "live-alias"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["gatewayReloaded"] is True
    assert resp.json()["aliasEntryEnabled"] is True
    assert generated == [(iid, "live-alias", 21001)]
    assert reloaded == [True]


def test_path_alias_reload_failure_does_not_persist(
    manager_env: EnvBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Caddy reload 失败 → API 500，manifest/registry 保持旧别名状态。"""
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        NetworkConfig,
        StaticConfig,
    )

    iid = manager_env.instance_id
    mpath = manager_env.workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    manifest.desiredState = DesiredState.RUNNING
    manifest.static = StaticConfig(
        hostPort=21001,
        enabled=True,
        routeMode="name",
        routeHost="keep-me",
    )
    manifest.network = NetworkConfig(hostPort=21001, routeHost="keep-me")
    manifest.save(mpath)
    manager_env.registry.upsert_static_site(
        iid,
        manifest.static.model_dump(),
    )

    monkeypatch.setattr(
        "local_webpage_access.path_alias.StaticGateway.is_enabled",
        lambda self, instance_id: instance_id == iid,
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.StaticGateway.detect_backend",
        lambda self: "caddy",
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.StaticGateway.generate_alias_config",
        lambda self, instance_id, alias, host_port, **kw: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.StaticGateway.reload_all",
        lambda self: (_ for _ in ()).throw(GatewayError("Caddy reload 失败")),
    )

    resp = manager_env.client.patch(
        f"/api/instances/{iid}/path-alias",
        headers=manager_env.auth_headers(),
        json={"alias": "should-not-stick"},
    )
    assert resp.status_code == 500

    saved = InstanceManifest.load(mpath)
    assert saved.static is not None
    assert saved.static.routeHost == "keep-me"
    site = manager_env.registry.get_static_site(iid)
    assert site is not None
    assert site["route_host"] == "keep-me"


def test_verification_get_and_patch(manager_env: EnvBundle) -> None:
    iid = manager_env.instance_id
    resp = manager_env.client.get(
        f"/api/instances/{iid}/verification",
        headers=manager_env.auth_headers(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["instanceId"] == iid
    assert "effectiveProbes" in body

    resp2 = manager_env.client.patch(
        f"/api/instances/{iid}/verification",
        headers=manager_env.auth_headers(),
        json={
            "disableAutoProbes": True,
            "probes": [{"path": "/ready", "expectedStatus": 204}],
        },
    )
    assert resp2.status_code == 200
    assert resp2.json()["overrides"]["disableAutoProbes"] is True
    assert resp2.json()["overrides"]["probes"][0]["path"] == "/ready"


def test_verification_patch_valid_probes_persist(manager_env: EnvBundle) -> None:
    """BUG-588：合法配置 200 正常保存，后续 GET 可见且进入 effectiveProbes。"""
    iid = manager_env.instance_id
    resp = manager_env.client.patch(
        f"/api/instances/{iid}/verification",
        headers=manager_env.auth_headers(),
        json={"probes": [{"path": "/healthz", "method": "GET", "expectedStatus": 200}]},
    )
    assert resp.status_code == 200

    resp_get = manager_env.client.get(
        f"/api/instances/{iid}/verification",
        headers=manager_env.auth_headers(),
    )
    assert resp_get.status_code == 200
    assert resp_get.json()["overrides"]["probes"][0]["path"] == "/healthz"
    assert any(p["path"] == "/healthz" for p in resp_get.json()["effectiveProbes"])


def test_verification_patch_rejects_invalid_probes(manager_env: EnvBundle) -> None:
    """BUG-588：非法探针配置返回 400 且不写盘，后续 GET 不受影响。"""
    from local_webpage_access.models import InstanceManifest

    iid = manager_env.instance_id
    for probe in (
        {"path": "/ready", "expectedStatus": "not-a-number"},  # 非数字状态码
        {"path": "ready"},  # path 不以 / 开头
        {"path": "/ready", "method": "FETCH"},  # 非法 method
        {"path": "/ready", "expectedStatus": 99},  # 超出 100..599
    ):
        resp = manager_env.client.patch(
            f"/api/instances/{iid}/verification",
            headers=manager_env.auth_headers(),
            json={"probes": [probe]},
        )
        assert resp.status_code == 400, probe

    # manifest 未被污染：GET 正常且无 overrides 落盘
    resp_get = manager_env.client.get(
        f"/api/instances/{iid}/verification",
        headers=manager_env.auth_headers(),
    )
    assert resp_get.status_code == 200
    assert resp_get.json()["overrides"] == {}
    saved = InstanceManifest.load(manager_env.workspace.app_manifest_path(iid))
    assert not getattr(saved, "verificationOverrides", None)


def test_path_alias_skip_compat_check_flag(
    manager_env: EnvBundle, caddy_alias_gateway, monkeypatch
) -> None:
    from local_webpage_access import path_alias
    from local_webpage_access.errors import RecognitionError

    calls = {"live": 0}

    def fake_live(*args, **kwargs):
        calls["live"] += 1
        raise RecognitionError("live verify blocked")

    monkeypatch.setattr(path_alias, "verify_alias_live", fake_live)
    monkeypatch.setattr(
        path_alias,
        "_apply_gateway_alias",
        lambda *a, **k: (True, True),
    )
    iid = manager_env.instance_id
    resp = manager_env.client.patch(
        f"/api/instances/{iid}/path-alias",
        headers=manager_env.auth_headers(),
        json={"alias": "skip-live", "skipCompatCheck": True},
    )
    assert resp.status_code == 200
    assert calls["live"] == 0
    assert resp.json().get("compatCheckSkipped") is True


# ---- 浏览量统计 API（IMP-024 / DEV-061）--------------------------------------


def test_pageviews_ingests_builtin_gateway_log(manager_env: EnvBundle) -> None:
    """builtin 模式：写入 gateway.log CLF 后，浏览量汇总与详情都应计数。"""
    # 切到 builtin 后端，使摄入读取 per-instance gateway.log
    manager_env.config.staticGateway = "builtin"
    iid = manager_env.instance_id
    log_path = manager_env.workspace.app_logs(iid) / "gateway.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        '127.0.0.1 - - [09/Jul/2026 10:00:00] "GET / HTTP/1.1" 200 -\n'
        '192.168.1.7 - - [09/Jul/2026 10:01:00] "GET /about HTTP/1.1" 200 -\n',
        encoding="utf-8",
    )

    resp = manager_env.client.get("/api/pageviews", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    pv = resp.json()["instances"].get(iid, {})
    assert pv.get("hits") == 2

    # 详情端点
    resp2 = manager_env.client.get(
        f"/api/instances/{iid}/pageviews", headers=manager_env.auth_headers()
    )
    assert resp2.status_code == 200
    detail = resp2.json()
    assert detail["instanceId"] == iid
    assert any(d["hits"] == 2 for d in detail["byDay"])
    assert len(detail["recent"]) == 2


def test_pageviews_detail_404_for_unknown_instance(manager_env: EnvBundle) -> None:
    """未知实例的详情端点返回 404（与实例详情一致）。"""
    resp = manager_env.client.get(
        "/api/instances/no-such-id/pageviews", headers=manager_env.auth_headers()
    )
    assert resp.status_code == 404


# ---- 静态资源托管（WBS-22.02 / WBS-23 前端）----------------------------------


def test_root_serves_index(manager_env: EnvBundle) -> None:
    """``/`` 返回管理页前端 ``index.html``（WBS-23）。"""
    resp = manager_env.client.get("/")
    assert resp.status_code == 200
    assert "Local Webpage Access" in resp.text
    assert "<html" in resp.text.lower()


def test_static_assets_served(manager_env: EnvBundle) -> None:
    """style.css / app.js 可被 StaticFiles 正常托管。"""
    for asset in ("/style.css", "/app.js"):
        resp = manager_env.client.get(asset)
        assert resp.status_code == 200, asset
        assert resp.text.strip()


def test_unknown_api_path_returns_401_or_404(manager_env: EnvBundle) -> None:
    resp = manager_env.client.get("/api/nonexistent-endpoint")
    # 无 token → 401；有 token → 404
    assert resp.status_code in (401, 404)


# ---- 错误码映射（BUG-033）--------------------------------------------------


def test_lwa_error_code_maps_client_errors_to_4xx() -> None:
    """BUG-033：客户端输入/配置类异常不得映射成 500。"""
    from local_webpage_access.errors import (
        ConfigError,
        PathError,
        RecognitionError,
        SchemaError,
        ZipImportError,
    )
    from local_webpage_access.manager_api import _lwa_error_code

    for exc in (
        ConfigError("bad config"),
        SchemaError("bad schema"),
        PathError("bad path"),
        ZipImportError("bad zip"),
        RecognitionError("cannot recognize"),
    ):
        code = _lwa_error_code(exc)
        assert code == "bad_request", exc


def test_lwa_error_code_maps_unavailable_to_503() -> None:
    """BUG-033：端口池耗尽 / Docker 不可用应映射 503，而非 500。"""
    from local_webpage_access.errors import DockerError, PortError
    from local_webpage_access.manager_api import _ERROR_STATUS, _lwa_error_code

    for exc in (PortError("pool exhausted"), DockerError("docker down")):
        code = _lwa_error_code(exc)
        assert code == "service_unavailable", exc
        assert _ERROR_STATUS[code] == 503


def test_lwa_error_code_maps_server_errors_to_500() -> None:
    """BUG-033：服务端处理失败仍为 500。"""
    from local_webpage_access.errors import (
        BuildError,
        GatewayError,
        HostingError,
        LifecycleError,
        RegistryError,
    )
    from local_webpage_access.manager_api import _lwa_error_code

    for exc in (
        RegistryError("db error"),
        GatewayError("gateway error"),
        BuildError("build failed"),
        LifecycleError("lifecycle error"),
        HostingError("hosting error"),
    ):
        assert _lwa_error_code(exc) == "internal", exc


def test_error_response_http_status_matches_code() -> None:
    """BUG-033：error_response 按错误码选 HTTP 状态，覆盖 4xx/5xx 全档。"""
    from local_webpage_access.manager_api import error_response

    assert error_response("bad_request", "x").status_code == 400
    assert error_response("not_found", "x").status_code == 404
    assert error_response("conflict", "x").status_code == 409
    assert error_response("data_nonempty", "x").status_code == 409
    assert error_response("unauthorized", "x").status_code == 401
    assert error_response("service_unavailable", "x").status_code == 503
    assert error_response("internal", "x").status_code == 500


def test_cli_manager_start_rejects_lan_binding_without_token(
    workspace_root: Path, monkeypatch
) -> None:
    """BUG-029：CLI 启动流程必须接入 validate_manager_binding。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from local_webpage_access.init_workspace import init_workspace

    # Linux/WSL 的 init 默认会拉起真实后台 manager 并颁发 token。
    # 本用例只验证前台 CLI 的无 token 绑定守卫，初始化不得先制造有 token 环境。
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager", lambda *args, **kwargs: None
    )
    init_workspace(workspace_root)
    # W03 起 init 默认生成回环新模型；本用例验证旧通配模型的无 token LAN 守卫。
    from local_webpage_access.config import example_config_text

    (workspace_root / "local-web.yml").write_text(example_config_text(), encoding="utf-8")
    monkeypatch.chdir(workspace_root)
    monkeypatch.setattr("local_webpage_access.manager_api.ensure_token", lambda ws: "")
    monkeypatch.setattr("local_webpage_access.manager_api.read_token", lambda ws: None)
    monkeypatch.setattr(
        "local_webpage_access.manager_api.run_manager",
        lambda *args, **kwargs: None,
    )

    result = CliRunner().invoke(app, ["manager", "start"])
    assert result.exit_code == 1
    assert "lan_bind_no_token" in result.output or "critical" in result.output


# ---- IMP-019：冗余实例 API + 管理页筛选（WBS-22.13）-------------------------


def _seed_redundant_duplicate(manager_env: EnvBundle) -> str:
    """导入第二个静态实例，并把它 original.zip 覆盖为首个实例同字节，
    使二者同指纹 → 第二个（更晚 created_at）成为冗余。"""
    from local_webpage_access.importer import Importer

    ws = manager_env.workspace
    zip2 = ws.inbox / "static-dup.zip"
    _make_static_zip(zip2, html="<h1>duplicate</h1>")
    importer = Importer(ws, manager_env.config, manager_env.registry)
    second_id = importer.import_zip(str(zip2)).instance_id
    # 覆盖 original.zip → 与首个实例同指纹
    first_zip = ws.app_original_zip(manager_env.instance_id)
    ws.app_original_zip(second_id).write_bytes(first_zip.read_bytes())
    return second_id


def test_instances_redundant_flag_false_when_unique(manager_env: EnvBundle) -> None:
    """IMP-019：唯一实例 redundant=false。"""
    resp = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    items = resp.json()["instances"]
    assert len(items) == 1
    assert items[0]["redundant"] is False
    assert items[0]["configLossReasons"] == []  # issue #31


def test_api_redundant_empty_when_unique(manager_env: EnvBundle) -> None:
    """IMP-019：无冗余时 GET /api/redundant 返回空。"""
    resp = manager_env.client.get("/api/redundant", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 0
    assert body["instances"] == []


def test_api_redundant_lists_duplicate(manager_env: EnvBundle) -> None:
    """IMP-019：同指纹的第二个实例被列为冗余（保留最早者）。"""
    dup_id = _seed_redundant_duplicate(manager_env)
    resp = manager_env.client.get("/api/redundant", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    ids = [i["id"] for i in body["instances"]]
    assert ids == [dup_id]
    assert manager_env.instance_id not in ids  # 最早者保留


def test_api_redundant_item_has_camel_case_keys(manager_env: EnvBundle) -> None:
    """IMP-019：冗余项字段为 camelCase（sourceZipHash / createdAt / configLossReasons）。

    BUG-639：新增 keeperId（同指纹组保留者），供批量清理锁内仅复核目标
    与保留者，避免逐目标全库重算指纹。
    """
    _seed_redundant_duplicate(manager_env)
    resp = manager_env.client.get("/api/redundant", headers=manager_env.auth_headers())
    item = resp.json()["instances"][0]
    assert set(item.keys()) == {"id", "name", "sourceZipHash", "createdAt",
                                "configLossReasons", "skipReasons", "updatedAt", "pathAlias",
                                "keeperId"}
    assert item["sourceZipHash"]  # 带指纹
    assert item["configLossReasons"] == []  # 纯静态导入无独立配置


def test_instances_redundant_flag_true_for_duplicate(manager_env: EnvBundle) -> None:
    """IMP-019：/api/instances 对冗余实例标记 redundant=true，最早者仍 false。"""
    dup_id = _seed_redundant_duplicate(manager_env)
    resp = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    by_id = {i["id"]: i for i in resp.json()["instances"]}
    assert by_id[manager_env.instance_id]["redundant"] is False
    assert by_id[dup_id]["redundant"] is True


def test_instances_config_loss_reasons_exposed(manager_env: EnvBundle) -> None:
    """issue #31：/api/instances 对配置了别名的冗余实例附 configLossReasons。"""
    dup_id = _seed_redundant_duplicate(manager_env)
    from local_webpage_access.models import InstanceManifest, RouteMode

    ws = manager_env.workspace
    manifest_path = ws.app_manifest_path(dup_id)
    manifest = InstanceManifest.load(manifest_path)
    manifest.static.routeMode = RouteMode.NAME.value
    manifest.static.routeHost = "dup-alias"
    manifest.save(manifest_path)

    resp = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    by_id = {i["id"]: i for i in resp.json()["instances"]}
    assert by_id[manager_env.instance_id]["configLossReasons"] == []
    reasons = by_id[dup_id]["configLossReasons"]
    assert any("dup-alias" in r for r in reasons)


def test_api_remove_single_instance(manager_env: EnvBundle) -> None:
    """IMP-019：POST /api/instances/{id}/remove 移除单个实例（保留 apps/ 目录）。"""
    ws = manager_env.workspace
    iid = manager_env.instance_id
    assert ws.app_dir(iid).is_dir()
    resp = manager_env.client.post(
        f"/api/instances/{iid}/remove", headers=manager_env.auth_headers()
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["action"] == "remove"
    # IMP-035：成功响应回显 purge/force
    assert body["instanceId"] == iid
    assert body["purge"] is False
    assert body["force"] is False
    # registry 已清，但 apps/ 目录保留（purge 默认 false）
    resp2 = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    ids = [i["id"] for i in resp2.json()["instances"]]
    assert iid not in ids
    assert ws.app_dir(iid).is_dir()


def test_api_remove_unknown_instance_404(manager_env: EnvBundle) -> None:
    """IMP-019：移除不存在的实例 → 404。"""
    resp = manager_env.client.post(
        "/api/instances/nonexistent-id/remove", headers=manager_env.auth_headers()
    )
    assert resp.status_code == 404


def test_api_remove_purge_empty_data_echoes_flags(manager_env: EnvBundle) -> None:
    """IMP-035：purge=true 且 data/ 空 → 200，回显 purge/force。"""
    ws = manager_env.workspace
    iid = manager_env.instance_id
    data_dir = ws.app_data(iid)
    if data_dir.is_dir():
        # 保证空目录或无目录
        for child in list(data_dir.iterdir()):
            if child.is_file():
                child.unlink()
            else:
                import shutil

                shutil.rmtree(child)
    resp = manager_env.client.post(
        f"/api/instances/{iid}/remove?purge=true&force=false",
        headers=manager_env.auth_headers(),
        json={"confirmId": iid},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "instanceId": iid,
        "action": "remove",
        "purge": True,
        "force": False,
    }
    assert not ws.app_dir(iid).exists()


def test_api_remove_purge_requires_matching_confirm_id(
    manager_env: EnvBundle,
) -> None:
    """BUG-310：purge/force 必须由服务端校验 confirmId。"""
    iid = manager_env.instance_id
    resp = manager_env.client.post(
        f"/api/instances/{iid}/remove?purge=true&force=true",
        headers=manager_env.auth_headers(),
        json={"confirmId": "different-instance"},
    )

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["code"] == "confirmation_required"
    assert manager_env.registry.get_instance(iid) is not None


def test_api_remove_purge_requires_confirm_id_in_body(
    manager_env: EnvBundle,
) -> None:
    """BUG-310：缺少 confirmId 的单次 POST 不得执行不可逆删除。"""
    iid = manager_env.instance_id
    resp = manager_env.client.post(
        f"/api/instances/{iid}/remove?purge=true&force=true",
        headers=manager_env.auth_headers(),
        json={},
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "confirmation_required"
    assert manager_env.registry.get_instance(iid) is not None


def test_api_remove_purge_nonempty_data_returns_409_data_nonempty(
    manager_env: EnvBundle,
) -> None:
    """IMP-035：purge=true、data/ 非空、force=false → HTTP 409 + data_nonempty（非 500）。"""
    ws = manager_env.workspace
    iid = manager_env.instance_id
    data_dir = ws.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "keep.sqlite").write_text("payload", encoding="utf-8")

    resp = manager_env.client.post(
        f"/api/instances/{iid}/remove?purge=true&force=false",
        headers=manager_env.auth_headers(),
        json={"confirmId": iid},
    )
    assert resp.status_code == 409
    err = resp.json()["error"]
    assert err["code"] == "data_nonempty"
    # 实例仍在
    assert manager_env.registry.get_instance(iid) is not None
    assert (data_dir / "keep.sqlite").is_file()


def test_api_remove_writes_audit_log(
    manager_env: EnvBundle, caplog: pytest.LogCaptureFixture
) -> None:
    """IMP-041：破坏性 remove API 写无 token 的 audit 行（成功与 409）。"""
    import logging

    from local_webpage_access.logging import get_logger

    iid = manager_env.instance_id
    data_dir = manager_env.workspace.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "keep.sqlite").write_text("payload", encoding="utf-8")

    logger = get_logger("manager")
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger=logger.name):
            resp409 = manager_env.client.post(
                f"/api/instances/{iid}/remove?purge=true&force=false",
                headers=manager_env.auth_headers(),
                json={"confirmId": iid},
            )
        assert resp409.status_code == 409
        assert any(
            "audit remove" in r.message
            and f"instance={iid}" in r.message
            and "status=409" in r.message
            and "code=data_nonempty" in r.message
            for r in caplog.records
        )

        caplog.clear()
        with caplog.at_level(logging.INFO, logger=logger.name):
            resp_ok = manager_env.client.post(
                f"/api/instances/{iid}/remove?purge=true&force=true",
                headers=manager_env.auth_headers(),
                json={"confirmId": iid},
            )
        assert resp_ok.status_code == 200
        assert any(
            "audit remove" in r.message
            and f"instance={iid}" in r.message
            and "status=200" in r.message
            and "code=ok" in r.message
            for r in caplog.records
        )
    finally:
        logger.removeHandler(caplog.handler)


def test_api_remove_purge_force_nonempty_data_succeeds(manager_env: EnvBundle) -> None:
    """IMP-035：purge=true&force=true 可删除非空 data/，并回显参数。"""
    ws = manager_env.workspace
    iid = manager_env.instance_id
    data_dir = ws.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "keep.sqlite").write_text("payload", encoding="utf-8")

    resp = manager_env.client.post(
        f"/api/instances/{iid}/remove?purge=true&force=true",
        headers=manager_env.auth_headers(),
        json={"confirmId": iid},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["instanceId"] == iid
    assert body["action"] == "remove"
    assert body["purge"] is True
    assert body["force"] is True
    assert manager_env.registry.get_instance(iid) is None
    assert not ws.app_dir(iid).exists()


def test_lwa_error_code_data_nonempty_is_409_not_generic_lifecycle() -> None:
    """IMP-035：data_nonempty 映射 409；普通 LifecycleError 仍为 internal。"""
    from local_webpage_access.errors import DataNonemptyError, LifecycleError
    from local_webpage_access.manager_api import _ERROR_STATUS, _lwa_error_code

    exc = DataNonemptyError("data nonempty", instance_id="demo")
    assert _lwa_error_code(exc) == "data_nonempty"
    assert _ERROR_STATUS["data_nonempty"] == 409
    assert _lwa_error_code(LifecycleError("other lifecycle")) == "internal"


def test_api_redundant_remove_batch(manager_env: EnvBundle) -> None:
    """IMP-019：POST /api/redundant/remove 批量移除冗余，保留最早者。"""
    dup_id = _seed_redundant_duplicate(manager_env)
    resp = manager_env.client.post("/api/redundant/remove", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["action"] == "remove-redundant"
    assert body["removed"] == [dup_id]
    assert body["count"] == 1
    assert body["skipped"] == []
    resp2 = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    ids = [i["id"] for i in resp2.json()["instances"]]
    assert dup_id not in ids
    assert manager_env.instance_id in ids  # 最早者保留


def test_api_redundant_remove_skips_alias_guarded(manager_env: EnvBundle) -> None:
    """issue #31：配置了别名的冗余实例默认跳过，allowConfigLoss=1 才删除。"""
    dup_id = _seed_redundant_duplicate(manager_env)
    from local_webpage_access.models import InstanceManifest, RouteMode

    ws = manager_env.workspace
    manifest_path = ws.app_manifest_path(dup_id)
    manifest = InstanceManifest.load(manifest_path)
    manifest.static.routeMode = RouteMode.NAME.value
    manifest.static.routeHost = "dup-alias"
    manifest.save(manifest_path)

    # 默认：跳过，不删除
    resp = manager_env.client.post("/api/redundant/remove", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["removed"] == []
    assert body["count"] == 0
    assert body["skipped"] == [{"id": dup_id, "reasons": ["配置了路径别名 /dup-alias/"]}]
    assert manager_env.registry.get_instance(dup_id) is not None

    # allowConfigLoss=1：允许删除
    resp2 = manager_env.client.post(
        "/api/redundant/remove?allowConfigLoss=1", headers=manager_env.auth_headers()
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["removed"] == [dup_id]
    assert body2["skipped"] == []
    assert manager_env.registry.get_instance(dup_id) is None


# ---- IMP-040：LAN 地址新鲜度 / access refresh API ---------------------------


def test_list_instances_lan_url_live_when_manifest_stale(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """旧落盘 lanUrl + mock 新 IP → 列表 API 返回新地址。"""
    from local_webpage_access.models import InstanceManifest

    # 本用例模拟原生 LAN，避免宿主 WSL 快照覆盖 mock IP。
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None
    )
    iid = manager_env.instance_id
    path = manager_env.workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(path)
    assert manifest.network is not None
    host_port = 21000
    manifest.network.hostPort = host_port
    if manifest.static:
        manifest.static.hostPort = host_port
    manifest.network.lanUrl = f"http://10.0.0.99:{host_port}"
    manifest.save(path)
    manager_env.registry.allocate_port(iid, host_port)
    manager_env.registry.upsert_static_site(
        iid,
        {
            "root": "public",
            "gateway": "builtin",
            "routeMode": "port",
            "hostPort": host_port,
            "routeHost": None,
            "enabled": True,
        },
    )

    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    # 避免列表旁路真写盘干扰断言（读时合成本身应正确）
    monkeypatch.setattr(
        "local_webpage_access.access_workflow.maybe_throttled_lan_refresh",
        lambda *a, **k: None,
    )

    resp = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    item = next(i for i in resp.json()["instances"] if i["id"] == iid)
    assert item["lanUrl"] == f"http://192.168.1.50:{host_port}"
    assert item["currentLanIp"] == "192.168.1.50"
    assert item["persistedLanIp"] == "10.0.0.99"
    assert item["lanAddressStale"] is True


def test_list_instances_throttles_refresh_write(manager_env: EnvBundle, monkeypatch) -> None:
    """列表旁路节流：窗口内不重复全量 refresh。"""
    from local_webpage_access import access_workflow as aw
    from local_webpage_access.models import InstanceManifest

    iid = manager_env.instance_id
    path = manager_env.workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(path)
    host_port = 21000
    assert manifest.network is not None
    manifest.network.hostPort = host_port
    if manifest.static:
        manifest.static.hostPort = host_port
    manifest.network.lanUrl = f"http://10.0.0.99:{host_port}"
    manifest.save(path)
    manager_env.registry.allocate_port(iid, host_port)
    manager_env.registry.upsert_static_site(
        iid,
        {
            "root": "public",
            "gateway": "builtin",
            "routeMode": "port",
            "hostPort": host_port,
            "routeHost": None,
            "enabled": True,
        },
    )

    monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda cfg: "192.168.1.50")
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    monkeypatch.setattr(aw, "resolve_lan_ip", lambda cfg: "192.168.1.50")
    aw.reset_lan_refresh_throttle_state()
    calls = {"n": 0}
    real = aw.refresh_network_entries

    def counting(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(aw, "refresh_network_entries", counting)

    h = manager_env.auth_headers()
    assert manager_env.client.get("/api/instances", headers=h).status_code == 200
    assert manager_env.client.get("/api/instances", headers=h).status_code == 200
    assert calls["n"] == 1


def test_manual_strategy_list_does_not_auto_refresh(manager_env: EnvBundle, monkeypatch) -> None:
    from local_webpage_access import access_workflow as aw
    from local_webpage_access.lan_policy import write_lan_policy
    from local_webpage_access.models import InstanceManifest

    # 本用例模拟原生 LAN，避免宿主 WSL 快照覆盖手动 IP。
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda: None
    )
    assert manager_env.config.lanIpStrategy == "auto"
    write_lan_policy(manager_env.workspace, "192.168.9.9")
    iid = manager_env.instance_id
    path = manager_env.workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(path)
    host_port = 21000
    assert manifest.network is not None
    manifest.network.hostPort = host_port
    if manifest.static:
        manifest.static.hostPort = host_port
    manifest.network.lanUrl = f"http://10.0.0.99:{host_port}"
    manifest.save(path)
    manager_env.registry.allocate_port(iid, host_port)
    manager_env.registry.upsert_static_site(
        iid,
        {
            "root": "public",
            "gateway": "builtin",
            "routeMode": "port",
            "hostPort": host_port,
            "routeHost": None,
            "enabled": True,
        },
    )

    aw.reset_lan_refresh_throttle_state()
    calls = {"n": 0}
    monkeypatch.setattr(
        aw,
        "refresh_network_entries",
        lambda *a, **k: calls.__setitem__("n", calls["n"] + 1),
    )
    resp = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    assert calls["n"] == 0
    item = next(i for i in resp.json()["instances"] if i["id"] == iid)
    assert item["lanUrl"] == f"http://192.168.9.9:{host_port}"
    assert item["lanUrlSource"] == "manual"


def test_post_access_refresh(manager_env: EnvBundle, monkeypatch) -> None:
    from local_webpage_access.access import RefreshReport

    monkeypatch.setattr(
        "local_webpage_access.access.refresh_network_entries",
        lambda *a, **k: RefreshReport(lan_ip="192.168.1.50"),
    )
    resp = manager_env.client.post("/api/access/refresh", headers=manager_env.auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["lanIp"] == "192.168.1.50"


def test_post_lan_observation_rejects_unconstrained_vantage(
    manager_env: EnvBundle, monkeypatch
) -> None:
    from tests.scripts.test_wsl_network import _yi14_snapshot

    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: _yi14_snapshot(),
    )
    resp = manager_env.client.post(
        f"/api/instances/{manager_env.instance_id}/lan-observation",
        headers=manager_env.auth_headers(),
        json={"vantage": "loopback", "protocol": "http", "evidence": "page", "statusCode": 200},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "LAN_OBSERVATION_INVALID"


def test_post_lan_observation_persists_and_returns_instance(
    manager_env: EnvBundle, monkeypatch
) -> None:
    from tests.scripts.test_wsl_network import _yi14_snapshot

    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: _yi14_snapshot(),
    )
    resp = manager_env.client.post(
        f"/api/instances/{manager_env.instance_id}/lan-observation",
        headers=manager_env.auth_headers(),
        json={
            "vantage": "lan-client",
            "protocol": "http",
            "evidence": "content-match",
            "statusCode": 200,
            "url": "http://10.180.105.74:8080/",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["lanObservation"]["vantage"] == "lan-client"
    from local_webpage_access.models import InstanceManifest

    saved = InstanceManifest.load(
        manager_env.workspace.app_manifest_path(manager_env.instance_id)
    )
    assert saved.network is not None
    assert saved.network.externalLanObservation["vantage"] == "lan-client"
    listed = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    item = next(
        i for i in listed.json()["instances"] if i["id"] == manager_env.instance_id
    )
    assert item["lanObservation"]["evidence"] == "content-match"


@pytest.mark.parametrize("url", [
    "http://192.0.2.10:bad/demo/", "http://[invalid/demo/",
    "http://host^invalid/demo/",
    "http://unrelated.invalid\\@10.180.105.74:8080/demo/",
])
def test_invalid_lan_observation_returns_400_without_saving(
    manager_env: EnvBundle, monkeypatch, url
) -> None:
    from tests.scripts.test_wsl_network import _yi14_snapshot

    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot",
        lambda **_k: _yi14_snapshot(),
    )
    path = manager_env.workspace.app_manifest_path(manager_env.instance_id)
    before = path.read_bytes()
    response = manager_env.client.post(
        f"/api/instances/{manager_env.instance_id}/lan-observation",
        headers=manager_env.auth_headers(),
        json={"vantage": "lan-client", "protocol": "http", "evidence": "page",
              "statusCode": 200, "url": url},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "LAN_OBSERVATION_INVALID"
    assert path.read_bytes() == before
    assert manager_env.client.get(
        "/api/instances", headers=manager_env.auth_headers()
    ).status_code == 200


@pytest.mark.parametrize("url", [
    "http://192.0.2.10:bad/demo/", "http://[invalid/demo/",
])
def test_legacy_invalid_lan_observation_does_not_break_list_or_detail(
    manager_env: EnvBundle, monkeypatch, url
) -> None:
    from local_webpage_access.models import InstanceManifest, NetworkConfig
    from local_webpage_access.wsl_network import snapshot_fingerprint
    from tests.scripts.test_wsl_network import (
        InteropOutputs, YI14_OUTPUTS, _yi14_snapshot,
    )

    snap = _yi14_snapshot(outputs=InteropOutputs(
        **{**YI14_OUTPUTS.__dict__,
           "portproxy_text": "0.0.0.0 8080 127.0.0.1 8080\n"}
    ))
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: snap
    )
    path = manager_env.workspace.app_manifest_path(manager_env.instance_id)
    manifest = InstanceManifest.load(path)
    manifest.network = NetworkConfig(
        hostPort=18000, routeMode="name", routeHost="demo",
        externalLanObservation={
            "vantage": "lan-client", "protocol": "http", "evidence": "page",
            "statusCode": 200, "observedAt": "2026-10-22T04:00:00Z",
            "fingerprint": snapshot_fingerprint(snap), "url": url,
        },
    )
    manifest.save(path)
    listing = manager_env.client.get("/api/instances", headers=manager_env.auth_headers())
    assert listing.status_code == 200
    item = next(i for i in listing.json()["instances"] if i["id"] == manager_env.instance_id)
    assert item["lanObservationStale"] is True
    assert item["lanExposure"] != "externally-verified"
    assert item["lanObservation"]["url"] == url
    detail = manager_env.client.get(
        f"/api/instances/{manager_env.instance_id}", headers=manager_env.auth_headers()
    )
    assert detail.status_code == 200
    assert InstanceManifest.load(path).network.externalLanObservation["url"] == url


def test_post_gateway_switch_dry_run(manager_env: EnvBundle, monkeypatch) -> None:
    from local_webpage_access.gateway_switch import GatewaySwitchResult

    def _fake_switch(ws, cfg, reg, target, *, dry_run=False, review=True):
        assert target == "caddy"
        assert dry_run is True
        return GatewaySwitchResult(
            ok=True,
            noop=False,
            from_backend="builtin",
            to_backend="caddy",
            stages=[{"stage": "dry_run", "ok": True}],
        )

    monkeypatch.setattr("local_webpage_access.gateway_switch.switch_gateway", _fake_switch)
    resp = manager_env.client.post(
        "/api/gateway/switch",
        headers=manager_env.auth_headers(),
        json={"backend": "caddy", "dryRun": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["toBackend"] == "caddy"
    assert body["fromBackend"] == "builtin"


def test_body_bool_strict_rejects_non_bool() -> None:
    """评审-P1：body 布尔字段键存在但非 bool 时必须 400，不得回落默认值。

    回落 default 会在两个方向静默反转语义：default=True 的字段（restart/
    keepData/review）收到 "false" 仍为 True；default=False 的字段（dryRun）
    收到 "true" 仍为 False——后者让请求方明确要求的演练变成真实切换。
    """
    from fastapi import HTTPException

    from local_webpage_access.manager_api import _body_bool

    # 键缺失 → 默认值
    assert _body_bool({}, "dryRun", False) is False
    assert _body_bool({}, "restart", True) is True
    # 真 bool → 原样透传（default 相反方向也透传）
    assert _body_bool({"dryRun": True}, "dryRun", False) is True
    assert _body_bool({"restart": False}, "restart", True) is False
    # 非 bool（含字符串 "true"/"false"）→ 400
    for bad in ("true", "false", "", 1, 0, None, [True]):
        with pytest.raises(HTTPException) as exc_info:
            _body_bool({"dryRun": bad}, "dryRun", False)
        assert exc_info.value.status_code == 400
        with pytest.raises(HTTPException) as exc_info:
            _body_bool({"restart": bad}, "restart", True)
        assert exc_info.value.status_code == 400


def test_post_rollback_rejects_string_false_confirm(manager_env: EnvBundle) -> None:
    """``bool("false")`` 为 True：字符串 false 不得被当成确认回滚。"""
    resp = manager_env.client.post(
        f"/api/instances/{manager_env.instance_id}/rollback",
        headers=manager_env.auth_headers(),
        json={"confirm": "false"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_request"


def test_post_gateway_switch_rejects_non_bool_body_values(manager_env: EnvBundle) -> None:
    """评审-P1：/api/gateway/switch 收到字符串布尔时返回 400 而非回落默认。"""
    resp = manager_env.client.post(
        "/api/gateway/switch",
        headers=manager_env.auth_headers(),
        json={"backend": "caddy", "dryRun": "true", "review": "false"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_request"


def test_post_gateway_switch_error_uses_unified_error_shape(
    manager_env: EnvBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-335：/api/gateway/switch 失败响应须包在 error 键内，与其它端点一致。"""
    from local_webpage_access.gateway_switch import GatewaySwitchResult

    def _fake_switch(ws, cfg, reg, target, *, dry_run=False, review=True):
        return GatewaySwitchResult(
            ok=False,
            noop=False,
            from_backend="builtin",
            to_backend="caddy",
            error="切换失败：模拟",
            stages=[{"stage": "apply", "ok": False}],
        )

    monkeypatch.setattr("local_webpage_access.gateway_switch.switch_gateway", _fake_switch)
    resp = manager_env.client.post(
        "/api/gateway/switch",
        headers=manager_env.auth_headers(),
        json={"backend": "caddy"},
    )
    assert resp.status_code == 409
    body = resp.json()
    assert "error" in body
    assert body["error"]["code"] == "gateway_switch_failed"
    assert "切换失败" in body["error"]["message"]
    assert isinstance(body["error"].get("result"), dict)


def test_remove_blocked_while_cancelling(manager_env: EnvBundle) -> None:
    """BUG-336：cancelling 期间 remove 应与 _lifecycle_op 一样返回 409。"""
    from local_webpage_access.models import Status

    iid = manager_env.instance_id
    manager_env.registry.update_status(iid, Status.CANCELLING.value)
    resp = manager_env.client.post(
        f"/api/instances/{iid}/remove", headers=manager_env.auth_headers()
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "cancelling"


def test_update_blocked_while_cancelling(manager_env: EnvBundle) -> None:
    """BUG-336：cancelling 期间 update 应在校验 zipPath 前被拦截。"""
    from local_webpage_access.models import Status

    iid = manager_env.instance_id
    manager_env.registry.update_status(iid, Status.CANCELLING.value)
    resp = manager_env.client.post(
        f"/api/instances/{iid}/update",
        headers=manager_env.auth_headers(),
        json={},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "cancelling"


def test_import_from_dir_auto_starts_static(manager_env: EnvBundle, tmp_path: Path) -> None:
    """文件夹导入识别成功且档位轻量时，应自动 start（对齐 daemon process_zip）。"""
    src = tmp_path / "folder-site"
    src.mkdir()
    (src / "index.html").write_text("<html><body>folder</body></html>", encoding="utf-8")

    started: list[str] = []

    def fake_start(ws, cfg, reg, iid, **kwargs):
        started.append(iid)
        from local_webpage_access.models import DesiredState, InstanceManifest, Status

        m = InstanceManifest.load(ws.app_manifest_path(iid))
        m.status = Status.RUNNING
        m.desiredState = DesiredState.RUNNING
        m.save(ws.app_manifest_path(iid))
        reg.update_status(iid, Status.RUNNING.value, desired_state=DesiredState.RUNNING.value)
        return m

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("local_webpage_access.lifecycle.start_instance", fake_start)
        # W09.1：选取新主机目录是本地回环管理员权限（远程管理默认拒绝）。
        local_client = TestClient(
            manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
        )
        try:
            resp = local_client.post(
                "/api/import-from-dir",
                headers=manager_env.auth_headers(),
                json={"sourceDir": str(src), "name": "folder-site"},
            )
        finally:
            local_client.close()
    assert resp.status_code == 200, resp.text
    body = resp.json()
    iid = body["instanceId"]
    assert started == [iid]
    assert body.get("autoStart", {}).get("action") == "started"
    # sync_status 在假 start 后可能观测为 stopped（无真实网关进程）；以 autoStart 为准
    assert body["instance"]["id"] == iid


def test_import_from_dir_skips_autostart_when_unrecognized(
    manager_env: EnvBundle, tmp_path: Path
) -> None:
    """仅 notes.txt 等无法识别目录：保持 pending，不调用 start。"""
    src = tmp_path / "mystery-dir"
    src.mkdir()
    (src / "notes.txt").write_text("nope", encoding="utf-8")

    started: list[str] = []

    def fake_start(ws, cfg, reg, iid, **kwargs):
        started.append(iid)
        from local_webpage_access.models import InstanceManifest

        return InstanceManifest.load(ws.app_manifest_path(iid))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("local_webpage_access.lifecycle.start_instance", fake_start)
        local_client = TestClient(
            manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
        )
        try:
            resp = local_client.post(
                "/api/import-from-dir",
                headers=manager_env.auth_headers(),
                json={"sourceDir": str(src), "name": "mystery-dir"},
            )
        finally:
            local_client.close()
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert started == []
    assert body.get("autoStart", {}).get("action") == "pending"
    row = manager_env.registry.get_instance(body["instanceId"])
    assert row is not None
    assert row["status"] == "pending"


# ---- IMP-051：宿主机目录选择器 -------------------------------------------------


def test_pick_directory_loopback_returns_path(
    manager_env: EnvBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """loopback 客户端可调 pick-directory，返回绝对路径。"""
    monkeypatch.setattr(
        "local_webpage_access.directory_picker.pick_directory",
        lambda **kwargs: "/Users/me/demo-site",
    )
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as local:
        resp = local.post(
            "/api/pick-directory",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["path"] == "/Users/me/demo-site"


def test_pick_directory_lan_rejected_even_with_token(
    manager_env: EnvBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非 loopback（局域网）即使有 token 也不得调起宿主机对话框。"""
    called: list[str] = []

    def boom(**kwargs):  # noqa: ANN003
        called.append("pick")
        return "/should-not-run"

    monkeypatch.setattr("local_webpage_access.directory_picker.pick_directory", boom)
    with TestClient(manager_env.app, client=("10.0.0.8", 50000)) as lan:
        resp = lan.post(
            "/api/pick-directory",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "loopback_required"
    assert called == []


def test_pick_directory_cancelled_returns_400(
    manager_env: EnvBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.errors import DirectoryPickerError

    def cancel(**kwargs):  # noqa: ANN003
        raise DirectoryPickerError("已取消选择", code="cancelled")

    monkeypatch.setattr("local_webpage_access.directory_picker.pick_directory", cancel)
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as local:
        resp = local.post(
            "/api/pick-directory",
            headers=manager_env.auth_headers(),
        )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "cancelled"


def test_pick_directory_lan_without_token_401(manager_env: EnvBundle) -> None:
    with TestClient(manager_env.app, client=("10.0.0.8", 50000)) as lan:
        resp = lan.post("/api/pick-directory")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"


def test_instance_settings_api_validates_and_acknowledges(manager_env: EnvBundle) -> None:
    from local_webpage_access.models import InstanceManifest
    env = manager_env
    url = f'/api/instances/{env.instance_id}/settings'
    assert env.client.patch(url, json={'redundancyAcknowledged': True}).status_code == 401
    path = env.workspace.app_manifest_path(env.instance_id)
    before = path.read_bytes()
    bad = env.client.patch(url, headers=env.auth_headers(), json={'buildEnv': {'BAD':'x\ny'}})
    assert bad.status_code == 400
    assert path.read_bytes() == before
    response = env.client.patch(url, headers=env.auth_headers(), json={
        'buildEnv': {'VITE_BASE':'/demo/'}, 'buildBaseFromAlias': True,
        'redundancyAcknowledged': True,
    })
    assert response.status_code == 200
    saved = InstanceManifest.load(path)
    assert saved.buildEnv == {'VITE_BASE':'/demo/'}
    assert saved.buildBaseFromAlias and saved.redundancyAcknowledged


# ---- BUG-980：WSL NAT 回环转发下停用回环免鉴权 -------------------------------


def test_compute_loopback_identity_trusted_non_wsl(monkeypatch) -> None:
    """BUG-980：非 WSL 平台回环身份可信，既有免 token 行为不变。"""
    from local_webpage_access.manager_api import _compute_loopback_identity_trusted

    monkeypatch.setattr(
        "local_webpage_access.platform_detect.detect_platform", lambda: "macos"
    )
    assert _compute_loopback_identity_trusted() is True


def test_compute_loopback_identity_trusted_wsl_nat_and_mirrored(monkeypatch) -> None:
    """BUG-980：WSL NAT 不可信（回环转发不可区分），mirrored 维持可信。"""
    from local_webpage_access.manager_api import _compute_loopback_identity_trusted

    monkeypatch.setattr(
        "local_webpage_access.platform_detect.detect_platform", lambda: "wsl"
    )
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.probe_networking_mode_light",
        lambda **_k: "nat",
    )
    assert _compute_loopback_identity_trusted() is False
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.probe_networking_mode_light",
        lambda **_k: "mirrored",
    )
    assert _compute_loopback_identity_trusted() is True


def test_compute_loopback_identity_trusted_wsl_probe_failure_fails_closed(
    monkeypatch,
) -> None:
    """BUG-980/982：轻量探测无结果（None）或自身异常均 fail-closed。"""
    from local_webpage_access.manager_api import _compute_loopback_identity_trusted

    monkeypatch.setattr(
        "local_webpage_access.platform_detect.detect_platform", lambda: "wsl"
    )
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.probe_networking_mode_light",
        lambda **_k: None,
    )
    assert _compute_loopback_identity_trusted() is False

    def _boom(**_k):  # noqa: ANN202
        raise RuntimeError("interop broken")

    monkeypatch.setattr(
        "local_webpage_access.wsl_network.probe_networking_mode_light", _boom
    )
    assert _compute_loopback_identity_trusted() is False


# ---- BUG-982：启动判定不得同步跑完整网络采集（15 秒启动预算）------------------


def test_bug982_startup_trust_probe_never_runs_full_snapshot(monkeypatch) -> None:
    """BUG-982：启动判定只允许轻量探测，不得调用十余条互操作命令的完整采集。"""
    from local_webpage_access import wsl_network
    from local_webpage_access.manager_api import _compute_loopback_identity_trusted

    monkeypatch.setattr(
        "local_webpage_access.platform_detect.detect_platform", lambda: "wsl"
    )

    def _no_full_snapshot(**_k):  # noqa: ANN202
        raise AssertionError("启动判定不得调用 collect_wsl_network_snapshot")

    monkeypatch.setattr(
        wsl_network, "collect_wsl_network_snapshot", _no_full_snapshot
    )
    monkeypatch.setattr(
        wsl_network, "probe_networking_mode_light", lambda **_k: "nat"
    )
    assert _compute_loopback_identity_trusted() is False


def test_bug982_startup_trust_bounded_by_short_probe_timeout(
    monkeypatch, tmp_path
) -> None:
    """BUG-982：wslinfo 卡死（模拟慢 guest）时启动判定受短超时约束并 fail-closed。

    完整采集在受控复现中仅三条无关 Windows 诊断各超时 5 秒即耗尽 15.079 秒、
    超过 start_manager 健康等待预算；轻量探测必须真正被子进程超时截断，而不是
    结构上「通常很快」。用 PATH 注入一个睡 5 秒的假 wslinfo、把超时收紧到
    0.5 秒实测：判定总耗时应远小于命令自身耗时，且返回不可信。
    """
    import os
    import sys
    import time

    if sys.platform == "win32":
        pytest.skip("POSIX PATH 注入假 wslinfo 脚本")
    from local_webpage_access import wsl_network
    from local_webpage_access.manager_api import _compute_loopback_identity_trusted

    fake_bin = tmp_path / "wslinfo"
    fake_bin.write_text("#!/bin/sh\nexec sleep 5\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(
        "local_webpage_access.platform_detect.detect_platform", lambda: "wsl"
    )
    monkeypatch.setattr(wsl_network, "_LIGHT_MODE_TIMEOUT_SEC", 0.5)

    started = time.monotonic()
    trusted = _compute_loopback_identity_trusted()
    elapsed = time.monotonic() - started
    assert trusted is False
    # 0.5 秒超时必须生效；留 3 倍余量避免负载抖动误报，仍远小于命令的 5 秒
    assert elapsed < 1.5, f"启动判定耗时 {elapsed:.2f}s，未受短超时约束"


def test_wsl_nat_untrusted_loopback_get_requires_token(manager_env: EnvBundle) -> None:
    """BUG-980：回环转发路径伪造回环 Host 的 GET 不得再免 token。"""
    manager_env.app.state.loopback_identity_trusted = False
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as forwarded:
        forged = forwarded.get("/api/capability", headers={"host": "127.0.0.1"})
        assert forged.status_code == 401
        authed = forwarded.get("/api/capability", headers=manager_env.auth_headers())
        assert authed.status_code == 200


def test_wsl_nat_tls_forwarded_loopback_requires_token(manager_env: EnvBundle) -> None:
    """BUG-980：HTTPS 反代路径伪造回环 XFF 同样不得免 token。"""
    manager_env.app.state.loopback_identity_trusted = False
    manager_env.app.state.gateway_tls = True
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as forwarded:
        forged = forwarded.get(
            "/api/capability",
            headers={"host": "127.0.0.1", "x-forwarded-for": "127.0.0.1"},
        )
        assert forged.status_code == 401


def test_wsl_nat_untrusted_loopback_write_requires_token(manager_env: EnvBundle) -> None:
    """BUG-980：伪造 same-origin 标记的写请求须 401，不得越过鉴权进入实例查找。"""
    manager_env.app.state.loopback_identity_trusted = False
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as forwarded:
        forged = forwarded.post(
            "/api/instances/lwa-bug980-missing/start",
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert forged.status_code == 401
        # 有效 token 正向路径仍可用（实例不存在 → 404，证明鉴权已通过）
        authed = forwarded.post(
            "/api/instances/lwa-bug980-missing/start",
            headers=manager_env.auth_headers(),
        )
        assert authed.status_code == 404


def test_wsl_nat_health_workspace_root_requires_token(manager_env: EnvBundle) -> None:
    """BUG-980：回环不可信时 health 不再向无 token 请求泄露 workspaceRoot。"""
    manager_env.app.state.loopback_identity_trusted = False
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as forwarded:
        anon = forwarded.get("/api/health")
        assert anon.status_code == 200
        assert anon.json()["ok"] is True
        assert "workspaceRoot" not in anon.json()
        authed = forwarded.get("/api/health", headers=manager_env.auth_headers())
        assert authed.json()["workspaceRoot"] == str(
            manager_env.workspace.root.resolve()
        )


def test_wsl_nat_pick_directory_rejects_forwarded_loopback(
    manager_env: EnvBundle,
) -> None:
    """BUG-980：本机专属目录选择在回环不可信时不可用（403 loopback_required）。"""
    manager_env.app.state.loopback_identity_trusted = False
    with TestClient(
        manager_env.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1"
    ) as forwarded:
        resp = forwarded.post(
            "/api/pick-directory", headers=manager_env.auth_headers()
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "loopback_required"


def test_fetch_health_attaches_bearer_token(monkeypatch) -> None:
    """BUG-980：健康探测支持携带 token（WSL NAT 下 workspaceRoot 需凭 token 解锁）。"""
    from local_webpage_access import manager_service

    captured: dict[str, Any] = {}

    class _Resp:
        status = 200

        def read(self) -> bytes:
            return b'{"ok": true}'

        def __enter__(self):  # noqa: ANN204
            return self

        def __exit__(self, *exc) -> bool:  # noqa: ANN002, ANN204
            return False

    def fake_open(req: Any, timeout: float | None = None) -> Any:
        captured["req"] = req
        return _Resp()

    monkeypatch.setattr(manager_service, "urlopen_direct", fake_open)
    data = manager_service._fetch_health("127.0.0.1", 17800, token="tok-123")
    assert data == {"ok": True}
    assert captured["req"].get_header("Authorization") == "Bearer tok-123"

    data = manager_service._fetch_health("127.0.0.1", 17800)
    assert data == {"ok": True}
    assert isinstance(captured["req"], str)  # 无 token 时保持纯 URL 字符串


def test_health_matches_workspace_carries_workspace_token(
    manager_env: EnvBundle, monkeypatch
) -> None:
    """BUG-980：health_matches_workspace 自动携带本工作区 token 做归属探测。"""
    from local_webpage_access import manager_service

    captured: dict[str, Any] = {}

    def fake_fetch(host, port, *, timeout=1.0, token=None):  # noqa: ANN001, ANN202
        captured["token"] = token
        return {"ok": True, "workspaceRoot": str(manager_env.workspace.root.resolve())}

    monkeypatch.setattr(manager_service, "_fetch_health", fake_fetch)
    assert (
        manager_service.health_matches_workspace(
            "127.0.0.1", 17800, manager_env.workspace.root
        )
        is True
    )
    assert captured["token"] == manager_env.token


def test_network_context_is_authenticated_cached_and_read_only(manager_env, monkeypatch):
    from local_webpage_access import tailscale_network

    env = manager_env
    calls = []

    def probe():
        calls.append(1)
        return {"available": True, "selectedIp": "100.101.102.103", "state": "Running"}

    monkeypatch.setattr(tailscale_network, "probe_tailscale", probe)
    # 未鉴权远端不可读；只返回缓存，不触发系统命令。
    assert env.client.get("/api/network-context").status_code == 401
    response = env.client.get("/api/network-context", headers=env.auth_headers())
    assert response.status_code == 200
    cache = env.app.state.network_context
    # 等待启动时的真实探测退出，避免与手动更新争用单飞锁。
    assert cache._refresh_lock.acquire(timeout=3)
    cache._refresh_lock.release()
    cache.refresh()
    count = len(calls)
    for _ in range(3):
        result = env.client.get("/api/network-context", headers=env.auth_headers())
        assert result.json()["selectedIp"] == "100.101.102.103"
        assert result.headers["cache-control"] == "no-store"
    assert len(calls) == count
    assert cache.thread.is_alive()
