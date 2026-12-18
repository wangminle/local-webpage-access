"""测试辅助工厂。"""

from __future__ import annotations

import socket
from contextlib import ExitStack
from pathlib import Path

from local_webpage_access.models import (
    ContainerConfig,
    DesiredState,
    InstanceManifest,
    Kind,
    NetworkConfig,
    ResourceProfile,
    Runtime,
    ServingMode,
    StaticConfig,
    Status,
)


def make_static_manifest(mid: str = "demo", **overrides) -> InstanceManifest:
    defaults: dict = dict(
        id=mid,
        name=mid.replace("-", " ").title(),
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=21001),
        desiredState=DesiredState.STOPPED,
        status=Status.PENDING,
    )
    defaults.update(overrides)
    return InstanceManifest(**defaults)


def make_container_manifest(mid: str = "api", **overrides) -> InstanceManifest:
    defaults: dict = dict(
        id=mid,
        name=mid.replace("-", " ").title(),
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName=f"lwa-{mid}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        desiredState=DesiredState.STOPPED,
        status=Status.PENDING,
    )
    defaults.update(overrides)
    return InstanceManifest(**defaults)


def free_loopback_ports(count: int) -> list[int]:
    """同时占住内核分配的各端口，避免同一组样本重复取到同一个端口。"""
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]


def make_static_zip(
    path: Path,
    *,
    files: dict[str, str] | None = None,
    html: str = "<h1>hello</h1>",
) -> Path:
    """生成一个包含静态站点文件的最小 zip 包。"""
    import zipfile

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = files if files is not None else {"index.html": html}
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in payload.items():
            zf.writestr(name, content)
    return path


def seed_instance_manifest(
    registry,
    workspace,
    manifest: InstanceManifest,
) -> InstanceManifest:
    """保存 manifest 并登记到 registry（不创建可见范围身份）。"""
    manifest.save(workspace.app_manifest_path(manifest.id))
    registry.upsert_from_manifest(manifest)
    return manifest


def seed_static_instance(
    registry,
    workspace=None,
    instance_id: str = "demo",
    *,
    host_port: int = 21001,
    private: list[str] | tuple[str, ...] = ("lan",),
    lan_url: str | None = None,
    register_visibility: bool = True,
    **overrides,
) -> InstanceManifest:
    """统一的静态实例种子：写 manifest、登记 registry，并按需建立可见范围身份。

    支持 ``seed_static_instance(registry, iid, private=...)`` 与
    ``seed_static_instance(registry, workspace, iid, ...)`` 两种参数顺序。
    未传 workspace 时使用 ``Workspace(workspace_root)`` 或仅登记 registry。
    """
    from local_webpage_access.visibility_store import ensure_instance_identity

    # 兼容旧调用：第二个位置参数是实例 ID 字符串时，它不是 workspace。
    if isinstance(workspace, str):
        instance_id = workspace
        workspace = None
    manifest = make_static_manifest(
        instance_id,
        static=StaticConfig(hostPort=host_port),
        network=NetworkConfig(
            hostPort=host_port,
            lanUrl=lan_url or f"http://192.168.1.8:{host_port}/",
            healthUrl=f"http://127.0.0.1:{host_port}/",
        ),
        **overrides,
    )
    if workspace is not None:
        manifest.save(workspace.app_manifest_path(instance_id))
    registry.upsert_from_manifest(manifest)
    if register_visibility:
        ensure_instance_identity(registry, instance_id, default_private=list(private))
    return manifest


class FakeDockerRuntime:
    """可记录的 DockerRuntime 替身：记录子进程调用并按规则返回预设结果。"""

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.calls: list[list[str]] = []
        self.rules: list[tuple[str, dict]] = []
        self.container_ids: dict[str, str] = {}

    def is_available(self) -> bool:  # noqa: PLR6301
        return self.available

    def run(self, args, **kwargs):  # noqa: ANN001, ANN003, ANN201
        args = list(args)
        self.calls.append(args)
        for key, result in self.rules:
            if key in args:
                return result
        return {"returncode": 0, "stdout": "", "stderr": ""}

    __call__ = run

    def add_rule(self, keyword: str, result: dict) -> None:
        self.rules.append((keyword, result))

    def matching(self, *keywords: str) -> list[list[str]]:
        return [call for call in self.calls if all(k in call for k in keywords)]

    def container_id_strict(self, instance_id: str, *, all_containers: bool = False):  # noqa: ARG002
        return self.container_ids.get(instance_id)
