"""安全、权限与默认保护（WBS-25）。

本模块是 V1 安全边界的**集中校验层**，固化设计 §17 的默认保护：

* :func:`audit_compose` —— 审计 Compose 文本：禁止 ``privileged``、禁止挂载
  Docker socket 与宿主敏感目录，对非默认 ``data/`` 挂载告警
  （WBS-25.03/04/05）。
* :func:`audit_dockerfile` —— 审计 Dockerfile：``ADD <url>`` 与下载后直接
  交给解释器执行的高危链为 critical（``generate_dockerfile`` 写出前拒绝）；
  ``USER root`` 为 warn；未声明 ``USER`` 为 info。
* :func:`audit_zip_members` —— zip slip / 路径穿越 / 符号链接防御纵深
  （WBS-25.10，BUG-049 增强符号链接检测）。importer 解压前做 critical 级拦截，
  此处亦可用于 skill 或外部产出的成员名二次校验。
* :func:`sanitize_zip_members` —— 导入前剥离冗余包与缓存目录（IMP-001），
  在 ``audit_zip_members`` 之前运行：被剥离的成员（含其 symlink）不落盘、
  不参与审计，从源头消除 ``node_modules/.bin/*`` 这类良性 symlink 触发的拒绝。
* :func:`filter_config_auth_lines` —— 包管理器构建配置（``.npmrc`` /
  ``.yarnrc`` / ``.yarnrc.yml``）的内容级凭据过滤（BUG-870）：这类文件是构建
  配置（registry / legacy-peer-deps / engines 严格度），不做整文件剥离，
  仅剥离其中命中认证/令牌形态的行，其余原样保留。
* :func:`unknown_zip_risk_hint` —— 未知 zip 来源的标准风险提示（WBS-25.09）。
* :func:`validate_manager_binding` —— 管理页绑定地址安全性（WBS-25.02）。

校验只**判断与提示**，不直接执行任何破坏性操作；应用与否由调用方决定。
"""

from __future__ import annotations

import posixpath
import re
import stat
from dataclasses import dataclass, field
from typing import Any

import yaml

from local_webpage_access.errors import LwaError
from local_webpage_access.logging import get_logger

log = get_logger("security")


def _is_symlink_mode(mode: int) -> bool:
    """判断 Unix 模式位是否为符号链接（``S_IFLNK``）。

    ``mode`` 应为已从 ``ZipInfo.external_attr >> 16`` 提取的 Unix 模式位
    （调用方负责移位），本函数直接对其做 ``S_ISLNK`` 判定。
    """
    return bool(mode) and stat.S_ISLNK(mode & 0xFFFF)


# ---- 数据结构 ---------------------------------------------------------------

LEVEL_CRITICAL = "critical"
LEVEL_WARN = "warn"
LEVEL_INFO = "info"


@dataclass(frozen=True)
class SecurityFinding:
    """单项安全发现。"""

    level: str  # critical / warn / info
    code: str  # 机器可读的发现码
    message: str  # 人类可读说明
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "level": self.level,
            "code": self.code,
            "message": self.message,
        }
        if self.detail:
            d["detail"] = self.detail
        return d


class SecurityError(LwaError):
    """存在 critical 级安全问题时抛出。"""

    def __init__(self, message: str, *, findings: list[SecurityFinding] | None = None) -> None:
        super().__init__(message)
        self.findings = findings or []


# ---- 敏感目录 / 危险能力 ----------------------------------------------------

# Docker socket 与同类逃逸入口
_DOCKER_SOCKET_PATHS = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/var/run/docker",
    "/run/docker",
)

# 宿主敏感目录：禁止作为 bind mount 源
_HOST_SENSITIVE_DIRS = (
    "/",
    "/etc",
    "/var",
    "/usr",
    "/root",
    "/home",
    "/boot",
    "/proc",
    "/sys",
    "/dev",
    "/opt",
    "/srv",
    "/var/lib/docker",
    "/run",
    "/var/run",
)
_WINDOWS_HOST_SENSITIVE_DIRS = (
    "c:/",
    "c:/windows",
    "c:/users",
    "c:/program files",
    "c:/programdata",
)
# BUG-184：~ 与 ${VAR} 形式的 bind 源经 docker compose 渲染为宿主路径，无法静态展开，
# 用已知敏感名片段（凭据/密钥目录）保守判 critical，避免绕过 host_sensitive_mount。
_SENSITIVE_HOME_FRAGMENTS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".docker",
    ".kube",
    ".config",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".env",
)

# Compose 中允许的 host bind mount 源（实例自己的 data/，相对 compose 文件）。
# 子目录（../data/instance）由 _is_instance_data_mount 放行，不逐个写进集合。
_DEFAULT_ALLOWED_HOST_MOUNTS = frozenset({"./data", "../data", "./data/", "../data/"})
_INSTANCE_DATA_ROOTS = ("../data", "data")  # normpath 会去掉 ./ 前缀

# 危险的 Linux capabilities
_DANGEROUS_CAPS = frozenset(
    {
        "SYS_ADMIN",
        "NET_ADMIN",
        "SYS_PTRACE",
        "SYS_MODULE",
        "DAC_READ_SEARCH",
        "DAC_OVERRIDE",
        "ALL",
    }
)

_DOWNLOADER_INTERPRETER_CHAIN_RE = re.compile(
    r"\b(?:curl|wget)\b[^|;&\r\n]*(?:\|\|?|&&|;)\s*(?:exec\s+)?"
    r"(?:(?:/usr/bin/|/bin/)?(?:ba)?sh|"
    r"(?:/usr/bin/|/bin/)?python(?:[0-9]+(?:\.[0-9]+)*)?|"
    r"(?:/usr/bin/|/bin/)?(?:node|perl|ruby))\b",
    re.IGNORECASE,
)


# ---- Compose 审计（WBS-25.03/04/05）-----------------------------------------


def audit_compose(
    text: str,
    *,
    allowed_host_mounts: frozenset[str] = _DEFAULT_ALLOWED_HOST_MOUNTS,
) -> list[SecurityFinding]:
    """审计 Compose YAML 文本。

    检查项：
    * ``privileged: true``（WBS-25.03）→ critical
    * 挂载 Docker socket（WBS-25.04）→ critical
    * bind mount 宿主敏感目录（WBS-25.05）→ critical
    * 非 data/ 的 host bind mount → warn
    * ``network_mode: host`` → warn
    * 危险 ``cap_add`` → warn
    """
    findings: list[SecurityFinding] = []
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return [
            SecurityFinding(
                LEVEL_CRITICAL,
                "invalid_yaml",
                f"Compose YAML 解析失败：{exc}",
            )
        ]
    if not isinstance(doc, dict):
        return [SecurityFinding(LEVEL_CRITICAL, "invalid_yaml", "Compose 不是合法的映射结构")]

    services = doc.get("services") or {}
    if not isinstance(services, dict):
        return [SecurityFinding(LEVEL_CRITICAL, "invalid_yaml", "services 段缺失或类型错误")]

    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        _audit_service(svc_name or "?", svc, allowed_host_mounts, findings)

    return findings


def _audit_service(
    name: str,
    svc: dict[str, Any],
    allowed_host_mounts: frozenset[str],
    out: list[SecurityFinding],
) -> None:
    if svc.get("privileged"):
        out.append(
            SecurityFinding(
                LEVEL_CRITICAL,
                "privileged",
                f"服务 {name} 启用了 privileged，违反安全边界",
            )
        )

    # cap_add
    caps = svc.get("cap_add") or []
    if isinstance(caps, list):
        for cap in caps:
            cap_upper = str(cap).upper()
            if cap_upper in _DANGEROUS_CAPS:
                out.append(
                    SecurityFinding(
                        LEVEL_WARN,
                        "dangerous_capability",
                        f"服务 {name} 添加了危险 capability：{cap}",
                    )
                )

    # network_mode
    if str(svc.get("network_mode", "")).lower() == "host":
        out.append(
            SecurityFinding(
                LEVEL_WARN,
                "host_network",
                f"服务 {name} 使用 host 网络模式，端口与宿主共享",
            )
        )

    # volumes：短格式/长格式/dict 形式统一解析为同一挂载模型后审计。
    volumes = svc.get("volumes") or []
    if isinstance(volumes, list):
        for vol in volumes:
            _audit_volume(name, vol, allowed_host_mounts, out)
    elif isinstance(volumes, dict):
        for target, vol_spec in volumes.items():
            _audit_volume(name, vol_spec, allowed_host_mounts, out, target=target)
    elif volumes:
        out.append(
            SecurityFinding(
                LEVEL_WARN,
                "mount_unparsed",
                f"服务 {name} 的 volumes 段无法解析，无法核实挂载边界",
                detail=str(volumes)[:200],
            )
        )

    # 宿主命名空间：pid / ipc / uts / userns / cgroup
    for field_name in ("pid", "ipc", "uts", "userns_mode", "cgroup"):
        value = str(svc.get(field_name, "") or "").strip().lower()
        if value == "host" or (field_name == "userns_mode" and value == "host"):
            out.append(
                SecurityFinding(
                    LEVEL_WARN,
                    "host_namespace",
                    f"服务 {name} 使用宿主 {field_name} 命名空间（{field_name}: host）",
                )
            )

    # 继承卷：无法静态核实来源容器的挂载边界
    volumes_from = svc.get("volumes_from") or []
    if isinstance(volumes_from, str):
        volumes_from = [volumes_from]
    if isinstance(volumes_from, list) and volumes_from:
        out.append(
            SecurityFinding(
                LEVEL_WARN,
                "volumes_from",
                f"服务 {name} 通过 volumes_from 继承其他容器的卷，无法静态核实挂载边界",
                detail=", ".join(str(item) for item in volumes_from)[:200],
            )
        )

    # 设备直通：宿主设备文件可直接访问内核/磁盘
    devices = svc.get("devices") or []
    if isinstance(devices, list) and devices:
        for device in devices:
            out.append(
                SecurityFinding(
                    LEVEL_CRITICAL,
                    "host_device",
                    f"服务 {name} 直通宿主设备：{device}",
                )
            )

    # user / user 组：解析 root 与危险用户组
    raw_user = svc.get("user")
    user = str(raw_user if raw_user is not None else "").strip().lower()
    if user:
        user_part = user.split(":", 1)[0].strip()
        group_part = user.split(":", 1)[1].strip() if ":" in user else ""
        if user_part in ("root", "0", "0.0"):
            out.append(
                SecurityFinding(
                    LEVEL_WARN,
                    "root_user",
                    f"服务 {name} 以 root 运行，建议使用非 root 用户",
                )
            )
        if group_part in ("root", "0"):
            out.append(
                SecurityFinding(
                    LEVEL_WARN,
                    "privileged_group",
                    f"服务 {name} 以 root 用户组运行：{raw_user}",
                )
            )
    group_add = svc.get("group_add") or []
    if isinstance(group_add, str):
        group_add = [group_add]
    if isinstance(group_add, list):
        for group in group_add:
            text = str(group).strip().lower()
            if text in ("0", "root", "sudo", "wheel", "docker", "admin"):
                out.append(
                    SecurityFinding(
                        LEVEL_WARN,
                        "privileged_group",
                        f"服务 {name} 加入特权用户组：{group}",
                    )
                )


@dataclass(frozen=True)
class _MountSpec:
    """统一挂载模型：短格式、长格式与 dict 形式先解析到同一结构再审计。"""

    type: str  # bind / volume / tmpfs / npipe
    source: str | None
    target: str | None
    raw: str


def _windows_norm(path: str) -> str:
    norm = path.replace("\\", "/")
    drive = norm[0].lower()
    rest = norm[2:] or "/"
    tail = posixpath.normpath("/" + rest.lstrip("/"))
    return f"{drive}:{tail}".lower()


def _normalize_bind_source(src: str) -> tuple[str, str, bool]:
    """归一化 bind source；返回 (归一化路径, 类别 posix/windows/relative, 是否不可展开)。"""
    norm = src.replace("\\", "/")
    if _is_windows_abs_path(norm):
        return _windows_norm(src), "windows", False
    if norm.startswith("/"):
        cleaned = "/" + posixpath.normpath(norm).lstrip("/")
        if cleaned != "/":
            cleaned = cleaned.rstrip("/") or "/"
        return cleaned, "posix", False
    unexpandable = norm.startswith("~") or norm.startswith("$") or ("$" in norm or "~" in norm)
    rel = posixpath.normpath(norm) if norm else norm
    return rel, "relative", unexpandable


def _relative_escape_candidate(rel: str) -> str | None:
    """把相对路径穿越近似解析为宿主绝对路径（与历史 BUG-304 口径一致）。"""
    if rel == ".." or rel.startswith("../"):
        tail = rel
        while tail.startswith("../"):
            tail = tail[3:]
        if tail in ("", ".", ".."):
            return "/"
        return "/" + tail
    return None


def _is_docker_socket_path(path: str) -> bool:
    norm = path.replace("\\", "/").lower().rstrip("/")
    base = posixpath.basename(norm)
    if base in ("docker.sock", "docker_engine"):
        return True
    if "pipe/docker" in norm:
        return True
    for sock in _DOCKER_SOCKET_PATHS:
        if norm == sock or norm.startswith(sock + "/"):
            return True
    return False


def _parse_mount(vol: Any, *, target: str | None = None) -> tuple[_MountSpec | None, str | None]:
    """解析单个 volume 条目为统一挂载模型；无法解析返回诊断原因。"""
    if isinstance(vol, str):
        raw = vol
        if target is not None:
            source = vol
            target_val: str | None = target
        else:
            text = vol
            if _is_windows_abs_path(text.replace("\\", "/")):
                sep = text.find(":", 2)
                if sep <= 0:
                    return None, f"短格式挂载缺少目标：{raw!r}"
                source = text[:sep]
                rest = text[sep + 1 :]
                target_val = rest.split(":", 1)[0] if rest else None
            else:
                parts = text.split(":", 2)
                if len(parts) == 1:
                    # 仅目标路径：匿名卷，不涉及宿主路径
                    return _MountSpec("volume", None, parts[0], raw), None
                source = parts[0]
                target_val = parts[1]
        if not source:
            return None, f"挂载 source 为空：{raw!r}"
        if (
            _is_windows_abs_path(source.replace("\\", "/"))
            or source.startswith("/")
            or source.startswith(".")
            or source.startswith("~")
            or source.startswith("$")
            or "/" in source
            or "\\" in source
        ):
            return _MountSpec("bind", source, target_val, raw), None
        return _MountSpec("volume", source, target_val, raw), None
    if isinstance(vol, dict):
        raw = repr(vol)
        vtype = str(vol.get("type", "") or "").strip().lower()
        source_val = vol.get("source")
        target_val = vol.get("target", target)
        target_str = str(target_val) if target_val is not None else None
        if vtype == "bind":
            if not isinstance(source_val, str) or not source_val:
                return None, f"bind 挂载缺少 source：{raw}"
            return _MountSpec("bind", source_val, target_str, raw), None
        if vtype == "volume":
            if source_val is None:
                return _MountSpec("volume", None, target_str, raw), None
            if not isinstance(source_val, str):
                return None, f"volume 挂载 source 类型无效：{raw}"
            if "/" in source_val or "\\" in source_val or source_val.startswith("."):
                return None, f"volume 挂载 source 不是命名卷名：{raw}"
            return _MountSpec("volume", source_val, target_str, raw), None
        if vtype == "tmpfs":
            return _MountSpec("tmpfs", None, target_str, raw), None
        if vtype == "npipe":
            return _MountSpec("npipe", str(source_val or ""), target_str, raw), None
        return None, f"不支持的挂载类型 type={vtype or '<缺失>'}：{raw}"
    return None, f"挂载条目类型不支持：{type(vol).__name__}"


def _sensitive_absolute_finding(svc: str, src: str, abs_path: str) -> SecurityFinding | None:
    """宿主绝对路径是否命中敏感目录策略。"""
    home_root = next((p for p in ("/home/", "/Users/") if abs_path.startswith(p)), None)
    if abs_path.rstrip("/") in ("/home", "/Users"):
        return SecurityFinding(
            LEVEL_CRITICAL,
            "host_sensitive_mount",
            f"服务 {svc} 挂载了宿主敏感目录：{src}",
        )
    if home_root is not None:
        home_rel = abs_path[len(home_root) :].rstrip("/")
        if "/" not in home_rel:
            return SecurityFinding(
                LEVEL_CRITICAL,
                "host_sensitive_mount",
                f"服务 {svc} 挂载了整个用户家目录：{src}",
            )
        if any(frag in abs_path.lower() for frag in _SENSITIVE_HOME_FRAGMENTS):
            return SecurityFinding(
                LEVEL_CRITICAL,
                "host_sensitive_mount",
                f"服务 {svc} 挂载了家目录下的敏感路径：{src}",
            )
        return None
    for sens in _HOST_SENSITIVE_DIRS:
        if sens == "/":
            if abs_path == "/":
                return SecurityFinding(
                    LEVEL_CRITICAL,
                    "host_sensitive_mount",
                    f"服务 {svc} 挂载了宿主根目录：{src}",
                )
            continue
        if abs_path == sens or abs_path.startswith(sens.rstrip("/") + "/"):
            return SecurityFinding(
                LEVEL_CRITICAL,
                "host_sensitive_mount",
                f"服务 {svc} 挂载了宿主敏感目录：{src}",
            )
    return None


def _audit_volume(
    svc: str,
    vol: Any,
    allowed_host_mounts: frozenset[str],
    out: list[SecurityFinding],
    *,
    target: str | None = None,
) -> None:
    """审计单个 volume 条目（短格式、长格式与 dict 形式统一模型）。"""
    mount, diagnostic = _parse_mount(vol, target=target)
    if mount is None:
        out.append(
            SecurityFinding(
                LEVEL_WARN,
                "mount_unparsed",
                f"服务 {svc} 的挂载条目无法解析：{diagnostic}",
                detail=str(vol)[:200],
            )
        )
        return
    if mount.type in ("volume", "tmpfs"):
        return
    if mount.type == "npipe":
        source_text = mount.source or ""
        if _is_docker_socket_path(source_text):
            out.append(
                SecurityFinding(
                    LEVEL_CRITICAL,
                    "docker_socket_mount",
                    f"服务 {svc} 挂载了 Docker 命名管道：{source_text}",
                )
            )
        else:
            out.append(
                SecurityFinding(
                    LEVEL_WARN,
                    "mount_unparsed",
                    f"服务 {svc} 挂载了宿主命名管道（npipe），无法静态核实边界：{source_text}",
                )
            )
        return
    src = mount.source or ""
    norm, kind, unexpandable = _normalize_bind_source(src)

    # 1) Docker socket：在归一化之后匹配（覆盖 /var/run/../run/docker.sock、// 前缀、
    # 相对穿越、rootless /run/user/<uid>/docker.sock 与 Windows 命名管道）。
    candidates = [norm]
    if kind == "relative":
        escape = _relative_escape_candidate(norm)
        if escape is not None:
            candidates.append(escape)
    if any(_is_docker_socket_path(candidate) for candidate in candidates):
        out.append(
            SecurityFinding(
                LEVEL_CRITICAL,
                "docker_socket_mount",
                f"服务 {svc} 挂载了 Docker socket：{src}",
            )
        )
        return

    src_lower = src.replace("\\", "/").lower()

    # 2) 变量/家目录展开：无法静态展开，敏感片段 critical、其余 warn。
    if unexpandable:
        if any(frag in src_lower for frag in _SENSITIVE_HOME_FRAGMENTS):
            out.append(
                SecurityFinding(
                    LEVEL_CRITICAL,
                    "host_sensitive_mount",
                    f"服务 {svc} 挂载了（经变量/家目录展开的）宿主敏感目录：{src}",
                )
            )
        else:
            out.append(
                SecurityFinding(
                    LEVEL_WARN,
                    "unexpected_host_mount",
                    f"服务 {svc} 挂载了经变量/家目录展开的宿主路径：{src}",
                    detail="实例只应挂载自己的 data/ 目录",
                )
            )
        return

    if kind == "windows":
        lower = norm.lower()
        for sens in _WINDOWS_HOST_SENSITIVE_DIRS:
            # "c:/" 仅表示盘符根目录，不能把它当成所有 C: 路径的前缀。
            root_only = sens.endswith(":/")
            matches = lower == sens if root_only else (
                lower == sens or lower.startswith(sens.rstrip("/") + "/")
            )
            if matches:
                out.append(
                    SecurityFinding(
                        LEVEL_CRITICAL,
                        "host_sensitive_mount",
                        f"服务 {svc} 挂载了宿主敏感目录：{src}",
                    )
                )
                return
        out.append(
            SecurityFinding(
                LEVEL_WARN,
                "unexpected_host_mount",
                f"服务 {svc} 挂载了非 data/ 的宿主路径：{src}",
                detail="实例只应挂载自己的 data/ 目录",
            )
        )
        return

    if kind == "posix":
        finding = _sensitive_absolute_finding(svc, src, norm)
        if finding is not None:
            out.append(finding)
        return

    # 3) 相对路径：先看穿越后是否落入敏感目录，再按实例 data/ 白名单判定。
    escape = _relative_escape_candidate(norm)
    if escape is not None:
        if escape == "/":
            out.append(
                SecurityFinding(
                    LEVEL_CRITICAL,
                    "host_sensitive_mount",
                    f"服务 {svc} 通过相对路径穿越挂载宿主根目录：{src}",
                )
            )
            return
        finding = _sensitive_absolute_finding(svc, src, escape)
        if finding is not None:
            out.append(
                SecurityFinding(
                    LEVEL_CRITICAL,
                    "host_sensitive_mount",
                    f"服务 {svc} 通过相对路径穿越挂载宿主目录：{src}",
                )
            )
            return
    if not _is_instance_data_mount(src, allowed_host_mounts):
        out.append(
            SecurityFinding(
                LEVEL_WARN,
                "unexpected_host_mount",
                f"服务 {svc} 挂载了非 data/ 的宿主路径：{src}",
                detail="实例只应挂载自己的 data/ 目录",
            )
        )


def _is_instance_data_mount(src: str, allowed: frozenset[str]) -> bool:
    """实例 data/ 及其子目录，或调用方显式允许的路径。

    ``posixpath.normpath`` 会把 ``../data/../../etc`` 折成 ``../etc``，
    因此不能靠「以 ../data 开头」放过穿越。
    """
    if src in allowed:
        return True
    norm = posixpath.normpath(src.replace("\\", "/"))
    if norm in allowed:
        return True
    for root in _INSTANCE_DATA_ROOTS:
        if norm == root or norm.startswith(root + "/"):
            return True
    return False


def _split_volume_source(vol: str) -> str | None:
    """解析 Compose 短格式 volume 的 source，兼容 Windows 盘符。"""
    if _is_windows_abs_path(vol.replace("\\", "/")):
        sep = vol.find(":", 2)
        return vol[:sep] if sep > 0 else vol
    parts = vol.split(":", 2)
    if len(parts) >= 2:
        return parts[0]
    return None


def _is_windows_abs_path(path: str) -> bool:
    return len(path) >= 3 and path[1] == ":" and path[0].isalpha() and path[2] == "/"


# ---- Dockerfile 审计 --------------------------------------------------------


def audit_dockerfile(text: str) -> list[SecurityFinding]:
    """审计 Dockerfile 文本。

    检查项：
    * ``USER root`` → warn
    * 无 ``USER`` 指令 → info（默认 root 运行）
    * ``ADD <url>`` → **critical**（远程下载，不可复现且有供应链风险；生成路径拒绝写出）
    * ``RUN`` 中 downloader 经管道或命令分隔符直接交给常见解释器
      执行 → **critical**（供应链风险；生成路径拒绝写出）
    """
    findings: list[SecurityFinding] = []
    # BUG-330：先合并 Dockerfile 反斜杠续行，避免把 curl 与 |sh 拆到物理行绕过。
    logical_text = re.sub(r"\\\s*\r?\n\s*", " ", text)
    lines = logical_text.splitlines()
    has_user = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        upper = line.upper()
        if upper.startswith("USER "):
            has_user = True
            user_val = line[5:].strip().lower()
            if user_val in ("root", "0"):
                findings.append(
                    SecurityFinding(
                        LEVEL_WARN,
                        "root_user",
                        "Dockerfile 显式以 root 运行",
                    )
                )
        # 评审-组7：指令与 URL scheme 均大小写不敏感，ADD HTTPS:// 此前可绕过检测
        elif upper.startswith("ADD ") and ("HTTP://" in upper or "HTTPS://" in upper):
            findings.append(
                SecurityFinding(
                    LEVEL_CRITICAL,
                    "add_remote_url",
                    "Dockerfile 使用 ADD 拉取远程地址，建议改用 COPY 并校验",
                    detail=line,
                )
            )
        elif upper.startswith("RUN "):
            if _DOWNLOADER_INTERPRETER_CHAIN_RE.search(line):
                findings.append(
                    SecurityFinding(
                        LEVEL_CRITICAL,
                        "pipe_to_shell",
                        "Dockerfile 存在下载后直接交给解释器执行的高危链",
                        detail=line,
                    )
                )
    if not has_user:
        findings.append(
            SecurityFinding(
                LEVEL_INFO,
                "no_user",
                "Dockerfile 未声明 USER，默认以 root 运行",
            )
        )
    return findings


# ---- zip 成员剥离（IMP-001）-------------------------------------------------

# 可剥离的目录段：任意层级出现即剥离该成员及其树下所有成员。
# 清理规则来源见设计记录（内部目录，不随用户文档发布）。
# 注意：裸 ``env/`` 不在此列 —— 它与「保留配置文件」规则冲突（应用常用
# ``env/`` 存放环境配置/示例），误剥会丢数据。venv 用 ``.venv`` / ``venv``
# 两个惯用名覆盖；裸 ``env`` 需要用户自行从 ``source/original.zip`` 手工处理。
_STRIPPABLE_SEGMENTS: frozenset[str] = frozenset(
    {
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        ".git",
        "__MACOSX",
        ".tox",
        ".cache",
        ".eggs",
        ".idea",
        ".vscode",
        ".next",
        ".nuxt",
        ".turbo",
        ".gradle",
        "build/dependencies",
    }
)
# 可剥离的文件名（任意层级，按文件名精确匹配）。
# BUG-870：``.npmrc`` 曾在此列，但它是构建配置（registry / legacy-peer-deps /
# engines 严格度）而非纯冗余，整文件剥离会让 uptime-kuma / excalidraw 等
# ``npm ci`` 必败；其安全风险（``_authToken`` 等凭据泄漏）改由
# :func:`filter_config_auth_lines` 做内容级行剥离。``.yarnrc`` / ``.yarnrc.yml``
# 同理从未列入（yarn 配置同样是构建配置）。
_STRIPPABLE_FILES: frozenset[str] = frozenset(
    {".DS_Store", "Thumbs.db", "yarn-error.log"}
)


def is_os_metadata_name(name: str) -> bool:
    """BUG-991：OS 元数据文件名判定（AppleDouble ``._*`` 与 ``.DS_Store``）。

    macOS 写非原生卷时会为每个真实文件 alongside 生成 ``._<name>`` AppleDouble
    文件（二进制、常以 NUL 字节开头），Finder 浏览产生 ``.DS_Store``。它们不是
    项目文件，不得参与源码扫描 / SQLite 库盘点 / zip 打包剥离 / 内容指纹，
    否则其内容会被当成真实代码或数据库（BUG-978 的同类残留）。
    """
    return name == ".DS_Store" or name.startswith("._")


@dataclass(frozen=True)
class ZipSanitizeResult:
    """zip 成员剥离分类结果（IMP-001）。

    ``keep_indices`` 指向原 ``names`` 列表的下标，调用方据此只解压保留成员。
    ``categories`` 汇总每条剥离规则命中的成员数，供 CLI 输出与事件审计。
    ``content_filtered`` 汇总内容级过滤（BUG-870）：成员名 → 被剥离的敏感行号，
    仅 ``.npmrc`` / ``.yarnrc`` / ``.yarnrc.yml`` 且含认证/令牌行时非空。
    ``content_stripped`` 汇总因无法按 UTF-8 解码而被保守整文件剥离的成员名
    （评审 P2：解码失败原样保留会让凭据未经检查进入镜像）。
    """

    keep_indices: tuple[int, ...]
    stripped_names: tuple[str, ...]
    stripped_symlink_count: int
    categories: dict[str, int]
    content_filtered: dict[str, tuple[int, ...]] = field(default_factory=dict)
    content_stripped: tuple[str, ...] = ()


def _strip_rule_for(name: str) -> str | None:
    """返回该成员命中的剥离规则名（目录段或文件名）；不需剥离返回 ``None``。"""
    norm = name.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return None
    # 目录段：逐级前缀匹配（如 a/b/node_modules/c → node_modules）
    # 兼容 build/dependencies 这类「目录/子目录」规则：把累计前缀拼回去比对
    acc = ""
    for part in parts[:-1]:
        acc = f"{acc}{part}/" if acc else f"{part}/"
        if part in _STRIPPABLE_SEGMENTS:
            return part
        if acc.rstrip("/") in _STRIPPABLE_SEGMENTS:
            return acc.rstrip("/")
    # 最后一段：既是潜在目录也是潜在文件
    last = parts[-1]
    if last in _STRIPPABLE_SEGMENTS:
        return last
    if last in _STRIPPABLE_FILES:
        return last
    # BUG-991：AppleDouble ``._*`` 成员（任意层级）随 .DS_Store 一并剥离。
    if last.startswith("._"):
        return "._*"
    return None


def sanitize_zip_members(names: list[str], *, modes: list[int] | None = None) -> ZipSanitizeResult:
    """按 IMP-001 规则把 zip 成员分成「保留 / 剥离」两类。

    * 被 **剥离** 的成员（``node_modules/``、``__pycache__/``、``.venv/``、
      ``.git/``、``__MACOSX/``、``.DS_Store``、AppleDouble ``._*`` 等）不落盘、不参与后续
      ``audit_zip_members`` 审计 —— 包括其中的 symlink 成员（如
      ``node_modules/.bin/*``，本是 npm 正常产物，不应触发 zip_symlink 拒绝）；
    * 被 **保留** 的成员继续走 :func:`audit_zip_members` 与路径穿越校验：
      ``src/evil → /etc/passwd`` 这类业务源码目录的恶意 symlink 仍会被拒绝。

    BUG-870：``.npmrc`` / ``.yarnrc`` / ``.yarnrc.yml`` 属构建配置，**不**做
    整文件剥离（由调用方在解压后按 :func:`filter_config_auth_lines` 做内容级
    行过滤）。

    Args:
        names: zip 成员名列表。
        modes: 可选的 Unix 模式位列表（与 ``names`` 对齐），用于统计被剥离的
            symlink 成员数。短缺或缺省时仅按名称分类。

    Returns:
        :class:`ZipSanitizeResult`，``keep_indices`` 保持原列表顺序。
    """
    keep_idx: list[int] = []
    stripped: list[str] = []
    stripped_symlink = 0
    categories: dict[str, int] = {}
    for idx, name in enumerate(names):
        rule = _strip_rule_for(name)
        if rule is None:
            keep_idx.append(idx)
            continue
        stripped.append(name)
        categories[rule] = categories.get(rule, 0) + 1
        if modes is not None and idx < len(modes) and _is_symlink_mode(modes[idx]):
            stripped_symlink += 1
    return ZipSanitizeResult(
        keep_indices=tuple(keep_idx),
        stripped_names=tuple(stripped),
        stripped_symlink_count=stripped_symlink,
        categories=dict(categories),
    )


# ---- 包管理器构建配置的内容级过滤（BUG-870）----------------------------------

# 内容级过滤目标：构建配置文件名（任意层级，按文件名精确匹配）。
# 这类文件承载 registry / legacy-peer-deps / engines 严格度等构建语义，
# 整文件剥离会让 ``npm ci`` 等安装步骤丢失关键配置（uptime-kuma / excalidraw
# 实证），因此保留文件、仅剥离其中的认证/令牌行。
_CONTENT_FILTERED_FILES: frozenset[str] = frozenset({".npmrc", ".yarnrc", ".yarnrc.yml"})

# 认证/令牌行的判定形态（大小写不敏感）：
# * ``_auth=`` / ``_authToken=`` / ``//host/:_authToken=``（npm 作用域形态）
# * ``_password=``、裸 ``token=``
# * yarnrc.yml 的 ``npmAuthToken:`` / ``npmAuthIdent:``
# ``legacy-peer-deps=true``、``registry=...``、``engine-strict=false`` 等构建
# 配置行不命中；``author=...`` 之类普通键也不命中（``_auth`` 前须为非单词字符
# 或行首，后须紧跟 ``=`` / ``:`` 或行尾）。
# BUG-899：npm 的 INI 解析器接受带引号的键（``"//host/:_authToken"=secret``），
# 认证键后紧跟引号而非分隔符会绕过过滤、凭据原样进入镜像——各形态在键与
# 分隔符之间允许一个可选的收尾引号（``["']?``）。
_CONFIG_AUTH_LINE_RE = re.compile(
    r"(?:^|[^a-z0-9_])_auth(?:token)?[\"']?(?:\s*[=:]|$)"
    r"|_password[\"']?\s*[=:]"
    r"|(?:^|[^a-z0-9])token[\"']?\s*="
    r"|npmauth(?:token|ident)[\"']?\s*:",
    re.IGNORECASE,
)


def is_content_filtered_file(name: str) -> bool:
    """该 zip 成员名是否为内容级过滤目标（按文件名，任意层级）。"""
    norm = name.replace("\\", "/")
    return norm.rsplit("/", 1)[-1] in _CONTENT_FILTERED_FILES


def filter_config_auth_lines(content: str) -> tuple[str, list[tuple[int, str]]]:
    """对包管理器构建配置文本做内容级凭据过滤（BUG-870）。

    逐行检查：命中 :data:`_CONFIG_AUTH_LINE_RE` 的认证/令牌行被剥离，其余行
    （registry、legacy-peer-deps、engines 严格度等构建配置）原样保留。

    Args:
        content: 配置文件的完整文本。

    Returns:
        ``(filtered, removed)`` —— 过滤后文本与被剥离行的
        ``(行号, 原始行)`` 列表（行号从 1 起）。无敏感行时
        ``filtered == content`` 且 ``removed == []``，调用方据此静默保留。
    """
    kept: list[str] = []
    removed: list[tuple[int, str]] = []
    for lineno, line in enumerate(content.splitlines(keepends=True), start=1):
        if _CONFIG_AUTH_LINE_RE.search(line):
            removed.append((lineno, line.rstrip("\r\n")))
        else:
            kept.append(line)
    return "".join(kept), removed


# ---- zip slip 防御纵深（WBS-25.10）------------------------------------------


def audit_zip_members(names: list[str], *, modes: list[int] | None = None) -> list[SecurityFinding]:
    """审计 zip 成员名（zip slip / 路径穿越，WBS-25.10，BUG-049 增强）。

    * ``names`` —— zip 成员名列表；
    * ``modes`` —— 可选的 Unix 模式位列表（来自 ``ZipInfo.external_attr >> 16``），
      用于检测符号链接成员（symlink zip slip）。长度应与 ``names`` 对齐；
      短缺或缺省时仅按名称审计。

    importer 在解压前调用此函数做 critical 级拦截（BUG-049），不再仅用于
    skill 产出或二次校验。
    """
    findings: list[SecurityFinding] = []
    for idx, name in enumerate(names):
        # 符号链接检测（BUG-049）：zip 成员可声明 S_IFLNK 模式位，
        # 解压后成为指向任意路径的 OS symlink，绕过路径穿越检查。
        if modes is not None and idx < len(modes):
            mode = modes[idx]
            if _is_symlink_mode(mode):
                findings.append(
                    SecurityFinding(
                        LEVEL_CRITICAL,
                        "zip_symlink",
                        f"zip 成员是符号链接，可能指向解压目录外：{name}",
                    )
                )
                continue
        norm = name.replace("\\", "/")
        # 绝对路径
        if norm.startswith("/"):
            findings.append(
                SecurityFinding(
                    LEVEL_CRITICAL,
                    "zip_absolute_path",
                    f"zip 成员使用了绝对路径：{name}",
                )
            )
            continue
        # 盘符（Windows）
        if len(norm) >= 2 and norm[1] == ":":
            findings.append(
                SecurityFinding(
                    LEVEL_CRITICAL,
                    "zip_drive_letter",
                    f"zip 成员使用了盘符路径：{name}",
                )
            )
            continue
        # 路径穿越
        depth = 0
        for part in norm.split("/"):
            if part == "..":
                depth -= 1
                if depth < 0:
                    findings.append(
                        SecurityFinding(
                            LEVEL_CRITICAL,
                            "zip_slip",
                            f"zip 成员包含路径穿越：{name}",
                        )
                    )
                    break
            elif part == "." or part == "":
                continue
            else:
                depth += 1
    return findings


# ---- 未知 zip 风险提示（WBS-25.09）------------------------------------------


def unknown_zip_risk_hint() -> str:
    """未知来源 zip 的标准风险提示文本（WBS-25.09）。

    用于 importer 把实例标记 pending 时写入事件日志，以及管理页展示。
    """
    return (
        "该 zip 来源未经信任确认。zip 内可能包含构建脚本（npm postinstall、"
        "pip install 脚本、Dockerfile RUN）、挂载声明或对外服务，存在供应链与"
        "运行时风险。请在确认来源可信后，再执行构建或启动；uncertain 实例默认"
        "保持 pending，不会自动构建或启动。"
    )


def trusted_zip_hint() -> str:
    """已通过识别、可确定运行形态的 zip 的提示（对比用）。"""
    return "该 zip 已通过运行形态识别，可确定静态/容器托管方式。仍建议在首次启动前确认其来源可信。"


# ---- 管理页绑定策略（WBS-25.02）---------------------------------------------


def validate_manager_binding(
    host: str, *, has_token: bool, port: int | None = None
) -> list[SecurityFinding]:
    """校验管理页绑定地址的安全性（WBS-25.02）。

    * 绑定到非回环地址（``0.0.0.0`` 等）且无 token → critical
    * 绑定到非回环地址 → info（提示局域网可达，符合设计，但需 token）
    """
    findings: list[SecurityFinding] = []
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if not is_loopback:
        if not has_token:
            findings.append(
                SecurityFinding(
                    LEVEL_CRITICAL,
                    "lan_bind_no_token",
                    f"管理页绑定到 {host}（局域网可达）但未启用 API token，"
                    "任何同网段主机都可操作实例",
                )
            )
        else:
            findings.append(
                SecurityFinding(
                    LEVEL_INFO,
                    "lan_bind",
                    f"管理页绑定到 {host}，局域网可达；已启用 token 保护",
                    detail=f"端口 {port}" if port else None,
                )
            )
    return findings


# ---- 聚合校验 ---------------------------------------------------------------


def assert_no_critical(findings: list[SecurityFinding]) -> None:
    """若无 critical 级问题则通过，否则抛 :class:`SecurityError`。"""
    critical = [f for f in findings if f.level == LEVEL_CRITICAL]
    if critical:
        msg = "存在 critical 级安全问题：" + "; ".join(f.code for f in critical)
        raise SecurityError(msg, findings=findings)


def has_critical(findings: list[SecurityFinding]) -> bool:
    return any(f.level == LEVEL_CRITICAL for f in findings)


__all__ = [
    "LEVEL_CRITICAL",
    "LEVEL_WARN",
    "LEVEL_INFO",
    "SecurityFinding",
    "SecurityError",
    "audit_compose",
    "audit_dockerfile",
    "audit_zip_members",
    "sanitize_zip_members",
    "ZipSanitizeResult",
    "is_content_filtered_file",
    "filter_config_auth_lines",
    "unknown_zip_risk_hint",
    "trusted_zip_hint",
    "validate_manager_binding",
    "assert_no_critical",
    "has_critical",
]
