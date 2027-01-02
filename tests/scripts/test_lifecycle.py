"""生命周期编排测试（WBS-17）。

用 fake DockerRuntime / fake gateway 验证 start / stop / restart / rebuild /
remove / observe_status 的派发、desiredState 一致性、并发锁与数据保护。
不依赖真实 Docker。
"""

from __future__ import annotations

import contextlib
import threading
from pathlib import Path

import pytest

from local_webpage_access.errors import LifecycleError
from local_webpage_access.lifecycle import (
    _lock_is_stale,
    _pid_alive,
    instance_lock,
    list_redundant_instances,
    observe_status,
    rebuild_instance,
    remove_instance,
    remove_redundant,
    restart_instance,
    start_instance,
    stop_instance_op,
)
from local_webpage_access.models import (
    ContainerConfig,
    DesiredState,
    InstanceManifest,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry

# ---- merged imports ----
from unittest.mock import MagicMock
from local_webpage_access import generated_convergence
from local_webpage_access import hosting
from local_webpage_access import lifecycle
import os
import sys
import time
from local_webpage_access.build_queue import _reset_global_queue
from local_webpage_access.build_queue import get_build_queue
from local_webpage_access.errors import HostingError
import hashlib
from local_webpage_access import rebuild_txn
from local_webpage_access.build_proxy import write_build_proxy
from local_webpage_access.config import BuildProxy
import shutil
import stat
from local_webpage_access.errors import DockerError
import json
import zipfile
from contextlib import contextmanager
from types import SimpleNamespace
from fastapi.testclient import TestClient
from local_webpage_access import manager_api
from local_webpage_access import path_alias
from local_webpage_access.config import Config
from local_webpage_access.config import example_config_text
from local_webpage_access.errors import BuildError
from local_webpage_access.errors import RecognitionError
from local_webpage_access.importer import Importer
from local_webpage_access.scanner import _synthesize_production_start
from tests.scripts._helpers import make_container_manifest
from tests.scripts.test_hosting import _seed_frontend_instance
import re
from local_webpage_access.scanner import DetectionResult
from local_webpage_access import workspace_migrate
from local_webpage_access.service_failures import LastStartError
from local_webpage_access.service_failures import clear_start_failures
from local_webpage_access.service_failures import failure_note
from local_webpage_access.service_failures import parse_consecutive_failures
from local_webpage_access.service_failures import parse_last_start_error
from local_webpage_access.service_failures import record_start_failure
from local_webpage_access.service_failures import start_failure_circuit_open
from local_webpage_access.models import StaticConfig
from local_webpage_access.path_alias import set_instance_path_alias
from local_webpage_access.path_alias import verify_alias_live
from local_webpage_access.verification_config import effective_capability_contract
from local_webpage_access.verification_config import get_verification_overrides
from local_webpage_access.verification_config import set_verification_overrides
from pydantic import ValidationError
from typer.testing import CliRunner
from local_webpage_access.cli import app
from local_webpage_access.status import instance_status
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from local_webpage_access.models import EntryConfig
from local_webpage_access.reconcile_circuit import MANUAL_THRESHOLD
from local_webpage_access.reconcile_circuit import clear_circuit
from local_webpage_access.reconcile_circuit import is_blocked
from local_webpage_access.reconcile_circuit import record_failure
from local_webpage_access.reconcile_circuit import status_note
import subprocess
from local_webpage_access.admin_port import LEGACY_ADMIN_PORT
from local_webpage_access.admin_port import ensure_admin_port
from local_webpage_access.admin_port import read_admin_port
from local_webpage_access.static_gateway import StaticGateway


# ---- 复用 fixtures ----------------------------------------------------------


@pytest.fixture()
def workspace(workspace_root: Path) -> Workspace:
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    return ws


class _FakeRuntime:
    """记录调用的 DockerRuntime 替身。"""

    calls: list[str] = []
    _running = False
    _has_container = True

    def __init__(self, workspace=None, registry=None) -> None:
        self.workspace = workspace
        self.registry = registry

    @classmethod
    def ensure_available(cls) -> None:
        return None

    @classmethod
    def is_available(cls) -> bool:
        return True

    def is_running(self, iid):
        return type(self)._running

    def start(self, iid, **kw):
        if not type(self)._has_container:
            from local_webpage_access.errors import DockerError

            raise DockerError('service "app" has no container to start', instance_id=iid)
        type(self).calls.append("start")
        type(self)._running = True

    def stop(self, iid, **kw):
        type(self).calls.append("stop")
        type(self)._running = False

    def down(self, iid, **kw):
        type(self).calls.append("down")
        type(self)._running = False
        type(self)._has_container = False

    def build(self, iid, *, build_id=None, **kw):
        type(self).calls.append("build")
        if build_id is not None and self.registry is not None:
            self.registry.finish_build(build_id, status="success")

    def up(self, iid, **kw):
        type(self).calls.append("up")
        type(self)._running = True
        type(self)._has_container = True

    def container_id(self, iid, *, all_containers: bool = False):
        if type(self)._running:
            return "cid-x"
        if all_containers and type(self)._has_container:
            return "cid-x"
        return None

    def image_id(self, iid):
        return "sha256:img"

    def remove_image(self, image):
        type(self).calls.append(f"rmi:{image}")

    def status(self, iid):
        return None


@pytest.fixture()
def fake_runtime(monkeypatch):
    _FakeRuntime.calls = []
    _FakeRuntime._running = False
    _FakeRuntime._has_container = True
    # hosting 在模块顶层导入了 DockerRuntime；lifecycle 用局部 import 解析到
    # docker_runtime.DockerRuntime。两处都要替换。
    monkeypatch.setattr("local_webpage_access.hosting.DockerRuntime", _FakeRuntime)
    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _FakeRuntime)
    # 即使同轮开启真实 Docker 集成测试，假镜像 ID 也只能交给模拟的打标操作。
    monkeypatch.setattr(
        "local_webpage_access.rebuild_txn.tag_image",
        lambda source, target: _FakeRuntime.calls.append(f"tag:{source}:{target}"),
    )
    monkeypatch.setattr("local_webpage_access.hosting._http_ok", lambda port, **kw: True)
    return _FakeRuntime


def _seed_container(
    workspace: Workspace,
    registry: Registry,
    iid: str = "api",
    *,
    deployed: bool = False,
) -> InstanceManifest:
    """构造容器实例；deployed=True 时模拟已部署（有 containerId、hostPort）。"""
    workspace.ensure_app_dirs(iid)
    current = workspace.app_current(iid)
    (current / "main.py").write_text("app=None")
    (current / "requirements.txt").write_text("fastapi")
    if deployed:
        # 已部署实例的盘上生成物必然存在（S2-04：start 的决策依赖它们）
        workspace.app_docker(iid).mkdir(parents=True, exist_ok=True)
        workspace.app_compose_path(iid).write_text("services: {}\n", encoding="utf-8")
        workspace.app_dockerfile_path(iid).write_text("FROM scratch\n", encoding="utf-8")
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.PYTHON,
        stack=["fastapi"],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName=f"lwa-{iid}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            containerId="cid-x" if deployed else None,
            hostPort=21000 if deployed else None,
        ),
        # 已识别、尚未部署的实例是 stopped。pending 只表示形态未确认，
        # start 会拒绝（BUG-908）。
        status=Status.STOPPED,
        desiredState=DesiredState.STOPPED,
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    return manifest


def _seed_static(workspace: Workspace, registry: Registry, iid: str = "demo") -> InstanceManifest:
    workspace.ensure_app_dirs(iid)
    (workspace.app_current(iid) / "index.html").write_text("<html>hi</html>")
    from tests.scripts._helpers import make_static_manifest

    manifest = make_static_manifest(iid, status=Status.STOPPED)
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    return manifest


# ---- 并发锁（WBS-17.12）----------------------------------------------------


def test_instance_lock_serializes_concurrent_ops(workspace) -> None:
    """两线程争用同一实例锁：第二个必须等第一个释放。"""
    order: list[str] = []
    barrier = threading.Barrier(2)

    def worker(tag: str) -> None:
        barrier.wait()
        with instance_lock(workspace, "api", timeout=10):
            order.append(f"{tag}-in")
            # 持锁期间短暂休眠，让另一线程必然排队
            for _ in range(1000):
                pass
            order.append(f"{tag}-out")

    t1 = threading.Thread(target=worker, args=("a",))
    t2 = threading.Thread(target=worker, args=("b",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    # 两个 in/out 互不交错（任一线程的 in 必须早于自己的 out，且与另一线程不交叉）
    joined = "".join(order)
    assert ("-in" in joined) and ("-out" in joined)
    # a-in 必须在 b-in 之前或之后，但不能在 a-in..a-out 之间出现 b-in
    assert order[0].endswith("-in")
    assert order[1].endswith("-out")
    assert order[2].endswith("-in")
    assert order[3].endswith("-out")


def test_instance_lock_timeout_raises(workspace) -> None:
    """锁被其他持有者占用且超时 → LifecycleError。"""
    import os
    import time as time_mod

    from local_webpage_access.file_lock import (
        ensure_lockable,
        release_exclusive,
        try_acquire_exclusive,
        write_lock_payload,
    )

    lock_path = workspace.run / "lifecycle-api.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # 真正持有跨平台文件锁，才能阻塞同路径的 instance_lock
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    ensure_lockable(fd)
    try_acquire_exclusive(fd)
    write_lock_payload(fd, f"{os.getpid()}\n{time_mod.time():.3f}\n".encode())
    try:
        # issue#1 问题3 / BUG-604：错误信息带持有者 PID；持有者存活且心跳新鲜
        # （本进程持有、刚写入时间戳）时提示耐心等待，不再输出"超时请重试"
        with pytest.raises(LifecycleError, match=f"PID {os.getpid()}"):
            with instance_lock(workspace, "api", timeout=0.3):
                pass
        with pytest.raises(LifecycleError, match="请耐心等待"):
            with instance_lock(workspace, "api", timeout=0.3):
                pass
    finally:
        release_exclusive(fd)
        os.close(fd)


def test_instance_lock_does_not_unlink_on_release(workspace) -> None:
    """BUG-213：释放后保留锁文件 inode，避免新旧 inode 并行持锁。"""
    lock_path = workspace.run / "lifecycle-keep.lock"
    with instance_lock(workspace, "keep", timeout=2):
        assert lock_path.exists()
        inode = lock_path.stat().st_ino
    assert lock_path.exists()
    assert lock_path.stat().st_ino == inode
    with instance_lock(workspace, "keep", timeout=2):
        assert lock_path.stat().st_ino == inode


def test_instance_lock_reclaims_stale(workspace, monkeypatch) -> None:
    """无文件锁持有者时，残留锁文件可被立即获取（进程崩溃后内核已释锁）。"""
    lock_path = workspace.run / "lifecycle-api.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # 用一个绝对不存在的 PID（仅残留文件内容，无人持锁）
    lock_path.write_text("999999\n0.0\n", encoding="utf-8")
    monkeypatch.setattr("local_webpage_access.lifecycle._STALE_LOCK_SECONDS", 999999)
    with instance_lock(workspace, "api", timeout=2):
        pass  # 不抛异常即说明可获取


def test_lock_is_stale_dead_pid(tmp_path: Path) -> None:
    p = tmp_path / "stale.lock"
    p.write_text("999999\n0.0\n", encoding="utf-8")
    assert _lock_is_stale(p) is True


def test_lock_is_stale_corrupt(tmp_path: Path) -> None:
    p = tmp_path / "bad.lock"
    p.write_text("not-a-pid\n", encoding="utf-8")
    assert _lock_is_stale(p) is True


def test_pid_alive_current_process() -> None:
    import os

    assert _pid_alive(os.getpid()) is True
    assert _pid_alive(0) is False
    assert _pid_alive(999999) is False


def test_pid_alive_permission_error_means_alive(monkeypatch) -> None:
    """BUG-346：PermissionError 表示进程存在但不可访问，不得判死。"""
    import os
    import sys

    if sys.platform == "win32":
        pytest.skip("PermissionError 语义针对 POSIX os.kill(pid, 0)")

    def boom(pid, sig):
        raise PermissionError("EPERM")

    monkeypatch.setattr(os, "kill", boom)
    assert _pid_alive(4242) is True


# ---- start -----------------------------------------------------------------


def test_start_undeployed_container_goes_full_deploy(
    workspace, registry, config, fake_runtime
) -> None:
    """未部署容器（无 containerId）→ 全量 host_container（build+up）。"""
    _seed_container(workspace, registry, "api", deployed=False)
    manifest = start_instance(workspace, config, registry, "api")
    assert manifest.status == Status.RUNNING
    assert manifest.desiredState == DesiredState.RUNNING
    assert "build" in fake_runtime.calls
    assert "up" in fake_runtime.calls
    assert "start" not in fake_runtime.calls  # 没走轻量 start


def test_start_deployed_container_uses_light_start(
    workspace, registry, config, fake_runtime
) -> None:
    """已部署容器（有 containerId）→ 轻量 compose start，不 build。"""
    _seed_container(workspace, registry, "api", deployed=True)
    manifest = start_instance(workspace, config, registry, "api")
    assert manifest.status == Status.RUNNING
    assert "start" in fake_runtime.calls
    assert "build" not in fake_runtime.calls
    assert "up" not in fake_runtime.calls


def test_start_recreates_via_up_when_container_removed_externally(
    workspace, registry, config, fake_runtime
) -> None:
    """BUG-382：外部 compose down 后仍有 containerId，应 up -d 重建而非 start。"""
    _seed_container(workspace, registry, "api", deployed=True)
    # 模拟此前部署留下的 compose / env / 镜像
    docker_dir = workspace.app_docker("api")
    docker_dir.mkdir(parents=True, exist_ok=True)
    (docker_dir / "compose.yaml").write_text("services:\n  app:\n    image: x\n")
    (docker_dir / ".env").write_text("HOST_PORT=21000\n")
    fake_runtime._has_container = False
    fake_runtime._running = False
    fake_runtime.calls.clear()

    manifest = start_instance(workspace, config, registry, "api")
    assert manifest.status == Status.RUNNING
    assert "up" in fake_runtime.calls
    assert "start" not in fake_runtime.calls
    assert "build" not in fake_runtime.calls
    assert manifest.container is not None
    assert manifest.container.containerId == "cid-x"


def test_start_falls_back_to_full_rebuild_when_compose_missing(
    workspace, registry, config, fake_runtime
) -> None:
    """BUG-382：容器与生成文件均缺失时，回退完整 build+up。"""
    _seed_container(workspace, registry, "api", deployed=True)
    workspace.app_compose_path("api").unlink()  # 生成物缺失（S2-04：视为需完整重建）
    fake_runtime._has_container = False
    fake_runtime._running = False
    fake_runtime.calls.clear()

    manifest = start_instance(workspace, config, registry, "api")
    assert manifest.status == Status.RUNNING
    assert "build" in fake_runtime.calls
    assert "up" in fake_runtime.calls
    assert "start" not in fake_runtime.calls


def test_start_recovers_via_full_rebuild_after_rebuild_failure(
    workspace, registry, config, fake_runtime, monkeypatch
) -> None:
    """BUG-300：重建失败后旧 containerId 必须作废，下次 start 走完整 build+up。

    否则轻量 ``compose start`` 会对着已 down 的陈旧容器身份失败，实例永不可恢复。
    """
    from local_webpage_access.errors import DockerError
    from local_webpage_access.hosting import host_container

    _seed_container(workspace, registry, "api", deployed=True)
    # S2-03：BUG-300 的身份清空发生在「停旧容器之后」，属于 stop-first 语义；
    # build-first 下 build 失败时旧容器仍在服务，身份必须保留（见 test_s2_03）。
    seeded = InstanceManifest.load(workspace.app_manifest_path("api"))
    seeded.container.rebuildStrategy = "stop-first"
    seeded.save(workspace.app_manifest_path("api"))
    fake_runtime._running = True

    def fail_build(self, iid, *, build_id=None, **kw):
        if build_id is not None and self.registry is not None:
            self.registry.finish_build(build_id, status="failed", error_summary="rebuild boom")
        raise DockerError("rebuild boom", instance_id=iid)

    monkeypatch.setattr(fake_runtime, "build", fail_build)
    with pytest.raises(DockerError, match="rebuild boom"):
        host_container(workspace, config, registry, "api")

    failed = InstanceManifest.load(workspace.app_manifest_path("api"))
    assert failed.container is not None
    assert failed.container.containerId is None
    assert failed.container.imageId is None

    # 恢复 build，模拟用户再次 start
    fake_runtime.calls.clear()

    def ok_build(self, iid, *, build_id=None, **kw):
        self.calls.append("build")
        if build_id is not None and self.registry is not None:
            self.registry.finish_build(build_id, status="success")

    monkeypatch.setattr(fake_runtime, "build", ok_build)
    fake_runtime._running = False

    manifest = start_instance(workspace, config, registry, "api")
    assert manifest.status == Status.RUNNING
    assert "build" in fake_runtime.calls
    assert "up" in fake_runtime.calls
    assert "start" not in fake_runtime.calls


def test_start_refuses_pending_and_leaves_status(workspace, registry, config) -> None:
    """BUG-908：pending 是未确认形态，start 不得当成静态站伪成功。"""
    manifest = _seed_static(workspace, registry, "demo")
    manifest.status = Status.PENDING
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    with pytest.raises(LifecycleError, match="pending"):
        start_instance(workspace, config, registry, "demo")
    reloaded = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert reloaded.status == Status.PENDING


def test_rebuild_and_restart_refuse_pending_container(workspace, registry, config) -> None:
    """pending 容器走 rebuild/restart 不得绕过启动门禁。"""
    from local_webpage_access.lifecycle import rebuild_instance, restart_instance

    manifest = _seed_container(workspace, registry, "api", deployed=False)
    manifest.status = Status.PENDING
    manifest.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(manifest)
    with pytest.raises(LifecycleError, match="pending"):
        rebuild_instance(workspace, config, registry, "api")
    with pytest.raises(LifecycleError, match="pending"):
        restart_instance(workspace, config, registry, "api")
    reloaded = InstanceManifest.load(workspace.app_manifest_path("api"))
    assert reloaded.status == Status.PENDING


def test_start_static_dispatches_to_host_static(workspace, registry, config, fake_runtime) -> None:
    """静态实例 start → host_instance 的静态分支（不碰 Docker）。"""
    _seed_static(workspace, registry, "demo")
    manifest = start_instance(workspace, config, registry, "demo")
    assert manifest.status == Status.RUNNING
    assert fake_runtime.calls == []  # 静态不调用 DockerRuntime
    # BUG：泄漏兜底——host_static 真起了一个 http.server 子进程，必须 stop
    # 掉，否则端口池在跨用例累积下会耗尽（导致全量测试连跑即红）。
    stop_instance_op(workspace, config, registry, "demo")


# ---- stop ------------------------------------------------------------------


def test_stop_container_marks_stopped_and_keeps_port(
    workspace, registry, config, fake_runtime
) -> None:
    _seed_container(workspace, registry, "api", deployed=True)
    registry.allocate_port("api", 21000)
    stop_instance_op(workspace, config, registry, "api")
    row = registry.get_instance("api")
    assert row["status"] == "stopped"
    assert row["desired_state"] == "stopped"
    assert "stop" in fake_runtime.calls
    # 端口保留
    assert 21000 in registry.allocated_ports()


# ---- restart ---------------------------------------------------------------


def test_restart_container_stop_then_light_start(workspace, registry, config, fake_runtime) -> None:
    _seed_container(workspace, registry, "api", deployed=True)
    registry.allocate_port("api", 21000)
    fake_runtime._running = True  # 模拟在跑
    manifest = restart_instance(workspace, config, registry, "api")
    assert manifest.status == Status.RUNNING
    # 先 stop 再 start，不 build
    assert fake_runtime.calls.index("stop") < fake_runtime.calls.index("start")
    assert "build" not in fake_runtime.calls


# ---- BUG-864：静态/前端 restart 先建后切，构建失败不拆旧服务 --------------------


def _seed_running_frontend(workspace, registry, config, iid="spa"):
    """构造正在服务的前端实例：status=running、public/ 有旧产物、有路径别名。"""
    from local_webpage_access.hosting import _load_manifest
    from local_webpage_access.models import RouteMode, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway
    from tests.scripts.test_hosting import _seed_frontend_instance

    _seed_frontend_instance(workspace, registry, iid)
    manifest = _load_manifest(workspace, iid)
    manifest.status = Status.RUNNING
    manifest.desiredState = DesiredState.RUNNING
    manifest.static = StaticConfig(
        root="public",
        gateway="builtin",
        routeMode=RouteMode.NAME.value,
        routeHost=iid,
        hostPort=21100,
        enabled=True,
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    registry.update_status(iid, Status.RUNNING.value, desired_state="running")
    registry.set_static_enabled(iid, True)
    public = workspace.app_public(iid)
    public.mkdir(parents=True, exist_ok=True)
    (public / "index.html").write_text("<h1>old</h1>", encoding="utf-8")
    # 预置站点配置与路径别名片段（模拟旧服务仍在网关登记）
    gateway = StaticGateway(workspace, config)
    gateway.generate_site_config(iid, 21100, public, spa_fallback=True)
    alias_path = workspace.app_alias_config(iid)
    alias_path.parent.mkdir(parents=True, exist_ok=True)
    alias_path.write_text("# 旧别名片段\n", encoding="utf-8")
    return manifest


def test_restart_frontend_build_failure_keeps_old_service(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-864：前端 restart 构建失败时，旧产物/站点配置/别名原样保留且
    status 按 BUG-833 语义保留观测态 running（先建后切，不停旧服务）。"""
    import json

    from local_webpage_access import hosting
    from local_webpage_access.errors import BuildError

    _seed_running_frontend(workspace, registry, config, "spa")

    stop_calls: list[str] = []
    monkeypatch.setattr(
        hosting,
        "stop_instance",
        lambda *a, **k: stop_calls.append("stop_instance"),
    )

    def fake_run(cmd, *, cwd, log_path, **kw):
        raise BuildError("yarn build 编译失败", command=cmd, exit_code=1)

    monkeypatch.setattr(hosting, "run_command", fake_run)

    with pytest.raises(BuildError):
        restart_instance(workspace, config, registry, "spa")

    # 构建失败：不触发先停旧服务
    assert stop_calls == []
    # 旧产物原样保留
    assert (workspace.app_public("spa") / "index.html").read_text(encoding="utf-8") == "<h1>old</h1>"
    # 站点配置与别名片段未被拆除
    assert workspace.app_gateway_config("spa").is_file()
    assert workspace.app_alias_config("spa").is_file()
    # BUG-833 语义：status 保留观测值 running，失败只进操作态
    row = registry.get_instance("spa")
    assert row["status"] == Status.RUNNING.value
    op = json.loads(row["last_operation_json"])
    assert op["status"] == "failed" and op["kind"] == "deploy"


def test_restart_frontend_success_switches_after_build(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-864：restart 成功路径照常构建并切换为新产物（先建后切）。"""
    from local_webpage_access import hosting
    from tests.scripts.test_hosting import _subprocess_completed

    _seed_running_frontend(workspace, registry, config, "spa")

    def fake_run(cmd, *, cwd, log_path, **kw):
        if "build" in cmd:
            dist = Path(cwd) / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("<h1>new</h1>", encoding="utf-8")
        return _subprocess_completed(0)

    monkeypatch.setattr(hosting, "run_command", fake_run)

    manifest = restart_instance(workspace, config, registry, "spa")
    assert manifest.lastOperation["kind"] == "restart"
    assert manifest.lastOperation["status"] == "succeeded"
    assert manifest.status == Status.RUNNING
    assert (workspace.app_public("spa") / "index.html").read_text(encoding="utf-8") == "<h1>new</h1>"

    hosting.stop_instance(workspace, config, registry, "spa")


# ---- rebuild ---------------------------------------------------------------


def test_rebuild_container_forces_full_rebuild(workspace, registry, config, fake_runtime) -> None:
    """rebuild → host_container：down 旧 + build + up。"""
    _seed_container(workspace, registry, "api", deployed=True)
    fake_runtime._running = True
    rebuild_instance(workspace, config, registry, "api")
    assert "tag:sha256:img:lwa-api-app:prev" in fake_runtime.calls
    assert "down" in fake_runtime.calls
    assert "build" in fake_runtime.calls
    assert "up" in fake_runtime.calls


def test_rebuild_writes_build_queue_events(workspace, registry, config, fake_runtime) -> None:
    """rebuild 通过 BuildQueue 调度，应写入 build_start 事件（WBS-20.06）。"""
    _seed_container(workspace, registry, "api", deployed=False)
    rebuild_instance(workspace, config, registry, "api")
    events = registry.list_events("api")
    assert any(e["event_type"] == "build_start" for e in events)


# ---- remove ----------------------------------------------------------------


def test_remove_default_keeps_files_and_data(workspace, registry, config, fake_runtime) -> None:
    _seed_container(workspace, registry, "api", deployed=True)
    data_dir = workspace.app_data("api")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.sqlite").write_text("data")

    remove_instance(workspace, config, registry, "api")

    # registry 记录已删
    assert registry.get_instance("api") is None
    assert registry.get_container("api") is None
    # 磁盘文件 + data 保留
    assert workspace.app_dir("api").is_dir()
    assert (data_dir / "app.sqlite").is_file()


def test_remove_clears_pageviews(workspace, registry, config, fake_runtime) -> None:
    """BUG-090：删除实例应清空其浏览量，避免残留 / 同 ID 复用串数据。"""
    from local_webpage_access.pageviews import AccessHit, PageviewStore

    _seed_container(workspace, registry, "api", deployed=True)
    store = PageviewStore.for_workspace(workspace)
    store.record_hits(
        "api", "container", [AccessHit("2026-07-09T10:00:00+08:00", "GET", "/", 200, "1.1.1.1")]
    )
    assert store.summary().get("api", {}).get("hits") == 1
    store.close()

    remove_instance(workspace, config, registry, "api")

    store2 = PageviewStore.for_workspace(workspace)
    assert store2.summary().get("api") is None  # 浏览量已随实例删除清空
    store2.close()


def test_remove_purge_deletes_files(workspace, registry, config, fake_runtime) -> None:
    _seed_container(workspace, registry, "api", deployed=False)
    remove_instance(workspace, config, registry, "api", purge=True, force=True)
    assert registry.get_instance("api") is None
    assert not workspace.app_dir("api").exists()


def test_remove_purge_best_effort_removes_image(workspace, registry, config, fake_runtime) -> None:
    """BUG-345：purge 时按 imageId/image 尽力 docker rmi，避免小主机磁盘泄漏。"""
    m = _seed_container(workspace, registry, "api", deployed=True)
    assert m.container is not None
    m.container.imageId = "sha256:deadbeef"
    m.container.image = "lwa-api:latest"
    m.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(m)

    remove_instance(workspace, config, registry, "api", purge=True, force=True)

    assert any(c.startswith("rmi:") for c in fake_runtime.calls)
    assert "rmi:sha256:deadbeef" in fake_runtime.calls
    assert registry.get_instance("api") is None


def test_remove_purge_removes_version_tags(workspace, registry, config, fake_runtime) -> None:
    """purge 须先摘掉 b<build_id>/latest 标签，否则按 imageId 删除会因多引用失败。"""
    m = _seed_container(workspace, registry, "api", deployed=True)
    b1 = registry.add_build("api", status="running")
    registry.finish_build(b1, status="success")
    registry.record_build_artifacts(
        b1,
        image_ref=f"lwa-api-app:b{b1}",
        image_id="sha256:deadbeef",
        source_hash="h1",
        config_snapshot=None,
    )
    b2 = registry.add_build("api", status="running")
    registry.finish_build(b2, status="success")
    registry.record_build_artifacts(
        b2,
        image_ref=f"lwa-api-app:b{b2}",
        image_id="sha256:deadbeef",
        source_hash="h2",
        config_snapshot=None,
    )
    m.container.imageId = "sha256:deadbeef"
    m.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(m)

    remove_instance(workspace, config, registry, "api", purge=True, force=True)

    assert f"rmi:lwa-api-app:b{b1}" in fake_runtime.calls
    assert f"rmi:lwa-api-app:b{b2}" in fake_runtime.calls
    assert "rmi:lwa-api-app:latest" in fake_runtime.calls
    assert "rmi:lwa-api-app:prev" in fake_runtime.calls
    assert registry.get_instance("api") is None


def test_remove_purge_without_manifest_still_removes_prev_tag(
    workspace, registry, config, fake_runtime
) -> None:
    """manifest 损坏时仍须从 builds 引用推导并摘掉 prev/latest。"""
    m = _seed_container(workspace, registry, "api", deployed=True)
    b1 = registry.add_build("api", status="running")
    registry.finish_build(b1, status="success")
    registry.record_build_artifacts(
        b1,
        image_ref=f"lwa-api-app:b{b1}",
        image_id="sha256:deadbeef",
        source_hash="h1",
        config_snapshot=None,
    )
    m.container.imageId = "sha256:deadbeef"
    m.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(m)
    workspace.app_manifest_path("api").write_text("{not-json", encoding="utf-8")

    remove_instance(workspace, config, registry, "api", purge=True, force=True)

    assert f"rmi:lwa-api-app:b{b1}" in fake_runtime.calls
    assert "rmi:lwa-api-app:latest" in fake_runtime.calls
    assert "rmi:lwa-api-app:prev" in fake_runtime.calls


def test_remove_tolerates_corrupt_manifest(workspace, registry, config, fake_runtime) -> None:
    """BUG-347：local-web.json 损坏时 remove 仍按 registry 降级清理，不得整段崩溃。"""
    _seed_container(workspace, registry, "api", deployed=True)
    workspace.app_manifest_path("api").write_text("{not-json", encoding="utf-8")

    remove_instance(workspace, config, registry, "api")

    assert "down" in fake_runtime.calls
    assert registry.get_instance("api") is None


def test_remove_purge_protects_nonempty_data(workspace, registry, config, fake_runtime) -> None:
    """IMP-035：purge 但 data/ 非空且未 force → DataNonemptyError(code=data_nonempty)。"""
    from local_webpage_access.errors import DataNonemptyError

    _seed_container(workspace, registry, "api", deployed=False)
    data_dir = workspace.app_data("api")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.sqlite").write_text("data")

    with pytest.raises(DataNonemptyError, match="data/") as ei:
        remove_instance(workspace, config, registry, "api", purge=True, force=False)
    assert ei.value.code == "data_nonempty"
    # 实例仍在（保护生效）
    assert registry.get_instance("api") is not None


def test_remove_purge_force_deletes_nonempty_data(
    workspace, registry, config, fake_runtime
) -> None:
    _seed_container(workspace, registry, "api", deployed=False)
    data_dir = workspace.app_data("api")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.sqlite").write_text("data")

    remove_instance(workspace, config, registry, "api", purge=True, force=True)
    assert registry.get_instance("api") is None
    assert not workspace.app_dir("api").exists()


def test_remove_container_calls_compose_down(workspace, registry, config, fake_runtime) -> None:
    _seed_container(workspace, registry, "api", deployed=True)
    remove_instance(workspace, config, registry, "api")
    assert "stop" in fake_runtime.calls
    assert "down" in fake_runtime.calls


def test_remove_container_without_manifest_still_calls_compose_down(
    workspace, registry, config, fake_runtime
) -> None:
    """BUG-319：manifest 丢失时按 registry runtime 降级清理容器资源。"""
    _seed_container(workspace, registry, "api", deployed=True)
    workspace.app_manifest_path("api").unlink()

    remove_instance(workspace, config, registry, "api")

    assert "down" in fake_runtime.calls
    assert registry.get_instance("api") is None


def test_remove_static_without_manifest_still_disables_gateway(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-319：静态实例 manifest 缺失时仍按 registry 调用 gateway.disable。"""
    _seed_static(workspace, registry, "demo")
    workspace.app_manifest_path("demo").unlink()
    calls: list[str] = []

    class _FakeGW:
        def __init__(self, *a, **k) -> None:
            pass

        def disable(self, iid):
            calls.append(f"disable:{iid}")

        def cleanup_instance_routes(self, iid):
            calls.append(f"cleanup:{iid}")

    monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _FakeGW)

    remove_instance(workspace, config, registry, "demo")

    assert "disable:demo" in calls
    assert registry.get_instance("demo") is None


def test_remove_container_clears_path_alias_config(
    workspace, registry, fake_runtime, monkeypatch
) -> None:
    """BUG-268：容器 remove/purge 后应清理 aliases/<id>.conf 并同步主 Caddyfile。"""
    from local_webpage_access.config import Config, PortPool
    from local_webpage_access.static_gateway import StaticGateway

    caddy_config = Config(
        staticGateway="caddy",
        staticGatewayPort=8080,
        portPool=PortPool(start=21000, end=21050),
    )
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticGateway, "_reload_with_self_heal", lambda self: (True, ""))

    iid = "prd-workflow"
    _seed_container(workspace, registry, iid, deployed=True)
    alias_path = workspace.app_alias_config(iid)
    alias_path.parent.mkdir(parents=True, exist_ok=True)
    alias_path.write_text(
        f"# alias\nhandle_path /{iid}/* {{\n\treverse_proxy 127.0.0.1:21000\n}}\n",
        encoding="utf-8",
    )
    gw = StaticGateway(workspace, caddy_config)
    main = gw.main_config_path()
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(
        f":8080 {{\n\timport {alias_path.as_posix()}\n}}\n",
        encoding="utf-8",
    )

    remove_instance(workspace, caddy_config, registry, iid, purge=True, force=True)

    assert not alias_path.exists()
    main_text = main.read_text(encoding="utf-8") if main.is_file() else ""
    assert iid not in main_text
    assert "import" not in main_text or not main_text.strip()


# ---- 回归测试：BUG-025 ----------------------------------------------------
#
# BUG-025：``lwa remove .. --purge --force`` 会 ``shutil.rmtree(app_dir(".."))``，
#          越界删除工作区根。修复后非法 ID 在入口（instance_lock / app_dir）
#          即被拦截，rmtree 永不执行。


def test_remove_traversal_id_rejected_before_delete(
    workspace, registry, config, fake_runtime
) -> None:
    """``..`` 不得越界删除：调用前在工作区根留哨兵，必须原样保留。"""
    from local_webpage_access.errors import LwaError

    sentinel = workspace.root / "DO-NOT-DELETE.txt"
    sentinel.write_text("workspace root sentinel")
    # 预置 apps/ 下一个真实实例，证明合法路径不受影响
    _seed_static(workspace, registry, "demo")

    with pytest.raises(LwaError):
        remove_instance(workspace, config, registry, "..", purge=True, force=True)

    # 工作区根哨兵仍在；合法实例目录也仍在
    assert sentinel.is_file()
    assert workspace.app_dir("demo").is_dir()


def test_remove_purge_valid_id_confined_to_apps(workspace, registry, config, fake_runtime) -> None:
    """合法 purge 只删 apps/<id>/，不动 apps/ 同级与工作区根。"""
    sentinel = workspace.root / "DO-NOT-DELETE.txt"
    sentinel.write_text("workspace root sentinel")
    sibling = workspace.apps / "keep-me"
    sibling.mkdir(parents=True)
    (sibling / "f.txt").write_text("kept")

    _seed_static(workspace, registry, "demo")
    remove_instance(workspace, config, registry, "demo", purge=True, force=True)

    assert not workspace.app_dir("demo").exists()
    assert sentinel.is_file()
    assert (sibling / "f.txt").is_file()


# ---- observe_status --------------------------------------------------------


def test_observe_status_container_running(workspace, registry, config, fake_runtime) -> None:
    _seed_container(workspace, registry, "api", deployed=True)
    # manifest 落 stopped，但容器在跑 → observe 改写 running
    fake_runtime._running = True
    observed = observe_status(workspace, config, registry, "api")
    assert observed == Status.RUNNING
    assert registry.get_instance("api")["status"] == "running"


def test_observe_status_container_stopped(workspace, registry, config, fake_runtime) -> None:
    _seed_container(workspace, registry, "api", deployed=True)
    # manifest 落 running，容器实际没跑 → 改写 stopped
    from local_webpage_access.models import Status as S

    m = InstanceManifest.load(workspace.app_manifest_path("api"))
    m.status = S.RUNNING
    m.save(workspace.app_manifest_path("api"))
    registry.update_status("api", S.RUNNING.value)

    fake_runtime._running = False
    observed = observe_status(workspace, config, registry, "api")
    assert observed == Status.STOPPED
    assert registry.get_instance("api")["status"] == "stopped"


def test_observe_container_docker_permission_preserves_running(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-230：docker.sock 权限不足时不得把 running 误标为 stopped。"""
    from local_webpage_access.errors import DockerError
    from local_webpage_access.models import Status as S

    _seed_container(workspace, registry, "api", deployed=True)
    m = InstanceManifest.load(workspace.app_manifest_path("api"))
    m.status = S.RUNNING
    m.save(workspace.app_manifest_path("api"))
    registry.update_status("api", S.RUNNING.value)

    class _PermDeniedRuntime:
        def __init__(self, *a, **k) -> None:
            pass

        def is_running(self, iid):
            raise DockerError("Docker 权限不足（无法访问 docker.sock）：请执行 `newgrp docker`")

    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _PermDeniedRuntime)
    monkeypatch.setattr("local_webpage_access.health.http_ok", lambda port, **kw: (False, None))

    observed = observe_status(workspace, config, registry, "api")
    assert observed == Status.RUNNING
    row = registry.get_instance("api")
    assert row["status"] == "running"
    # M22：观测降级原因写入 observation_message，不再占用操作错误 last_error。
    assert row["last_error"] is None
    assert row["observation_message"] and "权限" in row["observation_message"]
    assert (
        "newgrp" in row["observation_message"] or "manager" in row["observation_message"]
    )
    assert row.get("observed_state") == "unknown"
    assert row.get("observation_error") == "permission_denied"
    assert row.get("runtime_access") == "permission_denied"
    assert row.get("last_trusted_state") == "running"


def test_observe_container_docker_permission_http_fallback_running(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-230：Docker 权限不足但 hostPort HTTP 可达时按 running。"""
    from local_webpage_access.errors import DockerError
    from local_webpage_access.models import Status as S

    _seed_container(workspace, registry, "api", deployed=True)
    m = InstanceManifest.load(workspace.app_manifest_path("api"))
    m.status = S.STOPPED
    m.save(workspace.app_manifest_path("api"))
    registry.update_status("api", S.STOPPED.value)

    class _PermDeniedRuntime:
        def __init__(self, *a, **k) -> None:
            pass

        def is_running(self, iid):
            raise DockerError("Docker 权限不足（无法访问 docker.sock）：请执行 `newgrp docker`")

    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _PermDeniedRuntime)
    monkeypatch.setattr("local_webpage_access.health.http_ok", lambda port, **kw: (True, 200))

    observed = observe_status(workspace, config, registry, "api")
    assert observed == Status.RUNNING
    assert registry.get_instance("api")["status"] == "running"


def test_observe_container_programming_error_preserves_trusted_state(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-240：TypeError 等编程异常不得伪装成干净 stopped。"""
    from local_webpage_access.models import Status as S

    _seed_container(workspace, registry, "api", deployed=True)
    registry.update_status("api", S.RUNNING.value)

    class _BrokenRuntime:
        def __init__(self, *a, **k) -> None:
            pass

        def is_running(self, iid):
            raise TypeError("programming bug")

    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _BrokenRuntime)
    observed = observe_status(workspace, config, registry, "api")
    row = registry.get_instance("api")
    assert observed == Status.RUNNING
    assert row["status"] == "running"
    assert row["observed_state"] == "unknown"
    assert row["observation_error"] == "unknown"
    assert row["runtime_access"] == "unknown"


def test_observe_container_trusted_state_refresh_on_concurrent_update(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-369：观测降级写回前须重读 registry，保留并发更新的 last_trusted_state。"""
    from local_webpage_access.errors import DockerError
    from local_webpage_access.models import Status as S

    _seed_container(workspace, registry, "api", deployed=True)
    registry.update_status(
        "api",
        S.STOPPED.value,
        last_trusted_state=S.STOPPED.value,
    )

    class _ConcurrentUpdateRuntime:
        def __init__(self, *a, **k) -> None:
            pass

        def is_running(self, iid):
            # 观测入口已读到 stopped；抛错前模拟另一写者更新为 running。
            registry.update_status(
                iid,
                S.RUNNING.value,
                last_trusted_state=S.RUNNING.value,
            )
            raise DockerError("Docker 权限不足（无法访问 docker.sock）：请执行 `newgrp docker`")

    monkeypatch.setattr(
        "local_webpage_access.docker_runtime.DockerRuntime",
        _ConcurrentUpdateRuntime,
    )
    monkeypatch.setattr("local_webpage_access.health.http_ok", lambda port, **kw: (False, None))

    observed = observe_status(workspace, config, registry, "api")
    row = registry.get_instance("api")
    assert observed == Status.RUNNING
    assert row["status"] == "running"
    assert row.get("observed_state") == "unknown"
    assert row.get("observation_error") == "permission_denied"
    assert row.get("last_trusted_state") == "running"


def test_observe_status_no_change_no_event(workspace, registry, config, fake_runtime) -> None:
    """观测状态与现状一致时不写 status_change 事件。"""
    _seed_container(workspace, registry, "api", deployed=True)
    fake_runtime._running = False  # 与 manifest stopped 一致
    events_before = registry.list_events("api")
    observe_status(workspace, config, registry, "api")
    events_after = registry.list_events("api")
    assert len(events_after) == len(events_before)


def test_observe_status_holds_instance_lock_while_saving(
    workspace, registry, config, fake_runtime, monkeypatch
) -> None:
    """BUG-320：观测回写 manifest 必须受同一实例生命周期锁保护。"""
    _seed_container(workspace, registry, "api", deployed=True)
    fake_runtime._running = True
    lock_held = False
    saved_under_lock = False
    original_save = InstanceManifest.save

    def checked_save(self, path):
        # save 外包 suppress(Exception)，不能在此 assert；用标志事后校验。
        nonlocal saved_under_lock
        saved_under_lock = lock_held
        return original_save(self, path)

    @contextlib.contextmanager
    def tracked_lock(*args, **kwargs):
        nonlocal lock_held
        lock_held = True
        try:
            yield
        finally:
            lock_held = False

    monkeypatch.setattr("local_webpage_access.lifecycle.instance_lock", tracked_lock)
    monkeypatch.setattr(InstanceManifest, "save", checked_save)
    assert observe_status(workspace, config, registry, "api") == Status.RUNNING
    assert saved_under_lock, "observe_status 保存时未持实例锁"


def test_observe_static_status_uses_health_when_pid_missing(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-052：PID 文件缺失但 HTTP 仍可用时，观测应为 running。"""
    from local_webpage_access.lifecycle import _observe_static_status
    from local_webpage_access.models import Status
    from tests.scripts._helpers import make_static_manifest

    workspace.ensure_app_dirs("demo")
    m = make_static_manifest("demo")
    m.status = Status.RUNNING
    m.static.enabled = True
    m.static.hostPort = 21100
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)
    registry.set_static_enabled("demo", True)

    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.health_check",
        lambda self, port, **kw: port == 21100,
    )

    observed = _observe_static_status(workspace, config, registry, "demo")
    assert observed == Status.RUNNING


# ---- DEV-043 / BUG-071：状态模型区分 gateway_down / config_invalid ------------


def _patch_gateway_for_observe(
    monkeypatch,
    *,
    backend: str = "caddy",
    admin_alive: bool = False,
    health_ok: bool = False,
    pid_alive: bool = False,
) -> None:
    """桩 StaticGateway 探测方法，供 _observe_static_status 的 Caddy 区分测试。"""
    from local_webpage_access import static_gateway

    class _FakeGW:
        def __init__(self, *a, **kw):
            pass

        def detect_backend(self):
            return backend

        def _admin_alive(self, **kw):
            return admin_alive

        def health_check(self, port, **kw):
            return health_ok

        def _pid_alive(self, pid):
            return pid_alive

    monkeypatch.setattr(static_gateway, "StaticGateway", _FakeGW)


def _seed_enabled_static(workspace, registry, iid="demo", host_port=21100):
    from local_webpage_access.models import StaticConfig
    from tests.scripts._helpers import make_static_manifest

    workspace.ensure_app_dirs(iid)
    m = make_static_manifest(
        iid,
        desiredState=DesiredState.RUNNING,
        status=Status.RUNNING,
        static=StaticConfig(hostPort=host_port),
    )
    m.static.enabled = True
    m.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(m)
    registry.set_static_enabled(iid, True)
    return m


def test_observe_distinguishes_gateway_down(workspace, registry, config, monkeypatch) -> None:
    """BUG-071/DEV-043：Caddy master 挂掉时 enabled 实例标 gateway_down，不再误标 stopped。"""
    from local_webpage_access.lifecycle import _observe_static_status

    _seed_enabled_static(workspace, registry, "demo", host_port=21100)
    _patch_gateway_for_observe(monkeypatch, backend="caddy", admin_alive=False, health_ok=False)
    assert _observe_static_status(workspace, config, registry, "demo") == Status.GATEWAY_DOWN


def test_observe_config_invalid_when_master_up_but_site_unreachable(
    workspace, registry, config, monkeypatch
) -> None:
    """DEV-043：master 在线但站点 hostPort 不通 → config_invalid（路由/配置问题）。"""
    from local_webpage_access.lifecycle import _observe_static_status

    _seed_enabled_static(workspace, registry, "demo", host_port=21100)
    _patch_gateway_for_observe(monkeypatch, backend="caddy", admin_alive=True, health_ok=False)
    assert _observe_static_status(workspace, config, registry, "demo") == Status.CONFIG_INVALID


def test_observe_health_first_keeps_running_even_if_admin_down(
    workspace, registry, config, monkeypatch
) -> None:
    """健康优先：即便 admin 探测失败，只要 hostPort HTTP 可达仍判 running（向后兼容）。"""
    from local_webpage_access.lifecycle import _observe_static_status

    _seed_enabled_static(workspace, registry, "demo", host_port=21100)
    _patch_gateway_for_observe(monkeypatch, backend="caddy", admin_alive=False, health_ok=True)
    assert _observe_static_status(workspace, config, registry, "demo") == Status.RUNNING


# ---- BUG-858：import 后未启动（desiredState=stopped）不误报 config_invalid -------


def test_observe_imported_not_started_static_is_stopped_not_config_invalid(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-858：static_sites 行 enabled=1 但 desiredState=stopped（import 未启动），
    即便 Caddy master 在线也应观测为 stopped，而非 config_invalid。"""
    from local_webpage_access.lifecycle import _observe_static_status
    from tests.scripts._helpers import make_static_manifest

    # 模拟 import 后未启动：enabled 已登记但 host_port 为 NULL，期望态 stopped
    workspace.ensure_app_dirs("demo")
    m = make_static_manifest("demo")
    m.static.enabled = True
    m.static.hostPort = None
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)
    registry.set_static_enabled("demo", True)
    assert registry.get_instance("demo")["desired_state"] == "stopped"

    _patch_gateway_for_observe(monkeypatch, backend="caddy", admin_alive=True, health_ok=False)
    assert _observe_static_status(workspace, config, registry, "demo") == Status.STOPPED


def test_observe_desired_stopped_still_reports_running_when_serving(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-858 健康优先边界：desiredState=stopped 但服务实际可达，仍如实报 running。"""
    from local_webpage_access.lifecycle import _observe_static_status
    from tests.scripts._helpers import make_static_manifest

    workspace.ensure_app_dirs("demo")
    m = make_static_manifest("demo")
    m.static.enabled = True
    m.static.hostPort = 21100
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)
    registry.set_static_enabled("demo", True)

    _patch_gateway_for_observe(monkeypatch, backend="caddy", admin_alive=True, health_ok=True)
    assert _observe_static_status(workspace, config, registry, "demo") == Status.RUNNING


def test_recover_instance_brings_up_gateway_then_restarts(
    workspace, registry, config, monkeypatch
) -> None:
    """DEV-043 recover：Caddy 静态 + master 离线时，先 maybe_start_gateway 再 restart。"""
    from local_webpage_access import gateway_service, lifecycle
    from local_webpage_access import static_gateway as sg

    _seed_enabled_static(workspace, registry, "demo", host_port=21100)

    calls: list[str] = []

    class _FakeGW:
        def __init__(self, *a, **kw):
            pass

        def detect_backend(self):
            return "caddy"

        def _admin_alive(self, **kw):
            return False

    monkeypatch.setattr(sg, "StaticGateway", _FakeGW)
    monkeypatch.setattr(
        gateway_service,
        "maybe_start_gateway",
        lambda *a, **kw: calls.append("gateway"),
    )
    monkeypatch.setattr(
        lifecycle,
        "_restart_instance_locked",
        lambda *a, **kw: (
            calls.append("restart") or _seed_enabled_static(workspace, registry, "demo")
        ),
    )

    lifecycle.recover_instance(workspace, config, registry, "demo")
    assert calls == ["gateway", "restart"]


def test_recover_instance_skips_gateway_when_admin_already_up(
    workspace, registry, config, monkeypatch
) -> None:
    """recover：master 已在线时不重复拉网关，直接 restart。"""
    from local_webpage_access import gateway_service, lifecycle
    from local_webpage_access import static_gateway as sg

    _seed_enabled_static(workspace, registry, "demo", host_port=21100)
    calls: list[str] = []

    class _FakeGW:
        def __init__(self, *a, **kw):
            pass

        def detect_backend(self):
            return "caddy"

        def _admin_alive(self, **kw):
            return True

    monkeypatch.setattr(sg, "StaticGateway", _FakeGW)
    monkeypatch.setattr(
        gateway_service, "maybe_start_gateway", lambda *a, **kw: calls.append("gateway")
    )
    monkeypatch.setattr(
        lifecycle, "_restart_instance_locked", lambda *a, **kw: calls.append("restart")
    )
    lifecycle.recover_instance(workspace, config, registry, "demo")
    assert calls == ["restart"]


# ---- 回归测试：BUG-046 ----------------------------------------------------
#
# BUG-046：``instance_lock`` 在长耗时操作期间不刷新锁文件时间戳，
#          超过 ``_STALE_LOCK_SECONDS``（30 分钟）后会被另一进程误回收，
#          导致跨进程并发操作同一实例。修复后用后台心跳线程周期性刷新。


def test_instance_lock_heartbeat_refreshes_timestamp(workspace) -> None:
    """持锁期间心跳线程应刷新锁文件时间戳（BUG-046）。

    构造一个持锁 2 个心跳间隔的场景，验证锁文件第二行（时间戳）在持锁期间
    被刷新过（不是初始值）。
    """
    import os
    import time as _t

    from local_webpage_access import lifecycle

    # 把心跳间隔压到很短，让测试快速验证刷新
    monkeypatch_interval = 0.05
    original = lifecycle._LOCK_HEARTBEAT_INTERVAL
    lifecycle._LOCK_HEARTBEAT_INTERVAL = monkeypatch_interval
    try:
        lock_path = workspace.run / "lifecycle-hb.lock"
        with instance_lock(workspace, "hb"):
            ts_initial = lock_path.read_text(encoding="utf-8").strip().splitlines()[1]
            # 等待至少 2 个心跳间隔，让后台线程刷新
            _t.sleep(monkeypatch_interval * 4)
            ts_after = lock_path.read_text(encoding="utf-8").strip().splitlines()[1]
            # 时间戳应被刷新（增大）
            assert float(ts_after) > float(ts_initial)
            # 锁文件 PID 应仍是当前进程
            pid_line = lock_path.read_text(encoding="utf-8").strip().splitlines()[0]
            assert int(pid_line) == os.getpid()
    finally:
        lifecycle._LOCK_HEARTBEAT_INTERVAL = original


def test_touch_lock_heartbeat_never_exposes_empty_payload(
    workspace, monkeypatch
) -> None:
    """BUG-606：心跳刷新不得在写入新载荷前清空锁文件。"""
    import os

    from local_webpage_access import file_lock, lifecycle

    lock_path = workspace.run / "lifecycle-hb-consistent.lock"
    lock_path.write_text(f"{os.getpid()}\n1.000\n", encoding="utf-8")
    original_ftruncate = file_lock.os.ftruncate
    observed_during_truncate: list[str] = []

    def _observing_ftruncate(fd: int, length: int) -> None:
        # write_lock_payload 必须已先 os.write 完整载荷，才进入截断。
        observed_during_truncate.append(lock_path.read_text(encoding="utf-8"))
        original_ftruncate(fd, length)

    monkeypatch.setattr(file_lock.os, "ftruncate", _observing_ftruncate)
    lifecycle._touch_lock_heartbeat(lock_path)

    assert observed_during_truncate, "心跳刷新必须经过写后截断观测点"
    assert all(
        len(content.strip().splitlines()) >= 2
        for content in observed_during_truncate
    )
    content = lock_path.read_text(encoding="utf-8").strip().splitlines()
    assert content[0] == str(os.getpid())
    assert float(content[1]) > 1.0


def test_read_lock_payload_retries_incomplete_read(workspace, monkeypatch) -> None:
    """BUG-606：读取器遇到瞬时单行载荷时应重读完整载荷。"""
    from local_webpage_access import lifecycle

    lock_path = workspace.run / "lifecycle-hb-retry.lock"
    reads = iter(["123\n", "123\n456.000\n"])

    def _read_text(_self, *args, **kwargs):
        return next(reads)

    monkeypatch.setattr(Path, "read_text", _read_text)

    assert lifecycle._read_lock_payload(lock_path) == (123, 456.0)


def test_read_lock_payload_persistent_invalid_content_degrades_safely(
    workspace, monkeypatch
) -> None:
    """BUG-606：持续无效的观测载荷不应向诊断路径抛异常。"""
    from local_webpage_access import lifecycle

    lock_path = workspace.run / "lifecycle-hb-invalid.lock"
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: "invalid\n")

    assert lifecycle._read_lock_payload(lock_path) == (0, 0.0)


def test_read_lock_payload_persistent_single_line_preserves_pid(
    workspace, monkeypatch
) -> None:
    """BUG-606：持续单行时保留 PID，供调用方用 mtime 兜底。"""
    from local_webpage_access import lifecycle

    lock_path = workspace.run / "lifecycle-hb-single-line.lock"
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: "123\n")

    assert lifecycle._read_lock_payload(lock_path) == (123, 0.0)


def test_instance_lock_heartbeat_keeps_lock_fresh(workspace, monkeypatch) -> None:
    """持锁超过 stale 阈值后锁仍不应被判为陈旧（BUG-046 核心）。

    通过缩短 ``_STALE_LOCK_SECONDS`` + ``_LOCK_HEARTBEAT_INTERVAL``，模拟
    长耗时 rebuild 场景：持锁时间 > stale 阈值，但因心跳刷新，
    ``_lock_is_stale`` 返回 False。
    """
    import time as _t

    from local_webpage_access import lifecycle

    monkeypatch.setattr(lifecycle, "_STALE_LOCK_SECONDS", 0.5)
    monkeypatch.setattr(lifecycle, "_LOCK_HEARTBEAT_INTERVAL", 0.1)
    lock_path = workspace.run / "lifecycle-long.lock"
    with instance_lock(workspace, "long", timeout=1):
        # 持锁 1s（> stale 0.5s），心跳每 0.1s 刷新一次
        _t.sleep(1.0)
        # 锁不应被判为 stale（因为心跳在持续刷新）
        assert lifecycle._lock_is_stale(lock_path) is False


# ---- 回归测试：BUG-604（issue #17）----------------------------------------
#
# BUG-604：持锁者心跳正常时错误消息仍统一拼"等待超时 + 请稍候重试"，
#          正常进行中的长构建被误读为死锁（现场：daemon 构建 34 分钟，CLI
#          报"占用超时请重试"却注明"心跳仍在刷新"）。修复后
#          _lock_timeout_message 按 PID 存活 × 心跳新鲜度三分支。


def _write_lock_file(lock_path, pid: int, ts: float) -> None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(f"{pid}\n{ts:.3f}\n", encoding="utf-8")


def test_lock_timeout_message_fresh_heartbeat_waits_not_retries(workspace) -> None:
    """BUG-604：持有者存活且心跳新鲜 → 提示耐心等待，不得出现超时/请重试。"""
    import os
    import time as _t

    from local_webpage_access.lifecycle import _lock_timeout_message

    lock_path = workspace.run / "lifecycle-i17f.lock"
    _write_lock_file(lock_path, os.getpid(), _t.time())
    msg = _lock_timeout_message("i17f", lock_path, 30.0)

    assert "仍在刷新" in msg
    assert "请耐心等待" in msg
    # issue #17 的矛盾措辞不得再出现在"正常进行中"分支
    assert "等待超时" not in msg
    assert "稍候重试" not in msg


def test_lock_timeout_message_stale_heartbeat_suspects_holder(workspace) -> None:
    """BUG-604/605：持有者存活但心跳停滞 → 提示排查并安全终止持有进程。

    项目无 unlock 命令，且 BUG-213 要求锁文件不 unlink（同 inode 互斥）；
    文案不得出现"强制解锁"这类引导手工删锁文件的建议。
    """
    import os
    import time as _t

    from local_webpage_access import lifecycle
    from local_webpage_access.lifecycle import _lock_timeout_message

    lock_path = workspace.run / "lifecycle-i17s.lock"
    _write_lock_file(
        lock_path, os.getpid(), _t.time() - lifecycle._STALE_LOCK_SECONDS * 2
    )
    msg = _lock_timeout_message("i17s", lock_path, 30.0)

    assert "停滞" in msg
    assert "疑似" in msg
    assert "安全终止" in msg  # flock 随进程退出释放，锁文件不动
    assert "强制解锁" not in msg  # BUG-605：不得建议不可执行的强制解锁


def test_lock_timeout_message_dead_pid_reports_residual_lock(workspace) -> None:
    """BUG-604/605：持有者已退出 → 仅提示重试（锁已随进程退出释放）。"""
    import time as _t

    from local_webpage_access.lifecycle import _lock_timeout_message, _pid_alive

    dead_pid = 4194304
    assert _pid_alive(dead_pid) is False
    lock_path = workspace.run / "lifecycle-i17d.lock"
    _write_lock_file(lock_path, dead_pid, _t.time())
    msg = _lock_timeout_message("i17d", lock_path, 30.0)

    assert "已退出" in msg
    assert "可稍候重试" in msg
    assert "强制解锁" not in msg  # BUG-605：不得建议不可执行的强制解锁


def test_lock_timeout_message_missing_lock_generic(workspace) -> None:
    """BUG-604：锁文件缺失/不可读 → 保持通用占位消息（不抛异常）。"""
    from local_webpage_access.lifecycle import _lock_timeout_message

    msg = _lock_timeout_message("i17x", workspace.run / "no-such.lock", 30.0)
    assert "等待超时" in msg


# ---- 回归测试：BUG-047 ----------------------------------------------------
#
# BUG-047：``remove_instance`` 先写 remove 事件再删除实例，但 events 表
#          ``ON DELETE CASCADE`` 会把事件一起删掉，审计链断裂。修复后
#          remove 事件以 orphan event（instance_id=NULL）写入，不受级联影响。


def test_remove_keeps_audit_event_as_orphan(workspace, registry, config, fake_runtime) -> None:
    """remove 后 remove 事件应作为孤儿事件保留（BUG-047）。"""
    _seed_container(workspace, registry, "api", deployed=True)
    remove_instance(workspace, config, registry, "api")

    # 实例已删
    assert registry.get_instance("api") is None
    # 但 remove 事件仍在（作为 instance_id=NULL 的孤儿事件）
    all_events = registry.list_events(None)
    remove_events = [e for e in all_events if e["event_type"] == "remove"]
    assert len(remove_events) >= 1
    # 孤儿事件的 instance_id 为 NULL
    assert remove_events[-1]["instance_id"] is None
    # message 中保留了实例 ID 文本，便于追溯
    assert "api" in remove_events[-1]["message"]


def test_remove_writes_stage_orphan_events(
    workspace, registry, config, fake_runtime, caplog
) -> None:
    """IMP-041：remove 各阶段写 orphan remove_stage 事件与可 grep 日志。

    不依赖全局 logging 配置：setup_logging 会把 ``local_webpage_access`` 父
    logger 的 propagate 置 False 并跨测试残留，caplog 的 handler 挂在 root，
    故必须把 handler 直接加到 lifecycle 子 logger 上，记录才不会被截断。
    """
    import logging

    from local_webpage_access import lifecycle as lifecycle_mod

    logger = lifecycle_mod.log
    logger.addHandler(caplog.handler)
    orig_level = logger.level
    logger.setLevel(logging.INFO)
    try:
        _seed_container(workspace, registry, "api", deployed=True)
        remove_instance(workspace, config, registry, "api", purge=False, force=False)
    finally:
        logger.removeHandler(caplog.handler)
        logger.setLevel(orig_level)

    stages = [e for e in registry.list_events(None) if e["event_type"] == "remove_stage"]
    names = []
    for ev in stages:
        assert ev["instance_id"] is None
        assert "instance=api" in ev["message"]
        assert "purge=false" in ev["message"]
        m = ev["message"]
        # message: remove stage=<name> ...
        part = m.split("stage=", 1)[1].split(" ", 1)[0]
        names.append(part)
    for required in (
        "begin",
        "stop",
        "compose_down",
        "alias_cleanup",
        "registry_delete",
        "pageviews_clear",
        "purge_tree",
        "done",
    ):
        assert required in names, f"missing stage {required} in {names}"
    assert any("stage=purge_tree" in e["message"] and "result=skip" in e["message"] for e in stages)
    assert any("remove stage=begin" in r.message for r in caplog.records)
    assert any("remove stage=done" in r.message for r in caplog.records)


def test_remove_data_guard_logs_fail_stage(workspace, registry, config, fake_runtime) -> None:
    """IMP-041：data_nonempty 拒绝前写 data_guard fail orphan event。"""
    from local_webpage_access.errors import DataNonemptyError

    _seed_container(workspace, registry, "api", deployed=False)
    data_dir = workspace.app_data("api")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.sqlite").write_text("data")

    with pytest.raises(DataNonemptyError):
        remove_instance(workspace, config, registry, "api", purge=True, force=False)

    stages = [e for e in registry.list_events(None) if e["event_type"] == "remove_stage"]
    assert any("stage=data_guard" in e["message"] and "result=fail" in e["message"] for e in stages)
    assert registry.get_instance("api") is not None


# ---- IMP-012：冗余实例批量清理 --------------------------------------------


def _seed_redundant(workspace, registry, iid: str, zip_bytes: bytes, created_at: str):
    """构造一个带 original.zip 的实例，并固定 created_at 用于冗余排序判定。"""
    _seed_container(workspace, registry, iid)
    zip_path = workspace.app_original_zip(iid)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    zip_path.write_bytes(zip_bytes)
    row = registry.get_instance(iid)
    row["created_at"] = created_at
    registry.upsert_instance(row)
    return row


_SAME_ZIP = b"identical-zip-bytes-for-grouping"
_OTHER_ZIP = b"different-content"


def test_list_redundant_keeps_oldest(workspace, registry, config) -> None:
    """IMP-012：同指纹分组保留 createdAt 最早者，其余为冗余。"""
    _seed_redundant(workspace, registry, "oldest", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "newer", _SAME_ZIP, "2026-07-02T10:00:00")
    _seed_redundant(workspace, registry, "unique", _OTHER_ZIP, "2026-07-03T10:00:00")

    redundant = list_redundant_instances(workspace, registry)
    ids = [r["id"] for r in redundant]
    assert ids == ["newer"]  # oldest 保留；unique 唯一不参与
    assert redundant[0]["sourceZipHash"]  # 带指纹
    assert redundant[0]["configLossReasons"] == []  # 无独立配置（issue #31）


def test_redundant_ignores_empty_hash(workspace, registry, config) -> None:
    """IMP-012：无 original.zip 的实例不参与分组（空 hash 不参与）。"""
    _seed_redundant(workspace, registry, "a", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "b", _SAME_ZIP, "2026-07-02T10:00:00")
    # c 无 original.zip
    _seed_container(workspace, registry, "c")
    assert not workspace.app_original_zip("c").exists()

    redundant = list_redundant_instances(workspace, registry)
    assert [r["id"] for r in redundant] == ["b"]  # c 被排除


def test_remove_redundant_keeps_oldest_and_purges(workspace, registry, config) -> None:
    """IMP-012：remove_redundant 移除冗余、保留最早者并清理磁盘（purge）。"""
    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "drop", _SAME_ZIP, "2026-07-02T10:00:00")

    outcome = remove_redundant(workspace, config, registry, purge=True, force=True)
    assert outcome["removed"] == ["drop"]
    assert outcome["skipped"] == []
    assert registry.get_instance("drop") is None
    assert registry.get_instance("keep") is not None  # 最早者保留
    assert not workspace.app_dir("drop").exists()  # purge 删了磁盘


def test_remove_redundant_none_when_all_unique(workspace, registry, config) -> None:
    """IMP-012：所有实例指纹唯一时无冗余可删。"""
    _seed_redundant(workspace, registry, "a", b"aaa", "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "b", b"bbb", "2026-07-02T10:00:00")
    assert list_redundant_instances(workspace, registry) == []
    outcome = remove_redundant(workspace, config, registry)
    assert outcome["removed"] == []
    assert outcome["skipped"] == []


# ---- issue #31：携带独立配置的冗余目标默认跳过 -----------------------------


def _guard_manifest_for(workspace, iid: str) -> None:
    """给实例的 manifest 写入路径别名 + buildEnv，模拟「删除即丢配置」场景。"""
    from local_webpage_access.models import InstanceManifest, RouteMode

    path = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(path)
    manifest.container.routeMode = RouteMode.NAME.value
    manifest.container.routeHost = "my-alias"
    manifest.buildEnv = {"VITE_BASE": "/my-alias/"}
    manifest.save(path)


def test_redundant_list_reports_config_loss_reasons(workspace, registry, config) -> None:
    """issue #31：list_redundant_instances 对带别名/buildEnv 的目标给出理由。"""
    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "plain", _SAME_ZIP, "2026-07-02T10:00:00")
    _seed_redundant(workspace, registry, "curated", _SAME_ZIP, "2026-07-03T10:00:00")
    _guard_manifest_for(workspace, "curated")

    redundant = {r["id"]: r for r in list_redundant_instances(workspace, registry)}
    assert set(redundant) == {"plain", "curated"}  # keep 为最早者保留
    assert redundant["plain"]["configLossReasons"] == []
    reasons = redundant["curated"]["configLossReasons"]
    assert any("my-alias" in r for r in reasons)
    assert any("buildEnv" in r for r in reasons)


def test_remove_redundant_skips_config_loss_targets(workspace, registry, config) -> None:
    """issue #31：携带独立配置的冗余目标默认跳过，不删除。"""
    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "curated", _SAME_ZIP, "2026-07-02T10:00:00")
    _guard_manifest_for(workspace, "curated")

    outcome = remove_redundant(workspace, config, registry)
    assert outcome["removed"] == []
    assert [s["id"] for s in outcome["skipped"]] == ["curated"]
    assert any("my-alias" in r for r in outcome["skipped"][0]["reasons"])
    assert registry.get_instance("curated") is not None  # 未被删除


def test_remove_redundant_allow_config_loss_overrides(workspace, registry, config) -> None:
    """issue #31：allow_config_loss=True 时携带独立配置的目标也可删除。"""
    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "curated", _SAME_ZIP, "2026-07-02T10:00:00")
    _guard_manifest_for(workspace, "curated")

    outcome = remove_redundant(
        workspace, config, registry, purge=True, force=True, allow_config_loss=True
    )
    assert outcome["removed"] == ["curated"]
    assert outcome["skipped"] == []
    assert registry.get_instance("curated") is None
    assert registry.get_instance("keep") is not None


# ---- BUG-644：独立 buildHooks/preStart 计入冗余清理配置保护 --------------------


def _hook_manifest_for(workspace, iid: str, *, hooks: bool = False, pre_start: bool = False):
    """给实例 manifest 写入独立构建/启动钩子，模拟「删除即丢配置」场景。"""
    from local_webpage_access.models import InstanceManifest

    path = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(path)
    if hooks:
        manifest.buildHooks = ["echo custom-build"]
    if pre_start:
        manifest.preStart = "echo custom-start"
    manifest.save(path)


def test_redundant_config_loss_includes_build_hooks(workspace, registry, config) -> None:
    """BUG-644：独立 buildHooks 计入配置保护——无 allow_config_loss 时 purge 也跳过。"""
    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "hooked", _SAME_ZIP, "2026-07-02T10:00:00")
    _hook_manifest_for(workspace, "hooked", hooks=True)

    # 预览与删除共用同一判定：configLossReasons 必须带上 buildHooks
    redundant = {r["id"]: r for r in list_redundant_instances(workspace, registry)}
    assert any("buildHooks" in r for r in redundant["hooked"]["configLossReasons"])

    outcome = remove_redundant(workspace, config, registry, purge=True, force=True)
    assert outcome["removed"] == []
    assert [s["id"] for s in outcome["skipped"]] == ["hooked"]
    assert any("buildHooks" in r for r in outcome["skipped"][0]["reasons"])
    assert registry.get_instance("hooked") is not None
    assert workspace.app_manifest_path("hooked").exists()  # 未被 purge


def test_redundant_config_loss_includes_pre_start(workspace, registry, config) -> None:
    """BUG-644：独立 preStart 计入配置保护——无 allow_config_loss 时 purge 也跳过。"""
    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "prestart", _SAME_ZIP, "2026-07-02T10:00:00")
    _hook_manifest_for(workspace, "prestart", pre_start=True)

    redundant = {r["id"]: r for r in list_redundant_instances(workspace, registry)}
    assert any("preStart" in r for r in redundant["prestart"]["configLossReasons"])

    outcome = remove_redundant(workspace, config, registry, purge=True, force=True)
    assert outcome["removed"] == []
    assert [s["id"] for s in outcome["skipped"]] == ["prestart"]
    assert any("preStart" in r for r in outcome["skipped"][0]["reasons"])
    assert registry.get_instance("prestart") is not None
    assert workspace.app_manifest_path("prestart").exists()


def test_redundant_hooks_allow_config_loss_overrides(workspace, registry, config) -> None:
    """BUG-644：用户显式 allow_config_loss 时钩子保护可覆盖（可删除）。"""
    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "hooked", _SAME_ZIP, "2026-07-02T10:00:00")
    _hook_manifest_for(workspace, "hooked", hooks=True, pre_start=True)

    outcome = remove_redundant(
        workspace, config, registry, purge=True, force=True, allow_config_loss=True
    )
    assert outcome["removed"] == ["hooked"]
    assert outcome["skipped"] == []
    assert registry.get_instance("hooked") is None


# ---- BUG-639：锁内候选复核不得退化为逐目标全库指纹重算 ---------------------


def test_remove_redundant_fingerprint_reads_are_linear(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-639：批量清理的 ZIP 指纹读取次数必须保持线性。

    8 个同源实例全部因非空 data 目录跳过删除时，旧实现在每个目标的删除
    锁内重新执行一次 list_redundant_instances（全库 ZIP 读取），本场景共
    64 次全量读取（8 预览 + 7 目标 × 8 全库）；修复后预览全库扫描一次，
    锁内每个目标仅复核自身与保留者两个 ZIP。断言上限 3N（N 次预览 +
    2N 次锁内复核）。
    """
    from local_webpage_access import lifecycle as lc

    for i in range(8):
        iid = f"dup{i}"
        _seed_redundant(workspace, registry, iid, _SAME_ZIP, f"2026-07-0{i + 1}T10:00:00")
        data_dir = workspace.app_data(iid)
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "keep.bin").write_bytes(b"x")

    real_fp = lc._instance_zip_fingerprint
    reads = {"n": 0}

    def _counting_fp(ws, iid):
        reads["n"] += 1
        return real_fp(ws, iid)

    monkeypatch.setattr(lc, "_instance_zip_fingerprint", _counting_fp)

    outcome = remove_redundant(workspace, config, registry, purge=True)  # 无 force → data 保护全跳过

    assert outcome["removed"] == []
    assert len(outcome["skipped"]) == 7  # dup0 为保留者，不参与删除
    assert reads["n"] <= 3 * 8  # 旧实现为 64


def test_remove_redundant_recheck_rejects_replaced_target_zip(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-639：目标 ZIP 在预览后被替换时，锁内复核须拒绝删除。

    复核仅重算目标与保留者指纹：目标指纹漂移即不再是冗余候选。
    """
    from local_webpage_access import lifecycle as lc

    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "drop", _SAME_ZIP, "2026-07-02T10:00:00")

    real_remove = lc.remove_instance

    def _swap_target_zip_then_remove(*args, **kwargs):
        workspace.app_original_zip("drop").write_bytes(b"replaced-after-preview")
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(lc, "remove_instance", _swap_target_zip_then_remove)

    outcome = remove_redundant(workspace, config, registry, purge=True, force=True)
    assert outcome["removed"] == []
    assert [s["id"] for s in outcome["skipped"]] == ["drop"]
    assert any("不再是冗余候选" in r for r in outcome["skipped"][0]["reasons"])
    assert registry.get_instance("drop") is not None


def test_remove_redundant_recheck_falls_back_when_keeper_lost(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-639：保留者消失时退回全库复查，语义与旧实现一致。

    保留者 original.zip 在预览后被移除：目标 drop 按全库复查成为新的
    最早者（不再冗余，跳过），drop2 仍在其后（正常删除）。
    """
    from local_webpage_access import lifecycle as lc

    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "drop", _SAME_ZIP, "2026-07-02T10:00:00")
    _seed_redundant(workspace, registry, "drop2", _SAME_ZIP, "2026-07-03T10:00:00")

    real_remove = lc.remove_instance

    def _strip_keeper_zip_then_remove(*args, **kwargs):
        keeper_zip = workspace.app_original_zip("keep")
        if keeper_zip.exists():
            keeper_zip.unlink()
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(lc, "remove_instance", _strip_keeper_zip_then_remove)

    outcome = remove_redundant(workspace, config, registry, purge=True, force=True)
    assert outcome["removed"] == ["drop2"]  # drop 成为新的最早者，保留
    assert [s["id"] for s in outcome["skipped"]] == ["drop"]
    assert any("不再是冗余候选" in r for r in outcome["skipped"][0]["reasons"])
    assert registry.get_instance("drop") is not None


def test_cli_remove_redundant_preview_marks_deletion_when_allow_config_loss(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-634：--allow-config-loss 时预览不得再标「将跳过」（与实际处置一致）。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from local_webpage_access.registry import Registry

    _seed_redundant(workspace, registry, "keep", _SAME_ZIP, "2026-07-01T10:00:00")
    _seed_redundant(workspace, registry, "curated", _SAME_ZIP, "2026-07-02T10:00:00")
    _guard_manifest_for(workspace, "curated")

    def _fake_open():  # CLI 收尾会 close，故每次返回新打开的 Registry
        reg = Registry(workspace.root / "registry" / "local-web.db")
        reg.open()
        return workspace, config, reg

    monkeypatch.setattr(
        "local_webpage_access.cli.lifecycle.open_workspace_registry",
        _fake_open,
    )

    runner = CliRunner()
    res = runner.invoke(app, ["remove", "--redundant", "--yes"])
    assert res.exit_code == 0, res.output
    assert "将跳过" in res.output  # 默认护栏跳过

    res2 = runner.invoke(app, ["remove", "--redundant", "--allow-config-loss", "--yes"])
    assert res2.exit_code == 0, res2.output
    assert "将跳过" not in res2.output  # 实删场景不得再标跳过
    assert "将删除（含配置）" in res2.output
    assert registry.get_instance("curated") is None


# ---- IMP-014：容器实例路径别名 --------------------------------------------


def test_container_path_alias(workspace, registry, config, monkeypatch) -> None:
    """IMP-014：容器实例可设路径别名；_apply_gateway_alias 对容器跳过 is_enabled 守卫。"""
    from local_webpage_access import path_alias
    from local_webpage_access.path_alias import set_instance_path_alias

    _seed_container(workspace, registry, "api", deployed=True)  # hostPort=21000
    calls = {"gen": 0, "reload": 0}

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def is_enabled(self, iid):
            return False  # 容器无 static site conf；验证容器路径不依赖此守卫

        def generate_alias_config(self, iid, alias, hp, *, runtime=None):
            calls["gen"] += 1
            p = self.ws.app_alias_config(iid)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"reverse_proxy 127.0.0.1:{hp}\n", encoding="utf-8")

        def reload_all(self):
            calls["reload"] += 1

        def remove_alias_config(self, iid):
            p = self.ws.app_alias_config(iid)
            if p.is_file():
                p.unlink()

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)
    monkeypatch.setattr(path_alias, "verify_alias_live", lambda *a, **k: None)

    result = set_instance_path_alias(workspace, config, registry, "api", "api-alias")
    assert result.alias == "api-alias"
    assert result.gateway_reloaded is True  # 容器别名触发了 reload
    assert calls["gen"] == 1
    assert calls["reload"] == 1

    reloaded = InstanceManifest.load(workspace.app_manifest_path("api"))
    assert reloaded.container.routeMode == "name"
    assert reloaded.container.routeHost == "api-alias"
    # registry 容器表也记录了别名（IMP-014）
    crow = registry.get_container("api")
    assert crow["route_host"] == "api-alias"
    assert crow["route_mode"] == "name"


# ---- IMP-021：端口漂移同步别名片段 ----------------------------------------


def test_sync_alias_port_rewrites_when_drifted(workspace, registry, config, monkeypatch) -> None:
    """IMP-021：别名片段端口与当前 hostPort 不一致 → 重写 + reload。"""
    from local_webpage_access import static_gateway as sg
    from local_webpage_access.lifecycle import _sync_alias_port

    manifest = _seed_container(workspace, registry, "api", deployed=True)
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "api-alias"
    manifest.container.hostPort = 21001  # 模拟漂移后的新端口
    manifest.save(workspace.app_manifest_path("api"))

    # 旧别名片段仍指向 21000
    alias_conf = workspace.app_alias_config("api")
    alias_conf.parent.mkdir(parents=True, exist_ok=True)
    alias_conf.write_text("reverse_proxy 127.0.0.1:21000\n", encoding="utf-8")

    calls = {"reload": 0, "gen": 0}

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def generate_alias_config(self, iid, alias, hp, *, runtime=None):
            calls["gen"] += 1
            p = self.ws.app_alias_config(iid)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"reverse_proxy 127.0.0.1:{hp}\n", encoding="utf-8")

        def reload_all(self):
            calls["reload"] += 1

    monkeypatch.setattr(sg, "StaticGateway", _FakeGW)

    assert _sync_alias_port(workspace, config, "api", manifest) is True
    new_conf = workspace.app_alias_config("api").read_text(encoding="utf-8")
    assert "127.0.0.1:21001" in new_conf
    assert "127.0.0.1:21000" not in new_conf
    assert calls["gen"] == 1
    assert calls["reload"] == 1


def test_sync_alias_port_noop_when_unchanged(workspace, registry, config, monkeypatch) -> None:
    """IMP-021：别名片段端口与 hostPort 一致 → 不重写、不 reload。"""
    from local_webpage_access import static_gateway as sg
    from local_webpage_access.lifecycle import _sync_alias_port

    manifest = _seed_container(workspace, registry, "api", deployed=True)
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "api-alias"
    manifest.save(workspace.app_manifest_path("api"))

    host_port = manifest.container.hostPort  # 21000
    alias_conf = workspace.app_alias_config("api")
    alias_conf.parent.mkdir(parents=True, exist_ok=True)
    alias_conf.write_text(f"reverse_proxy 127.0.0.1:{host_port}\n", encoding="utf-8")

    class _FakeGW:
        def __init__(self, ws, cfg):
            pass

        def detect_backend(self):
            return "caddy"

        def generate_alias_config(self, *a, **kw):
            raise AssertionError("端口未漂移不应重写别名片段")

        def reload_all(self):
            raise AssertionError("端口未漂移不应 reload")

    monkeypatch.setattr(sg, "StaticGateway", _FakeGW)
    assert _sync_alias_port(workspace, config, "api", manifest) is False


def test_rebuild_syncs_drifted_alias_port(
    workspace, registry, config, fake_runtime, monkeypatch
) -> None:
    """IMP-021：rebuild（host_container 重新分配端口）后别名片段跟随漂移。"""
    from local_webpage_access import hosting
    from local_webpage_access import static_gateway as sg

    manifest = _seed_container(workspace, registry, "api", deployed=True)
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "api-alias"
    manifest.save(workspace.app_manifest_path("api"))
    # 旧别名片段指向 21000（漂移前）
    alias_conf = workspace.app_alias_config("api")
    alias_conf.parent.mkdir(parents=True, exist_ok=True)
    alias_conf.write_text("reverse_proxy 127.0.0.1:21000\n", encoding="utf-8")

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def generate_alias_config(self, iid, alias, hp, *, runtime=None):
            p = self.ws.app_alias_config(iid)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"reverse_proxy 127.0.0.1:{hp}\n", encoding="utf-8")

        def reload_all(self):
            pass

    monkeypatch.setattr(sg, "StaticGateway", _FakeGW)
    # 模拟端口漂移：rebuild 时 host_container 分配到新端口 21001
    monkeypatch.setattr(hosting, "_ensure_container_port", lambda *a, **kw: (21001, True))

    rebuild_instance(workspace, config, registry, "api")

    new_conf = workspace.app_alias_config("api").read_text(encoding="utf-8")
    assert "127.0.0.1:21001" in new_conf
    assert "127.0.0.1:21000" not in new_conf


# ---- BUG-084：容器别名在 start/restart 后保留 + 首启生成片段 ---------------


def _caddy_gateway_fake(monkeypatch, record):
    """注册一个记录 generate/reload 的 Caddy StaticGateway 替身。"""
    from local_webpage_access import static_gateway as sg

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def generate_alias_config(self, iid, alias, hp, *, runtime=None):
            record["gen"].append((alias, hp))
            p = self.ws.app_alias_config(iid)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"reverse_proxy 127.0.0.1:{hp}\n", encoding="utf-8")

        def reload_all(self):
            record["reload"] += 1

    monkeypatch.setattr(sg, "StaticGateway", _FakeGW)


def test_start_container_preserves_alias_in_network(
    workspace, registry, config, fake_runtime, monkeypatch
) -> None:
    """BUG-084：已部署容器 restart（轻量 start）后 network 仍保留别名，状态/API 可见。"""
    config = config.model_copy(update={"lanIpStrategy": "manual", "manualLanIp": "192.168.1.50"})
    record = {"gen": [], "reload": 0}
    _caddy_gateway_fake(monkeypatch, record)

    manifest = _seed_container(workspace, registry, "api", deployed=True)
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "api-alias"
    manifest.save(workspace.app_manifest_path("api"))
    registry.upsert_container("api", manifest.container.model_dump())

    fake_runtime._running = True
    result = restart_instance(workspace, config, registry, "api")
    # BUG-084：network 保留别名（不再被 build_network_entry 覆盖为 port）
    assert result.network.routeMode == "name"
    assert result.network.routeHost == "api-alias"
    assert result.network.routeUrl is not None
    # 状态层 _resolve_route 经 network 也能读到别名
    from local_webpage_access.status import _resolve_route

    alias, _url = _resolve_route(workspace, "api")
    assert alias == "api-alias"


def test_start_generates_alias_fragment_when_set_before_deploy(
    workspace, registry, config, fake_runtime, monkeypatch
) -> None:
    """BUG-084：别名在首次启动前设置（无 hostPort）→ start 时生成别名片段。"""
    record = {"gen": [], "reload": 0}
    _caddy_gateway_fake(monkeypatch, record)

    manifest = _seed_container(workspace, registry, "api", deployed=False)  # 无 hostPort
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "api-alias"
    manifest.save(workspace.app_manifest_path("api"))
    registry.upsert_container("api", manifest.container.model_dump())

    result = start_instance(workspace, config, registry, "api")  # 首次部署
    # network 保留别名
    assert result.network.routeMode == "name"
    assert result.network.routeHost == "api-alias"
    # 别名片段已生成（start_instance 收尾 _sync_alias_port 触发）
    assert record["gen"], "首次启动应生成别名片段"
    assert workspace.app_alias_config("api").is_file()


# ---- IMP-022：builtin 后端设别名被拦截 ------------------------------------


def test_alias_set_blocks_builtin(workspace, registry, config, monkeypatch) -> None:
    """IMP-022：builtin 后端设置别名应明确报错，不再无声写元数据。"""
    from local_webpage_access import path_alias
    from local_webpage_access.errors import RecognitionError
    from local_webpage_access.path_alias import set_instance_path_alias

    _seed_container(workspace, registry, "api", deployed=True)

    class _FakeGW:
        def __init__(self, ws, cfg):
            pass

        def detect_backend(self):
            return "builtin"

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)

    with pytest.raises(RecognitionError):
        set_instance_path_alias(workspace, config, registry, "api", "api-alias")
    # 别名未写入 manifest（未无声落盘）
    reloaded = InstanceManifest.load(workspace.app_manifest_path("api"))
    assert reloaded.container.routeHost is None
    assert reloaded.container.routeMode == "port"


def test_alias_clear_allows_builtin(workspace, registry, config, monkeypatch) -> None:
    """IMP-022：清除别名（alias=None）在 builtin 下仍允许（清除恒安全）。"""
    from local_webpage_access import path_alias
    from local_webpage_access.path_alias import set_instance_path_alias

    manifest = _seed_container(workspace, registry, "api", deployed=True)
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "api-alias"
    manifest.save(workspace.app_manifest_path("api"))
    registry.upsert_container("api", manifest.container.model_dump())

    class _FakeGW:
        def __init__(self, ws, cfg):
            pass

        def detect_backend(self):
            return "builtin"

        def remove_alias_config(self, iid):
            pass

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)

    result = set_instance_path_alias(workspace, config, registry, "api", None)
    assert result.alias is None
    reloaded = InstanceManifest.load(workspace.app_manifest_path("api"))
    assert reloaded.container.routeHost is None
    assert reloaded.container.routeMode == "port"


# ---- BUG-167：路径别名并发唯一性 --------------------------------------------


def test_concurrent_path_alias_rejects_duplicate(workspace, registry, config, monkeypatch) -> None:
    """BUG-167：双线程同时设同一别名时，仅一方成功，另一方报冲突。"""
    from local_webpage_access import path_alias
    from local_webpage_access.errors import PathError
    from local_webpage_access.path_alias import set_instance_path_alias

    _seed_static(workspace, registry, "one")
    _seed_static(workspace, registry, "two")

    class _FakeGW:
        def __init__(self, ws, cfg):
            self.ws = ws

        def detect_backend(self):
            return "caddy"

        def is_enabled(self, iid):
            return True

        def generate_alias_config(self, iid, alias, hp, *, runtime=None):
            p = self.ws.app_alias_config(iid)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"reverse_proxy 127.0.0.1:{hp}\n", encoding="utf-8")

        def reload_all(self):
            pass

        def remove_alias_config(self, iid):
            p = self.ws.app_alias_config(iid)
            if p.is_file():
                p.unlink()

    monkeypatch.setattr(path_alias, "StaticGateway", _FakeGW)
    monkeypatch.setattr(path_alias, "verify_alias_live", lambda *a, **k: None)

    # 拉长网关写入窗口，放大「先查后写」竞态（修复前双双成功）。
    real_apply = path_alias._apply_gateway_alias

    def slow_apply(*args, **kwargs):
        import time as _t

        _t.sleep(0.05)
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(path_alias, "_apply_gateway_alias", slow_apply)

    successes: list[str] = []
    errors: list[str] = []
    barrier = threading.Barrier(2)

    def worker(iid: str) -> None:
        barrier.wait()
        try:
            set_instance_path_alias(workspace, config, registry, iid, "same-alias")
            successes.append(iid)
        except PathError:
            errors.append(iid)

    t1 = threading.Thread(target=worker, args=("one",))
    t2 = threading.Thread(target=worker, args=("two",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(successes) == 1, successes
    assert len(errors) == 1, errors
    hosts = registry.list_route_hosts()
    assert hosts.get("same-alias") == successes[0]
    assert list(hosts.values()).count(successes[0]) == 1


def test_remove_purge_rmtree_failure_is_visible(
    workspace, registry, config, fake_runtime, monkeypatch
) -> None:
    """BUG-279：purge 磁盘删除失败不得记 purge_tree/done=ok 并静默成功。"""
    from local_webpage_access.errors import LifecycleError

    _seed_container(workspace, registry, "api", deployed=False)
    app_dir = workspace.app_dir("api")
    assert app_dir.is_dir()

    def fake_rmtree(path, *args, **kwargs):  # noqa: ANN001, ARG001
        # 模拟删除失败：目录仍在
        return None

    monkeypatch.setattr("local_webpage_access.lifecycle.shutil.rmtree", fake_rmtree)

    with pytest.raises(LifecycleError, match="磁盘删除失败|未能删除"):
        remove_instance(workspace, config, registry, "api", purge=True, force=True)

    assert app_dir.exists(), "失败时应保留 apps/<id> 供重试"
    stages = [e for e in registry.list_events(None) if e["event_type"] == "remove_stage"]
    assert any(
        "stage=purge_tree" in e["message"] and "result=fail" in e["message"] for e in stages
    ), stages
    assert not any("stage=done" in e["message"] and "result=ok" in e["message"] for e in stages), (
        "失败路径不得记 done=ok"
    )


def test_path_alias_lock_does_not_steal_live_holder_by_age(workspace, monkeypatch) -> None:
    """BUG-327：持锁进程仍存活时，不得仅因锁文件年龄而抢走 path-alias.lock。"""
    import os
    import time

    from local_webpage_access.errors import LifecycleError
    from local_webpage_access.file_lock import ensure_lockable, try_acquire_exclusive
    from local_webpage_access.path_alias import _alias_lock_path, path_alias_lock

    workspace.ensure_workspace_dirs()
    lock = _alias_lock_path(workspace)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
    ensure_lockable(fd)
    try_acquire_exclusive(fd)
    # 伪装成「很久没心跳」的活锁
    os.write(fd, f"{os.getpid()}\n{time.time() - 3600:.3f}\n".encode())
    os.fsync(fd)
    monkeypatch.setattr("time.sleep", lambda *_: None)
    try:
        with pytest.raises(LifecycleError, match="路径别名锁"):
            with path_alias_lock(workspace, timeout=0.0):
                pass
    finally:
        os.close(fd)


def test_snapshot_read_failure_preserves_preexisting_file(workspace, registry, monkeypatch) -> None:
    from local_webpage_access.lifecycle import _restore_from_snapshot, _snapshot_attempt
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        Kind,
        ResourceProfile,
        Runtime,
        ServingMode,
        Status,
    )

    iid = "demo"
    workspace.ensure_app_dirs(iid)
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
    )
    env_path = workspace.app_env_path(iid)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("SECRET=old", encoding="utf-8")
    original_read = Path.read_text

    def fail_env_read(self, *args, **kwargs):
        if self == env_path:
            raise PermissionError("read denied")
        return original_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_env_read)
    snapshot = _snapshot_attempt(workspace, registry, iid, manifest)
    monkeypatch.undo()
    _restored, residuals = _restore_from_snapshot(workspace, registry, iid, manifest, snapshot)
    assert env_path.read_text(encoding="utf-8") == "SECRET=old"
    assert any("快照读取失败" in item for item in residuals)


# ---- merged from test_s2_04_convergence.py ----

# 审计只允许家目录下的宿主挂载（其余绝对路径按敏感目录 critical 拒绝）
EXTRA_SRC = str(Path.home() / "lwa-s24-share")


def _baseline(workspace, registry, config, iid: str = "api") -> InstanceManifest:
    """已部署实例：先渲染一次，把渲染结果登记为指纹基线（即上次成功部署的状态）。"""
    manifest = _seed_container(workspace, registry, iid, deployed=True)
    # 真实部署成功后 manifest 的生成物路径为绝对路径（_refresh_manifest_workspace_paths）
    manifest.container.composePath = str(workspace.app_compose_path(iid))
    manifest.container.dockerfilePath = str(workspace.app_dockerfile_path(iid))
    generated_convergence.converge_generated_artifacts(workspace, config, manifest)
    manifest.deploymentFingerprints = lifecycle._compute_deployment_fingerprints(
        workspace, manifest
    )
    manifest.save(workspace.app_manifest_path(iid))
    return manifest


def _events(registry, iid: str) -> list[str]:
    return [e["message"] for e in registry.list_events(iid)]


def test_manual_compose_edit_is_overwritten_and_recorded(
    workspace, registry, config, fake_runtime  # noqa: F811
) -> None:
    _baseline(workspace, registry, config)
    compose = workspace.app_compose_path("api")
    compose.write_text(
        "services:\n  app:\n    privileged: true\n", encoding="utf-8"
    )  # 绕过审计的手改（N4）

    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))
    action, changed = lifecycle._deployed_action(workspace, config, registry, "api", manifest)

    # 覆盖后盘上内容回到与上次部署一致的基线，无需 recreate
    assert "privileged" not in compose.read_text(encoding="utf-8")
    assert action == "none"
    assert any("手工修改" in msg for msg in _events(registry, "api"))


def test_unchanged_instance_has_no_action_and_no_warning(
    workspace, registry, config, fake_runtime  # noqa: F811
) -> None:
    _baseline(workspace, registry, config)
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))

    action, _ = lifecycle._deployed_action(workspace, config, registry, "api", manifest)

    assert action == "none"
    assert not any("手工修改" in msg for msg in _events(registry, "api"))


def test_extra_volume_change_recreates_with_new_mount(
    workspace, registry, config, fake_runtime  # noqa: F811
) -> None:
    _baseline(workspace, registry, config)
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))
    manifest.container.extraVolumes = [f"{EXTRA_SRC}:/data/share:ro"]
    manifest.save(workspace.app_manifest_path("api"))
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))

    action, changed = lifecycle._deployed_action(workspace, config, registry, "api", manifest)

    assert action == "runtime_recreate"
    assert "runtimeConfigHash" in changed
    assert f"{EXTRA_SRC}:/data/share:ro" in workspace.app_compose_path("api").read_text(
        encoding="utf-8"
    )


def test_build_hook_change_forces_full_rebuild(workspace, registry, config, fake_runtime) -> None:  # noqa: F811
    _baseline(workspace, registry, config)
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))
    manifest.buildHooks = ["echo s24-hook"]
    manifest.save(workspace.app_manifest_path("api"))
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))

    action, changed = lifecycle._deployed_action(workspace, config, registry, "api", manifest)

    assert action == "full_rebuild"
    assert "buildConfigHash" in changed


def test_full_rebuild_decision_restores_pre_operation_files(
    workspace, registry, config, fake_runtime  # noqa: F811
) -> None:
    """full_rebuild 时盘上回到旧状态，由 host_container 重新渲染并快照旧状态（补偿可精确回滚）。"""
    _baseline(workspace, registry, config)
    old_dockerfile = workspace.app_dockerfile_path("api").read_text(encoding="utf-8")
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))
    manifest.buildHooks = ["echo s24-hook"]
    manifest.save(workspace.app_manifest_path("api"))
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))

    action, _ = lifecycle._deployed_action(workspace, config, registry, "api", manifest)

    assert action == "full_rebuild"
    assert workspace.app_dockerfile_path("api").read_text(encoding="utf-8") == old_dockerfile


def test_restart_uses_recreate_decision_without_compose_stop(
    workspace, registry, config, fake_runtime, monkeypatch  # noqa: F811
) -> None:
    """restart 与 start 同一决策：runtime_recreate 时不先 compose stop，交给 recreate。"""
    _baseline(workspace, registry, config)
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))
    manifest.container.extraVolumes = [f"{EXTRA_SRC}:/data/share:ro"]
    manifest.save(workspace.app_manifest_path("api"))

    recreate = MagicMock(return_value=manifest)
    stop = MagicMock()
    monkeypatch.setattr(hosting, "recreate_container_runtime", recreate)
    monkeypatch.setattr(hosting, "stop_or_abort", stop)
    monkeypatch.setattr(lifecycle, "_sync_alias_port", lambda *a, **k: None)
    monkeypatch.setattr(
        "local_webpage_access.path_alias.maybe_verify_alias_after_start", lambda *a, **k: False
    )

    lifecycle.restart_instance(workspace, config, registry, "api")

    recreate.assert_called_once()
    stop.assert_not_called()


@pytest.mark.parametrize("dummy", [None])
def test_converge_without_host_port_reports_not_rendered(
    workspace, registry, config, dummy
) -> None:
    manifest = _seed_container(workspace, registry, "api", deployed=False)
    result = generated_convergence.converge_generated_artifacts(workspace, config, manifest)
    assert result.rendered is False


# ---- merged from test_bug990_start_build_cancel.py ----

@pytest.fixture()
def workspace__bug990_start_build_cancel(workspace_root: Path) -> Workspace:
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    return ws


@pytest.fixture()
def registry__bug990_start_build_cancel(workspace_root: Path) -> Registry:
    workspace_root.joinpath("registry").mkdir(parents=True, exist_ok=True)
    reg = Registry(workspace_root / "registry" / "local-web.db")
    reg.open()
    yield reg
    reg.close()


@pytest.fixture()
def config__bug990_start_build_cancel(workspace_root: Path):
    from local_webpage_access.config import Config, PortPool

    return Config(portPool=PortPool(start=21000, end=21050))


@pytest.fixture(autouse=True)
def _isolate_global_queue():
    """每个用例独立的进程内队列单例（与 test_build_queue.py 同口径）。"""
    _reset_global_queue()
    yield
    _reset_global_queue()


def _capture(errors: list, fn, *args, **kwargs) -> None:
    try:
        fn(*args, **kwargs)
    except BaseException as exc:  # noqa: BLE001 — 收集线程异常供主线程断言
        errors.append(exc)


def _wait_child_pid(pid_file: Path) -> int:
    deadline = time.time() + 5
    while time.time() < deadline and not pid_file.exists():
        time.sleep(0.05)
    assert pid_file.exists(), "构建子进程未启动"
    return int(pid_file.read_text().strip())


def _assert_pid_dead(pid: int) -> None:
    time.sleep(0.3)
    with pytest.raises((ProcessLookupError, PermissionError)):
        os.kill(pid, 0)


def _slow_build_host(workspace_root: Path, started: threading.Event):
    """模拟耗时 docker 构建：spawn 可被杀死的子进程树（与 run_command 同构）。"""
    from local_webpage_access.hosting import run_command
    from local_webpage_access.models import InstanceManifest

    child_pid_file = workspace_root / "bug990-child.pid"
    log_path = workspace_root / "logs" / "bug990-build.log"

    def _host(ws, cfg, reg, iid):
        started.set()
        run_command(
            f"sleep 60 & echo $! > {child_pid_file}; wait",
            cwd=workspace_root,
            log_path=log_path,
            timeout=120,
        )
        return InstanceManifest.load(ws.app_manifest_path(iid))

    return _host, child_pid_file


def _spy_rollback(monkeypatch) -> list:
    calls: list = []
    real_rollback = lifecycle._rollback_attempt

    def _spy(*args, **kwargs):
        calls.append(args)
        return real_rollback(*args, **kwargs)

    monkeypatch.setattr(lifecycle, "_rollback_attempt", _spy)
    return calls


@pytest.mark.skipif(sys.platform == "win32", reason="进程树取消用例以 POSIX shell 为准")
def test_first_start_build_is_cancellable(
    workspace__bug990_start_build_cancel, registry__bug990_start_build_cancel, config__bug990_start_build_cancel, monkeypatch, fake_runtime, workspace_root  # noqa: F811
) -> None:
    """首次 start 构建进行中：cancel-build 返回 cancelled（非 noop）、进程树退出、
    build_tasks 收敛 cancelled、取消不触发 Gate-C 回滚，且不影响其他实例。"""
    _seed_container(workspace__bug990_start_build_cancel, registry__bug990_start_build_cancel, "api")  # 首次部署（未 deployed）
    _seed_container(workspace__bug990_start_build_cancel, registry__bug990_start_build_cancel, "api2")  # 无关实例：不得被误伤

    started = threading.Event()
    fake_host, child_pid_file = _slow_build_host(workspace_root, started)
    monkeypatch.setattr("local_webpage_access.hosting.host_instance", fake_host)
    rollback_calls = _spy_rollback(monkeypatch)

    errors: list = []
    t = threading.Thread(
        target=_capture,
        args=(errors, lifecycle.start_instance, workspace__bug990_start_build_cancel, config__bug990_start_build_cancel, registry__bug990_start_build_cancel, "api"),
    )
    t.start()
    assert started.wait(5.0), "start 未进入构建"
    child_pid = _wait_child_pid(child_pid_file)

    result = lifecycle.cancel_build(workspace__bug990_start_build_cancel, config__bug990_start_build_cancel, registry__bug990_start_build_cancel, "api")
    assert result.outcome == "cancelled", result

    t.join(timeout=20)
    assert not t.is_alive(), "取消后 start 线程未退出"
    assert len(errors) == 1
    assert isinstance(errors[0], LifecycleError), errors
    assert "已取消" in str(errors[0])

    _assert_pid_dead(child_pid)
    assert not rollback_calls, "取消不得触发 Gate-C 回滚/降级链"

    queue = get_build_queue(config__bug990_start_build_cancel, registry__bug990_start_build_cancel)
    with queue._guard:  # noqa: SLF001
        assert queue._tasks["api"].status == "cancelled"  # noqa: SLF001
        assert "api2" not in queue._tasks  # noqa: SLF001
    assert queue.global_in_flight() == 0

    noop = lifecycle.cancel_build(workspace__bug990_start_build_cancel, config__bug990_start_build_cancel, registry__bug990_start_build_cancel, "api2")
    assert noop.outcome == "noop"


@pytest.mark.skipif(sys.platform == "win32", reason="进程树取消用例以 POSIX shell 为准")
def test_cancel_during_fallback_attempt_propagates_without_rollback(
    workspace__bug990_start_build_cancel, registry__bug990_start_build_cancel, config__bug990_start_build_cancel, monkeypatch, fake_runtime, workspace_root  # noqa: F811
) -> None:
    """fallback 候选构建进行中取消：LifecycleError 必须穿透 fallback 循环的
    宽捕获直接上抛——不得视为候选失败而回滚或继续降级。"""
    manifest = _seed_container(workspace__bug990_start_build_cancel, registry__bug990_start_build_cancel, "api")
    manifest.deploymentCandidates = [
        {
            "kind": "node",
            "runtime": "docker-compose",
            "servingMode": "container",
            "confidenceTier": "fallback",
            "form": "backend-container",
            "entry": {"install": "npm ci", "start": "node server.js"},
        }
    ]

    started_fallback = threading.Event()
    calls = {"n": 0}
    from local_webpage_access.hosting import run_command

    child_pid_file = workspace_root / "bug990-fb-child.pid"
    log_path = workspace_root / "logs" / "bug990-fb-build.log"

    def _host(ws, cfg, reg, iid):
        calls["n"] += 1
        if calls["n"] == 1:
            raise HostingError("top1 build failed")
        started_fallback.set()
        run_command(
            f"sleep 60 & echo $! > {child_pid_file}; wait",
            cwd=workspace_root,
            log_path=log_path,
            timeout=120,
        )
        return manifest

    rollback_calls = _spy_rollback(monkeypatch)

    errors: list = []
    t = threading.Thread(
        target=_capture,
        args=(
            errors,
            lifecycle._try_host_with_fallback,
            workspace__bug990_start_build_cancel,
            config__bug990_start_build_cancel,
            registry__bug990_start_build_cancel,
            "api",
            manifest,
            _host,
        ),
        kwargs={"fallback_policy": "auto-equivalent"},
    )
    t.start()
    assert started_fallback.wait(5.0), "未进入 fallback 候选构建"
    child_pid = _wait_child_pid(child_pid_file)

    result = lifecycle.cancel_build(workspace__bug990_start_build_cancel, config__bug990_start_build_cancel, registry__bug990_start_build_cancel, "api")
    assert result.outcome == "cancelled", result

    t.join(timeout=20)
    assert not t.is_alive(), "取消后降级链未退出"
    assert len(errors) == 1
    assert isinstance(errors[0], LifecycleError), errors
    assert "已取消" in str(errors[0])

    _assert_pid_dead(child_pid)
    # 仅 top-1 失败触发的 1 次回滚；被取消的 fallback attempt 不得再回滚
    assert len(rollback_calls) == 1

    queue = get_build_queue(config__bug990_start_build_cancel, registry__bug990_start_build_cancel)
    with queue._guard:  # noqa: SLF001
        assert queue._tasks["api"].status == "cancelled"  # noqa: SLF001
    assert queue.global_in_flight() == 0


# ---- merged from test_bug977_runtime_fingerprint_migration.py ----

def _legacy_baseline(workspace, registry, config, *, canonical=False):
    manifest = _baseline(workspace, registry, config)
    fps = dict(manifest.deploymentFingerprints)
    fps.pop("runtimeConfigHashVersion", None)
    if canonical:
        # BUG-977 与 BUG-992 之间短期存在的「未标版本的 v2 规范化指纹」：
        # 不传 env_local_path 即为 v2 口径（compose 规范化 + .env）。
        fps["runtimeConfigHash"] = lifecycle._compute_runtime_config_fingerprint(
            workspace.app_compose_path("api"), workspace.app_env_path("api")
        )
    else:
        # 独立复现 BUG-976 之前的字节算法，不调用待修复的生产实现。
        old = hashlib.sha256()
        for label, path in [
            ("compose", workspace.app_compose_path("api")),
            ("env", workspace.app_env_path("api")),
        ]:
            old.update(label.encode())
            old.update(b"\0")
            old.update(path.read_bytes())
        fps["runtimeConfigHash"] = old.hexdigest()
    fps["customMetadata"] = "preserve-me"
    manifest.deploymentFingerprints = fps
    manifest.save(workspace.app_manifest_path("api"))
    return manifest


@pytest.mark.parametrize("canonical", [False, True], ids=["old-raw", "untagged-normalized"])
@pytest.mark.parametrize("proxy", [None, "http://127.0.0.1:10808", "http://10.1.2.3:8080"])
def test_verified_legacy_baseline_converges_via_lightweight_recreate(
    workspace, registry, config, canonical, proxy
):
    manifest = _legacy_baseline(workspace, registry, config, canonical=canonical)
    old = dict(manifest.deploymentFingerprints)
    if proxy:
        write_build_proxy(workspace.config_path, BuildProxy(enabled=True, url=proxy))

    # BUG-992：旧基线未记录 .env.local，不能静默迁移（会把升级前对 .env.local
    # 的修改/删除吞进基线）。首次决策为一次轻量 runtime_recreate——不重建镜像；
    # 决策本身不推进基线，v3 基线由 recreate 部署成功后登记。
    assert lifecycle._deployed_action(workspace, config, registry, "api", manifest) == (
        "runtime_recreate",
        ["runtimeConfigHash"],
    )
    assert InstanceManifest.load(workspace.app_manifest_path("api")).deploymentFingerprints == old


@pytest.mark.parametrize("operation", ["start_instance", "restart_instance", "recover_instance"])
def test_legacy_upgrade_converges_once_then_lightweight(
    workspace, registry, config, fake_runtime, operation  # noqa: F811
):
    _legacy_baseline(workspace, registry, config)
    # BUG-998：真正执行替换需要可恢复环境；纯指纹决策仍不推进基线。
    rebuild_txn.save_last_good_env(workspace, "api")
    write_build_proxy(workspace.config_path, BuildProxy(enabled=True, url="http://10.1.2.3:8080"))

    # 首次：一次轻量 force-recreate 收敛容器环境（up），不重建镜像（无 build）。
    getattr(lifecycle, operation)(workspace, config, registry, "api")
    assert "up" in fake_runtime.calls
    assert "build" not in fake_runtime.calls
    fps = InstanceManifest.load(workspace.app_manifest_path("api")).deploymentFingerprints
    assert fps["runtimeConfigHashVersion"] == lifecycle._RUNTIME_CONFIG_HASH_VERSION

    # 第二次：基线已是 v3 且无变化 → 轻量路径，不再 recreate / build。
    fake_runtime.calls.clear()
    getattr(lifecycle, operation)(workspace, config, registry, "api")
    assert "up" not in fake_runtime.calls
    assert "build" not in fake_runtime.calls


@pytest.mark.parametrize("change", ["port", "volume", "memory"])
def test_legacy_migration_preserves_real_runtime_change(workspace, registry, config, change):
    manifest = _legacy_baseline(workspace, registry, config)
    old = dict(manifest.deploymentFingerprints)
    if change == "port":
        manifest.container.hostPort += 1
    elif change == "volume":
        manifest.container.extraVolumes = [f"{Path.home()}/lwa-bug977-share:/data/share:ro"]
    else:
        manifest.container.resourceLimits.memory = "768m"
    manifest.save(workspace.app_manifest_path("api"))

    assert lifecycle._deployed_action(workspace, config, registry, "api", manifest) == (
        "runtime_recreate", ["runtimeConfigHash"]
    )
    assert InstanceManifest.load(workspace.app_manifest_path("api")).deploymentFingerprints == old


@pytest.mark.parametrize("untrusted", ["hash", "unknown-version", "edited-env", "invalid-hash-type"])
def test_unverified_legacy_baseline_recreates_without_advancing(
    workspace, registry, config, untrusted
):
    manifest = _legacy_baseline(workspace, registry, config)
    if untrusted == "hash":
        manifest.deploymentFingerprints["runtimeConfigHash"] = "unknown-deployment"
    elif untrusted == "invalid-hash-type":
        manifest.deploymentFingerprints["runtimeConfigHash"] = {"invalid": "hash"}
    elif untrusted == "unknown-version":
        manifest.deploymentFingerprints["runtimeConfigHashVersion"] = 99
    else:
        env = workspace.app_env_path("api")
        env.write_text(env.read_text().replace("MEMORY_LIMIT=", "MEMORY_LIMIT=9"))
    manifest.save(workspace.app_manifest_path("api"))
    old = dict(manifest.deploymentFingerprints)

    assert lifecycle._deployed_action(workspace, config, registry, "api", manifest) == (
        "runtime_recreate", ["runtimeConfigHash"]
    )
    assert InstanceManifest.load(workspace.app_manifest_path("api")).deploymentFingerprints == old


def test_failed_render_does_not_advance_baseline(workspace, registry, config, monkeypatch):
    manifest = _legacy_baseline(workspace, registry, config)
    old = dict(manifest.deploymentFingerprints)

    def fail_render(*args):
        raise RuntimeError("render failed")

    monkeypatch.setattr(
        "local_webpage_access.generated_convergence.converge_generated_artifacts", fail_render
    )
    with pytest.raises(RuntimeError, match="render failed"):
        lifecycle._deployed_action(workspace, config, registry, "api", manifest)

    assert manifest.deploymentFingerprints == old
    assert InstanceManifest.load(workspace.app_manifest_path("api")).deploymentFingerprints == old


def test_legacy_migration_does_not_advance_baseline_before_rebuild(workspace, registry, config):
    manifest = _legacy_baseline(workspace, registry, config)
    old = dict(manifest.deploymentFingerprints)
    before = workspace.app_dockerfile_path("api").read_bytes()
    manifest.buildHooks = ["echo bug977-build-change"]
    manifest.save(workspace.app_manifest_path("api"))

    action, changed = lifecycle._deployed_action(workspace, config, registry, "api", manifest)

    assert action == "full_rebuild"
    assert "buildConfigHash" in changed
    assert workspace.app_dockerfile_path("api").read_bytes() == before
    assert InstanceManifest.load(workspace.app_manifest_path("api")).deploymentFingerprints == old


def test_legacy_migration_keeps_rollback_pin(workspace, registry, config):
    manifest = _legacy_baseline(workspace, registry, config)
    manifest.deploymentFingerprints["rollbackBuildId"] = 42
    manifest.save(workspace.app_manifest_path("api"))
    old = dict(manifest.deploymentFingerprints)
    write_build_proxy(workspace.config_path, BuildProxy(enabled=True, url="http://10.1.2.3:8080"))
    before = workspace.app_compose_path("api").read_bytes()

    assert lifecycle._deployed_action(workspace, config, registry, "api", manifest) == ("none", [])
    assert workspace.app_compose_path("api").read_bytes() == before
    assert InstanceManifest.load(workspace.app_manifest_path("api")).deploymentFingerprints == old


# ---- merged from test_bug992_env_local_convergence.py ----

def _env_local(workspace, iid: str = "api"):
    return workspace.app_env_local_path(iid)


def _advance_baseline(workspace):
    """模拟 recreate 部署成功：把当前生成物（含 .env.local）登记为指纹基线。"""
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))
    manifest.deploymentFingerprints = lifecycle._compute_deployment_fingerprints(
        workspace, manifest
    )
    manifest.save(workspace.app_manifest_path("api"))


def _action(workspace, config, registry):
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))
    return lifecycle._deployed_action(workspace, config, registry, "api", manifest)


def test_unchanged_without_env_local_stays_none(workspace, registry, config):
    _baseline(workspace, registry, config)
    assert _action(workspace, config, registry) == ("none", [])


def test_env_local_create_triggers_runtime_recreate(workspace, registry, config):
    _baseline(workspace, registry, config)
    _env_local(workspace).write_text("CMD_DOMAIN=example.test:8080\n", encoding="utf-8")

    assert _action(workspace, config, registry) == ("runtime_recreate", ["runtimeConfigHash"])


def test_env_local_modify_triggers_runtime_recreate(workspace, registry, config):
    _baseline(workspace, registry, config)
    _env_local(workspace).write_text("CMD_DOMAIN=old.test:8080\n", encoding="utf-8")
    _advance_baseline(workspace)
    assert _action(workspace, config, registry) == ("none", [])

    _env_local(workspace).write_text(
        "CMD_DOMAIN=new.test:8080\nCMD_URL_ADDPORT=false\n", encoding="utf-8"
    )

    assert _action(workspace, config, registry) == ("runtime_recreate", ["runtimeConfigHash"])


def test_env_local_delete_triggers_runtime_recreate(workspace, registry, config):
    _baseline(workspace, registry, config)
    _env_local(workspace).write_text("CMD_DOMAIN=example.test:8080\n", encoding="utf-8")
    _advance_baseline(workspace)
    assert _action(workspace, config, registry) == ("none", [])

    _env_local(workspace).unlink()

    assert _action(workspace, config, registry) == ("runtime_recreate", ["runtimeConfigHash"])


def test_env_local_comment_only_change_still_recreates(workspace, registry, config):
    """与 .env 同口径按字节比较：仅注释/空白差异也触发 recreate（可预测、不猜测语义）。"""
    _baseline(workspace, registry, config)
    path = _env_local(workspace)
    path.write_text("# v1\nCMD_DOMAIN=example.test:8080\n", encoding="utf-8")
    _advance_baseline(workspace)

    path.write_text("# v2\nCMD_DOMAIN=example.test:8080\n", encoding="utf-8")

    assert _action(workspace, config, registry) == ("runtime_recreate", ["runtimeConfigHash"])


@pytest.mark.parametrize("operation", ["start_instance", "restart_instance", "recover_instance"])
def test_env_local_edit_recreates_without_image_rebuild(
    workspace, registry, config, fake_runtime, operation  # noqa: F811
):
    """端到端：修改 .env.local 后 start/restart/recover 走 up --force-recreate 注入
    新环境，不重建镜像；recreate 成功后基线推进到 v3，再次执行回到轻量路径。"""
    _baseline(workspace, registry, config)
    # BUG-998：成功部署还需记录可恢复的旧环境（此处为「无业务文件」）。
    rebuild_txn.save_last_good_env(workspace, "api")
    _env_local(workspace).write_text("CMD_DOMAIN=example.test:8080\n", encoding="utf-8")

    getattr(lifecycle, operation)(workspace, config, registry, "api")

    assert "up" in fake_runtime.calls
    assert "build" not in fake_runtime.calls
    fps = InstanceManifest.load(workspace.app_manifest_path("api")).deploymentFingerprints
    assert fps["runtimeConfigHashVersion"] == lifecycle._RUNTIME_CONFIG_HASH_VERSION
    assert fps["runtimeConfigHash"] == lifecycle._compute_deployment_fingerprints(
        workspace, InstanceManifest.load(workspace.app_manifest_path("api"))
    )["runtimeConfigHash"]

    fake_runtime.calls.clear()
    getattr(lifecycle, operation)(workspace, config, registry, "api")
    assert "up" not in fake_runtime.calls
    assert "build" not in fake_runtime.calls


def test_v2_baseline_never_silently_absorbs_env_local(workspace, registry, config):
    """反吸收洞：v2 基线（未记录 .env.local）即使其余指纹全部吻合，也不得把
    盘上已存在的 .env.local 吞进基线——必须走一次 recreate 让容器环境收敛。"""
    manifest = _baseline(workspace, registry, config)
    _env_local(workspace).write_text("CMD_DOMAIN=example.test:8080\n", encoding="utf-8")
    fps = dict(manifest.deploymentFingerprints)
    # v2 口径：compose 规范化 + .env，不含 .env.local。
    fps["runtimeConfigHash"] = lifecycle._compute_runtime_config_fingerprint(
        workspace.app_compose_path("api"), workspace.app_env_path("api")
    )
    fps["runtimeConfigHashVersion"] = 2
    manifest.deploymentFingerprints = fps
    manifest.save(workspace.app_manifest_path("api"))

    assert _action(workspace, config, registry) == ("runtime_recreate", ["runtimeConfigHash"])
    # 决策本身不推进基线（v3 基线由 recreate 部署成功后登记）。
    assert (
        InstanceManifest.load(workspace.app_manifest_path("api")).deploymentFingerprints == fps
    )


# ---- merged from test_bug993_converge_baseline_sync.py ----

_PROXY_A = "http://10.1.2.3:8080"
_PROXY_B = "http://10.1.2.4:8080"


def _load(workspace) -> InstanceManifest:
    return InstanceManifest.load(workspace.app_manifest_path("api"))


def _set_proxy(workspace, url: str | None) -> None:
    if url is None:
        write_build_proxy(workspace.config_path, BuildProxy(enabled=False, url=""))
    else:
        write_build_proxy(workspace.config_path, BuildProxy(enabled=True, url=url))


def _assert_no_manual_event(registry) -> None:
    assert not any("手工修改" in msg for msg in _events(registry, "api"))


def test_repeated_build_proxy_changes_do_not_flag_manual_overwrite(workspace, registry, config):
    """改代理 → start（none，compose 重写）→ 再改代理 → start：不得误判手改。"""
    _baseline(workspace, registry, config)
    old_config_hash = _load(workspace).deploymentFingerprints["configHash"]

    # 第 1 次修改 buildProxy（代理 A）：决策 none，converge 重写 compose（H_0 → H_1）
    _set_proxy(workspace, _PROXY_A)
    manifest = _load(workspace)
    assert lifecycle._deployed_action(workspace, config, registry, "api", manifest) == (
        "none",
        [],
    )
    _proxy_a_hash = _load(workspace).deploymentFingerprints["configHash"]
    assert _proxy_a_hash != old_config_hash  # 基线已同步到含代理 A 的渲染值
    assert _PROXY_A in workspace.app_compose_path("api").read_text(encoding="utf-8")
    _assert_no_manual_event(registry)

    # 第 2 次修改 buildProxy（代理 B）：修复前此处 before=H_1、stored=H_0 → 误报手改
    _set_proxy(workspace, _PROXY_B)
    manifest = _load(workspace)
    assert lifecycle._deployed_action(workspace, config, registry, "api", manifest) == (
        "none",
        [],
    )
    _assert_no_manual_event(registry)
    reloaded = _load(workspace)
    assert _PROXY_B in workspace.app_compose_path("api").read_text(encoding="utf-8")
    assert reloaded.deploymentFingerprints["configHash"] != _proxy_a_hash
    assert (
        reloaded.deploymentFingerprints["configHash"]
        == (lifecycle._compute_deployment_fingerprints(workspace, reloaded)["configHash"])
    )

    # 第 3 次修改 buildProxy（关闭代理）：同样不得误判
    _set_proxy(workspace, None)
    manifest = _load(workspace)
    assert lifecycle._deployed_action(workspace, config, registry, "api", manifest) == (
        "none",
        [],
    )
    _assert_no_manual_event(registry)
    assert _load(workspace).deploymentFingerprints["configHash"] == old_config_hash

    # 回到与初始基线一致的内容后再来一次，仍是干净的 none
    manifest = _load(workspace)
    assert lifecycle._deployed_action(workspace, config, registry, "api", manifest) == (
        "none",
        [],
    )
    _assert_no_manual_event(registry)


def test_real_manual_edit_still_detected_after_baseline_sync(workspace, registry, config):
    """基线同步后真手改仍被覆盖并记录事件，且手改不推进基线。"""
    _baseline(workspace, registry, config)

    _set_proxy(workspace, _PROXY_A)
    manifest = _load(workspace)
    assert lifecycle._deployed_action(workspace, config, registry, "api", manifest) == (
        "none",
        [],
    )
    synced_hash = _load(workspace).deploymentFingerprints["configHash"]

    # 绕过审计的手改（N4）：与代理无关的 compose 内容篡改
    compose = workspace.app_compose_path("api")
    compose.write_text("services:\n  app:\n    privileged: true\n", encoding="utf-8")

    manifest = _load(workspace)
    action, _ = lifecycle._deployed_action(workspace, config, registry, "api", manifest)

    assert action == "none"  # 覆盖后盘上回到基线内容，无需 recreate
    assert "privileged" not in compose.read_text(encoding="utf-8")
    assert any("手工修改" in msg for msg in _events(registry, "api"))
    # 手改检测不推进基线：覆盖后盘上内容 == 基线渲染值，原基线仍然正确
    assert _load(workspace).deploymentFingerprints["configHash"] == synced_hash


# ---- merged from test_bug998_env_local_rollback.py ----

BAD = "REVIEW_STATE=bad\n"
GOOD = "REVIEW_STATE=good\n"
GOOD2 = "REVIEW_STATE=good2\n"


def _env_local__bug998_env_local_rollback(workspace, iid: str = "api") -> Path:
    return workspace.app_env_local_path(iid)


def _last_good_copy(workspace, iid: str = "api") -> Path:
    return workspace.app_docker(iid) / rebuild_txn.LAST_GOOD_DIRNAME / ".env.local"


def _seed_running(workspace, registry, config, env_text: str | None):
    """已部署实例 + 模拟一次成功部署登记的 last-good 业务环境。"""
    manifest = _baseline(workspace, registry, config)
    if env_text is not None:
        _env_local__bug998_env_local_rollback(workspace).write_text(env_text, encoding="utf-8")
    generated_convergence.converge_generated_artifacts(workspace, config, manifest)
    manifest.status = Status.RUNNING
    manifest.desiredState = DesiredState.RUNNING
    manifest.deploymentFingerprints = lifecycle._compute_deployment_fingerprints(
        workspace, manifest
    )
    manifest.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(manifest)
    rebuild_txn.save_last_good_env(workspace, "api")
    return manifest


def _decide(workspace, config, registry) -> None:
    """真实路径：start/restart 先经 _deployed_action 快照生成物并决策。"""
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))
    action, _ = lifecycle._deployed_action(workspace, config, registry, "api", manifest)
    assert action == "runtime_recreate"


class _EnvRuntime:
    """按 .env.local 内容决定 up 成败的 DockerRuntime 替身。"""

    attempts: list[str] = []
    destructive: list[str] = []

    def __init__(self, workspace=None, registry=None) -> None:
        self.workspace = workspace
        self.registry = registry

    @classmethod
    def ensure_available(cls) -> None:
        return None

    @classmethod
    def is_available(cls) -> bool:
        return True

    def is_running(self, iid) -> bool:
        return True

    def container_id(self, iid, **kw):
        return "cid-x"

    def image_id(self, iid):
        return "sha256:img"

    def stop(self, iid, **kw) -> None:
        type(self).destructive.append("stop")

    def down(self, iid, **kw) -> None:
        type(self).destructive.append("down")

    def up(self, iid, **kw) -> None:
        path = _env_local__bug998_env_local_rollback(self.workspace, iid)
        state = path.read_text(encoding="utf-8").strip() if path.is_file() else "<missing>"
        type(self).attempts.append(state)
        if state in (BAD.strip(), "<missing>"):
            raise DockerError("controlled bad environment")

    def build(self, iid, **kw) -> None:
        return None

    def status(self, iid):
        return None

    def remove_image(self, image) -> None:
        return None


@pytest.fixture()
def env_runtime(monkeypatch):
    _EnvRuntime.attempts = []
    _EnvRuntime.destructive = []
    monkeypatch.setattr("local_webpage_access.hosting.DockerRuntime", _EnvRuntime)
    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _EnvRuntime)
    monkeypatch.setattr(
        "local_webpage_access.hosting._can_recreate_container_without_rebuild",
        lambda *a, **kw: True,
    )
    monkeypatch.setattr(
        "local_webpage_access.hosting._rescue_container_data_before_rebuild",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.hosting._container_probe_context", lambda *a, **kw: {}
    )
    monkeypatch.setattr("local_webpage_access.hosting._http_ok", lambda port, **kw: True)
    monkeypatch.setattr(rebuild_txn, "tag_image", lambda *a: None)
    monkeypatch.setattr("local_webpage_access.versions.resolve_repo_image_id", lambda *a: None)
    return _EnvRuntime


def test_recreate_failure_restores_last_good_env(
    workspace, registry, config, env_runtime
) -> None:
    """改坏 .env.local 触发 recreate：新 up（坏环境）失败，补偿 up 前恢复
    last-good，旧版本用好的环境拉起，实例保持 RUNNING。"""
    _seed_running(workspace, registry, config, GOOD)
    _env_local__bug998_env_local_rollback(workspace).write_text(BAD, encoding="utf-8")
    _decide(workspace, config, registry)

    with pytest.raises(HostingError, match="已回滚到旧配置并恢复服务"):
        hosting.recreate_container_runtime(workspace, config, registry, "api")

    assert _EnvRuntime.attempts == [BAD.strip(), GOOD.strip()]
    assert _env_local__bug998_env_local_rollback(workspace).read_text(encoding="utf-8") == GOOD
    manifest = InstanceManifest.load(workspace.app_manifest_path("api"))
    assert manifest.status == Status.RUNNING


@pytest.mark.parametrize("change", ["modified", "deleted", "added"])
@pytest.mark.parametrize("baseline_version", [2, 3])
@pytest.mark.parametrize("operation", [
    "recreate", "start", "restart", "rebuild", "stop-first", "start-rebuild",
])
def test_without_last_good_record_preserves_old_service(
    workspace, registry, config, env_runtime, change, operation, baseline_version
) -> None:
    """升级前旧实例无恢复记录：拒绝替换，旧容器与 RUNNING 状态保持完整。"""
    manifest = _seed_running(workspace, registry, config, None if change == "added" else GOOD)
    if baseline_version == 2:
        manifest.deploymentFingerprints["runtimeConfigHashVersion"] = 2
        manifest.deploymentFingerprints["runtimeConfigHash"] = (
            lifecycle._compute_runtime_config_fingerprint(
                workspace.app_compose_path("api"), workspace.app_env_path("api")
            )
        )
        manifest.save(workspace.app_manifest_path("api"))
    shutil.rmtree(_last_good_copy(workspace).parent)
    old_compose = workspace.app_compose_path("api").read_bytes()
    if change == "deleted":
        _env_local__bug998_env_local_rollback(workspace).unlink()
    else:
        _env_local__bug998_env_local_rollback(workspace).write_text(BAD, encoding="utf-8")
    if operation == "stop-first":
        manifest.container.rebuildStrategy = "stop-first"
        manifest.save(workspace.app_manifest_path("api"))
    if operation == "start-rebuild":
        manifest.buildHooks = ["echo rebuild"]
        manifest.save(workspace.app_manifest_path("api"))
    if operation == "recreate":
        rebuild_txn.snapshot_generated(workspace, "api")
        generated_convergence.converge_generated_artifacts(workspace, config, manifest)

    entry = {
        "recreate": hosting.recreate_container_runtime,
        "start": lifecycle.start_instance,
        "start-rebuild": lifecycle.start_instance,
        "restart": lifecycle.restart_instance,
    }.get(operation, hosting.host_container)
    with pytest.raises(HostingError, match="缺少.*业务环境.*已中止"):
        entry(workspace, config, registry, "api")

    assert _EnvRuntime.attempts == []
    assert _EnvRuntime.destructive == []
    current = InstanceManifest.load(workspace.app_manifest_path("api"))
    assert current.status == Status.RUNNING
    assert current.container.containerId == manifest.container.containerId
    assert registry.get_instance("api")["status"] == Status.RUNNING.value
    assert workspace.app_compose_path("api").read_bytes() == old_compose


@pytest.mark.parametrize("env_text", [GOOD, None])
def test_unchanged_legacy_env_can_be_safely_recorded(
    workspace, registry, config, env_runtime, env_text
) -> None:
    manifest = _seed_running(workspace, registry, config, env_text)
    shutil.rmtree(_last_good_copy(workspace).parent)
    # 业务环境未改变，仅新增挂载导致 runtime recreate。
    manifest.container.extraVolumes = [f"{Path.home()}/lwa-bug998-share:/data/share:ro"]
    manifest.save(workspace.app_manifest_path("api"))
    _decide(workspace, config, registry)
    rebuild_txn.ensure_env_rollback_ready(workspace, manifest, use_previous=True)
    assert rebuild_txn.restore_last_good_env(workspace, "api") is True
    if env_text is None:
        assert not _env_local__bug998_env_local_rollback(workspace).exists()
    else:
        assert _env_local__bug998_env_local_rollback(workspace).read_text() == env_text


def test_mandatory_probe_failure_restores_last_good(
    workspace, registry, config, env_runtime, monkeypatch
) -> None:
    _seed_running(workspace, registry, config, GOOD)
    _env_local__bug998_env_local_rollback(workspace).write_text(GOOD2, encoding="utf-8")
    _decide(workspace, config, registry)
    monkeypatch.setattr(hosting, "_evaluate_container_verification", lambda *a: {
        "overall_status": "failed", "error": "required probe failed",
    })
    with pytest.raises(HostingError, match="已回滚到旧配置并恢复服务"):
        hosting.recreate_container_runtime(workspace, config, registry, "api")
    assert _EnvRuntime.attempts == [GOOD2.strip(), GOOD.strip()]
    assert InstanceManifest.load(workspace.app_manifest_path("api")).status == Status.RUNNING


@pytest.mark.parametrize("strategy", ["build-first", "stop-first"])
@pytest.mark.parametrize("operation", ["direct", "start", "restart"])
def test_full_rebuild_keeps_compensated_service_running(
    workspace, registry, config, env_runtime, strategy, operation
) -> None:
    manifest = _seed_running(workspace, registry, config, GOOD)
    manifest.container.rebuildStrategy = strategy
    manifest.buildHooks = ["echo rebuild"]
    manifest.save(workspace.app_manifest_path("api"))
    _env_local__bug998_env_local_rollback(workspace).write_text(BAD, encoding="utf-8")
    entry = {
        "direct": hosting.host_container,
        "start": lifecycle.start_instance,
        "restart": lifecycle.restart_instance,
    }[operation]
    with pytest.raises(HostingError, match="已回滚到旧版本并恢复服务"):
        entry(workspace, config, registry, "api")
    assert _EnvRuntime.attempts == [BAD.strip(), GOOD.strip()]
    # down 新容器后恢复 good；外层不得再次 down 掉补偿启动的旧服务。
    assert _EnvRuntime.destructive == ["down", "down"]
    assert _env_local__bug998_env_local_rollback(workspace).read_text() == GOOD
    assert InstanceManifest.load(workspace.app_manifest_path("api")).status == Status.RUNNING
    assert registry.get_instance("api")["status"] == Status.RUNNING.value


def test_stop_first_status_query_failure_does_not_trigger_outer_cleanup(
    workspace, registry, config, env_runtime, monkeypatch
) -> None:
    manifest = _seed_running(workspace, registry, config, GOOD)
    manifest.container.rebuildStrategy = "stop-first"
    manifest.buildHooks = ["echo rebuild"]
    manifest.save(workspace.app_manifest_path("api"))
    _env_local__bug998_env_local_rollback(workspace).write_text(BAD, encoding="utf-8")
    calls = []

    def is_running(self, iid):
        calls.append(iid)
        if len(calls) == 1:
            raise DockerError("controlled state query failure")
        return True

    monkeypatch.setattr(env_runtime, "is_running", is_running)
    with pytest.raises(DockerError, match="controlled state query failure"):
        lifecycle.start_instance(workspace, config, registry, "api")
    assert _EnvRuntime.attempts == []
    assert _EnvRuntime.destructive == []
    assert InstanceManifest.load(workspace.app_manifest_path("api")).status == Status.RUNNING
    assert registry.get_instance("api")["status"] == Status.RUNNING.value


def test_deleted_env_local_restored_from_last_good(
    workspace, registry, config, env_runtime
) -> None:
    """用户删除 .env.local 后 recreate 失败：补偿从 last-good 恢复文件。"""
    _seed_running(workspace, registry, config, GOOD)
    _env_local__bug998_env_local_rollback(workspace).unlink()
    _decide(workspace, config, registry)

    with pytest.raises(HostingError, match="已回滚到旧配置并恢复服务"):
        hosting.recreate_container_runtime(workspace, config, registry, "api")

    assert _EnvRuntime.attempts == ["<missing>", GOOD.strip()]
    assert _env_local__bug998_env_local_rollback(workspace).read_text(encoding="utf-8") == GOOD


def test_last_good_record_permissions(workspace) -> None:
    """last-good 目录 0700、副本 0600（业务环境可能含密钥）。"""
    docker_dir = workspace.app_docker("api")
    docker_dir.mkdir(parents=True, exist_ok=True)
    _env_local__bug998_env_local_rollback(workspace).write_text(GOOD, encoding="utf-8")
    old_mask = __import__("os").umask(0o022)
    try:
        rebuild_txn.save_last_good_env(workspace, "api")
    finally:
        __import__("os").umask(old_mask)

    good_dir = workspace.app_docker("api") / rebuild_txn.LAST_GOOD_DIRNAME
    assert stat.S_IMODE(good_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(_last_good_copy(workspace).stat().st_mode) == 0o600
    assert _last_good_copy(workspace).read_text(encoding="utf-8") == GOOD


def test_last_good_record_of_missing_env_deletes_file(workspace) -> None:
    """记录时刻无 .env.local：恢复时删除现场文件，而不是回退到更早内容。"""
    workspace.app_docker("api").mkdir(parents=True, exist_ok=True)
    rebuild_txn.save_last_good_env(workspace, "api")

    bad = _env_local__bug998_env_local_rollback(workspace)
    bad.write_text(BAD, encoding="utf-8")
    assert rebuild_txn.restore_last_good_env(workspace, "api") is True
    assert not bad.exists()


def test_restore_without_record_leaves_disk_untouched(workspace) -> None:
    workspace.app_docker("api").mkdir(parents=True, exist_ok=True)
    current = _env_local__bug998_env_local_rollback(workspace)
    current.write_text(BAD, encoding="utf-8")

    assert rebuild_txn.restore_last_good_env(workspace, "api") is False
    assert current.read_text(encoding="utf-8") == BAD


def test_recreate_success_advances_last_good(
    workspace, registry, config, env_runtime
) -> None:
    """recreate 成功后 last-good 推进到新环境，下一次补偿用得上。"""
    _seed_running(workspace, registry, config, GOOD)
    _env_local__bug998_env_local_rollback(workspace).write_text(GOOD2, encoding="utf-8")
    _decide(workspace, config, registry)

    hosting.recreate_container_runtime(workspace, config, registry, "api")

    assert _EnvRuntime.attempts == [GOOD2.strip()]
    assert _last_good_copy(workspace).read_text(encoding="utf-8") == GOOD2
    assert (
        InstanceManifest.load(workspace.app_manifest_path("api")).status == Status.RUNNING
    )


# ---- merged from test_bug833_839_s2_residuals.py ----

OLD_COMPOSE = "services:\n  app:\n    image: old\n"
NEW_COMPOSE = "services:\n  app:\n    image: new\n"


# ---- G4 / BUG-836：纯 API 别名活验证接受任意非 5xx（D7） ----------------------


@pytest.mark.parametrize("code", [401, 404])
def test_api_only_accepts_non_5xx_entry(code: int, monkeypatch) -> None:
    cfg = Config(staticGateway="caddy", staticGatewayPort=8080)
    # 与真实 _http_probe_alias_resource HTTPError 分支返回值一致。
    monkeypatch.setattr(
        path_alias,
        "_http_probe_alias_resource",
        lambda *a, **k: (False, code, "application/json", b""),
    )
    result = path_alias.verify_alias_live(
        cfg, "demo", entry_html=None, instance_id="demo", serves_ui=False
    )
    assert result.api_only


@pytest.mark.parametrize(
    "probe",
    [(False, 503, "text/html", b""), (False, None, None, b"")],
    ids=["5xx", "conn-error"],
)
def test_api_only_still_fails_on_5xx_or_conn_error(probe, monkeypatch) -> None:
    """非 5xx 放行不得扩大到 5xx / 连接失败——那是后端确实不可用。"""
    cfg = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(
        path_alias, "_http_probe_alias_resource", lambda *a, **k: probe
    )
    with pytest.raises(RecognitionError):
        path_alias.verify_alias_live(
            cfg, "demo", entry_html=None, instance_id="demo", serves_ui=False
        )


# ---- G5 / G6 / BUG-837/838：manager CAS 契约（迁移自归档契约测试） ------------


@pytest.fixture()
def manager_env(tmp_path, monkeypatch):
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    cfg = Config(staticGateway="builtin")
    reg = Registry(ws.db_path)
    reg.open()
    archive = ws.inbox / "demo.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("index.html", "<h1>demo</h1>")
    result = Importer(ws, cfg, reg).import_zip(archive)
    monkeypatch.setattr(
        "local_webpage_access.status.sync_status", lambda *a, **k: None
    )
    token = manager_api.ensure_token(ws)
    app = manager_api.create_app(ws, cfg, reg, token=token)
    with TestClient(app) as client:
        yield ws, cfg, reg, result.instance_id, client, {"Authorization": f"Bearer {token}"}
    reg.close()


def test_recover_rechecks_revision_inside_lock(manager_env, monkeypatch) -> None:
    """G5 / BUG-837：recover 锁外预检通过后、获锁前被并发更新 → 409 且不重启。"""
    ws, cfg, reg, iid, client, headers = manager_env
    restarted = []

    @contextmanager
    def lock_after_concurrent_update(*args, **kwargs):
        reg.cas_increment_revision(iid, 1)
        yield

    def fake_restart(*args, **kwargs):
        restarted.append(reg.get_revision(iid))
        return InstanceManifest.load(ws.app_manifest_path(iid))

    monkeypatch.setattr(lifecycle, "instance_lock", lock_after_concurrent_update)
    monkeypatch.setattr(lifecycle, "_restart_instance_locked", fake_restart)
    response = client.post(
        f"/api/instances/{iid}/recover?expectedRevision=1", headers=headers
    )
    assert (response.status_code, restarted) == (409, []), response.text
    assert response.json()["error"]["code"] == "revision_conflict"


def test_update_rebuild_must_not_adopt_intervening_revision(manager_env, monkeypatch) -> None:
    """G6 / BUG-838：update 提交后到 restart 持锁前被插队更新 → 409 且不重启。"""
    ws, cfg, reg, iid, client, headers = manager_env
    restarted = []

    def update_then_concurrent_update(self, *args, **kwargs):
        assert kwargs["expected_revision"] == 1
        reg.cas_increment_revision(iid, 1)  # 此请求更新提交 revision=2。
        reg.cas_increment_revision(iid, 2)  # 放锁后另一请求抢先更新为 revision=3。
        return SimpleNamespace(
            needs_rebuild=False,
            needs_restart=True,
            skipped=False,
            rebuilt=True,
            prev_hash="old",
            zip_hash="new",
        )

    def fake_restart(workspace, config, registry, instance_id, **kwargs):
        lifecycle._ensure_revision_locked(registry, instance_id, kwargs.get("expected_revision"))
        restarted.append(kwargs.get("expected_revision"))
        return InstanceManifest.load(ws.app_manifest_path(iid))

    monkeypatch.setattr(Importer, "update_zip", update_then_concurrent_update)
    monkeypatch.setattr(lifecycle, "restart_instance", fake_restart)
    response = client.post(
        f"/api/instances/{iid}/update",
        headers=headers,
        json={"zipPath": "demo.zip", "expectedRevision": 1},
    )
    assert (response.status_code, restarted) == (409, []), response.text
    assert response.json()["error"]["code"] == "revision_conflict"


# ---- G7 / BUG-839：Node 生产启动路径尊重 tsconfig 显式 rootDir ---------------


def _make_ts_package(root, *, root_dir: str | None) -> None:
    package = root / "packages/server"
    (package / "src").mkdir(parents=True)
    (package / "src/index.ts").write_text("console.log(1)", encoding="utf-8")
    opts: dict[str, str] = {"outDir": "dist"}
    if root_dir is not None:
        opts["rootDir"] = root_dir
    (package / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": opts}), encoding="utf-8"
    )


def test_production_start_respects_explicit_root_dir_dot(tmp_path) -> None:
    """rootDir="." 时 tsc 保留 src/ 层级：入口应为 dist/src/index.js。"""
    _make_ts_package(tmp_path, root_dir=".")
    result = _synthesize_production_start(
        tmp_path, "packages/server", {"dev": "tsx src/index.ts"}
    )
    assert result == "node packages/server/dist/src/index.js"


def test_production_start_root_dir_src_strips_prefix(tmp_path) -> None:
    _make_ts_package(tmp_path, root_dir="src")
    result = _synthesize_production_start(
        tmp_path, "packages/server", {"dev": "tsx src/index.ts"}
    )
    assert result == "node packages/server/dist/index.js"


def test_production_start_without_root_dir_keeps_legacy(tmp_path) -> None:
    """未声明 rootDir：维持既有启发（src/ 前缀映射到 outDir 根）。"""
    _make_ts_package(tmp_path, root_dir=None)
    result = _synthesize_production_start(
        tmp_path, "packages/server", {"dev": "tsx src/index.ts"}
    )
    assert result == "node packages/server/dist/index.js"


# ---- G1 / BUG-833：前端重建失败不把仍在服务的实例标 FAILED -------------------


def test_frontend_rebuild_failure_keeps_serving_state(
    workspace, registry, config, monkeypatch
) -> None:
    _seed_frontend_instance(workspace, registry, "spa")
    manifest = hosting._load_manifest(workspace, "spa")
    manifest.status = Status.RUNNING
    manifest.save(workspace.app_manifest_path("spa"))
    registry.upsert_from_manifest(manifest)
    registry.update_status("spa", Status.RUNNING.value)
    public = workspace.app_public("spa")
    public.mkdir(parents=True, exist_ok=True)
    (public / "index.html").write_text("<h1>old</h1>", encoding="utf-8")

    def fake_run(cmd, *, cwd, log_path, **kw):
        raise BuildError("npm run build 编译失败", command=cmd, exit_code=1)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)

    with pytest.raises(BuildError):
        hosting.build_and_host_frontend(workspace, config, registry, "spa")

    # 实例状态保留观测值 running（先经历 BUILDING 后被恢复），不再误标 failed
    row = registry.get_instance("spa")
    assert row["status"] == Status.RUNNING.value
    op = json.loads(row["last_operation_json"])
    assert op["status"] == "failed"
    assert op["kind"] == "deploy"
    # manifest 同步操作态与 lastError；旧产物原样保留
    saved = hosting._load_manifest(workspace, "spa")
    assert saved.status == Status.RUNNING
    assert saved.lastError
    assert (public / "index.html").read_text(encoding="utf-8") == "<h1>old</h1>"
    assert any(
        "旧版本仍在服务" in (e.get("message") or "")
        for e in registry.list_events("spa")
        if e["event_type"] == "error"
    )


# ---- G2 / G3 / BUG-834/835：重建事务的补偿边界与快照新鲜度 --------------------


def test_frontend_sync_failure_preserves_old_version(
    workspace, registry, config, monkeypatch
) -> None:
    """复制中途失败时旧 public 保持完整，旧版本继续服务。"""
    _seed_frontend_instance(workspace, registry, "spa")
    manifest = hosting._load_manifest(workspace, "spa")
    manifest.status = Status.RUNNING
    manifest.save(workspace.app_manifest_path("spa"))
    registry.upsert_from_manifest(manifest)
    public = workspace.app_public("spa")
    public.mkdir(parents=True, exist_ok=True)
    (public / "index.html").write_text("old", encoding="utf-8")
    dist = workspace.app_current("spa") / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("new", encoding="utf-8")
    monkeypatch.setattr(hosting, "run_command", lambda *a, **k: None)

    def fail_copy(*a, **k):
        raise OSError("disk full during sync")

    # H1：sync_dir 使用受限逐文件复制，失败注入点改为受限复制函数
    monkeypatch.setattr(
        "local_webpage_access.restricted_fs.copy_regular_file_fd", fail_copy
    )
    with pytest.raises(OSError, match="disk full during sync"):
        hosting.build_and_host_frontend(workspace, config, registry, "spa")

    assert (public / "index.html").read_text(encoding="utf-8") == "old"
    assert registry.get_instance("spa")["status"] == Status.RUNNING.value
    assert hosting._load_manifest(workspace, "spa").status == Status.RUNNING
    assert any(
        "旧版本仍在服务" in (event.get("message") or "")
        for event in registry.list_events("spa")
    )


@pytest.fixture()
def deployed(workspace, registry):
    workspace.ensure_app_dirs("demo")
    manifest = make_container_manifest("demo", status=Status.RUNNING)
    manifest.appPath = str(workspace.app_current("demo"))
    manifest.container.containerId = "old-container"
    manifest.container.imageId = "old-image"
    manifest.container.hostPort = 21001
    manifest.container.composePath = str(workspace.app_compose_path("demo"))
    manifest.container.dockerfilePath = str(workspace.app_dockerfile_path("demo"))
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    workspace.app_docker("demo").mkdir(parents=True, exist_ok=True)
    workspace.app_compose_path("demo").write_text(OLD_COMPOSE, encoding="utf-8")
    return manifest


@pytest.fixture()
def deploy_env(workspace, registry, config, deployed, monkeypatch):
    order: list[str] = []
    tags: list[tuple[str, str]] = []
    rt = MagicMock(name="runtime")
    rt.is_running.return_value = True
    rt.image_id.return_value = "old-image"
    rt.container_id.return_value = "new-container"

    def _rec(name, *, fail: bool = False, msg: str = ""):
        def _call(*a, **k):
            order.append(name)
            if fail:
                raise DockerError(msg or f"模拟 {name} 失败", instance_id="demo", action=name)

        return _call

    rt.build.side_effect = _rec("build")
    rt.down.side_effect = _rec("down")
    rt.up.side_effect = _rec("up")

    def _tag(src, dst):
        tags.append((src, dst))

    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock(return_value=rt))
    monkeypatch.setattr(rebuild_txn, "tag_image", _tag)
    monkeypatch.setattr(
        "local_webpage_access.container_identity.ensure_non_root_identity_ready",
        lambda *a: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.versions.resolve_repo_image_id", lambda repo: None
    )
    monkeypatch.setattr(
        hosting,
        "_rescue_container_data_before_rebuild",
        lambda *a, **k: order.append("rescue"),
    )

    def _write_new_compose(*a, **k):
        workspace.app_compose_path("demo").write_text(NEW_COMPOSE, encoding="utf-8")

    monkeypatch.setattr(hosting, "generate_dockerfile", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_compose", _write_new_compose)
    monkeypatch.setattr(hosting, "generate_env", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "_ensure_container_port", lambda *a, **k: (21001, False))
    monkeypatch.setattr(hosting, "_wait_for_http", lambda *a, **k: True)
    monkeypatch.setattr(
        hosting,
        "_evaluate_container_verification",
        lambda *a, **k: {
            "overall_status": "passed",
            "liveness_passed": True,
            "mandatory_all_passed": True,
            "optional_warnings": [],
            "probe_notes": [],
            "observed_capabilities": ["ui"],
        },
    )
    return order, rt, tags


def test_verifying_commit_failure_enters_compensation(
    workspace, registry, config, deployed, deploy_env, monkeypatch
) -> None:
    """G2 / BUG-834：up 后 VERIFYING 落盘失败必须补偿回旧版本，不得裸抛。"""

    def _boom(ctx):
        raise OSError("VERIFYING 状态写盘失败（模拟磁盘错误）")

    monkeypatch.setattr(hosting, "_commit_verifying_state", _boom)
    order, rt, _ = deploy_env

    with pytest.raises(HostingError, match="已回滚到旧版本并恢复服务"):
        hosting.host_container(workspace, config, registry, "demo")

    # swap 的 down/up 之后进入补偿：down 新容器 → 恢复 .prev → up 旧版本
    assert order == ["build", "rescue", "down", "up", "down", "up"]
    assert workspace.app_compose_path("demo").read_text(encoding="utf-8") == OLD_COMPOSE
    row = registry.get_instance("demo")
    assert row["status"] == Status.RUNNING.value
    op = json.loads(row["last_operation_json"])
    assert op["status"] == "failed" and op["rollback"] == "restored"


def test_tag_failure_does_not_restore_stale_prev(
    workspace, registry, config, deployed, deploy_env, monkeypatch
) -> None:
    """G3 / BUG-835：保旧镜像 tag 失败时不得把上一轮陈旧 .prev 盖回当前 compose。"""
    order, rt, _ = deploy_env
    prev = workspace.app_docker("demo") / ".prev"
    prev.mkdir(parents=True, exist_ok=True)
    (prev / "compose.yaml").write_text("STALE PREVIOUS COMPOSE", encoding="utf-8")

    def _fail_tag(src, dst):
        raise DockerError("docker tag 失败（模拟）", instance_id="demo")

    monkeypatch.setattr(rebuild_txn, "tag_image", _fail_tag)

    with pytest.raises(HostingError, match="无法保留旧镜像"):
        hosting.host_container(workspace, config, registry, "demo")

    # 中止于 prepare：build/down/up 均未执行，旧容器未被动
    assert order == []
    assert workspace.app_compose_path("demo").read_text(encoding="utf-8") == OLD_COMPOSE
    # 快照先于 tag：.prev 已刷新为当前（旧）生成物，而非上一轮陈旧内容
    assert (prev / "compose.yaml").read_text(encoding="utf-8") == OLD_COMPOSE
    assert registry.get_instance("demo")["status"] == Status.RUNNING.value


def test_snapshot_failure_discards_stale_prev(workspace, monkeypatch) -> None:
    """G3 / BUG-835：快照中途失败须丢弃（含上一轮陈旧）.prev，恢复按缺失处理。"""
    docker_dir = workspace.app_docker("demo")
    docker_dir.mkdir(parents=True, exist_ok=True)
    (docker_dir / "compose.yaml").write_text("current", encoding="utf-8")
    prev = docker_dir / ".prev"
    prev.mkdir()
    (prev / "compose.yaml").write_text("stale", encoding="utf-8")

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("local_webpage_access.rebuild_txn.shutil.copy2", _boom)
    with pytest.raises(OSError, match="disk full"):
        rebuild_txn.snapshot_generated(workspace, "demo")

    assert not prev.exists()
    assert (docker_dir / "compose.yaml").read_text(encoding="utf-8") == "current"
    assert rebuild_txn.restore_generated(workspace, "demo") is False


@pytest.mark.parametrize("failure_at", ["mkdir", "rename"])
def test_snapshot_preparation_failure_keeps_current_compose(
    workspace, registry, config, deployed, deploy_env, monkeypatch, failure_at
) -> None:
    """快照目录创建或提交失败，完整部署收尾不得恢复上一轮陈旧配置。"""
    prev = rebuild_txn.prev_dir(workspace, "demo")
    prev.mkdir()
    (prev / "compose.yaml").write_text("stale", encoding="utf-8")
    original = getattr(Path, failure_at)

    def fail_staging(path, *args, **kwargs):
        if path.name.startswith(".prev.staging-"):
            raise OSError("snapshot preparation failed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, failure_at, fail_staging)
    with pytest.raises(OSError, match="snapshot preparation failed"):
        hosting.host_container(workspace, config, registry, "demo")

    assert workspace.app_compose_path("demo").read_text(encoding="utf-8") == OLD_COMPOSE
    assert not prev.exists()
    assert not list(prev.parent.glob(".prev.staging-*"))
    assert registry.get_instance("demo")["status"] == Status.RUNNING.value
    assert deploy_env[0] == []


# ---- merged from test_bug859_863_869_876.py ----

# ---- fixtures --------------------------------------------------------------


@pytest.fixture()
def workspace__bug859_863_869_876(workspace_root: Path) -> Workspace:
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    return ws


@pytest.fixture()
def registry__bug859_863_869_876(workspace_root: Path) -> Registry:
    workspace_root.joinpath("registry").mkdir(parents=True, exist_ok=True)
    reg = Registry(workspace_root / "registry" / "local-web.db")
    reg.open()
    yield reg
    reg.close()


@pytest.fixture()
def importer(workspace__bug859_863_869_876: Workspace, registry__bug859_863_869_876: Registry) -> Importer:
    return Importer(workspace__bug859_863_869_876, Config(), registry__bug859_863_869_876)


def _make_zip(zip_path: Path, files: dict[str, str]) -> Path:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for member, content in files.items():
            zf.writestr(member, content)
    return zip_path


def _container_zip(path: Path, app_body: str) -> Path:
    return _make_zip(
        path,
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": app_body},
    )


def _static_zip(path: Path, body: str) -> Path:
    return _make_zip(path, {"index.html": f"<html>{body}</html>"})


class _FakeScanner:
    """按用例预定返回 DetectionResult，模拟误判/未识别的重扫。"""

    def __init__(self, result: DetectionResult) -> None:
        self._result = result

    def detect(self, project_dir: Path) -> DetectionResult:  # noqa: ARG002
        return self._result


def _seed_deployed_container(
    workspace__bug859_863_869_876: Workspace, registry__bug859_863_869_876: Registry, iid: str, *, port: int = 21001
) -> None:
    """把已导入的容器实例伪装成「已部署」：身份/端口落库，status=running。"""
    mpath = workspace__bug859_863_869_876.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    assert m.container is not None
    m.container.containerId = "old-container-id"
    m.container.imageId = "old-image"
    m.container.hostPort = port
    m.desiredState = DesiredState.RUNNING
    m.save(mpath)
    registry__bug859_863_869_876.upsert_from_manifest(m)


# ---- BUG-863：entry 人工修改保留 -------------------------------------------


def test_bug863_folder_update_preserves_user_modified_entry(
    importer: Importer, workspace__bug859_863_869_876: Workspace, tmp_path: Path
) -> None:
    """folder 源 --update 重扫后：用户改过的 entry.install/start 不得重置回检测值。"""
    src = tmp_path / "pyapp"
    src.mkdir()
    (src / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (src / "main.py").write_text("app = 1\n", encoding="utf-8")

    iid = importer.import_from_dir(src).instance_id
    mpath = workspace__bug859_863_869_876.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    assert m.entry.install  # 检测值非空，后续判定才有意义
    m.entry.install = "pip install -r requirements-prod.txt"
    m.entry.start = "uvicorn main:app --host 0.0.0.0 --port 8000 --workers 2"
    m.buildEnv = {"PIP_INDEX_URL": "https://mirror.example.com/simple"}
    m.save(mpath)

    # 源目录变更触发重扫更新（形态一致：python/docker-compose → 常规采纳路径）
    (src / "main.py").write_text("app = 2\n", encoding="utf-8")
    result = importer.update_from_dir(iid, restart=False)
    assert result.rebuilt is True

    reloaded = InstanceManifest.load(mpath)
    assert reloaded.entry.install == "pip install -r requirements-prod.txt"
    assert reloaded.entry.start == (
        "uvicorn main:app --host 0.0.0.0 --port 8000 --workers 2"
    )
    # 同族用户配置不受影响（DEV-132 语义不变）
    assert reloaded.buildEnv == {"PIP_INDEX_URL": "https://mirror.example.com/simple"}


def test_bug863_scan_merge_preserves_user_modified_entry(
    importer: Importer, workspace__bug859_863_869_876: Workspace, tmp_path: Path
) -> None:
    """apply_detection_to_manifest（lwa scan / import --update 共用的合并点）同样保留。"""
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.scanner import Scanner

    iid = importer.import_zip(_container_zip(tmp_path / "api.zip", "app=1\n")).instance_id
    mpath = workspace__bug859_863_869_876.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    m.entry.install = "pip install -r requirements-prod.txt"
    m.save(mpath)

    detection = Scanner().detect(workspace__bug859_863_869_876.app_current(iid))
    merged = apply_detection_to_manifest(m, detection, workspace__bug859_863_869_876)
    assert merged.entry.install == "pip install -r requirements-prod.txt"


def test_bug863_legacy_db_url_start_still_migrates(
    importer: Importer, workspace__bug859_863_869_876: Workspace, tmp_path: Path
) -> None:
    """issue #15 旧式 export DATABASE_URL 的 start 不属于「用户适配」：迁移优先。"""
    iid = importer.import_zip(_container_zip(tmp_path / "api.zip", "app=1\n")).instance_id
    mpath = workspace__bug859_863_869_876.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    m.entry.start = (
        "sh -c 'export DATABASE_URL=sqlite:////app/data/bookshelf.db "
        "&& exec uvicorn main:app --host 0.0.0.0 --port 8000'"
    )
    m.save(mpath)

    importer.update_zip(_container_zip(tmp_path / "api-v2.zip", "app=2\n"), iid, restart=False)

    reloaded = InstanceManifest.load(mpath)
    assert "DATABASE_URL" not in (reloaded.entry.start or "")
    assert "DATABASE_URL=sqlite:////app/data/bookshelf.db" in workspace__bug859_863_869_876.app_env_path(
        iid
    ).read_text(encoding="utf-8")


_NODE_SVC_SOURCE = (
    "const http = require('node:http');\n"
    "http.createServer((req, res) => res.end('ok')).listen(3000);\n"
)


def _node_stdlib_dir(src: Path, entry_name: str) -> None:
    """零依赖 node-stdlib-http 服务（弱信号识别，start=node <入口文件>）。"""
    src.mkdir(parents=True, exist_ok=True)
    (src / "package.json").write_text(
        '{"name":"demo","version":"1.0.0","dependencies":{}}', encoding="utf-8"
    )
    (src / entry_name).write_text(_NODE_SVC_SOURCE, encoding="utf-8")


def test_bug863_auto_generated_entry_follows_redetection(
    importer: Importer, workspace__bug859_863_869_876: Workspace, tmp_path: Path
) -> None:
    """BUG-863 修订：现值 == 上次检测快照的纯自动生成值必须随新检测更新。

    评审反例：零依赖 Node 服务入口从 server.js 改名为 app.js 后，独立扫描
    正确得到 node app.js，但旧规则把自动生成的 node server.js 也当人工适配
    永久保留——指向已不存在文件，下一次启动必败。
    """
    src = tmp_path / "nodesvc"
    _node_stdlib_dir(src, "server.js")
    iid = importer.import_from_dir(src).instance_id
    mpath = workspace__bug859_863_869_876.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    assert m.entry.start == "node server.js"
    assert m.entry.detected is not None
    assert m.entry.detected["start"] == "node server.js"

    # 源码入口改名（server.js → app.js），重扫检测值随之变化
    (src / "server.js").unlink()
    (src / "app.js").write_text(_NODE_SVC_SOURCE, encoding="utf-8")
    result = importer.update_from_dir(iid, restart=False)
    assert result.rebuilt is True

    reloaded = InstanceManifest.load(mpath)
    assert reloaded.entry.start == "node app.js"
    assert reloaded.entry.detected is not None
    assert reloaded.entry.detected["start"] == "node app.js"


def test_bug863_user_override_survives_redetection_change(
    importer: Importer, workspace__bug859_863_869_876: Workspace, tmp_path: Path
) -> None:
    """BUG-863 修订：现值 != 快照的人工覆盖在检测值变化时保留，且快照照常刷新，
    后续重扫依旧能识别出这是人工覆盖（不会只保留一次就被新检测值吞掉）。"""
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.scanner import Scanner

    src = tmp_path / "nodesvc"
    _node_stdlib_dir(src, "server.js")
    iid = importer.import_from_dir(src).instance_id
    current = workspace__bug859_863_869_876.app_current(iid)
    mpath = workspace__bug859_863_869_876.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    m.entry.start = "node custom.js"  # 用户手工覆盖
    m.save(mpath)

    (current / "server.js").unlink()
    (current / "app.js").write_text(_NODE_SVC_SOURCE, encoding="utf-8")
    detection2 = Scanner().detect(current)
    assert detection2.entry.start == "node app.js"
    merged = apply_detection_to_manifest(
        InstanceManifest.load(mpath), detection2, workspace__bug859_863_869_876
    )
    assert merged.entry.start == "node custom.js"
    assert merged.entry.detected is not None
    assert merged.entry.detected["start"] == "node app.js"

    # 检测值再次变化（新增优先级更高的 index.js）：覆盖仍然保留
    (current / "index.js").write_text(_NODE_SVC_SOURCE, encoding="utf-8")
    detection3 = Scanner().detect(current)
    assert detection3.entry.start == "node index.js"
    merged2 = apply_detection_to_manifest(merged, detection3, workspace__bug859_863_869_876)
    assert merged2.entry.start == "node custom.js"
    assert merged2.entry.detected is not None
    assert merged2.entry.detected["start"] == "node index.js"


def test_bug863_manifest_without_snapshot_preserves_conservatively(
    importer: Importer, workspace__bug859_863_869_876: Workspace, tmp_path: Path
) -> None:
    """BUG-863 修订：存量 manifest 无 detected 快照时维持保守保留（已适配实例
    不退化）；本次合并写入快照后，后续重扫即可区分自动生成值。"""
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.scanner import Scanner

    iid = importer.import_zip(_container_zip(tmp_path / "api.zip", "app=1\n")).instance_id
    mpath = workspace__bug859_863_869_876.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    m.entry.install = "pip install -r requirements-prod.txt"
    m.entry.detected = None  # 模拟快照机制上线前的存量 manifest
    m.save(mpath)

    detection = Scanner().detect(workspace__bug859_863_869_876.app_current(iid))
    merged = apply_detection_to_manifest(
        InstanceManifest.load(mpath), detection, workspace__bug859_863_869_876
    )
    assert merged.entry.install == "pip install -r requirements-prod.txt"
    assert merged.entry.detected is not None
    assert merged.entry.detected["install"] == "pip install -r requirements.txt"


# ---- BUG-876：已确认形态不被重扫拒绝/覆盖 ----------------------------------


def test_bug876_pending_rescan_keeps_confirmed_container_shape(
    importer: Importer,
    workspace__bug859_863_869_876: Workspace,
    registry__bug859_863_869_876: Registry,
    tmp_path: Path,
) -> None:
    """实例 A：人工适配为容器、已部署；新源码重扫误判 pending（runtime=None）。

    旧行为：shape-guard 拒绝（BUG-180 口径 pending=跨形态）。新行为：不拒绝、
    不 pending 化、不清 container/network——保留既有形态，内容照常更新。
    """
    iid = importer.import_zip(_container_zip(tmp_path / "api.zip", "app=1\n")).instance_id
    _seed_deployed_container(workspace__bug859_863_869_876, registry__bug859_863_869_876, iid)

    fake = Importer(
        workspace__bug859_863_869_876,
        Config(),
        registry__bug859_863_869_876,
        scanner=_FakeScanner(
            DetectionResult(pending=True, confidence="low", notes=["无法识别项目类型"])
        ),
    )
    result = fake.update_zip(
        _container_zip(tmp_path / "api-v2.zip", "app=2\n"), iid, restart=False
    )

    assert result.rebuilt is True
    assert result.shape_disagreement is True

    reloaded = InstanceManifest.load(workspace__bug859_863_869_876.app_manifest_path(iid))
    assert reloaded.kind == Kind.PYTHON
    assert reloaded.runtime == Runtime.DOCKER_COMPOSE
    assert reloaded.status != Status.PENDING  # 不得被误判 pending 打回
    assert reloaded.desiredState == DesiredState.RUNNING
    assert reloaded.container is not None
    assert reloaded.container.containerId == "old-container-id"
    assert reloaded.container.hostPort == 21001
    row = registry__bug859_863_869_876.get_container(iid)
    assert row is not None and row.get("host_port") == 21001
    assert (workspace__bug859_863_869_876.app_current(iid) / "main.py").read_text() == "app=2\n"
    # BUG-895：空检测（pending）的 entry/stack 不得冲掉已确认实例的检测派生
    # 字段——fresh.entry 全 None 时照搬会把 install/start 清空、下次启动必败。
    assert reloaded.entry.install == "pip install -r requirements.txt"
    assert reloaded.entry.start == "uvicorn main:app --host 0.0.0.0 --port 8000"
    assert reloaded.entry.detected is not None
    assert reloaded.entry.detected.get("start") == "uvicorn main:app --host 0.0.0.0 --port 8000"
    assert reloaded.stack == ["fastapi", "uvicorn"]


def test_bug876_misdetected_rescan_keeps_confirmed_static_shape(
    importer: Importer, workspace__bug859_863_869_876: Workspace, tmp_path: Path
) -> None:
    """实例 B：人工适配为静态；重扫误检 NODE/DOCKER_COMPOSE——不得拒绝/覆盖。"""
    iid = importer.import_zip(_static_zip(tmp_path / "demo.zip", "v1")).instance_id
    assert InstanceManifest.load(workspace__bug859_863_869_876.app_manifest_path(iid)).status == Status.STOPPED

    fake = Importer(
        workspace__bug859_863_869_876,
        Config(),
        _registry_of(importer),  # 复用同一 registry 连接（SQLite 单写者）
        scanner=_FakeScanner(
            DetectionResult(
                kind=Kind.NODE,
                runtime=Runtime.DOCKER_COMPOSE,
                servingMode=ServingMode.CONTAINER,
                form="backend-container",
                confidence="medium",
            )
        ),
    )
    result = fake.update_zip(_static_zip(tmp_path / "demo-v2.zip", "v2"), iid, restart=False)

    assert result.shape_disagreement is True
    reloaded = InstanceManifest.load(workspace__bug859_863_869_876.app_manifest_path(iid))
    assert reloaded.kind == Kind.STATIC
    assert reloaded.runtime == Runtime.SHARED_STATIC
    assert reloaded.status == Status.STOPPED
    assert "v2" in (workspace__bug859_863_869_876.app_current(iid) / "index.html").read_text()


def _registry_of(imp: Importer) -> Registry:
    return imp.registry


def test_bug876_dry_run_reports_kept_shape(
    importer: Importer, workspace__bug859_863_869_876: Workspace, registry__bug859_863_869_876: Registry, tmp_path: Path
) -> None:
    """--dry-run 与落盘路径同判定：已确认形态遇不一致重扫 → 不算「将变化」。"""
    iid = importer.import_zip(_container_zip(tmp_path / "api.zip", "app=1\n")).instance_id
    _seed_deployed_container(workspace__bug859_863_869_876, registry__bug859_863_869_876, iid)

    fake = Importer(
        workspace__bug859_863_869_876,
        Config(),
        registry__bug859_863_869_876,
        scanner=_FakeScanner(DetectionResult(pending=True, confidence="low")),
    )
    result = fake.update_zip(
        _container_zip(tmp_path / "api-v2.zip", "app=2\n"),
        iid,
        restart=False,
        dry_run=True,
    )
    assert result.dry_run is True
    assert result.kind_changed is False
    assert result.shape_disagreement is True


def test_bug876_force_kind_change_adopts_shape_and_preserves_hostport(
    importer: Importer,
    workspace__bug859_863_869_876: Workspace,
    registry__bug859_863_869_876: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--force-kind-change 真正跨形态时：hostPort 登记必须保留（不得清空 container/network）。"""
    iid = importer.import_zip(_container_zip(tmp_path / "api.zip", "app=1\n")).instance_id
    _seed_deployed_container(workspace__bug859_863_869_876, registry__bug859_863_869_876, iid)
    monkeypatch.setattr(
        "local_webpage_access.hosting.stop_instance",
        lambda *a, **k: InstanceManifest.load(workspace__bug859_863_869_876.app_manifest_path(iid)),
    )

    result = importer.update_zip(
        _static_zip(tmp_path / "demo.zip", "v1"),
        iid,
        restart=False,
        force_kind_change=True,
    )

    assert result.rebuilt is True
    assert result.kind_changed is True
    assert result.shape_disagreement is False  # 显式迁移：采纳重扫形态

    reloaded = InstanceManifest.load(workspace__bug859_863_869_876.app_manifest_path(iid))
    assert reloaded.kind == Kind.STATIC
    assert reloaded.runtime == Runtime.SHARED_STATIC
    assert reloaded.static is not None
    assert reloaded.static.hostPort == 21001  # 端口登记随形态迁移保留
    static_row = registry__bug859_863_869_876.get_static_site(iid)
    assert static_row is not None and static_row.get("host_port") == 21001
    assert registry__bug859_863_869_876.get_container(iid) is None  # 旧形态子表已换表删除


def test_bug876_force_kind_change_with_pending_detection_keeps_shape(
    importer: Importer,
    workspace__bug859_863_869_876: Workspace,
    registry__bug859_863_869_876: Registry,
    tmp_path: Path,
) -> None:
    """force 撞上 pending 检测时无形态可采纳：仍保留既有形态（旧行为会清空成 static 草稿 + pending）。"""
    iid = importer.import_zip(_container_zip(tmp_path / "api.zip", "app=1\n")).instance_id
    _seed_deployed_container(workspace__bug859_863_869_876, registry__bug859_863_869_876, iid)

    fake = Importer(
        workspace__bug859_863_869_876,
        Config(),
        registry__bug859_863_869_876,
        scanner=_FakeScanner(DetectionResult(pending=True, confidence="low")),
    )
    result = fake.update_zip(
        _container_zip(tmp_path / "api-v2.zip", "app=2\n"),
        iid,
        restart=False,
        force_kind_change=True,
    )

    assert result.shape_disagreement is True
    reloaded = InstanceManifest.load(workspace__bug859_863_869_876.app_manifest_path(iid))
    assert reloaded.runtime == Runtime.DOCKER_COMPOSE
    assert reloaded.status != Status.PENDING
    assert reloaded.desiredState == DesiredState.RUNNING
    assert reloaded.container is not None and reloaded.container.hostPort == 21001


def test_bug901_force_kind_change_does_not_inherit_old_shape_entry(
    importer: Importer,
    workspace__bug859_863_869_876: Workspace,
    registry__bug859_863_869_876: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-901：跨形态迁移不得继承旧形态入口命令。

    存量 Node 容器（无 entry.detected 快照）--force-kind-change 更新为纯静态站
    时，旧的 npm ci / npm run build 残留会让 hosting._infer_form 按 entry.build
    分派到前端构建流程——新源码没有 package.json，部署必败。
    """
    iid = importer.import_zip(_container_zip(tmp_path / "api.zip", "app=1\n")).instance_id
    _seed_deployed_container(workspace__bug859_863_869_876, registry__bug859_863_869_876, iid)
    # 伪装成快照机制之前的存量 Node 容器（entry.detected=None，保守保留路径）
    mpath = workspace__bug859_863_869_876.app_manifest_path(iid)
    legacy = InstanceManifest.load(mpath)
    legacy.kind = Kind.NODE
    legacy.stack = ["node"]
    legacy.entry.install = "npm ci"
    legacy.entry.build = "npm run build"
    legacy.entry.start = "node server.js"
    legacy.entry.detected = None
    legacy.save(mpath)
    registry__bug859_863_869_876.upsert_from_manifest(legacy)
    monkeypatch.setattr(
        "local_webpage_access.hosting.stop_instance",
        lambda *a, **k: InstanceManifest.load(workspace__bug859_863_869_876.app_manifest_path(iid)),
    )

    result = importer.update_zip(
        _static_zip(tmp_path / "demo.zip", "v1"),
        iid,
        restart=False,
        force_kind_change=True,
    )

    assert result.kind_changed is True
    reloaded = InstanceManifest.load(workspace__bug859_863_869_876.app_manifest_path(iid))
    assert reloaded.kind == Kind.STATIC
    assert reloaded.runtime == Runtime.SHARED_STATIC
    # 目标形态的检测入口：不残留旧 Node 形态的 install/build/start
    assert reloaded.entry.install is None
    assert reloaded.entry.build is None
    assert reloaded.entry.start is None or "server.js" not in reloaded.entry.start


# ---- BUG-859：folder 源更新消息指纹单位统一 --------------------------------


def test_bug859_updated_and_skipped_paths_share_fingerprint_unit(
    importer: Importer, workspace__bug859_863_869_876: Workspace, tmp_path: Path
) -> None:
    """有更新与跳过两条路径的 UpdateResult 指纹单位一致（以落库 sourceSyncHash 为准）。"""
    from local_webpage_access.folder_source import compute_source_hash

    src = tmp_path / "site"
    src.mkdir()
    (src / "index.html").write_text("v1", encoding="utf-8")
    iid = importer.import_from_dir(src).instance_id
    old_sync_hash = InstanceManifest.load(workspace__bug859_863_869_876.app_manifest_path(iid)).sourceSyncHash
    assert old_sync_hash

    (src / "index.html").write_text("v2", encoding="utf-8")
    updated = importer.update_from_dir(iid, restart=False)
    assert updated.rebuilt is True
    assert updated.zip_hash == compute_source_hash(src)
    assert updated.prev_hash == old_sync_hash

    skipped = importer.update_from_dir(iid, restart=False)
    assert skipped.skipped is True
    assert skipped.zip_hash == updated.zip_hash  # 同一目录：两路径指纹一致
    assert skipped.prev_hash == updated.zip_hash


def test_bug859_cli_messages_share_fingerprint_unit(monkeypatch, tmp_path: Path) -> None:
    """CLI 输出：「已更新」消息的打包指纹与「已跳过」消息的指纹必须相等。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from local_webpage_access.init_workspace import init_workspace

    root = tmp_path / "ws"
    init_workspace(root)
    src = tmp_path / "site"
    src.mkdir()
    (src / "index.html").write_text("v1", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(
        "local_webpage_access.platform_support.require_supported_platform",
        lambda **kw: None,
    )
    runner = CliRunner()

    r = runner.invoke(app, ["import", "--from-dir", str(src), "--yes"])
    assert r.exit_code == 0, r.output

    (src / "index.html").write_text("v2", encoding="utf-8")
    r1 = runner.invoke(app, ["import", "--from-dir", str(src), "--update", "site", "--yes"])
    assert r1.exit_code == 0, r1.output
    m1 = re.search(r"指纹：([0-9a-f]{12}) -> ([0-9a-f]{12})", r1.output)
    assert m1, r1.output

    r2 = runner.invoke(app, ["import", "--from-dir", str(src), "--update", "site", "--yes"])
    assert r2.exit_code == 0, r2.output
    m2 = re.search(r"内容未变化（指纹 ([0-9a-f]{12})）", r2.output)
    assert m2, r2.output
    assert m2.group(1) == m1.group(2)  # 跳过消息的新指纹 == 更新消息的新指纹


# ---- BUG-869：pending 实例的官方形态确认通道 -------------------------------


def _cli_workspace(monkeypatch, tmp_path: Path):
    from typer.testing import CliRunner

    from local_webpage_access.init_workspace import init_workspace

    root = tmp_path / "ws"
    init_workspace(root)
    monkeypatch.chdir(root)
    monkeypatch.setattr(
        "local_webpage_access.platform_support.require_supported_platform",
        lambda **kw: None,
    )
    return root, CliRunner()


def _import_pending_zip(tmp_path: Path) -> Path:
    return _make_zip(tmp_path / "mystery.zip", {"notes.txt": "hello"})


def test_bug869_configure_confirms_pending_shape_syncs_manifest_and_registry(
    monkeypatch, tmp_path: Path
) -> None:
    """configure --kind/--runtime：manifest 与 registry 一致，systemDeps 通道打开。"""
    from local_webpage_access.cli import app

    root, runner = _cli_workspace(monkeypatch, tmp_path)
    zip_path = _import_pending_zip(tmp_path)
    r = runner.invoke(app, ["import", str(zip_path), "--yes"])
    assert r.exit_code == 0, r.output
    iid = "mystery"
    assert "已导入实例：mystery" in r.output

    r = runner.invoke(app, ["configure", iid, "--kind", "node", "--runtime", "docker-compose"])
    assert r.exit_code == 0, r.output
    assert "已确认实例 mystery 形态：node/docker-compose" in r.output
    assert "建议下一步" in r.output

    ws = Workspace(root)
    manifest = InstanceManifest.load(ws.app_manifest_path(iid))
    assert manifest.kind == Kind.NODE
    assert manifest.runtime == Runtime.DOCKER_COMPOSE
    assert manifest.servingMode == ServingMode.CONTAINER
    assert manifest.status == Status.STOPPED  # pending → stopped（形态已确认）
    assert manifest.container is not None

    reg = Registry(ws.db_path)
    reg.open()
    try:
        row = reg.get_instance(iid)
        assert row is not None
        assert row["kind"] == "node"
        assert row["runtime"] == "docker-compose"
        assert row["status"] == "stopped"
        assert reg.get_container(iid) is not None
    finally:
        reg.close()

    # 此前因 registry 未同步会拒绝 systemDeps：确认后通道应打开
    r = runner.invoke(app, ["configure", iid, "--system-deps", "ffmpeg"])
    assert r.exit_code == 0, r.output
    assert "ffmpeg" in r.output
    assert InstanceManifest.load(ws.app_manifest_path(iid)).systemDeps == ["ffmpeg"]


def test_bug869_scan_does_not_override_confirmed_shape(monkeypatch, tmp_path: Path) -> None:
    """configure 确认过形态的实例：lwa scan 重扫（仍 pending）不得覆盖 kind/runtime。"""
    from local_webpage_access.cli import app

    root, runner = _cli_workspace(monkeypatch, tmp_path)
    zip_path = _import_pending_zip(tmp_path)
    r = runner.invoke(app, ["import", str(zip_path), "--yes"])
    assert r.exit_code == 0, r.output
    iid = "mystery"

    r = runner.invoke(app, ["configure", iid, "--kind", "node", "--runtime", "docker-compose"])
    assert r.exit_code == 0, r.output

    r = runner.invoke(app, ["scan", iid])
    assert r.exit_code == 0, r.output
    assert "保留既有形态" in r.output

    manifest = InstanceManifest.load(Workspace(root).app_manifest_path(iid))
    assert manifest.kind == Kind.NODE
    assert manifest.runtime == Runtime.DOCKER_COMPOSE
    assert manifest.status == Status.STOPPED


def test_bug869_configure_shape_validation(monkeypatch, tmp_path: Path) -> None:
    """取值闭集、成对使用、仅 pending 实例——非法输入一律 exit 2。"""
    from local_webpage_access.cli import app

    _, runner = _cli_workspace(monkeypatch, tmp_path)
    zip_path = _import_pending_zip(tmp_path)
    r = runner.invoke(app, ["import", str(zip_path), "--yes"])
    assert r.exit_code == 0, r.output
    iid = "mystery"

    # 非法 kind
    r = runner.invoke(app, ["configure", iid, "--kind", "java", "--runtime", "docker-compose"])
    assert r.exit_code == 2
    assert "--kind 取值须为" in r.output

    # 非法 runtime
    r = runner.invoke(app, ["configure", iid, "--kind", "node", "--runtime", "podman"])
    assert r.exit_code == 2
    assert "--runtime 取值须为" in r.output

    # 不成对
    r = runner.invoke(app, ["configure", iid, "--kind", "node"])
    assert r.exit_code == 2
    assert "须同时使用" in r.output

    # 与其他配置项组合
    r = runner.invoke(
        app, ["configure", iid, "--kind", "node", "--runtime", "docker-compose", "--system-deps", "ffmpeg"]
    )
    assert r.exit_code == 2
    assert "单独使用" in r.output

    # 非 pending 实例拒绝
    static_zip = _static_zip(tmp_path / "demo.zip", "v1")
    r = runner.invoke(app, ["import", str(static_zip), "--yes"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["configure", "demo", "--kind", "python", "--runtime", "docker-compose"])
    assert r.exit_code == 2
    assert "仅用于确认 pending 实例" in r.output


def test_bug891_confirm_container_shape_sets_nonroot_and_limits(
    monkeypatch, tmp_path: Path
) -> None:
    """BUG-891：pending 确认容器形态时补齐 runAsNonRoot=True 与
    resourceLimits（此前 None 会被当作 legacy root 实例告警，配额恒默认）。"""
    from local_webpage_access.cli import app

    root, runner = _cli_workspace(monkeypatch, tmp_path)
    zip_path = _import_pending_zip(tmp_path)
    r = runner.invoke(app, ["import", str(zip_path), "--yes"])
    assert r.exit_code == 0, r.output

    r = runner.invoke(app, ["configure", "mystery", "--kind", "node", "--runtime", "docker-compose"])
    assert r.exit_code == 0, r.output

    manifest = InstanceManifest.load(Workspace(root).app_manifest_path("mystery"))
    assert manifest.container is not None
    assert manifest.container.runAsNonRoot is True
    # pending 草稿 resourceProfile=tiny → 128m/0.25
    assert manifest.container.resourceLimits is not None
    assert manifest.container.resourceLimits.memory == "128m"
    assert manifest.container.resourceLimits.cpus == "0.25"


def test_bug891_confirm_shape_preserves_import_time_path_alias(
    monkeypatch, tmp_path: Path
) -> None:
    """BUG-891：pending 实例携带的路径别名（记于 static.routeMode/routeHost）
    在确认形态后必须保留——容器目标不再把别名抹成 routeMode=port。"""
    from local_webpage_access.cli import app

    root, runner = _cli_workspace(monkeypatch, tmp_path)
    zip_path = _import_pending_zip(tmp_path)
    r = runner.invoke(app, ["import", str(zip_path), "--yes"])
    assert r.exit_code == 0, r.output
    ws = Workspace(root)
    # pending 实例携带别名（如更新重扫从已部署别名实例退回 pending，或手工
    # 配置）：播种 static.routeMode/routeHost 模拟该状态
    mpath = ws.app_manifest_path("mystery")
    before = InstanceManifest.load(mpath)
    assert before.static is not None
    before.static.routeMode = "name"
    before.static.routeHost = "magic"
    before.desiredAlias = "magic"
    before.save(mpath)

    # 容器目标：别名进入 container.routeMode/routeHost
    r = runner.invoke(app, ["configure", "mystery", "--kind", "node", "--runtime", "docker-compose"])
    assert r.exit_code == 0, r.output
    manifest = InstanceManifest.load(ws.app_manifest_path("mystery"))
    assert manifest.container is not None
    assert manifest.container.routeMode == "name"
    assert manifest.container.routeHost == "magic"
    assert manifest.static is None


def test_bug891_confirm_static_shape_preserves_path_alias(
    monkeypatch, tmp_path: Path
) -> None:
    """BUG-891：静态目标同样保留别名（重写 static 配置不清空 routeHost）。"""
    from local_webpage_access.cli import app

    root, runner = _cli_workspace(monkeypatch, tmp_path)
    zip_path = _import_pending_zip(tmp_path)
    r = runner.invoke(app, ["import", str(zip_path), "--yes"])
    assert r.exit_code == 0, r.output
    ws = Workspace(root)
    mpath = ws.app_manifest_path("mystery")
    before = InstanceManifest.load(mpath)
    assert before.static is not None
    before.static.routeMode = "name"
    before.static.routeHost = "magic"
    before.save(mpath)

    r = runner.invoke(app, ["configure", "mystery", "--kind", "static", "--runtime", "shared-static"])
    assert r.exit_code == 0, r.output
    manifest = InstanceManifest.load(Workspace(root).app_manifest_path("mystery"))
    assert manifest.static is not None
    assert manifest.static.routeMode == "name"
    assert manifest.static.routeHost == "magic"
    assert manifest.container is None


# ---- merged from test_bug787_update_identity.py ----

def _make_zip__bug787_update_identity(zip_path: Path, files: dict[str, str]) -> Path:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for member, content in files.items():
            zf.writestr(member, content)
    return zip_path


def _container_zip__bug787_update_identity(path: Path, app_body: str) -> Path:
    return _make_zip__bug787_update_identity(
        path,
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": app_body},
    )


@pytest.fixture()
def importer__bug787_update_identity(workspace: Workspace, config, registry: Registry) -> Importer:
    return Importer(workspace, config, registry)


def _seed_deployed_container__bug787_update_identity(
    workspace: Workspace,
    registry: Registry,
    iid: str,
    *,
    with_fingerprints: bool = True,
) -> dict:
    """把已导入的容器实例伪装成「已部署且在跑」：身份/端口/生成物/基线落库。"""
    mpath = workspace.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    assert m.container is not None
    m.container.containerId = "old-container-id"
    m.container.imageId = "old-image"
    m.container.hostPort = 21001
    m.container.composePath = str(workspace.app_compose_path(iid))
    m.container.dockerfilePath = str(workspace.app_dockerfile_path(iid))
    docker_dir = workspace.app_docker(iid)
    docker_dir.mkdir(parents=True, exist_ok=True)
    workspace.app_compose_path(iid).write_text("services:\n  app:\n    image: old\n", encoding="utf-8")
    workspace.app_dockerfile_path(iid).write_text("FROM python:3.12\n", encoding="utf-8")
    workspace.app_env_path(iid).write_text("PORT=8000\n", encoding="utf-8")
    m.desiredState = DesiredState.RUNNING
    m.lastOperation = {"kind": "deploy", "status": "succeeded", "buildId": 1}
    baseline: dict | None = None
    if with_fingerprints:
        baseline = lifecycle._compute_deployment_fingerprints(workspace, m)
        m.deploymentFingerprints = baseline
    m.save(mpath)
    registry.upsert_from_manifest(m)
    return {"manifest_path": mpath, "baseline": baseline}


def test_update_preserves_container_identity_and_ops_state(
    importer__bug787_update_identity: Importer,
    workspace: Workspace,
    registry: Registry,
    tmp_path: Path,
) -> None:
    """update 后 containerId/imageId/hostPort/端口登记/指纹基线/lastOperation 全保留。"""
    iid = importer__bug787_update_identity.import_zip(_container_zip__bug787_update_identity(tmp_path / "api.zip", "app=1\n")).instance_id
    seeded = _seed_deployed_container__bug787_update_identity(workspace, registry, iid)
    baseline = seeded["baseline"]
    assert baseline is not None

    result = importer__bug787_update_identity.update_zip(_container_zip__bug787_update_identity(tmp_path / "api-v2.zip", "app=2\n"), iid)
    assert result.needs_rebuild is True

    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.container is not None
    assert reloaded.container.containerId == "old-container-id"
    assert reloaded.container.imageId == "old-image"
    assert reloaded.container.hostPort == 21001
    assert reloaded.deploymentFingerprints == baseline
    assert reloaded.lastOperation == {"kind": "deploy", "status": "succeeded", "buildId": 1}

    row = registry.get_container(iid)
    assert row is not None
    assert row.get("container_id") == "old-container-id"
    assert row.get("image_id") == "old-image"
    assert row.get("host_port") == 21001


def test_update_then_restart_fingerprint_decision_is_full_rebuild(
    importer__bug787_update_identity: Importer,
    workspace: Workspace,
    config,
    registry: Registry,
    tmp_path: Path,
) -> None:
    """S2-04：身份保留后 restart/start 的指纹决策不得误判「未变」。

    旧指纹基线（上次成功部署）对比按新 manifest 重渲染的生成物：
    sourceHash 必变 → full_rebuild，而不是对旧镜像走轻量 compose start。
    """
    iid = importer__bug787_update_identity.import_zip(_container_zip__bug787_update_identity(tmp_path / "api.zip", "app=1\n")).instance_id
    _seed_deployed_container__bug787_update_identity(workspace, registry, iid)
    importer__bug787_update_identity.update_zip(_container_zip__bug787_update_identity(tmp_path / "api-v2.zip", "app=2\n"), iid)

    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    action, changed = lifecycle._deployed_action(workspace, config, registry, iid, reloaded)
    assert action == "full_rebuild"
    assert "sourceHash" in changed


def test_update_then_rebuild_uses_build_first_transaction(
    importer__bug787_update_identity: Importer,
    workspace: Workspace,
    config,
    registry: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2-03：update 后的 rebuild 须走先建后换（build-first），不是首次部署。

    首次部署路径会先停旧容器再 build、不打 :prev 标签；先建后换则是
    build（旧容器仍在服务）→ 救数据 → down → up，并把旧镜像打 :prev。
    实案中正是身份丢失导致退化、构建失败时旧容器已被 down 且无回退。
    """
    from local_webpage_access import rebuild_txn

    iid = importer__bug787_update_identity.import_zip(_container_zip__bug787_update_identity(tmp_path / "api.zip", "app=1\n")).instance_id
    _seed_deployed_container__bug787_update_identity(workspace, registry, iid)
    importer__bug787_update_identity.update_zip(_container_zip__bug787_update_identity(tmp_path / "api-v2.zip", "app=2\n"), iid)

    order: list[str] = []
    tags: list[tuple[str, str]] = []
    rt = MagicMock(name="runtime")
    rt.is_running.return_value = True
    rt.image_id.return_value = "old-image"
    rt.container_id.return_value = "new-container"

    def _rec(name: str):
        def _call(*a, **k):
            order.append(name)

        return _call

    rt.build.side_effect = _rec("build")
    rt.down.side_effect = _rec("down")
    rt.up.side_effect = _rec("up")

    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock(return_value=rt))
    monkeypatch.setattr(rebuild_txn, "tag_image", lambda src, dst: tags.append((src, dst)))
    monkeypatch.setattr(
        "local_webpage_access.container_identity.ensure_non_root_identity_ready",
        lambda *a: None,
    )
    monkeypatch.setattr(
        hosting,
        "_rescue_container_data_before_rebuild",
        lambda *a, **k: order.append("rescue"),
    )
    monkeypatch.setattr(hosting, "generate_dockerfile", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_compose", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_env", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "_ensure_container_port", lambda *a, **k: (21001, False))
    monkeypatch.setattr(hosting, "_wait_for_http", lambda *a, **k: True)
    monkeypatch.setattr(
        hosting,
        "_evaluate_container_verification",
        lambda *a, **k: {
            "overall_status": "passed",
            "liveness_passed": True,
            "mandatory_all_passed": True,
            "optional_warnings": [],
            "probe_notes": [],
            "observed_capabilities": ["ui"],
        },
    )

    manifest = hosting.host_container(workspace, config, registry, iid)

    # 先建后换：build 在停机之前，旧镜像被打 :prev（首次部署路径二者都不成立）
    assert order == ["build", "rescue", "down", "up"]
    assert len(tags) == 1 and tags[0] == ("old-image", f"lwa-{iid}-app:prev")
    assert manifest.lastOperation is not None
    assert manifest.lastOperation["kind"] == "rebuild"


def test_update_backfills_fingerprint_baseline_for_legacy_instance(
    importer__bug787_update_identity: Importer,
    workspace: Workspace,
    registry: Registry,
    tmp_path: Path,
) -> None:
    """S2-04 之前部署的旧实例无指纹基线：update 后补记，身份保留不再假绿。"""
    iid = importer__bug787_update_identity.import_zip(_container_zip__bug787_update_identity(tmp_path / "api.zip", "app=1\n")).instance_id
    _seed_deployed_container__bug787_update_identity(workspace, registry, iid, with_fingerprints=False)

    importer__bug787_update_identity.update_zip(_container_zip__bug787_update_identity(tmp_path / "api-v2.zip", "app=2\n"), iid)

    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.deploymentFingerprints  # 基线已补记
    current = lifecycle._compute_deployment_fingerprints(workspace, reloaded)
    action, changed = lifecycle._fingerprint_change_action(
        reloaded.deploymentFingerprints, current
    )
    assert action == "full_rebuild"
    assert "sourceHash" in changed


def test_pending_instance_same_zip_rescans(
    importer__bug787_update_identity: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-787：pending（无部署计划）实例不被 zip 指纹未变短路，可借 update 重获扫描。"""
    zip_path = _make_zip__bug787_update_identity(tmp_path / "mystery.zip", {"notes.txt": "hello"})
    iid = importer__bug787_update_identity.import_zip(zip_path).instance_id
    assert InstanceManifest.load(workspace.app_manifest_path(iid)).status == Status.PENDING

    result = importer__bug787_update_identity.update_zip(zip_path, iid, restart=False)
    assert result.skipped is False
    assert result.detection is not None

    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.status == Status.PENDING
    assert (workspace.app_current(iid) / "notes.txt").is_file()


def test_pending_folder_instance_unchanged_rescans(
    importer__bug787_update_identity: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-787：folder 源 pending 实例源目录未变时同样不短路（重获扫描结果）。"""
    src = tmp_path / "mystery-site"
    src.mkdir()
    src.joinpath("notes.txt").write_text("hello", encoding="utf-8")

    iid = importer__bug787_update_identity.import_from_dir(src).instance_id
    assert InstanceManifest.load(workspace.app_manifest_path(iid)).status == Status.PENDING

    result = importer__bug787_update_identity.update_from_dir(iid, restart=False)
    assert result.skipped is False

    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.status == Status.PENDING
    assert reloaded.sourceKind == "folder"
    assert reloaded.sourceSyncHash is not None


def test_update_preserves_internal_port_when_scanner_guessed(
    importer__bug787_update_identity: Importer,
    workspace: Workspace,
    registry: Registry,
    tmp_path: Path,
) -> None:
    """BUG-788：internalPortGuessed（源码只读 process.env.PORT、无字面回退）时
    保留 manifest 既有 internalPort，不用兜底推断覆盖运维确认的端口。"""
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.models import Kind, Runtime, ServingMode
    from local_webpage_access.scanner import DetectionResult

    iid = importer__bug787_update_identity.import_zip(_container_zip__bug787_update_identity(tmp_path / "api.zip", "app=1\n")).instance_id
    _seed_deployed_container__bug787_update_identity(workspace, registry, iid)
    mpath = workspace.app_manifest_path(iid)
    old = InstanceManifest.load(mpath)
    assert old.container is not None
    old.container.internalPort = 17717
    old.save(mpath)

    base = dict(
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        form="backend-container",
        internalPort=3000,
    )
    guessed = apply_detection_to_manifest(
        old, DetectionResult(**base, internalPortGuessed=True), workspace
    )
    assert guessed.container is not None
    assert guessed.container.internalPort == 17717

    reliable = apply_detection_to_manifest(
        old, DetectionResult(**base, internalPortGuessed=False), workspace
    )
    assert reliable.container is not None
    assert reliable.container.internalPort == 3000


# ---- merged from test_bug746_756_stop_semantics.py ----

@pytest.fixture()
def deployed_container(workspace, registry):
    """已部署且在跑的容器实例（containerId/imageId 已落库）。"""
    workspace.ensure_app_dirs("demo")
    manifest = make_container_manifest("demo", status=Status.RUNNING)
    manifest.appPath = str(workspace.app_current("demo"))
    manifest.container.containerId = "old-container"
    manifest.container.imageId = "old-image"
    manifest.container.hostPort = 21001
    manifest.container.composePath = str(workspace.app_compose_path("demo"))
    manifest.container.dockerfilePath = str(workspace.app_dockerfile_path("demo"))
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    return manifest


# ---- stop_or_abort 单元语义 -------------------------------------------------


def test_stop_or_abort_not_running_is_success() -> None:
    """「本来就没在跑」视为成功：不执行停机命令。"""
    rt = MagicMock()
    rt.is_running.return_value = False
    hosting.stop_or_abort(rt, "demo", purpose="重建")
    rt.down.assert_not_called()
    rt.stop.assert_not_called()


def test_stop_or_abort_down_failure_raises_with_purpose() -> None:
    """停机失败抛 HostingError，文案写明「实例仍在运行，<purpose> 已中止」。"""
    rt = MagicMock()
    rt.is_running.return_value = True
    rt.down.side_effect = DockerError("compose down failed", instance_id="demo", action="down")
    with pytest.raises(HostingError, match="实例仍在运行，重建 已中止"):
        hosting.stop_or_abort(rt, "demo", purpose="重建")


def test_stop_or_abort_stop_variant_used_when_down_false() -> None:
    rt = MagicMock()
    rt.is_running.return_value = True
    hosting.stop_or_abort(rt, "demo", purpose="重启", down=False)
    rt.stop.assert_called_once_with("demo")
    rt.down.assert_not_called()


def test_stop_or_abort_query_failure_aborts() -> None:
    """运行状态查询失败不得当作「没在跑」——fail-safe 中止（BUG-429 语义）。"""
    rt = MagicMock()
    rt.is_running.side_effect = DockerError("docker daemon 不可达", instance_id="demo")
    with pytest.raises(HostingError, match="运行状态无法确认，重建 已中止"):
        hosting.stop_or_abort(rt, "demo", purpose="重建")
    rt.down.assert_not_called()


def test_stop_or_abort_only_if_running_false_attempts_when_stopped() -> None:
    """漂移修复/迁移：已停止但仍存在的旧容器也必须执行 down。"""
    rt = MagicMock()
    rt.is_running.return_value = False
    hosting.stop_or_abort(rt, "demo", purpose="迁移", only_if_running=False)
    rt.down.assert_called_once_with("demo")


# ---- test_51_54[down_fails] 翻转：重建停机失败即中止且身份完整 ---------------


def test_rebuild_down_failure_aborts_and_preserves_identity(
    workspace, registry, config, deployed_container, monkeypatch
) -> None:
    """BUG-746/#54：重建 down 失败 → HostingError 中止，不 build，manifest 身份不被清空。"""
    rt = MagicMock()
    order: list[str] = []
    rt.is_running.return_value = True

    def down(*args, **kwargs):
        order.append("down")
        raise DockerError("模拟 down 失败", instance_id="demo", action="down")

    def build(*args, **kwargs):
        order.append("build")
        raise DockerError("模拟 build 失败", instance_id="demo")

    rt.down.side_effect = down
    rt.build.side_effect = build
    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock(return_value=rt))
    monkeypatch.setattr(
        "local_webpage_access.container_identity.ensure_non_root_identity_ready", lambda *a: None
    )
    monkeypatch.setattr(hosting, "_rescue_container_data_before_rebuild", lambda *a: None)
    monkeypatch.setattr(hosting, "generate_dockerfile", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_compose", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_env", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "_ensure_container_port", lambda *a, **k: (21001, False))

    # S2-03：本组用例针对「先停后建」的停机语义，显式选用 stop-first 策略
    deployed_container.container.rebuildStrategy = "stop-first"
    deployed_container.save(workspace.app_manifest_path("demo"))
    with pytest.raises(HostingError, match="实例仍在运行，重建 已中止"):
        hosting.host_container(workspace, config, registry, "demo")

    assert order == ["down"]
    rt.build.assert_not_called()
    rt.up.assert_not_called()
    saved = hosting._load_manifest(workspace, "demo")
    assert saved.container is not None
    assert saved.container.containerId == "old-container"
    assert saved.container.imageId == "old-image"
    # 停机中止不算构建失败：实例保持操作前观测状态，不被标 FAILED
    assert registry.get_instance("demo")["status"] == Status.RUNNING.value


def test_rebuild_down_failure_finishes_build_row(
    workspace, registry, config, deployed_container, monkeypatch
) -> None:
    """停机中止时本轮 build 行如实收尾为 failed，不留 running 残行。"""
    rt = MagicMock()
    rt.is_running.return_value = True
    rt.down.side_effect = DockerError("模拟 down 失败", instance_id="demo", action="down")
    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock(return_value=rt))
    monkeypatch.setattr(
        "local_webpage_access.container_identity.ensure_non_root_identity_ready", lambda *a: None
    )
    monkeypatch.setattr(hosting, "_rescue_container_data_before_rebuild", lambda *a: None)

    # S2-03：本组用例针对「先停后建」的停机语义，显式选用 stop-first 策略
    deployed_container.container.rebuildStrategy = "stop-first"
    deployed_container.save(workspace.app_manifest_path("demo"))
    with pytest.raises(HostingError, match="实例仍在运行，重建 已中止"):
        hosting.host_container(workspace, config, registry, "demo")

    latest = registry.list_builds("demo", limit=1)
    assert latest and latest[0]["status"] == "failed"


# ---- test_n3 翻转：restart 停机失败直接报错，不再误报「已重启」 ---------------


def test_restart_stop_failure_aborts_without_start(
    workspace, registry, config, deployed_container, monkeypatch
) -> None:
    """BUG-756/N3：停机失败直接报错中止，start 不再执行。"""
    start = MagicMock(return_value=deployed_container)
    # 本用例断言停机失败中止，不测 Docker 版本。完整重建会先走
    # DockerRuntime.ensure_available()；runner 上的 Engine 28 会在停机语义之前
    # 抛出版本错误。
    monkeypatch.setattr(
        hosting.DockerRuntime,
        "ensure_available",
        classmethod(lambda cls: None),
    )
    monkeypatch.setattr(hosting, "stop_or_abort", MagicMock(side_effect=HostingError("停机失败")))
    monkeypatch.setattr(hosting, "start_container", start)
    monkeypatch.setattr(lifecycle, "_sync_alias_port", lambda *a, **k: None)
    monkeypatch.setattr(path_alias, "maybe_verify_alias_after_start", lambda *a, **k: False)

    with pytest.raises(HostingError, match="停机失败"):
        lifecycle.restart_instance(workspace, config, registry, "demo")
    start.assert_not_called()


def test_restart_not_running_still_restarts(
    workspace, registry, config, deployed_container, monkeypatch
) -> None:
    """「本来就没在跑」视为成功：停机命令不执行，restart 正常走轻量 start。"""
    # S2-04：已部署实例的生成物在盘上存在，否则 restart 会判为完整重建
    workspace.app_docker("demo").mkdir(parents=True, exist_ok=True)
    workspace.app_compose_path("demo").write_text("services: {}\n", encoding="utf-8")
    workspace.app_dockerfile_path("demo").write_text("FROM scratch\n", encoding="utf-8")
    rt = MagicMock()
    rt.is_running.return_value = False
    start = MagicMock(return_value=deployed_container)
    monkeypatch.setattr(
        "local_webpage_access.docker_runtime.DockerRuntime", MagicMock(return_value=rt)
    )
    monkeypatch.setattr(hosting, "start_container", start)
    monkeypatch.setattr(lifecycle, "_sync_alias_port", lambda *a, **k: None)
    monkeypatch.setattr(path_alias, "maybe_verify_alias_after_start", lambda *a, **k: False)

    out = lifecycle.restart_instance(workspace, config, registry, "demo")
    assert out is deployed_container
    rt.stop.assert_not_called()
    rt.down.assert_not_called()
    start.assert_called_once()


# ---- recreate（CHK-252）统一停机语义 -----------------------------------------


def test_recreate_stop_failure_aborts_and_preserves_identity(
    workspace, registry, config, deployed_container, monkeypatch
) -> None:
    """runtime recreate 停机失败 → HostingError 中止，manifest 身份不被清空。"""
    rt = MagicMock()
    rt.is_running.return_value = True
    rt.stop.side_effect = DockerError("模拟 stop 失败", instance_id="demo", action="stop")
    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock(return_value=rt))
    monkeypatch.setattr(hosting, "_can_recreate_container_without_rebuild", lambda *a: True)

    with pytest.raises(HostingError, match="实例仍在运行，runtime recreate 已中止"):
        hosting.recreate_container_runtime(workspace, config, registry, "demo")

    rt.up.assert_not_called()
    saved = hosting._load_manifest(workspace, "demo")
    assert saved.container is not None
    assert saved.container.containerId == "old-container"


# ---- 迁移（workspace_migrate）与 S1-05 停机安全门整合 --------------------------


class _DownFailsRuntime:
    """停机必失败、查询仍报告容器存活（down 失败现场）的替身。"""

    def __init__(self, workspace=None, registry=None) -> None:
        self.workspace = workspace
        self.registry = registry

    @classmethod
    def ensure_available(cls) -> None:
        return None

    def is_running(self, iid: str) -> bool:
        return True

    def down(self, iid: str, **kw):
        raise DockerError("模拟 down 失败", instance_id=iid, action="down")

    def container_id_strict(self, iid: str, *, all_containers: bool = False) -> str | None:
        return "old-container"  # S1-05 后置校验视角：容器仍在运行


def test_migrate_quiesce_down_failure_blocks(
    workspace, registry, config, deployed_container, monkeypatch
) -> None:
    """迁移停机 down 失败 → HostingError 记入 errors，S1-05 后置校验继续阻断（D6）。"""
    workspace.app_compose_path("demo").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _DownFailsRuntime)
    monkeypatch.setattr(lifecycle, "stop_instance_op", lambda *a, **k: None)
    monkeypatch.setattr("local_webpage_access.daemon.is_running", lambda *a, **k: False)
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda *a, **k: False)
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.is_gateway_running", lambda *a, **k: False
    )
    monkeypatch.setattr("local_webpage_access.autostart.disable", lambda *a, **k: True)
    monkeypatch.setattr("local_webpage_access.daemon.stop_daemon", lambda *a, **k: True)
    monkeypatch.setattr("local_webpage_access.manager_service.stop_manager", lambda *a, **k: True)
    monkeypatch.setattr("local_webpage_access.gateway_service.stop_gateway", lambda *a, **k: True)

    snapshot = workspace_migrate.MigrateSnapshot(restore_instance_ids=["demo"])
    result = workspace_migrate.quiesce_workspace(workspace, config, registry, snapshot)

    assert any("迁移 已中止" in e for e in result.errors)
    # S1-05 后置校验（BUG-764 严格查询）确认容器仍在运行 → 迁移必须中止
    assert any("demo" in f and "仍在运行" in f for f in result.failures)


# ---- merged from test_imp064_intent_decontamination.py ----

@pytest.fixture()
def ws(tmp_path: Path) -> Workspace:
    w = Workspace(tmp_path / "ws")
    w.ensure_workspace_dirs()
    return w


@pytest.fixture()
def cfg() -> Config:
    from local_webpage_access.config import PortPool

    return Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050))


# ---- 064.01：状态模型扩展 ----------------------------------------------------


def test_parse_legacy_state_without_failure_fields() -> None:
    """旧状态文件（无新字段）读默认值，不做 schema 迁移。"""
    data = {"enabled": True, "pid": 123, "started_at": "t"}
    assert parse_last_start_error(data) is None
    assert parse_consecutive_failures(data) == 0

    # 损坏字段容错
    bad = {
        "last_start_error": "not-a-dict",
        "consecutive_start_failures": "x",
    }
    assert parse_last_start_error(bad) is None
    assert parse_consecutive_failures(bad) == 0


def test_state_roundtrip_with_failure_fields(ws: Workspace) -> None:
    """失败观测写入 / 读回状态文件往返一致。"""
    from local_webpage_access.manager_service import ManagerState, read_state, write_state

    state = ManagerState(enabled=True, pid=None, host="0.0.0.0", port=17800)
    record_start_failure(state, "健康检查超时", source="update-restart")
    write_state(ws, state)

    loaded = read_state(ws)
    assert loaded is not None
    assert loaded.enabled is True
    assert loaded.consecutive_start_failures == 1
    assert loaded.last_start_error is not None
    assert loaded.last_start_error.message == "健康检查超时"
    assert loaded.last_start_error.source == "update-restart"
    # JSON 序列化包含两个观测字段
    raw = json.loads((ws.run / "manager.json").read_text(encoding="utf-8"))
    assert "last_start_error" in raw
    assert "consecutive_start_failures" in raw


def test_record_and_clear_start_failures() -> None:
    state = LastStartErrorHolder()
    record_start_failure(state, "失败 A")
    record_start_failure(state, "失败 B", source="reconcile")
    assert state.consecutive_start_failures == 2
    assert state.last_start_error.message == "失败 B"
    assert failure_note(state) is not None and "连续失败 2 次" in failure_note(state)
    clear_start_failures(state)
    assert state.consecutive_start_failures == 0
    assert state.last_start_error is None
    assert failure_note(state) is None


class LastStartErrorHolder:
    """最小状态对象（record/clear 只依赖两个字段）。"""

    def __init__(self) -> None:
        self.last_start_error: LastStartError | None = None
        self.consecutive_start_failures = 0


# ---- 064.04：熔断器（纯函数）-------------------------------------------------


def _state_with_failures(count: int, at: str, source: str = "reconcile") -> LastStartErrorHolder:
    s = LastStartErrorHolder()
    s.consecutive_start_failures = count
    s.last_start_error = LastStartError(message="启动失败", at=at, source=source)
    return s


def test_circuit_opens_at_threshold_within_window() -> None:
    """连续 ≥3 次且 24h 内 → 熔断。"""
    import time

    now = time.time()
    assert start_failure_circuit_open(_state_with_failures(3, _iso(now))) is True
    assert start_failure_circuit_open(_state_with_failures(5, _iso(now))) is True
    # 阈值之下不熔断
    assert start_failure_circuit_open(_state_with_failures(2, _iso(now))) is False


def test_circuit_cools_down_after_window() -> None:
    """最近一次失败距今 >24h → 放行再试一次（计数保留）。"""
    import time

    now = time.time()
    old = now - 24 * 3600 - 60
    assert start_failure_circuit_open(_state_with_failures(3, _iso(old))) is False
    # 窗口边缘（恰好 24h 内）仍熔断
    assert start_failure_circuit_open(_state_with_failures(3, _iso(now - 3600))) is True


def test_circuit_no_failure_record_never_opens() -> None:
    s = LastStartErrorHolder()
    s.consecutive_start_failures = 10  # 计数但无 last_error（异常现场）
    assert start_failure_circuit_open(s) is False


def _iso(ts: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


# ---- 064.02/03/06：三服务行为 ----------------------------------------------


def test_manager_start_failure_keeps_intent_and_records(
    ws: Workspace, cfg: Config, monkeypatch
) -> None:
    """验收：start 失败（健康超时）→ enabled=true + lastStartError + pid 已清。"""
    import local_webpage_access.manager_service as ms

    monkeypatch.setattr(ms, "_spawn_manager", lambda ws_: 424242)
    monkeypatch.setattr(ms, "_wait_for_health", lambda config, **kw: False)
    monkeypatch.setattr(ms, "is_pid_alive", lambda pid: False)
    monkeypatch.setattr(ms, "maybe_start_gateway", lambda *a, **k: None)
    # 隔离本机可能运行的真实 manager/端口占用
    monkeypatch.setattr(ms, "health_matches_workspace", lambda *a, **k: False)
    monkeypatch.setattr(ms, "health_ok", lambda *a, **k: False)

    from local_webpage_access.errors import LifecycleError

    with pytest.raises(LifecycleError):
        ms.start_manager(ws, cfg)

    state = ms.read_state(ws)
    assert state is not None
    assert state.enabled is True  # 意图未被污染
    assert state.pid is None  # pid 已清
    assert state.last_start_error is not None
    assert "健康检查超时" in state.last_start_error.message
    assert state.consecutive_start_failures == 1

    # 第二次失败 → 计数累积
    with pytest.raises(LifecycleError):
        ms.start_manager(ws, cfg)
    state = ms.read_state(ws)
    assert state is not None
    assert state.consecutive_start_failures == 2
    assert state.enabled is True


def test_manager_early_exit_clears_failure_count(
    ws: Workspace, cfg: Config, monkeypatch
) -> None:
    """验收（规则 10）：已在运行早退清零 consecutiveStartFailures。"""
    import local_webpage_access.manager_service as ms

    ms.write_state(
        ws,
        ms.ManagerState(
            enabled=True,
            pid=777,
            host="0.0.0.0",
            port=cfg.managerPort,
        ),
    )
    state = ms.read_state(ws)
    assert state is not None
    record_start_failure(state, "旧失败")
    ms.write_state(ws, state)

    monkeypatch.setattr(ms, "is_running", lambda ws_, cfg_: True)
    assert ms.start_manager(ws, cfg) == 777
    state = ms.read_state(ws)
    assert state is not None
    assert state.consecutive_start_failures == 0
    assert state.last_start_error is None


def test_manager_off_resets_failures(ws: Workspace, cfg: Config, monkeypatch) -> None:
    """验收（规则 3/064.06）：用户级 off 写 enabled=False 并重置失败记录。"""
    import local_webpage_access.manager_service as ms

    state = ms.ManagerState(enabled=True, pid=None, host="0.0.0.0", port=cfg.managerPort)
    record_start_failure(state, "失败")
    ms.write_state(ws, state)

    assert ms.stop_manager(ws) is True
    state = ms.read_state(ws)
    assert state is not None
    assert state.enabled is False
    assert state.consecutive_start_failures == 0
    assert state.last_start_error is None


def test_stop_manager_internal_keeps_intent(ws: Workspace, cfg: Config, monkeypatch) -> None:
    """验收（064.03）：内部停止只清 pid，不改 enabled、不重置失败记录。"""
    import local_webpage_access.manager_service as ms

    state = ms.ManagerState(enabled=True, pid=None, host="0.0.0.0", port=cfg.managerPort)
    record_start_failure(state, "失败")
    ms.write_state(ws, state)

    monkeypatch.setattr(ms, "find_listening_pid", lambda port: None)
    monkeypatch.setattr(
        ms,
        "health_matches_workspace",
        lambda *a, **k: False,
    )
    assert ms.stop_manager_internal(ws) is True
    state = ms.read_state(ws)
    assert state is not None
    assert state.enabled is True  # 意图保持
    assert state.consecutive_start_failures == 1  # 失败记录保持（由 start 成败决定）
    assert state.pid is None


def test_gateway_residual_online_does_not_flip_intent(
    ws: Workspace, cfg: Config, monkeypatch
) -> None:
    """验收（规则 9）：enabled=False 且 Caddy 在线 → 残留进程，不把意图翻回 True。"""
    import local_webpage_access.gateway_service as gs
    import local_webpage_access.static_gateway as sg

    monkeypatch.setattr(sg.StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(gs, "is_gateway_running", lambda ws_, cfg_: True)
    monkeypatch.setattr(gs, "_read_caddy_pid", lambda gw: 999)
    monkeypatch.setattr(sg.StaticGateway, "write_main_config", lambda self: None)
    monkeypatch.setattr(sg.StaticGateway, "stop_all_builtin", lambda self: [])
    monkeypatch.setattr(sg.StaticGateway, "reload_all", lambda self: None)
    monkeypatch.setattr(gs, "_post_switch_finalize", lambda *a, **k: None)
    monkeypatch.setattr(gs, "_refresh_gateway_capability", lambda *a, **k: None)

    gs.write_state(ws, gs.GatewayState(enabled=False, pid=None))
    gs.start_gateway(ws, cfg)

    state = gs.read_state(ws)
    assert state is not None
    assert state.enabled is False  # 残留进程不翻意图


def test_gateway_off_then_manager_on_does_not_relink(
    ws: Workspace, cfg: Config, monkeypatch
) -> None:
    """验收：`gateway off` 后 `manager on` 联动不把 gateway 翻回 True。"""
    import local_webpage_access.gateway_service as gs
    import local_webpage_access.static_gateway as sg

    monkeypatch.setattr(sg.StaticGateway, "detect_backend", lambda self: "caddy")
    gs.write_state(ws, gs.GatewayState(enabled=False))
    # 状态文件缺失（从未 on）同样跳过
    (ws.run / "gateway.json").unlink()

    started: list[str] = []
    monkeypatch.setattr(gs, "start_gateway", lambda *a, **k: started.append("x") or 0)
    assert gs.maybe_start_gateway(ws, cfg) is None
    assert started == []


def test_manager_subprocess_exit_keeps_intent(ws: Workspace, cfg: Config, monkeypatch) -> None:
    """验收（064.03b）：run_service_main 的 finally 只清 pid，不写 enabled=False。"""
    import local_webpage_access.manager_service as ms

    # S2-08：run_service_main 会 set_op_source("manager") 直写 os.environ；
    # delenv 快照使 teardown 清掉该污染，避免影响后续依赖默认 cli 来源的用例。
    monkeypatch.delenv("LWA_OP_SOURCE", raising=False)
    # 构造最小可运行现场
    from local_webpage_access.config import example_config_text

    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    monkeypatch.setattr(
        "local_webpage_access.platform_support.require_supported_platform", lambda: None
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_api.run_manager", lambda workspace, config: None
    )

    # 预置「监督器在管」状态：enabled=True + 旧 pid（非本进程）
    ms.write_state(
        ws,
        ms.ManagerState(enabled=True, pid=999999, host="127.0.0.1", port=cfg.managerPort),
    )

    argv = sys.argv
    try:
        sys.argv = ["lwa-manager", "--workspace", str(ws.root)]
        rc = ms.run_service_main()
    finally:
        sys.argv = argv
    assert rc == 0

    state = ms.read_state(ws)
    assert state is not None
    assert state.enabled is True  # SIGTERM/正常退出不翻意图
    assert state.pid is None  # 观测已清


def test_gateway_foreground_exit_keeps_intent(ws: Workspace, monkeypatch) -> None:
    """验收（064.03b）：前台监管退出走内部停止，enabled 保持 true、pid 已清。"""
    import local_webpage_access.gateway_service as gs
    import threading

    cfg = Config(staticGateway="caddy")
    monkeypatch.setattr(gs, "start_gateway", lambda *a, **k: 4242)
    monkeypatch.setattr(gs, "is_gateway_running", lambda *a, **k: True)
    monkeypatch.setattr(gs, "_refresh_gateway_capability", lambda *a, **k: None)

    # 真实 stop_gateway_internal：patch StaticGateway.caddy_stop → True
    import local_webpage_access.static_gateway as sg

    monkeypatch.setattr(sg.StaticGateway, "caddy_stop", lambda self: True)
    gs.write_state(ws, gs.GatewayState(enabled=True, pid=4242))

    real_event = threading.Event

    class _ImmediateStop(real_event):
        def wait(self, timeout=None):  # noqa: ANN001
            return True

    monkeypatch.setattr(threading, "Event", _ImmediateStop)
    assert gs.run_gateway_foreground(ws, cfg, poll_interval=0.01) == 0

    state = gs.read_state(ws)
    assert state is not None
    assert state.enabled is True  # 前台退出不翻意图
    assert state.pid is None


# ---- 064.04：updater 熔断 ----------------------------------------------------


def test_update_reconcile_blocked_by_circuit(ws: Workspace, cfg: Config, monkeypatch) -> None:
    """验收：连续 3 次 reconcile 拉起失败（24h 内）→ update 跳过自动拉起并明示。"""
    import local_webpage_access.manager_service as ms
    import local_webpage_access.updater as upd

    # enabled=true、未运行、连续失败 3 次（最近一次刚刚）
    state = ms.ManagerState(enabled=True, pid=None, host="0.0.0.0", port=cfg.managerPort)
    for _ in range(3):
        record_start_failure(state, "健康检查超时", source="reconcile")
    ms.write_state(ws, state)

    monkeypatch.setattr(ms, "is_running", lambda ws_, cfg_: False)
    started: list[int] = []
    monkeypatch.setattr(
        ms, "start_manager", lambda ws_, cfg_, **kw: started.append(1) or 1
    )
    from tests.scripts.test_service_intent import _NoUnitBackend  # noqa: PLC0415
    from local_webpage_access import autostart as asm

    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: _NoUnitBackend())

    info = upd.restart_manager(ws, cfg)
    assert info.get("circuitBlocked") is True
    assert "熔断" in info["message"]
    assert "lwa manager on" in info["message"]
    assert started == []  # 未自动拉起


def test_update_reconcile_allowed_after_cooldown(ws: Workspace, cfg: Config, monkeypatch) -> None:
    """验收：冷却过期（>24h）允许再试一次。"""
    import time
    from datetime import datetime, timezone

    import local_webpage_access.manager_service as ms
    import local_webpage_access.updater as upd

    old_at = datetime.fromtimestamp(
        time.time() - 24 * 3600 - 300, tz=timezone.utc
    ).isoformat()
    state = ms.ManagerState(enabled=True, pid=None, host="0.0.0.0", port=cfg.managerPort)
    state.consecutive_start_failures = 3
    state.last_start_error = LastStartError(
        message="旧失败", at=old_at, source="reconcile"
    )
    ms.write_state(ws, state)

    monkeypatch.setattr(ms, "is_running", lambda ws_, cfg_: False)
    monkeypatch.setattr(
        upd, "verify_manager_version", lambda cfg_, **kw: (True, "Vtest")
    )
    monkeypatch.setattr(ms, "start_manager", lambda ws_, cfg_, **kw: 1234)
    from tests.scripts.test_service_intent import _NoUnitBackend  # noqa: PLC0415
    from local_webpage_access import autostart as asm

    monkeypatch.setattr(asm, "select_backend", lambda *a, **k: _NoUnitBackend())

    info = upd.restart_manager(ws, cfg)
    assert info.get("unexpectedDown") is True
    assert "已恢复" in info["message"]


def test_manual_on_not_blocked_by_circuit(ws: Workspace, cfg: Config, monkeypatch) -> None:
    """验收：熔断不挡手动 `lwa manager on`（熔断只在 updater reconcile 层）。"""
    import local_webpage_access.manager_service as ms

    state = ms.ManagerState(enabled=True, pid=None, host="0.0.0.0", port=cfg.managerPort)
    for _ in range(5):
        record_start_failure(state, "失败", source="reconcile")
    ms.write_state(ws, state)

    monkeypatch.setattr(ms, "_spawn_manager", lambda ws_: 555)
    monkeypatch.setattr(ms, "_wait_for_health", lambda config, **kw: True)
    monkeypatch.setattr(ms, "maybe_start_gateway", lambda *a, **k: None)
    monkeypatch.setattr(ms, "health_matches_workspace", lambda *a, **k: False)
    monkeypatch.setattr(ms, "health_ok", lambda *a, **k: False)

    # 手动 on：start_manager 本身无熔断判定
    assert ms.start_manager(ws, cfg) == 555
    state = ms.read_state(ws)
    assert state is not None
    # 手动 on 成功清零（熔断解除）
    assert state.consecutive_start_failures == 0


# ---- 064.05：doctor 消费 -----------------------------------------------------


def test_doctor_fail_includes_last_start_error(ws: Workspace, cfg: Config) -> None:
    """验收：enabled=true 未运行 → FAIL 文案含上次失败原因。"""
    import local_webpage_access.manager_service as ms
    from local_webpage_access.doctor import check_service_runtime_state

    state = ms.ManagerState(enabled=True, pid=None, host="0.0.0.0", port=cfg.managerPort)
    record_start_failure(state, "健康检查超时（port=17800）", source="update-restart")
    ms.write_state(ws, state)

    result = check_service_runtime_state(ws, cfg)
    assert result.status == "fail"
    assert "健康检查超时" in result.message
    assert "上次启动失败" in result.detail


def test_doctor_fail_marks_circuit(ws: Workspace, cfg: Config) -> None:
    """验收：熔断状态在 doctor FAIL 中明示。"""
    import local_webpage_access.manager_service as ms
    from local_webpage_access.doctor import check_service_runtime_state

    state = ms.ManagerState(enabled=True, pid=None, host="0.0.0.0", port=cfg.managerPort)
    for _ in range(3):
        record_start_failure(state, "反复失败", source="reconcile")
    ms.write_state(ws, state)

    result = check_service_runtime_state(ws, cfg)
    assert result.status == "fail"
    assert "熔断" in result.message


def test_doctor_pass_when_user_off(ws: Workspace, cfg: Config) -> None:
    """验收：用户主动 off →「已按意图停用」PASS（去污染后语义真实）。"""
    from local_webpage_access.doctor import check_service_runtime_state

    result = check_service_runtime_state(ws, cfg)
    assert result.status == "ok"
    assert "已按意图停用" in result.detail


# ---- 064.05：status 透出 -----------------------------------------------------


def test_status_exposes_failure_fields(ws: Workspace, cfg: Config) -> None:
    """验收：status 摘要透出 lastStartError / consecutiveStartFailures。"""
    import local_webpage_access.daemon as dm
    import local_webpage_access.manager_service as ms

    state = ms.ManagerState(enabled=True, pid=None, host="0.0.0.0", port=cfg.managerPort)
    record_start_failure(state, "失败原因 X", source="manual")
    ms.write_state(ws, state)

    status = ms.manager_status(ws, cfg)
    assert status["consecutiveStartFailures"] == 1
    assert status["lastStartError"] is not None
    assert status["lastStartError"]["message"] == "失败原因 X"
    assert "失败原因 X" in (status["lastStartErrorNote"] or "")

    # daemon 无失败 → 零值
    dstatus = dm.daemon_status(ws)
    assert dstatus["consecutiveStartFailures"] == 0
    assert dstatus["lastStartError"] is None


# ---- merged from test_chk245_review_fixes.py ----

# ---- 安全审计（组 7）----------------------------------------------------------


class TestSecurityAudit:
    def test_add_remote_url_detects_uppercase_scheme(self) -> None:
        """评审-组7：`ADD HTTPS://…` 此前绕过 critical 检测。"""
        from local_webpage_access.security import audit_dockerfile

        findings = audit_dockerfile("ADD HTTPS://EVIL.EXAMPLE/x.tar /app\n")
        kinds = {f.code for f in findings}
        assert "add_remote_url" in kinds

    def test_dollar_var_relative_bind_source_flagged(self) -> None:
        """评审-组7：`./${HOME}` 相对路径内嵌变量按不可展开处理（敏感命中 critical）。"""
        import yaml

        from local_webpage_access.security import audit_compose

        compose_text = yaml.safe_dump(
            {"services": {"app": {"image": "demo:latest", "volumes": ["./${HOME}/:/app/host"]}}}
        )
        findings = audit_compose(compose_text)
        kinds = {f.code for f in findings}
        # BUG-184 语义：${HOME} 非路径片段命中 → warn（不静默按命名卷放行）。
        # 修复前 `./${HOME}` 前缀带 ./ 连 warn 都没有。
        assert "unexpected_host_mount" in kinds


# ---- 数据层（组 7）------------------------------------------------------------


class TestDataLayer:
    def test_instance_id_rejects_trailing_newline(self) -> None:
        """评审-组7：`$` 接受结尾换行，`abc\\n` 可生成带换行的目录名。"""
        from local_webpage_access.errors import LwaError
        from local_webpage_access.paths import validate_instance_id

        with pytest.raises(LwaError):
            validate_instance_id("abc\n")

    def test_manifest_save_atomic_no_tmp_leftover(self, tmp_path: Path) -> None:
        """评审-组7：save 走临时文件 + os.replace，不留 .json.tmp。"""
        from local_webpage_access.models import InstanceManifest, Kind, Runtime, ServingMode

        manifest = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
        )
        path = tmp_path / "local-web.json"
        manifest.save(path)
        manifest.save(path)  # 二次保存同样原子
        assert path.is_file()
        assert not (tmp_path / "local-web.json.tmp").exists()
        assert InstanceManifest.load(path).id == "demo"


# ---- 版本门禁（组 6）----------------------------------------------------------


class TestVersionGate:
    def test_prerelease_not_ge_release(self) -> None:
        """评审-组6：semver 预发布小于同号正式版，最低版本门禁不再放行。"""
        from local_webpage_access.version_requirements import version_ge

        assert version_ge("2.40.2-rc1", "2.40.2") is False
        assert version_ge("1.0.0-alpha", "1.0.0") is False
        assert version_ge("2.40.2", "2.40.2") is True
        assert version_ge("2.40.3", "2.40.2") is True
        assert version_ge("2.41.0-rc1", "2.40.2") is True  # 主版本更高仍放行


# ---- daemon（组 4）------------------------------------------------------------
# API 布尔字段校验见 test_manager_api.py::test_body_bool_strict_rejects_non_bool。


class TestDaemonStable:
    def test_future_mtime_treated_as_stable(self, tmp_path: Path) -> None:
        """评审-组4：mtime 在未来（cp -p / 时钟偏移）不再永久"未稳定"。"""
        import os
        import time

        from local_webpage_access.daemon import is_file_stable

        f = tmp_path / "x.zip"
        f.write_bytes(b"data")
        future = time.time() + 3600
        os.utime(f, (future, future))
        prev_st, prev = is_file_stable(f, None)
        stable, _ = is_file_stable(f, prev)
        assert stable is True


# ---- doctor（组 5）------------------------------------------------------------


class TestDoctorFixes:
    def test_default_runner_maps_oserror_to_127(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """评审-组5：可执行文件存在但不可执行时不再炸穿 run_doctor。"""
        import subprocess

        from local_webpage_access import doctor

        def raise_perm(cmd, **kwargs):  # noqa: ANN001, ANN003
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(doctor.subprocess, "run", raise_perm)
        result = doctor._default_runner(["git", "--version"])
        assert result.returncode == 127
        assert isinstance(result, subprocess.CompletedProcess)


# ---- pageviews（组 8）---------------------------------------------------------


class TestPageviewsFixes:
    def test_copytruncate_resets_cursor(self, tmp_path: Path) -> None:
        """评审-组8：无归档原地截断后游标重置，新内容不再永久漏计。"""
        from local_webpage_access.pageviews import PageviewStore, _read_new_lines

        store = PageviewStore(tmp_path / "pv.db")
        log = tmp_path / "gateway.log"
        log.write_text("l1\nl2\nl3\n", encoding="utf-8")
        cursor_key = "builtin:demo:gateway"
        store.set_cursor(cursor_key, log.stat().st_size, "")

        # 模拟 copytruncate：文件被截断后写入了新内容（总大小小于旧游标）
        log.write_text("n1\n", encoding="utf-8")
        batch = _read_new_lines(log, cursor_key, store)
        assert "n1" in batch.lines
        assert batch.next_offset == log.stat().st_size

    def test_ts_string_rfc3339_parsed(self) -> None:
        """评审-组8：字符串时间戳不再一律回退 now_iso（分桶漂移）。"""
        from local_webpage_access.pageviews import _parse_ts_string

        assert _parse_ts_string("2026-08-19T10:00:00Z").startswith("2026-08-19")
        assert _parse_ts_string("1760000000") is not None
        assert _parse_ts_string("garbage") is None


# ---- autostart（组 5）---------------------------------------------------------


class TestAutostartUnescape:
    def test_systemd_args_unescape_percent(self) -> None:
        """评审-组5：读侧还原写侧的 %% 转义，含 % 路径不再误报 FAIL。"""
        from local_webpage_access.autostart import _unescape_systemd_args

        assert _unescape_systemd_args(["--workspace", "/root/ws%%prod"]) == [
            "--workspace",
            "/root/ws%prod",
        ]


# ---- stats（组 8）-------------------------------------------------------------


class TestStatsParse:
    def test_parse_size_malformed_number_returns_none(self) -> None:
        """评审-组8：`1.5.2MiB` 不再抛 ValueError。"""
        from local_webpage_access.stats import _parse_size

        assert _parse_size("1.5.2MiB") is None
        assert _parse_size("12.5MiB") == int(12.5 * 1024 * 1024)


# ---- 迁移（组 6）--------------------------------------------------------------


class TestMigrateFixes:
    def _manifest(self, tmp_path: Path, app_path: str) -> Path:
        payload = {
            "schemaVersion": 1,
            "id": "demo",
            "name": "Demo",
            "version": "1",
            "kind": "static",
            "runtime": "shared-static",
            "servingMode": "shared-static",
            "appPath": app_path,
        }
        p = tmp_path / "local-web.json"
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return p

    def test_rewrite_manifest_paths_reports_real_change(self, tmp_path: Path) -> None:
        """评审-组6：返回真实变更标志；未变化不再无谓重写。"""
        from local_webpage_access.workspace_migrate import rewrite_manifest_paths

        old, new = "/srv/lwa", "/srv/lwa2"
        p = self._manifest(tmp_path, f"{old}/apps/demo/current")
        assert rewrite_manifest_paths(p, old, new) is True
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["appPath"] == f"{new}/apps/demo/current"
        # 幂等重跑：无变化 → False
        assert rewrite_manifest_paths(p, old, new) is False
        assert rewrite_manifest_paths(p, new, new) is False


# ---- merged from test_chk252_batch3.py ----

def test_fingerprint_change_action_runtime_only() -> None:
    from local_webpage_access.lifecycle import _fingerprint_change_action

    stored = {
        "sourceHash": "a",
        "planHash": "b",
        "buildConfigHash": "build1",
        "runtimeConfigHash": "run1",
        "configHash": "c",
        "imageId": "d",
    }
    current = dict(stored)
    current["runtimeConfigHash"] = "run2"
    action, fields = _fingerprint_change_action(stored, current)
    assert action == "runtime_recreate"
    assert fields == ["runtimeConfigHash"]


def test_fingerprint_change_action_build_change() -> None:
    from local_webpage_access.lifecycle import _fingerprint_change_action

    stored = {
        "sourceHash": "a",
        "planHash": "b",
        "buildConfigHash": "build1",
        "runtimeConfigHash": "run1",
        "configHash": "c",
        "imageId": "d",
    }
    current = dict(stored)
    current["buildConfigHash"] = "build2"
    action, fields = _fingerprint_change_action(stored, current)
    assert action == "full_rebuild"
    assert "buildConfigHash" in fields


def test_compute_deployment_fingerprints_includes_split_hashes() -> None:
    from local_webpage_access.lifecycle import _compute_deployment_fingerprints

    manifest = InstanceManifest(
        id="fp",
        name="fp",
        version="1",
        kind=Kind.PYTHON,
        stack=[],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.STOPPED,
        desiredState=DesiredState.STOPPED,
        container=ContainerConfig(
            projectName="lwa-fp",
            composePath="/tmp/compose.yaml",
            dockerfilePath="/tmp/Dockerfile",
            hostPort=18080,
            internalPort=8000,
        ),
    )
    ws = MagicMock()
    ws.app_env_path = MagicMock(return_value=Path("/tmp/nonexistent.env"))
    fps = _compute_deployment_fingerprints(ws, manifest)
    assert "buildConfigHash" in fps
    assert "runtimeConfigHash" in fps


def test_system_deps_change_build_config_hash(tmp_path: Path) -> None:
    from local_webpage_access.lifecycle import _compute_build_config_fingerprint

    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.13-slim\n", encoding="utf-8")
    empty = _compute_build_config_fingerprint(dockerfile)
    with_ffmpeg = _compute_build_config_fingerprint(dockerfile, system_deps=["ffmpeg"])
    with_both = _compute_build_config_fingerprint(
        dockerfile, system_deps=["ffmpeg", "libzbar0"]
    )
    assert empty != with_ffmpeg
    assert with_ffmpeg != with_both
    assert empty == _compute_build_config_fingerprint(dockerfile, system_deps=[])


def _minimal_container() -> ContainerConfig:
    return ContainerConfig(
        projectName="lwa-test",
        composePath="/tmp/compose.yaml",
        dockerfilePath="/tmp/Dockerfile",
        hostPort=18080,
        internalPort=8000,
    )


def test_discovered_probe_not_mandatory_by_default() -> None:
    manifest = InstanceManifest(
        id="probe",
        name="probe",
        version="1",
        kind=Kind.PYTHON,
        stack=[],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.STOPPED,
        desiredState=DesiredState.STOPPED,
        container=_minimal_container(),
        capabilityContract={
            "requiredProbes": [
                {
                    "path": "/health",
                    "method": "GET",
                    "expectedStatus": 200,
                    "isMandatory": True,
                    "source": "discovered",
                }
            ]
        },
    )
    contract = effective_capability_contract(manifest)
    assert contract.requiredProbes[0].isMandatory is False


def test_user_probe_is_mandatory() -> None:
    manifest = InstanceManifest(
        id="probe2",
        name="probe2",
        version="1",
        kind=Kind.PYTHON,
        stack=[],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.STOPPED,
        desiredState=DesiredState.STOPPED,
        container=_minimal_container(),
        verificationOverrides={
            "probes": [{"path": "/ready", "expectedStatus": 200}],
        },
    )
    contract = effective_capability_contract(manifest)
    assert any(p.path == "/ready" and p.isMandatory for p in contract.requiredProbes)


def test_verify_alias_live_rejects_html_for_js(
    config, monkeypatch
) -> None:
    from local_webpage_access import path_alias

    html = '<script src="/demo/assets/app.js"></script>'

    def fake_probe(url, *, timeout=3.0, ssl_context=None):  # W08：探活签名新增 ssl_context
        if url.endswith("/demo/"):
            return True, 200, "text/html", ("<!doctype html>" + html).encode()
        if "app.js" in url:
            return True, 200, "text/html", b"<!doctype html><html></html>"
        return True, 200, "application/javascript", b"console.log(1)"

    monkeypatch.setattr(path_alias, "_http_probe_alias_resource", fake_probe)
    config.staticGatewayPort = 8080
    with pytest.raises(RecognitionError, match="HTML 而非静态文件"):
        verify_alias_live(config, "demo", entry_html=html, instance_id="x")


def test_set_alias_skip_compat_check_skips_live_verify(
    workspace, registry, config, monkeypatch
) -> None:
    from local_webpage_access import path_alias

    workspace.ensure_app_dirs("alias-skip")
    (workspace.app_current("alias-skip") / "index.html").write_text(
        '<script src="./assets/app.js"></script>'
    )
    manifest = InstanceManifest(
        id="alias-skip",
        name="alias-skip",
        version="1",
        kind=Kind.STATIC,
        stack=[],
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(hostPort=21100, enabled=True),
    )
    manifest.save(workspace.app_manifest_path("alias-skip"))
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
        lambda **kwargs: '<script src="./assets/app.js"></script>',
    )
    live_called = {"n": 0}

    def boom(*args, **kwargs):
        live_called["n"] += 1
        raise RecognitionError("should not run")

    monkeypatch.setattr(path_alias, "verify_alias_live", boom)

    result = set_instance_path_alias(
        workspace,
        config,
        registry,
        "alias-skip",
        "my-slug",
        skip_compat_check=True,
    )
    assert live_called["n"] == 0
    assert result.compat_check_skipped is True
    reloaded = InstanceManifest.load(workspace.app_manifest_path("alias-skip"))
    assert reloaded.static is not None
    assert reloaded.static.routeHost == "my-slug"


def test_verification_overrides_roundtrip() -> None:
    manifest = InstanceManifest(
        id="ov",
        name="ov",
        version="1",
        kind=Kind.PYTHON,
        stack=[],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.STOPPED,
        desiredState=DesiredState.STOPPED,
        container=_minimal_container(),
    )
    set_verification_overrides(
        manifest,
        {"disableAutoProbes": True, "probes": [{"path": "/health", "expectedStatus": 204}]},
    )
    ov = get_verification_overrides(manifest)
    assert ov["disableAutoProbes"] is True
    assert ov["probes"][0]["path"] == "/health"


def test_recreate_container_runtime_force_recreate(
    workspace, registry, config, monkeypatch
) -> None:
    from local_webpage_access import hosting

    workspace.ensure_app_dirs("recreate")
    compose = workspace.app_compose_path("recreate")
    env = workspace.app_env_path("recreate")
    compose.write_text("services: {}\n")
    env.write_text("FOO=bar\n")

    manifest = InstanceManifest(
        id="recreate",
        name="recreate",
        version="1",
        kind=Kind.PYTHON,
        stack=[],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName="lwa-recreate",
            composePath=str(compose),
            dockerfilePath=str(workspace.app_dockerfile_path("recreate")),
            hostPort=21101,
            internalPort=8000,
            containerId="cid-old",
            imageId="sha256:old",
        ),
    )
    manifest.save(workspace.app_manifest_path("recreate"))
    registry.upsert_from_manifest(manifest)

    class _FakeRuntime:
        def __init__(self, ws, reg):
            self.up_kwargs = {}

        def is_running(self, iid):
            return True

        def stop(self, iid):
            pass

        def up(self, iid, *, force_recreate=False):
            self.up_kwargs = {"force_recreate": force_recreate}

        def container_id(self, iid):
            return "cid-new"

        def image_id(self, iid):
            return "sha256:old"

    fake = _FakeRuntime(workspace, registry)
    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock())
    hosting.DockerRuntime.ensure_available = lambda: None
    hosting.DockerRuntime.return_value = fake
    monkeypatch.setattr(
        hosting,
        "_evaluate_container_verification",
        lambda *a, **k: {"overall_status": "passed", "liveness_passed": True},
    )

    out = hosting.recreate_container_runtime(workspace, config, registry, "recreate")
    assert fake.up_kwargs.get("force_recreate") is True
    assert out.container is not None
    assert out.container.containerId == "cid-new"


def test_fingerprint_change_action_real_env_change_runtime_recreate(workspace) -> None:
    """BUG-583：真实修改 .env → 重算完整指纹 → 决策必须是 runtime_recreate。

    真实场景下 .env 变化会同时改写 runtimeConfigHash 与聚合 configHash，
    新格式指纹决策必须只看拆分后的 hash 字段，否则永远落入 full_rebuild。
    """
    from local_webpage_access.lifecycle import (
        _compute_deployment_fingerprints,
        _fingerprint_change_action,
    )

    workspace.ensure_app_dirs("fp-real")
    compose = workspace.app_compose_path("fp-real")
    env = workspace.app_env_path("fp-real")
    dockerfile = workspace.app_dockerfile_path("fp-real")
    compose.write_text("services:\n  app:\n    image: img\n")
    env.write_text("FOO=bar\n")
    dockerfile.write_text("FROM python:3.12\n")

    manifest = InstanceManifest(
        id="fp-real",
        name="fp-real",
        version="1",
        kind=Kind.PYTHON,
        stack=[],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName="lwa-fp-real",
            composePath=str(compose),
            dockerfilePath=str(dockerfile),
            hostPort=18080,
            internalPort=8000,
            imageId="sha256:img",
        ),
    )

    stored = _compute_deployment_fingerprints(workspace, manifest)
    env.write_text("FOO=baz\n")
    current = _compute_deployment_fingerprints(workspace, manifest)
    # 前置断言：真实指纹计算里 runtime 与聚合 configHash 会同时变化
    assert current["runtimeConfigHash"] != stored["runtimeConfigHash"]
    assert current["configHash"] != stored["configHash"]
    action, fields = _fingerprint_change_action(stored, current)
    assert action == "runtime_recreate"
    assert fields == ["runtimeConfigHash"]


def test_fingerprint_change_action_real_compose_change_runtime_recreate(workspace) -> None:
    """BUG-583：真实修改 Compose runtime 段 → 决策必须是 runtime_recreate。"""
    from local_webpage_access.lifecycle import (
        _compute_deployment_fingerprints,
        _fingerprint_change_action,
    )

    workspace.ensure_app_dirs("fp-real2")
    compose = workspace.app_compose_path("fp-real2")
    env = workspace.app_env_path("fp-real2")
    dockerfile = workspace.app_dockerfile_path("fp-real2")
    compose.write_text("services:\n  app:\n    image: img\n")
    env.write_text("FOO=bar\n")
    dockerfile.write_text("FROM python:3.12\n")

    manifest = InstanceManifest(
        id="fp-real2",
        name="fp-real2",
        version="1",
        kind=Kind.PYTHON,
        stack=[],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName="lwa-fp-real2",
            composePath=str(compose),
            dockerfilePath=str(dockerfile),
            hostPort=18081,
            internalPort=8000,
            imageId="sha256:img",
        ),
    )

    stored = _compute_deployment_fingerprints(workspace, manifest)
    compose.write_text("services:\n  app:\n    image: img\n    mem_limit: 256m\n")
    current = _compute_deployment_fingerprints(workspace, manifest)
    assert current["runtimeConfigHash"] != stored["runtimeConfigHash"]
    assert current["configHash"] != stored["configHash"]
    assert current["buildConfigHash"] == stored["buildConfigHash"]
    action, fields = _fingerprint_change_action(stored, current)
    assert action == "runtime_recreate"
    assert fields == ["runtimeConfigHash"]


def test_compose_build_section_change_does_not_affect_runtime_fingerprint(workspace) -> None:
    """BUG-976：仅 Compose build 段变化（如构建代理）不得改变运行指纹。

    运行指纹排除 build 段，但端口/环境/卷等运行字段变化仍须改变指纹；
    无法按 YAML 解析时退回原始字节（保守：任何变化都视为运行变化）。
    """
    from local_webpage_access.lifecycle import _compute_runtime_config_fingerprint

    workspace.ensure_app_dirs("fp-build-only")
    compose = workspace.app_compose_path("fp-build-only")
    env = workspace.app_env_path("fp-build-only")
    env.write_text("FOO=bar\n")
    base = (
        "services:\n"
        "  app:\n"
        "    build:\n"
        "      context: ..\n"
        "      args:\n"
        '        HTTP_PROXY: "http://10.0.0.1:1080"\n'
        "    image: img\n"
        "    ports:\n"
        '      - "18080:8000"\n'
    )
    compose.write_text(base)
    h1 = _compute_runtime_config_fingerprint(compose, env)

    compose.write_text(base.replace("http://10.0.0.1:1080", "http://10.0.0.2:2080"))
    assert _compute_runtime_config_fingerprint(compose, env) == h1

    compose.write_text(base.replace('"18080:8000"', '"18081:8000"'))
    assert _compute_runtime_config_fingerprint(compose, env) != h1

    compose.write_text(base + "    mem_limit: 256m\n")
    assert _compute_runtime_config_fingerprint(compose, env) != h1

    compose.write_text("services:\n  app:\n    build: [broken\n")
    raw_hash = _compute_runtime_config_fingerprint(compose, env)
    compose.write_text("services:\n  app:\n    build: [broken!\n")
    assert _compute_runtime_config_fingerprint(compose, env) != raw_hash


def _setup_recreate_instance(workspace, registry, instance_id: str) -> None:
    workspace.ensure_app_dirs(instance_id)
    compose = workspace.app_compose_path(instance_id)
    env = workspace.app_env_path(instance_id)
    compose.write_text("services: {}\n")
    env.write_text("FOO=bar\n")
    manifest = InstanceManifest(
        id=instance_id,
        name=instance_id,
        version="1",
        kind=Kind.PYTHON,
        stack=[],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName=f"lwa-{instance_id}",
            composePath=str(compose),
            dockerfilePath=str(workspace.app_dockerfile_path(instance_id)),
            hostPort=21101,
            internalPort=8000,
            containerId="cid-old",
            imageId="sha256:old",
        ),
    )
    manifest.save(workspace.app_manifest_path(instance_id))
    registry.upsert_from_manifest(manifest)


def _patch_fake_runtime(monkeypatch, hosting, fake) -> None:
    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock())
    hosting.DockerRuntime.ensure_available = lambda: None
    hosting.DockerRuntime.return_value = fake


def test_recreate_container_runtime_up_failure_rolls_back(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-589：compose up 失败 → 清理新容器、写 FAILED 落盘、记录诊断事件。"""
    from local_webpage_access import hosting
    from local_webpage_access.errors import DockerError

    _setup_recreate_instance(workspace, registry, "recreate-up-fail")

    class _FakeRuntime:
        def __init__(self, ws, reg):
            self.down_calls = 0

        def is_running(self, iid):
            return True

        def stop(self, iid):
            pass

        def up(self, iid, *, force_recreate=False):
            raise DockerError("compose up 爆炸")

        def down(self, iid):
            self.down_calls += 1

        def container_id(self, iid):
            return None

        def image_id(self, iid):
            return "sha256:old"

    fake = _FakeRuntime(workspace, registry)
    _patch_fake_runtime(monkeypatch, hosting, fake)

    with pytest.raises(DockerError, match="compose up 爆炸"):
        hosting.recreate_container_runtime(workspace, config, registry, "recreate-up-fail")

    # S2-04：先尝试恢复快照旧 compose（down 一次），无快照回退 failed 收敛（再 down 一次）
    assert fake.down_calls == 2
    reloaded = InstanceManifest.load(workspace.app_manifest_path("recreate-up-fail"))
    assert reloaded.status == Status.FAILED
    assert reloaded.lastError and "compose up 爆炸" in reloaded.lastError
    assert reloaded.container is not None
    assert reloaded.container.containerId is None
    assert reloaded.container.imageId is None
    row = registry.get_instance("recreate-up-fail")
    assert row is not None and row["status"] == Status.FAILED.value
    events = registry.list_events("recreate-up-fail")
    assert any("runtime recreate 失败已回滚" in e["message"] for e in events)


def test_recreate_container_runtime_probe_failure_rolls_back(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-589：mandatory 探针失败 → 清理新容器、写 FAILED 落盘、记录诊断事件。"""
    from local_webpage_access import hosting
    from local_webpage_access.errors import HostingError

    _setup_recreate_instance(workspace, registry, "recreate-probe-fail")

    class _FakeRuntime:
        def __init__(self, ws, reg):
            self.down_calls = 0

        def is_running(self, iid):
            return True

        def stop(self, iid):
            pass

        def up(self, iid, *, force_recreate=False):
            pass

        def down(self, iid):
            self.down_calls += 1

        def container_id(self, iid):
            return "cid-new"

        def image_id(self, iid):
            return "sha256:old"

    fake = _FakeRuntime(workspace, registry)
    _patch_fake_runtime(monkeypatch, hosting, fake)
    monkeypatch.setattr(
        hosting,
        "_evaluate_container_verification",
        lambda *a, **k: {
            "overall_status": "failed",
            "liveness_passed": False,
            "error": "必选探针未通过",
        },
    )

    with pytest.raises(HostingError, match="必选探针未通过"):
        hosting.recreate_container_runtime(workspace, config, registry, "recreate-probe-fail")

    # S2-04：先尝试恢复快照旧 compose（down 一次），无快照回退 failed 收敛（再 down 一次）
    assert fake.down_calls == 2
    reloaded = InstanceManifest.load(workspace.app_manifest_path("recreate-probe-fail"))
    assert reloaded.status == Status.FAILED
    assert reloaded.lastError and "必选探针未通过" in reloaded.lastError
    assert reloaded.container is not None
    assert reloaded.container.containerId is None
    assert reloaded.container.imageId is None
    row = registry.get_instance("recreate-probe-fail")
    assert row is not None and row["status"] == Status.FAILED.value
    events = registry.list_events("recreate-probe-fail")
    assert any("runtime recreate 失败已回滚" in e["message"] for e in events)


# ---- BUG-586 / BUG-590：别名活验证回滚与相对资源探测 -----------------------


def _static_alias_manifest(
    instance_id: str, host_port: int, alias: str | None = None
) -> InstanceManifest:
    return InstanceManifest(
        id=instance_id,
        name=instance_id,
        version="1",
        kind=Kind.STATIC,
        stack=[],
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(
            hostPort=host_port,
            enabled=True,
            routeMode="name" if alias else "port",
            routeHost=alias,
        ),
    )


class _CaddyWritingFakeGW:
    """Caddy 替身：generate_alias_config 真实落盘片段，reload 为空操作。"""

    def __init__(self, ws, cfg):
        self.ws = ws

    def detect_backend(self):
        return "caddy"

    def is_enabled(self, iid):
        return True

    def generate_alias_config(self, iid, alias, hp, **kwargs):
        p = self.ws.app_alias_config(iid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# alias {alias}\n", encoding="utf-8")

    def reload_all(self):
        pass

    def remove_alias_config(self, iid):
        p = self.ws.app_alias_config(iid)
        if p.is_file():
            p.unlink()


def test_set_alias_live_verify_failure_rolls_back_to_previous_fragment(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-586：活验证失败回滚须恢复「变更前」片段，而不是刚写入的新片段。"""
    from local_webpage_access import path_alias

    iid = "alias-rollback"
    workspace.ensure_app_dirs(iid)
    (workspace.app_current(iid) / "index.html").write_text("<h1>x</h1>")
    manifest = _static_alias_manifest(iid, 21102, alias="old-alias")
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)

    fragment = workspace.app_alias_config(iid)
    fragment.parent.mkdir(parents=True, exist_ok=True)
    fragment.write_text("OLD_ALIAS\n", encoding="utf-8")

    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyWritingFakeGW)
    monkeypatch.setattr(
        path_alias, "_fetch_entrypoint_html_for_alias_guard", lambda **kwargs: "<h1>x</h1>"
    )

    def boom(*args, **kwargs):
        raise RecognitionError("live verify failed")

    monkeypatch.setattr(path_alias, "verify_alias_live", boom)

    with pytest.raises(RecognitionError, match="live verify failed"):
        set_instance_path_alias(workspace, config, registry, iid, "new-alias")

    assert fragment.read_text(encoding="utf-8") == "OLD_ALIAS\n"
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.static is not None
    assert reloaded.static.routeHost == "old-alias"
    site = registry.get_static_site(iid)
    assert site is not None
    assert site["route_host"] == "old-alias"


def test_deferred_alias_verify_failure_rolls_back_state(
    workspace, registry, config, monkeypatch
) -> None:
    """BUG-586：首次 start 的 deferred 活验证失败须回滚片段 + manifest + registry。"""
    from local_webpage_access import path_alias

    iid = "alias-deferred"
    workspace.ensure_app_dirs(iid)
    manifest = _static_alias_manifest(iid, 21103, alias="deferred-alias")
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)

    fragment = workspace.app_alias_config(iid)
    fragment.parent.mkdir(parents=True, exist_ok=True)
    fragment.write_text("# alias deferred-alias\n", encoding="utf-8")

    monkeypatch.setattr(path_alias, "StaticGateway", _CaddyWritingFakeGW)
    monkeypatch.setattr(
        path_alias, "_fetch_entrypoint_html_for_alias_guard", lambda **kwargs: None
    )

    def boom(*args, **kwargs):
        raise RecognitionError("deferred live verify failed")

    monkeypatch.setattr(path_alias, "verify_alias_live", boom)

    with pytest.raises(RecognitionError, match="deferred live verify failed"):
        path_alias.maybe_verify_alias_after_start(
            workspace, config, registry, iid, manifest
        )

    assert not fragment.exists()
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.static is not None
    assert reloaded.static.routeMode == "port"
    assert reloaded.static.routeHost is None
    site = registry.get_static_site(iid)
    assert site is not None
    assert site["route_host"] is None


def test_collect_alias_live_probe_paths_includes_relative_script() -> None:
    """BUG-590：相对 script 资源解析为 /{alias}/… 参与活验证。"""
    from local_webpage_access.path_alias import _collect_alias_live_probe_paths

    html = '<script src="assets/app.js"></script>'
    assert _collect_alias_live_probe_paths(html, "demo") == ["/demo/assets/app.js"]
    html_dot = '<script src="./assets/app.js"></script>'
    assert _collect_alias_live_probe_paths(html_dot, "demo") == ["/demo/assets/app.js"]


def test_verify_alias_live_probes_relative_script_under_alias(config, monkeypatch) -> None:
    """BUG-590：HTML 含 <script src="assets/app.js"> 时活验证请求 /{alias}/assets/app.js。"""
    from local_webpage_access import path_alias

    probed: list[str] = []

    html = '<script src="assets/app.js"></script>'

    def fake_probe(url, *, timeout=3.0, ssl_context=None):  # W08：探活签名新增 ssl_context
        probed.append(url)
        if url.endswith("/demo/"):
            return True, 200, "text/html", ("<!doctype html>" + html).encode()
        return True, 200, "application/javascript", b"console.log(1)"

    monkeypatch.setattr(path_alias, "_http_probe_alias_resource", fake_probe)
    config.staticGatewayPort = 8080
    verify_alias_live(
        config,
        "demo",
        entry_html=html,
        instance_id="x",
    )
    assert "http://127.0.0.1:8080/demo/assets/app.js" in probed


# ---- merged from test_review_followup_fixes.py ----

def manifest(**kw):
    return InstanceManifest(
        id="demo",
        name="demo",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        version="1",
        servingMode="shared-static",
        **kw,
    )


@pytest.mark.parametrize(
    "args", [["missing.zip"], ["--from-dir", "/missing"], ["--from-git", "https://github.com/a/b"]]
)
def test_new_import_dry_run_refused_before_workspace(args, monkeypatch):
    def forbidden():
        raise AssertionError("不应打开工作区或触发导入")

    monkeypatch.setattr("local_webpage_access.cli.importing.open_workspace_registry", forbidden)
    result = CliRunner().invoke(app, ["import", *args, "--dry-run"])
    assert result.exit_code == 2, result.output
    assert "--update" in result.output


@pytest.mark.parametrize(
    "env", [{"X": "a\nb"}, {"X": "a\rb"}, {"X": "a\0b"}, {"A=B": "x"}, {"": "x"}, {"A\nB": "x"}]
)
def test_invalid_build_env_rejected(env):
    with pytest.raises(ValidationError):
        manifest(buildEnv=env)


def test_build_env_follows_alias_without_mutating_explicit_settings():
    from local_webpage_access.instance_settings import effective_build_env

    m = manifest(
        buildEnv={"CUSTOM": "yes"},
        buildBaseFromAlias=True,
        static=StaticConfig(routeMode="name", routeHost="first"),
    )
    assert effective_build_env(m)["VITE_BASE"] == "/first/"
    m.static.routeHost = "second"
    assert effective_build_env(m)["VITE_BASE"] == "/second/"
    m.static.routeMode = "port"
    assert effective_build_env(m)["VITE_BASE"] == "/"
    assert m.buildEnv == {"CUSTOM": "yes"}


def test_configure_updates_and_preserves_settings(workspace, registry):
    from local_webpage_access.instance_settings import update_instance_settings

    workspace.ensure_app_dirs("demo")
    m = manifest(buildEnv={"OLD": "keep"})
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)
    updated = update_instance_settings(
        workspace,
        registry,
        "demo",
        {"buildEnv": {"NEW": "value"}, "redundancyAcknowledged": True, "buildBaseFromAlias": True},
    )
    assert updated.buildEnv == {"NEW": "value"}
    assert InstanceManifest.load(workspace.app_manifest_path("demo")).redundancyAcknowledged


@pytest.mark.parametrize(
    "state", ["running", "building", "queued", "cancelling", "verifying", "degraded"]
)
def test_redundant_running_guard_cannot_be_overridden(
    workspace, registry, config, monkeypatch, state
):
    from local_webpage_access.lifecycle import remove_redundant

    for iid, date in [("first", "2026-01-01"), ("demo", "2026-01-02")]:
        workspace.ensure_app_dirs(iid)
        m = manifest(status=Status(state) if iid == "demo" else Status.STOPPED)
        m.id = iid
        m.createdAt = date
        m.save(workspace.app_manifest_path(iid))
        workspace.app_original_zip(iid).write_bytes(b"same")
        registry.upsert_from_manifest(m)
    calls = []
    monkeypatch.setattr(
        "local_webpage_access.lifecycle.remove_instance", lambda *a, **k: calls.append(a)
    )
    out = remove_redundant(workspace, config, registry, allow_config_loss=True, force=True)
    assert out["removed"] == []
    assert out["skipped"][0]["id"] == "demo"
    assert calls == []


def test_acknowledged_instance_not_redundant(workspace, registry):
    from local_webpage_access.lifecycle import list_redundant_instances

    for iid, date in [("first", "2026-01-01"), ("demo", "2026-01-02")]:
        workspace.ensure_app_dirs(iid)
        m = manifest(redundancyAcknowledged=iid == "demo")
        m.id = iid
        m.createdAt = date
        m.save(workspace.app_manifest_path(iid))
        workspace.app_original_zip(iid).write_bytes(b"same")
        registry.upsert_from_manifest(m)
    assert list_redundant_instances(workspace, registry) == []


def test_browser_redundant_policy():
    import subprocess

    subprocess.run(
        [
            "node",
            "-e",
            """
      const assert = require('assert');
      const h = require('./src/local_webpage_access/manager_static/helpers.js');
      assert.deepEqual(h.redundantRemovalReasons({skipReasons:['运行中'],configLossReasons:['别名']},true),['运行中']);
      assert.deepEqual(h.redundantRemovalReasons({configLossReasons:['别名']},false),['别名']);
      assert.deepEqual(h.redundantRemovalReasons({configLossReasons:['别名']},true),[]);
    """,
        ],
        check=True,
    )


def test_invalid_settings_do_not_change_manifest(workspace, registry):
    from local_webpage_access.instance_settings import update_instance_settings

    workspace.ensure_app_dirs("demo")
    m = manifest()
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)
    before = workspace.app_manifest_path("demo").read_bytes()
    for changes in [
        {"buildEnv": {"X": "a\nb"}},
        {"redundancyAcknowledged": "false"},
        {"unknown": True},
    ]:
        with pytest.raises(ValueError):
            update_instance_settings(workspace, registry, "demo", changes)
        assert workspace.app_manifest_path("demo").read_bytes() == before


def test_container_build_env_allowed_and_ack_allowed(workspace, registry):
    from local_webpage_access.instance_settings import update_instance_settings

    workspace.ensure_app_dirs("demo")
    m = manifest()
    from local_webpage_access.models import ContainerConfig, ServingMode

    m.runtime = Runtime.DOCKER_COMPOSE
    m.servingMode = ServingMode.CONTAINER
    m.container = ContainerConfig(
        projectName="demo",
        internalPort=8000,
        composePath="docker/compose.yml",
        dockerfilePath="docker/Dockerfile",
    )
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)
    updated = update_instance_settings(
        workspace, registry, "demo", {"buildEnv": {"X": "yes"}}
    )
    assert updated.buildEnv == {"X": "yes"}
    assert update_instance_settings(
        workspace, registry, "demo", {"redundancyAcknowledged": True}
    ).redundancyAcknowledged


def test_remove_redundant_rechecks_guard_under_lock(workspace, registry, config, monkeypatch):
    from local_webpage_access import lifecycle

    for iid, date in [("first", "2026-01-01"), ("demo", "2026-01-02")]:
        workspace.ensure_app_dirs(iid)
        m = manifest(status=Status.STOPPED)
        m.id = iid
        m.createdAt = date
        m.save(workspace.app_manifest_path(iid))
        workspace.app_original_zip(iid).write_bytes(b"same")
        registry.upsert_from_manifest(m)
    original = lifecycle.remove_instance

    def concurrent_edit(*args, **kwargs):
        m = InstanceManifest.load(workspace.app_manifest_path("demo"))
        m.buildEnv = {"X": "new"}
        m.save(workspace.app_manifest_path("demo"))
        return original(*args, **kwargs)

    monkeypatch.setattr(lifecycle, "remove_instance", concurrent_edit)
    outcome = lifecycle.remove_redundant(workspace, config, registry)
    assert outcome["removed"] == []
    assert "buildEnv" in outcome["skipped"][0]["reasons"][0]
    assert registry.instance_exists("demo")


def test_configure_cli_persists_and_shows_settings(workspace, registry, config, monkeypatch):
    from local_webpage_access.registry import Registry

    workspace.ensure_app_dirs("demo")
    m = manifest()
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)

    def open_env():
        reg = Registry(workspace.db_path)
        reg.open()
        return workspace, config, reg

    monkeypatch.setattr("local_webpage_access.cli.configure.open_workspace_registry", open_env)
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "configure",
            "demo",
            "--build-env",
            "X=a=b",
            "--follow-alias-base",
            "--acknowledge-redundancy",
        ],
    )
    assert result.exit_code == 0, result.output
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.buildEnv == {"X": "a=b"}
    assert saved.buildBaseFromAlias and saved.redundancyAcknowledged
    result = runner.invoke(
        app,
        [
            "configure",
            "demo",
            "--clear-build-env",
            "--no-follow-alias-base",
            "--no-acknowledge-redundancy",
        ],
    )
    assert result.exit_code == 0, result.output
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.buildEnv is None
    assert not saved.buildBaseFromAlias and not saved.redundancyAcknowledged


def test_configure_cli_system_deps_for_container(workspace, registry, config, monkeypatch):
    from local_webpage_access.models import ContainerConfig, ServingMode
    from local_webpage_access.registry import Registry

    workspace.ensure_app_dirs("demo")
    m = manifest()
    m.kind = Kind.PYTHON
    m.runtime = Runtime.DOCKER_COMPOSE
    m.servingMode = ServingMode.CONTAINER
    m.container = ContainerConfig(
        projectName="demo",
        internalPort=8000,
        composePath="docker/compose.yml",
        dockerfilePath="docker/Dockerfile",
    )
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)

    def open_env():
        reg = Registry(workspace.db_path)
        reg.open()
        return workspace, config, reg

    monkeypatch.setattr("local_webpage_access.cli.configure.open_workspace_registry", open_env)
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["configure", "demo", "--system-deps", "ffmpeg", "--build-hook", "echo ok"],
    )
    assert result.exit_code == 0, result.output
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.systemDeps == ["ffmpeg"]
    assert saved.buildHooks == ["echo ok"]


def _node_container(workspace, registry):
    from local_webpage_access.models import ContainerConfig, EntryConfig, ServingMode

    workspace.ensure_app_dirs("demo")
    m = manifest()
    m.kind = Kind.NODE
    m.runtime = Runtime.DOCKER_COMPOSE
    m.servingMode = ServingMode.CONTAINER
    m.entry = EntryConfig(install="npm ci", start="node server.js")
    m.container = ContainerConfig(
        projectName="demo",
        internalPort=8000,
        composePath="docker/compose.yml",
        dockerfilePath="docker/Dockerfile",
    )
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)
    return m


def test_node_container_saves_system_deps_before_npm(workspace, registry) -> None:
    """DOC-201：Node 可保存 systemDeps，apk 在 npm 安装之前，buildHooks 仍在其后。"""
    from local_webpage_access.dockerfile_templates import generate_dockerfile
    from local_webpage_access.instance_settings import update_instance_settings

    _node_container(workspace, registry)
    updated = update_instance_settings(
        workspace,
        registry,
        "demo",
        {"systemDeps": ["python3", "make", "g++"], "buildHooks": ["echo after-install"]},
    )
    assert updated.systemDeps == ["python3", "make", "g++"]
    text = generate_dockerfile(updated, workspace).read_text(encoding="utf-8")
    apk_at = text.index("apk add --no-cache python3 make g++")
    npm_at = text.index("RUN npm ci")
    hook_at = text.index("RUN echo after-install")
    assert apk_at < npm_at < hook_at


def test_configure_cli_node_system_deps_match_skill_example(
    workspace, registry, config, monkeypatch
):
    """DOC-200/201：技能示例的 --system-deps 能写入 Node 实例，而不是解析失败或被拒绝。"""
    from local_webpage_access.dockerfile_templates import generate_dockerfile
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.registry import Registry

    _node_container(workspace, registry)

    def open_env():
        reg = Registry(workspace.db_path)
        reg.open()
        return workspace, config, reg

    monkeypatch.setattr("local_webpage_access.cli.configure.open_workspace_registry", open_env)
    result = CliRunner().invoke(
        app,
        [
            "configure",
            "demo",
            "--system-deps",
            "python3",
            "--system-deps",
            "make",
            "--system-deps",
            "g++",
        ],
    )
    assert result.exit_code == 0, result.output
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.systemDeps == ["python3", "make", "g++"]
    text = generate_dockerfile(saved, workspace).read_text(encoding="utf-8")
    assert text.index("apk add --no-cache python3 make g++") < text.index("RUN npm ci")


def test_non_node_python_container_still_rejects_system_deps(workspace, registry) -> None:
    """没有 apt/apk 安装步骤的类型仍拒绝 systemDeps，避免写入后不生效。"""
    from local_webpage_access.instance_settings import update_instance_settings
    from local_webpage_access.models import ContainerConfig, ServingMode

    workspace.ensure_app_dirs("demo")
    m = manifest()
    m.runtime = Runtime.DOCKER_COMPOSE
    m.servingMode = ServingMode.CONTAINER
    m.container = ContainerConfig(
        projectName="demo",
        internalPort=8000,
        composePath="docker/compose.yml",
        dockerfilePath="docker/Dockerfile",
    )
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)
    with pytest.raises(ValueError, match="Python"):
        update_instance_settings(workspace, registry, "demo", {"systemDeps": ["ffmpeg"]})


# ---- merged from test_c01_c02_c03_compatibility.py ----

@pytest.fixture()
def ws__c01_c02_c03_compatibility(tmp_path: Path) -> Workspace:
    w = Workspace(tmp_path / "ws")
    w.ensure_workspace_dirs()
    return w


@pytest.fixture()
def cfg__c01_c02_c03_compatibility() -> Config:
    from local_webpage_access.config import PortPool

    return Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050))


@pytest.fixture()
def reg(ws__c01_c02_c03_compatibility: Workspace) -> Registry:
    ws__c01_c02_c03_compatibility.root.joinpath("registry").mkdir(parents=True, exist_ok=True)
    r = Registry(ws__c01_c02_c03_compatibility.root / "registry" / "local-web.db")
    r.open()
    yield r
    r.close()


def _make_zip__c01_c02_c03_compatibility(path: Path, files: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return path


def _import_with_findings(
    ws__c01_c02_c03_compatibility: Workspace, cfg__c01_c02_c03_compatibility: Config, reg: Registry, tmp_path: Path, *, with_api_abs: bool
) -> str:
    """导入一个前端静态实例（CHK-P03 命中 → critical findings）。"""
    app_js = "const API = '';\n" if with_api_abs else "const BASE_URL = '/app/';\n"
    zp = _make_zip__c01_c02_c03_compatibility(
        tmp_path / "front.zip",
        {"index.html": "<html><body>hi</body></html>", "app.js": app_js},
    )
    importer = Importer(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg)
    result = importer.import_zip(zp)
    return result.instance_id


# ---- C.01：list/status 展示 ---------------------------------------------------


def test_c01_status_summary_has_severity_and_count(
    ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, tmp_path
) -> None:
    iid = _import_with_findings(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, tmp_path, with_api_abs=True)
    st = instance_status(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, iid)
    assert st.compatibility_severity == "critical"
    assert st.compatibility_count >= 1
    d = st.to_dict()
    # JSON 稳定字段（非拼接文案）
    assert d["compatibilitySeverity"] == "critical"
    assert d["compatibilityCount"] >= 1


def test_c01_no_findings_fields_stay_none(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, tmp_path) -> None:
    """无 findings 的实例：severity None / count 0（输出保持紧凑）。"""
    iid = _import_with_findings(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, tmp_path, with_api_abs=False)
    st = instance_status(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, iid)
    # BASE_URL 关键字命中 → 只有 CHK-P04 warning？BASE_URL 在 P04 关键字表，
    # 但 P03 空 base 正则不命中（BASE_URL 非空）。可能仍有 P04 warning，
    # 但绝不应是 critical。
    assert st.compatibility_severity != "critical"
    if not st.compatibility_count:
        assert st.compatibility_severity is None


def test_c01_highest_severity_helper() -> None:
    from local_webpage_access.status import _highest_compatibility_severity
    from local_webpage_access.models import CompatibilityFinding

    findings = [
        CompatibilityFinding(
            checkId="CHK-P04", severity="warning", title="t", impact="i", fix="f"
        ),
        CompatibilityFinding(
            checkId="CHK-P03", severity="critical", title="t", impact="i", fix="f"
        ),
    ]
    assert _highest_compatibility_severity(findings) == "critical"
    assert _highest_compatibility_severity(findings[::-1]) == "critical"


def test_c01_cli_renders_warning_line(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, tmp_path, monkeypatch, capsys) -> None:
    from local_webpage_access.cli.status import _echo_compatibility_line

    class _S:
        compatibility_severity = "critical"
        compatibility_count = 2

    class _None:
        compatibility_severity = None
        compatibility_count = 0

    _echo_compatibility_line(_S())
    out = capsys.readouterr().out
    assert "⚠" in out and "critical" in out and "2 条" in out

    _echo_compatibility_line(_None())
    assert capsys.readouterr().out == ""  # 无 findings 零输出


# ---- C.02：scan 刷新 ---------------------------------------------------------


def test_c02_scan_refreshes_and_clears_findings(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, tmp_path) -> None:
    """删除问题代码后 scan 清除旧 finding，并记录证据根/时间。"""
    from local_webpage_access.compatibility_checker import refresh_compatibility_findings

    iid = _import_with_findings(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, tmp_path, with_api_abs=True)
    mpath = ws__c01_c02_c03_compatibility.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    assert manifest.compatibilityFindings  # 导入期命中

    # 修复源码（删除空 API base），重扫 → findings 清空 + meta 更新
    app_js = ws__c01_c02_c03_compatibility.app_current(iid) / "app.js"
    app_js.write_text("const BASE_URL = '/app/';\n", encoding="utf-8")
    manifest = InstanceManifest.load(mpath)
    ok = refresh_compatibility_findings(ws__c01_c02_c03_compatibility.app_current(iid), manifest)
    assert ok is True
    assert manifest.compatibilityFindings == []
    meta = manifest.compatibilityScanMeta
    assert meta is not None
    assert meta["stale"] is False
    assert str(ws__c01_c02_c03_compatibility.app_current(iid)) in meta["evidenceRoot"]
    assert meta["scannedAt"]
    assert meta["count"] == 0


def test_c02_scan_failure_keeps_old_and_marks_stale(
    ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, tmp_path, monkeypatch
) -> None:
    """checker 异常时保留旧 findings 并标 stale，不写半成品。"""
    from local_webpage_access import compatibility_checker as cc

    iid = _import_with_findings(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, tmp_path, with_api_abs=True)
    mpath = ws__c01_c02_c03_compatibility.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    old = list(manifest.compatibilityFindings)
    assert old

    def boom(*a, **k):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(cc, "check_compatibility", boom)
    ok = cc.refresh_compatibility_findings(ws__c01_c02_c03_compatibility.app_current(iid), manifest)
    assert ok is False
    # 旧结果原样保留
    assert [f.checkId for f in manifest.compatibilityFindings] == [
        f.checkId for f in old
    ]
    meta = manifest.compatibilityScanMeta
    assert meta is not None and meta.get("stale") is True
    assert "disk exploded" in (meta.get("lastError") or "")


def test_c02_uses_same_checker_entry(monkeypatch) -> None:
    """C.02 边界：refresh 必须调用 check_compatibility（与 import 同一入口）。"""
    from local_webpage_access import compatibility_checker as cc

    called: list[dict] = []

    def fake_check(source_dir, *, primary_subdir=None):
        called.append({"dir": source_dir, "subdir": primary_subdir})
        return []

    monkeypatch.setattr(cc, "check_compatibility", fake_check)
    from local_webpage_access.models import InstanceManifest  # noqa: F401

    class _M:  # 最小 manifest 替身
        compatibilityFindings = ["old"]
        compatibilityScanMeta = None

    ok = cc.refresh_compatibility_findings(Path("/tmp/x"), _M(), primary_subdir="pkg/web")
    assert ok is True
    assert called == [{"dir": Path("/tmp/x"), "subdir": "pkg/web"}]


# ---- C.03：alias 拒绝解释 -----------------------------------------------------


def _manifest_with_findings(ws__c01_c02_c03_compatibility: Workspace, iid: str, *, findings: list) -> InstanceManifest:
    ws__c01_c02_c03_compatibility.ensure_app_dirs(iid)
    mpath = ws__c01_c02_c03_compatibility.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath) if mpath.is_file() else None
    if manifest is None:
        (ws__c01_c02_c03_compatibility.app_current(iid) / "index.html").write_text("<h1>x</h1>")
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1",
            kind="static",
            stack=[],
            runtime="shared-static",
            servingMode="shared-static",
            resourceProfile="small",
        )
    manifest.compatibilityFindings = findings
    manifest.save(mpath)
    return manifest


def test_c03_rejection_appends_related_findings(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility) -> None:
    from local_webpage_access.errors import RecognitionError
    from local_webpage_access.models import CompatibilityFinding
    from local_webpage_access.path_alias import _enrich_alias_rejection_with_findings

    findings = [
        CompatibilityFinding(
            checkId="CHK-P03",
            severity="critical",
            title="空 API base 常量",
            file="src/app.ts",
            line=42,
            code=None,
            impact="...",
            fix="将 API base 设为 BASE_PATH",
        ),
        CompatibilityFinding(
            checkId="CHK-P04", severity="warning", title="无关", impact="i", fix="f"
        ),
    ]
    manifest = _manifest_with_findings(ws__c01_c02_c03_compatibility, "c03-app", findings=findings)

    original = RecognitionError("IMP-055 原始拒绝原因：绝对资源 /assets/app.js")
    enriched = _enrich_alias_rejection_with_findings(original, manifest)
    text = str(enriched)
    # 主错误在前，保持原文（str 形式自带单个 [RECOGNITION_ERROR] 前缀）
    assert text.count("[RECOGNITION_ERROR]") == 1
    assert text.startswith("[RECOGNITION_ERROR] IMP-055 原始拒绝原因")
    # 附加线索：标注预检 + file:line + fix；只含 CHK-P03 相关项
    assert "预检线索" in text
    assert "src/app.ts:42" in text
    assert "BASE_PATH" in text
    assert "无关" not in text


def test_c03_without_findings_error_unchanged(ws__c01_c02_c03_compatibility) -> None:
    from local_webpage_access.errors import RecognitionError
    from local_webpage_access.path_alias import _enrich_alias_rejection_with_findings

    manifest = _manifest_with_findings(ws__c01_c02_c03_compatibility, "c03-clean", findings=[])
    original = RecognitionError("IMP-055 原始拒绝原因")
    result = _enrich_alias_rejection_with_findings(original, manifest)
    # 完全原样（LwaError str 自带 [CODE] 前缀，与同构异常比对）
    assert str(result) == str(RecognitionError("IMP-055 原始拒绝原因"))


def test_c03_set_alias_rejection_carries_findings(
    ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, monkeypatch
) -> None:
    """端到端：alias set 被 IMP-055 拒绝时错误带预检线索（通过 set 入口）。"""
    import pytest as _pytest

    from local_webpage_access.errors import RecognitionError
    from local_webpage_access.models import CompatibilityFinding
    from local_webpage_access.path_alias import set_instance_path_alias

    findings = [
        CompatibilityFinding(
            checkId="CHK-P03",
            severity="critical",
            title="空 API base 常量",
            file="app.js",
            line=7,
            code=None,
            impact="...",
            fix="引入 BASE_PATH",
        )
    ]
    manifest = _manifest_with_findings(ws__c01_c02_c03_compatibility, "c03-e2e", findings=findings)
    reg.upsert_from_manifest(manifest)

    # Caddy 假网关 + 入口 HTML 含加载型绝对资源 → IMP-055 硬拒绝
    class _GW:
        def __init__(self, workspace, config) -> None:
            pass

        def detect_backend(self) -> str:
            return "caddy"

        def is_enabled(self, iid) -> bool:
            return True

    from local_webpage_access import path_alias as pa

    monkeypatch.setattr(pa, "StaticGateway", _GW)
    html = '<html><head><script src="/assets/app.js"></script></head><body>x</body></html>'
    monkeypatch.setattr(
        pa, "_fetch_entrypoint_html_for_alias_guard", lambda **kw: html
    )
    monkeypatch.setattr(
        pa, "validate_path_alias", lambda alias, existing_aliases=None: None
    )
    monkeypatch.setattr(pa, "verify_alias_live", lambda *a, **k: None)

    with _pytest.raises(RecognitionError) as ei:
        set_instance_path_alias(ws__c01_c02_c03_compatibility, cfg__c01_c02_c03_compatibility, reg, "c03-e2e", "demo")
    text = str(ei.value)
    assert "IMP-055" in text or "绝对" in text or "拒绝" in text
    assert "预检线索" in text
    assert "app.js:7" in text


# ---- merged from test_reconcile_circuit.py ----

def _manifest() -> InstanceManifest:
    return InstanceManifest(
        id="demo",
        name="demo",
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName="lwa-demo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        entry=EntryConfig(install="pip install .", start="uvicorn main:app"),
    )


def test_circuit_opens_to_hour_backoff_on_third_failure() -> None:
    manifest = _manifest()
    now = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)
    record_failure(manifest, now=now)
    record_failure(manifest, now=now + timedelta(minutes=2))
    assert is_blocked(manifest, now=now + timedelta(minutes=2, seconds=121)) is False
    record_failure(manifest, now=now + timedelta(minutes=5))
    assert manifest.consecutiveReconcileFailures == 3
    assert is_blocked(manifest, now=now + timedelta(minutes=5, seconds=1)) is True
    assert is_blocked(manifest, now=now + timedelta(hours=2)) is False
    note = status_note(manifest, now=now + timedelta(minutes=5, seconds=1))
    assert note is not None
    assert "熔断" in note


def test_circuit_requires_manual_after_threshold() -> None:
    manifest = _manifest()
    now = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)
    for i in range(MANUAL_THRESHOLD):
        record_failure(manifest, now=now + timedelta(minutes=i))
    assert manifest.reconcileCircuitManual is True
    assert is_blocked(manifest, now=now + timedelta(days=1)) is True
    note = status_note(manifest, now=now + timedelta(days=1))
    assert note is not None
    assert "人工" in note
    assert "lwa start" in note
    clear_circuit(manifest)
    assert is_blocked(manifest, now=now + timedelta(days=1)) is False
    assert manifest.consecutiveReconcileFailures == 0
    assert manifest.reconcileCircuitManual is False


# ---- merged from test_services_restart.py ----

def test_services_restart_reuses_updater(monkeypatch, workspace) -> None:
    from local_webpage_access.cli import app

    calls: list[str] = []

    monkeypatch.setattr(
        "local_webpage_access.cli.services.open_workspace_registry",
        lambda: (workspace, object(), _FakeReg()),
    )
    monkeypatch.setattr(
        "local_webpage_access.updater.restart_manager",
        lambda ws, config, *, reconcile=True: calls.append("manager") or {"ok": True},
    )
    monkeypatch.setattr(
        "local_webpage_access.updater.restart_daemon",
        lambda ws, config, *, reconcile=True: calls.append("daemon") or {"ok": True},
    )
    monkeypatch.setattr(
        "local_webpage_access.updater.restart_gateway",
        lambda ws, config, *, reconcile=True: calls.append("gateway") or {"ok": True},
    )
    result = CliRunner().invoke(app, ["services", "restart"])
    assert result.exit_code == 0, result.output
    assert calls == ["manager", "daemon", "gateway"]


def test_services_restart_does_not_call_skip_success(monkeypatch, workspace) -> None:
    from local_webpage_access.cli import app

    monkeypatch.setattr(
        "local_webpage_access.cli.services.open_workspace_registry",
        lambda: (workspace, object(), _FakeReg()),
    )
    monkeypatch.setattr(
        "local_webpage_access.updater.restart_manager",
        lambda *_a, **_k: {"wasRunning": False, "pid": None, "message": "管理页原本未运行，跳过重启"},
    )
    monkeypatch.setattr(
        "local_webpage_access.updater.restart_daemon",
        lambda *_a, **_k: {
            "wasRunning": False,
            "reconciled": False,
            "circuitBlocked": True,
            "pid": None,
            "message": "daemon 启动熔断",
        },
    )
    monkeypatch.setattr(
        "local_webpage_access.updater.restart_gateway",
        lambda *_a, **_k: {
            "wasRunning": False,
            "pid": None,
            "message": "staticGateway=builtin，无需重启 Caddy Gateway",
        },
    )
    result = CliRunner().invoke(app, ["services", "restart"])
    assert result.exit_code != 0
    assert "已协调重启" not in result.output
    assert "跳过" in result.output
    assert "熔断" in result.output
    assert "无需重启" in result.output


class _FakeReg:
    def close(self) -> None:
        return None


# ---- merged from test_s2_audit_p1_fixes.py ----

# ---- P1-2（S2-07 / BUG-783）：legacy :2019 归属必须核对监听者 ------------------


def _legacy_holder_scenario(gateway: StaticGateway, monkeypatch, *, holder_pid: int) -> list[str]:
    """构造审计 F2 现场：pidfile 指向存活 caddy（12345），:2019 实际由 holder 持有。"""
    stops: list[str] = []
    gateway.caddy_pid_path().write_text("12345\n", encoding="utf-8")
    monkeypatch.setattr(gateway, "_legacy_admin_alive", lambda **_k: True)
    monkeypatch.setattr(gateway, "_pid_alive", lambda _pid: True)
    # pidfile PID 命令行含本工作区路径——旧代码据此误判 :2019 归属
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.pid_cmdline_contains", lambda *a, **k: True
    )
    monkeypatch.setattr(gateway, "_admin_holder_pid", lambda port=None: holder_pid)
    monkeypatch.setattr(
        gateway, "_pid_cmdline", lambda _pid: "caddy run --config /other-workspace/Caddyfile"
    )
    monkeypatch.setattr(
        gateway, "_post_admin_stop", lambda stop_url, _config_url: stops.append(stop_url) or True
    )
    return stops


def test_migration_does_not_stop_foreign_2019_when_pidfile_pid_alive(
    workspace, config, monkeypatch
) -> None:
    """本工作区 master 存活（已迁独立端口/优雅退出中）但 :2019 归别人 → 不得 POST /stop。"""
    gateway = StaticGateway(workspace, config)
    ensure_admin_port(workspace)
    stops = _legacy_holder_scenario(gateway, monkeypatch, holder_pid=54321)

    gateway._stop_legacy_master_for_migration()

    assert stops == []


def test_migration_stops_legacy_when_pidfile_pid_is_the_holder(
    workspace, config, monkeypatch
) -> None:
    """正向：pidfile PID 就是 :2019 监听者（升级前的本工作区旧 master）→ 允许迁移停机。"""
    gateway = StaticGateway(workspace, config)
    ensure_admin_port(workspace)
    stops = _legacy_holder_scenario(gateway, monkeypatch, holder_pid=12345)

    gateway._stop_legacy_master_for_migration()

    assert stops == [f"http://127.0.0.1:{LEGACY_ADMIN_PORT}/stop"]


def test_caddy_stop_does_not_stop_foreign_2019_when_pidfile_pid_alive(
    workspace, config, monkeypatch
) -> None:
    """``gateway off`` 的迁移收尾同样不得误停别人持有的 :2019。"""
    gateway = StaticGateway(workspace, config)
    ensure_admin_port(workspace)
    stops = _legacy_holder_scenario(gateway, monkeypatch, holder_pid=54321)
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self, **_k: False)

    stopped = gateway.caddy_stop()

    assert stopped is True
    assert stops == []


# ---- P1-3（BUG-783）：_sync_main_config 纳入分配与归属保护 ---------------------


def _caddy_gateway(workspace) -> StaticGateway:
    return StaticGateway(workspace, Config(staticGateway="caddy"))


def test_sync_main_config_targets_assigned_port_not_shared_2019(
    workspace, monkeypatch
) -> None:
    """未登记端口的工作区走清理路径：先分配独立端口，reload 目标不再是共享 :2019。"""
    gateway = _caddy_gateway(workspace)
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    commands: list[list[str]] = []
    monkeypatch.setattr(
        "local_webpage_access.static_gateway._refuse_caddy_admin_in_pytest",
        lambda _action: None,
    )
    monkeypatch.setattr(gateway, "_admin_alive", lambda **_k: False)

    def _fake_run(cmd, **_kwargs):
        commands.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.run", _fake_run)

    gateway._sync_main_config()

    assigned = read_admin_port(workspace)
    assert assigned is not None and assigned != LEGACY_ADMIN_PORT
    addresses = [cmd[cmd.index("--address") + 1] for cmd in commands if "--address" in cmd]
    assert addresses == [f"127.0.0.1:{assigned}"]


def test_sync_main_config_skips_reload_when_owner_mismatch(workspace, monkeypatch) -> None:
    """admin 在线但归属不匹配 → 只写盘不 reload（fail-closed，磁盘配置待下次加载）。"""
    gateway = _caddy_gateway(workspace)
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    reloads: list[int] = []
    monkeypatch.setattr(gateway, "_admin_alive", lambda **_k: True)
    monkeypatch.setattr(
        gateway,
        "inspect_caddy_owner",
        lambda: {
            "owner": "system_caddy",
            "process_user": "root",
            "pid": 4242,
            "workspace_match": False,
            "admin_alive": True,
            "runtime": "owner_mismatch",
        },
    )
    monkeypatch.setattr(
        gateway, "_reload_with_self_heal", lambda: reloads.append(1) or (True, "")
    )

    gateway._sync_main_config()

    assert read_admin_port(workspace) is not None  # 端口分配照常物化
    assert reloads == []
    main = gateway.main_config_path()
    assert main.is_file()
    assert "import" not in main.read_text(encoding="utf-8")  # BUG-069 语义保留


def test_sync_main_config_reloads_when_owner_matches(workspace, monkeypatch) -> None:
    """归属可证时清理路径照常 reload（保护不得把正常路径一并关死）。"""
    gateway = _caddy_gateway(workspace)
    monkeypatch.setattr(gateway, "detect_backend", lambda: "caddy")
    reloads: list[int] = []
    monkeypatch.setattr(gateway, "_admin_alive", lambda **_k: True)
    monkeypatch.setattr(
        gateway,
        "inspect_caddy_owner",
        lambda: {
            "owner": "lwa_service_user",
            "process_user": "me",
            "pid": 4242,
            "workspace_match": True,
            "admin_alive": True,
            "runtime": "ready",
        },
    )
    monkeypatch.setattr(
        gateway, "_reload_with_self_heal", lambda: reloads.append(1) or (True, "")
    )

    gateway._sync_main_config()

    assert reloads == [1]
