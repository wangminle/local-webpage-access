"""``lwa doctor`` 环境与实例诊断（WBS-26）。

提供**只读**的环境健康检查与单实例排障报告。所有外部探测（Docker / 端口 /
进程）都通过可注入的 callable 完成，便于测试。

检查项（对应 WBS-26.02~11）：

* Python 版本（WBS-26.02）
* Docker 可用性（WBS-26.03）
* Docker Compose 可用性（WBS-26.04）
* 端口池可用性（WBS-26.05）
* SQLite registry（WBS-26.06）
* 静态网关（WBS-26.07）
* 磁盘空间（WBS-26.08）
* 内存与 swap（WBS-26.09）
* 单实例健康诊断（WBS-26.10）
* 修复建议（WBS-26.11，每条 failing 检查附 suggestion）
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from local_webpage_access.caddy_runtime import (
    metadata_matches_binary,
    read_caddy_runtime,
)
from local_webpage_access.config import Config
from local_webpage_access.logging import get_logger
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.security import is_os_metadata_name
from local_webpage_access.version_requirements import (
    MIN_CADDY_VERSION,
    MIN_COMPOSE_VERSION,
    MIN_DOCKER_VERSION,
    MIN_FASTAPI_VERSION,
    MIN_UVICORN_VERSION,
    RECOMMENDED_CADDY_VERSION,
    RECOMMENDED_COMPOSE_VERSION,
    installed_package_version,
    version_ge,
)

log = get_logger("doctor")

# ---- 结果数据结构 -----------------------------------------------------------

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
STATUS_SKIP = "skip"
STATUS_UNKNOWN = "unknown"

# S2-05 / #52：doctor 别名活验证的总时间预算（秒）。去掉「只查前 5 个别名」的
# 数量上限后，用总预算控制探测成本；预算耗尽时报告剩余未查别名（WARN）。
_ALIAS_CHECK_TIME_BUDGET = 10.0

# Caddy admin API legacy 端口（与 gateway_service.ADMIN_PORT 一致，本地常量避免循环导入）。
# BUG-783：探测改经 admin_port.read_admin_port() 取本工作区分配端口，本常量仅作未分配时的回退。
LEGACY_ADMIN_DOCTOR_PORT = 2019

# W08：未知（unknown）必须按不通过/需关注处理，不能落到默认 0 被当成 ok。
_ORDER = {
    STATUS_OK: 0,
    STATUS_SKIP: 1,
    STATUS_WARN: 2,
    STATUS_UNKNOWN: 3,
    STATUS_FAIL: 4,
}


@dataclass
class CheckResult:
    """单项检查结果。"""

    name: str
    status: str  # ok / warn / fail / skip
    message: str
    detail: str | None = None
    suggestion: str | None = None
    advisory: bool = False
    unknown_reason: str | None = None

    @property
    def passed(self) -> bool:
        # 只有确实核实通过的项目才算 passed；skip/unknown/fail/warn 均不算通过。
        return self.status == STATUS_OK

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "message": self.message,
        }
        if self.detail:
            d["detail"] = self.detail
        if self.suggestion:
            d["suggestion"] = self.suggestion
        if self.advisory:
            d["advisory"] = True
        if self.unknown_reason:
            d["unknownReason"] = self.unknown_reason
        elif self.status == STATUS_UNKNOWN:
            d["unknownReason"] = self.message
        return d


@dataclass
class DoctorReport:
    """完整诊断报告。"""

    checks: list[CheckResult] = field(default_factory=list)
    instance_checks: list[CheckResult] = field(default_factory=list)
    instance_id: str | None = None
    # IMP-040：JSON 友好的 LAN 漂移摘要
    current_lan_ip: str | None = None
    drifted_instance_ids: list[str] = field(default_factory=list)
    # IMP-038：可选 access review（doctor --access）
    access_review: Any = None
    # BUG-923：WSL 网络快照（非 WSL 为 None）
    wsl_network: Any = None
    # W12：结构化可见范围诊断摘要（doctor --json 直接输出）
    visibility: dict[str, Any] | None = None

    def _graded_checks(self) -> list[CheckResult]:
        return [
            c
            for c in self.checks + self.instance_checks
            if not getattr(c, "advisory", False)
        ]

    @property
    def overall(self) -> str:
        worst = STATUS_OK
        for c in self._graded_checks():
            if _ORDER.get(c.status, 0) > _ORDER.get(worst, 0):
                worst = c.status
        return worst

    @property
    def has_failures(self) -> bool:
        return any(c.status == STATUS_FAIL for c in self._graded_checks())

    @property
    def has_unknown(self) -> bool:
        return any(c.status == STATUS_UNKNOWN for c in self._graded_checks())

    def failures(self) -> list[CheckResult]:
        return [c for c in self.checks + self.instance_checks if c.status == STATUS_FAIL]

    def _all_checks(self) -> list[CheckResult]:
        return [*self.checks, *self.instance_checks]

    def unknown_reasons(self) -> list[dict[str, str]]:
        """保留所有未知/异常未核实项的原因，供 CLI 汇总与 JSON 共用。"""
        reasons: list[dict[str, str]] = []
        for c in self._all_checks():
            reason = c.unknown_reason or (c.message if c.status == STATUS_UNKNOWN else "")
            if reason:
                reasons.append(
                    {
                        "name": c.name,
                        "status": c.status,
                        "reason": reason,
                    }
                )
        return reasons

    def summary_dict(self) -> dict[str, Any]:
        """结构化汇总：已核实/警告/失败/未知/不适用计数与未知原因。"""
        all_checks = self._all_checks()
        counts = {
            "ok": sum(1 for c in all_checks if c.status == STATUS_OK),
            "warn": sum(1 for c in all_checks if c.status == STATUS_WARN),
            "fail": sum(1 for c in all_checks if c.status == STATUS_FAIL),
            "unknown": sum(1 for c in all_checks if c.status == STATUS_UNKNOWN),
            "skip": sum(1 for c in all_checks if c.status == STATUS_SKIP),
        }
        return {
            "overall": self.overall,
            "counts": counts,
            "unknownReasons": self.unknown_reasons(),
            "notApplicable": [
                c.name for c in all_checks if c.status == STATUS_SKIP
            ],
        }


# ---- 可注入的探测 callable 类型 --------------------------------------------


#: subprocess 运行器：接受 args 列表与可选 kwargs（如 capture_output），
#: 返回 CompletedProcess（含 returncode/stdout/stderr）。
#: 与 :class:`local_webpage_access.autostart.SubprocessRunner` 结构一致，
#: 使 doctor 的 runner 可直接传给 autostart 侧 API（is_enabled / linger_enabled）。
class SubprocessRunner(Protocol):
    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess: ...


#: 端口占用探测：接受端口号，返回 True 表示已被占用。
PortChecker = Callable[[int], bool]


def _default_runner(cmd: list[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
    """默认 subprocess 运行器：捕获输出，不在终端回显。

    接受可选 ``**kwargs``（如 ``capture_output``）并覆盖内部缺省，
    保持与 :class:`SubprocessRunner` 协议一致（避免重复传参给 ``subprocess.run``）。
    """
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": 15,
        "check": False,
    }
    run_kwargs.update(kwargs)
    try:
        return subprocess.run(cmd, **run_kwargs)
    except FileNotFoundError as exc:
        # 命令不存在 → 返回一个非零结果，由检查项解释
        return subprocess.CompletedProcess(
            args=list(cmd), returncode=127, stdout="", stderr=str(exc)
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=list(cmd), returncode=124, stdout="", stderr="timeout"
        )
    except OSError as exc:
        # 评审-组5：可执行文件存在但不可执行/损坏（PermissionError）时，
        # 统一映射为非零返回而非炸穿 run_doctor（与 FileNotFoundError 同路径）
        return subprocess.CompletedProcess(
            args=list(cmd), returncode=127, stdout="", stderr=str(exc)
        )


def _default_port_in_use(port: int) -> bool:
    """默认端口占用探测：与分配器口径一致（BUG-364：以是否有**活跃监听者**为准）。

    历史沿革：BUG-002/029 时代与分配器同用独占 bind；BUG-364 把分配器改为
    ``is_port_listening``（connect 探测，TIME_WAIT 残留不算占用）后，doctor 仍
    用 bind 探测——刚停止的实例端口在 TIME_WAIT 窗口（约 60~240s）内被误报
    FAIL"外部占用"（评审-组5）。现改委托 ``is_port_listening`` 恢复同口径。
    """
    from local_webpage_access.ports import is_port_listening

    return is_port_listening(port)


def _probe_failure_reason(
    label: str,
    *,
    exc: BaseException | None = None,
    result: Any | None = None,
) -> str:
    """把子进程异常或非零返回归为可读的异常/未知原因（权限、超时、缺工具）。"""
    if exc is not None:
        if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
            return f"{label} 探测超时：{str(exc)[:200]}"
        if isinstance(exc, PermissionError):
            return f"{label} 探测权限不足：{str(exc)[:200]}"
        if isinstance(exc, FileNotFoundError):
            return f"{label} 探测失败（缺少工具）：{str(exc)[:200]}"
        if isinstance(exc, OSError) and getattr(exc, "errno", None) in (1, 13):
            return f"{label} 探测权限不足：{str(exc)[:200]}"
        return f"{label} 探测异常（{type(exc).__name__}）：{str(exc)[:200]}"
    if result is not None:
        rc = int(getattr(result, "returncode", 1) or 0)
        stderr = str(getattr(result, "stderr", "") or "").strip()
        stdout = str(getattr(result, "stdout", "") or "").strip()
        blob = f"{stderr}\n{stdout}"
        low = blob.lower()
        first = (stderr or stdout).splitlines()[0][:200] if (stderr or stdout) else ""
        suffix = f"：{first}" if first else ""
        if rc == 124 or "timeout" in low or "timed out" in low:
            return f"{label} 探测超时（退出码 {rc}）{suffix}"
        if (
            rc == 127
            or "no such file" in low
            or "not found" in low
            or "找不到" in blob
        ):
            return f"{label} 探测失败（缺少工具，退出码 {rc}）{suffix}"
        if (
            "permission denied" in low
            or "operation not permitted" in low
            or "access denied" in low
            or "权限不足" in blob
        ):
            return f"{label} 探测权限不足（退出码 {rc}）{suffix}"
        return f"{label} 探测失败（退出码 {rc}）{suffix}"
    return f"{label} 探测失败（未知原因）"


def _probe_result_is_failure(result: Any) -> bool:
    """非零返回是否属于探测异常（权限/超时/缺工具），而非被探测对象的正常否定结论。"""
    try:
        rc = int(getattr(result, "returncode", 0) or 0)
    except (TypeError, ValueError):
        return True
    if rc in (124, 125, 126, 127):
        return True
    blob = (
        f"{getattr(result, 'stderr', '') or ''}\n{getattr(result, 'stdout', '') or ''}"
    ).lower()
    return any(
        needle in blob
        for needle in (
            "timeout",
            "timed out",
            "permission denied",
            "operation not permitted",
            "access denied",
        )
    )


# ---- 环境检查（WBS-26.02~09）-----------------------------------------------


def check_python_version(
    *,
    version_info: tuple[int, ...] | None = None,
    distro: tuple[str | None, str | None] | None = None,
    plat: str | None = None,
) -> CheckResult:
    """WBS-26.02：Python 版本 ≥ 3.13。

    BUG-1040：低版本时的建议必须按发行版给——Ubuntu 22.04 的仓库里没有
    ``python3.13``，泛泛一句「安装 Python 3.13+ 后重试」会把用户送去执行
    一条装不上的 apt 命令。建议文案与 ``lwa setup`` 共用 python_bootstrap。
    """
    if version_info is None:
        info = sys.version_info
        major, minor, micro = info.major, info.minor, info.micro
    else:
        major, minor = version_info[0], version_info[1]
        micro = version_info[2] if len(version_info) > 2 else 0
    current = f"{major}.{minor}.{micro}"
    if (major, minor) >= (3, 13):
        return CheckResult("python_version", STATUS_OK, f"Python {current}（满足 ≥ 3.13）")
    if plat is None:
        if distro is not None:
            # 只给了发行版：按 Linux 口径给建议（测试与 setup 都走这条）。
            plat = "linux"
        else:
            from local_webpage_access.platform_detect import detect_platform

            plat = detect_platform()
            if plat in ("linux", "wsl"):
                from local_webpage_access.platform_support import detect_distro_identity

                distro = detect_distro_identity()
    from local_webpage_access.python_bootstrap import python_install_hint

    suggestion = python_install_hint("linux" if plat == "wsl" else plat, distro)
    return CheckResult(
        "python_version",
        STATUS_FAIL,
        f"Python {current} 不满足最低要求 ≥ 3.13",
        suggestion=suggestion,
    )


def check_docker(runner: SubprocessRunner = _default_runner) -> CheckResult:
    """WBS-26.03：Docker 守护进程可用，且 server 版本 ≥ 29.0.0。"""
    try:
        result = runner(["docker", "version", "--format", "{{.Server.Version}}"])
    except Exception as exc:  # noqa: BLE001 — 探测异常不得炸穿 doctor 或显示通过
        reason = _probe_failure_reason("Docker", exc=exc)
        return CheckResult(
            "docker",
            STATUS_FAIL,
            f"Docker 不可用：{reason}",
            suggestion=(
                "确认当前用户有权限访问 docker.sock，安装并启动 Docker 后重试；"
                "权限不足时执行 newgrp docker 或重新登录后再重启 manager/daemon"
            ),
        )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        blob = f"{stderr}\n{stdout}"
        from local_webpage_access.docker_runtime import (
            DOCKER_PERMISSION_HINT,
            is_docker_permission_error,
        )

        # BUG-230：区分 sock 权限与引擎未启动，避免只写笼统「不可用」
        if is_docker_permission_error(blob):
            return CheckResult(
                "docker",
                STATUS_FAIL,
                "Docker 权限不足（无法访问 docker.sock）",
                detail=(stderr or stdout)[:200] or None,
                suggestion=DOCKER_PERMISSION_HINT,
            )
        probe_reason = _probe_failure_reason("Docker", result=result)
        opaque_failure = "探测超时" in probe_reason or "探测权限不足" in probe_reason
        return CheckResult(
            "docker",
            STATUS_FAIL,
            probe_reason if opaque_failure else "Docker 不可用",
            detail=(probe_reason if opaque_failure else (stderr[:200] or probe_reason[:200]))
            or None,
            suggestion=(
                "安装 Docker 并启动 dockerd，或确认当前用户在 docker 组中；"
                "刚 usermod -aG docker 后须 newgrp/重登，并重启 lwa manager/daemon"
            ),
        )
    version = (result.stdout or "").strip()
    if not version_ge(version, MIN_DOCKER_VERSION):
        return CheckResult(
            "docker",
            STATUS_FAIL,
            f"Docker server {version} 不满足最低要求 ≥ {MIN_DOCKER_VERSION}",
            suggestion=f"升级 Docker 至 {MIN_DOCKER_VERSION} 或更高版本",
        )
    return CheckResult(
        "docker", STATUS_OK, f"Docker 可用（server {version}，≥ {MIN_DOCKER_VERSION}）"
    )


def check_docker_compose(runner: SubprocessRunner = _default_runner) -> CheckResult:
    """WBS-26.04：Docker Compose 插件可用，并区分最低线与推荐线。"""
    try:
        result = runner(["docker", "compose", "version", "--short"])
    except Exception as exc:  # noqa: BLE001
        reason = _probe_failure_reason("Docker Compose", exc=exc)
        return CheckResult(
            "docker_compose",
            STATUS_FAIL,
            f"Docker Compose 探测异常：{reason}",
            detail=reason,
            suggestion="安装 Docker Compose 插件（`docker compose`）并确认 daemon 权限后重试",
        )
    if result.returncode != 0:
        # 回退尝试独立 compose 二进制（v1）
        try:
            result_v1 = runner(["docker-compose", "version", "--short"])
        except Exception as exc:  # noqa: BLE001
            reason = _probe_failure_reason("Docker Compose", exc=exc)
            return CheckResult(
                "docker_compose",
                STATUS_FAIL,
                f"Docker Compose 探测异常：{reason}",
                detail=reason,
                suggestion="安装 Docker Compose 插件（`docker compose`）并确认 daemon 权限后重试",
            )
        if result_v1.returncode == 0:
            return CheckResult(
                "docker_compose",
                STATUS_FAIL,
                f"检测到 docker-compose v1（{(result_v1.stdout or '').strip()}），不满足最低要求",
                suggestion=(f"升级到 `docker compose` 插件，版本需 ≥ {MIN_COMPOSE_VERSION}"),
            )
        return CheckResult(
            "docker_compose",
            STATUS_FAIL,
            "Docker Compose 不可用",
            suggestion="安装 Docker Compose 插件（`docker compose`）",
        )
    compose_version = (result.stdout or "").strip()
    if not version_ge(compose_version, MIN_COMPOSE_VERSION):
        return CheckResult(
            "docker_compose",
            STATUS_FAIL,
            f"Docker Compose {compose_version} 不满足最低要求 ≥ {MIN_COMPOSE_VERSION}",
            suggestion=f"升级 Docker Compose 至 {MIN_COMPOSE_VERSION} 或更高版本",
        )
    if not version_ge(compose_version, RECOMMENDED_COMPOSE_VERSION):
        return CheckResult(
            "docker_compose",
            STATUS_WARN,
            f"Docker Compose {compose_version} 可用，但低于推荐版本 ≥ {RECOMMENDED_COMPOSE_VERSION}",
            suggestion=f"建议升级 Docker Compose 至 {RECOMMENDED_COMPOSE_VERSION} 或更高版本",
        )
    return CheckResult(
        "docker_compose",
        STATUS_OK,
        f"Docker Compose 可用（{compose_version}，≥ {RECOMMENDED_COMPOSE_VERSION}）",
    )


def _join_dockerfile_continuations(text: str) -> str:
    """合并以 ``\\`` 续行的 Dockerfile 逻辑行。"""
    out: list[str] = []
    acc = ""
    for line in text.splitlines():
        piece = line.rstrip()
        if acc:
            piece = acc + " " + piece.lstrip()
            acc = ""
        if piece.endswith("\\") and not piece.lstrip().startswith("#"):
            acc = piece[:-1].rstrip()
            continue
        out.append(piece)
    if acc:
        out.append(acc)
    return "\n".join(out)


def _dockerfile_from_images(text: str) -> list[str]:
    """提取 Dockerfile 外部基础镜像（跳过 ``--platform``、scratch、stage 别名）。

    CHK-261：续行 ``FROM --platform=... \\`` 不得把 ``\\`` 当镜像名；
    ``FROM scratch`` 与 ``FROM <前序 AS 别名>`` 不是需要拉取的外部镜像，
    否则 ``docker image inspect`` 必然失败，对本可离线构建的合法文件误报 WARN。
    """
    images: list[str] = []
    stages: set[str] = set()
    for line in _join_dockerfile_continuations(text).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = stripped.split()
        if tokens[0].upper() != "FROM":
            continue
        rest = [tok for tok in tokens[1:] if not tok.startswith("--")]
        if not rest:
            continue
        image = rest[0]
        alias: str | None = None
        for idx, tok in enumerate(rest):
            if tok.upper() == "AS" and idx + 1 < len(rest):
                alias = rest[idx + 1]
                break
        is_internal = image.lower() == "scratch" or image in stages
        if alias:
            stages.add(alias)
        if is_internal:
            continue
        images.append(image)
    return images


def _image_registry(image: str) -> str:
    """判定基础镜像所属 registry；Docker Hub 统一归一化为 ``docker.io``。

    按 Docker 镜像名规则：第一个 ``/`` 前的分量若含 ``.``、``:`` 或为
    ``localhost``，即为 registry 主机名（ghcr.io / quay.io / …）；否则是
    Docker Hub 的 library 命名空间（``python:3.13-slim``、``docker.io/...``）。
    """
    name = image.split("@", 1)[0]
    parts = name.split("/")
    if len(parts) > 1 and (
        "." in parts[0] or ":" in parts[0] or parts[0] == "localhost"
    ):
        return parts[0]
    return "docker.io"


def _safe_json_list(raw: str) -> list[str]:
    """把 ``docker info`` 的 JSON 字段安全解析成字符串列表。

    BUG-596：Go 空切片经 JSON 序列化可能是 ``null``（不是 ``[]``），
    ``json.loads`` 返回 ``None``，直接迭代会 TypeError；此处把 null/空/
    坏值统一回退为空列表，保证 ``lwa doctor`` 不中断。
    """
    try:
        value = json.loads(raw or "[]")
    except (ValueError, json.JSONDecodeError):
        return []
    if not isinstance(value, list):
        return []
    return [m for m in value if isinstance(m, str) and m]


def check_base_image_readiness(
    ws: Workspace, runner: SubprocessRunner = _default_runner
) -> CheckResult:
    """issue #14：基础镜像就绪度（纯本地，不做网络探测）。

    依次判定：

    1. Docker 不可用 → SKIP（check_docker 已 FAIL，不重复报）；
    2. 无容器 Dockerfile（纯静态站工作区）→ SKIP；
    3. 解析各实例 Dockerfile 的 FROM 并去重，逐个 ``docker image inspect``
       查本地缓存；
    4. 全部已缓存 → OK（构建可离线进行）；
    5. 有未缓存镜像时读 daemon 配置（``docker info`` 的 registry mirrors 与
       HTTP/HTTPS proxy）：已配 mirror/代理 → OK（拉取走加速通道，本地无法
       证实可达性，不假红）；未配任何加速 → WARN，给出平台化指引。

    刻意不做 pull / manifest inspect 在线探测——doctor 会因此变慢、受瞬时
    网络与限流影响，还可能在加速器抖动时产出假红。
    """
    try:
        probe = runner(["docker", "version", "--format", "{{.Server.Version}}"])
    except Exception as exc:  # noqa: BLE001
        reason = _probe_failure_reason("Docker", exc=exc)
        return CheckResult(
            "base_image_readiness",
            STATUS_UNKNOWN,
            f"无法核实基础镜像就绪度：{reason}",
            detail=reason,
            unknown_reason=reason,
            suggestion="确认 Docker 可用后重跑 lwa doctor",
        )
    if probe.returncode != 0:
        reason = _probe_failure_reason("Docker", result=probe)
        return CheckResult(
            "base_image_readiness",
            STATUS_UNKNOWN,
            f"无法核实基础镜像就绪度：{reason}",
            detail=reason,
            unknown_reason=reason,
            suggestion="确认 Docker 可用后重跑 lwa doctor",
        )

    images: dict[str, list[str]] = {}  # image -> instance ids
    found_dockerfile = False
    for dockerfile in sorted(ws.apps.glob("*/docker/Dockerfile")):
        found_dockerfile = True
        try:
            text = dockerfile.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        iid = dockerfile.relative_to(ws.apps).parts[0]
        for image in _dockerfile_from_images(text):
            images.setdefault(image, []).append(iid)

    if not images:
        message = (
            "基础镜像均为 scratch / 内部阶段别名，无外部拉取风险"
            if found_dockerfile
            else "无容器实例 Dockerfile（纯静态站），无基础镜像拉取风险"
        )
        return CheckResult("base_image_readiness", STATUS_SKIP, message)

    uncached: list[str] = []
    probe_errors: list[str] = []
    for image in images:
        try:
            res = runner(["docker", "image", "inspect", image, "--format", "{{.Id}}"])
        except Exception as exc:  # noqa: BLE001
            probe_errors.append(_probe_failure_reason("docker image inspect", exc=exc))
            continue
        if res.returncode != 0:
            if _probe_result_is_failure(res):
                probe_errors.append(
                    f"{image}: {_probe_failure_reason('docker image inspect', result=res)}"
                )
            else:
                uncached.append(image)
    if probe_errors:
        return CheckResult(
            "base_image_readiness",
            STATUS_UNKNOWN,
            "无法核实全部基础镜像缓存状态：" + "；".join(probe_errors),
            detail="；".join(probe_errors),
            unknown_reason="；".join(probe_errors),
            suggestion="确认 Docker 权限/守护进程正常后重跑 lwa doctor",
        )

    cached = sorted(set(images) - set(uncached))
    if not uncached:
        return CheckResult(
            "base_image_readiness",
            STATUS_OK,
            f"基础镜像全部已在本地缓存（{', '.join(sorted(images))}），构建可离线进行",
        )

    # 有未缓存镜像：读 daemon 的 mirrors / proxy 配置（一条命令合并取）。
    try:
        info = runner(
            [
                "docker",
                "info",
                "--format",
                "{{json .RegistryConfig.Mirrors}}|{{json .HTTPProxy}}|{{json .HTTPSProxy}}",
            ]
        )
    except Exception as exc:  # noqa: BLE001
        reason = _probe_failure_reason("docker info", exc=exc)
        return CheckResult(
            "base_image_readiness",
            STATUS_UNKNOWN,
            f"{len(uncached)} 个基础镜像未缓存，且无法读取 daemon 加速配置：{reason}",
            detail="未缓存：" + ", ".join(uncached),
            unknown_reason=reason,
            suggestion="确认 Docker 权限/守护进程正常后重跑 lwa doctor",
        )
    if info.returncode != 0:
        reason = _probe_failure_reason("docker info", result=info)
        return CheckResult(
            "base_image_readiness",
            STATUS_UNKNOWN,
            f"{len(uncached)} 个基础镜像未缓存，且无法读取 daemon 加速配置：{reason}",
            detail="未缓存：" + ", ".join(uncached),
            unknown_reason=reason,
            suggestion="确认 Docker 权限/守护进程正常后重跑 lwa doctor",
        )
    try:
        mirrors_raw, http_proxy_raw, https_proxy_raw = (
            info.stdout or ""
        ).strip().split("|", 2)
        mirrors = _safe_json_list(mirrors_raw)
        proxies = [
            p for p in (json.loads(http_proxy_raw or '""'), json.loads(https_proxy_raw or '""')) if p
        ]
    except (ValueError, json.JSONDecodeError) as exc:
        reason = f"daemon 配置响应不是有效 JSON：{exc}"
        return CheckResult(
            "base_image_readiness",
            STATUS_UNKNOWN,
            f"{len(uncached)} 个基础镜像未缓存，且 daemon 配置解析失败：{reason}",
            detail="未缓存：" + ", ".join(uncached),
            unknown_reason=reason,
            suggestion="确认 Docker 权限/守护进程正常后重跑 lwa doctor",
        )

    uncached_detail = "未缓存：" + ", ".join(f"{img}（{'/'.join(iids)}）" for img, iids in
                                             sorted(images.items()) if img in uncached)
    if mirrors or proxies:
        accel = mirrors + proxies
        return CheckResult(
            "base_image_readiness",
            STATUS_OK,
            f"基础镜像有未缓存项，但 daemon 已配置加速（{', '.join(accel)}）",
            detail=uncached_detail + "；已缓存：" + (", ".join(cached) or "无"),
        )

    # BUG-597：未缓存镜像若来自 ghcr.io / quay.io 等第三方 registry，Docker Hub
    # 的 registry-mirrors 帮不上忙——不能照搬 Hub 文案建议配 Hub mirror。
    uncached_registries = sorted({_image_registry(img) for img in uncached})
    hub_only = uncached_registries == ["docker.io"]
    if hub_only:
        message = (
            f"{len(uncached)} 个基础镜像未缓存，且 daemon 未配置 registry-mirrors/代理"
            "——Docker Hub 不可达网络下首次构建会超时"
        )
        suggestion = (
            "任选其一：Linux/WSL 在 /etc/docker/daemon.json 配置 registry-mirrors"
            "（国内可选 DaoCloud、阿里云等公共加速器）后重启 Docker；"
            "Docker Desktop 在 Settings→Docker Engine 配置；"
            "或为 dockerd 配置 HTTP 代理；"
            "或在可联网机器 docker pull 后 docker save | docker load 预置上述镜像"
        )
    else:
        message = (
            f"{len(uncached)} 个基础镜像未缓存，且 daemon 未配置代理"
            f"——含第三方 registry（{', '.join(uncached_registries)}），"
            "Docker Hub 的 registry-mirrors 无法覆盖，网络受限时首次构建会超时"
        )
        suggestion = (
            "Docker Hub 加速器帮不上 ghcr.io / quay.io 等第三方 registry，任选其一："
            "为 dockerd 配置 HTTP/HTTPS 代理（Linux/WSL：systemd drop-in；"
            "Docker Desktop：Settings→Resources→Proxies）；"
            "或在可联网机器 docker pull 后 docker save | docker load 预置上述镜像"
        )
    return CheckResult(
        "base_image_readiness",
        STATUS_WARN,
        message,
        detail=uncached_detail + "；已缓存：" + (", ".join(cached) or "无"),
        suggestion=suggestion,
    )


def check_git(runner: SubprocessRunner = _default_runner) -> CheckResult:
    """IMP-065（065.25）：git 可执行探测。

    缺 git 只影响 GitHub 源导入（``lwa import --from-git`` / 管理页同名入口），
    zip 与本机文件夹导入不受影响——因此是 **WARN** 而非 FAIL，不把整份
    doctor 打红。
    """
    if not shutil.which("git"):
        return CheckResult(
            "git",
            STATUS_WARN,
            "未检测到 git 可执行文件",
            detail="GitHub 源导入（IMP-065）不可用；zip / 本机文件夹导入不受影响",
            suggestion=(
                "安装 git（Ubuntu：sudo apt install git；"
                "Fedora：sudo dnf install git；"
                "macOS：xcode-select --install）后即可使用 GitHub 源导入"
            ),
        )
    try:
        result = runner(["git", "--version"])
    except Exception as exc:  # noqa: BLE001
        reason = _probe_failure_reason("git", exc=exc)
        return CheckResult(
            "git",
            STATUS_UNKNOWN,
            f"git 版本探测异常：{reason}",
            detail=reason,
            unknown_reason=reason,
            suggestion="确认 git 可执行并重跑 lwa doctor",
        )
    if result.returncode != 0:
        reason = _probe_failure_reason("git", result=result)
        return CheckResult(
            "git",
            STATUS_UNKNOWN if _probe_result_is_failure(result) else STATUS_WARN,
            "git 可执行但无法获取版本" if not _probe_result_is_failure(result) else reason,
            detail=reason,
            unknown_reason=reason if _probe_result_is_failure(result) else None,
        )
    version = (result.stdout or "").strip().splitlines()
    version_line = version[0] if version else "git"
    return CheckResult(
        "git",
        STATUS_OK,
        f"git 可用（{version_line}；GitHub 源导入可用）",
    )


def check_node_toolchain(runner: SubprocessRunner = _default_runner) -> CheckResult:
    """BUG-860 / BUG-877：宿主 Node 前端工具链预检（WARN 级，不打红 doctor）。

    纯静态与容器实例不依赖宿主 node，仅宿主前端构建（frontend-static）需要
    node + pnpm/yarn（经 corepack 或 PATH）。缺 node / corepack 只影响该路径，
    故按 check_git 同例给 WARN 与修复指引；各项可达性与版本如实列出。
    """
    if not shutil.which("node"):
        return CheckResult(
            "node_toolchain",
            STATUS_WARN,
            "未检测到 node 可执行文件",
            detail="宿主前端构建（frontend-static 实例）不可用；纯静态 / 容器实例不受影响",
            suggestion=(
                "安装 Node.js LTS（推荐经官方包管理器或 nvm；"
                "Ubuntu apt 版 node 无 corepack，需 npm i -g corepack）"
            ),
        )
    probe_errors: list[str] = []
    try:
        node_result = runner(["node", "--version"])
    except Exception as exc:  # noqa: BLE001
        probe_errors.append(_probe_failure_reason("node", exc=exc))
        node_version = "未知"
    else:
        if node_result.returncode == 0:
            node_version = (node_result.stdout or "").strip()
        else:
            node_version = "未知"
            if _probe_result_is_failure(node_result):
                probe_errors.append(_probe_failure_reason("node", result=node_result))
    details: list[str] = [f"node {node_version}"]
    missing: list[str] = []
    if shutil.which("corepack"):
        details.append("corepack 可用")
    else:
        missing.append("corepack 不可用")
        details.append("无 corepack")
    for pm in ("pnpm", "yarn"):
        if shutil.which(pm) is None:
            details.append(f"{pm} 不在 PATH（corepack 可用时仍可经 corepack {pm} 运行）")
            continue
        try:
            pm_result = runner([pm, "--version"])
        except Exception as exc:  # noqa: BLE001
            probe_errors.append(_probe_failure_reason(pm, exc=exc))
            details.append(f"{pm} 探测异常")
            continue
        if pm_result.returncode == 0:
            pm_version = (pm_result.stdout or "").strip()
        else:
            pm_version = "版本获取失败"
            if _probe_result_is_failure(pm_result):
                probe_errors.append(_probe_failure_reason(pm, result=pm_result))
        details.append(f"{pm} {pm_version}")
    if probe_errors:
        reason = "；".join(probe_errors)
        return CheckResult(
            "node_toolchain",
            STATUS_UNKNOWN,
            f"Node 前端工具链探测未完成：{reason}",
            detail="；".join(details),
            unknown_reason=reason,
            suggestion="确认 node/pnpm/yarn 可执行并重跑 lwa doctor",
        )
    if missing:
        extra = ""
        if shutil.which("pnpm") is None and shutil.which("yarn") is None:
            extra = "；pnpm/yarn 均不在 PATH，宿主前端构建将失败"
        return CheckResult(
            "node_toolchain",
            STATUS_WARN,
            f"node {node_version} 可用，但{'、'.join(missing)}{extra}",
            detail="；".join(details),
            suggestion="安装 corepack（Node.js 自带或 npm i -g corepack）后即可按需使用 pnpm/yarn",
        )
    return CheckResult(
        "node_toolchain",
        STATUS_OK,
        "Node 前端工具链可用（" + "；".join(details) + "）",
    )


def _is_caddy_executable_path(path_text: str) -> bool:
    """判断路径（含 Linux `` (deleted)`` 尾标）是否指向 caddy 可执行文件。"""
    cleaned = str(path_text or "").strip()
    if cleaned.endswith(" (deleted)"):
        cleaned = cleaned[: -len(" (deleted)")]
    name = os.path.basename(cleaned).lower()
    return name in {"caddy", "caddy.exe"}


def _verify_caddy_process_identity(
    workspace_root: Path,
    pid: int,
    executable: str,
    cmdline: str | None,
) -> tuple[bool, str | None]:
    """核实 PID 确实属于本工作区 Caddy，避免 PID 复用时把无关程序当成 Caddy 执行。"""
    if not _is_caddy_executable_path(executable):
        return False, f"进程可执行文件非 Caddy（{executable}）"
    if not cmdline:
        return False, f"无法读取 pid {pid} 命令行，不能仅依赖历史运行记录"
    # ps 和 read_pid_cmdline 的输出可能已丢失路径两侧的引号，不能按空格拆路径。
    command = _caddy_command_path(cmdline)
    if not command or not _is_caddy_executable_path(command):
        return False, "进程命令行不符合 caddy run/start 启动特征"
    configs = re.findall(r"(?:^|\s)--?config(?:=|\s+)(.+?)(?=\s+-|$)", cmdline)
    if len(configs) != 1:
        return False, "缺少唯一的本工作区 Caddy 配置参数"
    config = Path(configs[0].strip().strip("\"'"))
    gateway = workspace_root / "static-gateway"
    if not config.is_absolute() or config.resolve() not in {
        (gateway / "Caddyfile").resolve(), (gateway / ".caddy-bootstrap").resolve()
    }:
        return False, "Caddy 配置路径不属于当前工作区"
    return True, None


def _caddy_command_path(cmdline: str) -> str | None:
    match = re.match(r"^(.+?)\s+(?:run|start)(?:\s|$)", cmdline)
    return match[1].strip("\"'") if match else None


def _darwin_process_executable(pid: int) -> str | None:
    """macOS 上通过 libproc ``proc_pidpath`` 读取进程真实可执行文件路径。"""
    if not sys.platform == "darwin":
        return None
    try:
        import ctypes

        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        proc_pidpath = getattr(lib, "proc_pidpath")
        proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        proc_pidpath.restype = ctypes.c_int
        buf = ctypes.create_string_buffer(4096)
        if proc_pidpath(int(pid), buf, len(buf)) <= 0:
            return None
        decoded = buf.value.decode("utf-8", "surrogateescape")
    except (OSError, AttributeError, ValueError):
        return None
    return decoded if decoded and os.path.isabs(decoded) else None


def _running_caddy_binary(
    workspace_root: Path | None,
) -> tuple[int, str] | tuple[int, str, bool, str | None] | None:
    """只读解析本工作区 run/caddy.pid 指向的存活进程及其可执行文件路径。"""
    if workspace_root is None:
        return None
    root_path = Path(workspace_root)
    pid_path = root_path / "run" / "caddy.pid"
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    if pid <= 0 or not _pid_alive_local(pid):
        return None
    from local_webpage_access.daemon import read_pid_cmdline

    cmdline = read_pid_cmdline(pid)
    executable: str | None = None
    if sys.platform.startswith("linux"):
        try:
            executable = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            executable = None
    if not executable:
        # BUG-1652：macOS 的 ps 命令行可能只显示裸命令名 caddy；必须读取
        # 进程自身可执行文件（或启动记录），不能按 doctor 自身的 PATH 解析。
        executable = _darwin_process_executable(pid)
    if not executable and cmdline:
        executable = _caddy_command_path(cmdline)
    if not executable:
        return (pid, "", False, "无法识别 caddy.pid 对应可执行文件")
    if not os.path.isabs(executable):
        # 裸命令名：优先使用本工作区启动时记录的二进制绝对路径（仍由下方
        # 进程身份校验约束），不再用当前进程 PATH 猜测运行中的 Caddy。
        metadata = read_caddy_runtime(root_path)
        recorded = str(metadata.get("binaryPath") or "") if isinstance(metadata, dict) else ""
        if (
            recorded
            and os.path.isabs(recorded)
            and os.path.basename(recorded).lower() == os.path.basename(executable).lower()
        ):
            executable = recorded
        else:
            return (
                pid,
                executable,
                False,
                f"无法解析运行中 Caddy 进程的真实路径（裸命令名 {executable}）",
            )
    verified, reason = _verify_caddy_process_identity(
        root_path, pid, executable, cmdline
    )
    if not verified:
        return (pid, executable, False, reason)
    return pid, executable


def _caddy_version_line(result: subprocess.CompletedProcess[str]) -> str:
    lines = ((result.stdout or "") + (result.stderr or "")).strip().splitlines()
    return lines[0] if lines else ""


def check_caddy(
    config: Config,
    runner: SubprocessRunner = _default_runner,
    *,
    workspace_root: Path | None = None,
) -> CheckResult:
    """Caddy 版本检查：缺失时与启动判定一致（阻断或仅受限本机预览）。"""
    if config.staticGateway != "caddy":
        return CheckResult(
            "caddy",
            STATUS_SKIP,
            f"staticGateway={config.staticGateway}，跳过 Caddy 版本检查",
        )
    if not shutil.which("caddy"):
        from local_webpage_access.visibility_runtime import decide_gateway_backend

        decision = decide_gateway_backend(
            config, workspace_root=workspace_root, caddy_bin=False
        )
        if decision.blocked:
            return CheckResult(
                "caddy",
                STATUS_FAIL,
                "配置 staticGateway=caddy 但启动被阻断："
                + (decision.blocked_reason or "未找到 caddy"),
                suggestion=(
                    f"安装 Caddy ≥ {RECOMMENDED_CADDY_VERSION}（最低兼容 ≥ {MIN_CADDY_VERSION}）并加入 PATH"
                    + ("；" + "；".join(decision.steps) if decision.steps else "")
                    + "；不会把可见范围网关降级为 builtin 对外提供入口"
                ),
            )
        return CheckResult(
            "caddy",
            STATUS_WARN,
            "配置 staticGateway=caddy 但未找到 caddy；仅可用受限本机 builtin 预览，"
            "别名/远程/内部 HTTPS 不可用",
            suggestion=(
                f"安装 Caddy ≥ {RECOMMENDED_CADDY_VERSION}（最低兼容 ≥ {MIN_CADDY_VERSION}）并加入 PATH；"
                + ("；".join(decision.steps) if decision.steps else "")
            ),
        )
    try:
        result = runner(["caddy", "version"])
    except Exception as exc:  # noqa: BLE001
        reason = _probe_failure_reason("Caddy", exc=exc)
        return CheckResult(
            "caddy",
            STATUS_UNKNOWN,
            f"无法核实 Caddy 版本：{reason}",
            detail=reason,
            unknown_reason=reason,
            suggestion=f"确认 caddy 可执行且版本 ≥ {MIN_CADDY_VERSION}",
        )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        if _probe_result_is_failure(result):
            reason = _probe_failure_reason("Caddy", result=result)
            return CheckResult(
                "caddy",
                STATUS_UNKNOWN,
                f"无法核实 Caddy 版本：{reason}",
                detail=reason,
                unknown_reason=reason,
                suggestion=f"确认 caddy 可执行且版本 ≥ {MIN_CADDY_VERSION}",
            )
        return CheckResult(
            "caddy",
            STATUS_FAIL,
            "无法获取 Caddy 版本",
            detail=stderr[:200] or None,
            suggestion=f"确认 caddy 可执行且版本 ≥ {MIN_CADDY_VERSION}",
        )
    version = _caddy_version_line(result)
    if not version_ge(version, MIN_CADDY_VERSION):
        if not version.strip():
            # 评审-组5：空版本原产出"Caddy  不满足…"双空格消息
            return CheckResult(
                "caddy",
                STATUS_FAIL,
                "无法解析 Caddy 版本（命令无输出）",
                suggestion=f"确认 caddy 可执行且版本 ≥ {MIN_CADDY_VERSION}",
            )
        return CheckResult(
            "caddy",
            STATUS_FAIL,
            f"Caddy {version.strip()} 不满足最低要求 ≥ {MIN_CADDY_VERSION}",
            suggestion=f"升级 Caddy 至 ≥ {RECOMMENDED_CADDY_VERSION}（最低兼容 {MIN_CADDY_VERSION}）",
        )
    warnings: list[str] = []
    unknown_warnings: list[str] = []
    if not version_ge(version, RECOMMENDED_CADDY_VERSION):
        warnings.append(
            f"低于建议安全版本 ≥ {RECOMMENDED_CADDY_VERSION}（最低兼容 ≥ {MIN_CADDY_VERSION}）"
        )
    running = _running_caddy_binary(workspace_root)
    path_binary = shutil.which("caddy")
    if running is not None:
        if len(running) == 4:
            pid, running_binary, verified_caddy, unverified_reason = running
        else:
            pid, running_binary = running
            verified_caddy = _is_caddy_executable_path(running_binary)
            unverified_reason = (
                None
                if verified_caddy
                else f"可执行文件非 Caddy（{running_binary}）"
            )
        if not verified_caddy:
            warning = (
                f"caddy.pid（pid {pid}）无法确认为本工作区 Caddy 进程"
                f"（{unverified_reason or '身份未核实'}），已跳过版本探测"
            )
            warnings.append(warning)
            unknown_warnings.append(warning)
        else:
            deleted_marker = " (deleted)"
            deleted = running_binary.endswith(deleted_marker)
            probe_path = (
                running_binary[: -len(deleted_marker)] if deleted else running_binary
            )
            same_path = False
            if path_binary and not deleted:
                with contextlib.suppress(OSError):
                    same_path = os.path.realpath(probe_path) == os.path.realpath(path_binary)
            if path_binary and not deleted and not same_path:
                warnings.append(
                    f"实际运行二进制与 PATH 不一致（pid {pid}: {running_binary}；PATH: {path_binary}）"
                )
            running_version: str | None = None
            if deleted:
                warning = f"实际运行 Caddy 二进制已被删除或替换（pid {pid}: {running_binary}）；需受控重启后复检"
                warnings.append(warning)
                unknown_warnings.append(warning)
            elif same_path:
                metadata = read_caddy_runtime(workspace_root) if workspace_root is not None else None
                if metadata is None:
                    warning = f"缺少运行中 Caddy（pid {pid}）二进制指纹记录，无法确认实际运行版本；请受控重启后复检"
                    warnings.append(warning)
                    unknown_warnings.append(warning)
                elif metadata_matches_binary(metadata, probe_path):
                    running_version = version
                else:
                    warning = f"磁盘 Caddy 二进制已在进程启动后变化（pid {pid}），运行中可能仍为旧版本；需受控重启"
                    warnings.append(warning)
                    unknown_warnings.append(warning)
            else:
                metadata = read_caddy_runtime(workspace_root) if workspace_root is not None else None
                if metadata is not None and not metadata_matches_binary(metadata, probe_path):
                    warning = f"实际运行 Caddy 二进制与启动记录不一致（pid {pid}），运行版本无法确认；请受控重启"
                    warnings.append(warning)
                    unknown_warnings.append(warning)
                else:
                    try:
                        probe = runner([probe_path, "version"])
                    except Exception as exc:  # noqa: BLE001
                        warning = (
                            f"无法读取实际运行 Caddy（pid {pid}）版本："
                            f"{_probe_failure_reason('Caddy', exc=exc)}"
                        )
                        warnings.append(warning)
                        unknown_warnings.append(warning)
                    else:
                        if probe.returncode == 0:
                            running_version = _caddy_version_line(probe)
                        else:
                            warning = (
                                f"无法读取实际运行 Caddy（pid {pid}）版本："
                                f"{_probe_failure_reason('Caddy', result=probe)}"
                            )
                            warnings.append(warning)
                            unknown_warnings.append(warning)
            if running_version:
                if not version_ge(running_version, MIN_CADDY_VERSION):
                    warnings.append(
                        f"实际运行 Caddy {running_version.strip()} 低于最低要求 ≥ {MIN_CADDY_VERSION}"
                    )
                elif not version_ge(running_version, RECOMMENDED_CADDY_VERSION):
                    warnings.append(
                        f"实际运行 Caddy {running_version.strip()} 低于建议安全版本 ≥ {RECOMMENDED_CADDY_VERSION}"
                    )
    if warnings:
        return CheckResult(
            "caddy",
            STATUS_WARN,
            f"Caddy {version.strip()} 可用但需升级/核对：" + "；".join(warnings),
            suggestion=(
                f"升级 Caddy 至 ≥ {RECOMMENDED_CADDY_VERSION}，在维护窗口受控重启后"
                "核对 PATH 与实际运行二进制；普通 reload 不会替换运行中的二进制"
            ),
            unknown_reason="；".join(unknown_warnings) if unknown_warnings else None,
        )
    return CheckResult(
        "caddy",
        STATUS_OK,
        f"Caddy 可用（{version.strip()}，最低 {MIN_CADDY_VERSION} / 建议 {RECOMMENDED_CADDY_VERSION}）",
    )


def check_python_packages() -> CheckResult:
    """已安装的 fastapi / uvicorn 是否满足最低版本。"""
    issues: list[str] = []
    fastapi_ver = installed_package_version("fastapi")
    if fastapi_ver is None:
        issues.append("fastapi 未安装")
    elif not version_ge(fastapi_ver, MIN_FASTAPI_VERSION):
        issues.append(f"fastapi {fastapi_ver} < {MIN_FASTAPI_VERSION}")
    uvicorn_ver = installed_package_version("uvicorn")
    if uvicorn_ver is None:
        issues.append("uvicorn 未安装")
    elif not version_ge(uvicorn_ver, MIN_UVICORN_VERSION):
        issues.append(f"uvicorn {uvicorn_ver} < {MIN_UVICORN_VERSION}")
    if issues:
        return CheckResult(
            "python_packages",
            STATUS_FAIL,
            "Python 依赖版本不满足最低要求",
            detail="；".join(issues),
            suggestion=(
                f"运行 `pip install -U 'fastapi>={MIN_FASTAPI_VERSION}' "
                f"'uvicorn>={MIN_UVICORN_VERSION}'` 或 `pip install -e .`"
            ),
        )
    return CheckResult(
        "python_packages",
        STATUS_OK,
        (
            f"fastapi {fastapi_ver}（≥ {MIN_FASTAPI_VERSION}），"
            f"uvicorn {uvicorn_ver}（≥ {MIN_UVICORN_VERSION}）"
        ),
    )


def check_port_pool(
    config: Config,
    port_in_use: PortChecker = _default_port_in_use,
    *,
    allocated_ports: set[int] | None = None,
    exclude_ports: set[int] | None = None,
) -> CheckResult:
    """WBS-26.05：端口池可用性（排除 lwa 合法自用端口）。

    抽样检查池首尾；池范围很小（≤32）时全量检查。

    建议项 H（gateway-switch-access-review）：排除 lwa **合法自用**端口——
    ``managerPort``（管理页）、``staticGatewayPort``（Caddy 别名入口）、registry
    已分配的 hostPort。这些端口被 lwa 自身监听是预期状态，报为冲突会干扰切换后
    巡检（OPS-005 / OPS-030 / OPS-031 均有误报记录）。仅当端口池范围内的**外部**
    占用（非 lwa 进程）才判 FAIL。
    """
    allocated = allocated_ports or set()
    exclude = exclude_ports or set()
    # 合法自用端口：管理端口始终自用；别名入口端口（含 TLS/可选明文口）与
    # 管理面 TLS 口由 caddy/manager 自用（HTTPS 首版交付补齐覆盖面）。
    from local_webpage_access.config import tls_enabled as _tls_on

    self_ports: set[int] = {config.managerPort}
    if config.staticGatewayPort is not None:
        self_ports.add(config.staticGatewayPort)
    if _tls_on(config):
        self_ports.add(config.gatewayTlsPort)
        self_ports.add(config.managerTlsPort)
        if config.gatewayPlainPort is not None:
            self_ports.add(config.gatewayPlainPort)
    skip = allocated | exclude | self_ports

    conflicts: list[int] = []
    start = config.portPool.start
    end = config.portPool.end
    span = end - start + 1
    # 大范围抽样，小范围全量
    if span <= 32:
        candidates: list[int] = list(range(start, end + 1))
    else:
        candidates = [start, end, start + 1, end - 1, (start + end) // 2]
    for port in candidates:
        if port in skip:
            continue
        if port_in_use(port):
            conflicts.append(port)
    if conflicts:
        return CheckResult(
            "port_pool",
            STATUS_FAIL,
            f"端口池 {start}-{end} 存在外部占用",
            detail="被占用端口：" + ", ".join(str(p) for p in sorted(set(conflicts))),
            suggestion="修改 local-web.yml 的 portPool，或停止占用这些端口的外部进程",
        )
    self_summary = ", ".join(str(p) for p in sorted(self_ports | allocated))
    return CheckResult(
        "port_pool",
        STATUS_OK,
        f"端口池 {start}-{end}（抽样）无外部占用；已排除自用端口 {self_summary}",
    )


def _open_registry_readonly(db_path):
    """只读打开 registry：无待合并 WAL 时用 immutable 避免产生旁路文件。

    存在非空 ``-wal`` 时不能用 ``immutable=1``，否则会忽略已提交但未 checkpoint 的数据。
    """
    reg = Registry(db_path)
    wal = db_path.with_name(db_path.name + "-wal")
    try:
        pending_wal = wal.is_file() and wal.stat().st_size > 0
    except OSError:
        # 无法确认 WAL 状态时保守关闭 immutable，避免忽略已提交数据。
        pending_wal = True
    reg.open_readonly(immutable=not pending_wal)
    return reg


def check_registry(ws: Workspace) -> CheckResult:
    """WBS-26.06：SQLite registry 可读写，schema 版本正确。"""
    if not ws.db_path.is_file():
        return CheckResult(
            "registry",
            STATUS_FAIL,
            f"registry 数据库不存在：{ws.db_path}",
            suggestion="运行 `lwa init` 初始化工作区",
        )
    try:
        from local_webpage_access.registry.connection import (
            CURRENT_SCHEMA_VERSION,
            get_schema_version,
        )

        reg = _open_registry_readonly(ws.db_path)
        try:
            version = get_schema_version(reg.conn)
            count = reg.total_count()
        finally:
            reg.close()
        if version != CURRENT_SCHEMA_VERSION:
            return CheckResult(
                "registry",
                STATUS_WARN,
                f"registry schema 版本 {version}，当前代码期望 {CURRENT_SCHEMA_VERSION}",
                suggestion=(
                    "旧工作区不要直接重跑 `lwa init`；先执行 `lwa workspace "
                    "visibility-migrate-preview --json` 查看整套迁移/恢复计划，"
                    "再按提示执行 apply 或 restore"
                ),
            )
        return CheckResult(
            "registry",
            STATUS_OK,
            f"registry 可用（schema v{version}，{count} 个实例）",
        )
    except Exception as exc:
        return CheckResult(
            "registry",
            STATUS_FAIL,
            f"registry 访问失败：{exc}",
            suggestion="若数据库损坏，备份后删除并重新 `lwa init`",
        )


def check_static_gateway(ws: Workspace) -> CheckResult:
    """WBS-26.07：静态网关目录与模板就绪。"""
    if not ws.static_gateway.is_dir():
        return CheckResult(
            "static_gateway",
            STATUS_WARN,
            f"静态网关目录不存在：{ws.static_gateway}",
            suggestion="运行 `lwa init` 创建（不影响容器实例）",
        )
    return CheckResult("static_gateway", STATUS_OK, f"静态网关目录就绪（{ws.static_gateway}）")


_CADDY_IMPORT = re.compile(r'^\s*import[ \t]+(`[^`]*`|"(?:[^"\\]|\\.)*"|\S+)', re.MULTILINE)


def _imported_log_fragments(ws: Workspace, source: Path, text: str) -> set[Path]:
    """只匹配受管目录的配置片段，不按自定义 import 读取工作区外的文件。"""
    paths: set[Path] = set()
    for match in _CADDY_IMPORT.finditer(text):
        token = match[1]
        if token.startswith("`"):
            token = token[1:-1]
        elif token.startswith('"'):
            token = token[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        target = Path(os.path.abspath(source.parent / token))
        for folder in (ws.static_sites, ws.static_aliases):
            if target.parent != folder.absolute():
                continue
            if not any(char in target.name for char in "*?["):
                if target.suffix == ".conf" and target.is_file():
                    paths.add(folder / target.name)
            else:
                paths.update(
                    path for path in folder.glob("*.conf")
                    if fnmatch.fnmatch(path.name, target.name)
                )
    return paths


def check_caddy_log_redaction(ws: Workspace, config: Config | None = None) -> CheckResult:
    """BUG-1593/1594/1596：检出旧模型残留或自定义的未脱敏 Caddy 日志配置。"""
    if config is not None and getattr(config, "staticGateway", None) not in (None, "caddy"):
        return CheckResult(
            "caddy_log_redaction",
            STATUS_SKIP,
            f"staticGateway={config.staticGateway}，跳过 Caddy 日志脱敏巡检",
        )
    from local_webpage_access.caddy_logging import (
        has_redacted_global_log,
        has_unredacted_log_config,
    )
    from local_webpage_access.visibility_runtime import uses_visibility_model

    issues: list[str] = []
    unverifiable: list[str] = []
    main = ws.static_gateway / "Caddyfile"
    main_text = ""
    if main.is_file():
        try:
            main_text = main.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            issue = f"{main}: 无法读取主配置，无法核实日志脱敏：{exc}"
            issues.append(issue)
            unverifiable.append(issue)
        if main_text.strip():
            if not has_redacted_global_log(main_text):
                issues.append(
                    f"{main}: 缺少全局 log default 脱敏过滤（错误日志可能泄露查询令牌/请求头）"
                )
            if has_unredacted_log_config(main_text):
                issues.append(f"{main}: 存在未脱敏的 log 块或 format json")
    # BUG-1604：旧模型冷启动会重新组装全部片段，新模型只检查实际引用的片段。
    new_model = uses_visibility_model(config)
    if new_model:
        pending = _imported_log_fragments(ws, main, main_text)
    else:
        pending = {p for folder in (ws.static_sites, ws.static_aliases) for p in folder.glob("*.conf")}
    seen: set[Path] = set()
    while pending:
        path = pending.pop()
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            issue = f"{path}: 无法读取片段，无法核实日志脱敏：{exc}"
            issues.append(issue)
            unverifiable.append(issue)
            continue
        if has_unredacted_log_config(text):
            issues.append(f"{path}: 存在未脱敏的 log 块或 format json")
        if new_model:
            pending.update(_imported_log_fragments(ws, path, text) - seen)
    if issues:
        return CheckResult(
            "caddy_log_redaction",
            STATUS_WARN,
            f"发现 {len(issues)} 处 Caddy 日志配置未脱敏或无法核实",
            detail="\n".join(sorted(issues)),
            suggestion="执行 `lwa gateway on` 触发旧模型站点日志配置迁移/重新生成，"
            "随后重载网关；自定义模板会自动补齐脱敏 format，也可按提示重新启用实例",
            unknown_reason="；".join(unverifiable) if unverifiable else None,
        )
    return CheckResult(
        "caddy_log_redaction",
        STATUS_OK,
        "未发现未脱敏的 Caddy 日志配置",
    )


def _pid_alive_local(pid: int) -> bool:
    """跨平台 pid 存活探测（不依赖 psutil）。

    BUG-178：Windows 上 ``os.kill(pid, 0)`` 走 TerminateProcess 会真的杀掉进程，
    只读诊断（check_caddy_health 的 caddy.pid 存活探测）会误杀运行中的 Caddy
    master。改用 ``OpenProcess(SYNCHRONIZE)``，与 lifecycle/static_gateway 的
    ``is_pid_alive`` 实现一致；Unix 侧 ``os.kill(pid, 0)`` 仍是安全探针。
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _port_listener_hint(port: int) -> str | None:
    """BUG-794：lsof best-effort 查端口监听者（name/pid，去重）。

    lsof 不可用、查询失败或无人监听时返回 ``None``——「无监听者」与
    「无法确认」都由调用方按各自语义处理。
    """
    if shutil.which("lsof") is None:
        return None
    try:
        proc = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    hints: list[str] = []
    for line in proc.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            hint = f"{parts[0]}/pid={parts[1]}"
            if hint not in hints:
                hints.append(hint)
    return "、".join(hints) or None


def check_caddy_health(
    ws: Workspace,
    config: Config,
    *,
    runner: SubprocessRunner = _default_runner,
    registry: Registry | None = None,
) -> CheckResult:
    """IMP-020：Caddy 模式下的 master/admin/配置/可达性健康探针。

    仅 ``staticGateway=caddy`` 时探测（其他后端跳过）：

    1. admin :2019 是否在线（master 是否在跑）——不在线 FAIL，提示 ``lwa gateway on``；
    2. 主 Caddyfile ``caddy validate`` 是否通过——失败 FAIL，提示悬空 import（BUG-069）；
    3. ``run/caddy.pid`` 是否指向已死进程——stale 给 WARN（BUG-070）；
    4. master 在线时（提供 registry）：别名入口 ``:8080`` 与各 enabled 站点 hostPort
       可达性——不可达 WARN，提示 reload/核对站点配置。

    master 在线、配置有效、入口与站点均可达时返回 OK。
    """
    if config.staticGateway != "caddy":
        return CheckResult(
            "caddy_health",
            STATUS_SKIP,
            f"staticGateway={config.staticGateway}，跳过 Caddy 健康探针",
        )
    from local_webpage_access.static_gateway import StaticGateway

    # 不调 gateway.detect_backend()：caddy 缺失时它会 log.warning，经 RichHandler
    # 写入 stdout，污染 `lwa doctor --json` 的输出导致 JSON 不可解析（BUG-075）。
    # 此处静默判定 caddy 是否在 PATH，结果与 detect_backend 的 caddy/builtin 分支一致。
    if not shutil.which("caddy"):
        from local_webpage_access.visibility_runtime import decide_gateway_backend

        decision = decide_gateway_backend(
            config, workspace_root=getattr(ws, "root", None), caddy_bin=False
        )
        if decision.blocked:
            return CheckResult(
                "caddy_health",
                STATUS_FAIL,
                "Caddy 缺失，网关启动被阻断："
                + (decision.blocked_reason or "未找到 caddy"),
                suggestion=f"安装 Caddy ≥ {RECOMMENDED_CADDY_VERSION}（最低兼容 ≥ {MIN_CADDY_VERSION}）并加入 PATH 后执行 lwa gateway on",
            )
        return CheckResult(
            "caddy_health",
            STATUS_WARN,
            "配置 staticGateway=caddy 但未找到 caddy；仅可用受限本机 builtin 预览，"
            "不会开启别名/远程/内部 HTTPS",
            suggestion=f"安装 Caddy ≥ {RECOMMENDED_CADDY_VERSION}（最低兼容 ≥ {MIN_CADDY_VERSION}）并加入 PATH 后执行 lwa gateway on",
        )
    gateway = StaticGateway(ws, config)

    findings: list[str] = []
    # BUG-783：admin 端口按工作区分配（未分配回退 legacy :2019），文案跟实际端口。
    from local_webpage_access.admin_port import LEGACY_ADMIN_PORT, read_admin_port

    admin_port = read_admin_port(ws) or LEGACY_ADMIN_PORT
    try:
        admin_ok = gateway._admin_alive()
    except Exception as exc:  # noqa: BLE001
        reason = _probe_failure_reason("Caddy admin 探针", exc=exc)
        return CheckResult(
            "caddy_health",
            STATUS_UNKNOWN,
            f"无法核实 Caddy admin 状态：{reason}",
            detail=reason,
            unknown_reason=reason,
            suggestion="检查 Caddy 进程与 admin 端口权限后重跑 lwa doctor",
        )
    admin_occupier: str | None = None
    admin_attr_unknown = False
    if not admin_ok:
        # BUG-794：master 未运行时诊断登记端口的归属——被其它进程长期占用时
        # 给出占用者线索并换用针对性建议；不自动切换 admin 端口（已渲染进
        # 主配置），缺 lsof 时如实标注「归属未确认」。
        occupier = _port_listener_hint(admin_port)
        if occupier:
            admin_occupier = occupier
            findings.append(
                f"admin :{admin_port} 被其它进程占用（{occupier}），本工作区 master 未运行"
            )
        else:
            admin_attr_unknown = shutil.which("lsof") is None
            findings.append(f"admin :{admin_port} 不可达（master 未运行）")

    validate_ok = True
    probe_errors: list[str] = []
    main = gateway.main_config_path()
    if main.is_file():
        try:
            result = runner(
                ["caddy", "validate", "--config", str(main), "--adapter", "caddyfile"]
            )
        except Exception as exc:  # noqa: BLE001
            probe_errors.append(_probe_failure_reason("caddy validate", exc=exc))
        else:
            if result.returncode == 0:
                validate_ok = True
            elif _probe_result_is_failure(result):
                probe_errors.append(_probe_failure_reason("caddy validate", result=result))
            else:
                validate_ok = False
                stderr = (result.stderr or "").strip().splitlines()
                findings.append(
                    "主 Caddyfile validate 失败（可能悬空 import）"
                    + (f"：{stderr[0][:160]}" if stderr else "")
                )

    stale_pid = False
    pid_path = gateway.caddy_pid_path()
    if pid_path.is_file():
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            pid = None
        if pid is not None and not _pid_alive_local(pid):
            stale_pid = True

    # IMP-020：master 在线时探测别名入口 :8080 与各 enabled 站点 hostPort
    entry_unreachable = False
    site_unreachable: list[str] = []
    if admin_ok and registry is not None:
        # 别名入口 :staticGatewayPort——仅当存在路径别名时才应监听（无别名时该端口空闲）
        aliases: dict[str, str] = {}
        try:
            raw_aliases = registry.list_route_hosts()
        except Exception as exc:  # noqa: BLE001
            probe_errors.append(_probe_failure_reason("别名清单读取", exc=exc))
            raw_aliases = {}
        for alias, owner_id in raw_aliases.items():
            owner = str(owner_id)
            try:
                site = registry.get_static_site(owner)
                if site is not None:
                    # 停服静态站点会保留别名用于唯一性校验，但网关配置已禁用，不应探活。
                    if site.get("enabled"):
                        aliases[alias] = owner_id
                    continue
                instance = registry.get_instance(owner)
                if instance is not None and str(instance.get("status") or "").lower() == "stopped":
                    continue
                aliases[alias] = owner_id
            except Exception as exc:  # noqa: BLE001
                probe_errors.append(
                    _probe_failure_reason(f"别名 /{alias}/ 映射读取", exc=exc)
                )
        # BUG-720：TLS 模式下明文 :8080 站点块不再生成——入口端口必须跟随
        # lan_entry_port（verify_alias_live 内部自行处理 scheme / TLS 上下文）。
        from local_webpage_access.ports import lan_entry_port

        entry_port = lan_entry_port(config)
        if aliases and entry_port is not None:
            # S2-05 / #52：别名检查改为复用 verify_alias_live（抓取别名入口 HTML
            # 并探测其中引用的资源，而不仅是「/alias/ 可达」）；去掉「只查前 5 个」
            # 的数量上限，改为总时间预算控制——预算耗尽时剩余别名明确报告。
            from local_webpage_access.errors import RecognitionError
            from local_webpage_access.models import InstanceManifest
            from local_webpage_access.path_alias import verify_alias_live

            deadline = time.monotonic() + _ALIAS_CHECK_TIME_BUDGET
            alias_items = list(aliases.items())
            for idx, (probe_alias, owner_id) in enumerate(alias_items):
                if time.monotonic() >= deadline:
                    findings.append(
                        f"别名活验证时间预算（{_ALIAS_CHECK_TIME_BUDGET:.0f}s）耗尽，"
                        f"剩余 {len(alias_items) - idx} 个别名未检查："
                        + ", ".join(a for a, _ in alias_items[idx : idx + 3])
                        + ("…" if len(alias_items) - idx > 3 else "")
                    )
                    break
                serves_ui = True
                with contextlib.suppress(Exception):
                    owner = InstanceManifest.load(ws.app_manifest_path(str(owner_id)))
                    contract = getattr(owner, "capabilityContract", None) or {}
                    serves_ui = bool(contract.get("servesUi", True))
                try:
                    verify_alias_live(
                        config,
                        probe_alias,
                        entry_html=None,
                        instance_id=str(owner_id or probe_alias),
                        workspace=ws,
                        serves_ui=serves_ui,
                    )
                except RecognitionError as exc:
                    entry_unreachable = True
                    detail = (getattr(exc, "message", None) or str(exc))[:160]
                    kind = getattr(exc, "kind", None) or "content"
                    findings.append(
                        f"别名 /{probe_alias}/ 活验证失败（{kind}）：{detail}"
                    )
                except Exception as exc:  # noqa: BLE001 — 单个别名探测异常不中断整体
                    entry_unreachable = True
                    findings.append(
                        f"别名 /{probe_alias}/ 活验证异常：{str(exc)[:160]}"
                    )
        # 各 enabled 静态站点 hostPort
        try:
            rows = registry.list_instances()
        except Exception as exc:  # noqa: BLE001
            probe_errors.append(_probe_failure_reason("静态站点清单读取", exc=exc))
            rows = []
        for row in rows:
            if row.get("runtime") != "shared-static":
                continue
            try:
                iid = row["id"]
                site = registry.get_static_site(iid)
                if not site or not site.get("enabled"):
                    continue
                hp = site.get("host_port")
                if hp and not gateway.health_check(int(hp)):
                    site_unreachable.append(f"{iid}:{hp}")
            except Exception as exc:  # noqa: BLE001
                probe_errors.append(
                    _probe_failure_reason(f"静态站点 {row.get('id', '?')} 健康探测", exc=exc)
                )
                continue
        if site_unreachable:
            preview = ", ".join(site_unreachable[:5])
            more = f" 等 {len(site_unreachable)} 个" if len(site_unreachable) > 5 else ""
            findings.append(f"enabled 站点 hostPort 不可达：{preview}{more}")

    if not admin_ok:
        # BUG-794：占用者明确时给出针对性处置建议（本版不自动切换 admin 端口）。
        if admin_occupier:
            suggestion = (
                f"admin :{admin_port} 被 {admin_occupier} 占用——确认该进程可安全停止后"
                "释放端口，再执行 `lwa gateway on`；本版不自动切换 admin 端口（已渲染进主配置）"
            )
        elif admin_attr_unknown:
            suggestion = (
                "执行 `lwa gateway on` 启动 Caddy master；若启动失败，安装 lsof 后重跑"
                " doctor 以确认 admin 端口归属（当前缺少 lsof，归属未确认）"
            )
        else:
            suggestion = (
                "执行 `lwa gateway on` 启动 Caddy master；"
                "若反复失败，检查 static-gateway/sites 与主 Caddyfile 是否含悬空 import（BUG-069）"
            )
        return CheckResult(
            "caddy_health",
            STATUS_FAIL,
            "；".join(findings),
            suggestion=suggestion,
            unknown_reason="；".join(probe_errors) if probe_errors else None,
        )
    if not validate_ok:
        return CheckResult(
            "caddy_health",
            STATUS_FAIL,
            "；".join(findings),
            suggestion="主 Caddyfile 非法：执行 `lwa gateway off` 再 `lwa gateway on`，"
            "或核对 sites/ 与主配置 import 一致性",
            unknown_reason="；".join(probe_errors) if probe_errors else None,
        )
    if entry_unreachable or site_unreachable:
        return CheckResult(
            "caddy_health",
            STATUS_WARN,
            "；".join([*findings, *probe_errors]),
            suggestion="master 在线但部分入口/站点不可达：执行 `lwa gateway off` 再 "
            "`lwa gateway on`，或对不可达实例 `lwa restart <id>` 触发 reload",
            unknown_reason="；".join(probe_errors) if probe_errors else None,
        )
    if probe_errors:
        reason = "；".join(probe_errors)
        message = (
            "Caddy master 在线，但部分探测未完成，无法确认网关配置/入口全部正常："
            + reason
        )
        if findings:
            message = "；".join(findings) + "；" + message
        return CheckResult(
            "caddy_health",
            STATUS_UNKNOWN,
            message,
            detail="\n".join(probe_errors),
            unknown_reason=reason,
            suggestion="确认 Caddy validate 可执行且 registry 可读后重跑 lwa doctor；"
            "必要时执行 `lwa gateway off` 再 `lwa gateway on`",
        )
    if stale_pid:
        return CheckResult(
            "caddy_health",
            STATUS_WARN,
            "Caddy master 在线、配置有效，但 run/caddy.pid 指向已死进程（stale）",
            suggestion="执行 `lwa gateway off` 后 `lwa gateway on` 清理 stale pid（BUG-070）",
        )
    return CheckResult(
        "caddy_health",
        STATUS_OK,
        f"Caddy master 在线（admin :{admin_port}），主配置 validate 通过",
    )


# ---- 建议项 F：切换交接与地址漂移诊断（gateway-switch-access-review）----------


def _list_listeners(port: int) -> list[tuple[str, str]]:
    """best-effort：用 lsof 列出端口监听者 ``[(name, pid_str), ...]``。

    POSIX 上 lsof 可用；Windows / 无 lsof 时返回空列表（调用方据此 SKIP）。
    """
    if shutil.which("lsof") is None:
        return []
    try:
        result = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=4,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    listeners: list[tuple[str, str]] = []
    for line in result.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            listeners.append((parts[0], parts[1]))
    return listeners


# ---- DEV-094：工作区路径一致性（裸 mv 后残留诊断）---------------------------


_CADDY_BACKTICK_PATH = re.compile(r"`([^`]+)`")
_CADDY_DOUBLE_QUOTED_PATH = re.compile(r'"((?:\\.|[^"\\])*)"')


def _is_local_filesystem_path(raw: str) -> bool:
    """判断 Caddy 引号内字符串是否像本地绝对路径（非 URL）。"""
    s = raw.strip()
    if not s:
        return False
    lower = s.lower()
    if lower.startswith(("http://", "https://", "file:")):
        return False
    # Unix 绝对路径，或 Windows 盘符路径（含正斜杠形式）
    if s.startswith("/"):
        return True
    if len(s) >= 3 and s[1] == ":" and s[0].isalpha() and s[2] in "/\\":
        return True
    return False


_CADDY_OUTPUT_FILE_LINE = re.compile(r"^\s*output\s+file\s+", re.MULTILINE)


def _extract_caddy_local_paths(text: str) -> list[str]:
    """从 Caddyfile / 片段文本提取反引号或双引号包裹的本地路径。"""
    found: list[str] = []
    seen: set[str] = set()
    for match in _CADDY_BACKTICK_PATH.finditer(text):
        raw = match.group(1)
        if _is_local_filesystem_path(raw) and raw not in seen:
            seen.add(raw)
            found.append(raw)
    for match in _CADDY_DOUBLE_QUOTED_PATH.finditer(text):
        raw = match.group(1).replace('\\"', '"').replace("\\\\", "\\")
        if _is_local_filesystem_path(raw) and raw not in seen:
            seen.add(raw)
            found.append(raw)
    return found


def _is_caddy_runtime_created_path(text: str, ref: str) -> bool:
    """判断 Caddy 片段中的路径是否由 Caddy 运行时按需创建（不应要求预先存在）。

    ``log { output file <path> { ... } }`` 指向的日志文件由 Caddy 在首次写
    日志时自动创建（``static_gateway.generate_site_config`` 与主 Caddyfile
    统一入口块都会写入 ``<workspace>/logs/static-access.log``）。全新工作区或
    网关刚生成配置但尚无访问时该文件不存在属正常；若对其做
    ``Path.exists()`` 校验会误报“引用路径不存在”（BUG-428）。此类路径只需
    校验落在当前工作区内、且父目录可创建/写入即可。

    注意必须扫描**所有**出现位置：``generate_site_config`` 会在指令行之前
    写入 ``# 渲染变量：…`` 注释头，其中也含同一日志路径。若只看首次出现
    （BUG-428），命中的是注释行而非 ``output file`` 指令行，豁免失效。
    """
    start = 0
    while True:
        idx = text.find(ref, start)
        if idx == -1:
            return False
        # 取该路径所在行的前缀（到行首），判断是否以 `output file` 指令开头
        line_start = text.rfind("\n", 0, idx) + 1
        prefix = text[line_start:idx]
        if _CADDY_OUTPUT_FILE_LINE.match(prefix):
            return True
        start = idx + len(ref)


def _caddy_fragment_texts(ws: Workspace) -> list[tuple[str, str]]:
    """返回 [(label, text), ...]：主 Caddyfile + sites/*.conf + aliases/*.conf。"""
    out: list[tuple[str, str]] = []
    main = ws.static_gateway / "Caddyfile"
    if main.is_file():
        try:
            out.append((str(main), main.read_text(encoding="utf-8")))
        except OSError:
            pass
    for folder in (ws.static_sites, ws.static_aliases):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.conf")):
            try:
                out.append((str(path), path.read_text(encoding="utf-8")))
            except OSError:
                continue
    return out


def _path_field_mismatch(
    instance_id: str,
    field: str,
    actual: str | None,
    expected: str,
    *,
    source: str,
) -> str | None:
    """若 actual 存在且与期望不等，返回一行诊断；否则 None。"""
    if actual is None or actual == "":
        return None
    if actual == expected:
        return None
    return f"{instance_id} {source}.{field}: actual={actual} expected={expected}"


def check_workspace_path_consistency(
    ws: Workspace,
    config: Config,
    registry: Registry | None = None,
) -> CheckResult:
    """DEV-094：只读检查工作区派生路径、Caddy 引用与 SQLite data 挂载一致性。

    聚合为单一 ``workspace_path_consistency`` 结果：
    * 活跃 manifest/registry 的可确定派生字段 vs 当前 workspace 规范值；
    * 主 Caddyfile / sites / aliases 片段中本地路径必须在当前工作区内且存在
      （旧路径被 Docker 自动重建后仍"存在"，仅查存在性会漏报，BUG-426）；
    * Docker 可用时，SQLite 实例 LWA 管理的 data bind mount Source 是否漂移。

    历史 builds/events 与合法外部 ``sourceZipPath`` 不告警。Docker 不可用、
    挂载观测失败、或 registry 不可用/读取失败（BUG-430）时对应子项记 SKIP
    （无其他发现时整体 STATUS_SKIP，BUG-427），不把整个 doctor 判 FAIL。
    """
    from local_webpage_access.compose import _is_sqlite, container_data_paths
    from local_webpage_access.docker_runtime import DockerError, DockerRuntime
    from local_webpage_access.hosting import expected_workspace_derived_paths
    from local_webpage_access.models import InstanceManifest

    findings: list[str] = []
    mount_notes: list[str] = []

    # ---- 1) manifest / registry 派生字段 ---------------------------------
    # BUG-430：registry 不可用（None 或读取失败）时 rows 为空会漏掉全部
    # manifest/registry 字段比对与数据挂载检查——必须记 SKIP 而非静默假绿。
    rows: list[dict[str, Any]] = []
    registry_note: str | None = None
    if registry is None:
        registry_note = (
            "registry 不可用（未提供），manifest/registry 字段与数据挂载检查未完成（SKIP）"
        )
    else:
        try:
            rows = registry.list_instances()
        except Exception as exc:  # noqa: BLE001 — 只读诊断，registry 异常不阻断
            rows = []
            registry_note = (
                f"registry 读取失败，manifest/registry 字段与数据挂载检查未完成（SKIP）：{exc}"
            )
    if registry_note is not None:
        mount_notes.append(registry_note)

    for row in rows:
        iid = row["id"]
        expected = expected_workspace_derived_paths(ws, iid)
        manifest: InstanceManifest | None = None
        manifest_path = ws.app_manifest_path(iid)
        if manifest_path.is_file():
            try:
                manifest = InstanceManifest.load(manifest_path)
            except Exception:  # noqa: BLE001
                findings.append(f"{iid} manifest: 解析失败，跳过派生字段比对")
                continue

        if manifest is not None:
            miss = _path_field_mismatch(
                iid,
                "appPath",
                manifest.appPath,
                expected["appPath"],
                source="manifest",
            )
            if miss:
                findings.append(miss)
            if manifest.container is not None:
                miss = _path_field_mismatch(
                    iid,
                    "composePath",
                    manifest.container.composePath,
                    expected["composePath"],
                    source="manifest",
                )
                if miss:
                    findings.append(miss)
                miss = _path_field_mismatch(
                    iid,
                    "dockerfilePath",
                    manifest.container.dockerfilePath,
                    expected["dockerfilePath"],
                    source="manifest",
                )
                if miss:
                    findings.append(miss)
            if manifest.static is not None:
                miss = _path_field_mismatch(
                    iid,
                    "gatewayConfigPath",
                    manifest.static.gatewayConfigPath,
                    expected["gatewayConfigPath"],
                    source="manifest",
                )
                if miss:
                    findings.append(miss)

        # registry 侧同名字段（snake_case）
        if registry is not None:
            inst = registry.get_instance(iid) or row
            miss = _path_field_mismatch(
                iid,
                "appPath",
                inst.get("app_path"),
                expected["appPath"],
                source="registry",
            )
            if miss:
                findings.append(miss)
            crec = registry.get_container(iid)
            if crec:
                miss = _path_field_mismatch(
                    iid,
                    "composePath",
                    crec.get("compose_path"),
                    expected["composePath"],
                    source="registry",
                )
                if miss:
                    findings.append(miss)
                miss = _path_field_mismatch(
                    iid,
                    "dockerfilePath",
                    crec.get("dockerfile_path"),
                    expected["dockerfilePath"],
                    source="registry",
                )
                if miss:
                    findings.append(miss)
            srec = registry.get_static_site(iid)
            if srec:
                miss = _path_field_mismatch(
                    iid,
                    "gatewayConfigPath",
                    srec.get("gateway_config_path"),
                    expected["gatewayConfigPath"],
                    source="registry",
                )
                if miss:
                    findings.append(miss)

    # ---- 2) Caddy 本地路径引用：必须在当前工作区内且存在 -------------------
    ws_root = ws.root
    for label, text in _caddy_fragment_texts(ws):
        for ref in _extract_caddy_local_paths(text):
            ref_path = Path(ref)
            try:
                resolved = ref_path.resolve()
            except OSError:
                resolved = ref_path
            if not resolved.is_relative_to(ws_root):
                # BUG-426：旧路径可能仍然存在（如 Docker 自动重建的旧工作区），
                # 仅查存在性会漏报——必须按当前工作区判定规范归属。
                findings.append(
                    f"caddy {label}: 引用路径不在当前工作区 actual={ref} expected={ws_root} 之内"
                )
                continue
            # BUG-428：``log { output file <path> }`` 指向的日志文件由 Caddy
            # 运行时按需创建（全新工作区/无访问时尚不存在属正常），不应要求
            # 文件本身预先存在；只校验父目录落在工作区内（上面已校验整体在
            # 工作区内）即可。其余路径（root/import 等）必须预先存在。
            if _is_caddy_runtime_created_path(text, ref):
                continue
            if not ref_path.exists():
                findings.append(
                    f"caddy {label}: 引用路径不存在 "
                    f"actual={ref} expected=当前工作区内存在的本地路径"
                )

    # ---- 3) SQLite data bind mount（Docker 可用时）------------------------
    docker_ok = False
    try:
        docker_ok = bool(DockerRuntime.is_available())
    except Exception:  # noqa: BLE001
        docker_ok = False

    if not docker_ok:
        has_sqlite = False
        for row in rows:
            mp = ws.app_manifest_path(row["id"])
            if not mp.is_file():
                continue
            try:
                m = InstanceManifest.load(mp)
            except Exception:  # noqa: BLE001
                continue
            if _is_sqlite(m):
                has_sqlite = True
                break
        if has_sqlite:
            mount_notes.append("data mount: Docker 不可用，跳过挂载漂移检查（SKIP）")
    else:
        runtime = DockerRuntime(ws, registry)
        for row in rows:
            iid = row["id"]
            mp = ws.app_manifest_path(iid)
            if not mp.is_file():
                continue
            try:
                manifest = InstanceManifest.load(mp)
            except Exception:  # noqa: BLE001
                continue
            if not _is_sqlite(manifest):
                continue
            try:
                mounts = runtime.bind_mounts(iid, all_containers=True)
            except DockerError as exc:
                mount_notes.append(f"{iid} data mount: 观测失败，跳过（SKIP）：{exc}")
                continue
            except Exception as exc:  # noqa: BLE001
                mount_notes.append(f"{iid} data mount: 观测失败，跳过（SKIP）：{exc}")
                continue
            expected_src = ws.app_data(iid).resolve()
            destinations = set(container_data_paths(ws.app_current(iid), manifest))
            managed = [m for m in mounts if m.destination in destinations]
            # 评审-组5：data bind mount 整体缺失（volume 丢失/未挂载）此前静默
            # OK；destinations 非空而 managed 为空时显式告警
            if destinations and not managed:
                findings.append(
                    f"{iid} dataMount: 期望的 data 挂载（{'、'.join(sorted(destinations))}）"
                    f"在容器观测中整体缺失——数据库可能指向容器内临时层，重建会丢数据"
                )
            for mount in managed:
                actual = Path(mount.source).resolve() if mount.source else None
                if actual != expected_src:
                    findings.append(
                        f"{iid} dataMount[{mount.destination}]: "
                        f"actual={mount.source} expected={expected_src}"
                    )

    # ---- 聚合结果 --------------------------------------------------------
    detail_parts = findings + mount_notes
    detail = "\n".join(detail_parts) if detail_parts else None
    suggestion = (
        "优先运行 `lwa workspace relocate --verify` 核对迁移；"
        "若已裸 mv 到新路径，对受影响实例执行 `lwa rebuild <id>` / "
        "`lwa recover`（或 gateway on）修复派生路径与挂载"
    )
    if findings:
        return CheckResult(
            "workspace_path_consistency",
            STATUS_WARN,
            f"发现 {len(findings)} 处工作区路径不一致",
            detail=detail,
            suggestion=suggestion,
        )
    if mount_notes:
        # BUG-427/BUG-430：挂载检查或 registry 读取未完成不得报 OK——
        # JSON/自动化消费者会误以为已验证。返回 SKIP 并附未完成原因。
        return CheckResult(
            "workspace_path_consistency",
            STATUS_SKIP,
            "已完成项未见不一致；部分检查未完成（SKIP）",
            detail=detail,
            suggestion="待 registry / Docker 可用后重跑 lwa doctor，以完成全部一致性检查",
        )
    return CheckResult(
        "workspace_path_consistency",
        STATUS_OK,
        "工作区派生路径、Caddy 引用与数据挂载一致",
    )


def check_lan_url_stale(ws: Workspace, config: Config, registry: Registry) -> CheckResult:
    """同时核查实例 ``lanUrl`` 与 ``routeUrl`` 的地址来源和漂移。"""
    from local_webpage_access.lan_network import is_benchmark_ip
    from local_webpage_access.ports import (
        lan_reason_text,
        resolve_lan_ip,
        resolve_lan_resolution,
    )

    lan_ip = resolve_lan_ip(config)
    entries, skipped = _collect_lan_url_hosts(ws, registry)
    manual_bad = config.lanIpStrategy == "manual" and is_benchmark_ip(config.manualLanIp)
    known_bad = [item for item in entries if item[2] is None or is_benchmark_ip(item[2])]
    if manual_bad or known_bad:
        detail = ", ".join(
            f"{iid}({label}={host or 'URL 格式无效'})" for iid, label, host in known_bad[:8]
        )
        return CheckResult(
            "lan_url_stale",
            STATUS_WARN,
            "LAN 入口存在无效 URL 或基准测试地址"
            + ("（手工 LAN IP 位于基准测试网段）" if manual_bad else ""),
            detail="异常入口：" + detail if detail else None,
            suggestion=(
                "运行 `lwa access lan show` 查看候选，使用 `lwa access lan set <IP>` 设置可信地址"
                if manual_bad or lan_ip is None
                else "运行 `lwa access refresh` 用当前 LAN IP 刷新访问地址"
            ),
        )
    if lan_ip is None:
        resolution = resolve_lan_resolution(config)
        reason = lan_reason_text(resolution.reason, resolution.probe_address)
        if entries:
            detail = ", ".join(f"{iid}({label}={host})" for iid, label, host in entries[:8])
            return CheckResult(
                "lan_url_stale",
                STATUS_WARN,
                "无法解析当前 LAN IP，不能确认实例 lanUrl/routeUrl 是否仍有效"
                + (f"（{reason}）" if reason else ""),
                detail="待复核入口：" + detail,
                suggestion=(
                    "运行 `lwa access lan show` 查看候选；自动选择不可用时，"
                    "用 `lwa access lan set <IP>` 设置可信地址"
                ),
            )
        return CheckResult(
            "lan_url_stale",
            STATUS_SKIP,
            "无法解析当前 LAN IP，且无实例 lanUrl/routeUrl 需核对"
            + (f"（{reason}）" if reason else ""),
        )
    drifted_ids = [
        item for item in entries
        if item[2] and item[2] not in (lan_ip, "127.0.0.1", "::1", "localhost")
    ]
    if drifted_ids:
        drifted = [
            f"{iid}({label}={host})" for iid, label, host in drifted_ids
        ]
        return CheckResult(
            "lan_url_stale",
            STATUS_WARN,
            f"{len({item[0] for item in drifted_ids})} 个实例的 lanUrl/routeUrl "
            f"指向非当前 LAN IP（{lan_ip}）",
            detail="漂移实例：" + ", ".join(drifted[:8]),
            suggestion="运行 `lwa access refresh` 用当前 LAN IP 刷新所有实例访问地址",
        )
    from local_webpage_access.wsl_network import (
        REACH_WINDOWS_HOST,
        collect_wsl_network_snapshot,
    )

    try:
        snap = collect_wsl_network_snapshot()
    except Exception:  # noqa: BLE001
        snap = None
    if snap is not None and snap.guest_reachability == REACH_WINDOWS_HOST:
        return CheckResult(
            "lan_url_stale",
            STATUS_WARN,
            f"实例 lanUrl 与 guest 地址（{lan_ip}）一致，但该地址仅 Windows 宿主可达，"
            "不是局域网入口",
            suggestion="查看 wsl_lan_exposure；LWA 不会自动修改 Windows 网络",
        )
    if not entries:
        return CheckResult(
            "lan_url_stale",
            STATUS_SKIP,
            f"当前 LAN IP 为 {lan_ip}，尚无已登记的实例 LAN 入口可核对",
        )
    return CheckResult(
        "lan_url_stale",
        STATUS_OK,
        f"已登记的实例 lanUrl/routeUrl 与当前 LAN IP（{lan_ip}）一致"
        + ("" if not skipped else f"（{skipped} 个 manifest 跳过）"),
    )


def _collect_lan_url_hosts(
    ws: Workspace, registry: Registry
) -> tuple[list[tuple[str, str, str | None]], int]:
    from local_webpage_access.lan_network import lan_url_host

    entries: list[tuple[str, str, str | None]] = []
    skipped = 0
    for row in registry.list_instances():
        iid = row["id"]
        manifest_path = ws.app_manifest_path(iid)
        if not manifest_path.is_file():
            continue
        try:
            from local_webpage_access.models import InstanceManifest

            manifest = InstanceManifest.load(manifest_path)
        except Exception:  # noqa: BLE001
            skipped += 1
            continue
        if not manifest.network:
            continue
        for label, url in (
            ("lanUrl", manifest.network.lanUrl),
            ("routeUrl", manifest.network.routeUrl),
        ):
            if url:
                entries.append((iid, label, lan_url_host(url)))
    return entries, skipped


def _collect_lan_drifted_ids(
    ws: Workspace, registry: Registry, lan_ip: str | None
) -> tuple[list[tuple[str, str]], int]:
    """返回 ([(instance_id, host), ...], skipped_count)，包含两个 URL。"""
    entries, skipped = _collect_lan_url_hosts(ws, registry)
    drifted = [
        (iid, host) for iid, _label, host in entries
        if lan_ip and host and host not in (lan_ip, "127.0.0.1", "::1", "localhost")
    ]
    return drifted, skipped


def _wsl_cap_detail(snap: Any, name: str, extra: str) -> str:
    cap = snap.capabilities.get(name) if getattr(snap, "capabilities", None) else None
    if cap is None:
        return f"{name}:missing"
    reason = f"({cap.reason})" if cap.reason else ""
    suffix = f" {extra}" if extra else ""
    return f"{name}:{cap.status}{reason}{suffix}".rstrip()


def _listen_summary(snap: Any) -> str:
    items = getattr(snap, "tcp_listens", None) or []
    if not items:
        return ""
    return ",".join(f"{item.address}:{item.port}" for item in items[:8])


def _firewall_summary(snap: Any) -> str:
    rows = getattr(snap, "firewall_profiles", None) or []
    if not rows:
        return ""
    return ",".join(f"{name}:{action}" for name, action in rows)


def _hyperv_summary(snap: Any) -> str:
    hyperv = getattr(snap, "hyperv_firewall", None)
    if hyperv is None:
        return ""
    inbound = hyperv.default_inbound or "-"
    # BUG-989：标明采集的是生效策略（active）还是持久存储回退（persistent）。
    store = getattr(hyperv, "policy_store", None)
    suffix = f" store={store}" if store else ""
    return f"defaultInbound={inbound}{suffix}"


def _choose_wsl_exposure_view(views: list):
    """在各自成组的实例视图里选一条汇总，不跨实例拼接端口和观测。"""
    from local_webpage_access.wsl_network import (
        EXPOSURE_CANDIDATE_UNVERIFIED,
        EXPOSURE_ENTRY_MISSING,
        EXPOSURE_EXTERNALLY_VERIFIED,
    )

    if not views:
        return None
    for view in views:
        if view.observation_stale:
            return view
    for exposure in (
        EXPOSURE_ENTRY_MISSING,
        EXPOSURE_CANDIDATE_UNVERIFIED,
        EXPOSURE_EXTERNALLY_VERIFIED,
    ):
        for view in views:
            if view.lan_exposure == exposure:
                return view
    return views[0]


def check_wsl_lan_exposure(ws: Workspace, config: Config, registry: Registry) -> CheckResult:
    """BUG-923：WSL 下只读检查 Windows 入口与局域网暴露，不修改网络。"""
    from local_webpage_access.wsl_network import (
        EXPOSURE_CANDIDATE_UNVERIFIED,
        EXPOSURE_ENTRY_MISSING,
        EXPOSURE_EXTERNALLY_VERIFIED,
        collect_wsl_network_snapshot,
        describe_instance_access,
        observation_from_network,
    )

    try:
        snap = collect_wsl_network_snapshot()
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            "wsl_lan_exposure",
            STATUS_WARN,
            "WSL 网络探测失败，不能确认局域网入口",
            detail=str(exc),
            suggestion="检查 WSL interop 后重跑 lwa doctor；LWA 不会自动修改 Windows 网络",
        )
    if snap is None:
        return CheckResult("wsl_lan_exposure", STATUS_SKIP, "非 WSL，跳过 Windows 入口发现")

    views = []
    for row in registry.list_instances():
        manifest_path = ws.app_manifest_path(row["id"])
        if not manifest_path.is_file():
            continue
        try:
            from local_webpage_access.models import InstanceManifest

            manifest = InstanceManifest.load(manifest_path)
        except Exception:  # noqa: BLE001
            continue
        net = manifest.network
        host_port = net.hostPort if net and net.hostPort else None
        route_host = None
        if net and net.routeMode == "name" and net.routeHost:
            route_host = net.routeHost
        observation = observation_from_network(net)
        if host_port is None and route_host is None and observation is None:
            continue
        views.append(
            describe_instance_access(
                snap,
                host_port=host_port,
                route_host=route_host,
                config=config,
                observation=observation,
            )
        )
    view = _choose_wsl_exposure_view(views)
    if view is None:
        view = describe_instance_access(
            snap,
            host_port=None,
            route_host=None,
            config=config,
            observation=None,
        )
    details = [
        f"mode={snap.networking_mode}",
        f"windows={snap.windows_product or 'unknown'} {snap.windows_nt_version or ''}".rstrip(),
        f"package={snap.package_version or 'unknown'}",
        f"guestIp={snap.guest_ip or '-'}",
        f"hostLanIp={snap.host_lan_ip or '-'}",
        f"exposure={view.lan_exposure}",
        _wsl_cap_detail(snap, "tcp_listen", _listen_summary(snap)),
        _wsl_cap_detail(snap, "firewall", _firewall_summary(snap)),
        _wsl_cap_detail(snap, "hyperv_firewall", _hyperv_summary(snap)),
    ]
    if snap.declared_networking_mode and snap.declared_networking_mode != snap.networking_mode:
        details.append(
            f"declared={snap.declared_networking_mode} observed={snap.observed_networking_mode}"
        )
    if view.dynamic_ip_forwarding:
        details.append("现有 portproxy 指向会漂移的 WSL guest IP")
    unknown_caps = [
        f"{name}:{cap.status}({cap.reason})"
        for name, cap in snap.capabilities.items()
        if cap.status == "unknown"
    ]
    if unknown_caps:
        details.append("能力未知：" + ", ".join(unknown_caps))
    # BUG-937：缺口端口与 guidance 命令同源——无路径别名的实例取其 hostPort，
    # 不能一律写网关入口端口（否则标题说缺 :8080、命令却转发 18000）。
    entry_port = view.expected_port
    suggestion = view.guidance
    if view.lan_exposure == EXPOSURE_ENTRY_MISSING:
        return CheckResult(
            "wsl_lan_exposure",
            STATUS_WARN,
            "未发现可用的 Windows 局域网入口"
            + (f"（缺 :{entry_port} 转发）" if entry_port else ""),
            detail="；".join(details),
            suggestion=suggestion,
        )
    if view.lan_exposure == EXPOSURE_CANDIDATE_UNVERIFIED:
        msg = "已发现 Windows 入口候选，尚未从其他局域网设备验证"
        if view.observation_stale:
            msg = "观测 URL 缺失、无效或与当前网络/入口不匹配，入口仍待重新验证"
        if view.host_lan_url:
            msg += f"：{view.host_lan_url}"
        return CheckResult(
            "wsl_lan_exposure",
            STATUS_WARN,
            msg,
            detail="；".join(details),
            suggestion=suggestion,
        )
    if view.lan_exposure == EXPOSURE_EXTERNALLY_VERIFIED:
        obs = view.observation
        extra = ""
        if obs:
            extra = (
                f"（{obs.vantage} {obs.protocol} {obs.evidence} {obs.observed_at}）"
            )
        return CheckResult(
            "wsl_lan_exposure",
            STATUS_WARN,
            "已记录独立局域网设备验证"
            + (f"：{obs.url}" if obs and obs.url else "")
            + extra
            + "；网络或映射变化后须重新验证",
            detail="；".join(details),
            suggestion=suggestion,
        )
    return CheckResult(
        "wsl_lan_exposure",
        STATUS_WARN,
        view.note or "WSL 网络范围未能确认为局域网可达",
        detail="；".join(details),
        suggestion=suggestion,
    )


def check_source_freshness(ws: Workspace) -> CheckResult:
    """issue #8：源码新鲜度检查（WARN 级，纯离线）。

    * folder 源：复用 :func:`lifecycle.check_folder_source_staleness` 比对
      源目录指纹与上次同步指纹，漂移 / 源目录丢失 → WARN；
    * git 源：doctor 不触网，SKIP 并提示用 ``lwa rebuild <id>`` 触发在线检测；
    * zip 源：无上游，不参与。
    """
    from local_webpage_access.lifecycle import check_folder_source_staleness
    from local_webpage_access.models import InstanceManifest

    apps_root = ws.apps
    if not apps_root.is_dir():
        return CheckResult("source_freshness", STATUS_SKIP, "无实例目录")
    stale: list[str] = []
    missing: list[str] = []
    git_count = 0
    for manifest_path in sorted(apps_root.glob("*/local-web.json")):
        try:
            manifest = InstanceManifest.load(manifest_path)
        except Exception:  # noqa: BLE001 — 损坏 manifest 由其它检查报告
            continue
        source_kind = getattr(manifest, "sourceKind", "zip")
        if source_kind == "git":
            git_count += 1
            continue
        if source_kind != "folder":
            continue
        if check_folder_source_staleness(manifest) is None:
            continue
        source_dir = getattr(manifest, "sourceDirPath", None)
        if source_dir and not Path(source_dir).is_dir():
            missing.append(manifest.id)
        else:
            stale.append(manifest.id)
    problems = [f"{iid}（源码已变更）" for iid in stale] + [
        f"{iid}（源目录丢失）" for iid in missing
    ]
    if problems:
        return CheckResult(
            "source_freshness",
            STATUS_WARN,
            f"{len(problems)} 个 folder 源实例的源码与 current/ 不一致",
            detail="陈旧实例：" + ", ".join(problems[:8]),
            suggestion="运行 `lwa rebuild --sync <id>` 或 `lwa import --from-dir --update <id>` 同步源码后重建",
        )
    if git_count:
        return CheckResult(
            "source_freshness",
            STATUS_SKIP,
            f"{git_count} 个 git 源实例不做离线探测（运行 `lwa rebuild <id>` 时会在线检测并警告）",
        )
    return CheckResult(
        "source_freshness",
        STATUS_OK,
        "folder 源实例源码与 current/ 一致（zip 源无上游，不参与）",
    )


def check_database_url_alignment(ws: Workspace) -> CheckResult:
    """issue #15：SQLite 实例 DATABASE_URL 指向错位检查（WARN 级，纯离线）。

    读各容器实例 ``docker/.env`` 的 ``DATABASE_URL``，指向的库文件在宿主
    ``data/`` 中缺失或为空、但同目录存在其他非空库文件时 WARN——典型的
    "升级/重建后静默切到新空库"现场（数据文件还在，只是没被指向）。
    兜住存量已踩坑实例；无 DATABASE_URL（A.R01 未注入）不参与。
    """
    from local_webpage_access.compose import _is_sqlite, parse_sqlite_url
    from local_webpage_access.models import InstanceManifest

    apps_root = ws.apps
    if not apps_root.is_dir():
        return CheckResult("database_url_alignment", STATUS_SKIP, "无实例目录")
    misaligned: list[str] = []
    for manifest_path in sorted(apps_root.glob("*/local-web.json")):
        try:
            manifest = InstanceManifest.load(manifest_path)
        except Exception:  # noqa: BLE001 — 损坏 manifest 由其它检查报告
            continue
        if manifest.runtime.value != "docker-compose" or not _is_sqlite(manifest):
            continue
        env_path = ws.app_env_path(manifest.id)
        db_url: str | None = None
        try:
            if env_path.is_file():
                for raw in env_path.read_text(encoding="utf-8").splitlines():
                    line = raw.strip()
                    if line.startswith("export "):
                        line = line[len("export ") :].strip()
                    key, sep, value = line.partition("=")
                    if sep and key.strip() == "DATABASE_URL":
                        db_url = value.strip()
                        break
        except OSError:
            continue  # 读不出 .env 的情况由 generate_env 侧 fail-closed 管
        if not db_url:
            continue  # A.R01：未注入 DATABASE_URL 的实例不参与
        # BUG-600：改用与 compose 相同的统一解析——dotenv 去引号、urlparse 拆
        # query、仅 sqlite scheme，杜绝把合法在位库（带引号/带查询参数的 URL）
        # 误报为错位。仅对平铺 /app/data（LWA 管理挂载）与相对路径做 basename
        # 映射；其他容器目录（用户手工配置）与其他 scheme 不评判。宿主侧同为
        # apps/<id>/data/（RUNTIME_ROOT 布局的容器内路径不同，宿主目录一致）。
        parsed = parse_sqlite_url(db_url)
        if parsed is None or parsed[0] not in ("", "/app/data"):
            continue
        db_name = parsed[1]
        if not db_name:
            continue
        data_dir = ws.app_data(manifest.id)
        target = data_dir / db_name
        try:
            target_ok = target.is_file() and target.stat().st_size > 0
        except OSError:
            continue
        if target_ok:
            continue
        others = [
            p.name
            for p in _nonempty_sqlite_files_in(data_dir)
            if p.name != db_name
        ]
        if others:
            misaligned.append(f"{manifest.id}（指向 {db_name}，另有 {', '.join(others[:4])}）")
    if misaligned:
        return CheckResult(
            "database_url_alignment",
            STATUS_WARN,
            f"{len(misaligned)} 个 SQLite 实例的 DATABASE_URL 指向缺失/空库，但 data/ 存在其他非空库",
            detail="疑似错位实例：" + ", ".join(misaligned[:8]),
            suggestion="数据文件仍在 data/，只是未被指向；在 docker/.env 手动改写 "
            "DATABASE_URL=sqlite:////app/data/<文件名> 后 `lwa rebuild <id>`（issue #15）",
        )
    return CheckResult(
        "database_url_alignment",
        STATUS_OK,
        "SQLite 实例 DATABASE_URL 指向的库文件均在位（无注入实例不参与）",
    )


def _nonempty_sqlite_files_in(data_dir: Path) -> list[Path]:
    """issue #15：列目录下非空 SQLite 文件（排除 -wal/-shm 边车），与 compose 同口径。

    BUG-991：AppleDouble ``._*`` 元数据文件不参与盘点。
    """
    if not data_dir.is_dir():
        return []
    out: list[Path] = []
    for entry in sorted(data_dir.iterdir()):
        if not entry.is_file():
            continue
        if is_os_metadata_name(entry.name):
            continue
        name = entry.name.lower()
        if name.endswith(("-wal", "-shm")):
            continue
        if not name.endswith((".db", ".sqlite", ".sqlite3")):
            continue
        try:
            if entry.stat().st_size <= 0:
                continue
        except OSError:
            continue
        out.append(entry)
    return out


def check_backend_handoff(ws: Workspace, config: Config, registry: Registry) -> CheckResult:
    """建议 F / G3：检测 builtin 与 caddy 在同一 hostPort 上双开（切换残留）。

    切换 builtin↔caddy 时若旧进程未停干净（建议 A 前的现场已观察到），同一
    hostPort 会同时被 Python ``http.server`` 与 Caddy 监听，行为不确定、排障极难。
    用 lsof 检查每个 enabled 静态站点的 hostPort，发现双开则 FAIL。无 lsof 时 SKIP。
    """
    double: list[str] = []
    probed = 0
    for row in registry.list_instances():
        if row.get("runtime") != "shared-static":
            continue
        iid = row["id"]
        site = registry.get_static_site(iid)
        if not site or not site.get("enabled"):
            continue
        hp = site.get("host_port")
        if not hp:
            continue
        listeners = _list_listeners(int(hp))
        if not listeners:
            continue
        probed += 1
        names = {name.lower() for name, _ in listeners}
        has_caddy = any("caddy" in n for n in names)
        has_python = any("python" in n or "http.server" in n for n in names)
        if has_caddy and has_python:
            double.append(f"{iid}:{hp}（{', '.join(sorted(names))}）")
    if probed == 0:
        return CheckResult(
            "backend_handoff",
            STATUS_SKIP,
            "无 enabled 静态站点 hostPort 可探（或 lsof 不可用）",
        )
    if double:
        return CheckResult(
            "backend_handoff",
            STATUS_FAIL,
            f"{len(double)} 个 hostPort 上 builtin + caddy 双开（切换未彻底交接）",
            detail="双开端口：" + ", ".join(double),
            suggestion="运行 `lwa gateway off` 再 `lwa gateway on`，统一停掉残留进程后重启网关",
        )
    return CheckResult(
        "backend_handoff",
        STATUS_OK,
        f"已探 {probed} 个 enabled 静态 hostPort，未发现 builtin+caddy 双开",
    )


def check_port_contention(
    ws: Workspace, config: Config, *, registry: Registry | None = None
) -> CheckResult:
    """建议 F / §2.7：检测关键端口上的**非预期**监听者（测试/外部孤儿）。

    陈旧监听不只来自 builtin↔caddy 切换，也可能来自 pytest 泄漏的真实 Caddy
    占 ``:2019``（现场 pid 75224，见复盘 §2.7）。本检查断言关键端口上的监听者
    符合当前后端与工作区预期：

    * admin 端口（BUG-783：本工作区分配端口，未分配回退 :2019）：若有监听者但**非** ``run/caddy.pid`` 所记 master，判 FAIL（孤儿）；
    * ``:staticGatewayPort``（别名入口）：caddy 后端下应仅 caddy 监听。

    无 lsof 时 SKIP（无法判定监听者身份）。

    仅在 ``staticGateway=caddy`` 时检查——:2019 / 别名入口都是 caddy 的端口，
    builtin 模式工作区不占用它们，其上的陈旧监听不属本工作区 concern（避免 builtin
    工作区因机器上残留的测试 caddy 而 doctor FAIL）。builtin+caddy 双开由
    :func:`check_backend_handoff` 负责。
    """
    from local_webpage_access.static_gateway import StaticGateway

    if config.staticGateway != "caddy":
        return CheckResult(
            "port_contention",
            STATUS_SKIP,
            f"staticGateway={config.staticGateway}，:2019/别名入口非本工作区占用，跳过",
        )
    findings: list[str] = []
    probed = 0
    gateway = StaticGateway(ws, config)
    # BUG-783：admin 探测本工作区分配端口（未分配回退 legacy :2019）
    from local_webpage_access.admin_port import LEGACY_ADMIN_PORT, read_admin_port

    admin_port = read_admin_port(ws) or LEGACY_ADMIN_PORT
    admin_listeners = _list_listeners(admin_port)
    caddy_pid = None
    pid_path = gateway.caddy_pid_path()
    if pid_path.is_file():
        try:
            caddy_pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            caddy_pid = None
    if admin_listeners:
        probed += 1
        non_self = [
            (name, pid)
            for name, pid in admin_listeners
            if caddy_pid is None or pid != str(caddy_pid)
        ]
        if non_self and not gateway._admin_alive():
            # admin 端口被占但非本工作区 caddy master（admin 不可达说明不是健康 master）
            findings.append(
                f":{admin_port} 被 {len(non_self)} 个非预期进程占用"
                f"（{', '.join(sorted({n for n, _ in non_self}))}）——疑似测试/外部孤儿"
            )
        elif non_self:
            findings.append(
                f":{admin_port} 存在非本工作区 caddy.pid 记录的监听者"
                f"（{', '.join(sorted({n for n, _ in non_self}))}）"
            )
    # 别名入口（TLS 模式为 gatewayTlsPort + 可选 gatewayPlainPort；明文模式
    # 为 staticGatewayPort）：caddy 后端下应仅 caddy 监听。存在非 caddy 监听者
    # 即 FAIL（含 caddy+python 混合），不得因「有 caddy」放行。
    from local_webpage_access.config import tls_enabled as _tls_on

    entry_ports: set[int] = set()
    if _tls_on(config):
        entry_ports.add(int(config.gatewayTlsPort))
        if config.gatewayPlainPort is not None:
            entry_ports.add(int(config.gatewayPlainPort))
    elif config.staticGatewayPort is not None:
        entry_ports.add(int(config.staticGatewayPort))
    entry_port: int | None = None
    from local_webpage_access.visibility_runtime import uses_visibility_model

    visibility_ports: set[int] = set()
    if uses_visibility_model(config):
        try:
            from local_webpage_access.visibility_routes import load_route_manifest

            plan = load_route_manifest(ws)
        except Exception:  # noqa: BLE001 — 清单损坏由 visibility 检查报告
            plan = None
        if plan is not None:
            for route in plan.routes:
                if route.scope in ("public", "private", "management"):
                    with contextlib.suppress(TypeError, ValueError):
                        visibility_ports.add(int(route.listen_port))
    all_checked_ports = sorted(entry_ports | visibility_ports)
    for entry_port in all_checked_ports:
        entry_listeners = _list_listeners(int(entry_port))
        if entry_listeners:
            probed += 1
            non_caddy = sorted(
                {name.lower() for name, _ in entry_listeners if "caddy" not in name.lower()}
            )
            if non_caddy:
                label = "别名入口" if entry_port in entry_ports else "可见范围专用/远程管理入口"
                findings.append(
                    f":{entry_port}（{label}）存在非 caddy 监听者（{', '.join(non_caddy)}）"
                )
    if probed == 0:
        if shutil.which("lsof") is None:
            # S2-07：归属探测手段缺失时显式可见（WARN），而不是静默 SKIP——
            # 用户需要知道「关键端口监听者身份不可校验」这一不确定性。
            return CheckResult(
                "port_contention",
                STATUS_WARN,
                "归属未确认（缺少 lsof）：无法校验关键端口监听者身份",
                suggestion="安装 lsof 后重跑 lwa doctor（Linux 常用包名 lsof）",
            )
        return CheckResult(
            "port_contention",
            STATUS_SKIP,
            "关键端口无监听者，跳过",
        )
    if findings:
        return CheckResult(
            "port_contention",
            STATUS_FAIL,
            "；".join(findings),
            suggestion="确认监听者来源：测试泄漏用 pkill 清理；外部进程改用其他端口；"
            "本工作区用 `lwa gateway off` 再 `lwa gateway on`",
        )
    checked_label = ", ".join(
        ":" + str(port) for port in [admin_port, *all_checked_ports]
    )
    return CheckResult(
        "port_contention",
        STATUS_OK,
        f"关键端口（{checked_label}）监听者符合预期",
    )


def check_disk_space(ws: Workspace, *, min_gb: float = 1.0) -> CheckResult:
    """WBS-26.08：工作区所在磁盘剩余空间。"""
    try:
        usage = shutil.disk_usage(str(ws.root))
    except OSError as exc:
        return CheckResult(
            "disk_space",
            STATUS_SKIP,
            f"无法获取磁盘信息：{exc}",
        )
    free_gb = usage.free / (1024**3)
    if free_gb < min_gb:
        return CheckResult(
            "disk_space",
            STATUS_FAIL,
            f"磁盘剩余 {free_gb:.2f} GB，低于阈值 {min_gb} GB",
            detail=f"total={usage.total / 1024**3:.1f}GB used={usage.used / 1024**3:.1f}GB",
            suggestion="清理工作区 inbox/ 与 logs/，或迁移工作区到更大磁盘",
        )
    if free_gb < min_gb * 3:
        return CheckResult(
            "disk_space",
            STATUS_WARN,
            f"磁盘剩余 {free_gb:.2f} GB，接近阈值",
            suggestion="关注磁盘占用增长",
        )
    return CheckResult("disk_space", STATUS_OK, f"磁盘剩余 {free_gb:.2f} GB（充足）")


def check_memory() -> CheckResult:
    """WBS-26.09：内存与 swap（跨平台尽力检测）。"""
    try:
        import psutil

        mem = psutil.virtual_memory()
        swap = psutil.swap_memory()
        total_gb = mem.total / 1024**3
        avail_gb = mem.available / 1024**3
        if avail_gb < 0.2:
            return CheckResult(
                "memory",
                STATUS_FAIL,
                f"可用内存仅 {avail_gb:.2f} GB",
                detail=f"total={total_gb:.1f}GB swap={swap.total / 1024**3:.1f}GB",
                suggestion="停止部分实例或增加 swap",
            )
        return CheckResult(
            "memory",
            STATUS_OK,
            f"内存可用 {avail_gb:.1f} / {total_gb:.1f} GB",
        )
    except ImportError:
        pass

    # 回退：Linux /proc/meminfo
    if sys.platform.startswith("linux"):
        try:
            info: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                key, _, rest = line.partition(":")
                info[key.strip()] = int(rest.strip().split()[0]) * 1024
            # 评审-组5：内核 <3.14/精简容器无 MemAvailable，原直接得 0 误报
            # FAIL"可用内存 0.00GB"；回退 MemFree，仍缺失走 SKIP 分支
            avail = info.get("MemAvailable") or info.get("MemFree") or 0
            total = info.get("MemTotal", 0)
            if not avail:
                # 评审-组5：MemAvailable 与 MemFree 均缺失（极端精简内核）时
                # 无法判定，SKIP 而非按 0GB 误报 FAIL
                return CheckResult(
                    "memory",
                    STATUS_SKIP,
                    "/proc/meminfo 缺少 MemAvailable/MemFree，跳过内存检查",
                )
            avail_gb = avail / 1024**3
            total_gb = total / 1024**3
            if avail_gb < 0.2:
                return CheckResult(
                    "memory",
                    STATUS_FAIL,
                    f"可用内存仅 {avail_gb:.2f} GB（/proc/meminfo）",
                    suggestion="停止部分实例或增加 swap",
                )
            return CheckResult(
                "memory",
                STATUS_OK,
                f"内存可用 {avail_gb:.1f} / {total_gb:.1f} GB（/proc/meminfo）",
            )
        except OSError:
            pass

    return CheckResult(
        "memory",
        STATUS_SKIP,
        f"无法检测内存（{platform.system()} 无 psutil）",
        suggestion="pip install psutil 以启用内存检查",
    )


# ---- 单实例诊断（WBS-26.10/11）---------------------------------------------


def _redact_checks(checks: list[CheckResult], ws: Workspace | None = None) -> list[CheckResult]:
    """统一脱敏诊断项文本（凭据/私钥/宿主机路径），避免导出泄漏。"""
    from local_webpage_access.redaction import redact_text

    root = str(getattr(ws, "root", "") or "") or None
    output: list[CheckResult] = []
    for c in checks:
        if not isinstance(c, CheckResult):
            # 测试替身可能只提供 name/status；保持原对象，不尝试脱敏。
            output.append(c)
            continue
        output.append(
            CheckResult(
                c.name,
                c.status,
                redact_text(c.message, root) or c.message,
                detail=redact_text(c.detail, root) if c.detail else c.detail,
                suggestion=redact_text(c.suggestion, root) if c.suggestion else c.suggestion,
                advisory=c.advisory,
            )
        )
    return output


def diagnose_instance(ws: Workspace, registry: Registry, instance_id: str) -> list[CheckResult]:
    """WBS-26.10：对单个实例执行健康诊断，返回检查项列表。"""
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.paths import validate_instance_id

    results: list[CheckResult] = []

    # 0. id 合法性（BUG-025）
    try:
        validate_instance_id(instance_id)
    except Exception as exc:
        results.append(
            CheckResult(
                f"instance:{instance_id}",
                STATUS_FAIL,
                f"实例 id 非法：{exc}",
                suggestion="实例 id 仅允许小写字母、数字、短横线",
            )
        )
        return results

    # 1. registry 中存在
    if not registry.instance_exists(instance_id):
        results.append(
            CheckResult(
                f"instance:{instance_id}",
                STATUS_FAIL,
                f"实例 {instance_id} 不在 registry",
                suggestion="确认 id 正确，或运行 `lwa list` 查看全部实例",
            )
        )
        return results

    # 2. manifest 文件
    manifest_path = ws.app_manifest_path(instance_id)
    if not manifest_path.is_file():
        results.append(
            CheckResult(
                f"instance:{instance_id}:manifest",
                STATUS_FAIL,
                f"manifest 缺失：{manifest_path}",
                suggestion="manifest 丢失，建议 remove 后重新导入",
            )
        )
    else:
        try:
            manifest = InstanceManifest.load(manifest_path)
            results.append(
                CheckResult(
                    f"instance:{instance_id}:manifest",
                    STATUS_OK,
                    f"manifest 完整（kind={manifest.kind}）",
                )
            )
        except Exception as exc:
            results.append(
                CheckResult(
                    f"instance:{instance_id}:manifest",
                    STATUS_FAIL,
                    f"manifest 解析失败：{exc}",
                    suggestion=f"检查 {manifest_path} 是否为合法 JSON",
                )
            )

    # 3. 实例目录
    app_dir = ws.app_dir(instance_id)
    if not app_dir.is_dir():
        results.append(
            CheckResult(
                f"instance:{instance_id}:files",
                STATUS_FAIL,
                f"实例目录缺失：{app_dir}",
                suggestion="文件丢失，建议 remove 后重新导入",
            )
        )
    else:
        results.append(
            CheckResult(
                f"instance:{instance_id}:files",
                STATUS_OK,
                f"实例目录就绪（{app_dir}）",
            )
        )

    # 4. 状态与最近错误
    status_row = registry.get_instance(instance_id)
    if status_row:
        status = status_row.get("status") or "?"
        last_error = status_row.get("last_error")
        desired = status_row.get("desired_state") or "?"
        if status == "failed":
            results.append(
                CheckResult(
                    f"instance:{instance_id}:status",
                    STATUS_FAIL,
                    f"实例状态 failed（期望 {desired}）",
                    detail=last_error or None,
                    suggestion="查看 logs/ 下的 run.log 与 build 日志；"
                    "可调用对应 skill 排障后 `lwa restart`",
                )
            )
        elif status == "pending":
            results.append(
                CheckResult(
                    f"instance:{instance_id}:status",
                    STATUS_WARN,
                    "实例 pending（未识别或未启动）",
                    suggestion="确认来源可信后 `lwa start`，或用 skill 补全配置",
                )
            )
        else:
            results.append(
                CheckResult(
                    f"instance:{instance_id}:status",
                    STATUS_OK,
                    f"实例状态 {status}（期望 {desired}）",
                )
            )

    # 5. 最近事件
    events = registry.list_events(instance_id, limit=5)
    if events:
        recent = events[0]
        results.append(
            CheckResult(
                f"instance:{instance_id}:events",
                STATUS_OK,
                f"最近事件：[{recent['event_type']}] {recent['message'][:80]}",
            )
        )

    # 6. 日志文件存在性
    run_log = ws.app_logs(instance_id) / "run.log"
    if run_log.is_file():
        size = run_log.stat().st_size
        results.append(
            CheckResult(
                f"instance:{instance_id}:logs",
                STATUS_OK,
                f"运行日志存在（{size} 字节）：{run_log}",
            )
        )
    else:
        results.append(
            CheckResult(
                f"instance:{instance_id}:logs",
                STATUS_WARN,
                f"未找到运行日志：{run_log}",
                suggestion="实例可能从未启动；运行 `lwa start {instance_id}`",
            )
        )

    # 7. 兼容性预检发现（IMP-056 Gate-2，B.06）
    try:
        manifest = InstanceManifest.load(manifest_path)
        findings = getattr(manifest, "compatibilityFindings", [])
        if findings:
            critical = [f for f in findings if f.severity == "critical"]
            warning = [f for f in findings if f.severity == "warning"]
            parts = []
            if critical:
                parts.append(f"{len(critical)} critical")
            if warning:
                parts.append(f"{len(warning)} warning")
            info_count = len(findings) - len(critical) - len(warning)
            if info_count > 0:
                parts.append(f"{info_count} info")
            summary = "、".join(parts)
            detail_lines = []
            for f in findings[:10]:
                loc = f" ({f.file}:{f.line})" if f.file else ""
                detail_lines.append(f"[{f.checkId}/{f.severity}] {f.title}{loc}")
            results.append(
                CheckResult(
                    f"instance:{instance_id}:compatibility",
                    STATUS_WARN if critical else STATUS_OK,
                    f"兼容性预检：{summary}（不阻断 / 以 IMP-055 为准）",
                    detail="\n".join(detail_lines) if detail_lines else None,
                    suggestion="参考各 finding 的 fix 建议；设别名时仍以 IMP-055 运行时探测为准",
                )
            )
    except Exception:  # noqa: BLE001 - 兼容性检查不阻断诊断
        pass

    return _redact_checks(results, ws)


# ---- 自有服务运行态与重启韧性（IMP-060）-------------------------------------


# 事故实证修复命令（§14.1：Ubuntu 裸进程重启后丢失半天的现场修复）
_RECOMMENDED_INSTALL_CMD_LINUX = "lwa autostart install --with-caddy --linger"
_RECOMMENDED_INSTALL_CMD_MACOS = "lwa autostart install --with-caddy"

_SERVICE_START_CMD = {
    "daemon": "lwa daemon on",
    "manager": "lwa manager on",
    "gateway": "lwa gateway on",
}


def _service_observed_running(
    name: str,
    ws: Workspace,
    config: Config,
    *,
    errors: list[str] | None = None,
) -> bool | None:
    """观测指定服务是否运行；探测异常返回 ``None`` 并记录未知原因。"""
    try:
        if name == "daemon":
            from local_webpage_access import daemon as daemon_mod

            return bool(daemon_mod.is_running(ws))
        if name == "manager":
            from local_webpage_access import manager_service

            return bool(manager_service.is_running(ws, config))
        from local_webpage_access import gateway_service

        return bool(gateway_service.is_gateway_running(ws, config))
    except Exception as exc:  # noqa: BLE001 — 探测异常按未知处理，不误报 FAIL
        if errors is not None:
            errors.append(f"{name}: {_probe_failure_reason('运行态探测', exc=exc)}")
        return None


def _read_service_state_for_intent(name: str, ws: Workspace) -> Any:
    """读取指定服务的状态文件对象（IMP-064.05：doctor 消费失败观测）。"""
    try:
        if name == "daemon":
            from local_webpage_access import daemon as daemon_mod

            return daemon_mod.read_state(ws)
        if name == "manager":
            from local_webpage_access import manager_service

            return manager_service.read_state(ws)
        if name == "gateway":
            from local_webpage_access import gateway_service

            return gateway_service.read_state(ws)
    except Exception:  # noqa: BLE001 — 状态读取失败按无观测处理
        return None
    return None


def check_service_runtime_state(ws: Workspace, config: Config) -> CheckResult:
    """IMP-060.01：比对自有服务意图（enabled）与观测（is_running）。

    enabled=true 且未运行 → **FAIL**（当前就是故障），建议文含恢复命令；
    IMP-064.05：FAIL 文案与 detail 追加 ``lastStartError`` 失败原因与熔断状态
    （去污染后 enabled=true 才语义真实；存量污染仍可能假绿，见 §16.2）。
    enabled=false → PASS（detail 注明「已按意图停用」）；gateway 在
    ``staticGateway != caddy`` 时不参与判定。
    """
    from local_webpage_access.service_failures import (
        failure_note,
        start_failure_circuit_open,
    )
    from local_webpage_access.service_intent import (
        INTENT_ENABLED,
        INTENT_NOT_APPLICABLE,
        SERVICE_NAMES,
        service_intent,
    )

    intent = service_intent(ws, config)
    not_running: list[str] = []
    unknown: list[str] = []
    unknown_reasons: list[str] = []
    residual: list[str] = []
    lines: list[str] = []
    circuit_notes: list[str] = []
    for name in SERVICE_NAMES:
        it = intent.get(name)
        if it == INTENT_NOT_APPLICABLE:
            # n.a.（builtin 下的 gateway）无对应 caddy 服务可观测，不参与判定
            lines.append(f"{name}: 不适用（staticGateway={config.staticGateway}）")
            continue
        running = _service_observed_running(name, ws, config, errors=unknown_reasons)
        state = _read_service_state_for_intent(name, ws)
        failure = failure_note(state) if state is not None else None
        if it != INTENT_ENABLED:
            # CHK-224#3：反向不一致——已停用但进程仍在（残留/stale 状态文件）
            # 至少 WARN，否则 doctor 会把残留服务报成健康。
            if running:
                residual.append(name)
                lines.append(f"{name}: 已停用但进程仍在运行（残留）")
            elif running is None:
                unknown.append(name)
                lines.append(f"{name}: 已按意图停用，但运行态探测失败（未知）")
                if failure:
                    lines.append(f"{name}: {failure}")
            else:
                lines.append(f"{name}: 已按意图停用")
            continue
        if running is None:
            unknown.append(name)
            lines.append(f"{name}: enabled，运行态探测失败（未知）")
            if failure:
                lines.append(f"{name}: {failure}")
        elif running:
            line = f"{name}: enabled 且运行中"
            if failure:
                line += f"；{failure}"
            lines.append(line)
        else:
            not_running.append(name)
            line = f"{name}: enabled 但未运行"
            if failure:
                # IMP-064.05：FAIL 文案追加 lastStartError.message（若有）
                line += f"；{failure}"
                if state is not None and start_failure_circuit_open(state):
                    line += "（熔断中：update 自动拉起已暂停，需手动 lwa {} on）".format(name)
                    circuit_notes.append(name)
            lines.append(line)

    if not_running:
        fixes = "；".join(f"{_SERVICE_START_CMD[n]}（恢复 {n}）" for n in not_running)
        # issue #43：pidfile 被 CHK-280 共享删除时，gateway on/off 会卡死——
        # 识别该场景并在建议中给出针对性指引（on 已支持自动认领重建 pidfile）
        from local_webpage_access.static_gateway import StaticGateway

        try:
            _gw = StaticGateway(ws, config)
            _pidfile_missing = (
                config.staticGateway == "caddy"
                and _gw._admin_alive()
                and not _gw._workspace_caddy_pid_alive()
                and not _gw.caddy_pid_path().is_file()
            )
        except Exception:  # noqa: BLE001 — 探测失败不影响主判定
            _pidfile_missing = False
        if _pidfile_missing:
            fixes += (
                "；检测到 run/caddy.pid 缺失（CHK-280 共享删除）——"
                "`lwa gateway on` 已支持自动认领（master 命令行含本工作区"
                " Caddyfile 且进程用户匹配时重建 pidfile 并恢复）"
            )
        message = f"自有服务运行态与期望不一致：{', '.join(not_running)} enabled 但未运行"
        # IMP-064.05（规则 6）：FAIL 文案追加 lastStartError.message（若有）
        first_failure = next(
            (
                line
                for line in lines
                for n in not_running
                if line.startswith(f"{n}:") and "上次启动失败" in line
            ),
            None,
        )
        if first_failure:
            message += f"；{first_failure}"
        if circuit_notes:
            message += (
                f"；{', '.join(circuit_notes)} 连续启动失败熔断中"
                "（update 自动拉起已暂停，手动 on 不受限制）"
            )
        return CheckResult(
            "service_runtime_state",
            STATUS_FAIL,
            message,
            detail="\n".join(lines),
            suggestion=fixes + "；服务若常随重启/崩溃丢失，请 `lwa autostart check` 检查监管",
            unknown_reason="；".join(unknown_reasons) if unknown_reasons else None,
        )
    if residual:
        return CheckResult(
            "service_runtime_state",
            STATUS_WARN,
            f"已停用的服务仍有残留进程：{', '.join(residual)}",
            detail="\n".join(lines),
            suggestion="；".join(f"lwa {n} off（清理 {n} 残留进程）" for n in residual),
            unknown_reason="；".join(unknown_reasons) if unknown_reasons else None,
        )
    if unknown:
        reason = "；".join(dict.fromkeys(unknown_reasons))
        message = f"自有服务运行态无法完全核实：{', '.join(unknown)} 探测失败（未知）"
        if reason:
            message += f"：{reason}"
        return CheckResult(
            "service_runtime_state",
            STATUS_UNKNOWN,
            message,
            detail="\n".join(lines),
            unknown_reason=reason or f"{', '.join(unknown)} 运行态探测失败",
            suggestion="确认服务进程/状态文件可读且权限正常后重跑 lwa doctor",
        )
    return CheckResult(
        "service_runtime_state",
        STATUS_OK,
        "自有服务运行态与期望态一致",
        detail="\n".join(lines),
    )


def _read_manager_health_version(ws: Workspace, config: Config) -> str | None:
    """读取运行中 manager ``/api/health`` 的进程绑定版本。"""
    from local_webpage_access.manager_service import _health_check_host, read_state
    from local_webpage_access.ports import format_http_host
    from local_webpage_access.probe import urlopen_direct

    state = read_state(ws)
    if state is None or not state.port:
        return None
    from local_webpage_access.manager_service import _effective_manager_host

    # 实际启动记录 state.host 优先；缺省时按当前模型生效绑定解析（新模型固定回环）。
    bind = str(
        getattr(state, "host", None)
        or _effective_manager_host(config)
        or "127.0.0.1"
    )
    host = format_http_host(_health_check_host(bind))
    url = f"http://{host}:{int(state.port)}/api/health"
    try:
        with urlopen_direct(url, timeout=2.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    return str(version) if version else None


def check_service_version_drift(ws: Workspace, config: Config) -> CheckResult:
    """issue #33：运行中服务绑定版本/提交 vs 当前安装版本。"""
    from local_webpage_access.version_info import (
        bind_process_revision,
        display_version,
        normalize_version_label,
        revisions_equivalent,
    )

    code = display_version()
    code_rev = bind_process_revision()
    code_n = normalize_version_label(code)
    lines: list[str] = []
    drifted: list[str] = []
    unknown: list[str] = []

    def _label(name: str) -> str:
        if name == "gateway":
            return "gateway 监管进程（LWA，非 Caddy 二进制）"
        return name

    def _identity(version: str | None, revision: str | None) -> str:
        if not version:
            return "未知"
        rev = revision or "未知"
        return f"{version}+{rev}"

    def _compare(name: str, bound_ver: str | None, bound_rev: str | None) -> None:
        running_id = _identity(bound_ver, bound_rev)
        code_id = _identity(code, code_rev)
        lines.append(f"{_label(name)}: 运行版本 {running_id} → 当前安装版本 {code_id}")
        if not bound_ver:
            unknown.append(name)
            return
        bound_n = normalize_version_label(bound_ver)
        version_mismatch = bool(bound_n and code_n and bound_n != code_n)
        revision_mismatch = bool(
            bound_rev and code_rev and not revisions_equivalent(bound_rev, code_rev)
        )
        missing_rev = bool(code_rev and not bound_rev)
        if version_mismatch or revision_mismatch:
            drifted.append(name)
        elif missing_rev:
            unknown.append(name)

    manager_running = _service_observed_running("manager", ws, config)
    if manager_running is None:
        unknown.append("manager")
        lines.append(f"{_label('manager')}: 运行状态未知，无法比对版本")
    elif manager_running:
        from local_webpage_access.manager_service import read_state as _rm

        st_mgr = _rm(ws)
        health_ver = _read_manager_health_version(ws, config)
        _compare(
            "manager",
            health_ver or (getattr(st_mgr, "bind_version", None) if st_mgr else None),
            getattr(st_mgr, "bind_revision", None) if st_mgr else None,
        )

    daemon_running = _service_observed_running("daemon", ws, config)
    if daemon_running is None:
        unknown.append("daemon")
        lines.append(f"{_label('daemon')}: 运行状态未知，无法比对版本")
    elif daemon_running:
        from local_webpage_access.daemon import read_state as _rd

        st_daemon = _rd(ws)
        _compare(
            "daemon",
            getattr(st_daemon, "bind_version", None) if st_daemon else None,
            getattr(st_daemon, "bind_revision", None) if st_daemon else None,
        )

    gateway_running = _service_observed_running("gateway", ws, config)
    if gateway_running is None:
        unknown.append("gateway")
        lines.append(f"{_label('gateway')}: 运行状态未知，无法比对版本")
    elif gateway_running:
        from local_webpage_access.gateway_service import read_state as _rg

        st_gateway = _rg(ws)
        _compare(
            "gateway",
            getattr(st_gateway, "bind_version", None) if st_gateway else None,
            getattr(st_gateway, "bind_revision", None) if st_gateway else None,
        )

    suggestion = (
        "执行 `lwa services restart` 协调重启自有服务（复用 updater 编排，保留自启动意图）；"
        "若还需拉取源码并刷新安装，使用 `lwa update`"
    )
    if not lines:
        return CheckResult(
            "service_version_drift",
            STATUS_OK,
            "无运行中的自有服务，跳过版本漂移检查",
        )
    if drifted:
        return CheckResult(
            "service_version_drift",
            STATUS_WARN,
            f"运行中服务版本与当前代码不一致：{', '.join(drifted)}（代码 {code}）",
            detail="\n".join(lines),
            suggestion=suggestion,
        )
    if unknown:
        return CheckResult(
            "service_version_drift",
            STATUS_WARN,
            f"运行中服务版本未知，无法确认是否已加载当前代码：{', '.join(unknown)}（代码 {code}）",
            detail="\n".join(lines),
            suggestion=suggestion,
        )
    return CheckResult(
        "service_version_drift",
        STATUS_OK,
        "运行中服务版本与当前代码一致",
        detail="\n".join(lines),
    )


def _container_restart_policy_mismatch() -> tuple[list[str], str | None]:
    """运行中的 ``lwa-<id>`` 容器 restart 策略与模板期望 ``unless-stopped`` 对照。

    返回 ``(不匹配的容器名列表, 探测错误信息)``。权限不足、超时、缺工具或
    inspect 失败不再折算为空问题列表；调用方必须把错误作为未知/未核实上报。
    """
    try:
        res = _default_runner(
            ["docker", "ps", "--no-trunc", "--format", "{{.Names}}"],
            capture_output=True,
        )
    except Exception as exc:  # noqa: BLE001
        return [], _probe_failure_reason("docker ps", exc=exc)
    if res.returncode != 0:
        return [], _probe_failure_reason("docker ps", result=res)
    names = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip().startswith("lwa-")]
    mismatched: list[str] = []
    errors: list[str] = []
    for name in names:
        try:
            probe = _default_runner(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{.HostConfig.RestartPolicy.Name}}",
                    name,
                ],
                capture_output=True,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {_probe_failure_reason('docker inspect', exc=exc)}")
            continue
        if probe.returncode != 0:
            errors.append(
                f"{name}: {_probe_failure_reason('docker inspect', result=probe)}"
            )
            continue
        policy = (probe.stdout or "").strip()
        if not policy:
            errors.append(f"{name}: docker inspect 未返回 restart 策略（未知）")
            continue
        if policy != "unless-stopped":
            mismatched.append(f"{name}（{policy}）")
    return mismatched, ("；".join(errors) if errors else None)


def check_restart_resilience(ws: Workspace, config: Config) -> CheckResult:
    """IMP-060.02：评估「机器重启后自有服务能否自动恢复」（WARN 级）。

    四类场景：

    1. 存在 enabled 服务但未装任何自启单元 → WARN（本次事故形态）；
    2. 任一 enabled 服务缺自启单元（逐项差集，CHK-224#1）→ WARN；
    3. Linux/WSL 已装单元但未 linger → WARN（复用 ``autostart.linger_enabled``）；
    4. 运行中容器 restart policy ≠ ``unless-stopped`` → WARN 列实例 ID。

    裸进程是合法模式（开发/临时用途），只 WARN 不 FAIL；韧性检查不做网络探测
    （只读本地文件与 systemctl/launchctl/docker 本地查询）。

    CHK-225 高③④：本检查**不接收注入 runner**——doctor 侧注入 runner 约定为
    单参数签名，而 autostart 后端 / linger / docker 探测需要 kwargs
    （``capture_output`` 等）；透传会让 TypeError 被兜底 except 吞掉，产出
    死代码或恒定 WARN。内部探测一律用各模块自带 kwargs runner；测试侧以
    monkeypatch（``asm.linger_enabled`` 等）注入。
    """
    from local_webpage_access import autostart as asm
    from local_webpage_access.service_intent import (
        INTENT_ENABLED,
        SERVICE_NAMES,
        service_intent,
    )

    try:
        plat = asm.detect_platform()
        backend = asm.select_backend()
    except Exception as exc:  # noqa: BLE001 — 平台不支持自启动时韧性判定不适用
        return CheckResult(
            "restart_resilience",
            STATUS_SKIP,
            "当前平台不支持自启动，跳过重启韧性检查",
            detail=f"{_probe_failure_reason('自启动后端检测', exc=exc)}",
        )

    intent = service_intent(ws, config)
    enabled_services = [n for n in SERVICE_NAMES if intent.get(n) == INTENT_ENABLED]
    probe_errors: list[str] = []
    installed_known = True
    try:
        installed = asm.installed_services(ws, backend)
    except Exception as exc:  # noqa: BLE001
        installed = []
        installed_known = False
        probe_errors.append(_probe_failure_reason("自启单元清单读取", exc=exc))

    warns: list[str] = []
    fixes: list[str] = []
    details: list[str] = [
        f"平台：{plat}；enabled 服务：{', '.join(enabled_services) or '（无）'}；"
        f"已装单元：{', '.join(installed) or '（无）'}"
        + ("" if installed_known else "（清单读取失败，未知）"),
    ]

    install_cmd = (
        _RECOMMENDED_INSTALL_CMD_LINUX
        if plat in (asm.PLATFORM_LINUX, asm.PLATFORM_WSL)
        else _RECOMMENDED_INSTALL_CMD_MACOS
    )

    # BUG-533：单元文件存在 ≠ 自启生效。实证单元是否被服务管理器
    # enabled（systemctl --user is-enabled / launchctl 非 disabled）；
    # 文件在但 disabled 时重启后同样不会自动拉起。
    disabled_units: list[str] = []
    for name in installed:
        try:
            state_fn = getattr(backend, "enabled_state", backend.is_enabled)
            enabled_state = state_fn(name, asm._default_runner)
            if enabled_state is False:
                disabled_units.append(name)
            elif enabled_state is None:
                probe_errors.append(f"自启单元 {name} enabled 状态无法读取")
        except Exception as exc:  # noqa: BLE001 — 查询失败保留未知原因，不得伪造通过
            reason = _probe_failure_reason(f"自启单元 {name} enabled 状态查询", exc=exc)
            log.debug("restart_resilience：查询单元 %s enabled 状态失败：%s", name, exc)
            probe_errors.append(reason)
    if disabled_units:
        warns.append(
            f"自启单元已安装但未被服务管理器启用：{'、'.join(disabled_units)}，重启后不会自动拉起"
        )
        fixes.append("lwa autostart enable")

    # CHK-224#1：对 enabled_services 与 installed_services 做**逐项差集**——
    # 只看"一个都没装"或"只缺 gateway"会漏掉部分安装（如 daemon+manager
    # enabled 但只装了 daemon 单元），误报韧性完备。
    missing_units = [n for n in enabled_services if n not in installed]
    if installed_known:
        if enabled_services and not installed:
            # 场景 1（本次事故形态）：enabled 服务全是裸进程，重启后无人拉起
            warns.append(
                f"{'、'.join(enabled_services)} 处于 enabled 但未安装任何自启动单元，"
                "机器重启后不会自动恢复"
            )
            fixes.append(install_cmd)
        elif missing_units:
            # 场景 2（泛化）：任一 enabled 服务缺自启单元（部分安装）
            gateway_note = "，重启后别名入口会失效" if "gateway" in missing_units else ""
            warns.append(
                f"enabled 服务缺自启单元：{'、'.join(missing_units)}"
                f"（已装：{', '.join(installed) or '无'}）"
                f"{gateway_note}，对应服务重启后不会自动恢复"
            )
            fixes.append(install_cmd)

    if installed and plat in (asm.PLATFORM_LINUX, asm.PLATFORM_WSL):
        # 场景 3：user 单元未 linger，登出后即停止（复用 autostart.run_check 判定）
        try:
            linger_ok = asm.linger_enabled()
            if linger_ok is None:
                probe_errors.append("linger 状态无法读取")
            elif not linger_ok:
                warns.append("未 enable-linger，登出后 systemd user 单元会全部停止")
                fixes.append("sudo loginctl enable-linger $USER")
        except Exception as exc:  # noqa: BLE001
            probe_errors.append(_probe_failure_reason("linger 状态探测", exc=exc))

    mismatched, err = _container_restart_policy_mismatch()
    if err:
        probe_errors.append(f"容器 restart 策略探测未完成：{err}")
    if mismatched:
        # 场景 4：模板期望 unless-stopped（compose.py），不符的实例重启后不自愈
        warns.append(
            "运行中容器的 restart 策略与模板期望 unless-stopped 不符：" + "、".join(mismatched)
        )
        fixes.append("lwa rebuild <id> 重新生成 compose（或人工核对 restart 策略）")

    detail_lines = [*details, *[f"⚠️ {w}" for w in warns]]
    if probe_errors:
        unknown_reason = "；".join(dict.fromkeys(probe_errors))
        detail_lines.extend(f"❓ {reason}" for reason in dict.fromkeys(probe_errors))
        if warns:
            return CheckResult(
                "restart_resilience",
                STATUS_WARN,
                "重启韧性有缺口，且部分探测未完成",
                detail="\n".join(detail_lines),
                suggestion="；".join(dict.fromkeys(fixes)),
                unknown_reason=unknown_reason,
            )
        return CheckResult(
            "restart_resilience",
            STATUS_UNKNOWN,
            "无法完全核实重启韧性：" + unknown_reason,
            detail="\n".join(detail_lines),
            unknown_reason=unknown_reason,
            suggestion="确认 Docker 与服务管理器可用/有权限后重跑 lwa doctor",
        )
    if warns:
        return CheckResult(
            "restart_resilience",
            STATUS_WARN,
            "重启韧性有缺口（重启/登出后部分服务不会自动恢复）",
            detail="\n".join(detail_lines),
            suggestion="；".join(dict.fromkeys(fixes)),
        )
    return CheckResult(
        "restart_resilience",
        STATUS_OK,
        "重启韧性完备（自启单元 / linger / 容器 restart 策略均符合期望）",
        detail="\n".join(details),
    )


# ---- S3-02 / DEV-158：副本一致性巡检 ---------------------------------------


def check_dev_server_fallback(ws: Workspace, registry: Registry | None) -> CheckResult:
    """IMP-066（066.f）：容器实例仍以框架开发服务器启动的同源警告（WARN）。

    判定谓词与扫描期 fallback 备注共用 :func:`scanner.dev_server_fallback_warning`
    ——doctor、管理页详情、扫描/导入输出、manifest ``preflightSummary`` 同源展示。
    """
    if registry is None:
        return CheckResult(
            "dev_server_fallback", STATUS_SKIP, "registry 不可用，跳过开发服务器检查"
        )
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.scanner import dev_server_fallback_warning

    try:
        rows = registry.list_instances()
    except Exception:  # noqa: BLE001
        return CheckResult("dev_server_fallback", STATUS_SKIP, "实例列表不可读")

    hits: list[str] = []
    for row in rows:
        if row.get("runtime") != "docker-compose":
            continue
        iid = str(row.get("id") or "")
        try:
            manifest = InstanceManifest.load(ws.app_manifest_path(iid))
        except Exception:  # noqa: BLE001 — manifest 读取失败由 state_consistency 报告
            continue
        start = getattr(manifest.entry, "start", None)
        if dev_server_fallback_warning(start):
            hits.append(f"{iid}（{start}）")
    if not hits:
        return CheckResult(
            "dev_server_fallback", STATUS_OK, "无实例使用框架开发服务器启动"
        )
    preview = "、".join(hits[:5]) + ("…" if len(hits) > 5 else "")
    return CheckResult(
        "dev_server_fallback",
        STATUS_WARN,
        f"{len(hits)} 个容器实例仍用框架开发服务器启动：{preview}",
        suggestion=dev_server_fallback_warning("flask --app app run"),
    )


def check_frontend_artifacts_staleness(ws: Workspace, registry: Registry | None) -> CheckResult:
    """#61（检查部分 / DEV-164）：预构建前端产物时效性分级（只告警，不构建）。

    ``suspected`` 升 WARN（同仓布局源码晚于产物）；``unknown``（跨仓/时间
    失真）以信息性说明汇总在结论里，不升 WARN。base 配错属别名资源检查，
    与本检查相互独立。hostBuild/preSync 已支持；``confirmed`` 所需的构建期
    源码指纹尚未接入本检查。
    """
    if registry is None:
        return CheckResult(
            "frontend_artifacts_staleness", STATUS_SKIP, "registry 不可用，跳过产物时效性检查"
        )
    from local_webpage_access.frontend_staleness import (
        LEVEL_SUSPECTED,
        LEVEL_UNKNOWN,
        check_frontend_artifacts_staleness as _check,
    )

    try:
        rows = registry.list_instances()
    except Exception:  # noqa: BLE001
        return CheckResult("frontend_artifacts_staleness", STATUS_SKIP, "实例列表不可读")

    suspected: list[str] = []
    unknown: list[str] = []
    for row in rows:
        iid = str(row.get("id") or "")
        current = ws.app_current(iid)
        if not current.is_dir():
            continue
        verdict = _check(current)
        if verdict.level == LEVEL_SUSPECTED:
            suspected.append(iid)
        elif verdict.level == LEVEL_UNKNOWN:
            unknown.append(iid)
    if suspected:
        preview = "、".join(suspected[:5]) + ("…" if len(suspected) > 5 else "")
        return CheckResult(
            "frontend_artifacts_staleness",
            STATUS_WARN,
            f"{len(suspected)} 个实例的前端源码疑似晚于预构建 static/ 产物：{preview}"
            + (
                f"；另有 {len(unknown)} 个无法判定（跨仓/时间失真）"
                if unknown
                else ""
            ),
            suggestion="在前端目录重新构建并覆盖 static/ 产物后执行 "
            "lwa rebuild --sync <id>（只告警不自动构建，见 issue #61）",
        )
    if unknown:
        preview = "、".join(unknown[:5]) + ("…" if len(unknown) > 5 else "")
        return CheckResult(
            "frontend_artifacts_staleness",
            STATUS_OK,
            f"预构建产物时效性：{len(unknown)} 个实例无法判定（前端源码不在导入树内"
            f"或 mtime 不可区分）：{preview}——hostBuild/preSync 已支持；"
            "确证所需的构建期源码指纹尚未接入时效性检查",
        )
    return CheckResult(
        "frontend_artifacts_staleness", STATUS_OK, "预构建前端产物时效性无异常"
    )


def check_build_hooks_artifact_conflict(
    ws: Workspace, registry: Registry | None
) -> CheckResult:
    """issue #141：buildHooks 若 ``rm -rf`` 前端产物目录，与模板保护冲突。

    只告警，不删除用户钩子。建议 ``lwa configure <id> --clear-build-hooks``。
    """
    if registry is None:
        return CheckResult(
            "build_hooks_artifact_conflict",
            STATUS_SKIP,
            "registry 不可用，跳过 buildHooks 产物冲突检查",
        )
    from local_webpage_access.dockerfile_templates import destructive_artifact_copy_hooks
    from local_webpage_access.models import InstanceManifest

    try:
        rows = registry.list_instances()
    except Exception:  # noqa: BLE001
        return CheckResult(
            "build_hooks_artifact_conflict", STATUS_SKIP, "实例列表不可读"
        )
    hits: list[str] = []
    for row in rows:
        iid = str(row.get("id") or "")
        path = ws.app_manifest_path(iid)
        if not path.is_file():
            continue
        try:
            manifest = InstanceManifest.load(path)
        except Exception:  # noqa: BLE001
            continue
        if destructive_artifact_copy_hooks(manifest, ws):
            hits.append(iid)
    if not hits:
        return CheckResult(
            "build_hooks_artifact_conflict",
            STATUS_OK,
            "buildHooks 未发现删除前端产物目录的命令",
        )
    preview = "、".join(hits[:5]) + ("…" if len(hits) > 5 else "")
    return CheckResult(
        "build_hooks_artifact_conflict",
        STATUS_WARN,
        f"{len(hits)} 个实例的 buildHooks 会删除模板保护的 static/ 产物目录：{preview}",
        suggestion="lwa configure <id> --clear-build-hooks 后 lwa rebuild <id>；"
        "确认仍要保留该钩子时用 lwa rebuild <id> --force",
    )


def check_state_consistency(
    ws: Workspace,
    config: Config,
    registry: Registry,
    runner: SubprocessRunner = _default_runner,
) -> CheckResult:
    """manifest / registry / 生成物 / 容器挂载 / 别名片段 / 主 Caddyfile 的只读一致性巡检。

    WARN 级：只报告漂移与修复建议，不自动修复（修复动作由 restart / gateway on 等命令执行）。
    """
    from local_webpage_access.consistency import collect_drifts

    try:
        drifts = collect_drifts(ws, config, registry, runner=runner)
    except Exception as exc:  # noqa: BLE001 — 巡检自身失败不应中断整体诊断
        return CheckResult("state_consistency", STATUS_WARN, f"副本一致性巡检异常：{exc}")
    if not drifts:
        return CheckResult(
            "state_consistency",
            STATUS_OK,
            "副本一致（manifest / registry / 生成物 / 挂载 / 别名片段 / 主 Caddyfile 互相吻合）",
        )
    suggestions = list(dict.fromkeys(d.suggestion for d in drifts if d.suggestion))
    return CheckResult(
        "state_consistency",
        STATUS_WARN,
        f"发现 {len(drifts)} 项副本漂移（巡检只读，未自动修复）",
        detail="\n".join(d.to_line() for d in drifts),
        suggestion="；".join(suggestions) or None,
    )


# ---- 聚合入口（WBS-26.01/11）-----------------------------------------------


def run_doctor(
    ws: Workspace,
    config: Config,
    *,
    instance_id: str | None = None,
    access_review: bool = False,
    runner: SubprocessRunner = _default_runner,
    port_in_use: PortChecker = _default_port_in_use,
) -> DoctorReport:
    """运行全部环境检查；若提供 instance_id 则附加实例诊断。

    ``access_review=True``（``lwa doctor --access``）时复用
    :func:`local_webpage_access.access.review_access`，不重写探测逻辑。
    """
    report = DoctorReport()
    allocated_ports = _allocated_ports_for_workspace(ws)
    # IMP-020：打开一个 registry 供 caddy 健康探针探测站点/别名入口可达性；
    # 打开失败不阻断整体诊断（check_caddy_health 内部对 None registry 安全降级）。
    caddy_probe_registry: Registry | None = None
    try:
        caddy_probe_registry = _open_registry_readonly(ws.db_path)
    except Exception:  # noqa: BLE001
        caddy_probe_registry = None
    try:
        from local_webpage_access.ports import resolve_lan_ip
        from local_webpage_access.wsl_network import collect_wsl_network_snapshot

        report.current_lan_ip = resolve_lan_ip(config)
        try:
            snap = collect_wsl_network_snapshot()
            report.wsl_network = snap.to_dict() if snap is not None else None
        except Exception:  # noqa: BLE001
            report.wsl_network = None
        from local_webpage_access.visibility_runtime import uses_visibility_model

        visibility_model_active = uses_visibility_model(config)
        if caddy_probe_registry is not None and not visibility_model_active:
            drifted_pairs, _skipped = _collect_lan_drifted_ids(
                ws, caddy_probe_registry, report.current_lan_ip
            )
            report.drifted_instance_ids = list(dict.fromkeys(iid for iid, _host in drifted_pairs))

        report.checks = [
            check_python_version(),
            check_python_packages(),
            # issue #40：MCP 依赖可发现性（WARN 级，可选通道）
            check_mcp_dependency(),
            check_docker(runner=runner),
            check_docker_compose(runner=runner),
            # issue #14：基础镜像就绪度（纯本地，WARN 级）
            check_base_image_readiness(ws, runner=runner),
            check_caddy(config, runner=runner, workspace_root=ws.root),
            # IMP-065：git 可执行（缺失仅 WARN，不影响 zip/文件夹导入）
            check_git(runner=runner),
            # BUG-860 / BUG-877：宿主 Node 前端工具链（缺失仅 WARN）
            check_node_toolchain(runner=runner),
            check_port_pool(config, port_in_use=port_in_use, allocated_ports=allocated_ports),
            check_registry(ws),
            check_static_gateway(ws),
            check_caddy_log_redaction(ws, config),
            # IMP-060：自有服务运行态（FAIL 级）+ 重启韧性（WARN 级）
            check_service_runtime_state(ws, config),
            check_service_version_drift(ws, config),
            check_restart_resilience(ws, config),
            check_caddy_health(ws, config, runner=runner, registry=caddy_probe_registry),
            # HTTPS 首版交付（W10）：TLS 状态/根证书/明文收敛检查
            check_gateway_tls(ws, config, registry=caddy_probe_registry),
            CheckResult(
                "lan_url_stale",
                STATUS_SKIP,
                "可见范围模型不再使用旧 manifest lanUrl/routeUrl 漂移口径，改由 visibility 检查核验",
            )
            if visibility_model_active
            else (
                check_lan_url_stale(ws, config, caddy_probe_registry)
                if caddy_probe_registry is not None
                else CheckResult(
                    "lan_url_stale", STATUS_SKIP, "registry 不可用，跳过 lanUrl 漂移检测"
                )
            ),
            CheckResult(
                "wsl_lan_exposure",
                STATUS_SKIP,
                "可见范围模型由 visibility WSL 转发检查核验",
            )
            if visibility_model_active
            else (
                check_wsl_lan_exposure(ws, config, caddy_probe_registry)
                if caddy_probe_registry is not None
                else CheckResult(
                    "wsl_lan_exposure", STATUS_SKIP, "registry 不可用，跳过 WSL 入口发现"
                )
            ),
            check_workspace_path_consistency(ws, config, registry=caddy_probe_registry),
            # S3-02 / DEV-158：副本一致性巡检（WARN 级，只读）
            check_state_consistency(ws, config, caddy_probe_registry, runner=runner)
            if caddy_probe_registry is not None
            else CheckResult(
                "state_consistency", STATUS_SKIP, "registry 不可用，跳过副本一致性巡检"
            ),
            # issue #8：源码新鲜度（WARN 级，纯离线；git 源不触网）
            check_source_freshness(ws),
            # IMP-066（066.f）：开发服务器 fallback 同源警告（WARN 级）
            check_dev_server_fallback(ws, caddy_probe_registry),
            # #61（检查部分 / DEV-164）：预构建前端产物时效性（WARN 级，只告警）
            check_frontend_artifacts_staleness(ws, caddy_probe_registry),
            # issue #141：旧产物拷贝 buildHooks 与模板保护冲突（WARN，不删钩子）
            check_build_hooks_artifact_conflict(ws, caddy_probe_registry),
            # issue #15：SQLite DATABASE_URL 指向错位（WARN 级，纯离线）
            check_database_url_alignment(ws),
            check_backend_handoff(ws, config, caddy_probe_registry)
            if caddy_probe_registry is not None
            else CheckResult("backend_handoff", STATUS_SKIP, "registry 不可用，跳过后端交接检测"),
            check_port_contention(ws, config, registry=caddy_probe_registry),
            check_disk_space(ws),
            check_memory(),
            # IMP-062：版本滞后提示（复用 update --check + 24h 缓存；网络失败 SKIP）
            check_version_freshness(ws),
        ]
        # W09-C13：无论当前模型是否为 visibility v1，都输出迁移/整套恢复诊断。
        try:
            from local_webpage_access.visibility_status import migration_journal_diagnostics

            migration_diag = migration_journal_diagnostics(ws)
        except Exception:  # noqa: BLE001
            migration_diag = None
        if isinstance(migration_diag, dict) and migration_diag.get("message"):
            if migration_diag.get("unresolved"):
                migration_status = STATUS_FAIL
            elif migration_diag.get("restored"):
                migration_status = STATUS_WARN
            else:
                migration_status = STATUS_OK
            report.checks.append(
                CheckResult(
                    "visibility_migration",
                    migration_status,
                    str(migration_diag.get("message") or ""),
                    suggestion=str(migration_diag.get("hint") or "") or None,
                )
            )
        # W08-B03：新模型工作区使用与 CLI/管理页/Agent 完全一致的状态核验结论。
        if visibility_model_active:
            from local_webpage_access.visibility_status import visibility_doctor_checks

            try:
                visibility = visibility_doctor_checks(
                    ws, config=config, registry=caddy_probe_registry
                )
            except Exception as exc:  # noqa: BLE001
                report.checks.append(
                    CheckResult(
                        "visibility",
                        STATUS_FAIL,
                        f"可见范围诊断失败：{exc}",
                    )
                )
            else:
                report.visibility = visibility
                status_map = {
                    "ok": STATUS_OK,
                    "info": STATUS_OK,
                    "warn": STATUS_WARN,
                    "fail": STATUS_FAIL,
                    "unknown": "unknown",
                }
                for item in visibility.get("checks") or []:
                    mapped = status_map.get(str(item.get("status")), "unknown")
                    report.checks.append(
                        CheckResult(
                            str(item.get("name") or "visibility"),
                            mapped,
                            str(item.get("detail") or ""),
                            suggestion=item.get("hint"),
                            advisory=bool(item.get("advisory")),
                        )
                    )
        if access_review and caddy_probe_registry is not None:
            from local_webpage_access.access_workflow import review_access

            try:
                report.access_review = review_access(ws, config, caddy_probe_registry)
            except Exception as exc:  # noqa: BLE001
                report.checks.append(
                    CheckResult(
                        "access_review",
                        STATUS_FAIL,
                        f"访问复核失败：{exc}",
                        suggestion="手动运行 `lwa access review`",
                    )
                )
    finally:
        if caddy_probe_registry is not None:
            with contextlib.suppress(Exception):
                caddy_probe_registry.close()
    if instance_id:
        report.instance_id = instance_id
        if not ws.db_path.is_file():
            # 评审-组5：reg.open() 缺库时会创建空 DB，违背诊断只读承诺。
            # 不提前 return，确保后续统一脱敏仍覆盖缺库错误中的宿主机路径。
            report.instance_checks = [
                CheckResult(
                    f"instance:{instance_id}",
                    STATUS_FAIL,
                    f"registry 不存在：{ws.db_path}（实例诊断不创建数据库）",
                )
            ]
        else:
            try:
                reg = _open_registry_readonly(ws.db_path)
                try:
                    report.instance_checks = diagnose_instance(ws, reg, instance_id)
                finally:
                    reg.close()
            except Exception as exc:
                report.instance_checks = [
                    CheckResult(
                        f"instance:{instance_id}",
                        STATUS_FAIL,
                        f"实例诊断失败：{exc}",
                    )
                ]
    # 统一脱敏所有输出项（含 visibility/异常/实例诊断），避免导出泄漏路径或凭据。
    report.checks = _redact_checks(report.checks, ws)
    report.instance_checks = _redact_checks(report.instance_checks, ws)
    if isinstance(report.visibility, dict):
        from local_webpage_access.redaction import redact_payload

        report.visibility = redact_payload(report.visibility, str(ws.root))
    return report


# ---- issue #40 问题 1：MCP 依赖可发现性 -------------------------------------------

def check_mcp_dependency() -> CheckResult:
    """``[mcp]`` extra（MCP SDK）安装状态——缺依赖是 agent 接入的高频首障。

    ``lwa mcp`` 缺 SDK 时退出码 1 + stderr 双通道诊断（含 ``lwaMcpFatal``
    JSON 行），但 MCP 客户端默认不展示 stderr——doctor 在例行巡检中把
    该缺口显式报出（WARN 级：MCP 是可选通道，不影响部署功能）。
    """
    import importlib.util

    if importlib.util.find_spec("mcp") is not None:
        return CheckResult(
            "mcp_dependency", STATUS_OK, "[mcp] extra 已安装（lwa mcp stdio 可用）"
        )
    return CheckResult(
        "mcp_dependency",
        STATUS_WARN,
        "未安装 [mcp] extra——`lwa mcp`（stdio MCP 适配器）无法启动，"
        "MCP 客户端只会看到「服务器无响应」",
        suggestion="pip install 'local-webpage-access[mcp]'（缺依赖时 `lwa mcp` "
        "会在 stderr 写 lwaMcpFatal JSON 诊断行，可 grep 定位）",
    )


# ---- HTTPS 首版交付（W10）：TLS 状态检查 ----------------------------------------

def check_gateway_tls(
    ws: Workspace, config: Config, *, registry: Registry | None = None
) -> CheckResult:
    """gatewayTls=internal 部署的 TLS 健康检查。

    * 根证书存在 + 指纹可计算（客户端安装比对依据）；
    * https 入口证书验证（复用 W04b 判定，错误证书=FAIL 不降级）；
    * 明文收敛观察（gatewayPlainPort 未设 → OK；保留 → WARN 非安全边界）；
    * manager 绑定收敛（TLS 模式应回环；外露 → FAIL）。
    TLS 关闭时 SKIP（现状兼容）。
    """
    from local_webpage_access.config import tls_enabled

    if not tls_enabled(config):
        return CheckResult(
            "gateway_tls", STATUS_SKIP, "gatewayTls=off（明文 HTTP 现状）；"
            "开启 HTTPS 见 docs/https.md"
        )
    from local_webpage_access.static_gateway import (
        caddy_root_cert_fingerprint,
        caddy_root_cert_path,
    )

    notes: list[str] = []
    # 显式严重度排序：ok < warn < fail（字符串 max 是字典序陷阱）
    rank = {STATUS_OK: 0, STATUS_WARN: 1, STATUS_FAIL: 2, STATUS_SKIP: 0}

    def _worse(current: str, candidate: str) -> str:
        return candidate if rank[candidate] > rank[current] else current

    worst = STATUS_OK
    cert = caddy_root_cert_path(ws)
    fingerprint = caddy_root_cert_fingerprint(ws)
    if fingerprint is None:
        notes.append(
            f"根证书缺失（{cert}）——网关以 TLS 启动并签发后生成，"
            "或 run/caddy-data 权限异常"
        )
        worst = _worse(worst, STATUS_FAIL)
    else:
        notes.append(f"根证书就绪，SHA-256 指纹 {fingerprint[:23]}…（lwa ca export 导出）")

    from local_webpage_access.gateway_service import verify_tls_entries_report

    # 小参数限流：doctor 交互场景不做 5×5s 长重试（启动路径才用全量默认）
    tls_report = verify_tls_entries_report(
        ws, config, attempts=2, timeout=2.0, retry_delay=0.5
    )
    for warning in tls_report.get("warnings") or []:
        notes.append(f"网关 TLS 非阻断告警：{warning}")
        worst = _worse(worst, STATUS_WARN)
    local_mgmt = tls_report.get("localManagement") or {}
    local_mgmt_errors = [str(item) for item in (local_mgmt.get("errors") or [])]
    if local_mgmt.get("status") == "ok" and not local_mgmt_errors:
        notes.append("本地管理后端健康（独立于网关 TLS 门禁）")
    elif local_mgmt_errors:
        for error in local_mgmt_errors:
            note = f"本地管理后端独立检查失败：{error}"
            if note not in notes:
                notes.append(note)
        worst = _worse(worst, STATUS_FAIL)
    if tls_report.get("legacy"):
        notes.append(
            f"https 入口验证通过（别名 :{config.gatewayTlsPort}，管理面 :{config.managerTlsPort}）"
        )
    else:
        for category, label in (
            ("management", "管理面 HTTPS 入口"),
            ("application", "应用 HTTPS 入口"),
        ):
            section = tls_report.get(category) or {}
            section_status = section.get("status")
            if section_status == "ok":
                urls = ", ".join(
                    str(item.get("url"))
                    for item in section.get("targets") or []
                    if item.get("ok") is True and item.get("url")
                )
                notes.append(f"{label}验证通过（{urls}）")
            elif section_status == "warning":
                ok_urls = ", ".join(
                    str(item.get("url"))
                    for item in section.get("targets") or []
                    if item.get("ok") is True and item.get("url")
                )
                suffix = f"（已通过：{ok_urls}）" if ok_urls else ""
                notes.append(f"{label}部分入口未完成核实（非阻断告警，不记为验证通过）{suffix}")
                worst = _worse(worst, STATUS_WARN)
            elif section_status == "skipped":
                detail = str(section.get("detail") or "").strip()
                notes.append(f"{label}检查跳过：{detail or '未生成对应 HTTPS 入口'}")
            else:
                for error in section.get("errors") or []:
                    if category == "management" and str(error) in local_mgmt_errors:
                        continue
                    note = str(error)
                    if note not in notes:
                        notes.append(note)
                worst = _worse(worst, STATUS_FAIL)

    from local_webpage_access.visibility_runtime import uses_visibility_model

    if uses_visibility_model(config):
        # 新模型：不能仅凭 gatewayPlainPort/staticGatewayPort 判断是否在分享，
        # 必须联合授权、路由清单、监听与探针证据。
        share_snapshot: dict[str, Any] | None = None
        share_error: str | None = None
        owned_registry = False
        reg = registry
        if reg is None:
            try:
                reg = _open_registry_readonly(ws.db_path)
                owned_registry = True
            except Exception as exc:  # noqa: BLE001
                share_error = f"registry 不可用：{exc}"
        try:
            if reg is not None:
                from local_webpage_access.visibility_routes import load_route_manifest
                from local_webpage_access.visibility_status import (
                    build_visibility_probes,
                    collect_visibility_snapshot,
                    evaluate_http_share_doctor,
                )

                # 与状态快照/管理页使用同一组核验探针；否则已停服实例的
                # 后端端口状态只能得到 unknown，无法归类为 inactive，doctor 会误报入口缺失。
                probes = build_visibility_probes(
                    ws, config, reg, include_platform=False
                )
                share_snapshot = collect_visibility_snapshot(
                    ws,
                    config=config,
                    registry=reg,
                    runtime_loader=probes.get("runtime_loader"),
                    listener_checker=probes.get("listener_checker"),
                    host_ports=probes.get("host_ports"),
                    host_port_checker=probes.get("host_port_checker"),
                    gateway_running=probes.get("gateway_running"),
                    auto_detect_gateway=False,
                )
                try:
                    plan_for_share = load_route_manifest(ws)
                except Exception:  # noqa: BLE001
                    plan_for_share = None
                share_result = evaluate_http_share_doctor(
                    share_snapshot, plan_for_share
                )
            else:
                share_result = None
        except Exception as exc:  # noqa: BLE001
            share_result = None
            share_error = f"无法核实私网 HTTP 分享状态：{exc}"
        finally:
            if owned_registry and reg is not None:
                with contextlib.suppress(Exception):
                    reg.close()
        if share_result is None:
            notes.append(share_error or "无法核实私网 HTTP 分享状态")
            worst = _worse(worst, STATUS_WARN)
        else:
            share_status = str(share_result.get("status") or "warn")
            if share_status == "fail":
                notes.append("私网 HTTP 分享诊断失败：" + str(share_result.get("detail")))
                worst = _worse(worst, STATUS_FAIL)
            elif share_status == "warn":
                notes.append("私网 HTTP 分享待核实：" + str(share_result.get("detail")))
                worst = _worse(worst, STATUS_WARN)
            else:
                notes.append("私网 HTTP 分享：" + str(share_result.get("detail")))
        if config.gatewayPlainPort is not None:
            notes.append(
                f"兼容配置 gatewayPlainPort=:{config.gatewayPlainPort}（是否分享以授权与核实结果为准）"
            )
    elif config.gatewayPlainPort is None:
        notes.append("明文入口已关闭（gatewayPlainPort 未设置）")
    else:
        notes.append(f"明文入口保留在 :{config.gatewayPlainPort}（非安全边界）")
        worst = _worse(worst, STATUS_WARN)

    bind = getattr(config, "managerHost", "0.0.0.0")
    if bind in ("127.0.0.1", "localhost", "::1"):
        notes.append(f"manager 绑定已收敛回环（{bind}）")
    else:
        # W05 在 run_manager 强制收敛，但配置值仍外露时提示对齐（重启后生效值即回环）
        notes.append(
            f"managerHost={bind} 将在 manager 重启时被强制收敛为 127.0.0.1（W05）"
        )
        worst = _worse(worst, STATUS_WARN)

    instance_bind = getattr(config, "instanceBindHost", "0.0.0.0")
    if instance_bind in ("0.0.0.0", "::"):
        notes.append("instanceBindHost=0.0.0.0：实例直连口对 LAN 开放（旁路面，建议收敛 127.0.0.1）")
        worst = _worse(worst, STATUS_WARN)
    else:
        notes.append(f"实例直连已收敛绑定 {instance_bind}")

    return CheckResult(
        "gateway_tls",
        worst,
        "; ".join(notes),
        suggestion="两台设备验收清单见 docs/https.md" if worst != STATUS_OK else None,
    )


# ---- IMP-062：版本滞后可发现性 ------------------------------------------------

# 24h 缓存：确定性结论（upToDate / updateAvailable / blocked，均出自真实
# fetch）命中则不重复触网。unavailable 是瞬态网络失败，只短缓存（issue #41：
# 一次 60s 超时被 24h TTL 固化成整天 SKIP，网络恢复后 doctor 反而最不可用）；
# 离线环境至多每 30 分钟重等一次 fetch 超时。
_VERSION_CHECK_CACHE_TTL = 24 * 3600
_VERSION_CHECK_UNAVAILABLE_TTL = 30 * 60
_VERSION_CHECK_CACHE = "version-check.json"


def _version_check_cache_path(ws: Workspace) -> Path:
    return ws.run / _VERSION_CHECK_CACHE


def invalidate_version_check_cache(ws: Workspace) -> bool:
    """删除 ``run/version-check.json`` 缓存（``lwa update`` 完成后调用，避免 doctor 短期命中旧缓存）。"""
    path = _version_check_cache_path(ws)
    try:
        if path.is_file():
            path.unlink()
            return True
    except OSError:
        pass
    return False


def _current_repo_head(repo: Path | None) -> str | None:
    if repo is None:
        return None
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            cwd=repo,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    head = (res.stdout or "").strip()
    return head or None


def _parse_iso_to_ts(value: str | None) -> float | None:
    if not value:
        return None
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is None:
        from datetime import timezone

        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def check_version_freshness(ws: Workspace) -> CheckResult:
    """IMP-062：版本滞后提示——复用 ``lwa update --check`` 的探测与报告契约。

    * 复用 :func:`update_source.run_source_check`（同 repo 锁、同 fetch 语义），
      **不**重复实现 git ls-remote / GitHub API 探测；
    * 分级缓存（``run/version-check.json``，issue #41）：确定性结论
      （upToDate / updateAvailable / blocked）24h；``unavailable`` 是瞬态
      网络失败，仅缓存 30 分钟后自动重试，SKIP 文案附删缓存自助路径；
    * 状态映射：``updateAvailable`` → WARN（提示 ``lwa update``）；``upToDate``
      → OK；``unavailable``（网络/代理失败）→ **SKIP**（家庭服务器可能长期
      内网，网络问题不升为 doctor FAIL）；``blocked``（detached/dirty/ahead
      等本地仓库问题）→ SKIP，但**同时报告版本关系与快进前提**（dirty 是
      常态，已算出的 behind/ahead 不被状态语义吞掉）；
    * 非 git 克隆安装（locate_repo 无果）→ SKIP。
    """
    import os as os_mod
    import time as time_mod

    from local_webpage_access.updater import locate_repo

    def _skip(reason: str, *, suggestion: str | None = None) -> CheckResult:
        return CheckResult("version_freshness", STATUS_SKIP, reason, suggestion=suggestion)

    # BUG-121 同款门禁：pytest 下 locate_repo 会命中真实 editable 仓库，
    # run_source_check 的 fetch 会触网并写生产 .git——测试一律 SKIP
    # （专项测试自行 monkeypatch 注入替身，或设 LWA_ALLOW_VERSION_CHECK=1 放行）。
    if os_mod.environ.get("PYTEST_CURRENT_TEST") and os_mod.environ.get(
        "LWA_ALLOW_VERSION_CHECK"
    ) != "1":
        return _skip("测试环境跳过远端版本检查")

    cache_path = _version_check_cache_path(ws)
    cached: dict | None = None
    try:
        if cache_path.is_file():
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cached = raw
    except (OSError, json.JSONDecodeError):
        cached = None

    ts = _parse_iso_to_ts(cached.get("checkedAt")) if cached else None
    if cached is not None and ts is not None:
        cached_head = str(cached.get("currentHead") or "").strip()
        head_changed = False
        if cached_head:
            repo_for_head = locate_repo()
            live_head = _current_repo_head(repo_for_head)
            if live_head and live_head != cached_head:
                head_changed = True
        status = str(cached.get("status") or "")
        ttl = (
            _VERSION_CHECK_UNAVAILABLE_TTL
            if status == "unavailable"
            else _VERSION_CHECK_CACHE_TTL
        )
        if not head_changed and (time_mod.time() - ts) < ttl:
            detail = f"（缓存命中，checkedAt={cached.get('checkedAt')}）"
            if status == "updateAvailable":
                behind = int(cached.get("behindBy") or 0)
                target_ver = (cached.get("target") or {}).get("version")
                msg = f"有新版本可更新：落后 {behind} 个提交"
                if target_ver:
                    msg += f"（远端 {target_ver}）"
                return CheckResult(
                    "version_freshness",
                    STATUS_WARN,
                    msg + detail,
                    suggestion="执行 `lwa update` 一键升级（fetch → 快进 → Runtime 刷新）",
                )
            if status == "upToDate":
                return CheckResult("version_freshness", STATUS_OK, f"已是最新版本{detail}")
            if status == "unavailable":
                return _skip(
                    f"远端版本探测不可达{detail}（网络/代理问题不构成 doctor FAIL；"
                    "多为瞬态失败，缓存仅 30 分钟后自动重试）",
                    suggestion=f"删除 {cache_path} 可立即重试",
                )
            if status == "blocked":
                return _skip(
                    _blocked_freshness_message(
                        relation=str(cached.get("relation") or ""),
                        ahead_by=int(cached.get("aheadBy") or 0),
                        behind_by=int(cached.get("behindBy") or 0),
                        target=cached.get("target"),
                        reason=(
                            (cached.get("error") or {}).get("message")
                            or cached.get("blockerMessage")
                        ),
                    )
                    + detail
                )

    repo = locate_repo()
    if repo is None:
        return _skip("未识别到 lwa 源码根（非 git 克隆安装），跳过版本检查")

    import local_webpage_access.update_source as us

    try:
        repo_fd = us.acquire_repo_lock(repo)
    except us.UpdateLockBusy:
        return _skip("更新锁被占用（已有 update/check 在执行），跳过本次版本检查")
    except us.SourceUpdateError as exc:
        return _skip(f"版本探测失败：{exc.message}")
    except OSError as exc:
        return _skip(f"版本检查锁不可用：{exc}")
    try:
        report = us.run_source_check(repo)
    except us.SourceUpdateError as exc:
        return _skip(f"版本探测失败：{exc.message}")
    finally:
        import os as os_mod

        with contextlib.suppress(OSError):
            os_mod.close(repo_fd)

    data = report.to_dict()
    # 写缓存（含 unavailable——但 issue #41 后其 TTL 仅 30 分钟，瞬态失败不再
    # 固化 24h；离线环境至多每 30 分钟重等一次 fetch 超时）
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        slim = {
            "status": data["status"],
            "checkedAt": data["checkedAt"],
            "currentHead": (data.get("current") or {}).get("oid") or _current_repo_head(repo),
            "relation": data.get("relation") or "",
            "aheadBy": data.get("aheadBy") or 0,
            "behindBy": data.get("behindBy") or 0,
            "target": data.get("target"),
            "error": data.get("error"),
        }
        if data.get("blockers"):
            slim["blockerMessage"] = str((data["blockers"][0] or {}).get("message") or "")
        cache_path.write_text(
            json.dumps(slim, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        pass  # 缓存写失败不影响本次结论

    if report.status == "updateAvailable":
        target_ver = (data.get("target") or {}).get("version")
        msg = f"有新版本可更新：落后 {report.behind_by} 个提交"
        if target_ver:
            msg += f"（远端 {target_ver}）"
        return CheckResult(
            "version_freshness",
            STATUS_WARN,
            msg,
            suggestion="执行 `lwa update` 一键升级（fetch → 快进 → Runtime 刷新）",
        )
    if report.status == "upToDate":
        return CheckResult("version_freshness", STATUS_OK, "已是最新版本")
    if report.status == "unavailable":
        return _skip(
            "远端版本探测不可达（网络/代理问题不构成 doctor FAIL；多为瞬态失败，"
            "缓存仅 30 分钟后自动重试）",
            suggestion=f"删除 {cache_path} 可立即重试",
        )
    blockers = getattr(report, "blockers", None) or []
    blocker_reason = None
    if blockers:
        blocker_reason = str((blockers[0] or {}).get("message") or "")
    return _skip(
        _blocked_freshness_message(
            relation=str(getattr(report, "relation", "") or ""),
            ahead_by=int(getattr(report, "ahead_by", 0) or 0),
            behind_by=int(report.behind_by or 0),
            target=data.get("target"),
            reason=((data.get("error") or {}).get("message") or blocker_reason),
        )
    )


def _blocked_freshness_message(
    *,
    relation: str,
    ahead_by: int,
    behind_by: int,
    target: dict | None,
    reason: str | None,
) -> str:
    """issue #41：blocked 只说明「不宜快进」，已算出的版本关系仍须如实报告。

    dirty/detached 是常态而非例外（ledger 日常未提交），把版本关系一并吞掉
    会让这条检查在正常工作流下长期不可用。探测未完成（resolve 失败、无
    target 数据）时没有可报告的关系，退回单句阻断说明。
    """
    why = reason or "本地仓库状态不允许快进"
    target = target or {}
    target_version = target.get("version")
    if relation == "ahead":
        rel = f"本地领先远端 {ahead_by} 个提交"
    elif relation == "diverged":
        rel = f"与远端分叉（ahead {ahead_by} / behind {behind_by}）"
    elif behind_by > 0:
        note = f"（远端 {target_version}）" if target_version else ""
        rel = f"落后远端 {behind_by} 个提交{note}"
    elif relation == "equal" or target.get("head"):
        rel = "版本已是最新（behind 0）"
    else:
        return f"版本判定被阻断：{why}"
    return (
        f"版本关系：{rel}；当前不宜快进——{why}"
        "（处理上述 blocker 后 `lwa update` 才会快进）"
    )


def _allocated_ports_for_workspace(ws: Workspace) -> set[int]:
    if not ws.db_path.is_file():
        return set()
    try:
        reg = _open_registry_readonly(ws.db_path)
        try:
            return set(reg.allocated_ports())
        finally:
            reg.close()
    except Exception:
        return set()


def format_report(report: DoctorReport) -> str:
    """把报告渲染成人类可读文本（供 CLI 输出）。"""
    from local_webpage_access.redaction import redact_text

    lines: list[str] = []
    lines.append("── 环境检查 ──")
    for c in report.checks:
        lines.append(f"  [{c.status.upper():4}] {c.name}: {redact_text(c.message)}")
        if c.detail:
            lines.append(f"           详情：{redact_text(c.detail)}")
        if c.suggestion:
            lines.append(f"           建议：{redact_text(c.suggestion)}")
    if report.instance_id:
        lines.append("")
        lines.append(f"── 实例诊断：{report.instance_id} ──")
        for c in report.instance_checks:
            lines.append(f"  [{c.status.upper():4}] {redact_text(c.message)}")
            if c.detail:
                lines.append(f"           详情：{redact_text(c.detail)}")
            if c.suggestion:
                lines.append(f"           建议：{redact_text(c.suggestion)}")
    lines.append("")
    summary_data = report.summary_dict()
    counts = summary_data["counts"]
    summary = (
        f"总体：{report.overall.upper()}（{counts['ok']} 已核实通过，"
        f"{counts['warn']} 警告，{counts['fail']} 失败，"
        f"{counts['unknown']} 未知，{counts['skip']} 不适用/跳过）"
    )
    lines.append(summary)
    unknown_reasons = summary_data["unknownReasons"]
    if unknown_reasons:
        lines.append("未知/未核实原因：")
        for item in unknown_reasons:
            lines.append(f"  - {item['name']}: {redact_text(item['reason'])}")
    return "\n".join(lines)


__all__ = [
    "STATUS_OK",
    "STATUS_WARN",
    "STATUS_FAIL",
    "STATUS_SKIP",
    "STATUS_UNKNOWN",
    "CheckResult",
    "DoctorReport",
    "SubprocessRunner",
    "PortChecker",
    "check_python_version",
    "check_python_packages",
    "check_docker",
    "check_docker_compose",
    "check_caddy",
    "check_git",
    "check_port_pool",
    "check_registry",
    "check_static_gateway",
    "check_service_runtime_state",
    "check_service_version_drift",
    "check_restart_resilience",
    "check_caddy_health",
    "check_caddy_log_redaction",
    "check_workspace_path_consistency",
    "check_lan_url_stale",
    "check_wsl_lan_exposure",
    "check_source_freshness",
    "check_database_url_alignment",
    "check_backend_handoff",
    "check_base_image_readiness",
    "check_port_contention",
    "check_disk_space",
    "check_memory",
    "diagnose_instance",
    "run_doctor",
    "format_report",
]
