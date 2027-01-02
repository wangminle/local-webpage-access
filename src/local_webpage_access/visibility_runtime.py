"""新可见范围模型的监听/后端运行时约束（WBS W03.01–W03.07）。

只在新模型（``local-web.yml`` 明确存在 ``visibility`` 段）生效；旧工作区保持
既有行为，避免中间版本切换正式安装默认。收敛原则：

* 管理服务从第一个 socket 起只监听回环（省略或显式同值 127.0.0.1）；
* 静态实例后端（builtin/Caddy 站点/Compose 发布）只绑定回环；
* ``builtin`` 仅作本机回环静态预览，不提供别名/内部 HTTPS/远程入口；
* 补装 Caddy 不自动放宽权限；实际后端与限制原因分开报告。
"""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from local_webpage_access.visibility_policy import VisibilityBlockedError, VisibilityPolicyError

LOOPBACK_BIND = "127.0.0.1"
BUILTIN_RESTRICTION_REASON = (
    "builtin 仅提供本机回环静态预览，不支持路径别名、内部 HTTPS、LAN、Tailscale 或公网通路"
)


_MIGRATION_START_WINDOWS: ContextVar[frozenset[str]] = ContextVar(
    "lwa_migration_start_windows", default=frozenset()
)
MIGRATION_START_WINDOW_FILE = "visibility-migration-start.json"
_MIGRATION_START_WINDOW_TTL = 1800.0


def uses_visibility_model(config: Any) -> bool:
    return getattr(config, "visibility", None) is not None


def _workspace_root_key(workspace: Any) -> str:
    root = getattr(workspace, "root", workspace)
    try:
        return str(Path(root).resolve())
    except OSError:
        return str(root)


def _migration_window_path(workspace: Any) -> Path:
    root = getattr(workspace, "root", workspace)
    return Path(root) / "run" / MIGRATION_START_WINDOW_FILE


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import os

        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False


def _darwin_proc_start_identity(pid: int) -> str | None:
    """macOS libproc 高精度启动时间（秒 + 微秒），不依赖 ps 的 locale/秒级精度。"""
    try:
        import ctypes

        class _ProcBsdInfo(ctypes.Structure):
            _fields_ = [
                ("pbi_flags", ctypes.c_uint32),
                ("pbi_status", ctypes.c_uint32),
                ("pbi_xstatus", ctypes.c_uint32),
                ("pbi_pid", ctypes.c_uint32),
                ("pbi_ppid", ctypes.c_uint32),
                ("pbi_uid", ctypes.c_uint32),
                ("pbi_gid", ctypes.c_uint32),
                ("pbi_ruid", ctypes.c_uint32),
                ("pbi_rgid", ctypes.c_uint32),
                ("pbi_svuid", ctypes.c_uint32),
                ("pbi_svgid", ctypes.c_uint32),
                ("rfu_1", ctypes.c_uint32),
                ("pbi_comm", ctypes.c_char * 16),
                ("pbi_name", ctypes.c_char * 32),
                ("pbi_nfiles", ctypes.c_uint32),
                ("pbi_pgid", ctypes.c_uint32),
                ("pbi_pjobc", ctypes.c_uint32),
                ("e_tdev", ctypes.c_uint32),
                ("e_tpgid", ctypes.c_uint32),
                ("pbi_nice", ctypes.c_int32),
                ("pbi_start_tvsec", ctypes.c_uint64),
                ("pbi_start_tvusec", ctypes.c_uint64),
            ]

        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        libproc.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        libproc.proc_pidinfo.restype = ctypes.c_int
        info = _ProcBsdInfo()
        size = ctypes.sizeof(info)
        read = libproc.proc_pidinfo(int(pid), 3, 0, ctypes.byref(info), size)
        if read != size or int(info.pbi_pid) != int(pid):
            return None
        return f"darwin-proc:{int(info.pbi_start_tvsec)}:{int(info.pbi_start_tvusec)}"
    except Exception:  # noqa: BLE001
        return None


def _windows_proc_start_identity(pid: int) -> str | None:
    """Windows GetProcessTimes 创建时间（100ns 精度）。"""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_time = wintypes.FILETIME()
            kernel_time = wintypes.FILETIME()
            user_time = wintypes.FILETIME()
            ok = kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            )
            if not ok:
                return None
            value = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
            return f"win32-proc:{value}"
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None


def _process_start_identity(pid: int) -> str | None:
    """进程启动标识（M17）：PID 复用后启动时间/启动标识不同。

    Linux 使用 ``/proc/<pid>/stat`` starttime + boot_id（boot_id 读取失败时
    fail-closed 返回 None）；macOS 使用 libproc 微秒启动时间；Windows 使用
    GetProcessTimes 创建时间。其它平台回退 ``ps`` 时固定 locale/TZ。
    """
    import os
    import subprocess
    import sys

    if not _pid_is_alive(pid):
        return None
    if sys.platform == "darwin":
        identity = _darwin_proc_start_identity(pid)
        if identity:
            return identity
    if sys.platform == "win32":
        identity = _windows_proc_start_identity(pid)
        if identity:
            return identity
    if sys.platform.startswith("linux") or Path("/proc").is_dir():
        try:
            stat = Path(f"/proc/{int(pid)}/stat").read_text(
                encoding="utf-8", errors="replace"
            )
            suffix = stat.rsplit(")", 1)[1].strip().split()
            # /proc/<pid>/stat：')' 后第 0 项是 field 3 (state)，field 22 是 starttime。
            starttime = suffix[19]
        except (OSError, IndexError, ValueError):
            starttime = None
        if starttime is not None:
            try:
                boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(
                    encoding="utf-8"
                ).strip()
            except OSError:
                # Linux 无法取得 boot_id 时不得降级成可跨重启复用的 starttime。
                return None
            if not boot_id:
                return None
            return f"linux-proc:{boot_id}:{starttime}"
    env = dict(os.environ)
    env.update({"LC_ALL": "C", "LANG": "C", "TZ": "UTC"})
    try:
        result = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = " ".join((result.stdout or "").split())
    if result.returncode != 0 or not value:
        return None
    return f"ps-lstart:{value}"

@contextmanager
def migration_start_window(workspace: Any):
    """W09-B10 / C02：允许迁移流程及它启动的子进程受控启动新版并核验。

    同进程使用 ContextVar；跨进程不再向子进程继承长期环境变量，而是在工作区
    ``run/`` 下写入短期窗口文件（含所属进程 PID、迁移 ID 和过期时间），退出
    上下文立即删除。子进程只在文件存在、PID 存活且未过期时放行，因此长期存活
    的 manager/daemon 不会永久绕过后续启动守卫。
    """
    import json
    import os
    import time
    import uuid

    key = _workspace_root_key(workspace)
    current = _MIGRATION_START_WINDOWS.get()
    token = _MIGRATION_START_WINDOWS.set(current | {key})
    window_path = _migration_window_path(workspace)
    migration_id = uuid.uuid4().hex
    window_written = False
    try:
        window_path.parent.mkdir(parents=True, exist_ok=True)
        if window_path.is_symlink():
            raise VisibilityBlockedError(
                "迁移启动窗口路径是符号链接，拒绝创建临时窗口"
            )
        owner_start_identity = _process_start_identity(os.getpid())
        if not owner_start_identity:
            raise VisibilityPolicyError(
                "无法核实当前进程启动身份，拒绝创建临时迁移启动窗口"
            )
        payload = {
            "version": 1,
            "workspaceRoot": key,
            "migrationId": migration_id,
            "ownerPid": os.getpid(),
            "ownerStartIdentity": owner_start_identity,
            "createdAt": time.time(),
            "expiresAt": time.time() + _MIGRATION_START_WINDOW_TTL,
        }
        tmp = window_path.with_name(f"{window_path.name}.tmp-{migration_id[:8]}")
        if tmp.is_symlink():
            raise VisibilityBlockedError("迁移启动窗口临时路径是符号链接，拒绝写入")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        tmp.replace(window_path)
        window_written = True
        yield
    finally:
        _MIGRATION_START_WINDOWS.reset(token)
        if window_written:
            try:
                if window_path.is_symlink():
                    raise OSError("window path replaced by symlink")
                existing = json.loads(window_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and existing.get("migrationId") == migration_id:
                    window_path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass


def migration_start_allowed(workspace: Any) -> bool:
    import json
    import time

    key = _workspace_root_key(workspace)
    if key in _MIGRATION_START_WINDOWS.get():
        return True
    window_path = _migration_window_path(workspace)
    if window_path.is_symlink() or not window_path.is_file():
        return False
    try:
        payload = json.loads(window_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if str(payload.get("workspaceRoot") or "") != key:
        return False
    try:
        expires_at = float(payload.get("expiresAt"))
        owner_pid = int(payload.get("ownerPid"))
    except (TypeError, ValueError):
        return False
    if time.time() > expires_at:
        return False
    if not _pid_is_alive(owner_pid):
        return False
    stored_identity = payload.get("ownerStartIdentity")
    if not isinstance(stored_identity, str) or not stored_identity.strip():
        return False
    actual_identity = _process_start_identity(owner_pid)
    if not actual_identity or actual_identity != stored_identity:
        return False
    return True


def assert_workspace_startable(workspace: Any, config: Any) -> str:
    """前台/后台启动前核对工作区模型；恢复/冲突状态拒绝启动。"""
    from local_webpage_access.visibility_store import classify_workspace

    root = getattr(workspace, "root", workspace)
    if root is None:
        # 单元测试替身可能无真实根路径；真实工作区始终带 Path 根。
        return "unknown"
    try:
        classification = classify_workspace(Path(root))
    except TypeError:
        return "unknown"
    if classification == "recovery_required":
        if migration_start_allowed(workspace):
            return "migration_in_progress"
        raise VisibilityBlockedError(
            f"工作区状态为 {classification}，需要先完成迁移/恢复流程后再启动服务"
        )
    if uses_visibility_model(config) and classification == "new":
        raise VisibilityBlockedError(
            f"工作区状态为 {classification}，需要先完成迁移/恢复流程后再启动服务"
        )
    if uses_visibility_model(config) and classification == "legacy":
        raise VisibilityBlockedError("工作区为旧模型但配置声明了新可见范围，需先迁移/恢复")
    return classification


def resolve_manager_bind(
    config: Any,
    *,
    host: str | None = None,
    explicit_host: bool = False,
) -> str:
    """解析管理服务最终监听地址；新模型只允许 127.0.0.1，不依赖 TLS 开关。"""
    if uses_visibility_model(config):
        if explicit_host or (host is not None and host != ""):
            if host != LOOPBACK_BIND:
                raise VisibilityBlockedError(
                    f"新模型管理服务只允许监听 {LOOPBACK_BIND}，拒绝 {host!r}；"
                    "远程管理需经内部 HTTPS 网关"
                )
        return LOOPBACK_BIND
    if host:
        return host
    return getattr(config, "managerHost", "0.0.0.0") or "0.0.0.0"


def resolve_static_bind(config: Any, *, backend: str = "caddy") -> str:
    """解析实例后端/站点发布绑定地址；新模型强制回环。"""
    configured = getattr(config, "instanceBindHost", "0.0.0.0") or "0.0.0.0"
    if uses_visibility_model(config):
        if configured != LOOPBACK_BIND:
            raise VisibilityBlockedError(
                f"新模型实例后端只允许绑定 {LOOPBACK_BIND}，"
                f"拒绝 instanceBindHost={configured!r}（不得全网直连）"
            )
        return LOOPBACK_BIND
    return configured


def compose_publish_bind(config: Any | None) -> str | None:
    """返回 Compose 端口发布 host IP；None 表示通配发布（仅旧模型允许）。"""
    if config is None:
        return None
    configured = getattr(config, "instanceBindHost", "0.0.0.0") or "0.0.0.0"
    if uses_visibility_model(config):
        if configured != LOOPBACK_BIND:
            raise VisibilityBlockedError(
                f"新模型容器发布只允许绑定 {LOOPBACK_BIND}，拒绝 instanceBindHost={configured!r}"
            )
        return LOOPBACK_BIND
    if configured in ("0.0.0.0", "::"):
        return None
    return configured


def caddy_available() -> bool:
    return shutil.which("caddy") is not None


def effective_profile_name(config: Any, *, workspace_root: Any = None) -> str:
    """解析有效档位：config.profile 或已落盘的 Full/ready 状态。"""
    profile = getattr(config, "profile", None) or "default"
    if profile != "full" and workspace_root is not None:
        from local_webpage_access.capability import load_profile_state

        try:
            state = load_profile_state(Path(workspace_root))
        except Exception:  # noqa: BLE001 — 状态文件损坏按非 Full 处理
            state = {}
        if state.get("profile") == "full" and state.get("overall") == "ready":
            profile = "full"
    return str(profile)


@dataclass(frozen=True)
class GatewayBackendDecision:
    """统一启动决策：配置目标、有效档位、允许后端与阻断原因（BUG-1546）。

    执行层（``StaticGateway.detect_backend``）与只读状态层
    （``gateway_runtime_status``）共用本判定，不因读取状态而启动服务。
    """

    configured_gateway: str
    expected_gateway: str
    effective_profile: str
    caddy_available: bool
    allowed_backend: str | None
    blocked: bool = False
    blocked_reason: str | None = None
    restricted: bool = False
    restrictions: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)

    @property
    def fallback_to_builtin(self) -> bool:
        return (
            self.configured_gateway == "caddy"
            and not self.caddy_available
            and self.allowed_backend == "builtin"
        )


def decide_gateway_backend(
    config: Any,
    *,
    workspace_root: Any = None,
    caddy_bin: bool | None = None,
) -> GatewayBackendDecision:
    """按配置、有效档位（含持久 Full/ready）与 Caddy 探测给出统一后端决策。"""
    from local_webpage_access.config import tls_enabled

    configured = getattr(config, "staticGateway", "caddy") or "caddy"
    available = caddy_available() if caddy_bin is None else bool(caddy_bin)
    profile = effective_profile_name(config, workspace_root=workspace_root)
    strict = profile == "full"
    new_model = uses_visibility_model(config)
    base = {
        "configured_gateway": configured,
        "expected_gateway": configured,
        "effective_profile": profile,
        "caddy_available": available,
    }
    if configured == "builtin":
        if strict:
            reason = (
                "Full Profile 要求 Caddy，但 staticGateway=builtin；"
                "请改为 caddy 或执行 lwa setup --full --resume"
            )
            return GatewayBackendDecision(
                **base,
                allowed_backend=None,
                blocked=True,
                blocked_reason=reason,
                reasons=[reason],
                steps=["将 staticGateway 改为 caddy 并安装 Caddy，或执行 `lwa setup --full --resume`"],
            )
        return GatewayBackendDecision(
            **base,
            allowed_backend="builtin",
            restricted=True,
            restrictions=[BUILTIN_RESTRICTION_REASON],
            reasons=["用户显式选择 builtin 受限后端"],
            steps=["安装 Caddy 后执行 `lwa gateway switch caddy` 或修改 local-web.yml"],
        )
    if configured == "caddy":
        if available:
            return GatewayBackendDecision(**base, allowed_backend="caddy")
        if strict:
            reason = (
                "配置 staticGateway=caddy 但未找到 caddy 可执行文件"
                "（Full/严格模式禁止降级 builtin）"
            )
            return GatewayBackendDecision(
                **base,
                allowed_backend=None,
                blocked=True,
                blocked_reason=reason,
                reasons=[reason],
                steps=["运行 `lwa setup --full --resume` 或安装 Caddy 后重试"],
            )
        if new_model and tls_enabled(config):
            reason = (
                "未找到 caddy 可执行文件：新模型受限 builtin 预览不支持内部 HTTPS；"
                "请安装 Caddy 后重试，或执行 `lwa gateway switch builtin`"
                "（同步关闭内部 HTTPS，仅本机回环预览）"
            )
            return GatewayBackendDecision(
                **base,
                allowed_backend=None,
                blocked=True,
                blocked_reason=reason,
                reasons=[reason],
                steps=[
                    "运行 `lwa setup --install-caddy` 或 `lwa init --install-caddy` 安装 Caddy",
                    "暂不安装时执行 `lwa gateway switch builtin`，仅本机回环预览",
                ],
            )
        restrictions = [BUILTIN_RESTRICTION_REASON]
        reasons = [
            "未找到 caddy 可执行文件，新模型仅保留回环静态预览"
            if new_model
            else "未找到 caddy 可执行文件，默认档回退 builtin（旧模型兼容）"
        ]
        return GatewayBackendDecision(
            **base,
            allowed_backend="builtin",
            restricted=True,
            restrictions=restrictions,
            reasons=reasons,
            steps=[
                "运行 `lwa setup --install-caddy` 或 `lwa init --install-caddy` 安装 Caddy"
                if new_model
                else "安装 Caddy 后执行 `lwa gateway on`"
            ],
        )
    if strict:
        reason = f"staticGateway={configured} 尚未实现，Full/严格模式禁止降级 builtin"
        return GatewayBackendDecision(
            **base,
            allowed_backend=None,
            blocked=True,
            blocked_reason=reason,
            reasons=[reason],
            steps=["将 staticGateway 改为 caddy 并安装 Caddy"],
        )
    return GatewayBackendDecision(
        **base,
        allowed_backend="builtin",
        restricted=True,
        restrictions=[BUILTIN_RESTRICTION_REASON],
        reasons=[f"staticGateway={configured} 尚未实现，降级 builtin"],
        steps=["将 staticGateway 改为 caddy 并安装 Caddy"],
    )


@dataclass
class GatewayRuntimeStatus:
    expected_gateway: str
    actual_gateway: str | None = None
    allowed_gateway: str | None = None
    blocked: bool = False
    blocked_reason: str | None = None
    status: str = "unverified"
    running: bool | None = None
    restricted: bool = False
    restrictions: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "expectedGateway": self.expected_gateway,
            "actualGateway": self.actual_gateway,
            "allowedGateway": self.allowed_gateway,
            "blocked": self.blocked,
            "blockedReason": self.blocked_reason,
            "status": self.status,
            "running": self.running,
            "restricted": self.restricted,
            "restrictions": list(self.restrictions),
            "reasons": list(self.reasons),
            "steps": list(self.steps),
        }


def gateway_runtime_status(
    config: Any,
    *,
    caddy_bin: bool | None = None,
    workspace_root: Any = None,
    running: bool | None = None,
    actual_gateway: str | None = None,
) -> GatewayRuntimeStatus:
    """只读报告期望网关、允许启动的后端、实际证据与阻断原因。

    * ``expectedGateway`` 始终是配置目标 ``staticGateway``；
    * ``allowedGateway`` 是统一启动判定允许的后端（阻断时为 ``None``）；
    * ``actualGateway`` 只在调用方提供已核实证据（运行中的进程/归属）时填写，
      绝不从配置目标、PATH 或期望值猜测，也不因读取状态启动任何服务。
    """
    decision = decide_gateway_backend(
        config, workspace_root=workspace_root, caddy_bin=caddy_bin
    )
    verified_actual = actual_gateway
    if verified_actual is None and running is True and decision.allowed_backend == "caddy":
        verified_actual = "caddy"
    if running is None and verified_actual is not None:
        running = True
    if decision.blocked:
        status = "blocked"
    elif decision.allowed_backend == "builtin":
        status = "restricted_preview"
    else:
        status = "ready"
    reasons = list(decision.reasons)
    if verified_actual is not None and verified_actual != decision.allowed_backend:
        if decision.blocked:
            reasons.append(
                f"旧进程仍在运行（{verified_actual}），但当前配置/依赖已无法重新启动该后端"
            )
        elif verified_actual == "builtin":
            reasons.append("builtin 受限后端正在运行（仅本机回环静态预览）")
    return GatewayRuntimeStatus(
        expected_gateway=decision.expected_gateway,
        actual_gateway=verified_actual,
        allowed_gateway=decision.allowed_backend,
        blocked=decision.blocked,
        blocked_reason=decision.blocked_reason,
        status=status,
        running=running,
        restricted=decision.restricted,
        restrictions=list(decision.restrictions),
        reasons=reasons,
        steps=list(decision.steps),
    )


def verified_builtin_preview_running(workspace: Any) -> bool:
    """是否核实到存活的本机 builtin 静态预览进程与回环监听。

    只依据 ``run/static-<id>.pid`` 的存活 PID（命令行须含 http.server /
    builtin_static_server 与本工作区 apps 路径，防 PID 复用）+ 对应实例 manifest 的
    ``static.hostPort`` 在 ``127.0.0.1`` 上可连接；不因配置或 PATH 推断。
    """
    import json
    import socket

    from local_webpage_access.daemon import pid_cmdline_contains

    root = getattr(workspace, "root", workspace)
    if root is None:
        return False
    root_path = Path(root)
    run_dir = root_path / "run"
    if not run_dir.is_dir():
        return False
    for pid_path in sorted(run_dir.glob("static-*.pid")):
        iid = pid_path.name[len("static-") : -len(".pid")]
        if not iid:
            continue
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        if not _pid_is_alive(pid):
            continue
        # PID 复用防护：命令行必须同时含静态服务模块与本工作区 apps 路径。
        apps_prefix = str(root_path / "apps")
        if not (
            pid_cmdline_contains(pid, "http.server", apps_prefix)
            or pid_cmdline_contains(pid, "builtin_static_server", apps_prefix)
        ):
            continue
        manifest_path = root_path / "apps" / iid / "local-web.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            static = manifest.get("static") if isinstance(manifest, dict) else None
            port = int((static or {}).get("hostPort") or 0)
        except (OSError, ValueError, TypeError):
            continue
        if port <= 0:
            continue
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                pass
            return True
        except OSError:
            continue
    return False


def assert_builtin_preview_allowed(config: Any, *, alias: str | None = None) -> None:
    """受限 builtin 拒绝路径别名与内部 HTTPS（新模型）。"""
    if not uses_visibility_model(config):
        return
    if alias:
        raise VisibilityPolicyError("受限 builtin 后端不支持路径别名；请安装并启用 Caddy 网关")
    if getattr(config, "gatewayTls", "off") == "internal":
        raise VisibilityPolicyError("受限 builtin 后端不支持内部 HTTPS；请安装并启用 Caddy 网关")


__all__ = [
    "BUILTIN_RESTRICTION_REASON",
    "GatewayBackendDecision",
    "GatewayRuntimeStatus",
    "LOOPBACK_BIND",
    "assert_builtin_preview_allowed",
    "migration_start_allowed",
    "migration_start_window",
    "assert_workspace_startable",
    "caddy_available",
    "compose_publish_bind",
    "decide_gateway_backend",
    "effective_profile_name",
    "gateway_runtime_status",
    "resolve_manager_bind",
    "resolve_static_bind",
    "uses_visibility_model",
    "verified_builtin_preview_running",
]
