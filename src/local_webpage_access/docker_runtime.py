"""Docker / Docker Compose 运行时封装（WBS-14）。

把 ``docker compose`` 子命令封装成可测试、可观测的 Python 接口：

* :meth:`DockerRuntime.build` / :meth:`up` / :meth:`stop` / :meth:`start` /
  :meth:`restart` / :meth:`down` / :meth:`logs` 对应 Compose 子命令；
* :meth:`container_id` / :meth:`image_id` / :meth:`bind_mounts` / :meth:`status`
  提供容器观测；
* :func:`is_available` / :func:`ensure_available` 检查 Docker 前置条件。

设计要点（对应 V1 设计说明第 13、14 节与 WBS-14）：

1. **stop 不删容器**（WBS-14.07/验收#2）：``stop`` 用 ``docker compose stop``，
   ``down`` 作为内部能力单独提供，不作为停止默认。
2. **stdout/stderr 落实例日志**（WBS-14.13）：build → ``logs/build.log``，
   up/start/restop → ``logs/run.log``，统一通过模块级 :func:`_execute` **流式**
   追加写入（BUG-229：命令结束前即可观察进度，避免误判卡死）。
3. **超时与失败**（WBS-14.12）：超时抛 :class:`DockerError`，非零退出抛
   :class:`DockerError` 并带 stderr 摘要。
4. **builds/events 落表**（WBS-14.14/15）：构造时传入 :class:`Registry` 即自动
   记录状态变化事件；``build()`` 传入 ``build_id`` 时按结果 finish 该 build 行。
   registry 为空时这些写入静默跳过，便于纯执行场景与单元测试。
5. **不依赖真实 Docker 做单元测试**：所有命令走模块级 :func:`_execute`，测试用
   monkeypatch 替换即可；真实 Docker 集成测试在 ``tests/test_docker_integration.py``
   用 skipif 守卫（WBS-14 交付物#4）。
"""

from __future__ import annotations

import contextlib
import filecmp
import ipaddress
import json
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from local_webpage_access.errors import DockerError, SchemaError
from local_webpage_access.logging import get_logger
from local_webpage_access.models import InstanceManifest
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.version_requirements import (
    MIN_COMPOSE_VERSION,
    MIN_DOCKER_VERSION,
    version_ge,
)

log = get_logger("docker.runtime")

_BUILD_TIMEOUT = 1800  # 镜像构建最久 30 分钟（小主机性能弱，留足余量）
_UP_TIMEOUT = 180
_STOP_TIMEOUT = 120
_QUERY_TIMEOUT = 60

# 实例日志文件名约定（与 hosting.py 保持一致）
_BUILD_LOG = "build.log"
_RUN_LOG = "run.log"

# BUG-204 / BUG-230：docker.sock 权限不足时的统一处置指引。
DOCKER_PERMISSION_HINT = (
    "请执行 `newgrp docker` 或注销后重新登录，"
    "然后执行 `lwa manager off && lwa manager on` 与 "
    "`lwa daemon off && lwa daemon on`，"
    "使 docker 组对 CLI / manager / daemon 同时生效"
)


def is_docker_permission_error(text: str | None) -> bool:
    """识别 docker.sock 权限失败（permission denied / 中文权限不足提示）。"""
    blob = (text or "").lower()
    if not blob:
        return False
    if "权限不足" in (text or ""):
        return True
    return (
        "permission denied" in blob
        or "connect: permission denied" in blob
        or ("docker.sock" in blob and "permission" in blob)
    )


# issue #14：Docker Hub 不可达错误的集中分类器。双信号保守匹配——
# registry 特征与网络特征必须同时命中，避免把 pip/npm 超时或普通构建
# 失败误判为 Hub 故障。CHK-261：registry 信号必须是 docker.io / registry-1.docker.io
# 主机，不能用通用 "failed to resolve source metadata"（ghcr.io / quay.io
# 超时也会出现该句，误报成 Hub 并建议配 Hub mirror）。
_REGISTRY_SIGNALS = (
    "registry-1.docker.io",
    "index.docker.io",
    "docker.io/",  # buildkit: load metadata for docker.io/library/python:3.13-slim
)
_NETWORK_SIGNALS = (
    "i/o timeout",
    "context deadline exceeded",
    "deadlineexceeded",
    "connection timed out",
    "tls handshake timeout",
    "no route to host",
    "no such host",  # DNS 解析失败（阻断/污染），处置与超时相同
)


def is_registry_timeout_error(text: str | None) -> bool:
    """识别 Docker Hub 不可达导致的拉取/构建超时（issue #14）。"""
    blob = (text or "").lower()
    if not blob:
        return False
    has_network = any(sig in blob for sig in _NETWORK_SIGNALS)
    has_registry = any(sig in blob for sig in _REGISTRY_SIGNALS)
    return has_network and has_registry


def extract_failed_registry_image(text: str | None) -> str | None:
    """尽力从 buildkit 输出提取失败的基础镜像名（如 ``python:3.13-slim``）。"""
    blob = text or ""
    m = re.search(
        r"docker\.io/library/([a-z0-9._-]+):([^\s\"']+)", blob, re.IGNORECASE
    )
    if m:
        return f"{m.group(1)}:{m.group(2)}"
    m = re.search(
        r"registry-1\.docker\.io/v2/library/([a-z0-9._-]+)/manifests/([^\s\"']+)",
        blob,
        re.IGNORECASE,
    )
    if m:
        return f"{m.group(1)}:{m.group(2)}"
    return None


def registry_timeout_hint(text: str | None) -> str:
    """命中 Hub 不可达特征时返回平台化处理指引，未命中返回空串（issue #14）。

    所有失败出口（CLI 异常 / builds.error_summary / 总超时异常）统一经
    此函数取指引，不在各分支拼字符串。不硬编码单一第三方 mirror，
    daemon 代理与 Docker Desktop 代理是不同配置层，分开表述。
    """
    if not is_registry_timeout_error(text):
        return ""
    lines = ["基础镜像拉取超时：Docker Hub 在当前网络可能不可达。"]
    image = extract_failed_registry_image(text)
    if image:
        lines.append(f"失败镜像：{image}。")
    lines += [
        "可按平台任选其一：",
        "- Linux/WSL：在 /etc/docker/daemon.json 配置 registry-mirrors"
        "（国内可选 DaoCloud、阿里云等公共加速器）后重启 Docker，"
        "或为 dockerd 配置 HTTP 代理（systemd drop-in）；",
        "- Docker Desktop（macOS/Windows）：Settings→Docker Engine 配置 "
        "registry-mirrors，或 Settings→Resources→Proxies 配置代理"
        "（daemon 代理与终端代理是两层配置）；",
        "- 离线环境：在可联网机器 docker pull 后 docker save | docker load 预置镜像。",
        "完整命令输出见该实例 logs/（build 为 build.log，up 为 run.log）。",
    ]
    return "\n".join(lines)


# BuildKit 构建输出的标志行：步骤失败/命令回显、进度步骤或 RPC 中断。
_BUILDKIT_PROCESS_RE = re.compile(
    r"(?m)^(?:#\d+ ERROR: process |(?:ERROR: failed to build: )?failed to solve: process |"
    r"#\d+\s+\[|failed to receive status:)"
)


def _clip_clean_tail(blob: str, room: int) -> str:
    """BUG-1064：无论是否有归因提示，BuildKit 输出都先去回显再按整行截尾。"""
    if not blob or room <= 0:
        return ""
    from local_webpage_access.build_diagnostics import strip_buildkit_echo

    source = blob
    if _BUILDKIT_PROCESS_RE.search(blob):
        actual = strip_buildkit_echo(blob, drop_trace=True)
        if actual.strip():
            source = actual
    head = source[-room:]
    if len(source) > room and "\n" in head:
        head = head.split("\n", 1)[1]  # 按字符截尾的首行是半行，丢掉
    return head


def _error_summary_with_hint(
    text: str | None, limit: int = 1200, *, proxy_env: dict[str, str] | None = None
) -> str:
    """失败摘要：分类诊断优先，其次 Hub 指引，再附原始尾部。

    ``proxy_env``：构建实际生效的环境（``subprocess_env(build_config)``）。
    None 表示未配置工作区代理、构建沿用父进程环境，诊断回退读进程
    ``os.environ``；配置 buildProxy 时必须传构建时使用的环境，否则网络类
    失败会误报「构建环境未设置 HTTP_PROXY/HTTPS_PROXY」。

    BuildKit 失败输出的原始尾部是 ``failed to solve: process "<长命令>"`` 的命令
    回显，真正的报错行在其之前：这类输出附的是去回显后的失败步骤输出。
    """
    from local_webpage_access.build_diagnostics import classify_build_failure

    blob = (text or "").strip()
    classified = classify_build_failure(blob)
    hint = registry_timeout_hint(blob)
    extras = [str(p) for p in (classified, hint) if p]
    networky = is_registry_timeout_error(blob) or any(
        sig in blob.lower() for sig in _NETWORK_SIGNALS
    )
    if networky:
        from local_webpage_access.build_sources import (
            diagnose_proxy_path,
            extract_download_sources,
        )

        extras.append(diagnose_proxy_path(env=proxy_env, command=blob))
        sources = extract_download_sources(blob)
        if sources:
            extras.append(
                "下载源：" + "、".join(sources[:4]) + "（失败冷却见工作区 run/source-health.json）"
            )
    extra = "\n".join(extras)
    if not extra:
        return _clip_clean_tail(blob, limit)
    room = max(0, limit - len(extra) - 4)
    head = _clip_clean_tail(blob, room) if room else ""
    summary = f"{extra}\n——\n{head}" if head else extra
    return summary[:limit]


def _record_failed_sources(workspace: Workspace, text: str | None) -> None:
    """DEV-145：仅在网络/Hub 失败路径记录源冷却，成功不清除历史失败。"""
    blob = text or ""
    if not is_registry_timeout_error(blob) and not any(
        sig in blob.lower() for sig in _NETWORK_SIGNALS
    ):
        return
    from local_webpage_access.build_sources import (
        extract_download_sources,
        record_source_failure,
    )

    sources = extract_download_sources(blob)
    if not sources and is_registry_timeout_error(blob):
        sources = ["docker.io"]
    for src in sources:
        try:
            record_source_failure(workspace, src, error=blob[:300])
        except OSError:
            log.debug("记录下载源失败状态失败：%s", src, exc_info=True)


def probe_docker_permission() -> str | None:
    """探测当前进程是否能访问 Docker。

    Returns:
        ``None`` 表示可达或非权限类失败（由调用方决定是否再查版本）；
        非空字符串表示本进程 docker.sock 权限不足，内容为可展示提示。
    """
    try:
        result = _execute(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            cwd=Path.cwd(),
            timeout=3,
        )
    except DockerError:
        return None
    if result.ok:
        return None
    blob = f"{result.stderr or ''}\n{result.stdout or ''}"
    if is_docker_permission_error(blob):
        return "Docker 权限不足（无法访问 docker.sock）：" + DOCKER_PERMISSION_HINT
    return None


@dataclass(frozen=True)
class _DaemonProxyInfo:
    urls: tuple[str, ...]
    is_desktop: bool


def _daemon_pull_proxy_info() -> _DaemonProxyInfo | None:
    """读取 daemon 拉镜像代理及 Docker Desktop 身份；探测失败返回 None。"""
    try:
        result = _execute(
            [
                "docker",
                "info",
                "--format",
                "{{println .HTTPProxy}}{{println .HTTPSProxy}}{{println .OperatingSystem}}",
            ],
            cwd=Path.cwd(),
            timeout=10,
        )
    except DockerError:
        return None
    if not result.ok:
        return None
    lines = result.stdout.splitlines()
    urls = tuple(
        dict.fromkeys(
            line.strip()
            for line in lines[:2]
            if line.strip() and line.strip() != "<no value>"
        )
    )
    operating_system = lines[2].strip().lower() if len(lines) > 2 else ""
    return _DaemonProxyInfo(urls=urls, is_desktop="docker desktop" in operating_system)


def _daemon_pull_uses_proxy() -> bool | None:
    """探测 daemon 侧是否已配置代理；探测失败返回 None。"""
    info = _daemon_pull_proxy_info()
    return None if info is None else bool(info.urls)


def _is_loopback_proxy_url(url: str) -> bool:
    """判断代理地址是否指向回环；daemon 返回的地址畸形时按“否”处理，不得阻断构建。"""
    from urllib.parse import urlparse

    try:
        host = (urlparse(url if "://" in url else f"//{url}").hostname or "").strip().lower()
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_http_proxy_url(url: str) -> bool:
    """代理地址是否可作为工作区 buildProxy（http/https；无 scheme 视为 http）。"""
    scheme = url.split("://", 1)[0].strip().lower() if "://" in url else "http"
    return scheme in {"http", "https"}


# ---- 结果数据类 --------------------------------------------------------------


@dataclass
class ComposeResult:
    """单次 Compose 子命令的执行结果。"""

    args: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass
class ContainerStatus:
    """容器观测快照（WBS-14.11）。"""

    service: str = ""
    name: str = ""
    container_id: str | None = None
    image: str = ""
    state: str = ""  # running / exited / restarting / paused / created ...
    status_text: str = ""  # "Up 5 minutes" / "Exited (0) ..."
    health: str | None = None
    ports: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @property
    def is_running(self) -> bool:
        return self.state == "running"


@dataclass(frozen=True)
class BindMount:
    """容器 bind mount 观测条目（BUG-421 / DEV-094）。"""

    source: str
    destination: str
    type: str = "bind"


# ---- 模块级执行器 ------------------------------------------------------------


def _execute(
    args: list[str],
    *,
    cwd: Path,
    log_path: Path | None = None,
    timeout: int = _QUERY_TIMEOUT,
    env: dict[str, str] | None = None,
) -> ComposeResult:
    """执行外部命令（WBS-14.12 超时/失败处理、WBS-14.13 日志）。

    Args:
        args: 命令参数列表（不走 shell，避免注入）。
        cwd: 工作目录。
        log_path: 若提供，把命令与 stdout/stderr **流式**追加写入该文件
            （BUG-229：构建期即可 ``lwa logs --category build`` 观察进度）。
        timeout: 超时秒数。

    Returns:
        :class:`ComposeResult`。

    Raises:
        DockerError: 命令未找到、超时。
    """
    if log_path is not None:
        return _execute_streaming(args, cwd=cwd, log_path=log_path, timeout=timeout, env=env)
    return _execute_captured(args, cwd=cwd, timeout=timeout, env=env)


def _execute_captured(
    args: list[str],
    *,
    cwd: Path,
    timeout: int,
    env: dict[str, str] | None = None,
) -> ComposeResult:
    """无日志路径时整段捕获（查询类短命令）。"""
    try:
        cp = subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except FileNotFoundError as exc:
        raise DockerError(
            "docker 命令未找到：请确认 Docker 已安装且 docker 在 PATH 中",
            command=list(args),
        ) from exc
    except OSError as exc:
        # 评审-组3：与流式执行器对齐，OSError 统一转 DockerError
        raise DockerError(f"docker 命令执行失败：{exc}", command=list(args)) from exc
    except subprocess.TimeoutExpired as exc:
        raise DockerError(
            f"命令超时（{timeout}s）：{' '.join(args)}",
            command=list(args),
            timeout=timeout,
        ) from exc
    return ComposeResult(
        args=list(args),
        returncode=cp.returncode,
        stdout=cp.stdout or "",
        stderr=cp.stderr or "",
    )


def _execute_streaming(
    args: list[str],
    *,
    cwd: Path,
    log_path: Path,
    timeout: int,
    env: dict[str, str] | None = None,
) -> ComposeResult:
    """有日志路径时先写命令头，再边跑边追加输出（BUG-229 / IMP-039）。

    stderr 合并进 stdout 写入日志；以独立进程组运行，超时/取消时 TERM→KILL 整树。
    """
    from local_webpage_access.build_process import (
        current_build_instance_id,
        current_build_token,
        get_build_process_hub,
        kill_process_tree,
        popen_new_session_kwargs,
        worker_identity_token,
    )
    from local_webpage_access.errors import BuildCancelled
    from local_webpage_access.logs import open_append

    log_path.parent.mkdir(parents=True, exist_ok=True)
    chunks: list[str] = []
    hub = get_build_process_hub()
    instance_id = current_build_instance_id()
    build_token = current_build_token()

    def _should_cancel() -> bool:
        if instance_id is None:
            return False
        if hub.is_cancel_requested(instance_id):
            return True
        try:
            from local_webpage_access.build_queue import _gates

            for gate in list(_gates.values()):
                if build_token is not None and gate.is_cancel_requested(
                    instance_id, build_token=build_token
                ):
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    try:
        with open_append(log_path) as fh:
            from local_webpage_access.build_sources import write_build_segment

            write_build_segment(
                fh,
                instance_id=instance_id or "-",
                attempt=str(build_token or "docker"),
                command=" ".join(args),
                owner="system",
            )
            try:
                proc = subprocess.Popen(
                    args,
                    cwd=str(cwd),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                    **popen_new_session_kwargs(),
                )
            except FileNotFoundError as exc:
                raise DockerError(
                    "docker 命令未找到：请确认 Docker 已安装且 docker 在 PATH 中",
                    command=list(args),
                ) from exc
            except OSError as exc:
                # 评审-组3：PermissionError 等 OSError 也按 Docker 执行失败统一包装
                raise DockerError(
                    f"docker 命令执行失败：{exc}",
                    command=list(args),
                ) from exc

            identity = worker_identity_token(" ".join(args))
            if instance_id is not None:
                hub.register(instance_id, proc, identity=identity)
                _persist_docker_worker(instance_id, proc, identity)

            assert proc.stdout is not None
            stdout = proc.stdout
            line_q: queue.Queue[str | None] = queue.Queue()

            def _reader() -> None:
                try:
                    for line in iter(stdout.readline, ""):
                        line_q.put(line)
                finally:
                    line_q.put(None)
                    # 审查 L4：kill 失败时 readline 可能卡住；显式关闭可让
                    # reader 尽快退出，避免多次取消后 fd 累积。
                    with contextlib.suppress(Exception):
                        stdout.close()

            reader = threading.Thread(target=_reader, name="lwa-docker-exec-reader", daemon=True)
            reader.start()

            deadline = time.monotonic() + timeout
            timed_out = False
            cancelled = False
            try:
                while True:
                    if _should_cancel():
                        cancelled = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    try:
                        line = line_q.get(timeout=min(0.2, remaining))
                    except queue.Empty:
                        continue
                    if line is None:
                        break
                    chunks.append(line)
                    fh.write(line)
                    fh.flush()
            finally:
                if timed_out or cancelled:
                    kill_process_tree(proc)
                while True:
                    try:
                        item = line_q.get_nowait()
                    except queue.Empty:
                        break
                    if item is None:
                        break
                    chunks.append(item)
                    fh.write(item)
                    fh.flush()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    kill_process_tree(proc)
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=5)
                reader.join(timeout=5.0)
                with contextlib.suppress(Exception):
                    if proc.stdout is not None and not proc.stdout.closed:
                        proc.stdout.close()
                if instance_id is not None:
                    hub.unregister(instance_id, proc)
                    _clear_docker_worker(instance_id)

            if cancelled:
                raise BuildCancelled(
                    f"构建已取消：{' '.join(args)}",
                    command=list(args),
                    instance_id=instance_id,
                )
            if timed_out:
                # issue #14：总超时此前只抛"命令超时"，已捕获的部分输出（可能
                # 含 buildkit 的 registry 超时原文）被丢弃——带进消息尾部并
                # 过集中分类器，Hub 不可达时给出平台化指引。
                partial = "".join(chunks)
                tail = partial.strip().splitlines()[-10:]
                summary = f"命令超时（{timeout}s）：{' '.join(args)}"
                if tail:
                    summary += "\n" + "\n".join(tail)
                hint = registry_timeout_hint(partial)
                if hint:
                    summary += "\n——\n" + hint
                raise DockerError(
                    summary,
                    command=list(args),
                    timeout=timeout,
                )
            returncode = proc.returncode if proc.returncode is not None else -1
    except (DockerError, BuildCancelled):
        raise

    out = "".join(chunks)
    return ComposeResult(args=list(args), returncode=returncode, stdout=out, stderr="")


def _persist_docker_worker(instance_id: str, proc: subprocess.Popen, identity: str) -> None:
    try:
        import os
        import sys

        pgid = None
        if sys.platform != "win32":
            with contextlib.suppress(ProcessLookupError):
                pgid = os.getpgid(proc.pid)
        from local_webpage_access.build_process import current_build_token
        from local_webpage_access.build_queue import _gates

        build_token = current_build_token()
        if build_token is None:
            return
        for gate in list(_gates.values()):
            gate.update_build_task(
                instance_id,
                build_token=build_token,
                worker_pid=proc.pid,
                worker_pgid=pgid,
                worker_identity=identity,
            )
    except Exception:  # noqa: BLE001
        log.debug("持久化 docker worker 失败", exc_info=True)


def _clear_docker_worker(instance_id: str) -> None:
    try:
        from local_webpage_access.build_process import current_build_token
        from local_webpage_access.build_queue import _gates

        build_token = current_build_token()
        if build_token is None:
            return
        for gate in list(_gates.values()):
            gate.update_build_task(instance_id, build_token=build_token, clear_worker=True)
    except Exception:  # noqa: BLE001
        pass


def _terminate_execute_process(proc: subprocess.Popen) -> None:
    """尽力终止 ``_execute_streaming`` 子进程树（超时/异常路径）。"""
    from local_webpage_access.build_process import kill_process_tree

    kill_process_tree(proc)


def _require_ok(
    result: ComposeResult,
    *,
    action: str,
    instance_id: str,
    log_path: Path | None = None,
) -> ComposeResult:
    """非零退出统一转 :class:`DockerError`，带 stderr 摘要。

    ``log_path``（BUG-875）：命令输出写入的日志文件——非零退出时把路径附进
    消息，用户可直接定位细节日志（如镜像构建的 apps/<id>/logs/build.log）。
    """
    if result.ok:
        return result
    summary = _error_summary_with_hint(result.stderr or result.stdout) or (
        f"exit {result.returncode}"
    )
    message = (
        f"Docker {action} 失败（实例 {instance_id}，exit {result.returncode}）：{summary}"
    )
    if log_path is not None:
        message += f"；详细日志见 {log_path}"
    raise DockerError(
        message,
        instance_id=instance_id,
        action=action,
        returncode=result.returncode,
        stderr=result.stderr,
    )


# ---- DockerRuntime ----------------------------------------------------------


def _merge_tree_keep_host(
    staged: Path, host_dir: Path, *, seed_dir: Path | None = None
) -> tuple[int, list[str]]:
    """补齐容器文件；真实宿主数据优先，仍与源码种子相同的文件可被救援替换。"""
    copied = 0
    conflicts: list[str] = []
    if host_dir.is_symlink():
        raise DockerError(f"instance 救援目标不能是符号链接：{host_dir}")
    host_dir.mkdir(parents=True, exist_ok=True)
    # 留有事务目录说明之前未能完成恢复，不能把残留文件当成宿主业务数据重试。
    transaction = host_dir / ".lwa-rescue-pending"
    if transaction.exists() or transaction.is_symlink():
        raise DockerError(f"instance 救援有未完成事务，请人工核对备份：{transaction}")
    files: dict[Path, tuple[Path, Path]] = {}
    replaceable: set[Path] = set()
    sidecars = ("-wal", "-shm", "-journal")
    for src in staged.rglob("*"):
        if not src.is_file() or src.is_symlink():
            continue
        rel = src.relative_to(staged)
        if any(part == ".." for part in rel.parts):
            continue
        if rel.parts[0] == transaction.name:
            raise DockerError(f"instance 救援来源包含保留事务路径：{rel}")
        dest = host_dir / rel
        if dest.is_symlink() or not dest.resolve().is_relative_to(host_dir.resolve()):
            raise DockerError(f"instance 救援目标包含符号链接或越界：{dest}")
        files[rel] = (src, dest)
        if dest.exists():
            seed = seed_dir / rel if seed_dir is not None else None
            if (
                seed is not None and seed.is_file() and not seed.is_symlink()
                and dest.is_file() and not dest.is_symlink()
                and filecmp.cmp(dest, seed, shallow=False)
                and not any(
                    dest.with_name(dest.name + suffix).exists()
                    for suffix in sidecars
                )
            ):
                replaceable.add(rel)
    # 先确定冲突归属，再复制；保留宿主主库时不能混入容器的 WAL/SHM/journal。
    # 必须在任何写入之前计算，避免结果取决于 rglob 的主库/边车遍历顺序。
    blocked_sidecars = set()
    for rel in files:
        for suffix in sidecars:
            if rel.name.endswith(suffix):
                base = rel.with_name(rel.name[:-len(suffix)])
                if (host_dir / base).exists() and base not in replaceable:
                    blocked_sidecars.add(rel)
    # BUG-920：先在同一文件系统完整准备所有文件，部分复制失败不触碰宿主。
    # 提交仅用重命名；种子原件也用重命名备份，磁盘满时恢复不再复制文件内容。
    pending: list[tuple[Path, Path]] = []
    for rel, (src, dest) in files.items():
        if rel in blocked_sidecars or (dest.exists() and rel not in replaceable):
            conflicts.append(rel.as_posix())
        else:
            pending.append((src, dest))
    if not pending:
        return 0, conflicts
    transaction.mkdir()
    written: list[tuple[Path, Path | None]] = []
    preserve_backup = False
    try:
        for src, dest in pending:
            prepared = transaction / "new" / dest.relative_to(host_dir)
            prepared.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, prepared)
        for _, dest in pending:
            dest.parent.mkdir(parents=True, exist_ok=True)
            rel = dest.relative_to(host_dir)
            backup = transaction / "old" / rel if dest.exists() else None
            if backup is not None:
                backup.parent.mkdir(parents=True, exist_ok=True)
            # 先登记再移动：移动成功后的中断也必须能找到原件。
            written.append((dest, backup))
            if backup is not None:
                dest.replace(backup)
            (transaction / "new" / rel).replace(dest)
            copied += 1
    except BaseException as exc:
        # 包括用户中断；恢复过程中再次中断时，finally 也不得删除备份。
        preserve_backup = True
        rollback_failed = False
        for dest, backup in reversed(written):
            try:
                if backup is None:
                    dest.unlink(missing_ok=True)
                elif backup.exists():
                    backup.replace(dest)
            except OSError:
                rollback_failed = True
                log.exception("instance 救援回滚失败（%s），备份保留在 %s", dest, transaction)
        if rollback_failed:
            raise DockerError(
                f"instance 救援回滚未完成，已保留备份并禁止自动重试：{transaction}"
            ) from exc
        preserve_backup = False
        raise
    finally:
        if not preserve_backup:
            shutil.rmtree(transaction)
    return copied, conflicts


class DockerRuntime:
    """封装单个工作区下所有实例的 Docker Compose 操作。

    Args:
        workspace: 工作区。
        registry: 可选 registry；提供后会自动记录状态变化事件与构建结果。
    """

    def __init__(self, workspace: Workspace, registry: Registry | None = None) -> None:
        self.workspace = workspace
        self.registry = registry

    # ---- 前置条件（WBS-14.01）---------------------------------------------

    @staticmethod
    def is_available() -> bool:
        """检查 docker 与 compose 插件是否可用且版本满足下限（不抛异常）。"""
        try:
            DockerRuntime._ensure_version_requirements()
        except DockerError:
            return False
        return True

    @staticmethod
    def _ensure_version_requirements() -> None:
        """校验 Docker server 与 Compose 版本下限。"""
        docker_result = _execute(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            cwd=Path.cwd(),
            timeout=10,
        )
        if not docker_result.ok:
            err_blob = f"{docker_result.stderr or ''}\n{docker_result.stdout or ''}"
            # BUG-204 / BUG-230：组权限未刷新时给出 newgrp + 重启 manager/daemon 指引
            if is_docker_permission_error(err_blob):
                raise DockerError(
                    "Docker 权限不足（无法访问 docker.sock）：" + DOCKER_PERMISSION_HINT,
                )
            raise DockerError(
                "Docker 不可用：请确认 Docker 已安装、dockerd 正在运行、且当前用户在 docker 组中"
                "（刚装完可试 `newgrp docker` 或重新登录，并重启 manager/daemon）",
            )
        docker_version = (docker_result.stdout or "").strip()
        if not version_ge(docker_version, MIN_DOCKER_VERSION):
            raise DockerError(
                f"Docker server {docker_version} 不满足最低要求 ≥ {MIN_DOCKER_VERSION}",
            )
        compose_result = _execute(
            ["docker", "compose", "version", "--short"],
            cwd=Path.cwd(),
            timeout=10,
        )
        if not compose_result.ok:
            raise DockerError(
                "Docker Compose 不可用：请安装 `docker compose` 插件",
            )
        compose_version = (compose_result.stdout or "").strip()
        if not version_ge(compose_version, MIN_COMPOSE_VERSION):
            raise DockerError(
                f"Docker Compose {compose_version} 不满足最低要求 ≥ {MIN_COMPOSE_VERSION}",
            )

    @classmethod
    def ensure_available(cls) -> None:
        """检查 Docker 可用性与版本下限，不可用时抛 :class:`DockerError`。"""
        cls._ensure_version_requirements()

    # ---- 构建与生命周期（WBS-14.02~07）-----------------------------------

    def build(
        self,
        instance_id: str,
        *,
        build_id: int | None = None,
        log_path: Path | None = None,
        timeout: int | None = None,
    ) -> ComposeResult:
        """``docker compose build``（WBS-14.02 / .14 / .13）。

        Args:
            instance_id: 实例 id。
            build_id: 若提供且 registry 已设置，按结果 finish 该 build 行。
            log_path: 默认 ``logs/build.log``。
            timeout: 构建超时秒数；None 时取工作区配置 ``buildTimeout``
                （默认 1800，BUG-988——慢网络宿主 apk 层/大依赖项目可调高）。
        """
        log_path = log_path or self.workspace.app_logs(instance_id) / _BUILD_LOG
        from local_webpage_access.build_proxy import subprocess_env
        from local_webpage_access.config import load_config

        build_config = load_config(self.workspace)
        if timeout is None:
            timeout = int(getattr(build_config, "buildTimeout", 0) or _BUILD_TIMEOUT)
        proxy_env = subprocess_env(build_config)
        daemon_proxy = (
            _daemon_pull_proxy_info()
            if proxy_env is not None or sys.platform == "linux"
            else None
        )
        if proxy_env is not None:
            proxy = build_config.buildProxy
            log.info(
                "镜像构建使用工作区代理 %s",
                proxy.redacted_url(),
            )
            if proxy.uses_host_network():
                log.info("镜像构建使用宿主网络（buildProxy.network=host），可直接访问宿主回环代理")
            elif proxy.uses_loopback_host():
                # BUG-968：容器内安装改经 host.docker.internal 访问宿主机，
                # 代理只监听 127.0.0.1 时仍会连接失败，必须提前说清。
                from local_webpage_access.config import HOST_GATEWAY_NAME

                log.warning(
                    "代理 %s 指向宿主机回环：容器内安装将改用 %s 访问宿主机，"
                    "请确认代理允许来自宿主机网络的连接"
                    "（如开启「允许局域网连接」/监听 0.0.0.0）；"
                    "原生 Linux Docker 上代理仅监听 127.0.0.1 时桥接网络不可达，"
                    "可设置 buildProxy.network: host",
                    proxy.redacted_url(),
                    HOST_GATEWAY_NAME,
                )
            if daemon_proxy is not None and not daemon_proxy.urls:
                # BUG-971：基础镜像由 daemon/BuildKit 拉取，CLI 环境对 daemon
                # 无效——honest 告警，不承诺该地址覆盖拉镜像链路。
                log.warning(
                    "基础镜像拉取由 Docker daemon 执行，不会使用工作区代理 %s；"
                    "若拉镜像需要代理，请配置 Docker daemon/Desktop 代理或 "
                    "registry-mirrors（容器内安装命令不受影响）",
                    proxy.redacted_url(),
                )
        elif (
            sys.platform == "linux"
            and daemon_proxy is not None
            and not daemon_proxy.is_desktop
            and any(_is_loopback_proxy_url(url) for url in daemon_proxy.urls)
        ):
            loopback_urls = [url for url in daemon_proxy.urls if _is_loopback_proxy_url(url)]
            if any(_is_http_proxy_url(url) for url in loopback_urls):
                log.warning(
                    "检测到仅 daemon 使用回环代理：该配置可帮助拉取基础镜像，但默认桥接构建容器"
                    "无法访问宿主回环地址。需要经代理下载依赖时，请在工作区启用相同代理并设置 "
                    "buildProxy.network: host；可直连时则不要启用工作区构建代理"
                )
            else:
                # 工作区 buildProxy 只接受 http/https（pip 无 SOCKS 依赖），
                # 不能建议“启用相同代理”——该地址保存时会被校验拒绝。
                log.warning(
                    "检测到仅 daemon 使用回环 SOCKS 代理：该配置可帮助拉取基础镜像，但默认桥接"
                    "构建容器无法访问宿主回环地址，且工作区构建代理不支持 socks 协议。"
                    "需要经代理下载依赖时，请改用该代理软件提供的 http:// 端口作为工作区代理"
                    "并设置 buildProxy.network: host；可直连时则不要启用工作区构建代理"
                )
        try:
            result = _execute(
                self._compose_cmd(instance_id, "build"),
                cwd=self.workspace.app_dir(instance_id),
                log_path=log_path,
                timeout=timeout,
                env=proxy_env,
            )
        except Exception as exc:
            from local_webpage_access.errors import BuildCancelled

            if isinstance(exc, BuildCancelled):
                if build_id is not None and self.registry is not None:
                    self.registry.finish_build(
                        build_id,
                        status="cancelled",
                        error_summary=str(exc)[:500],
                    )
                self._event(instance_id, "build_cancel", "镜像构建已取消")
            elif build_id is not None and self.registry is not None:
                # 评审-组3：超时（DockerError）等异常此前不收尾 builds 行，
                # 管理页该构建永久显示"进行中"；统一 finish failed。
                # issue #14：摘要经集中分类器，Hub 不可达时带平台化指引。
                self.registry.finish_build(
                    build_id,
                    status="failed",
                    error_summary=_error_summary_with_hint(str(exc), proxy_env=proxy_env),
                )
            _record_failed_sources(self.workspace, str(exc))
            raise
        if build_id is not None and self.registry is not None:
            if result.ok:
                self.registry.finish_build(build_id, status="success")
            else:
                self.registry.finish_build(
                    build_id,
                    status="failed",
                    error_summary=_error_summary_with_hint(
                        result.stderr or result.stdout, proxy_env=proxy_env
                    ),
                )
        if not result.ok:
            _record_failed_sources(self.workspace, result.stderr or result.stdout)
            self._event(instance_id, "error", f"镜像构建失败（exit {result.returncode}）")
            # `_require_ok` 在非 ok 时必抛 DockerError；勿用 raise 包返回值（mypy）。
            _require_ok(result, action="build", instance_id=instance_id, log_path=log_path)
        return result

    def up(
        self,
        instance_id: str,
        *,
        detached: bool = True,
        log_path: Path | None = None,
        timeout: int = _UP_TIMEOUT,
        force_recreate: bool = False,
    ) -> ComposeResult:
        """``docker compose up``（WBS-14.03）。默认 ``-d`` 后台启动。"""
        args = self._compose_cmd(instance_id, "up")
        if force_recreate:
            args.append("--force-recreate")
        if detached:
            args.append("-d")
        result = _execute(
            args,
            cwd=self.workspace.app_dir(instance_id),
            log_path=log_path or self.workspace.app_logs(instance_id) / _RUN_LOG,
            timeout=timeout,
        )
        result = _require_ok(result, action="up", instance_id=instance_id)
        self._event(instance_id, "start", "容器已通过 docker compose up 启动")
        return result

    def stop(
        self,
        instance_id: str,
        *,
        log_path: Path | None = None,
        timeout: int = _STOP_TIMEOUT,
    ) -> ComposeResult:
        """``docker compose stop``（WBS-14.04）——停止但不删除容器。"""
        result = _execute(
            self._teardown_cmd(instance_id, "stop"),
            cwd=self.workspace.app_dir(instance_id),
            log_path=log_path or self.workspace.app_logs(instance_id) / _RUN_LOG,
            timeout=timeout,
        )
        result = _require_ok(result, action="stop", instance_id=instance_id)
        self._event(instance_id, "stop", "容器已停止（compose stop，容器与卷保留）")
        return result

    def start(
        self,
        instance_id: str,
        *,
        log_path: Path | None = None,
        timeout: int = _UP_TIMEOUT,
    ) -> ComposeResult:
        """``docker compose start``（WBS-14.05）——从 stopped 状态恢复。"""
        result = _execute(
            self._compose_cmd(instance_id, "start"),
            cwd=self.workspace.app_dir(instance_id),
            log_path=log_path or self.workspace.app_logs(instance_id) / _RUN_LOG,
            timeout=timeout,
        )
        result = _require_ok(result, action="start", instance_id=instance_id)
        self._event(instance_id, "start", "容器已从 stopped 状态恢复运行")
        return result

    def restart(
        self,
        instance_id: str,
        *,
        log_path: Path | None = None,
        timeout: int = _UP_TIMEOUT,
    ) -> ComposeResult:
        """``docker compose restart``（WBS-14.06）。"""
        result = _execute(
            self._compose_cmd(instance_id, "restart"),
            cwd=self.workspace.app_dir(instance_id),
            log_path=log_path or self.workspace.app_logs(instance_id) / _RUN_LOG,
            timeout=timeout,
        )
        result = _require_ok(result, action="restart", instance_id=instance_id)
        self._event(instance_id, "restart", "容器已重启")
        return result

    def down(
        self,
        instance_id: str,
        *,
        remove_volumes: bool = False,
        log_path: Path | None = None,
        timeout: int = _STOP_TIMEOUT,
    ) -> ComposeResult:
        """``docker compose down``（WBS-14.07）——内部能力，**不作为 stop 默认**。

        会删除容器与网络；``remove_volumes=True`` 同时删命名卷。
        实例的 bind mount（``data/``）不受影响。
        """
        args = self._teardown_cmd(instance_id, "down")
        if remove_volumes:
            args.append("-v")
        result = _execute(
            args,
            cwd=self.workspace.app_dir(instance_id),
            log_path=log_path or self.workspace.app_logs(instance_id) / _RUN_LOG,
            timeout=timeout,
        )
        result = _require_ok(result, action="down", instance_id=instance_id)
        self._event(instance_id, "down", "容器已 down（容器与网络已清理）")
        return result

    def remove_image(self, image: str) -> ComposeResult:
        """best-effort 删除实例镜像（purge 磁盘回收，BUG-345）。"""
        result = _execute(
            ["docker", "image", "rm", image],
            cwd=self.workspace.root,
            timeout=_QUERY_TIMEOUT,
        )
        return result

    # ---- 数据迁移（BUG-205）------------------------------------------------

    def rescue_container_data(
        self,
        instance_id: str,
        host_data: Path,
        candidate_paths: list[str],
        *,
        log_path: Path | None = None,
    ) -> int:
        """重建 ``down`` 前把容器内数据 best-effort 救出到宿主 ``data/``（BUG-205）。

        既有实例的数据库可能写在容器可写层（旧版未挂载 data/，或挂载路径与新版不同），
        直接 ``down`` 删容器会丢失。本方法在宿主 ``host_data`` 为空时，按候选容器内
        路径（见 :func:`compose.container_data_paths`）用 ``docker cp`` 拷出，命中第一个
        非空路径即止；``host_data`` 已有内容则跳过（挂载本身已持久化，无需迁移）。

        ``docker cp`` 对已停止但未删除的容器同样可用，故容器 running 与否均可。
        返回救出的文件数（0 表示无需/未能迁移）。任何失败仅记日志、不抛错——迁移是
        保护性措施，不得阻断重建。
        """
        # 宿主 data/ 已有内容 → 挂载已持久化，无需迁移
        try:
            if host_data.is_dir() and any(host_data.iterdir()):
                return 0
        except OSError:
            return 0
        # BUG-318：stopped 容器对默认 ps -q 不可见，救援必须 --all。
        cid = self.container_id(instance_id, all_containers=True)
        if not cid:
            return 0
        host_data.mkdir(parents=True, exist_ok=True)
        run_log = log_path or self.workspace.app_logs(instance_id) / _RUN_LOG
        for src in candidate_paths:
            # "src/." 拷目录内容到 host_data（而非把 src 自身作为子目录）
            cp_src = src.rstrip("/") + "/."
            result = _execute(
                ["docker", "cp", f"{cid}:{cp_src}", str(host_data) + "/"],
                cwd=self.workspace.app_dir(instance_id),
                log_path=run_log,
                timeout=_QUERY_TIMEOUT,
            )
            if result.ok and any(host_data.iterdir()):
                count = sum(1 for p in host_data.rglob("*") if p.is_file())
                log.warning(
                    "BUG-205：从容器 %s:%s 救出 %d 个数据文件 → %s",
                    cid,
                    src,
                    count,
                    host_data,
                )
                self._event(
                    instance_id,
                    "migrate",
                    f"重建前救出容器数据 {count} 个文件（{src}）→ {host_data}",
                )
                return count
        return 0

    def rescue_bound_directory(
        self,
        instance_id: str,
        host_dir: Path,
        container_path: str,
        *,
        log_path: Path | None = None,
        seed_dir: Path | None = None,
    ) -> int:
        """把容器内某个目录里宿主还没有的文件拷进 ``host_dir``（BUG-912）。

        与 :meth:`rescue_container_data` 不同：父级 ``data/`` 非空不能当成这份
        目录已经持久化。宿主已有的同名业务文件保留；若仍与源码种子
        逐字节相同，则优先救援容器内的版本，避免种子遮住真实数据库。
        """
        cid = self.container_id_strict(instance_id, all_containers=True)
        if not cid:
            return 0
        host_dir.mkdir(parents=True, exist_ok=True)
        run_log = log_path or self.workspace.app_logs(instance_id) / _RUN_LOG
        import tempfile

        with tempfile.TemporaryDirectory(prefix="lwa-instance-") as tmp:
            staged = Path(tmp)
            result = _execute(
                ["docker", "cp", f"{cid}:{container_path.rstrip('/')}/.", f"{staged}/"],
                cwd=self.workspace.app_dir(instance_id),
                log_path=run_log,
                timeout=_QUERY_TIMEOUT,
            )
            if not result.ok:
                # 仅 Docker 明确报告目录不存在时视为无数据；权限、daemon、
                # 超时等错误不能伪装成空目录后继续删除旧容器。
                detail = (result.stderr or "").strip()
                if "could not find the file" in detail.lower():
                    return 0
                raise DockerError(
                    f"实例 {instance_id} 数据救援失败（{container_path}）：{detail[:200]}",
                    instance_id=instance_id,
                )
            copied, conflicts = _merge_tree_keep_host(staged, host_dir, seed_dir=seed_dir)
        if conflicts:
            log.warning(
                "实例 %s 从容器 %s 救援时保留宿主已有文件：%s",
                instance_id,
                container_path,
                ", ".join(conflicts[:8]),
            )
        if copied:
            self._event(
                instance_id,
                "migrate",
                f"重建前救出容器 {container_path} 的 {copied} 个新文件 → {host_dir}",
            )
        return copied

    # ---- 日志（WBS-14.08）-------------------------------------------------

    def logs(
        self,
        instance_id: str,
        *,
        tail: int = 200,
        since: str | None = None,
    ) -> str:
        """``docker compose logs``，返回最近 ``tail`` 行（WBS-14.08）。"""
        args = self._compose_cmd(instance_id, "logs", "--no-color", "--tail", str(tail))
        if since:
            args += ["--since", since]
        result = _execute(
            args,
            cwd=self.workspace.app_dir(instance_id),
            timeout=_QUERY_TIMEOUT,
        )
        # logs 即便容器已退出也可能返回 0；非零才报错
        if not result.ok:
            raise DockerError(
                f"获取日志失败（实例 {instance_id}，exit {result.returncode}）：{result.stderr.strip()}",
                instance_id=instance_id,
            )
        return result.stdout

    # ---- 观测（WBS-14.09~11）---------------------------------------------

    def container_id(self, instance_id: str, *, all_containers: bool = False) -> str | None:
        """查询 service 容器 id（WBS-14.09）。

        默认 ``docker compose ps -q``（仅运行中）。``all_containers=True`` 时加
        ``--all``，以便数据救援识别已停止但尚未删除的容器（BUG-318）。

        查询失败（daemon 瞬断/超时/Compose 错误）与"无容器"都返回 None；
        fail-safe 场景（如挂载漂移检查）必须改用 :meth:`container_id_strict`
        区分两者（BUG-429）。
        """
        try:
            return self.container_id_strict(instance_id, all_containers=all_containers)
        except DockerError:
            return None

    def container_id_strict(self, instance_id: str, *, all_containers: bool = False) -> str | None:
        """严格版 :meth:`container_id`：仅"查询成功但无容器"返回 None。

        查询失败（非零退出）抛 :class:`DockerError`——调用方须 fail-safe，
        禁止把查询失败当作"无容器"进而跳过安全检查（BUG-429）。
        Compose 尚未生成或丢失时，按 manifest 的固定 project/service labels
        严格查询 Docker；文件缺失本身不能证明旧容器及其数据不存在。
        """
        ps_args = ("ps", "--all", "-q") if all_containers else ("ps", "-q")
        missing_compose = not self.workspace.app_compose_path(instance_id).exists()
        if missing_compose:
            project, service = self._missing_compose_identity(instance_id)
            command = [
                "docker", *ps_args,
                "--filter", f"label=com.docker.compose.project={project}",
                "--filter", f"label=com.docker.compose.service={service}",
            ]
        else:
            command = self._compose_cmd(instance_id, *ps_args)
        result = _execute(
            command,
            cwd=self.workspace.app_dir(instance_id),
            timeout=_QUERY_TIMEOUT,
        )
        if not result.ok:
            summary = (result.stderr or result.stdout or "").strip()[:300]
            raise DockerError(
                f"查询容器失败（实例 {instance_id}，{'docker ps' if missing_compose else 'compose ps'}，"
                f"exit {result.returncode}）：{summary or '无详细输出'}",
                instance_id=instance_id,
                action="ps",
            )
        cid = result.stdout.strip().splitlines()
        if missing_compose and len(cid) > 1:
            raise DockerError(
                f"查询容器失败（实例 {instance_id}）：同一 project/service 匹配多个容器，已中止",
                instance_id=instance_id, action="ps",
            )
        return cid[0] if cid else None

    def image_id(self, instance_id: str) -> str | None:
        """查询镜像 id（WBS-14.10）。

        优先用容器 inspect 取 ``.Image``；容器不存在时用
        ``docker compose config --images`` 取渲染后配置中的镜像引用，再
        ``docker image inspect`` 解析为镜像 ID（BUG-425：``compose images`` 只
        列出已创建容器所使用的镜像，容器不存在时通常返回空，不能作为兜底）。
        """
        cid = self.container_id(instance_id)
        if cid:
            r = _execute(
                ["docker", "inspect", cid, "--format", "{{.Image}}"],
                cwd=self.workspace.app_dir(instance_id),
                timeout=_QUERY_TIMEOUT,
            )
            if r.ok and r.stdout.strip():
                return r.stdout.strip()

        r = _execute(
            self._compose_cmd(instance_id, "config", "--images"),
            cwd=self.workspace.app_dir(instance_id),
            timeout=_QUERY_TIMEOUT,
        )
        if not r.ok:
            return None
        refs = [line.strip() for line in r.stdout.splitlines() if line.strip()]
        if not refs:
            return None
        ir = _execute(
            ["docker", "image", "inspect", refs[0], "--format", "{{.Id}}"],
            cwd=self.workspace.app_dir(instance_id),
            timeout=_QUERY_TIMEOUT,
        )
        if ir.ok and ir.stdout.strip():
            return ir.stdout.strip()
        return None

    def container_env(self, instance_id: str) -> dict[str, str] | None:
        """读取实例容器的 ``Config.Env``（issue #154，只读观测；含已停止容器）。

        返回 ``{键: 值}``；"查询成功但无容器"返回 None；查询/inspect/解析失败抛
        :class:`DockerError`——调用方须 fail-safe，不得把失败当作环境一致。
        取值可能是密钥，调用方禁止写入日志/事件/错误信息。
        """
        cid = self.container_id_strict(instance_id, all_containers=True)
        if not cid:
            return None
        result = _execute(
            ["docker", "inspect", cid, "--format", "{{json .Config.Env}}"],
            cwd=self.workspace.app_dir(instance_id),
            timeout=_QUERY_TIMEOUT,
        )
        if not result.ok:
            summary = (result.stderr or result.stdout or "").strip()[:300]
            raise DockerError(
                f"读取容器环境失败（实例 {instance_id}，exit {result.returncode}）："
                f"{summary or '无详细输出'}",
                instance_id=instance_id,
                action="inspect",
            )
        try:
            raw = json.loads(result.stdout or "null")
        except json.JSONDecodeError as exc:
            raise DockerError(
                f"读取容器环境失败（实例 {instance_id}）：inspect 输出不是合法 JSON",
                instance_id=instance_id,
                action="inspect",
            ) from exc
        env: dict[str, str] = {}
        for item in raw or []:
            key, _, value = str(item).partition("=")
            env[key] = value
        return env

    def bind_mounts(self, instance_id: str, *, all_containers: bool = True) -> list[BindMount]:
        """读取容器 bind mount 列表（BUG-421，只读观测）。

        用 ``docker inspect <cid> --format '{{json .Mounts}}'`` 解析挂载，
        仅返回 ``Type=bind`` 条目。"查询成功但无容器"时返回空 list；容器查询
        （compose ps）或 inspect 失败抛 :class:`DockerError`——调用方须
        fail-safe，禁止把查询失败误当"无挂载"（BUG-429）。
        """
        cid = self.container_id_strict(instance_id, all_containers=all_containers)
        if not cid:
            return []
        result = _execute(
            ["docker", "inspect", cid, "--format", "{{json .Mounts}}"],
            cwd=self.workspace.app_dir(instance_id),
            timeout=_QUERY_TIMEOUT,
        )
        if not result.ok:
            summary = (result.stderr or result.stdout or "").strip()[:300]
            raise DockerError(
                f"读取容器挂载失败（实例 {instance_id}，inspect Mounts，"
                f"exit {result.returncode}）：{summary or '无详细输出'}",
                instance_id=instance_id,
                action="inspect_mounts",
            )
        raw = (result.stdout or "").strip()
        if not raw or raw == "null":
            return []
        try:
            mounts = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DockerError(
                f"解析容器挂载 JSON 失败（实例 {instance_id}）：{exc}",
                instance_id=instance_id,
                action="inspect_mounts",
            ) from exc
        if not isinstance(mounts, list):
            raise DockerError(
                f"容器挂载 JSON 格式异常（实例 {instance_id}）：期望 list",
                instance_id=instance_id,
                action="inspect_mounts",
            )
        out: list[BindMount] = []
        for item in mounts:
            if not isinstance(item, dict):
                continue
            if (item.get("Type") or "").lower() != "bind":
                continue
            source = item.get("Source") or ""
            destination = item.get("Destination") or ""
            if not destination:
                continue
            out.append(
                BindMount(
                    source=source,
                    destination=destination,
                    type="bind",
                )
            )
        return out

    def status(self, instance_id: str) -> ContainerStatus | None:
        """容器状态观测（WBS-14.11）。无容器时返回 None。

        BUG-230：docker.sock 权限不足时抛 :class:`DockerError`，避免调用方把
        「查不到」误当成「已停止」。
        """
        result = _execute(
            self._ps_cmd(instance_id),
            cwd=self.workspace.app_dir(instance_id),
            timeout=_QUERY_TIMEOUT,
        )
        if not result.ok:
            err_blob = f"{result.stderr or ''}\n{result.stdout or ''}"
            if is_docker_permission_error(err_blob):
                raise DockerError(
                    "Docker 权限不足（无法访问 docker.sock）：" + DOCKER_PERMISSION_HINT,
                )
            return None
        for data in _iter_ps_json(result.stdout):
            return ContainerStatus(
                service=data.get("Service", ""),
                name=data.get("Name", ""),
                container_id=data.get("Id") or data.get("ContainerID"),
                image=data.get("Image", ""),
                state=(data.get("State") or "").lower(),
                status_text=data.get("Status", ""),
                health=data.get("Health"),
                ports=_extract_ports(data),
                raw=data,
            )
        return None

    def inspect_state(self, instance_id: str) -> dict:
        """读取容器 inspect JSON：顶层 RestartCount，State 内 ExitCode/OOMKilled。

        失败（含 ``status()`` 抛错）返回空 dict。
        """
        try:
            cid = None
            st = self.status(instance_id)
            if st is not None:
                cid = st.container_id
            if not cid:
                with contextlib.suppress(Exception):
                    cid = self.container_id(instance_id)
            if not cid:
                return {}
            result = _execute(
                ["docker", "inspect", cid, "--format", "{{json .}}"],
                cwd=self.workspace.app_dir(instance_id),
                timeout=_QUERY_TIMEOUT,
            )
            if not result.ok:
                return {}
            try:
                data = json.loads(result.stdout or "")
            except json.JSONDecodeError:
                return {}
            if not isinstance(data, dict):
                return {}
            raw_state = data.get("State")
            state = raw_state if isinstance(raw_state, dict) else {}
            restart_count = data.get("RestartCount")
            return {
                "exit_code": state.get("ExitCode"),
                "oom_killed": state.get("OOMKilled"),
                "restart_count": restart_count,
                "error": state.get("Error"),
                "status": state.get("Status"),
            }
        except Exception:  # noqa: BLE001
            return {}

    def is_running(self, instance_id: str) -> bool:
        """容器是否处于 running 状态。

        权限不足时向上抛 :class:`DockerError`（见 :meth:`status`）。
        """
        st = self.status(instance_id)
        return st is not None and st.is_running

    # ---- 内部辅助 ----------------------------------------------------------

    def _compose_cmd(self, instance_id: str, *args: str) -> list[str]:
        """组装 ``docker compose --env-file ... -f compose.yaml <sub>``。"""
        compose_file = self.workspace.app_compose_path(instance_id)
        env_file = self.workspace.app_env_path(instance_id)
        cmd: list[str] = ["docker", "compose"]
        if env_file.is_file():
            cmd += ["--env-file", str(env_file)]
        cmd += ["-f", str(compose_file)]
        cmd += list(args)
        return cmd

    def _missing_compose_identity(
        self, instance_id: str, *, what: str = "查询容器失败"
    ) -> tuple[str, str]:
        """``compose.yaml`` 缺失时实例在 Docker 里的固定身份 ``(project, service)``。

        文件缺失本身不能证明旧容器及其数据不存在（BUG-429）。project 按
        ``generate_compose`` 的 name 渲染规则从 manifest 推出，不从目录或缓存 id
        猜身份。身份读不到或不完整时抛 :class:`DockerError`（``what`` 是文案开头），
        调用方须 fail-safe。
        """
        try:
            manifest = InstanceManifest.load(self.workspace.app_manifest_path(instance_id))
        except SchemaError as exc:
            raise DockerError(
                f"{what}（实例 {instance_id}）：无法读取 manifest 容器身份：{exc}",
                instance_id=instance_id, action="ps",
            ) from exc
        container = manifest.container
        if manifest.id != instance_id or container is None or not container.serviceName.strip():
            raise DockerError(
                f"{what}（实例 {instance_id}）：manifest 容器身份不完整或不匹配",
                instance_id=instance_id, action="ps",
            )
        # 与 generate_compose 的 name 渲染规则保持一致，不从目录或缓存 id 猜身份。
        project = container.projectName
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", project or ""):
            project = manifest.id
        # Compose 将顶层 name 转小写并移除点号等字符后再写入 project label。
        project = re.sub(r"[^a-z0-9_-]", "", project.lower()).lstrip("_-")
        if not project:
            raise DockerError(
                f"{what}（实例 {instance_id}）：manifest 项目身份无效",
                instance_id=instance_id, action="ps",
            )
        return project, container.serviceName

    def _ps_cmd(self, instance_id: str) -> list[str]:
        """``ps`` 观测命令；``compose.yaml`` 缺失时退回 ``-p <project>``（只读）。"""
        args = ("ps", "--format", "json", "--all")
        if self.workspace.app_compose_path(instance_id).exists():
            return self._compose_cmd(instance_id, *args)
        try:
            project, service = self._missing_compose_identity(instance_id)
        except DockerError:
            # 身份不可得：沿用原命令，由它报出缺失的文件，调用方按「无容器」处理。
            return self._compose_cmd(instance_id, *args)
        return ["docker", "compose", "-p", project, *args, service]

    def _teardown_cmd(self, instance_id: str, *args: str) -> list[str]:
        """``stop`` / ``down`` 命令；``compose.yaml`` 缺失时按项目标签收回实例资源。

        首次启动失败的回滚会删掉本次生成的 ``compose.yaml``；其后实例若仍留有
        容器与网络（BUG-1053），带 ``-f`` 的命令只会报文件不存在。Compose 不依赖
        文件也能按 ``-p <project>`` 定位并回收。销毁前先核对带本项目标签的容器
        都建自本实例的 ``docker/`` 目录，避免误删别的工作区同名实例的资源。
        """
        if self.workspace.app_compose_path(instance_id).exists():
            return self._compose_cmd(instance_id, *args)
        action = args[0] if args else "down"
        what = f"Docker {action} 失败"
        project, _service = self._missing_compose_identity(instance_id, what=what)
        self._assert_project_owned(instance_id, project, action=action)
        log.info(
            "实例 %s 的 compose.yaml 缺失，按项目标签 %s 收回其容器与网络", instance_id, project
        )
        return ["docker", "compose", "-p", project, *args]

    def _assert_project_owned(self, instance_id: str, project: str, *, action: str) -> None:
        """带 ``project`` 标签的容器必须都建自本实例的 ``docker/`` 目录。

        Compose 把 compose 文件所在目录记在 ``com.docker.compose.project.working_dir``
        标签里。实例 id 在两个工作区重名时 project 标签相同，少了这道核对，
        ``-p`` 回收会连别的工作区的容器一起删。查询失败或标签对不上一律中止。
        """
        cwd = self.workspace.app_dir(instance_id)

        def refuse(detail: str) -> DockerError:
            return DockerError(
                f"Docker {action} 失败（实例 {instance_id}）：{detail}",
                instance_id=instance_id,
                action=action,
            )

        listed = _execute(
            ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"],
            cwd=cwd,
            timeout=_QUERY_TIMEOUT,
        )
        ids = listed.stdout.split() if listed.ok else []
        if not ids:
            if not listed.ok:
                raise refuse(
                    "compose.yaml 缺失，且无法核对容器归属："
                    f"{(listed.stderr or listed.stdout).strip()[:200] or '无详细输出'}"
                )
            return
        inspected = _execute(
            [
                "docker", "inspect", "--format",
                '{{index .Config.Labels "com.docker.compose.project.working_dir"}}',
                *ids,
            ],
            cwd=cwd,
            timeout=_QUERY_TIMEOUT,
        )
        if not inspected.ok:
            raise refuse(
                "compose.yaml 缺失，且无法核对容器归属："
                f"{(inspected.stderr or inspected.stdout).strip()[:200] or '无详细输出'}"
            )
        try:
            expected = self.workspace.app_docker(instance_id).resolve()
        except OSError as exc:
            raise refuse(f"compose.yaml 缺失，且无法确定本实例目录：{exc}") from exc
        labels = inspected.stdout.splitlines()
        foreign = sum(1 for label in labels if not _same_directory(label.strip(), expected))
        if foreign or len(labels) != len(ids):
            raise refuse(
                f"compose.yaml 缺失，且 {foreign or len(ids)} 个带本项目标签（{project}）的容器"
                "不属于本工作区，已中止以免误删其他实例的资源；请恢复 docker/compose.yaml 后重试"
            )

    def _event(self, instance_id: str, event_type: str, message: str) -> None:
        """记录状态变化事件（WBS-14.15）。registry 未设置时跳过。"""
        if self.registry is None:
            return
        try:
            self.registry.add_event(instance_id, event_type, message)
        except Exception:  # noqa: BLE001
            log.exception("写入事件失败")


def _same_directory(label: str, expected: Path) -> bool:
    """compose 的 ``working_dir`` 标签是否指向 ``expected``（按解析后的真实路径比较）。"""
    if not label:
        return False
    try:
        return Path(label).resolve() == expected
    except OSError:
        return False


# ---- 模块级便捷函数 ----------------------------------------------------------


def is_available() -> bool:
    """模块级快捷：检查 Docker 可用性（WBS-14.01）。"""
    return DockerRuntime.is_available()


def ensure_available() -> None:
    """模块级快捷：Docker 不可用时抛 :class:`DockerError`。"""
    DockerRuntime.ensure_available()


# ---- 解析辅助 ----------------------------------------------------------------


def _iter_ps_json(stdout: str):
    """解析 ``docker compose ps --format json`` 输出。

    Compose v2 按行输出 JSON 对象；个别版本输出单个 JSON 数组。两种都兼容。
    """
    text = stdout.strip()
    if not text:
        return
    # 先尝试整体当作 JSON 数组
    try:
        data = json.loads(text)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    yield item
            return
        if isinstance(data, dict):
            yield data
            return
    except json.JSONDecodeError:
        pass
    # 退回到逐行解析
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            yield data


def _extract_ports(data: dict) -> list[str]:
    """从 ps JSON 提取端口映射列表。"""
    pubs = data.get("Publishers")
    out: list[str] = []
    if isinstance(pubs, list):
        for p in pubs:
            if not isinstance(p, dict):
                continue
            pub = p.get("PublishedPort")
            tgt = p.get("TargetPort")
            url = p.get("URL")
            if url:
                out.append(str(url))
            elif pub and tgt:
                out.append(f"{pub}->{tgt}")
    if out:
        return out
    # 旧格式：Ports 字段为字符串；Publishers 为空时不能遮蔽该字段。
    ports = data.get("Ports")
    if isinstance(ports, str) and ports:
        return [ports]
    return []


def _tail(text: str, n: int) -> str:
    """取文本末尾 n 个字符（用于 error_summary 截断）。"""
    return text[-n:] if text else ""


__all__ = [
    "BindMount",
    "ComposeResult",
    "ContainerStatus",
    "DOCKER_PERMISSION_HINT",
    "DockerRuntime",
    "ensure_available",
    "extract_failed_registry_image",
    "is_available",
    "is_registry_timeout_error",
    "registry_timeout_hint",
    "is_docker_permission_error",
    "probe_docker_permission",
]
