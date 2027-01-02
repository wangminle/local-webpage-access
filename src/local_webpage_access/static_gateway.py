"""静态网关（WBS-09）。

V1 静态托管的两条路径：
1. **Caddy 模式**：生成 ``static-gateway/sites/<id>.conf``，组装主 Caddyfile 并 reload。
2. **builtin 模式**（兜底）：为每个启用的站点在 hostPort 上启动一个
   ``python -m http.server`` 子进程，``--directory`` 指向 ``public/``。

默认优先 Caddy；若环境中没有 caddy 可执行文件，自动降级到 builtin。
每个站点拥有独立 hostPort，``enable``/``disable`` 通过启停服务模拟开关。

对应 V1 设计说明第 6 节。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, NamedTuple, TypeVar

from local_webpage_access.admin_port import (
    LEGACY_ADMIN_PORT,
    admin_address,
    admin_base,
    ensure_admin_port,
    read_admin_port,
)
from local_webpage_access.atomic_io import atomic_write_bytes, atomic_write_text
from local_webpage_access.config import Config, tls_enabled
from local_webpage_access.daemon import pid_cmdline_contains
from local_webpage_access.errors import GatewayError
from local_webpage_access.file_lock import (
    ensure_lockable,
    release_exclusive,
    try_acquire_exclusive,
)
from local_webpage_access.caddy_logging import (
    redact_legacy_format_json,
    render_access_log_block,
    render_global_log_options,
)
from local_webpage_access.caddy_runtime import (
    save_caddy_runtime,
    snapshot_caddy_runtime,
)
from local_webpage_access.logging import get_logger, write_instance_log
from local_webpage_access.static_precompress import (
    inject_precompressed_directive,
    render_file_server_directives,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.probe import mark_probe_url, urlopen_direct

log = get_logger("gateway")

_HEALTH_TIMEOUT = 5
_START_WAIT = 8.0
_KILL_TIMEOUT = 10
_GATEWAY_MUTATION_TIMEOUT = 30.0
_gateway_mutation_thread_lock = threading.RLock()
_gateway_mutation_state = threading.local()
# CHK-280：已持配置锁（_gateway_mutation_lock）时 ensure_caddy_running 取启动锁
# 的等待上限——压到 1s 让「配置锁 ↔ 启动锁」的跨进程 ABBA 竞争退化为有界等待，
# 而非 5s 互卡（fail-safe 返回后由上层 reconcile/reload 自愈重试）。
_ENSURE_START_LOCK_MUTATION_TIMEOUT = 1.0
_T = TypeVar("_T")

# 从站点片段解析 :port / root（BUG-216 失败恢复用）
_SITE_PORT_RE = re.compile(r"^:(\d+)\s*\{", re.MULTILINE)
_SITE_ROOT_RE = re.compile(r"^\s*root\s+\*\s+(.+)$", re.MULTILINE)


@contextmanager
def _gateway_mutation_lock(workspace: Workspace) -> Iterator[None]:
    """串行化主 Caddyfile 的组装、写入、reload 与回滚（BUG-324）。"""
    with _gateway_mutation_thread_lock:
        depth = int(getattr(_gateway_mutation_state, "depth", 0))
        if depth:
            _gateway_mutation_state.depth = depth + 1
            try:
                yield
            finally:
                _gateway_mutation_state.depth = depth
            return
        path = workspace.run / "gateway-config.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        ensure_lockable(fd)
        deadline = time.monotonic() + _GATEWAY_MUTATION_TIMEOUT
        try:
            while True:
                try:
                    try_acquire_exclusive(fd)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise GatewayError("Caddy 配置锁等待超时")
                    time.sleep(0.05)
            _gateway_mutation_state.depth = 1
            yield
        finally:
            _gateway_mutation_state.depth = 0
            release_exclusive(fd)
            os.close(fd)


def _serialized_gateway_mutation(
    method: Callable[..., _T],
) -> Callable[..., _T]:
    @wraps(method)
    def wrapped(self: "StaticGateway", *args: Any, **kwargs: Any) -> _T:
        with _gateway_mutation_lock(self.ws):
            return method(self, *args, **kwargs)

    return wrapped


def _atomic_write_text(path: Path, content: str) -> None:
    """同目录临时文件 + ``os.replace``，避免主 Caddyfile 半写可见（BUG-324）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


# ---- Caddy master 生命周期（IMP-010 / BUG-069 / BUG-070）-------------------
# admin API 固定走 IPv4 loopback（macOS 上 localhost 常解析为 ::1，而 Caddy admin
# 仅监听 IPv4，见 BUG-068）。reload/start/stop 全部显式使用 127.0.0.1。
# BUG-783：admin 端口按工作区分配（admin_port.py，登记在 run/admin-port），
# 未分配的工作区回退 legacy :2019（模块常量仅作 legacy 默认值，调用方一律经
# StaticGateway 的实例方法取本工作区实际端口）。
_ADMIN_PROBE_TIMEOUT = 1.0
_ADMIN_STARTUP_WAIT = 5.0
# BUG-121：pytest 默认禁止触碰全局 admin :2019；Caddy 单测可设此环境变量放行。
_ENV_ALLOW_CADDY_ADMIN = "LWA_ALLOW_CADDY_ADMIN"
_CADDY_OP_TIMEOUT = 15
_CADDY_START_TIMEOUT = 20


def _bootstrap_config_text(admin_port: int | None = None) -> str:
    """仅保证 Caddy admin 在线的最小 bootstrap 配置（无任何站点；真实站点由 reload_all 注入）。

    不含 ``admin off``（BUG-014：首次加载后关闭 admin 会让后续 reload 全部失败）。
    BUG-783：分配了独立 admin 端口的工作区把 ``admin 127.0.0.1:<port>`` 写进全局
    选项块，保证冷启动 master 绑对端口；未分配时沿用 Caddy 默认 :2019。
    """
    lines = ["# lwa bootstrap：仅保证 Caddy admin 在线，真实站点由 reload_all 注入"]
    if admin_port is not None and admin_port != LEGACY_ADMIN_PORT:
        lines.append("{")
        lines.append(f"\tadmin 127.0.0.1:{admin_port}")
        lines.append("}")
    return "\n".join(lines) + "\n"


# ---- HTTPS 首版交付（2026-09-18 WBS W02/W08）--------------------------------


def caddy_data_root(workspace: Workspace) -> Path:
    """Caddy 数据目录（internal CA 归属工作区，D2）。

    master 由 LWA spawn 时注入 ``XDG_DATA_HOME=<run>/caddy-data``，Caddy 的
    数据目录即本路径——根证书、中间证书与私钥全部落在其 ``pki/`` 下，
    随 workspace 备份/迁移，权限 0700。
    """
    return workspace.run / "caddy-data" / "caddy"


def caddy_config_root(workspace: Workspace) -> Path:
    """Caddy 配置目录（autosave 状态，同样归属工作区）。"""
    return workspace.run / "caddy-config" / "caddy"


def caddy_root_cert_path(workspace: Workspace) -> Path:
    """Caddy internal CA 根证书路径（首次 ``tls internal`` 签发后生成）。"""
    return caddy_data_root(workspace) / "pki" / "authorities" / "local" / "root.crt"


def caddy_root_cert_fingerprint(workspace: Workspace) -> str | None:
    """根证书 SHA-256 指纹（hex，冒号分组）；证书缺失返回 None。

    供客户端安装时人工比对（防导出环节被替换）。
    """
    cert = caddy_root_cert_path(workspace)
    try:
        der = cert.read_bytes()
    except OSError:
        return None
    digest = hashlib.sha256(_pem_to_der(der)).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _pem_to_der(pem: bytes) -> bytes:
    """PEM → DER（指纹按 DER 计算，与 openssl x509 -fingerprint 口径一致）。"""
    begin = pem.find(b"-----BEGIN CERTIFICATE-----")
    end = pem.find(b"-----END CERTIFICATE-----")
    if begin == -1 or end == -1:
        return pem  # 已是 DER 或损坏——原样参与摘要，由上层呈现
    import base64

    b64 = b"".join(pem[begin + len(b"-----BEGIN CERTIFICATE-----") : end].split())
    try:
        return base64.b64decode(b64)
    except ValueError:
        return pem


def caddy_spawn_env(workspace: Workspace) -> dict[str, str]:
    """spawn Caddy master 的环境（D2：CA/状态归属工作区）。"""
    xdg_dirs = (
        caddy_data_root(workspace).parent,
        caddy_data_root(workspace),
        caddy_config_root(workspace).parent,
        caddy_config_root(workspace),
    )
    for path in xdg_dirs:
        path.mkdir(parents=True, exist_ok=True)
        try:
            path.chmod(0o700)  # CA 私钥所在目录链仅属主可访问
        except OSError:
            pass
    env = dict(os.environ)
    env["XDG_DATA_HOME"] = str(caddy_data_root(workspace).parent)
    env["XDG_CONFIG_HOME"] = str(caddy_config_root(workspace).parent)
    return env


def make_https_ssl_context(workspace: Workspace) -> ssl.SSLContext:
    """https 探活用的证书验证上下文（D7：错误证书必须拒绝）。

    系统信任库 + 工作区 Caddy internal CA 根证书——服务器本机对
    ``https://127.0.0.1:<tlsPort>`` 的探活同样走完整验证（IP SAN 覆盖回环）。
    """
    context = ssl.create_default_context()
    root = caddy_root_cert_path(workspace)
    if root.is_file():
        try:
            context.load_verify_locations(cafile=str(root))
        except ssl.SSLError as exc:
            log.warning("加载 LWA 根证书失败（%s）：%s", root, exc)
    return context


# ---- BUG-944：多地址 TLS 入口的单张多 SAN 证书 -------------------------------------
#
# certmagic 对**无 SNI** 连接按连接的本地地址选证书，而浏览器 / Python / curl 按 IP
# 字面量访问时不发 SNI。WSL NAT 下 Windows 局域网 IP 不是 guest 的本地地址：经
# portproxy 到达 guest 时本地地址只会是 guest 或回环，逐地址 ``tls internal`` 签出
# 的单 SAN 证书永远选不到 Windows IP 那张，客户端按 Windows IP 校验必失败。
# 这里改为用工作区 Caddy internal CA 的 root 直接签一张覆盖全部入口地址的叶证书
# 交给 Caddy（``tls <cert> <key>``）：无论按哪个本地地址选中，拿到的都覆盖 Windows IP。
# 直签 root 而不经 Caddy 的中间证书——中间证书默认 7 天轮换，叶证书若挂在旧中间
# 证书下会在轮换后链断。

_ENTRY_CERT_DAYS = 820  # ≤ 825：iOS 13+ / macOS 10.15+ 对 TLS 服务器证书有效期的上限
_ENTRY_CERT_RENEW_BEFORE = timedelta(days=400)  # 剩余不足时在下一次渲染重签
_ROOT_CERT_DAYS = 3650
_OPENSSL_TIMEOUT = 30
_ENTRY_LOCK_TIMEOUT = 30.0


class _OpensslError(RuntimeError):
    """openssl 不可用或执行失败——上层退回逐地址 ``tls internal``。"""


def _openssl_binary() -> str | None:
    return shutil.which("openssl")


def entry_tls_dir(workspace: Workspace) -> Path:
    """多 SAN 入口证书目录（``run/tls/entry/``，0700）。"""
    return workspace.run / "tls" / "entry"


def entry_tls_cert_paths(workspace: Workspace) -> tuple[Path, Path]:
    """返回 ``(cert.pem, key.pem)``；交给 Caddyfile ``tls <cert> <key>``。"""
    directory = entry_tls_dir(workspace)
    return directory / "cert.pem", directory / "key.pem"


def entry_tls_meta_path(workspace: Workspace) -> Path:
    """签发记录（SAN 集合、到期时间、所用 root 指纹），用于判断是否需要重签。"""
    return entry_tls_dir(workspace) / "meta.json"


def _run_openssl(binary: str, args: Sequence[str], *, cwd: Path) -> None:
    proc = subprocess.run(
        [binary, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_OPENSSL_TIMEOUT,
        cwd=str(cwd),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:400]
        raise _OpensslError(f"openssl {args[0]} 失败（exit={proc.returncode}）：{detail}")


def _chmod_quiet(path: Path, mode: int) -> None:
    try:
        path.chmod(mode)
    except OSError:
        pass


def _ensure_workspace_root_ca(workspace: Workspace, binary: str) -> Path:
    """返回 root.crt；root.crt / root.key 都缺时按 Caddy pki 布局自举。

    Caddy 的 pki 应用启动时若磁盘已有 root 就直接加载，因此自举的 root 会被后续
    ``tls internal`` 沿用，``lwa ca export`` 的指纹口径不变。只缺其一视为损坏，
    不覆盖——让上层退回 ``tls internal``，由人工处理。
    """
    root_crt = caddy_root_cert_path(workspace)
    root_key = root_crt.with_name("root.key")
    if root_crt.is_file() and root_key.is_file():
        return root_crt
    if root_crt.exists() or root_key.exists():
        raise _OpensslError(
            f"Caddy CA 不完整（{root_crt.parent}）：root.crt 与 root.key 须同时存在，不自动覆盖"
        )
    data_root = caddy_data_root(workspace)
    for directory in (data_root.parent, data_root, *reversed(root_crt.parents[:3])):
        directory.mkdir(parents=True, exist_ok=True)
        _chmod_quiet(directory, 0o700)
    with tempfile.TemporaryDirectory(dir=root_crt.parent) as tmp:
        work = Path(tmp)
        key_tmp, crt_tmp, cnf = work / "root.key", work / "root.crt", work / "root.cnf"
        cnf.write_text(
            "[req]\n"
            "distinguished_name = dn\n"
            "x509_extensions = v3_ca\n"
            "prompt = no\n"
            "[dn]\n"
            "CN = Local Webpage Access Root CA\n"
            "O = local-webpage-access\n"
            "[v3_ca]\n"
            "basicConstraints = critical, CA:TRUE\n"
            "keyUsage = critical, keyCertSign, cRLSign\n"
            "subjectKeyIdentifier = hash\n",
            encoding="utf-8",
        )
        _run_openssl(
            binary,
            ["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key_tmp)],
            cwd=work,
        )
        key_tmp.chmod(0o600)
        _run_openssl(
            binary,
            [
                "req",
                "-x509",
                "-new",
                "-sha256",
                "-key",
                str(key_tmp),
                "-days",
                str(_ROOT_CERT_DAYS),
                "-config",
                str(cnf),
                "-out",
                str(crt_tmp),
            ],
            cwd=work,
        )
        os.replace(key_tmp, root_key)
        os.replace(crt_tmp, root_crt)
    log.info("已自举工作区 TLS 根证书（Caddy 后续 tls internal 沿用同一 root）：%s", root_crt)
    return root_crt


def _entry_cert_current(workspace: Workspace, sans: Sequence[str], root_fp: str | None) -> bool:
    cert, key = entry_tls_cert_paths(workspace)
    meta = entry_tls_meta_path(workspace)
    if not (cert.is_file() and key.is_file() and meta.is_file()):
        return False
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        not_after = datetime.fromisoformat(str(data["notAfter"]))
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if sorted(data.get("sans") or []) != sorted(sans):
        return False
    if data.get("rootFingerprint") != root_fp:
        return False
    if not_after.tzinfo is None:
        not_after = not_after.replace(tzinfo=timezone.utc)
    return not_after - datetime.now(timezone.utc) >= _ENTRY_CERT_RENEW_BEFORE


_ENTRY_CERT_FILES = frozenset({"key.pem", "cert.pem", "meta.json"})
_ENTRY_CERT_JOURNAL = ".certificate-transaction.json"
_entry_tls_state = threading.local()


def _sync_entry_directory(directory: Path) -> None:
    """先持久化组内变更，再删除恢复日志作为提交点。"""
    if os.name == "nt":
        # Windows 不支持以普通文件描述符 fsync 目录；进程退出恢复仍依赖日志。
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _recover_entry_certificate_files(directory: Path) -> bool:
    """持签发锁调用；完整恢复旧一代，成功前不消耗日志，可反复重试。"""
    journal = directory / _ENTRY_CERT_JOURNAL
    try:
        record = json.loads(journal.read_bytes())
    except FileNotFoundError:
        return False
    except ValueError as exc:
        raise _OpensslError("入口证书恢复日志损坏，拒绝复用或覆盖证书") from exc
    originals: dict[str, tuple[bytes, int] | None] = {}
    try:
        if record["version"] != 1 or set(record["files"]) != _ENTRY_CERT_FILES:
            raise ValueError("unexpected certificate transaction")
        # 所有记录校验完毕后才开始修改，日志不能指定证书目录以外的路径。
        for name, previous in record["files"].items():
            if previous is None:
                originals[name] = None
            else:
                mode = previous["mode"]
                if not isinstance(mode, int) or not 0 <= mode <= 0o777:
                    raise ValueError("invalid certificate mode")
                originals[name] = (base64.b64decode(previous["data"], validate=True), mode)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise _OpensslError("入口证书恢复日志无效，拒绝复用或覆盖证书") from exc
    for name, previous in originals.items():
        destination = directory / name
        if previous is None:
            destination.unlink(missing_ok=True)
        else:
            content, mode = previous
            atomic_write_bytes(destination, content)
            destination.chmod(mode)
    _sync_entry_directory(directory)
    journal.unlink()
    _sync_entry_directory(directory)
    log.warning("已恢复中断的入口证书事务：%s", directory)
    return True


def _replace_entry_certificate_files(replacements: list[tuple[Path, Path]]) -> None:
    """持签发锁调用；删除持久化旧版本日志是三文件换入的唯一提交点。"""
    if not replacements:
        raise ValueError("入口证书替换集合不能为空")
    directory = replacements[0][1].parent
    if (
        len(replacements) != len(_ENTRY_CERT_FILES)
        or {destination.name for _, destination in replacements} != _ENTRY_CERT_FILES
        or any(destination.parent != directory for _, destination in replacements)
    ):
        raise ValueError("入口证书替换必须包含同目录的 key/cert/meta")
    _recover_entry_certificate_files(directory)
    originals = {}
    for source, destination in replacements:
        try:
            content = destination.read_bytes()
            mode = stat.S_IMODE(destination.stat().st_mode) & 0o777
            originals[destination.name] = {
                "data": base64.b64encode(content).decode("ascii"),
                "mode": mode,
            }
        except FileNotFoundError:
            originals[destination.name] = None
        # 新文件也须先落盘；只刷目录不足以保证证书内容持久化。
        # Windows 的 FlushFileBuffers 要求句柄具有写权限。
        with source.open("r+b") as handle:
            os.fsync(handle.fileno())
    journal = directory / _ENTRY_CERT_JOURNAL
    try:
        # 0600 日志自包含完整旧内容，签发临时目录被清理也不影响恢复。
        atomic_write_text(journal, json.dumps({"version": 1, "files": originals}))
        _sync_entry_directory(directory)
        for source, destination in replacements:
            os.replace(source, destination)
        _sync_entry_directory(directory)
        journal.unlink()
        _sync_entry_directory(directory)
    except BaseException:
        try:
            _recover_entry_certificate_files(directory)
        except BaseException as recovery_exc:
            # 恢复失败/再次中断仍留日志，下一次持锁重试，不能掩盖最初异常。
            log.error("恢复入口证书失败，保留事务日志：%s", recovery_exc)
        raise


def _sign_entry_leaf(
    workspace: Workspace, binary: str, root_crt: Path, sans: Sequence[str], root_fp: str | None
) -> None:
    root_key = root_crt.with_name("root.key")
    cert_path, key_path = entry_tls_cert_paths(workspace)
    directory = entry_tls_dir(workspace)
    directory.mkdir(parents=True, exist_ok=True)
    _chmod_quiet(directory, 0o700)
    issued_at = datetime.now(timezone.utc).replace(microsecond=0)
    not_after = issued_at + timedelta(days=_ENTRY_CERT_DAYS)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        work = Path(tmp)
        key_tmp, csr, crt_tmp = work / "key.pem", work / "entry.csr", work / "cert.pem"
        cnf, ext = work / "req.cnf", work / "ext.cnf"
        cnf.write_text(
            "[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = Local Webpage Access Gateway\n",
            encoding="utf-8",
        )
        ext.write_text(
            "[v3_leaf]\n"
            "basicConstraints = critical, CA:FALSE\n"
            "keyUsage = critical, digitalSignature\n"
            "extendedKeyUsage = serverAuth\n"
            "subjectKeyIdentifier = hash\n"
            "authorityKeyIdentifier = keyid\n"
            "subjectAltName = " + ", ".join(f"IP:{ip}" for ip in sans) + "\n",
            encoding="utf-8",
        )
        _run_openssl(
            binary,
            ["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key_tmp)],
            cwd=work,
        )
        key_tmp.chmod(0o600)
        _run_openssl(
            binary,
            ["req", "-new", "-key", str(key_tmp), "-config", str(cnf), "-out", str(csr)],
            cwd=work,
        )
        _run_openssl(
            binary,
            [
                "x509",
                "-req",
                "-sha256",
                "-in",
                str(csr),
                "-CA",
                str(root_crt),
                "-CAkey",
                str(root_key),
                "-set_serial",
                "0x" + secrets.token_hex(16),
                "-days",
                str(_ENTRY_CERT_DAYS),
                "-extfile",
                str(ext),
                "-extensions",
                "v3_leaf",
                "-out",
                str(crt_tmp),
            ],
            cwd=work,
        )
        meta_tmp = work / "meta.json"
        meta_tmp.write_text(
            json.dumps(
                {
                    "sans": sorted(sans),
                    "issuedAt": issued_at.isoformat(),
                    "notAfter": not_after.isoformat(),
                    "rootFingerprint": root_fp,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _replace_entry_certificate_files(
            [
                (key_tmp, key_path),
                (crt_tmp, cert_path),
                (meta_tmp, entry_tls_meta_path(workspace)),
            ]
        )


@contextmanager
def _entry_tls_lock(workspace: Workspace) -> Iterator[None]:
    """签发与 Caddy 读证书共用跨进程锁；同线程渲染/签发允许重入。"""
    directory = entry_tls_dir(workspace)
    identity = directory.resolve()
    held = getattr(_entry_tls_state, "held", frozenset())
    if identity in held:
        yield
        return
    directory.mkdir(parents=True, exist_ok=True)
    _chmod_quiet(directory, 0o700)
    fd = os.open(str(directory / ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        ensure_lockable(fd)
        deadline = time.monotonic() + _ENTRY_LOCK_TIMEOUT
        while True:
            try:
                try_acquire_exclusive(fd)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise _OpensslError("等待入口证书签发锁超时") from None
                time.sleep(0.05)
        _entry_tls_state.held = held | {identity}
        try:
            yield
        finally:
            _entry_tls_state.held = held
            release_exclusive(fd)
    finally:
        os.close(fd)


class EntryTlsMaterial(NamedTuple):
    cert: Path
    key: Path
    renewed: bool  # 本次调用是否重签（调用方据此 ``caddy reload --force``）


def ensure_entry_tls_cert(workspace: Workspace, sans: Sequence[str]) -> EntryTlsMaterial | None:
    """保证存在一张覆盖 ``sans`` 的入口证书。

    SAN 集合变化（guest IP 漂移）、root 指纹变化或剩余有效期不足时重签；其余情况
    复用。openssl 缺失或签发失败返回 ``None`` 并告警——调用方退回逐地址
    ``tls internal``，网关仍可启动，只是 BUG-944 的场景不被覆盖。
    """
    names = list(dict.fromkeys(sans))
    renewed = False
    try:
        with _entry_tls_lock(workspace):
            # 先恢复再读 meta，避免混合代文件被有效的旧 meta 误判为可复用。
            # 此步骤无需 openssl，工具缺失也不能留下已知的半提交状态。
            renewed = _recover_entry_certificate_files(entry_tls_dir(workspace))
            binary = _openssl_binary()
            if binary is None:
                log.warning(
                    "BUG-944：未找到 openssl，无法为多地址 TLS 入口签发多 SAN 证书，退回逐地址"
                    " tls internal——按 Windows 入口 IP 访问的无 SNI 客户端证书校验可能失败；"
                    "请安装 openssl 后执行 lwa gateway on 重新渲染",
                )
                return None
            root = _ensure_workspace_root_ca(workspace, binary)
            root_fp = caddy_root_cert_fingerprint(workspace)
            if not _entry_cert_current(workspace, names, root_fp):
                _sign_entry_leaf(workspace, binary, root, names, root_fp)
                renewed = True
                log.info("已签发多 SAN TLS 入口证书（%s）", ", ".join(names))
    except (_OpensslError, OSError, subprocess.TimeoutExpired) as exc:
        log.warning("BUG-944：签发多 SAN TLS 入口证书失败，退回逐地址 tls internal：%s", exc)
        return None
    cert, key = entry_tls_cert_paths(workspace)
    return EntryTlsMaterial(cert, key, renewed)


def _refuse_caddy_admin_in_pytest(action: str) -> None:
    """BUG-121：pytest 下默认拒绝真实 caddy reload/start，防止覆盖生产 :2019。"""
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if os.environ.get(_ENV_ALLOW_CADDY_ADMIN) == "1":
        return
    raise RuntimeError(
        f"BUG-121: pytest 禁止对生产 Caddy admin :2019 执行 {action}；"
        f"请使用 staticGateway=builtin，或设置 {_ENV_ALLOW_CADDY_ADMIN}=1"
    )


# builtin 模式回退用的 Caddy 配置模板（也用于 Caddy 模式渲染）
# {rate_limit_block} 占位符由 _rate_limit_directive 填充（IMP-005）；
# {bind_directive} 由 instanceBindHost 决定（W06：收敛时空，绑定时 bind <ip>）；
# {spa_fallback_block} 由 _spa_fallback_block 填充（BUG-861：仅前端 SPA 站点
# 注入 try_files 回退，纯静态站为空，保持缺失文件 404 语义）；
# 未启用限流时为空串，留下一行空行（Caddyfile 忽略）。
_FALLBACK_TEMPLATE = """\
# Local Webpage Access — Caddy 静态站点配置
# 由 lwa 自动生成，请勿手动编辑。
:{host_port} {{
{bind_directive}\troot * {root}
{spa_fallback_block}{file_server_block}\tencode gzip
{rate_limit_block}
\tlog {{
\t\toutput file {access_log} {{
\t\t\troll_size 10mb
\t\t\troll_keep 3
\t\t}}
\t\tformat filter {{
\t\t\twrap json
\t\t\tfields {{
\t\t\t\trequest>uri query {{
\t\t\t\t\tdelete token
\t\t\t\t}}
\t\t\t\trequest>headers>X-Lwa-Token delete
\t\t\t\trequest>headers>Referer delete
\t\t\t}}
\t\t}}
\t}}
}}
"""


def _spa_fallback_block(spa_fallback: bool) -> str:
    """BUG-861：SPA history 路由回退指令块（``try_files``）。

    仅前端构建形态（frontend-static）站点注入；纯静态站（folder 导入、无
    entry.build）返回空串，保持「缺失文件 → 404」语义不变（回退会把 miss
    变成 index.html 200，可能掩盖断链）。

    采用 ``{path} {path}/ /index.html`` 形态：``{path}/`` 保留目录 index
    行为（目录存在且含 index 文件时仍按目录服务），仅当路径既非文件、也非
    含 index 的目录时才回退 ``/index.html``——深链接刷新（如 ``/dashboard``）
    由前端路由接管，不破坏静态子目录站点。
    """
    if not spa_fallback:
        return ""
    return "\ttry_files {path} {path}/ /index.html\n"


def _inject_spa_fallback(content: str) -> str:
    """在无 ``{spa_fallback_block}`` 占位符的模板渲染结果里兜底注入回退指令。

    旧工作区 / 用户自定义模板不含该占位符，``str.format`` 会静默忽略多余
    参数；为保证 SPA 回退一定生效，在首个 ``file_server`` 指令行前注入。
    """
    lines = content.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.strip() == "file_server":
            indent = line[: len(line) - len(line.lstrip())]
            lines.insert(i, f"{indent}try_files {{path}} {{path}}/ /index.html\n")
            return "".join(lines)
    return content


def _caddy_quote(path: str) -> str:
    """对 Caddyfile 路径做安全引用（BUG-020）。

    Caddyfile 把空白作为参数分隔符，含空格的路径（Windows 用户目录常见）
    会被拆词导致 reload 失败。用反引号（Caddyfile 原始字符串）包裹最稳妥；
    路径本身含反引号时回退到双引号 + 转义。
    """
    if "`" in path:
        escaped = path.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return f"`{path}`"


def _read_text_optional(path: Path) -> str | None:
    """读取文本文件；不存在或读失败返回 ``None``。"""
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError:
        return None
    return None


def _unquote_caddy_path(token: str) -> str:
    """去掉 Caddyfile 路径的反引号或双引号包裹。"""
    token = token.strip()
    if len(token) >= 2 and token[0] == "`" and token[-1] == "`":
        return token[1:-1]
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        return token[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return token


def _caddy_bind_tokens(content: str) -> list[str]:
    """提取实际 ``bind`` 指令参数，支持行内块并忽略注释/heredoc 文本。"""
    # heredoc 内容不是 Caddy 指令，先剔除，避免伪造 bind 行绕过回环校验。
    sanitized = re.sub(r"(?ms)^\s*<<[-~]?([A-Za-z_][A-Za-z0-9_]*)\n.*?^\s*\1\s*$", "", content)
    tokens: list[str] = []
    for raw_line in sanitized.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        for match in re.finditer(r"(?:^|[;{]\s*|\s)bind\s+([^;{}\r\n]+)", line):
            for token in match.group(1).split():
                if token.startswith("#"):
                    break
                tokens.append(_unquote_caddy_path(token))
    return tokens


def _bind_token_is_loopback(token: str) -> bool:
    """判断 bind 参数是否只指向回环地址（拒绝通配/任意接口）。"""
    value = (token or "").strip()
    if value in ("127.0.0.1", "[::1]", "::1"):
        return True
    if value.startswith("127.0.0.1:"):
        return True
    if value.startswith("[::1]:"):
        return True
    return False


def _validate_new_model_bind(content: str, *, instance_id: str) -> None:
    """按 Caddyfile 指令解析最终 bind，而不是对整段文本做子串匹配。"""
    tokens = _caddy_bind_tokens(content)
    if not tokens:
        raise GatewayError(
            "渲染后的站点配置缺少回环 bind 指令，无法保证仅本机访问",
            instance_id=instance_id,
        )
    invalid = [token for token in tokens if not _bind_token_is_loopback(token)]
    if invalid:
        raise GatewayError(
            "渲染后的站点配置含非回环/通配 bind（"
            + "、".join(sorted(set(invalid))[:4])
            + "），新模型拒绝全网直连",
            instance_id=instance_id,
        )


def _parse_site_binding(site_conf: str) -> tuple[int | None, Path | None]:
    """从站点片段解析 ``:port`` 与 ``root *``（BUG-216 恢复 builtin 用）。"""
    port: int | None = None
    root: Path | None = None
    m_port = _SITE_PORT_RE.search(site_conf)
    if m_port:
        try:
            port = int(m_port.group(1))
        except ValueError:
            port = None
    m_root = _SITE_ROOT_RE.search(site_conf)
    if m_root:
        raw = _unquote_caddy_path(m_root.group(1))
        if raw:
            root = Path(raw)
    return port, root


class StaticGateway:
    """静态站点网关：管理多个静态 HTTP 服务。"""

    def __init__(self, workspace: Workspace, config: Config) -> None:
        self.ws = workspace
        self.config = config
        # builtin 子进程的 Popen 句柄：_kill_process 必须用它回收僵尸，
        # 否则 os.kill(pid, 0) 对已退出但未回收的子进程恒返回 True（BUG-045）。
        self._procs: dict[str, subprocess.Popen] = {}
        # IMP-005：Caddy rate_limit 模块能力探测缓存（None=未探测）。
        self._supports_rate_limit: bool | None = None
        # BUG-944：本次渲染是否重签了多 SAN 入口证书——证书文件变了而 Caddyfile 文本
        # 未变时 Caddy 会把 reload 当作「配置未变化」跳过，须 ``caddy reload --force``。
        self._entry_cert_renewed = False
        # W04 新模型：enable 过程中 manifest 尚未落盘时，把当前生成的静态站点
        # 覆盖项并入统一清单渲染，确保文件服务不会因时序丢失。
        self._visibility_site_overrides: dict[str, dict[str, Any]] = {}
        self._last_start_visibility_plan: Any = None

    # ---- 后端探测 -----------------------------------------------------------

    def detect_backend(self) -> str:
        """返回 ``"caddy"`` 或 ``"builtin"``，与状态层共用统一启动判定（BUG-1546）。

        仅 Full Profile（含持久 Full/ready 状态）禁止静默降级 builtin；新模型
        启用内部 HTTPS 时缺 Caddy 直接阻断。Default 关闭 TLS/旧模型缺 Caddy 时
        仍允许受限 builtin 预览，且由 :func:`resolve_static_bind` 强制回环。
        """
        from local_webpage_access.errors import GatewayError
        from local_webpage_access.visibility_runtime import decide_gateway_backend

        decision = decide_gateway_backend(
            self.config, workspace_root=self.ws.root
        )
        if decision.blocked:
            raise GatewayError(
                decision.blocked_reason or "网关后端被阻断",
            )
        if decision.fallback_to_builtin:
            log.warning(
                "配置 staticGateway=caddy 但未找到 caddy 可执行文件，%s",
                "新模型回退 builtin 仅提供本机回环静态预览"
                if getattr(self.config, "visibility", None) is not None
                else "降级 builtin",
            )
        return decision.allowed_backend or "builtin"

    # ---- IMP-005：频率限制能力探测与指令生成 ---------------------------------

    def supports_rate_limit(self) -> bool:
        """探测 Caddy 是否含 ``http.handlers.rate_limit`` 模块（IMP-005）。

        结果在 :class:`StaticGateway` 实例生命周期内缓存。非 Caddy 后端、
        ``caddy`` 不在 PATH、或探测超时/失败时返回 ``False``。
        """
        if self._supports_rate_limit is not None:
            return self._supports_rate_limit
        self._supports_rate_limit = self._probe_rate_limit_module()
        return self._supports_rate_limit

    def _probe_rate_limit_module(self) -> bool:
        """执行 ``caddy list-modules`` 查找 rate_limit handler。"""
        try:
            result = subprocess.run(
                ["caddy", "list-modules"],
                capture_output=True,
                timeout=10,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return False
        if result.returncode != 0:
            return False
        text = result.stdout.decode("utf-8", "replace")
        return "http.handlers.rate_limit" in text

    def _rate_limit_directive(self, site_id: str) -> str:
        """构造 Caddy ``rate_limit`` 指令文本（IMP-005）。

        返回适合直接插入站点块（缩进一级 = 一个制表符）的指令；未启用、
        builtin 后端、或能力不可用时返回空串。

        令牌桶语义：``events=burst``（桶容量 / 瞬时突发上限），
        ``window=burst/rps`` 秒（补充速率 = ``rps``/秒）。默认 ``rps=3, burst=6``
        → ``events 6`` / ``window 2s``，即平均 3 次/秒、瞬时最多 6 次。

        能力不可用（Caddy 未装 rate_limit 模块）时记 WARN，站点仍正常访问、
        仅限流不生效——绝不因限流配置让静态站点整体下线（IMP-005 风险约束）。
        """
        rl = self.config.staticRateLimit
        if not rl.enabled:
            return ""
        backend = self.detect_backend()
        if backend != "caddy":
            # builtin / nginx 等不支持 Caddy 指令；首次注入时提示一次
            log.info(
                "staticRateLimit 已启用，但当前静态后端为 %s，限流未生效"
                "（builtin 模式暂不支持，需在反向代理层补充）",
                backend,
            )
            return ""
        if not self.supports_rate_limit():
            log.warning(
                "staticRateLimit 已启用，但 Caddy 不含 http.handlers.rate_limit "
                "模块；站点保持可访问，限流未生效。建议安装 caddy-ratelimit 插件"
                "（如 github.com/mholt/caddy-ratelimit）后重启 Caddy。"
            )
            return ""
        rps = max(1, rl.rps)
        burst = max(1, rl.burst)
        events = burst
        window_s = burst / rps
        if window_s >= 1 and abs(window_s - round(window_s)) < 1e-9:
            window_str = f"{round(window_s)}s"
        else:
            window_str = f"{max(1, round(window_s * 1000))}ms"
        # zone 名不含连字符（Caddy 标识符惯例）
        zone = f"lwa_{site_id.replace('-', '_')}"
        # {remote_host} 是 Caddy 占位符，作为字面值插入；str.format 不会处理
        # 替换值中的花括号，因此安全。
        return (
            f"\trate_limit {{\n"
            f"\t\tzone {zone} {{\n"
            f"\t\t\tkey {{remote_host}}\n"
            f"\t\t\tevents {events}\n"
            f"\t\t\twindow {window_str}\n"
            f"\t\t}}\n"
            f"\t}}"
        )

    # ---- 站点配置路径 -------------------------------------------------------

    def site_config_path(self, instance_id: str) -> Path:
        return self.ws.app_gateway_config(instance_id)

    def main_config_path(self) -> Path:
        return self.ws.static_gateway / "Caddyfile"

    def _load_template(self) -> str:
        """读取 Caddy 站点模板，找不到时用内置兜底。"""
        candidates = [
            self.ws.templates / "static" / "caddy_site.conf.tpl",
        ]
        for path in candidates:
            if path.is_file():
                try:
                    return path.read_text(encoding="utf-8")
                except OSError:
                    continue
        return _FALLBACK_TEMPLATE

    def _render_site_config_content(
        self,
        instance_id: str,
        host_port: int,
        root: Path,
        *,
        spa_fallback: bool = False,
        precompressed: bool = False,
    ) -> tuple[str, bool]:
        """渲染站点配置但不落盘（W13.2 预检与正式写入共用）。"""
        template = self._load_template()
        from local_webpage_access.visibility_runtime import uses_visibility_model

        new_model = uses_visibility_model(self.config)
        if new_model and "{bind_directive}" not in template:
            raise GatewayError(
                "新模型要求自定义站点模板包含 {bind_directive} 占位符以保证仅回环监听",
                instance_id=instance_id,
            )
        # 评审-组3：用户改过的模板含多余 {} 时 str.format 抛裸异常，
        # 统一转 GatewayError 并带实例上下文
        try:
            content = template.format(
                host_port=host_port,
                bind_directive=self._site_bind_directive(),
                root=_caddy_quote(str(root).replace("\\", "/")),
                site_id=instance_id,
                rate_limit_block=self._rate_limit_directive(instance_id),
                spa_fallback_block=_spa_fallback_block(spa_fallback),
                file_server_block=render_file_server_directives(
                    precompressed=precompressed
                ),
                access_log=_caddy_quote(str(self.ws.logs / "static-access.log").replace("\\", "/")),
            )
        except (KeyError, ValueError, IndexError) as exc:
            raise GatewayError(
                f"站点模板渲染失败（检查模板占位符）：{exc}",
                instance_id=instance_id,
            ) from exc
        if new_model:
            _validate_new_model_bind(content, instance_id=instance_id)
        if spa_fallback and "try_files" not in content:
            content = _inject_spa_fallback(content)
        if precompressed:
            content = inject_precompressed_directive(content)
        content = redact_legacy_format_json(content)
        return content, new_model

    def generate_site_config(
        self,
        instance_id: str,
        host_port: int,
        root: Path,
        *,
        spa_fallback: bool = False,
        precompressed: bool = False,
    ) -> Path:
        """渲染并写入 ``static-gateway/sites/<id>.conf``（WBS-09.03）。

        ``spa_fallback=True``（BUG-861，前端 SPA 站点）时注入 ``try_files``
        history 路由回退；模板无 ``{spa_fallback_block}`` 占位符（旧工作区 /
        用户自定义模板）时兜底在 ``file_server`` 前注入。
        ``precompressed=True`` 时启用 ``file_server { precompressed br zstd gzip }``，
        保留 ``encode gzip`` 作为无侧车文件的动态兜底。
        """
        content, new_model = self._render_site_config_content(
            instance_id,
            host_port,
            root,
            spa_fallback=spa_fallback,
            precompressed=precompressed,
        )
        path = self.site_config_path(instance_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if new_model:
            self._visibility_site_overrides[instance_id] = {
                "listenHost": "127.0.0.1",
                "listenPort": int(host_port),
                "root": str(root),
                "spa_fallback": bool(spa_fallback),
                "precompressed": bool(precompressed),
            }
        log.info("已生成站点配置：%s", path)
        return path

    def _site_bind_directive(self) -> str:
        """W06：instanceBindHost 收敛时站点块显式 bind（否则通配全接口）。

        新模型强制回环并在模板缺少占位符时拒绝（W03.03）。
        """
        from local_webpage_access.visibility_runtime import (
            resolve_static_bind,
            uses_visibility_model,
        )

        if uses_visibility_model(self.config):
            try:
                bind = resolve_static_bind(self.config)
            except ValueError as exc:
                raise GatewayError(str(exc)) from exc
            return f"\tbind {bind}\n"
        bind = getattr(self.config, "instanceBindHost", "0.0.0.0") or "0.0.0.0"
        if bind in ("0.0.0.0", "::"):
            return ""
        return f"\tbind {bind}\n"

    def _migrate_legacy_log_configs(self) -> None:
        """旧模型冷启动前迁移残留 sites/aliases 中的未脱敏日志配置（BUG-1596）。

        主 Caddyfile 只 import 已有片段；若不迁移，历史站点在实例重新启用前会
        一直沿用旧 ``format json``/无 format 日志块。只重写确有变化的片段，
        已规范或新生成的配置保持不变（幂等）。
        """
        from local_webpage_access.visibility_runtime import uses_visibility_model

        if uses_visibility_model(self.config):
            return
        for folder in (self.ws.static_sites, self.ws.static_aliases):
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.conf")):
                try:
                    content = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                updated = redact_legacy_format_json(content)
                if updated == content:
                    continue
                backup_path = path.with_name(f"{path.name}.bak")
                if not backup_path.exists():
                    try:
                        atomic_write_text(backup_path, content)
                    except OSError as exc:
                        log.warning("旧站点日志迁移备份写入失败（%s）：%s", backup_path, exc)
                try:
                    atomic_write_text(path, updated)
                except OSError as exc:
                    log.warning("旧站点日志脱敏迁移写入失败（%s）：%s", path, exc)
                    continue
                log.info("已迁移旧 Caddy 站点日志脱敏配置：%s（备份：%s）", path, backup_path)

    def remove_site_config(self, instance_id: str) -> None:
        self._visibility_site_overrides.pop(instance_id, None)
        path = self.site_config_path(instance_id)
        if path.exists():
            path.unlink()

    # ---- IMP-006：路径别名路由片段 -----------------------------------------

    def generate_alias_config(
        self,
        instance_id: str,
        alias: str,
        host_port: int,
        *,
        runtime: str | None = None,
        spa_fallback: bool = False,
    ) -> Path:
        """渲染路径别名路由片段并写入 ``aliases/<id>.conf``（IMP-006）。

        渲染规则见 :meth:`render_alias_fragment`。
        """
        content = self.render_alias_fragment(
            instance_id, alias, host_port, runtime=runtime, spa_fallback=spa_fallback
        )
        path = self.ws.app_alias_config(instance_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        log.info("已生成路径别名路由：/%s/ → 127.0.0.1:%d", alias, host_port)
        return path

    def render_alias_fragment(
        self,
        instance_id: str,
        alias: str,
        host_port: int,
        *,
        runtime: str | None = None,
        spa_fallback: bool = False,
    ) -> str:
        """返回别名片段的目标内容（不落盘）。

        ``handle_path`` 去前缀；``handle /<alias>`` 无尾斜杠时 301 到 ``/<alias>/``。
        注意 ``redir`` 的首参若是路径，Caddy 会把它当成匹配器（CHK-373 N1），
        因此必须写成 ``redir * /<alias>/ permanent``。

           片段被主 Caddyfile 的统一入口块 ``import`` 进 ``:{staticGatewayPort}`` 站点。
           ``handle_path`` 自动去前缀——upstream 收到的是去掉 ``/<alias>`` 后的路径，
           避免应用看到 ``/alias/index.html`` 找不到资源；``handle /<alias>`` 处理
           无尾斜杠访问，301 到 ``/<alias>/``。

           alias slug 已由 :func:`paths.validate_path_alias` 校验为
           ``[a-z0-9-]+``，host_port 为 int，均可安全内插 Caddyfile。

        .. note:: SPA 绝对资源路径限制（IMP-006 / IMP-023 / IMP-055）

               ``handle_path`` 去掉 ``/<alias>`` 前缀后转发给 upstream，因此
               **相对路径资源**（``./assets/app.js``、``assets/logo.png``）能正确
               解析为 ``/<alias>/assets/...``。但**绝对路径资源**
               （``/assets/app.js``、以 ``/`` 开头的 ``src``/``href``）会绕过别名，
               直接打到统一入口根 ``/assets/...`` → 404（issue #21 前为空 200）。

               受影响的项目应在构建时设显式 base path（Vite ``--base=/<alias>/``）
               并让 Router/API 跟 ``BASE_URL``，或继续使用 hostPort 端口直达。
               设别名时若检出绝对路径资源会硬失败（IMP-023 / IMP-055）。

               .. deprecated:: IMP-055

                   ``spa_fallback=True`` 保留 BUG-465 全局 ``/assets`` 回退作为
                   **逃生舱**（多实例争抢 ``/assets``、管不住 ``/api`` 与 Router），
                   **默认关闭**，不作为长期通用方案。应用侧应按方案 B 改造。
        """
        from local_webpage_access.paths import validate_path_alias

        # 防御性校验：即使上游漏调 validate_path_alias，也拒绝注入 Caddy 指令
        validate_path_alias(alias)
        content = (
            f"# IMP-006 路径别名：/{alias}/ → 127.0.0.1:{host_port}"
            f"（实例 {instance_id}，handle_path 去前缀）\n"
            # issue #9：显式注入 X-Real-IP，读该头的应用可拿到真实客户端 IP；
            # X-Forwarded-For/Proto/Host 保持 Caddy reverse_proxy 默认注入行为。
            f"handle_path /{alias}/* {{\n"
            f"\treverse_proxy 127.0.0.1:{host_port} {{\n"
            f"\t\theader_up X-Real-IP {{remote_host}}\n"
            f"\t}}\n"
            f"}}\n"
            f"handle /{alias} {{\n"
            f"\tredir * /{alias}/ permanent\n"
            f"}}\n"
        )

        # IMP-055：默认关闭 BUG-465 SPA 资源回退（多实例争抢 /assets、管不住 /api）。
        # spa_fallback=True 保留逃生舱，需调用方显式传入。
        if spa_fallback:
            matcher = f"@{alias.replace('-', '_')}_spa_assets"
            content += (
                f"# BUG-465 SPA 绝对路径资源回退（逃生舱）：/assets/* /favicon.* -> {host_port}\n"
                f"{matcher} path /assets/* /favicon.ico /favicon.svg\n"
                f"handle {matcher} {{\n"
                f"\treverse_proxy 127.0.0.1:{host_port} {{\n"
                f"\t\theader_up X-Real-IP {{remote_host}}\n"
                f"\t}}\n"
                f"}}\n"
            )
        return content

    def remove_alias_config(self, instance_id: str) -> None:
        """删除实例的路径别名片段（IMP-006）。不存在时为空操作。"""
        path = self.ws.app_alias_config(instance_id)
        if path.exists():
            path.unlink()
            log.info("已删除路径别名路由：%s", instance_id)

    def cleanup_instance_routes(self, instance_id: str) -> None:
        """删除实例路径别名并同步主 Caddyfile（BUG-268 / IMP-041）。

        供任意 runtime 的 ``remove``/``purge`` 调用：容器 ``stop_container`` 不走
        :meth:`disable`，此前会残留 ``aliases/<id>.conf`` 与主配置 import → 502。
        无别名时为空操作；builtin 后端仅删磁盘片段（:meth:`_sync_main_config` 早退）。
        """
        self.remove_alias_config(instance_id)
        self._sync_main_config()

    # ---- enable / disable ---------------------------------------------------

    @_serialized_gateway_mutation
    def enable(
        self,
        instance_id: str,
        host_port: int,
        root: Path,
        *,
        wait_health: bool = True,
        alias: str | None = None,
        spa_fallback: bool = False,
        precompressed: bool = False,
    ) -> None:
        """启用静态站点（WBS-09.04/05/06/07 / W13.2）。

        先预检最终绑定/配置/别名渲染，再进入「停旧服务 → 写新配置 → 启动 →
        验证」同一事务范围；事务内任一步失败都恢复旧配置并尽量拉回旧 builtin。
        builtin 模式下日志句柄由上下文管理器托管，配置拒绝不会先停旧服务。
        """
        root = Path(root)
        if not root.is_dir():
            raise GatewayError(
                f"静态根目录不存在：{root}",
                instance_id=instance_id,
                root=str(root),
            )

        # ---- 预检：不写文件、不停止旧服务 ----
        backend = self.detect_backend()
        from local_webpage_access.visibility_runtime import (
            resolve_static_bind,
            uses_visibility_model,
        )

        if backend == "builtin":
            from local_webpage_access.visibility_runtime import assert_builtin_preview_allowed

            try:
                assert_builtin_preview_allowed(self.config, alias=alias)
            except ValueError as exc:
                raise GatewayError(str(exc), instance_id=instance_id) from exc
            if uses_visibility_model(self.config):
                try:
                    resolve_static_bind(self.config, backend="builtin")
                except ValueError as exc:
                    raise GatewayError(str(exc), instance_id=instance_id) from exc

        new_model = uses_visibility_model(self.config)
        preflight_content: str | None = None
        preflight_alias: str | None = None
        if backend == "caddy" and new_model:
            # 可见范围模型：在停止旧服务前先按候选覆盖编译路由清单，配置/
            # 授权/绑定冲突在此拒绝，不影响仍存活的旧服务。
            try:
                from local_webpage_access.visibility_gateway_adapter import (
                    StaticVisibilityGateway,
                )

                adapter = StaticVisibilityGateway(self.ws, self.config)
                adapter._compile_latest_workspace(  # noqa: SLF001
                    local_static_overrides={
                        instance_id: {
                            "listenHost": "127.0.0.1",
                            "listenPort": int(host_port),
                            "root": str(root),
                            "spa_fallback": spa_fallback,
                            "precompressed": precompressed,
                        }
                    }
                )
            except GatewayError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise GatewayError(
                    f"可见范围路由预检失败：{exc}",
                    instance_id=instance_id,
                ) from exc
        else:
            # 旧模型（含 builtin）：先纯渲染站点/别名配置，任何非法模板或
            # 绑定在停服/落盘前返回具体错误。
            preflight_content, _ = self._render_site_config_content(
                instance_id,
                host_port,
                root,
                spa_fallback=spa_fallback,
                precompressed=precompressed,
            )
            if alias is not None and backend == "caddy":
                preflight_alias = self.render_alias_fragment(
                    instance_id, alias, host_port
                )

        site_path = self.site_config_path(instance_id)
        alias_path = self.ws.app_alias_config(instance_id)
        prev_site = _read_text_optional(site_path)
        prev_alias = _read_text_optional(alias_path)
        prev_port, prev_root = _parse_site_binding(prev_site) if prev_site else (None, None)

        # ---- 事务范围：停服、配置写入、启动、验证、失败恢复 ----
        stopped_builtin = False
        try:
            # BUG-070：清理切换 builtin↔caddy 或上次崩溃遗留的死 pid，避免状态误判。
            self._clear_stale_static_pid(instance_id)
            # G3：启用新服务前先停掉残留存活的 builtin，避免同端口双开。
            stopped_builtin = self._stop_live_builtin_if_any(instance_id)

            if backend == "caddy" and new_model:
                # 首次启动时 manifest 尚未提交新端口。只向本次核实提交候选值，
                # 不生成旧模型片段，也不在失败后用未核实的配置覆盖适配器回滚。
                self._sync_visibility_routes({
                    instance_id: {
                        "listenHost": "127.0.0.1",
                        "listenPort": int(host_port),
                        "root": str(root),
                        "spa_fallback": spa_fallback,
                        "precompressed": precompressed,
                    }
                })
            else:
                site_path.parent.mkdir(parents=True, exist_ok=True)
                # 预检已渲染同一内容（确定性），此处写盘不重复做模板失败路径。
                assert preflight_content is not None
                site_path.write_text(preflight_content, encoding="utf-8")
                if new_model:
                    self._visibility_site_overrides[instance_id] = {
                        "listenHost": "127.0.0.1",
                        "listenPort": int(host_port),
                        "root": str(root),
                        "spa_fallback": bool(spa_fallback),
                        "precompressed": bool(precompressed),
                    }
                # IMP-006：别名片段仅在 Caddy 模式下生成；builtin 多端口模式无统一入口。
                if alias is not None and backend == "caddy":
                    alias_path.parent.mkdir(parents=True, exist_ok=True)
                    assert preflight_alias is not None
                    alias_path.write_text(preflight_alias, encoding="utf-8")
                    log.info("已生成路径别名路由：/%s/ → 127.0.0.1:%d", alias, host_port)
                elif alias is not None:
                    log.warning(
                        "实例 %s 配置了路径别名 %s，但当前静态后端为 %s，别名入口未启用"
                        "（builtin 模式暂不支持，仅通过端口 %d 访问）",
                        instance_id,
                        alias,
                        backend,
                        host_port,
                    )

                if backend == "builtin":
                    if spa_fallback:
                        self._start_builtin(instance_id, host_port, root, spa_fallback=True)
                    else:
                        self._start_builtin(instance_id, host_port, root)
                    if wait_health and not self._wait_until_healthy(host_port, instance_id=instance_id):
                        raise GatewayError(
                            f"静态站点启动后健康检查失败（端口 {host_port}）",
                            instance_id=instance_id,
                            host_port=host_port,
                        )
                else:
                    self.reload_all()
        except Exception:
            self._restore_after_enable_failure(
                instance_id,
                backend=backend,
                prev_site=prev_site,
                prev_alias=prev_alias,
                restore_builtin=stopped_builtin,
                prev_port=prev_port,
                prev_root=prev_root,
            )
            raise
        log.info("静态站点已启用：%s（%s，端口 %d）", instance_id, backend, host_port)

    def _restore_after_enable_failure(
        self,
        instance_id: str,
        *,
        backend: str,
        prev_site: str | None,
        prev_alias: str | None,
        restore_builtin: bool,
        prev_port: int | None,
        prev_root: Path | None,
    ) -> None:
        """enable 失败后恢复旧站点/别名配置，并尽量拉回旧 builtin（BUG-216）。"""
        site_path = self.site_config_path(instance_id)
        alias_path = self.ws.app_alias_config(instance_id)
        self._visibility_site_overrides.pop(instance_id, None)
        try:
            if backend == "builtin":
                # 停掉本轮可能已拉起的半成品进程
                self._stop_builtin(instance_id)

            if prev_site is not None:
                site_path.parent.mkdir(parents=True, exist_ok=True)
                site_path.write_text(prev_site, encoding="utf-8")
            else:
                self.remove_site_config(instance_id)

            if prev_alias is not None:
                alias_path.parent.mkdir(parents=True, exist_ok=True)
                alias_path.write_text(prev_alias, encoding="utf-8")
            else:
                self.remove_alias_config(instance_id)

            if backend == "caddy":
                # 新模型由外层 _enable_static 恢复权威 manifest 后再统一撤回
                # 候选路由；此处若按尚未恢复的磁盘 manifest 再同步一次，会把
                # 即将撤回的候选路由短暂重新应用。
                from local_webpage_access.visibility_runtime import uses_visibility_model

                if not uses_visibility_model(self.config):
                    # BUG-069：按磁盘实际文件重组，杜绝悬空 import；再 best-effort reload
                    self._sync_main_config()
                try:
                    if prev_site is not None:
                        self.reload_all()
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "恢复实例 %s 旧 Caddy 配置后 reload 失败（忽略）：%s",
                        instance_id,
                        exc,
                    )
            if restore_builtin and prev_port is not None and prev_root is not None:
                if prev_root.is_dir():
                    try:
                        prev_spa = bool(prev_site and "try_files" in prev_site)
                        if prev_spa:
                            self._start_builtin(
                                instance_id, prev_port, prev_root, spa_fallback=True
                            )
                        else:
                            self._start_builtin(instance_id, prev_port, prev_root)
                        log.info(
                            "已恢复实例 %s 旧 builtin（port=%d root=%s）",
                            instance_id,
                            prev_port,
                            prev_root,
                        )
                    except Exception as exc:  # noqa: BLE001
                        log.error(
                            "恢复实例 %s 旧 builtin 失败，状态待人工恢复（忽略以保留原始错误）：%s",
                            instance_id,
                            exc,
                        )
                else:
                    log.warning(
                        "实例 %s 旧 root 不存在，无法恢复 builtin：%s",
                        instance_id,
                        prev_root,
                    )
        except Exception:  # noqa: BLE001 — 恢复失败不掩盖原始 enable 异常
            log.exception("实例 %s enable 失败后的配置恢复又出错", instance_id)

    @_serialized_gateway_mutation
    def disable(self, instance_id: str) -> None:
        """禁用静态站点（WBS-09.07）。

        IMP-006：同时清理路径别名片段。BUG-069：Caddy 模式下删片段后用
        :meth:`_sync_main_config` 按磁盘实际文件重组主 Caddyfile（而非回滚到
        可能含悬空 import 的旧版本），保证主配置永不 import 已删文件。
        BUG-070：清理可能残留的 builtin 静态服务 pid。
        """
        backend = self.detect_backend()
        if backend == "builtin":
            self._stop_builtin(instance_id)
        # 两种后端都删除站点配置与别名片段
        self.remove_site_config(instance_id)
        self.remove_alias_config(instance_id)
        if backend == "caddy":
            # BUG-069：删片段后无条件按磁盘实际文件重组主 Caddyfile。
            self._sync_main_config()
        # BUG-070：清理切换后端或崩溃遗留的死 pid
        self._clear_stale_static_pid(instance_id)
        log.info("静态站点已禁用：%s", instance_id)

    def applied_route_plan(self):
        """读取 apply state 中已核实并实际加载到网关的 ``RoutePlan``。

        ``visibility-routes.json`` 只是期望/取证清单（别名只刷新清单而不应用
        网关的路径也会改写它），不能证明 Caddy 已加载。仅在
        ``visibility-gateway-state.json`` 未阻断复用、状态为 ``verified`` 或
        安全回滚后的 ``rolled_back``、``applied_plan`` 可解析且 ``applied_digest``
        与计划摘要一致时才认可。
        """
        from local_webpage_access.visibility_apply import read_apply_state
        from local_webpage_access.visibility_routes import RoutePlan

        state = read_apply_state(self.ws)
        if not isinstance(state, dict):
            return None
        if state.get("block_reuse") or state.get("status") not in ("verified", "rolled_back"):
            return None
        raw_plan = state.get("applied_plan")
        if not isinstance(raw_plan, dict):
            return None
        try:
            plan = RoutePlan.from_dict(raw_plan)
        except Exception:  # noqa: BLE001 — 状态文件结构损坏时按未应用处理
            return None
        applied_digest = state.get("applied_digest")
        if not isinstance(applied_digest, str) or applied_digest != plan.digest():
            return None
        return plan

    def has_static_route(self, instance_id: str, port: int | None = None) -> bool:
        """仅认可 apply state 已实际加载配置中指向本实例 public 目录的回环站点。"""
        plan = self.applied_route_plan()
        if plan is None:
            return False
        return any(
            r.instance_id == instance_id and r.scope == "local" and r.serve == "static"
            and r.listen_host == "127.0.0.1" and (port is None or r.listen_port == port)
            and r.root == str(self.ws.app_public(instance_id))
            for r in plan.routes
        )

    def is_enabled(self, instance_id: str) -> bool:
        """站点是否处于启用状态。

        * builtin：per-instance pid（``run/static-<id>.pid``）存活；
        * 统一路由 Caddy：按已应用清单识别本机站点。
        * 旧模型 Caddy：站点配置文件 ``sites/<id>.conf`` 存在——Caddy 由 master 统一服务，
          无 per-instance 进程/pid，此前仅查 pid 致 Caddy 静态站点恒判未启用
          （BUG-078：在线改路径别名因此被跳过 reload）。
        """
        if self.detect_backend() == "caddy":
            from local_webpage_access.visibility_apply import state_path
            from local_webpage_access.visibility_runtime import uses_visibility_model

            if uses_visibility_model(self.config):
                # 首次迁移前可能只有旧片段。已建立统一路由清单或应用状态后不再以旧片段推断运行态。
                if (
                    (self.ws.static_gateway / "visibility-routes.json").is_file()
                    or state_path(self.ws).is_file()
                ):
                    return self.has_static_route(instance_id)
            return self.site_config_path(instance_id).is_file()
        pid = self._read_pid(instance_id)
        if pid is None:
            return False
        return self._pid_alive(pid)

    # ---- 健康检查 -----------------------------------------------------------

    def health_check(
        self,
        host_port: int,
        *,
        timeout: float = _HEALTH_TIMEOUT,
        path: str = "/",
        scheme: str = "http",
        ssl_context: Any = None,
    ) -> bool:
        """HTTP(S) GET ``path`` 检查站点是否在服务（WBS-09.08）。

        默认探 ``/``；别名统一入口端口的根路径不提供服务（仅 ``/<alias>/``
        有路由），探测入口时应传 ``path="/<alias>/"``（BUG-080）。
        TLS 入口（gatewayTls=internal）由调用方传 ``scheme="https"`` 与
        证书验证上下文（实例直连口保持明文回环，默认 http 不变）。
        """
        url = mark_probe_url(f"{scheme}://127.0.0.1:{host_port}{path}")
        try:
            resp = urlopen_direct(url, timeout=timeout, ssl_context=ssl_context)
            return 200 <= resp.status < 400
        except Exception:  # noqa: BLE001
            return False

    def _wait_until_healthy(
        self,
        host_port: int,
        *,
        timeout: float | None = None,
        instance_id: str | None = None,
    ) -> bool:
        """启动后轮询健康检查（BUG-045）。

        ``subprocess.Popen`` 返回时 ``http.server`` 已 fork 但仍在导入 / 绑定
        端口，立即一次性探测会偶发失败并触发误回滚。若子进程已提前退出则
        立即返回 False，不白等整个超时窗口。
        """
        wait = _START_WAIT if timeout is None else timeout
        deadline = time.monotonic() + wait
        while True:
            if self.health_check(host_port):
                return True
            if instance_id is not None:
                proc = self._procs.get(instance_id)
                if proc is not None and proc.poll() is not None:
                    return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    # ---- Caddy reload + 回滚 ------------------------------------------------

    @_serialized_gateway_mutation
    def reload_all(self) -> None:
        """组装主 Caddyfile 并 reload（WBS-09.05/06；BUG-069 / IMP-010 修复）。

        builtin 模式下为空操作。Caddy 模式下：

        1. :meth:`ensure_caddy_running`：admin :2019 不在线则 ``caddy start`` 拉起（IMP-010/0.3）；
        2. 组装新主配置并写盘；
        3. ``caddy reload``，失败时自愈（再 ensure + reload 一次，IMP-010/0.4）；
        4. 仍失败则回滚主 Caddyfile 到上一份并抛 :class:`GatewayError`。

        本方法仅在**新增内容**（enable）路径调用；**删除**片段后的主配置重组请用
        :meth:`_sync_main_config`——后者无条件按磁盘实际文件重写，杜绝主 Caddyfile
        import 已删文件的悬空 import（BUG-069）。
        """
        if self.detect_backend() != "caddy":
            return

        from local_webpage_access.visibility_runtime import uses_visibility_model

        if uses_visibility_model(self.config):
            self._sync_visibility_routes(self._visibility_site_overrides or None)
            return

        # BUG-783：reload 前先确保本工作区已分配独立 admin 端口——后续 _admin_alive /
        # caddy reload --address / 主 Caddyfile 的 admin 指令都以分配端口为准，
        # 从根上避免把配置推进共享 :2019 上"谁在听"的 master。
        ensure_admin_port(self.ws)

        access = self.verify_workspace_caddy_access()
        if access:
            raise GatewayError(
                f"工作区 Caddy 路径不可访问（{access}），禁止 reload",
                detail=access,
            )

        # IMP-033：admin 已在线时必须确认归属本工作区，禁止误操外部/系统 Caddy。
        if self._admin_alive():
            owner = self.inspect_caddy_owner()
            if owner.get("owner") != "lwa_service_user" or not owner.get("workspace_match"):
                raise GatewayError(
                    "Caddy master 所有权不匹配，禁止 reload",
                    detail=(
                        f"owner={owner.get('owner')} "
                        f"user={owner.get('process_user')} "
                        f"pid={owner.get('pid')}"
                    ),
                )
        else:
            # admin 不在线：尽力拉起；失败后仍走 reload，由下方统一报「reload 失败」
            self.ensure_caddy_running()

        main = self.main_config_path()
        main.parent.mkdir(parents=True, exist_ok=True)
        previous = main.read_text(encoding="utf-8") if main.exists() else None
        self._migrate_legacy_log_configs()
        new_content = self._assemble_main_config()

        if previous is not None:
            backup = main.with_suffix(".bak")
            _atomic_write_text(backup, previous)
        _atomic_write_text(main, new_content)

        ok, stderr = self._reload_with_self_heal()
        if ok:
            return
        # reload 失败：回滚主 Caddyfile
        if previous is not None:
            _atomic_write_text(main, previous)
            self._reload_once()  # 尽力把旧配置 reload 回去（忽略结果）
        else:
            # 首次生成即失败：删除坏配置，避免残留非法 Caddyfile 影响后续 reload（BUG-007）
            try:
                main.unlink()
            except OSError:
                pass
        raise GatewayError("Caddy reload 失败", stderr=stderr)

    def _reload_once(self) -> tuple[bool, str]:
        """执行一次 ``caddy reload``，返回 (是否成功, stderr 文本)。"""
        try:
            _refuse_caddy_admin_in_pytest("reload")
        except RuntimeError as exc:
            # BUG-131：reload 属于可软失败路径，交给 _sync_main_config 记 WARN；
            # caddy_start 仍直接拒绝，避免测试触碰生产 admin。
            return False, str(exc)
        try:
            with _entry_tls_lock(self.ws):
                if _recover_entry_certificate_files(entry_tls_dir(self.ws)):
                    self._entry_cert_renewed = True
                return self._reload_once_with_entry_tls_locked()
        except (_OpensslError, OSError) as exc:
            return False, f"入口证书恢复失败，取消 Caddy reload：{exc}"

    def _reload_once_with_entry_tls_locked(self) -> tuple[bool, str]:
        cmd = [
            "caddy",
            "reload",
            "--config",
            str(self.main_config_path()),
            "--adapter",
            "caddyfile",
            # macOS 上 localhost 常解析为 ::1，而 Caddy admin 仅监听 IPv4 loopback（BUG-068）
            # BUG-783：reload 目标为本工作区分配的 admin 端口（POST /load 归属保护）
            "--address",
            admin_address(self.ws),
        ]
        if self._entry_cert_renewed:
            # BUG-944：只有证书文件变了、Caddyfile 文本未变时 Caddy 会判「配置未变化」
            # 而跳过 reload，继续用内存里的旧证书；--force 让它重新读文件。
            cmd.append("--force")
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=_CADDY_OP_TIMEOUT)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            return False, str(exc)
        return result.returncode == 0, result.stderr.decode("utf-8", "replace")

    def _reload_with_self_heal(self) -> tuple[bool, str]:
        """reload 主配置；失败时探测 admin 并 (re)start 后再 reload 一次（IMP-010/0.4）。

        master 在 reload 间隙退出会让 ``caddy reload`` 报错；此时先
        :meth:`ensure_caddy_running` 拉起 master 再 reload 一次。仍失败才放弃。
        """
        ok, stderr = self._reload_once()
        if ok:
            return True, ""
        # BUG-131：pytest 防护拒绝触碰生产 admin 时不要自愈拉起 caddy_start。
        if "BUG-121" in stderr:
            return False, stderr
        log.warning(
            "caddy reload 失败，尝试自愈（ensure_caddy_running + reload）：%s",
            stderr.strip(),
        )
        if self.ensure_caddy_running():
            ok2, stderr2 = self._reload_once()
            if ok2:
                return True, ""
            return False, stderr2
        return False, stderr

    @_serialized_gateway_mutation
    def write_main_config(self) -> None:
        """按磁盘 site/alias 片段组装主 Caddyfile 并原子落盘（BUG-420）。

        只写盘，不 reload、不 self-heal、不启动 Caddy。供 ``start_gateway`` 在
        ``caddy_start`` 前调用，避免冷启动信任迁移前残留的旧绝对路径；
        :meth:`_sync_main_config` 复用本方法后再 reload。
        """
        if self.detect_backend() != "caddy":
            return
        self._migrate_legacy_log_configs()
        main = self.main_config_path()
        main.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(main, self._assemble_main_config())

    @_serialized_gateway_mutation
    def _sync_main_config(self) -> None:
        """按磁盘实际存在的 site/alias 片段重组主 Caddyfile 并尽力 reload（BUG-069）。

        在 :meth:`enable` 失败回滚或 :meth:`disable` 删除片段后调用。
        经 :meth:`write_main_config` **无条件写回**（不回滚到可能含悬空 import
        的旧版本），保证主 Caddyfile 永不 import 已删文件。
        reload 失败在旧模型仅记 WARN：配置已正确落盘，下次 ``caddy start``/reload 会加载它。
        新模型改走统一清单适配器并核实运行态，失败直接抛出，不能伪报撤回成功。

        BUG-783（S2 审计 P1-3）：本路径与 :meth:`reload_all` 同受独立端口分配与
        归属保护——先 ``ensure_admin_port``（组装结果随之渲染 ``admin`` 指令、
        reload 目标改为本工作区端口），admin 在线但不归本工作区时跳过 reload 只
        记 WARN（磁盘配置已正确，由下次归属可证的 start/reload 加载），未分配到
        独立端口同样只写盘不 reload——绝不把重组结果推给共享 :2019 上"谁在听"。
        """
        if self.detect_backend() != "caddy":
            return
        from local_webpage_access.visibility_runtime import uses_visibility_model

        if uses_visibility_model(self.config):
            self._sync_visibility_routes()
            return
        try:
            ensure_admin_port(self.ws)
        except Exception as exc:  # noqa: BLE001 — 清理路径不得被分配失败阻断：写盘照常，仅跳过 reload
            self.write_main_config()
            log.warning(
                "无法分配独立 admin 端口，已写盘但跳过 reload（不触碰共享 :%d）：%s",
                LEGACY_ADMIN_PORT,
                exc,
            )
            return
        self.write_main_config()
        if self._admin_alive():
            owner = self.inspect_caddy_owner()
            if owner.get("owner") != "lwa_service_user" or not owner.get("workspace_match"):
                log.warning(
                    "Caddy master 所有权不匹配，跳过本次 reload（主 Caddyfile 已落盘，"
                    "下次归属可证的 start/reload 会加载）：owner=%s pid=%s",
                    owner.get("owner"),
                    owner.get("pid"),
                )
                return
        ok, stderr = self._reload_with_self_heal()
        if not ok:
            log.warning(
                "主 Caddyfile 已按磁盘实际文件重组，但 reload 暂未成功：%s",
                stderr.strip(),
            )

    def _sync_visibility_routes(
        self, overrides: dict[str, dict[str, Any]] | None = None
    ) -> None:
        from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
        from local_webpage_access.visibility_policy import VisibilityPolicyError

        adapter = StaticVisibilityGateway(self.ws, self.config)
        try:
            result = (
                adapter.sync_workspace_routes(local_static_overrides=overrides)
                if overrides else adapter.sync_workspace_routes()
            )
        except GatewayError:
            raise
        except VisibilityPolicyError as exc:
            # 适配层异常继承 ValueError 而非 LwaError：在网关边界统一转换为
            # GatewayError，保留阶段/回滚诊断，避免仅捕获 GatewayError/LwaError
            # 的调用方漏接异常或向用户输出 traceback。
            raise GatewayError(
                str(exc),
                stage=getattr(exc, "stage", None),
                detail=getattr(exc, "detail", None),
                rolled_back=getattr(exc, "rolled_back", None),
                diagnostics=getattr(exc, "diagnostics", None),
            ) from exc
        if not result.get("ok") or result.get("status") != "verified":
            raise GatewayError(f"可见范围路由同步未通过核实：{result}")

    def reapply_visibility_routes(self) -> None:
        """按当前权威状态（manifest/registry）重新应用统一路由并核实。

        供静态启用失败回滚在恢复实例状态后撤回本轮候选路由；builtin / 旧模型
        无统一路由清单时为空操作。
        """
        from local_webpage_access.visibility_runtime import uses_visibility_model

        if self.detect_backend() != "caddy" or not uses_visibility_model(self.config):
            return
        self._sync_visibility_routes()

    def _refresh_disk_config(self) -> Config:
        """冷启动/编译前刷新磁盘最新配置，避免旧内存对象复用已撤回授权（BUG-1701）。"""
        cfg_path = getattr(self.ws, "config_path", None)
        if cfg_path is not None and Path(cfg_path).is_file():
            from local_webpage_access.config import load_config

            fresh = load_config(self.ws)
            self.config = fresh
            return fresh
        return self.config

    def _compile_visibility_plan(self):
        """按当前磁盘最新配置/身份/授权/证据编译确定性路由清单，并过滤待撤回候选。"""
        from local_webpage_access.errors import GatewayError
        from local_webpage_access.visibility_gateway_adapter import (
            filter_pending_candidate_routes,
        )
        from local_webpage_access.visibility_routes import (
            compile_workspace_routes_from_state,
        )

        fresh_config = self._refresh_disk_config()
        if self.ws.db_path.is_file():
            from local_webpage_access.registry import Registry

            reg = Registry(self.ws.db_path)
            try:
                reg.open()
                compiled = compile_workspace_routes_from_state(
                    self.ws,
                    fresh_config,
                    reg,
                    local_static_overrides=self._visibility_site_overrides,
                )
                return filter_pending_candidate_routes(
                    self.ws,
                    compiled,
                    local_static_overrides=self._visibility_site_overrides or None,
                )
            except Exception as exc:  # noqa: BLE001 — 编译失败必须阻断，不能静默降级为空清单
                raise GatewayError(f"编译可见范围路由清单失败：{exc}") from exc
            finally:
                reg.close()
        if self._visibility_site_overrides:
            # 极少数首次启用尚未建库场景：至少保留当前内存中的静态站点。
            from local_webpage_access.visibility_routes import compile_workspace_plan

            apps = [
                {
                    "instance_id": iid,
                    "host_port": int(info.get("listenPort") or 0),
                    "local_static": dict(info),
                }
                for iid, info in sorted(self._visibility_site_overrides.items())
            ]
            try:
                compiled = compile_workspace_plan(str(self.ws.root), apps=apps)
                return filter_pending_candidate_routes(
                    self.ws,
                    compiled,
                    local_static_overrides=self._visibility_site_overrides or None,
                )
            except Exception as exc:  # noqa: BLE001
                raise GatewayError(f"编译静态站点清单失败：{exc}") from exc
        from local_webpage_access.visibility_routes import RoutePlan

        return RoutePlan(workspace_id=str(self.ws.root), routes=())

    def _render_visibility_config(self, plan: Any) -> str:
        from local_webpage_access.visibility_routes import render_plan_config

        options: list[str] = []
        if tls_enabled(self.config):
            options.extend(["auto_https disable_redirects", "skip_install_trust"])
        admin_port = read_admin_port(self.ws) or LEGACY_ADMIN_PORT
        access_log = self.ws.logs / "static-access.log"
        access_log.parent.mkdir(parents=True, exist_ok=True)
        rate_limit_supported = None
        rl = getattr(self.config, "staticRateLimit", None)
        rl_enabled = bool(
            rl.get("enabled") if isinstance(rl, dict) else getattr(rl, "enabled", False)
        )
        if rl_enabled:
            try:
                rate_limit_supported = bool(self.supports_rate_limit())
            except Exception:  # noqa: BLE001
                rate_limit_supported = False
        return render_plan_config(
            plan,
            admin_port=admin_port,
            access_log=access_log,
            global_options=options,
            config=self.config,
            rate_limit_supported=rate_limit_supported,
        )

    def _assemble_visibility_config(self) -> str:
        """W04：新模型从当前配置/身份/授权/证据重新编译确定性清单并渲染。

        冷启动与自愈不得直接信任旧 ``visibility-routes.json`` 或残留 ``sites/*.conf``；
        静态文件服务纳入同一清单（local 作用域），不依赖公网发布适配器。
        编译失败向上抛出 :class:`GatewayError`，绝不静默渲染空清单掩盖错误。
        """
        return self._render_visibility_config(self._compile_visibility_plan())

    def _assemble_main_config(self) -> str:
        """汇总所有已生成的站点配置为 Caddyfile。

        不关闭 admin API：``caddy reload`` 通过 admin 端点（默认 :2019）推送
        新配置，首次加载后关闭 admin 会让后续 enable/disable 的 reload 全部
        失败（BUG-014）。import 路径用反引号引用，避免含空格的工作区路径被
        拆词（BUG-020）。

        IMP-006：当存在路径别名片段且 ``staticGatewayPort`` 已配置时，追加
        一个统一入口站点块（``:<port>``），把所有别名片段 ``import`` 进去。
        别名片段用 Python 端 glob 展开为逐条 import，避免 Caddy 引号内 glob
        的歧义。无别名或端口关闭时不追加该块，保持端口不被占用。
        """
        lines: list[str] = []
        from local_webpage_access.visibility_runtime import uses_visibility_model

        if uses_visibility_model(self.config):
            return self._assemble_visibility_config()
        self._entry_cert_renewed = False
        # 全局选项块（Caddyfile 首块，唯一）：
        # BUG-783：已分配独立 admin 端口的工作区必须渲染 ``admin 127.0.0.1:<port>``
        #   ——否则 master 会绑回 Caddy 默认 :2019，reload 目标与归属校验全部错位；
        # BUG-710（TLS 模式）——
        # skip_install_trust：禁止 Caddy 自动 sudo 安装根证书到系统信任库
        #   （无 tty 挂起约 90s / 交互终端弹密码；根证书只经 `lwa ca export`
        #   手动分发 + 客户端显式信任）；
        # auto_https disable_redirects：关掉 HTTP→HTTPS 重定向服务器——它
        #   会额外监听明文 :80，非 root 的 Linux 上 permission denied 导致
        #   整份配置加载失败。
        admin_port = read_admin_port(self.ws)
        lines.append("{")
        if admin_port is not None and admin_port != LEGACY_ADMIN_PORT:
            lines.append(f"\tadmin 127.0.0.1:{admin_port}")
        if tls_enabled(self.config):
            lines.append("\tauto_https disable_redirects")
            lines.append("\tskip_install_trust")
        lines.extend(render_global_log_options(indent="\t").splitlines())
        lines.append("}")
        lines.append("")
        sites = sorted(self.ws.static_sites.glob("*.conf"))
        for site in sites:
            lines.append(f"import {_caddy_quote(site.as_posix())}")

        aliases = sorted(self.ws.static_aliases.glob("*.conf"))
        port = self.config.staticGatewayPort
        # W04：TLS 开启时默认明文入口关闭——staticGatewayPort 块不再生成
        # （保留明文须显式配置 gatewayPlainPort，见 _tls_blocks）。
        if aliases and port is not None and not tls_enabled(self.config):
            lines.append("")
            lines.append(f"# IMP-006 路径别名统一入口（端口 {port}，去前缀反向代理）")
            lines.append(f":{port} {{")
            # IMP-024：统一入口块开启 JSON access log，供浏览量统计
            # （pageviews.py）按 ``/<alias>/`` 前缀归属到实例。仅别名入口流量
            # 计入浏览量；直连 hostPort 的访问不计（hostPort 多用于本机预览）。
            access_log = self.ws.logs / "static-access.log"
            access_log.parent.mkdir(parents=True, exist_ok=True)
            lines.extend(
                render_access_log_block(_caddy_quote(access_log.as_posix())).splitlines()
            )
            for alias_conf in aliases:
                lines.append(f"\timport {_caddy_quote(alias_conf.as_posix())}")
            # issue #21：统一入口对未命中任何别名 handle 的请求显式 404。
            # 此前站点块内无兜底路由，Caddy 对未命中请求返回 200 空体——
            # 别名片段被误删后入口「静默失效」，只能靠人工比对直连与网关
            # 响应才可定位。handle 块按出现顺序互斥执行，别名 handle 在前，
            # 兜底 handle 只承接其余请求。
            lines.append("\t# issue #21：未命中别名路由的请求显式 404（防静默空 200）")
            lines.append("\thandle {")
            lines.append("\t\trespond 404")
            lines.append("\t}")
            lines.append("}")
        elif aliases and port is None:
            log.warning(
                "存在 %d 个路径别名片段，但 staticGatewayPort=None，别名入口未启用"
                "（仅 hostPort 可达）；请在 local-web.yml 设置 staticGatewayPort",
                len(aliases),
            )
        # ---- HTTPS 首版交付（W04）：TLS 入口与管理面独立 origin -----------------
        if tls_enabled(self.config):
            lines.extend(self._tls_blocks(aliases))
        return "\n".join(lines) + "\n"

    def _tls_hosts(self, *, lan_ip: str | None = None) -> tuple[list[str], bool]:
        """D4：TLS 入口地址（原始 IP，即证书 SAN）与是否含不属于本机的地址。

        回环 + 当前 LAN IP + 在线本机 Tailscale IPv4/IPv6；LAN IP 解析失败时仍保留
        回环及 Tailscale 地址，并告警
        提示配置 ``lanIpStrategy: manual``。WSL NAT 下额外纳入 Windows 局域网 IP：
        该地址不属于 guest，Caddy 须 ``bind 0.0.0.0`` 而不能去绑定它；同时它也是
        BUG-944 的触发条件——无 SNI 连接按本地地址选证书永远选不到它，所以这种
        情况下全部地址要落在同一张证书上（见 :func:`ensure_entry_tls_cert`）。
        """
        from local_webpage_access.lan_network import is_benchmark_ip
        from local_webpage_access.ports import resolve_lan_ip

        hosts = ["127.0.0.1"]
        if lan_ip is None:
            lan_ip = resolve_lan_ip(self.config)
        if lan_ip and not is_benchmark_ip(lan_ip):
            if lan_ip not in hosts:
                hosts.append(lan_ip)
        else:
            log.warning(
                "gatewayTls=internal 但无法解析 LAN IP——TLS 站点缺少 LAN 地址，"
                "局域网客户端无法访问；请在 local-web.yml 配置 lanIpStrategy: manual"
                " + manualLanIp 后重启网关",
            )
        extra = self._wsl_tls_extra_ip()
        foreign = False
        if extra and extra not in hosts and not is_benchmark_ip(extra):
            hosts.append(extra)
            foreign = True
        from local_webpage_access.tailscale_network import (
            UNCERTAIN_PROBE_REASONS,
            cached_tls_snapshot,
        )

        snapshot = cached_tls_snapshot()
        if snapshot.get("reason") in UNCERTAIN_PROBE_REASONS:
            # 未知不等于断开：保留磁盘中原有名称，但仍加入本轮可信 LAN 地址。
            # 同步判断和实际渲染共用此集合，避免超时期间掉入口或反复 reload。
            from local_webpage_access.access import caddyfile_tls_hosts

            try:
                previous = self.main_config_path().read_text(encoding="utf-8")
            except OSError:
                previous = ""
            ports = {int(self.config.gatewayTlsPort), int(self.config.managerTlsPort)}
            for names in caddyfile_tls_hosts(previous, ports).values():
                for name in sorted(names):
                    ip = name.strip("[]")
                    if ip not in hosts and not is_benchmark_ip(ip):
                        hosts.append(ip)
        if snapshot.get("available"):
            for field in ("ipv4", "ipv6"):
                ip = snapshot.get(field)
                if ip and ip not in hosts:
                    hosts.append(ip)
        return hosts, foreign

    @staticmethod
    def _tls_addresses(hosts: Sequence[str], tls_port: int) -> str:
        from local_webpage_access.ports import format_http_host

        return ", ".join(f"https://{format_http_host(host)}:{tls_port}" for host in hosts)

    def _wsl_tls_extra_ip(self) -> str | None:
        try:
            from local_webpage_access.wsl_network import collect_wsl_network_snapshot

            snap = collect_wsl_network_snapshot()
        except Exception:  # noqa: BLE001
            snap = None
        if snap and snap.host_lan_ip:
            return snap.host_lan_ip
        if self.config.lanIpStrategy == "manual" and self.config.manualLanIp:
            return self.config.manualLanIp
        return None

    def _tls_directive(self, hosts: Sequence[str], foreign: bool) -> str:
        """逐地址 ``tls internal``；含不属于本机的入口地址时改用单张多 SAN 证书（BUG-944）。"""
        if foreign:
            material = ensure_entry_tls_cert(self.ws, hosts)
            if material is not None:
                if material.renewed:
                    self._entry_cert_renewed = True
                return (
                    f"tls {_caddy_quote(material.cert.as_posix())}"
                    f" {_caddy_quote(material.key.as_posix())}"
                )
        return "tls internal"

    def _tls_blocks(self, aliases: list[Path]) -> list[str]:
        """W04：别名 HTTPS 入口块 + 管理面独立 HTTPS origin 反代块。

        - 别名入口在 ``gatewayTlsPort`` 上重复统一入口语义（log/404 兜底不变，
          浏览量统计共享同一 access log）；
        - 管理面按 CHK-352 修订用**独立端口**（managerTlsPort）反代回环
          manager，不与实例入口同源；
        - 明文入口仅在 ``gatewayPlainPort`` 显式配置时保留（默认 None=关闭）。
        """
        lines: list[str] = []
        tls_port = self.config.gatewayTlsPort
        hosts, bind_all = self._tls_hosts()
        tls_directive = self._tls_directive(hosts, bind_all)
        bind_directive = "bind 0.0.0.0 [::]" if any(":" in h for h in hosts) else "bind 0.0.0.0"
        if aliases:
            lines.append("")
            lines.append(f"# HTTPS 别名统一入口（W04，端口 {tls_port}，Caddy internal CA）")
            lines.append(f"{self._tls_addresses(hosts, tls_port)} {{")
            if bind_all:
                lines.append(f"\t{bind_directive}")
            lines.append(f"\t{tls_directive}")
            access_log = self.ws.logs / "static-access.log"
            access_log.parent.mkdir(parents=True, exist_ok=True)
            lines.extend(
                render_access_log_block(_caddy_quote(access_log.as_posix())).splitlines()
            )
            for alias_conf in aliases:
                lines.append(f"\timport {_caddy_quote(alias_conf.as_posix())}")
            lines.append("\thandle {")
            lines.append("\t\trespond 404")
            lines.append("\t}")
            lines.append("}")
        # 管理面独立 origin：独立端口反代回环 manager（manager 已被 W05 收敛为
        # 仅回环监听）。上游保持明文 HTTP——明文只存在于回环（D5）。
        manager_port = self.config.managerPort
        manager_tls = self.config.managerTlsPort
        lines.append("")
        lines.append(
            f"# HTTPS 管理面独立 origin（W04/W05，端口 {manager_tls} →"
            f" 回环 manager:{manager_port}）"
        )
        lines.append(f"{self._tls_addresses(hosts, manager_tls)} {{")
        if bind_all:
            lines.append(f"\t{bind_directive}")
        lines.append(f"\t{tls_directive}")
        from local_webpage_access.request_limits import (
            MANAGEMENT_CADDY_REQUEST_BODY_LIMIT,
        )

        lines.extend(
            [
                "\trequest_body {",
                f"\t\tmax_size {MANAGEMENT_CADDY_REQUEST_BODY_LIMIT}",
                "\t}",
            ]
        )
        lines.append(f"\treverse_proxy 127.0.0.1:{manager_port}")
        lines.append("}")
        # 明文入口按需保留（默认关闭；保留时非安全边界，见 docs/https.md）
        plain_port = self.config.gatewayPlainPort
        if plain_port is not None and aliases:
            lines.append("")
            lines.append(f"# 明文别名入口（gatewayPlainPort={plain_port}，非安全边界）")
            lines.append(f":{plain_port} {{")
            access_log = self.ws.logs / "static-access.log"
            lines.extend(
                render_access_log_block(_caddy_quote(access_log.as_posix())).splitlines()
            )
            for alias_conf in aliases:
                lines.append(f"\timport {_caddy_quote(alias_conf.as_posix())}")
            lines.append("\thandle {")
            lines.append("\t\trespond 404")
            lines.append("\t}")
            lines.append("}")
        return lines

    # ---- Caddy master 生命周期（IMP-010 / BUG-070）--------------------------

    def caddy_pid_path(self) -> Path:
        """Caddy master 的 pid 文件路径（``run/caddy.pid``）。"""
        return self.ws.run / "caddy.pid"

    def _admin_base_url(self) -> str:
        """本工作区 Caddy admin API base URL（BUG-783：按工作区分配，未分配回退 :2019）。"""
        return admin_base(self.ws)

    def _admin_config_url(self) -> str:
        return f"{self._admin_base_url()}/config/"

    def _admin_stop_url(self) -> str:
        return f"{self._admin_base_url()}/stop"

    def _admin_alive(self, *, timeout: float = _ADMIN_PROBE_TIMEOUT) -> bool:
        """探测本工作区 Caddy admin API 是否在线。"""
        try:
            urlopen_direct(self._admin_config_url(), timeout=timeout)
            return True
        except Exception:  # noqa: BLE001 — 探测失败即视为不在线
            return False

    def _bootstrap_config_path(self) -> Path:
        """最小 bootstrap 配置路径（admin 不依赖主 Caddyfile 时使用）。"""
        return self.ws.static_gateway / ".caddy-bootstrap"

    @_serialized_gateway_mutation
    def caddy_start(self) -> bool:
        """启动 Caddy master（IMP-010；BUG-102 假失败兜底）。

        优先用当前主 Caddyfile（若存在且非空）；否则写入最小 bootstrap 配置
        （仅保证 admin :2019 在线），真实站点由随后的 :meth:`reload_all` 注入。

        BUG-102：``caddy start --pingback`` 在 master 已成功拉起后仍可能因 pingback
        回调超时（约 20s）而抛 :class:`TimeoutExpired` 或返回非零——这是**假失败**。
        对此类失败回退用 admin :2019 探活，并要求本工作区 ``caddy.pid`` 指向存活
        进程，避免认领 pytest/外部孤儿 admin（复盘 §10.2-C2）。

        ``FileNotFoundError``（PATH 无 caddy）**立即失败**，不做 admin 兜底。

        BUG-412 / ADJ-036：并行探活用 ``Popen``，但 stdout/stderr 必须 ``DEVNULL``，
        且不得对可能被 daemon 继承的 PIPE 做无超时 ``communicate()``。

        CHK-280 可观测性：stderr 落盘 ``logs/caddy-runtime.log``（追加，非
        PIPE——普通文件 fd 可被 daemonize 的 master 安全继承，无 BUG-412 的
        communicate 死锁面）。此前 stderr 进 DEVNULL，双 master 竞态中先退出的
        master（现场 pid 70556）死因永久不可考。stdout 保持 DEVNULL（caddy
        start 的 pingback 噪音无诊断价值）。
        """
        _refuse_caddy_admin_in_pytest("start")
        try:
            with _entry_tls_lock(self.ws):
                if _recover_entry_certificate_files(entry_tls_dir(self.ws)):
                    self._entry_cert_renewed = True
                self._last_start_visibility_plan = None
                runtime_snapshot = snapshot_caddy_runtime()
                ok = self._caddy_start_with_entry_tls_locked()
                if ok and runtime_snapshot is not None:
                    save_caddy_runtime(self.ws.root, runtime_snapshot)
                plan = self._last_start_visibility_plan
                if ok and plan is not None:
                    from local_webpage_access.visibility_apply import record_restart_sync

                    try:
                        record_restart_sync(self.ws, plan)
                    except Exception as exc:  # noqa: BLE001 — 启动已成功，但同步失败必须可见
                        log.warning("冷启动同步可见范围路由清单/apply state 失败：%s", exc)
                return ok
        except (_OpensslError, OSError) as exc:
            log.error("入口证书恢复失败，取消 Caddy start：%s", exc)
            return False

    def _caddy_start_with_entry_tls_locked(self) -> bool:
        # BUG-783：分配本工作区独立 admin 端口（幂等；未分配过则登记落盘）。
        assigned = ensure_admin_port(self.ws)
        # 迁移（平滑升级）：旧 master 仍监听 legacy :2019 且确属本工作区时，
        # 先优雅停掉它，再拉起绑定新 admin 端口的 master；不归本工作区则告警
        # 但不停（fail-closed 边界与 BUG-176 一致：不替用户停外部 Caddy）。
        if assigned != LEGACY_ADMIN_PORT:
            # 迁移是尽力而为：探测/关停失败不得阻断新 master 拉起（legacy master
            # 残留时它继续服务旧配置，由后续 reconcile/gateway on 再迁移）。
            try:
                self._stop_legacy_master_for_migration()
            except Exception as exc:  # noqa: BLE001
                log.warning("legacy admin 迁移探测失败（不阻断启动）：%s", exc)
        main = self.main_config_path()
        self._refresh_disk_config()
        from local_webpage_access.visibility_runtime import uses_visibility_model

        if uses_visibility_model(self.config):
            # W04.06 / BUG-1701：新模型启动前按磁盘最新授权并过滤待撤回候选重新渲染主配置，
            # 绝不复用旧版本配置或残留预写 manifest。
            plan = self._compile_visibility_plan()
            self._last_start_visibility_plan = plan
            _atomic_write_text(main, self._render_visibility_config(plan))
        else:
            # BUG-1596：旧模型存量 sites/*.conf 在主配置 import 前完成日志脱敏迁移。
            self._migrate_legacy_log_configs()
        if main.is_file() and main.read_text(encoding="utf-8").strip():
            config_path = main
        else:
            boot = self._bootstrap_config_path()
            boot.parent.mkdir(parents=True, exist_ok=True)
            boot.write_text(_bootstrap_config_text(assigned), encoding="utf-8")
            config_path = boot
        # 升级残留：盘上主/引导配置是旧版本渲染的（无 admin 指令），直接加载会让
        # 新 master 绑回 Caddy 默认 :2019——按当前工作区重新渲染，保证 admin 指令
        # 与分配端口一致（主配置由 _assemble_main_config 统一生成，见 BUG-783）。
        try:
            loaded_text = config_path.read_text(encoding="utf-8")
        except OSError:
            loaded_text = ""
        if assigned != LEGACY_ADMIN_PORT and f"admin 127.0.0.1:{assigned}" not in loaded_text:
            if config_path == main:
                _atomic_write_text(main, self._assemble_main_config())
            else:
                _atomic_write_text(config_path, _bootstrap_config_text(assigned))
        cmd = [
            "caddy",
            "start",
            "--config",
            str(config_path),
            "--adapter",
            "caddyfile",
            "--pidfile",
            str(self.caddy_pid_path()),
        ]
        pingback_failed = False
        result: subprocess.CompletedProcess[bytes] | None = None
        # CHK-280：stderr 走日志文件；打开失败（权限/磁盘）回退 DEVNULL 不阻断启动。
        err_fh = None
        try:
            self.ws.logs.mkdir(parents=True, exist_ok=True)
            err_fh = (self.ws.logs / "caddy-runtime.log").open("ab")
        except OSError as exc:
            log.warning("caddy stderr 日志文件不可写，回退 DEVNULL：%s", exc)
            err_fh = None
        # ADJ-036：Popen 后并行探 admin/pidfile，就绪即成功。
        # BUG-412：切勿 stdout/stderr=PIPE + 裸 communicate()——caddy start 会
        # daemonize，master 继承 pipe 写端不关闭 → communicate 永久阻塞，
        # gateway_service 卡死在启动、不写 gateway.json / capability 缓存。
        # 0.6.9 的 subprocess.run(..., timeout=) 无此问题；此处用 DEVNULL +
        # poll/wait(timeout=) 保留并行探活且不死锁。
        # BUG-613：进程组隔离。``caddy start`` 虽 fork 守护化 master，但**不
        # setsid**——master 仍继承调用方（daemon/gateway_service 前台入口）的进程组，
        # launchd ``kickstart -k`` 重启 daemon 单元时组内 SIGTERM 会连带杀掉 master
        # （无 POST /stop 优雅退出）。POSIX 下以 start_new_session 让包装进程自建
        # 会话/进程组，master 继承新组即与 daemon 解耦；Windows 用
        # CREATE_NEW_PROCESS_GROUP（与 _start_builtin 同款取舍）。
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": err_fh if err_fh is not None else subprocess.DEVNULL,
            # W02（D2）：internal CA 与 autosave 状态归属工作区（0700），
            # 根证书随 workspace 备份/迁移，`lwa ca export` 从此读取。
            "env": caddy_spawn_env(self.ws),
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)  # noqa: S603
        except FileNotFoundError:
            log.warning("caddy start 失败：未找到 caddy 可执行文件")
            return False
        except OSError as exc:
            log.warning("caddy start 执行异常：%s", exc)
            return False
        finally:
            # Popen 已 dup 文件描述符给子进程，父进程侧关闭自身句柄（幂等）；
            # 失败路径同样需要关闭，避免 fd 泄漏（CHK-280）。
            if err_fh is not None:
                err_fh.close()

        deadline = time.monotonic() + float(_CADDY_START_TIMEOUT)
        early_ready = False
        while time.monotonic() < deadline:
            if self._admin_alive(timeout=0.3) and self._workspace_caddy_pid_alive():
                early_ready = True
                break
            rc = proc.poll()
            if rc is not None:
                result = subprocess.CompletedProcess(
                    args=cmd, returncode=rc, stdout=b"", stderr=b""
                )
                break
            time.sleep(0.2)

        if early_ready:
            # master 已就绪；pingback 可能仍阻塞——不再空等满超时。
            if proc.poll() is None:
                pingback_failed = True
                log.info(
                    "caddy admin+pidfile 已就绪，提前结束等待（ADJ-036；"
                    "若随后 pingback 超时属预期假失败）"
                )
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    # 不杀 master（已 daemonize）；只结束仍挂起的 caddy start 前台
                    with contextlib.suppress(Exception):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=1.0)
            elif result is None:
                result = subprocess.CompletedProcess(
                    args=cmd,
                    returncode=int(proc.returncode or 0),
                    stdout=b"",
                    stderr=b"",
                )
            if result is not None and result.returncode != 0:
                pingback_failed = True
            if pingback_failed:
                log.warning(
                    "caddy start 的 --pingback 未确认成功，但本工作区 Caddy "
                    "admin :%s 与 pidfile 均就绪——视为启动成功（BUG-102/ADJ-036）",
                    read_admin_port(self.ws) or LEGACY_ADMIN_PORT,
                )
            return True

        if result is None:
            # 仍未退出且 admin 未就绪：按超时假失败路径处理
            log.warning("caddy start 超时（将探测 admin + pidfile 确认）")
            pingback_failed = True
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=1.0)
            if proc.returncode is not None and result is None:
                result = subprocess.CompletedProcess(
                    args=cmd,
                    returncode=int(proc.returncode),
                    stdout=b"",
                    stderr=b"",
                )

        if result is not None and result.returncode != 0:
            log.warning(
                "caddy start 非零退出（将探测 admin + pidfile 确认）"
                "（BUG-412：stderr 已弃用 PIPE，细节见 gateway/caddy 日志）"
            )
            pingback_failed = True
        # 轮询 admin；若曾出现 pingback 类失败，还须本工作区 pidfile 存活才算成功。
        deadline = time.monotonic() + _ADMIN_STARTUP_WAIT
        while time.monotonic() < deadline:
            if self._admin_alive(timeout=0.5):
                if not pingback_failed:
                    return True
                if self._workspace_caddy_pid_alive():
                    log.warning(
                        "caddy start 的 --pingback 未确认成功，但本工作区 Caddy "
                        "admin :%s 与 pidfile 均就绪——视为启动成功（BUG-102）",
                        read_admin_port(self.ws) or LEGACY_ADMIN_PORT,
                    )
                    return True
                # admin 在线但 pidfile 非本工作区存活进程 → 疑似孤儿，勿认领
                log.warning(
                    "caddy start 失败后 admin :%s 在线，但本工作区 caddy.pid "
                    "未指向存活进程——疑似外部/测试孤儿，不视为本网关启动成功",
                    read_admin_port(self.ws) or LEGACY_ADMIN_PORT,
                )
                return False
            time.sleep(0.2)
        if self._admin_alive(timeout=0.5) and (
            not pingback_failed or self._workspace_caddy_pid_alive()
        ):
            if pingback_failed:
                log.warning("caddy start --pingback 未确认成功但本工作区 Caddy 已就绪（BUG-102）")
            return True
        return False

    def _workspace_caddy_pid_alive(self) -> bool:
        """本工作区 ``run/caddy.pid`` 是否指向仍存活的进程。"""
        path = self.caddy_pid_path()
        if not path.is_file():
            return False
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            return False
        return self._pid_alive(pid)

    def caddy_stop(self) -> bool:
        """停止 Caddy master（IMP-010）。通过 admin API ``POST /stop`` 优雅关闭。

        显式走 IPv4 loopback，规避 macOS 上 ``caddy stop`` 默认连
        ``localhost``→``::1`` 的 IPv6 问题（与 BUG-068 同源）。admin 地址取本
        工作区分配端口（BUG-783），未分配回退 legacy :2019。

        BUG-176：POST /stop 前校验 admin 归属本工作区。admin 在线但
        ``run/caddy.pid`` 不指向存活进程时，视为外部/其他工作区 Caddy，**不**
        执行 POST /stop（仅清本工作区陈旧 pid），避免关停用户自建或其他工作区
        的 master。start 侧已有归属校验（BUG-102），此处补齐 stop 侧对称防护。

        BUG-783 迁移收尾：已分配独立 admin 端口的工作区，legacy :2019 上若仍
        在线且确属本工作区（升级前拉起的旧 master），一并 POST /stop 停掉。
        """
        if not self._admin_alive():
            self._clear_stale_caddy_pid()
            stopped = True
        else:
            stopped = False
            if not self._workspace_caddy_pid_alive():
                # issue #43（BUG-729）：pidfile 被 CHK-280 共享删除时，自己的
                # master 会落在该分支——先按四重安全闸尝试认领，认领成功即可
                # 正常 POST /stop（gateway off 不再卡死）；认领失败维持 BUG-176
                # 的 fail-closed（不关停外部/其他工作区 Caddy）。
                if self.adopt_orphan_master() is None:
                    log.warning(
                        "admin 在线但非本工作区 Caddy（caddy.pid 不指向存活进程），"
                        "跳过 POST /stop 以免关停外部/其他工作区 Caddy（BUG-176）"
                    )
                    self._clear_stale_caddy_pid()
                    stopped = True
                else:
                    log.info("pidfile 丢失但已认领本工作区 master，继续执行 POST /stop")
            if not stopped:
                stopped = self._post_admin_stop(self._admin_stop_url(), self._admin_config_url())
                if stopped:
                    self._clear_stale_caddy_pid()
                else:
                    log.warning("Caddy master 未在预期时间内退出")
        assigned = read_admin_port(self.ws)
        if assigned is not None and assigned != LEGACY_ADMIN_PORT and self._legacy_admin_alive():
            # 迁移收尾同样是尽力而为：失败不得把「已停」翻成「停止失败」。
            try:
                if self._legacy_master_is_ours():
                    log.info(
                        "迁移（BUG-783）：停止仍监听 legacy :%d 的本工作区旧 master",
                        LEGACY_ADMIN_PORT,
                    )
                    if self._post_admin_stop(
                        f"http://127.0.0.1:{LEGACY_ADMIN_PORT}/stop",
                        f"http://127.0.0.1:{LEGACY_ADMIN_PORT}/config/",
                    ):
                        self._clear_stale_caddy_pid()
                else:
                    log.warning(
                        "legacy :%d 归属未确证（非本工作区，或监听者无法核实），"
                        "跳过 POST /stop（BUG-176 fail-closed）",
                        LEGACY_ADMIN_PORT,
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("legacy admin 迁移收尾失败（不影响本次停止结论）：%s", exc)
        return stopped

    @staticmethod
    def _url_reachable(url: str, *, timeout: float) -> bool:
        """HTTP GET 探测是否可达（仅用于 admin 停等判定）。"""
        try:
            urlopen_direct(url, timeout=timeout)
            return True
        except Exception:  # noqa: BLE001 — 探测失败即视为不可达
            return False

    def _post_admin_stop(self, stop_url: str, config_url: str) -> bool:
        """对已确认归属的 admin 执行 POST /stop 并等待退出，返回是否已停。"""
        try:
            req = urllib.request.Request(stop_url, method="POST")
            urlopen_direct(req, timeout=_CADDY_OP_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 — POST /stop 响应后常立即断连，属正常
            log.debug("POST /stop 返回异常（通常正常）：%s", exc)
        deadline = time.monotonic() + _ADMIN_STARTUP_WAIT
        while time.monotonic() < deadline:
            if not self._url_reachable(config_url, timeout=0.5):
                break
            time.sleep(0.2)
        return not self._url_reachable(config_url, timeout=0.5)

    def _legacy_admin_alive(self, *, timeout: float = _ADMIN_PROBE_TIMEOUT) -> bool:
        """legacy :2019 admin 是否在线（BUG-783 迁移判定用）。"""
        return self._url_reachable(f"http://127.0.0.1:{LEGACY_ADMIN_PORT}/config/", timeout=timeout)

    def _legacy_master_is_ours(self) -> bool:
        """legacy :2019 上的 master 是否确属本工作区（BUG-176 校验 + 命令行路径实证）。

        与 :meth:`adopt_orphan_master` 的四重安全闸同款思路：仅 pid 存活不够，
        必须能从命令行实证本工作区路径（--config/--pidfile 实参）。
        S2 审计 P1-2（S2-07/BUG-783）：pidfile PID 存活且命令行含本工作区路径仍
        不足以免检——该 PID 还必须**就是 :2019 的监听者**。迁移窗口内本工作区
        master 可能已绑独立端口（或正在优雅退出），:2019 实际由别的 master 持有，
        凭 pidfile 即 return True 会向别人的 :2019 发 POST /stop。
        """
        pid = None
        path = self.caddy_pid_path()
        if path.is_file():
            try:
                pid = int(path.read_text(encoding="utf-8").strip())
            except (ValueError, OSError):
                pid = None
        holder = self._admin_holder_pid(LEGACY_ADMIN_PORT)
        if (
            pid is not None
            and holder == pid
            and self._pid_alive(pid)
            and pid_cmdline_contains(pid, "caddy", str(self.ws.root))
        ):
            return True
        if holder is None or not self._pid_alive(holder):
            return False
        cmdline = self._pid_cmdline(holder)
        if not cmdline:
            return False  # 拿不到命令行就无法证明归属，fail-closed
        candidates: list[str] = []
        for target in (
            self.main_config_path(),
            self._bootstrap_config_path(),
            self.caddy_pid_path(),
        ):
            candidates.append(str(target))
            with contextlib.suppress(OSError):
                candidates.append(str(target.resolve()))
        return any(c in cmdline for c in candidates if c)

    def _stop_legacy_master_for_migration(self) -> None:
        """迁移（BUG-783）：拉起新 master 前，停掉仍监听 legacy :2019 的本工作区旧 master。

        legacy :2019 不归本工作区时告警但不停（fail-closed 边界与 BUG-176 一致：
        不替用户停外部 Caddy）；此时新 master 仍绑定独立 admin 端口正常启动，
        legacy 端口保留给原属进程。
        """
        if not self._legacy_admin_alive():
            return
        if not self._legacy_master_is_ours():
            log.warning(
                "legacy :%d 归属未确证（非本工作区，或监听者无法核实），无法自动迁移；"
                "本工作区 master 将绑定独立 admin 端口，legacy 端口保留给原属进程",
                LEGACY_ADMIN_PORT,
            )
            return
        log.info(
            "迁移（BUG-783）：停止仍监听 legacy :%d 的本工作区旧 master",
            LEGACY_ADMIN_PORT,
        )
        if self._post_admin_stop(
            f"http://127.0.0.1:{LEGACY_ADMIN_PORT}/stop",
            f"http://127.0.0.1:{LEGACY_ADMIN_PORT}/config/",
        ):
            self._clear_stale_caddy_pid()
        else:
            log.warning("legacy :%d 旧 master 未在预期时间内退出", LEGACY_ADMIN_PORT)

    def _caddy_owner_ok(self) -> bool:
        """admin 在线前提下的归属校验：本工作区 master 返回 True（否则 WARN + False）。"""
        owner = self.inspect_caddy_owner()
        if owner.get("owner") == "lwa_service_user" and owner.get("workspace_match"):
            return True
        log.warning(
            "Caddy admin :%s 在线但所有权不匹配：owner=%s euid=%s pid=%s",
            read_admin_port(self.ws) or LEGACY_ADMIN_PORT,
            owner.get("owner"),
            owner.get("process_user"),
            owner.get("pid"),
        )
        return False

    def ensure_caddy_running(self) -> bool:
        """确保 Caddy admin 在线且归属本工作区（IMP-010/0.3；IMP-033 owner 校验）。

        reload 前调用：master 缺失时 reload 必失败，故先拉起。
        admin 在线但 owner 不是本工作区 LWA Caddy 时返回 False（fail-closed）。

        CHK-280 根因修复：admin 不在线时，「复查 + ``caddy start``」全程持有
        ``gateway_start_lock``，与 ``start_gateway`` / ``stop_gateway_internal``
        跨进程串行化——此前本方法不持锁，daemon 自愈在 update 重启窗口内与
        网关监督器并发各跑一次 ``caddy start``，SO_REUSEPORT 双 master 共享
        pidfile。设计要点：

        * **无锁快路径**：master 健康时直接返回，不碰启动锁——稳态下与配置锁
          （``_gateway_mutation_lock``）持有者零竞争；
        * **锁序防死锁**：``start_gateway`` 持启动锁期间会调 ``write_main_config``
          （取配置锁），而 ``reload_all`` 持配置锁时经本方法取启动锁，跨进程
          存在 ABBA 环。本方法检测到当前线程已持配置锁时把启动锁等待上限压到
          ``_ENSURE_START_LOCK_MUTATION_TIMEOUT``，让冲突退化为有界等待 +
          fail-safe 返回，而非 5s 互卡；
        * **fail-safe**：锁等待超时不启动 master——复查 admin（另一持有者可能
          已拉起），健康则 True，否则 False 交由上层重试；
        * 同线程重入安全（``start_gateway`` 持锁时 reload 自愈链再入本方法）：
          ``gateway_start_lock`` 有线程本地可重入语义。
        """
        # 延迟导入：gateway_service 模块级 import 本模块，反向 import 会成环。
        from local_webpage_access.errors import LifecycleError
        from local_webpage_access.gateway_service import gateway_start_lock

        if self._admin_alive():
            return self._caddy_owner_ok()

        under_mutation = int(getattr(_gateway_mutation_state, "depth", 0)) > 0
        lock_timeout = _ENSURE_START_LOCK_MUTATION_TIMEOUT if under_mutation else None
        try:
            with gateway_start_lock(self.ws, timeout=lock_timeout):
                # 拿到锁后复查：等待期间另一持有者（update 重启/监督器）可能已拉起。
                if self._admin_alive():
                    return self._caddy_owner_ok()
                self._clear_stale_caddy_pid()
                log.warning("Caddy admin 不在线，尝试拉起 master")
                return self.caddy_start()
        except LifecycleError:
            if self._admin_alive() and self._caddy_owner_ok():
                return True
            log.warning(
                "gateway_start_lock 被占用且 Caddy 未就绪，跳过本次拉起"
                "（另一持有者正在启停网关；稍后 reconcile/探活会重试）"
            )
            return False

    def inspect_caddy_owner(self) -> dict:
        """检查 :2019 上 Caddy master 的所有权（IMP-033 / BUG-231）。

        返回 dict：``owner`` / ``process_user`` / ``pid`` / ``workspace_match`` /
        ``admin_alive`` / ``runtime``。
        """
        import getpass

        result: dict = {
            "owner": "unknown",
            "process_user": None,
            "pid": None,
            "workspace_match": False,
            "admin_alive": self._admin_alive(),
            "runtime": "unknown",
        }
        if not result["admin_alive"]:
            return result

        pid = None
        path = self.caddy_pid_path()
        if path.is_file():
            try:
                pid = int(path.read_text(encoding="utf-8").strip())
            except (ValueError, OSError):
                pid = None
        if pid is not None and self._pid_alive(pid):
            result["pid"] = pid
            result["workspace_match"] = True
            result["process_user"] = self._process_user_for_pid(pid)
            service_user = getattr(self.config, "serviceUser", None) or getpass.getuser()
            proc_user = result["process_user"]
            if proc_user is None:
                # 无法证明进程身份时必须 fail-closed，不能把外来 Caddy 误认成本服务。
                result["owner"] = "unknown"
            elif str(proc_user) == str(service_user):
                result["owner"] = "lwa_service_user"
            else:
                result["owner"] = "foreign_process"
            result["runtime"] = (
                "ready" if result["owner"] == "lwa_service_user" else "owner_mismatch"
            )
            return result

        # admin 在线但无本工作区 pid → 系统/外部 Caddy
        result["owner"] = "system_caddy"
        result["workspace_match"] = False
        result["runtime"] = "owner_mismatch"
        # 尝试从 ss/lsof 猜 PID（best-effort，可空）
        return result

    def verify_workspace_caddy_access(self) -> str | None:
        """以当前用户预检工作区 Caddy 相关路径读写。

        返回 None 表示 OK；否则返回 ``read_denied`` / ``write_denied`` /
        ``workspace_access_denied``。
        """
        main = self.main_config_path()
        try:
            if main.is_file():
                main.read_text(encoding="utf-8")
            sites = self.ws.static_gateway / "sites"
            if sites.is_dir():
                next(sites.iterdir(), None)
        except OSError:
            return "read_denied"
        log_path = self.ws.logs / "static-access.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write("")
        except OSError:
            return "write_denied"
        return None

    def _admin_holder_pid(self, port: int | None = None) -> int | None:
        """issue #43：探测 admin 端口监听进程 PID（best-effort，lsof → ss）。

        BUG-783：默认探测本工作区分配端口；显式传 ``port``（如迁移时传 legacy
        :2019）则探测指定端口。
        """
        if port is None:
            port = read_admin_port(self.ws) or LEGACY_ADMIN_PORT
        try:
            out = subprocess.run(
                ["lsof", "-tiTCP:" + str(port), "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            for line in (out.stdout or "").splitlines():
                line = line.strip()
                if line.isdigit():
                    return int(line)
        except (OSError, subprocess.SubprocessError):
            pass
        if sys.platform.startswith("linux"):
            try:
                out = subprocess.run(
                    ["ss", "-tlnp"], capture_output=True, text=True, timeout=5, check=False
                )
                for line in (out.stdout or "").splitlines():
                    if f":{port} " in line:
                        m = re.search(r"pid=(\d+)", line)
                        if m:
                            return int(m.group(1))
            except (OSError, subprocess.SubprocessError):
                pass
        return None

    @staticmethod
    def _pid_cmdline(pid: int) -> str:
        """进程命令行（Linux /proc cmdline；其余 POSIX ``ps -o command=``）。"""
        cmdline_path = Path(f"/proc/{pid}/cmdline")
        if sys.platform.startswith("linux") and cmdline_path.is_file():
            try:
                return cmdline_path.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            except OSError:
                return ""
        try:
            out = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return (out.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    def adopt_orphan_master(self) -> int | None:
        """issue #43（BUG-729）：认领确属本工作区的孤儿 Caddy master。

        CHK-280：重复 master 退出时 Caddy 会删除共享 pidfile——之后本工作区
        的健康 master 会被 :meth:`inspect_caddy_owner` 误判 ``system_caddy``，
        ``gateway off/on`` 双向卡死成熔断终局。本方法在**四重安全闸**全部
        满足时重建 ``run/caddy.pid``（返回 pid），否则返回 None（维持
        fail-closed，绝不认领真外来 Caddy）：

        1. admin :2019 在线；
        2. pidfile 缺失或指向已死进程（健在则无需认领）；
        3. :2019 holder 命令行包含本工作区主/引导 Caddyfile 或 pidfile 路径
           （``--config``/``--pidfile`` 参数实证，相对/绝对路径都接受）；
        4. holder 进程用户 == serviceUser（缺省当前用户）。
        """
        import getpass

        if not self._admin_alive():
            return None
        if self._workspace_caddy_pid_alive():
            return None
        pid = self._admin_holder_pid()
        if pid is None or not self._pid_alive(pid):
            return None
        service_user = getattr(self.config, "serviceUser", None) or getpass.getuser()
        proc_user = self._process_user_for_pid(pid)
        if proc_user is None or str(proc_user) != str(service_user):
            return None
        cmdline = self._pid_cmdline(pid)
        if not cmdline:
            return None  # 拿不到命令行就无法证明归属，fail-closed
        candidates = []
        for target in (
            self.main_config_path(),
            self._bootstrap_config_path(),
            self.caddy_pid_path(),
        ):
            candidates.append(str(target))
            with contextlib.suppress(OSError):
                candidates.append(str(target.resolve()))
        if not any(path in cmdline for path in candidates if path):
            return None
        path = self.caddy_pid_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{pid}\n", encoding="utf-8")
        log.info("已认领本工作区 Caddy master（pid=%s）并重建 pidfile（issue #43）", pid)
        return pid

    def _clear_stale_caddy_pid(self) -> None:
        """清理指向已死进程的 Caddy master pid 文件（BUG-070）。"""
        path = self.caddy_pid_path()
        if not path.is_file():
            return
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            pid = None
        if pid is None or not self._pid_alive(pid):
            try:
                path.unlink()
            except OSError:
                pass

    def _clear_stale_static_pid(self, instance_id: str) -> None:
        """清理指向已死进程的 builtin 静态服务 pid 文件（BUG-070）。

        切换 builtin↔caddy 或上次崩溃后，``run/static-<id>.pid`` 可能指向已退出的
        ``http.server`` 进程；及时清理避免状态误判与人工排障干扰。
        """
        path = self._pid_path(instance_id)
        if not path.is_file():
            return
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            pid = None
        if pid is None or not self._pid_alive(pid):
            try:
                path.unlink()
            except OSError:
                pass

    def _stop_live_builtin_if_any(self, instance_id: str) -> bool:
        """若该实例有仍**存活**的 builtin 静态进程，停掉它（G3 / 建议 A）。

        与 :meth:`_clear_stale_static_pid`（仅清死 pid）互补：用于 :meth:`enable`
        前置——切换后端或重启用时，先把占用 hostPort 的旧 builtin 进程停掉，
        避免 builtin + caddy 在同一 hostPort 上双开。无存活进程时返回 ``False``。
        """
        pid = self._read_pid(instance_id)
        if pid is None or not self._pid_alive(pid):
            return False
        log.info("启用前停掉残留存活的 builtin 静态服务 %s（pid=%d）", instance_id, pid)
        stopped = self._stop_builtin(instance_id)
        if stopped is False:
            raise GatewayError(
                f"无法停止旧内置静态服务（pid={pid}），保留旧服务与现有配置",
                instance_id=instance_id,
            )
        return True

    def stop_all_builtin(self) -> list[str]:
        """停止**所有**仍存活的 builtin 静态服务进程（G3 / 建议 A / §2.7）。

        切换到 Caddy 后端的全局交接事务（:func:`gateway_service.start_gateway`
        在拉起 caddy master 后调用）。两条途径互补，覆盖**所有**陈旧监听来源
        （切换残留 **或** pid 文件已被清理的孤儿，复盘 §2.5/§2.7 现场 65599/65793
        即后者——PPID=1、无 pid 文件）：

        1. 扫描 ``run/static-*.pid``——正常追踪的进程；
        2. 枚举服务**本工作区** ``apps/`` 的 ``http.server`` 进程——pid 文件已丢失
           的孤儿（崩溃/异常切换遗留）。仅匹配命令行同时含 ``http.server`` 与
           本工作区 ``apps/`` 路径的进程，绝不误杀其他工作区或无关 Python。

        返回被停止的实例 ID 列表。
        """
        stopped: list[str] = []
        seen_pids: set[int] = set()
        # 途径 1：pid 文件
        for pid_path in sorted(self.ws.run.glob("static-*.pid")):
            name = pid_path.name
            iid = name[len("static-") : -len(".pid")]
            if not iid:
                continue
            pid = self._read_pid(iid)
            if pid is None or not self._pid_alive(pid):
                self._clear_stale_static_pid(iid)
                continue
            log.info("切换后端：停止残留 builtin 静态服务 %s（pid=%d）", iid, pid)
            if self._stop_builtin(iid):
                stopped.append(iid)
                seen_pids.add(pid)
        # 途径 2：枚举 workspace http.server（补 pid-less 孤儿）
        for pid, iid in self._enumerate_workspace_builtin_pids():
            if pid in seen_pids:
                continue
            log.info(
                "切换后端：停止残留 builtin http.server %s（pid=%d，无 pid 文件）",
                iid,
                pid,
            )
            if self._kill_process(pid, expected_path=self.ws.apps):
                stopped.append(iid)
                seen_pids.add(pid)
        return stopped

    def _enumerate_workspace_builtin_pids(self) -> list[tuple[int, str]]:
        """枚举服务本工作区 ``apps/`` 的 ``http.server`` 进程 (pid, inferred_iid)。

        Linux 用 ``pgrep -af http.server``，Darwin 用 ``pgrep -lf http.server``；
        两者均输出 PID 与完整命令行（复盘 §10.2-C1，BUG-512）。
        Windows / 无 pgrep 时返回空列表。
        仅匹配命令行同时含 ``http.server`` 与本工作区 ``apps/`` 路径的进程。
        ``iid`` 从 ``--directory <apps/<iid>/public>`` 推断；推断失败用 ``pid-<n>``。
        """
        apps_prefix = str(self.ws.apps)
        try:
            # BUG-512：procps（Linux）的 ``-l`` 只输出进程名（comm，截断 15 字符），
            # ``-a`` 才输出完整命令行；Darwin 的 ``-lf`` 已含命令行（``-af`` 只输出 PID）。
            # 按平台选择旗标，否则 Linux 上孤儿 builtin 枚举恒空。
            pgrep_flags = (
                ["-af", "http.server|builtin_static_server"]
                if sys.platform.startswith("linux")
                else ["-lf", "http.server|builtin_static_server"]
            )
            result = subprocess.run(
                ["pgrep", *pgrep_flags],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (FileNotFoundError, subprocess.SubprocessError, OSError):
            return []
        out: list[tuple[int, str]] = []
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line or ("http.server" not in line and "builtin_static_server" not in line):
                continue
            if apps_prefix not in line:
                continue
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            iid = self._iid_from_cmdline(parts[1], apps_prefix) or f"pid-{pid}"
            out.append((pid, iid))
        return out

    @staticmethod
    def _iid_from_cmdline(cmdline: str, apps_prefix: str) -> str | None:
        """从 ``--directory <apps/<iid>/public>`` 推断 instance_id。"""
        import re

        # 形如 ... --directory /path/apps/<iid>/public [--bind ...]
        m = re.search(re.escape(apps_prefix) + r"/([^/]+)/public", cmdline)
        return m.group(1) if m else None

    # ---- builtin 进程管理 ---------------------------------------------------

    def _pid_path(self, instance_id: str) -> Path:
        return self.ws.run / f"static-{instance_id}.pid"

    def _write_pid(self, instance_id: str, pid: int) -> None:
        self._pid_path(instance_id).parent.mkdir(parents=True, exist_ok=True)
        self._pid_path(instance_id).write_text(str(pid), encoding="utf-8")

    def _read_pid(self, instance_id: str) -> int | None:
        path = self._pid_path(instance_id)
        if not path.is_file():
            return None
        try:
            return int(path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            return None

    def _clear_pid(self, instance_id: str) -> None:
        path = self._pid_path(instance_id)
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass

    def _start_builtin(
        self,
        instance_id: str,
        host_port: int,
        root: Path,
        *,
        spa_fallback: bool = False,
    ) -> None:
        """启动内置静态服务子进程（``spa_fallback=True`` 时启用 SPA history 回退）。"""
        from local_webpage_access.logs import open_append

        from local_webpage_access.visibility_runtime import (
            resolve_static_bind,
            uses_visibility_model,
        )

        # 先完成绑定解析/校验，再打开日志，避免配置拒绝时泄漏日志句柄。
        if uses_visibility_model(self.config):
            try:
                bind_host = resolve_static_bind(self.config, backend="builtin")
            except ValueError as exc:
                raise GatewayError(str(exc), instance_id=instance_id) from exc
        else:
            bind_host = getattr(self.config, "instanceBindHost", "0.0.0.0") or "0.0.0.0"
        log_path = self.ws.app_logs(instance_id) / "gateway.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # H3：所有内置静态服务统一走受限读取模块（不再回退标准库 http.server，
        # 标准处理器会跟随站点内符号链接越出站点根）。
        module = "local_webpage_access.builtin_static_server"
        cmd = [
            sys.executable,
            "-u",
            "-m",
            module,
            str(host_port),
            "--directory",
            str(root),
            "--bind",
            bind_host,
        ]
        if spa_fallback:
            cmd.append("--spa-fallback")
        popen_kwargs: dict = {
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            popen_kwargs["start_new_session"] = True

        # BUG-186：打开前按大小滚动；with 托管关闭（含校验/Popen 异常路径）。
        with open_append(log_path) as log_fh:
            popen_kwargs["stdout"] = log_fh
            try:
                proc = subprocess.Popen(cmd, **popen_kwargs)
            except OSError as exc:
                raise GatewayError(
                    f"启动内置静态服务失败：{exc}",
                    instance_id=instance_id,
                ) from exc
        # 子进程已通过继承拿到 stdout 句柄，父进程侧 with 已关闭副本，避免
        # 锁住 gateway.log（Windows 下无法删除，BUG-006）。
        self._procs[instance_id] = proc
        try:
            self._write_pid(instance_id, proc.pid)
        except Exception:
            stopped = self._kill_process(
                proc.pid,
                proc=proc,
                expected_path=root,
            )
            if stopped:
                self._procs.pop(instance_id, None)
            raise
        write_instance_log(
            self.ws.apps,
            instance_id,
            "gateway",
            f"启动内置静态服务 pid={proc.pid} port={host_port} root={root}",
        )

    def _stop_builtin(self, instance_id: str) -> bool:
        proc = self._procs.pop(instance_id, None)
        # BUG-125：有 Popen 句柄时信任句柄 PID，不让陈旧/被篡改的 pidfile
        # 把终止目标引向无关进程；无句柄的跨实例停止才读取 pidfile 并验身份。
        pid = proc.pid if proc is not None else self._read_pid(instance_id)
        if pid is None:
            return True
        stopped = self._kill_process(
            pid,
            proc=proc,
            expected_path=self.ws.app_public(instance_id),
        )
        if stopped:
            self._clear_pid(instance_id)
        else:
            # kill 失败：保留 PID 文件，便于重试或人工排查（BUG-015）。
            # 进程可能仍在占端口 / 锁 gateway.log，贸然清 PID 会让它成为无法追溯的孤儿。
            log.warning(
                "终止 %s 的静态服务 pid=%d 未成功，保留 PID 文件",
                instance_id,
                pid,
            )
        write_instance_log(
            self.ws.apps,
            instance_id,
            "gateway",
            f"停止内置静态服务 pid={pid}",
        )
        return stopped

    def _kill_process(
        self,
        pid: int,
        *,
        proc: subprocess.Popen | None = None,
        expected_path: Path | None = None,
    ) -> bool:
        """终止进程并等待其退出（BUG-015 / BUG-045）。

        成功（含"进程已经不在"）返回 True；超时未退出返回 False。不再仅凭
        taskkill 的返回码判断——Windows 上非零退出码可能只是"进程已退出"，
        因此以轮询结果为准。

        若调用方持有该进程的 ``Popen`` 句柄（本网关自己启动的 builtin 子进程），
        必须传入 ``proc``：``_wait_for_exit`` 会用 ``proc.poll()`` 回收僵尸，
        而 ``os.kill(pid, 0)`` 对僵尸恒返回 True，会把已退出的子进程误判为
        存活，进而误报 kill 失败并保留 PID 文件（BUG-045）。
        """
        def _identity_matches() -> bool:
            identity_path = expected_path or self.ws.apps
            return bool(
                pid_cmdline_contains(pid, "http.server", str(identity_path))
                or pid_cmdline_contains(pid, "builtin_static_server", str(identity_path))
            )

        # BUG-125：没有 Popen 句柄时 PID 可能已复用。只有命令行同时包含
        # http.server 与该实例 public（或工作区 apps 前缀）才允许 killpg。
        if proc is None and self._pid_alive(pid):
            if not _identity_matches():
                log.warning(
                    "静态服务 PID %d 身份不匹配，拒绝终止并清理陈旧 pidfile",
                    pid,
                )
                return False
        try:
            if os.name == "nt":
                from local_webpage_access.platform_detect import subprocess_hidden_kwargs

                result = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=_KILL_TIMEOUT,
                    **subprocess_hidden_kwargs(),
                )
                if result.returncode != 0:
                    stderr = result.stderr.decode("utf-8", "replace").strip()
                    log.warning(
                        "taskkill pid=%d 返回 %d：%s",
                        pid,
                        result.returncode,
                        stderr,
                    )
                    # 非零不一定是真失败（进程可能已退出），交给存活探测判定
            else:
                try:
                    pgid = os.getpgid(pid)
                    # 评审-组3：pid 文件被人工写入指向同组无关进程时，防止连
                    # 本网关自身进程组一起 TERM
                    if pgid == os.getpgrp():
                        log.warning("拒绝 killpg：目标 pgid 等于本进程组（pid=%s）", pid)
                    else:
                        os.killpg(pgid, signal.SIGTERM)
                except (ProcessLookupError, OverflowError):
                    # 进程已不存在，或 pid 超出 pid_t 范围（不可能存活）→ 视为成功
                    return True
        except (subprocess.TimeoutExpired, OSError) as exc:
            log.warning("终止进程 pid=%d 异常：%s", pid, exc)

        if self._wait_for_exit(pid, proc=proc):
            log.info("已终止静态服务进程 pid=%d", pid)
            return True
        # 停止超时后先复核状态/身份：无 Popen 句柄时若 PID 已被无关进程复用，
        # 原 builtin 已不在，视为已停止且绝不向身份不明的进程补发信号。
        if proc is None:
            if not self._pid_alive(pid):
                log.info("静态服务进程 pid=%d 已退出", pid)
                return True
            if not _identity_matches():
                log.warning(
                    "停止超时后复核 PID %d 身份不一致/不可读（疑似复用），"
                    "拒绝继续清理 pidfile 或启动替换进程",
                    pid,
                )
                return False
            # 身份仍核实匹配：升级 SIGKILL 后再等待
            if os.name != "nt":
                try:
                    pgid = os.getpgid(pid)
                    if pgid != os.getpgrp():
                        os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, OverflowError):
                    return True
                except OSError as exc:
                    log.warning("升级终止进程 pid=%d 异常：%s", pid, exc)
                if self._wait_for_exit(pid, proc=None):
                    log.info("已强制终止静态服务进程 pid=%d", pid)
                    return True
        log.warning("进程 pid=%d 未在 %ds 内退出，可能仍在运行", pid, _KILL_TIMEOUT)
        return False

    def _wait_for_exit(
        self,
        pid: int,
        *,
        proc: subprocess.Popen | None = None,
        timeout: float = _KILL_TIMEOUT,
    ) -> bool:
        """轮询进程是否已真正退出。

        持有 ``Popen`` 句柄时用 ``proc.poll()`` 判活——它会回收僵尸并给出
        退出码；``os.kill(pid, 0)`` 对僵尸进程恒返回 True（BUG-045），不能
        用来判定本网关自己启动的 builtin 子进程是否已退出。
        """

        def _exited() -> bool:
            if proc is not None:
                return proc.poll() is not None
            return not self._pid_alive(pid)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _exited():
                return True
            time.sleep(0.1)
        return _exited()

    @staticmethod
    def _process_user_for_pid(pid: int) -> str | None:
        """跨平台读取进程有效用户名（BUG-252：macOS 无 /proc）。

        Linux 优先 ``/proc/<pid>/status`` Uid；其余 POSIX 用 ``ps -o user=``。
        036.09：win32 ``Invoke-CimMethod GetOwner`` 仅保留为可移植工具/单测
        （BUG-255），正式运行已由平台门禁拒绝 Windows 原生。
        读不到返回 None（调用方 fail-closed）。
        """
        if pid <= 0:
            return None
        # Linux：/proc/<pid>/status Uid
        status_path = Path(f"/proc/{pid}/status")
        if sys.platform.startswith("linux") and status_path.is_file():
            try:
                for line in status_path.read_text(encoding="utf-8").splitlines():
                    if line.startswith("Uid:"):
                        euid = int(line.split()[1])
                        try:
                            import pwd

                            return pwd.getpwuid(euid).pw_name
                        except Exception:  # noqa: BLE001
                            return str(euid)
            except (OSError, ValueError, IndexError):
                pass
        if sys.platform == "win32":
            # BUG-255：CIM 实例方法须 Invoke-CimMethod，不可直接 .GetOwner()。
            # 官方示例：Get-CimInstance ... | Invoke-CimMethod -MethodName GetOwner
            from local_webpage_access.platform_detect import subprocess_hidden_kwargs

            try:
                result = subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        (
                            f"(Get-CimInstance Win32_Process -Filter "
                            f"'ProcessId={int(pid)}' | "
                            "Invoke-CimMethod -MethodName GetOwner).User"
                        ),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                    **subprocess_hidden_kwargs(),
                )
            except (FileNotFoundError, subprocess.SubprocessError, OSError):
                return None
            if result.returncode != 0:
                return None
            user = (result.stdout or "").strip()
            return user or None
        # macOS 及其他 POSIX：ps（无 /proc）
        try:
            result = subprocess.run(
                ["ps", "-o", "user=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except (FileNotFoundError, subprocess.SubprocessError, OSError):
            return None
        if result.returncode != 0:
            return None
        user = (result.stdout or "").strip()
        return user or None

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """跨平台检查进程是否存活。"""
        if pid <= 0:
            return False
        if os.name == "nt":
            try:
                import ctypes

                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                handle = kernel32.OpenProcess(0x1000, False, pid)  # SYNCHRONIZE
                if handle:
                    kernel32.CloseHandle(handle)
                    return True
                return False
            except Exception:  # noqa: BLE001
                return False
        # POSIX：先尝试回收本进程 fork 出但未 wait 的僵尸子进程。僵尸会让
        # os.kill(pid, 0) 恒返回 True（BUG-045），导致刚被 SIGTERM 杀掉的
        # builtin 子进程被误判存活，进而误报 kill 失败、端口无法释放（BUG-045）。
        # 跨 gateway 实例（hosting/daemon 每次新建 gateway）时拿不到 Popen 句柄，
        # 但子进程的父进程仍是本进程，waitpid 可正常回收；非子进程抛 ChildProcessError。
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return False  # 已回收 → 确已退出
        except ChildProcessError:
            pass
        except OverflowError:
            return False  # pid 超出 pid_t 范围，不可能存活
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except (OSError, OverflowError):
            # OverflowError：pid 超出 pid_t 范围，绝不可能是存活进程
            return False


__all__ = ["StaticGateway"]
