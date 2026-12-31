"""W04.04–W04.07：路由清单应用、运行核实、失败回滚与工作区 Caddy 隔离。

写盘成功或 ``caddy reload`` 退出码为 0 都不足以标记路由成功：必须核实管理接口
返回的运行配置、实际监听地址/端口以及目标响应。失败回滚只允许保留当前仍被授权
的旧路由，绝不恢复已撤回的旧授权；无法核实回滚结果时标记为未知并阻止复用。
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from local_webpage_access.admin_port import read_admin_port
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.visibility_policy import VisibilityPolicyError, canonical_json
from local_webpage_access.visibility_routes import (
    RouteConflictError,
    RouteEntry,
    RoutePlan,
    render_plan_config,
    validate_route_plan,
    write_route_manifest,
)

log = get_logger("visibility.apply")

STATE_FILENAME = "visibility-gateway-state.json"
_LAN_WITHDRAWAL_RETRY_SECONDS = 12.0
# 管理 API 读取器由适配层注入，回调签名无参数。预算只对本次同步核验调用链有效。
_withdrawal_deadline: ContextVar[float | None] = ContextVar("withdrawal_deadline", default=None)


def _probe_timeout(limit: float) -> float:
    deadline = _withdrawal_deadline.get()
    return limit if deadline is None else max(0.0, min(limit, deadline - time.monotonic()))



class GatewayApplyError(VisibilityPolicyError):
    """路由应用/核实/回滚失败；带阶段与诊断信息。"""

    def __init__(
        self,
        message: str,
        *,
        stage: str = "unknown",
        detail: str = "",
        rolled_back: bool | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.detail = detail
        self.rolled_back = rolled_back
        self.diagnostics = diagnostics or {}


class GatewayIsolationError(GatewayApplyError):
    """工作区 Caddy 归属未知或冲突，当前操作必须停止。"""


def state_path(workspace: Any) -> Path:
    root = getattr(workspace, "root", workspace)
    return Path(root) / "run" / STATE_FILENAME


def read_apply_state(workspace: Any) -> dict[str, Any] | None:
    path = state_path(workspace)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def read_apply_state_strict(workspace: Any) -> dict[str, Any] | None:
    """严格读取 apply state：区分文件不存在与读取/解析异常（BUG-1711/1712）。

    * 状态文件不存在 → 返回 ``None``（有效空状态）；
    * 文件存在但读盘 ``OSError``、JSON 损坏或顶层非 dict → 抛出
      :class:`GatewayApplyError`（``stage="state_unreadable"``），fail-closed
      禁止将读取异常误判为“无阻断/无待撤回记录”。
    """
    path = state_path(workspace)
    try:
        # 直接读，避免 Path.exists() 将权限或 I/O 错误也当成文件不存在。
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GatewayApplyError(
            "读取网关应用状态文件失败", stage="state_unreadable", detail=str(exc)
        ) from exc

    def valid_entry(entry: Any) -> bool:
        if not isinstance(entry, dict):
            return False
        iid = entry.get("instance_id")
        if not isinstance(iid, str) or not iid.strip():
            return False
        if not isinstance(entry.get("previous_static_enabled", False), bool):
            return False
        for field in ("host_port", "previous_host_port"):
            port = entry.get(field)
            if port is not None and (type(port) is not int or not 1 <= port <= 65535):
                return False
        return True

    pending = data.get("pending_route_withdrawals", []) if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("block_reuse", False), bool)
        or not isinstance(pending, list)
        or not all(valid_entry(entry) for entry in pending)
    ):
        raise GatewayApplyError("网关应用状态文件结构非法", stage="state_unreadable")
    return data


def _rewrite_state_root_paths(value: Any, old: str, new: str) -> Any:
    """Boundary-safe rewrite of workspace path strings inside apply state JSON."""
    import re

    if not old or old == new:
        return value
    if isinstance(value, dict):
        return {
            key: _rewrite_state_root_paths(item, old, new)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_rewrite_state_root_paths(item, old, new) for item in value]
    if not isinstance(value, str):
        return value
    out = value
    for sep in ("/", "\\"):
        needle = old + sep
        if needle in out:
            out = out.replace(needle, new + sep)
    return re.sub(re.escape(old) + r"(?![A-Za-z0-9_./\\-])", new, out)


def rebase_apply_state_after_move(
    workspace: Any,
    plan: Any,
    *,
    old_root: str,
    new_root: str,
) -> dict[str, Any]:
    """W09-C12：目录搬迁后把 apply state 的路径/摘要与新编译清单对齐。

    applied_plan 中静态路由 root 等绝对路径随搬迁变化，导致旧 applied_digest
    与重编译 plan.digest() 不相等并触发无谓的全量 apply/reload。仅在原状态为
    verified 且未 block_reuse 时更新清单与摘要；其它异常状态保持原语义。
    """
    state = read_apply_state(workspace)
    if not isinstance(state, dict):
        return {}
    rewritten = _rewrite_state_root_paths(state, old_root, new_root)
    if not isinstance(rewritten, dict):
        return {}
    if "root" in rewritten:
        rewritten["root"] = str(Path(getattr(workspace, "root", workspace)).resolve())
    elif isinstance(rewritten.get("applied_plan"), dict):
        rewritten["root"] = str(Path(getattr(workspace, "root", workspace)).resolve())
    if rewritten.get("status") == "verified" and not rewritten.get("block_reuse"):
        rewritten["applied_plan"] = plan.to_dict()
        rewritten["applied_digest"] = plan.digest()
        rewritten["source_digest"] = None
    rewritten["updated_at"] = now_iso()
    if rewritten != state:
        _write_state(workspace, rewritten)
        return {"rebased": True, "appliedDigest": rewritten.get("applied_digest")}
    return {}


def record_restart_sync(workspace: Any, plan: Any) -> dict[str, Any]:
    """冷启动按当前授权重建路由后同步路由清单与 apply state。

    BUG-1713：全程在统一网关锁内严格读取并更新状态文件，与 ``apply_route_plan``
    及 ``_mark_route_withdraw_pending`` 严格串行化，绝不用旧状态覆盖并发写入的
    ``block_reuse`` 或 ``pending_route_withdrawals``。
    """
    from local_webpage_access.static_gateway import _gateway_mutation_lock
    from local_webpage_access.visibility_routes import write_route_manifest

    lock_ctx = (
        _gateway_mutation_lock(workspace)
        if hasattr(workspace, "static_gateway")
        else contextlib.nullcontext()
    )
    with lock_ctx:
        existing = read_apply_state_strict(workspace)
        if isinstance(existing, dict) and existing.get("block_reuse"):
            write_route_manifest(workspace, plan)
            return {"manifestWritten": True, "statePreserved": True}
        state: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        digest = plan.digest()
        still_verified = (
            state.get("status") == "verified"
            and state.get("applied_digest") == digest
            and not state.get("block_reuse")
        )
        timestamp = now_iso()
        root = getattr(workspace, "root", workspace)
        state.update(
            {
                "root": str(Path(root).resolve()),
                "status": "verified" if still_verified else "restart_unverified",
                "stage": state.get("stage") if still_verified else "restart",
                "applied_digest": digest,
                "source_digest": state.get("source_digest") if still_verified else None,
                "applied_plan": plan.to_dict(),
                "block_reuse": False,
                "error": (
                    state.get("error")
                    if still_verified
                    else "网关冷启动已按当前授权重建路由，尚未完成目标探活核实"
                ),
                "updated_at": timestamp,
            }
        )
        _write_state(workspace, state)
        write_route_manifest(workspace, plan)
        return {"manifestWritten": True, "status": state["status"], "digest": digest}


def _write_state(workspace: Any, payload: dict[str, Any]) -> None:
    path = state_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    tmp.replace(path)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _authorization_key(entry: RouteEntry) -> tuple[Any, ...]:
    """忽略修订号/entry_id 的授权身份键，用于回滚时求当前仍授权路由交集。"""
    return (
        entry.scope,
        entry.access_mode,
        entry.address_family,
        entry.listen_host,
        int(entry.listen_port),
        entry.protocol,
        entry.tls,
        tuple(entry.aliases),
        tuple(entry.hosts),
        tuple(entry.allowed_sources),
        tuple(entry.tls_names),
        entry.serve,
        entry.root,
        entry.workspace_id,
        entry.upstream_host,
        int(entry.upstream_port or 0),
        entry.instance_id or "",
        entry.instance_identity or "",
    )


def _pid_cmdline(pid: int) -> str:
    """跨平台读取进程命令行；Windows 使用 PowerShell Get-CimInstance。"""
    try:
        from local_webpage_access.daemon import read_pid_cmdline

        value = read_pid_cmdline(int(pid))
        if value:
            return value
    except Exception:  # noqa: BLE001
        pass
    if sys.platform == "win32":
        from local_webpage_access.platform_detect import subprocess_hidden_kwargs

        try:
            out = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **subprocess_hidden_kwargs(),
            )
            return (out.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    cmdline = Path(f"/proc/{pid}/cmdline")
    if cmdline.is_file():
        try:
            return cmdline.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            return ""
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-ww", "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return (out.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def assert_workspace_gateway_owned(gateway: Any) -> dict[str, Any]:
    """核实工作区 Caddy 所有权；仅凭端口响应不能确认身份。"""
    ws = getattr(gateway, "ws", None)
    backend = gateway.detect_backend() if hasattr(gateway, "detect_backend") else "caddy"
    if backend != "caddy":
        raise GatewayIsolationError(
            f"当前网关后端为 {backend!r}，无法应用 Caddy 路由清单",
            stage="isolation",
            detail=f"backend={backend}",
        )
    if not hasattr(gateway, "inspect_caddy_owner"):
        return {"owner": "test_double", "workspace_match": True, "admin_alive": True}
    info = gateway.inspect_caddy_owner()
    if not isinstance(info, dict):
        raise GatewayIsolationError("无法读取 Caddy 归属信息", stage="isolation")
    admin_alive = bool(info.get("admin_alive", False))
    owner = info.get("owner")
    workspace_match = bool(info.get("workspace_match", False))
    if admin_alive:
        if owner != "lwa_service_user" or not workspace_match:
            raise GatewayIsolationError(
                "Caddy master 归属未知或不属于当前工作区，停止路由应用",
                stage="isolation",
                detail=f"owner={owner} workspace_match={workspace_match} pid={info.get('pid')}",
                diagnostics={"owner": info},
            )
        pid = info.get("pid")
        if isinstance(pid, int) and pid > 0 and ws is not None:
            cmdline = _pid_cmdline(pid)
            root = str(getattr(ws, "root", ws))
            if not cmdline:
                # 无法读取命令行时不得跳过归属比对（fail-closed）。
                raise GatewayIsolationError(
                    "无法读取 admin 端口响应进程的命令行，不能确认其属于当前工作区 Caddy",
                    stage="isolation",
                    detail=f"pid={pid} cmdline=<empty>",
                    diagnostics={"owner": info},
                )
            if not _cmdline_matches_workspace(cmdline, root):
                raise GatewayIsolationError(
                    "admin 端口响应者不是目标工作区 Caddy 进程",
                    stage="isolation",
                    detail=f"pid={pid} cmdline={cmdline[:200]}",
                    diagnostics={"owner": info},
                )
    elif owner not in (None, "unknown", "none") and not workspace_match:
        raise GatewayIsolationError(
            "Caddy 停止态归属信息冲突，拒绝继续",
            stage="isolation",
            detail=f"owner={owner} workspace_match={workspace_match}",
        )
    return info


def _lock_for(gateway: Any) -> contextlib.AbstractContextManager[Any]:
    ws = getattr(gateway, "ws", None)
    if ws is None:
        return contextlib.nullcontext()
    from local_webpage_access.static_gateway import _gateway_mutation_lock

    return _gateway_mutation_lock(ws)


def _default_global_options(config: Any) -> list[str]:
    options: list[str] = []
    if getattr(config, "gatewayTls", "off") == "internal":
        options.extend(["auto_https disable_redirects", "skip_install_trust"])
    return options


def _default_validate(candidate: Path, caddy_bin: str, timeout: float) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            [caddy_bin, "validate", "--config", str(candidate), "--adapter", "caddyfile"],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    return result.returncode == 0, result.stderr.decode("utf-8", "replace")


def _run_reloader(gateway: Any, reloader: Callable[[], Any] | None) -> tuple[bool, str]:
    fn = reloader or getattr(gateway, "_reload_with_self_heal", None)
    if fn is None:
        return True, ""
    result = fn()
    if isinstance(result, tuple) and len(result) == 2:
        return bool(result[0]), str(result[1])
    if isinstance(result, bool):
        return result, ""
    return True, ""


def _load_runtime_config(gateway: Any) -> Any:
    base = getattr(gateway, "_admin_base_url", None)
    if callable(base):
        url = f"{base()}/config/"
    else:
        ws = getattr(gateway, "ws", None)
        port = (read_admin_port(ws) if ws is not None else None) or 2019
        url = f"http://127.0.0.1:{port}/config/"
    from local_webpage_access.probe import urlopen_direct

    timeout = _probe_timeout(3)
    if not timeout:
        raise TimeoutError("网关撤回核验已超时")
    with urlopen_direct(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _runtime_listener_present(actual: Any, host: str, port: int) -> bool | None:
    """从结构化运行配置判断监听是否存在；无法判断返回 None（不伪报已移除）。"""
    if not isinstance(actual, dict):
        return None
    if "apps" not in actual:
        if _empty_runtime_config_safe(actual):
            return False
        return None
    apps = actual.get("apps")
    if not isinstance(apps, dict):
        return None
    http_app = apps.get("http")
    if http_app in (None, {}):
        return False
    if not isinstance(http_app, dict):
        return None
    servers = http_app.get("servers")
    if servers is None or servers == {}:
        return False
    if not isinstance(servers, dict):
        return None
    target = _norm_addr(str(host).strip("[]"), int(port))
    for server in servers.values():
        if not isinstance(server, dict):
            continue
        for listen in server.get("listen") or []:
            if _parse_listen(str(listen)) == target or _listen_matches(
                str(listen), host, int(port)
            ):
                return True
    return False


def _empty_runtime_config_safe(actual: dict[str, Any]) -> bool:
    """判断不含 apps 的运行配置是否为合法空配置（仅 admin/logging/storage）。"""
    if not set(actual) <= {"admin", "logging", "storage"}:
        return False
    for key, value in actual.items():
        nodes = list(_walk_caddy(value))
        for node in nodes:
            for suspicious in ("servers", "routes", "stale"):
                if node.get(suspicious):
                    return False
            if node.get("handler") in {"reverse_proxy", "file_server"}:
                return False
        if key != "admin":
            for node in nodes:
                if node.get("listen") or node.get("listen_addresses"):
                    return False
    return True


def _flatten_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    return canonical_json(payload)


def _canonical_host(host: str) -> str:
    raw = str(host or "").strip().strip("[]").lower()
    if not raw:
        return ""
    if raw == "*":
        return ""
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return raw


def _norm_addr(host: str, port: int) -> str:
    canonical = _canonical_host(host)
    if ":" in canonical:
        return f"[{canonical}]:{int(port)}"
    return f"{canonical}:{int(port)}"


def _parse_listen(value: str) -> str:
    raw = str(value).strip()
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    # Caddy 标准网络前缀：tcp/ tcp4/ tcp6/ udp/ udp4/ udp6/
    if "/" in raw:
        prefix, rest = raw.split("/", 1)
        if prefix.strip().lower() in {
            "tcp",
            "tcp4",
            "tcp6",
            "udp",
            "udp4",
            "udp6",
            "unix",
        }:
            raw = rest.strip()
    raw = raw.strip()
    if raw.startswith(":"):
        return f":{raw[1:]}"
    if raw.startswith("["):
        end = raw.find("]")
        if end > 0:
            host = raw[1:end]
            port = raw[end + 1 :].lstrip(":")
            try:
                return _norm_addr(host, int(port or 0))
            except ValueError:
                return raw
    if ":" in raw:
        host, port = raw.rsplit(":", 1)
        try:
            return _norm_addr(host, int(port))
        except ValueError:
            return raw
    return raw


def _split_listen_addr(value: str) -> tuple[str, int] | None:
    """把规范化 listen 文本拆为 (host, port)；通配 :port 返回 host 为空串。"""
    text = _parse_listen(value)
    if not text:
        return None
    if text.startswith(":") and text[1:].isdigit():
        return "", int(text[1:])
    if text.startswith("["):
        end = text.find("]")
        if end <= 0 or end + 1 >= len(text) or text[end + 1] != ":":
            return None
        host = _canonical_host(text[1:end])
        port_text = text[end + 2 :]
    else:
        if ":" not in text:
            return None
        host_raw, port_text = text.rsplit(":", 1)
        host = _canonical_host(host_raw)
    try:
        port = int(port_text)
    except ValueError:
        return None
    if port <= 0:
        return None
    return host, port


def _host_wildcard(host: str) -> bool:
    canonical = _canonical_host(host)
    return canonical in ("", "0.0.0.0", "::")


def _listen_matches(actual_listen: str, host: str, port: int) -> bool:
    parsed = _split_listen_addr(actual_listen)
    if parsed is None:
        return False
    actual_host, actual_port = parsed
    if actual_port != int(port):
        return False
    target_host = _canonical_host(host)
    if _host_wildcard(actual_host) or _host_wildcard(target_host):
        # 双栈通配 / 0.0.0.0 / :: 都覆盖同端口的具体地址监听。
        return True
    return actual_host == target_host


def _walk_caddy(node: Any) -> Iterable[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_caddy(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_caddy(item)


def _route_match_paths(route: dict[str, Any]) -> set[str]:
    paths: set[str] = set()
    match = route.get("match")
    if isinstance(match, list):
        for item in match:
            if not isinstance(item, dict):
                continue
            for path in item.get("path") or []:
                paths.add(str(path))
    return paths


def _norm_range(value: Any) -> str:
    raw = str(value)
    try:
        return str(ipaddress.ip_network(raw, strict=False))
    except ValueError:
        return raw


def _remote_ranges_from_match_item(item: dict[str, Any]) -> frozenset[str] | None:
    """返回 match 条件项的 remote_ip 集合； None 表示该项没有任何来源限制。"""
    remote = item.get("remote_ip")
    if remote is None:
        return None
    ranges: set[str] = set()
    if isinstance(remote, dict):
        for rng in remote.get("ranges") or []:
            ranges.add(_norm_range(rng))
    elif isinstance(remote, list):
        for rng_item in remote:
            if isinstance(rng_item, dict):
                for rng in rng_item.get("ranges") or []:
                    ranges.add(_norm_range(rng))
            else:
                ranges.add(_norm_range(rng_item))
    elif isinstance(remote, str):
        ranges.add(_norm_range(remote))
    return frozenset(ranges)


def _match_clauses(node: dict[str, Any]) -> list[tuple[frozenset[str] | None, frozenset[str] | None]]:
    """把 Caddy match 数组展开为 OR 子句 [(paths|None, ranges|None), ...]。

    None 表示该维度不限制（paths=None 匹配所有路径；ranges=None 不限制来源）。
    """
    match = node.get("match")
    if not isinstance(match, list) or not match:
        return [(None, None)]
    clauses: list[tuple[frozenset[str] | None, frozenset[str] | None]] = []
    for item in match:
        if not isinstance(item, dict):
            clauses.append((None, None))
            continue
        raw_paths = [str(p) for p in (item.get("path") or [])]
        paths = frozenset(raw_paths) if raw_paths else None
        clauses.append((paths, _remote_ranges_from_match_item(item)))
    return clauses or [(None, None)]


def _combine_clauses(
    existing: list[tuple[frozenset[str] | None, frozenset[str] | None]],
    incoming: list[tuple[frozenset[str] | None, frozenset[str] | None]],
) -> list[tuple[frozenset[str] | None, frozenset[str] | None]]:
    result: list[tuple[frozenset[str] | None, frozenset[str] | None]] = []
    for paths_a, ranges_a in existing:
        for paths_b, ranges_b in incoming:
            if paths_a is None:
                paths = paths_b
            elif paths_b is None:
                paths = paths_a
            else:
                paths = frozenset(paths_a & paths_b)
            if ranges_a is None:
                ranges = ranges_b
            elif ranges_b is None:
                ranges = ranges_a
            else:
                ranges = frozenset(ranges_a & ranges_b)
            result.append((paths, ranges))
    return result or [(None, None)]


def _clauses_payload(
    clauses: list[tuple[frozenset[str] | None, frozenset[str] | None]],
) -> list[dict[str, list[str] | None]]:
    return [
        {
            "paths": sorted(paths) if paths is not None else None,
            "ranges": sorted(ranges) if ranges is not None else None,
        }
        for paths, ranges in clauses
    ]


def _branch_ranges_match(
    branch: dict[str, Any],
    relevant_paths: set[str] | None,
    expected_ranges: set[str],
) -> bool:
    clauses = branch.get("rangeClauses")
    if not isinstance(clauses, list) or not clauses:
        return set(branch.get("remoteRanges") or []) == expected_ranges
    checked = False
    for clause in clauses:
        paths = clause.get("paths")
        if relevant_paths and paths is not None:
            if not (set(paths) & relevant_paths):
                continue
        checked = True
        ranges = clause.get("ranges")
        if expected_ranges:
            if ranges is None or set(ranges) != expected_ranges:
                return False
        else:
            if ranges is not None:
                return False
    if relevant_paths and not checked:
        return False
    return True


def _collect_proxy_branches(routes: Any) -> list[dict[str, Any]]:
    """按路径分支提取反向代理/静态处理，保留来源限制与 OR 分支条件。

    Caddy 的 match 数组是 OR 语义：任何未带 remote_ip 的分支都可能绕过限制。
    这里用 clauses 保留每个 OR 子句的路径与来源范围，避免只看聚合并集漏判。
    """
    branches: list[dict[str, Any]] = []
    initial: list[tuple[frozenset[str] | None, frozenset[str] | None]] = [(None, None)]

    def walk_routes(
        nodes: Any,
        inherited_paths: frozenset[str],
        inherited_vars: dict[str, str],
        inherited_clauses: list[tuple[frozenset[str] | None, frozenset[str] | None]],
    ) -> None:
        if not isinstance(nodes, list):
            return
        for route in nodes:
            if not isinstance(route, dict):
                continue
            paths = inherited_paths | frozenset(_route_match_paths(route))
            clauses = _combine_clauses(inherited_clauses, _match_clauses(route))
            vars_state = dict(inherited_vars)
            handle = route.get("handle")
            if isinstance(handle, list):
                walk_handlers(handle, paths, vars_state, clauses)
            elif route.get("handler") == "subroute":
                walk_routes(route.get("routes") or [], paths, vars_state, clauses)
            elif route.get("handler"):
                walk_handlers([route], paths, vars_state, clauses)

    def walk_handlers(
        nodes: list[Any],
        paths: frozenset[str],
        inherited_vars: dict[str, str],
        inherited_clauses: list[tuple[frozenset[str] | None, frozenset[str] | None]],
    ) -> None:
        vars_state = dict(inherited_vars)
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_paths = paths | frozenset(_route_match_paths(node))
            node_clauses = _combine_clauses(inherited_clauses, _match_clauses(node))
            handler = node.get("handler")
            if handler == "vars":
                if node.get("lwa_instance_id"):
                    vars_state["instance_id"] = str(node["lwa_instance_id"])
                if node.get("lwa_instance_identity"):
                    vars_state["instance_identity"] = str(node["lwa_instance_identity"])
                continue
            if isinstance(node.get("handle"), list):
                walk_handlers(node["handle"], node_paths, vars_state, node_clauses)
                continue
            if handler == "subroute":
                walk_routes(node.get("routes") or [], node_paths, vars_state, node_clauses)
                continue
            if handler == "reverse_proxy":
                dials: list[str] = []
                for upstream in node.get("upstreams") or []:
                    dial = str((upstream or {}).get("dial") or "")
                    if dial:
                        dials.append(dial)
                union_ranges: set[str] = set()
                for _p, r in node_clauses:
                    if r is not None:
                        union_ranges.update(r)
                branches.append(
                    {
                        "kind": "proxy",
                        "paths": set(node_paths),
                        "dials": dials,
                        "instance_id": vars_state.get("instance_id"),
                        "instance_identity": vars_state.get("instance_identity"),
                        "remoteRanges": sorted(union_ranges),
                        "rangeClauses": _clauses_payload(node_clauses),
                    }
                )
            elif handler == "file_server":
                union_ranges = set()
                for _p, r in node_clauses:
                    if r is not None:
                        union_ranges.update(r)
                branches.append(
                    {
                        "kind": "static",
                        "paths": set(node_paths),
                        "dials": [],
                        "instance_id": vars_state.get("instance_id"),
                        "instance_identity": vars_state.get("instance_identity"),
                        "remoteRanges": sorted(union_ranges),
                        "rangeClauses": _clauses_payload(node_clauses),
                    }
                )

    walk_routes(routes, frozenset(), {}, initial)
    return branches


_CADDY_RESPONSE_HANDLERS = frozenset(
    {"reverse_proxy", "file_server", "static_response", "error", "redir"}
)


def _caddy_node_serves_response(node: dict[str, Any]) -> bool:
    """节点自身或其 handle/subroute 是否最终会响应请求。

    纯 rewrite/vars/headers 等前置处理上的 path 条件只是改写条件，不构成
    对外暴露路径；BUG-1653 的条件 strip_prefix 不能被当作残留别名路径。
    """
    if not isinstance(node, dict):
        return False
    handler = node.get("handler")
    if handler in _CADDY_RESPONSE_HANDLERS:
        return True
    if handler == "subroute":
        return any(
            _caddy_node_serves_response(route)
            for route in (node.get("routes") or [])
            if isinstance(route, dict)
        )
    handle = node.get("handle")
    if isinstance(handle, list):
        return any(
            _caddy_node_serves_response(item)
            for item in handle
            if isinstance(item, dict)
        )
    return False


def _collect_server_info(server: dict[str, Any]) -> dict[str, Any]:
    dials: list[str] = []
    file_servers = 0
    roots: list[str] = []
    paths: set[str] = set()
    remote_ranges: set[str] = set()
    instance_ids: set[str] = set()
    instance_identities: set[str] = set()
    for node in _walk_caddy(server.get("routes") or []):
        if node.get("handler") == "reverse_proxy":
            for upstream in node.get("upstreams") or []:
                dial = str((upstream or {}).get("dial") or "")
                if dial:
                    dials.append(dial)
        if node.get("handler") == "file_server":
            file_servers += 1
        if node.get("handler") == "vars" and node.get("root"):
            roots.append(str(node["root"]).rstrip("/"))
        if node.get("handler") == "vars":
            if node.get("lwa_instance_id"):
                instance_ids.add(str(node["lwa_instance_id"]))
            if node.get("lwa_instance_identity"):
                instance_identities.add(str(node["lwa_instance_identity"]))
        match = node.get("match")
        if isinstance(match, list):
            for item in match:
                if not isinstance(item, dict):
                    continue
                if _caddy_node_serves_response(node):
                    for path in item.get("path") or []:
                        paths.add(str(path))
                remote = item.get("remote_ip")
                if isinstance(remote, dict):
                    for rng in remote.get("ranges") or []:
                        remote_ranges.add(_norm_range(rng))
                elif isinstance(remote, list):
                    for rng in remote:
                        if isinstance(rng, dict):
                            for item_rng in rng.get("ranges") or []:
                                remote_ranges.add(_norm_range(item_rng))
                        else:
                            remote_ranges.add(_norm_range(rng))
                elif isinstance(remote, str):
                    remote_ranges.add(_norm_range(remote))
    return {
        "dials": sorted(dials),
        "fileServers": file_servers,
        "roots": sorted(set(roots)),
        "paths": paths,
        "remoteRanges": remote_ranges,
        "instanceIds": sorted(instance_ids),
        "instanceIdentities": sorted(instance_identities),
        "proxyBranches": _collect_proxy_branches(server.get("routes") or []),
    }


def _listener_routes_mismatch(
    server: dict[str, Any],
    routes: list[RouteEntry],
    listener: str,
    all_aliases: set[str],
) -> str | None:
    """核对单个监听上的分支/上游/别名/来源约束；匹配返回 None。"""
    protocols = {str(route.protocol) for route in routes}
    if len(protocols) > 1:
        return f"监听 {listener} 同时声明多种协议：{sorted(protocols)}"
    expected_tls = "https" in protocols
    actual_tls = bool(server.get("tls_connection_policies"))
    if expected_tls and not actual_tls:
        return f"监听 {listener} 预期 HTTPS 但实际运行配置未启用 TLS 连接策略"
    if not expected_tls and actual_tls:
        return f"监听 {listener} 预期明文 HTTP 但实际运行配置启用了 TLS"
    info = _collect_server_info(server)
    expected_dials: list[str] = []
    expected_static = 0
    expected_roots: list[str] = []
    expected_aliases: set[str] = set()
    expected_sources: set[str] = set()
    expected_instance_ids: set[str] = set()
    expected_instance_identities: set[str] = set()
    self_health = routes[0].scope == "management" and routes[0].excludes_self()
    if self_health:
        entry = routes[0]
        expected_match = {
            "remote_ip": {"ranges": [entry.listen_host]},
            "method": ["GET"],
            "path": ["/api/health"],
            "header": {"Authorization": ["LwaProbe *"]},
        }
        matches = [
            match for node in _walk_caddy(server.get("routes", []))
            for match in node.get("match", []) if "/api/health" in match.get("path", [])
        ]
        if matches != [expected_match]:
            return f"监听 {listener} 自检来源或凭据条件不匹配"
        expected_sources.add(str(ipaddress.ip_network(entry.listen_host)))
        expected_dials.append(f"127.0.0.1:{entry.upstream_port}")
    for route in routes:
        if route.instance_id:
            expected_instance_ids.add(str(route.instance_id))
        if route.instance_identity:
            expected_instance_identities.add(str(route.instance_identity))
        if route.serve == "static":
            expected_static += 1
            expected_aliases.update(route.aliases)
            if route.root:
                expected_roots.append(str(route.root).rstrip("/"))
        else:
            upstream_port = route.upstream_port
            if route.aliases:
                for _alias in route.aliases:
                    expected_dials.append(f"{route.upstream_host}:{upstream_port}")
                    expected_aliases.add(_alias)
            else:
                expected_dials.append(f"{route.upstream_host}:{upstream_port}")
        for source in route.allowed_sources:
            try:
                expected_sources.add(str(ipaddress.ip_network(source, strict=False)))
            except ValueError:
                expected_sources.add(str(source))
    if sorted(expected_instance_ids) != info["instanceIds"]:
        return (
            f"监听 {listener} 实例 ID 身份不匹配：期望 {sorted(expected_instance_ids)}，"
            f"实际 {info['instanceIds']}"
        )
    if sorted(expected_instance_identities) != info["instanceIdentities"]:
        return (
            f"监听 {listener} 实例身份不匹配：期望 {sorted(expected_instance_identities)}，"
            f"实际 {info['instanceIdentities']}"
        )
    if sorted(expected_dials) != info["dials"]:
        return (
            f"监听 {listener} 反向代理上游不匹配：期望 {sorted(expected_dials)}，实际 {info['dials']}"
        )
    for alias in sorted(expected_aliases):
        if f"/{alias}/*" not in info["paths"]:
            return f"监听 {listener} 缺少别名路径 /{alias}/*"
        if f"/{alias}" not in info["paths"]:
            return f"监听 {listener} 缺少别名跳转路径 /{alias}"
    expected_paths = {"/api/health"} if self_health else set()
    for alias in expected_aliases:
        expected_paths.add(f"/{alias}/*")
        expected_paths.add(f"/{alias}")
    unexpected_paths = sorted(info["paths"] - expected_paths)
    if unexpected_paths:
        return f"监听 {listener} 出现残留/未授权路径：{', '.join(unexpected_paths[:5])}"
    # 防止公开入口误带私网别名路径。
    for alias in all_aliases - expected_aliases:
        if f"/{alias}/*" in info["paths"]:
            return f"监听 {listener} 出现未授权别名 /{alias}/*"
    if expected_static:
        if info["fileServers"] < expected_static:
            return f"监听 {listener} 缺少静态 file_server 处理"
        for root in expected_roots:
            if root not in info["roots"]:
                return f"监听 {listener} 静态根目录不匹配：{root}"
    if info["fileServers"] > expected_static:
        return f"监听 {listener} 出现多余 file_server"
    if expected_sources:
        if set(expected_sources) != set(info["remoteRanges"]):
            return (
                f"监听 {listener} 来源限制不匹配：期望 {sorted(expected_sources)}，实际 {sorted(info['remoteRanges'])}"
            )
    elif info["remoteRanges"]:
        return f"监听 {listener} 出现多余来源限制 {sorted(info['remoteRanges'])}"

    # 逐分支核对 alias ↔ 实例身份 ↔ 实际上游，拒绝仅交换两个别名的上游。
    all_branches = info.get("proxyBranches") or []
    branches = [
        branch for branch in all_branches if branch.get("kind", "proxy") == "proxy"
    ]
    static_branches = [
        branch for branch in all_branches if branch.get("kind") == "static"
    ]
    for route in routes:
        if route.serve != "static":
            continue
        expected_static_ranges = {
            _norm_range(source) for source in (route.allowed_sources or ())
        }
        if route.aliases:
            for alias in route.aliases:
                relevant = {f"/{alias}/*"}
                candidates = [
                    branch
                    for branch in static_branches
                    if relevant & set(branch.get("paths") or ())
                ]
                if not candidates:
                    return f"监听 {listener} 缺少静态别名分支 /{alias}/*"
                for branch in candidates:
                    if not _branch_ranges_match(
                        branch, relevant, expected_static_ranges
                    ):
                        return (
                            f"监听 {listener} 静态分支 /{alias}/* 来源限制不匹配："
                            f"期望 {sorted(expected_static_ranges)}"
                        )
        else:
            candidates = [
                branch for branch in static_branches if not set(branch.get("paths") or ())
            ]
            if not candidates:
                return f"监听 {listener} 缺少静态根路径分支"
            for branch in candidates:
                if not _branch_ranges_match(branch, None, expected_static_ranges):
                    return (
                        f"监听 {listener} 静态分支来源限制不匹配："
                        f"期望 {sorted(expected_static_ranges)}"
                    )
    for route in routes:
        if route.serve == "static" or route.upstream_port is None:
            continue
        expected_dial = f"{route.upstream_host}:{route.upstream_port}"
        expected_iid = str(route.instance_id or "")
        expected_identity = str(route.instance_identity or "")
        route_aliases = list(route.aliases)
        expected_route_ranges = {
            _norm_range(source) for source in (route.allowed_sources or ())
        }
        if route_aliases:
            for alias in route_aliases:
                candidates = [
                    branch
                    for branch in branches
                    if f"/{alias}/*" in set(branch.get("paths") or ())
                ]
                if len(candidates) != 1:
                    return (
                        f"监听 {listener} 别名 /{alias}/* 反代分支数量异常：{len(candidates)}"
                    )
                branch = candidates[0]
                if branch.get("dials") != [expected_dial]:
                    return (
                        f"监听 {listener} 别名 /{alias}/* 上游不匹配：期望 {expected_dial}，"
                        f"实际 {branch.get('dials')}"
                    )
                if expected_iid and branch.get("instance_id") != expected_iid:
                    return (
                        f"监听 {listener} 别名 /{alias}/* 实例 ID 不匹配：期望 {expected_iid}，"
                        f"实际 {branch.get('instance_id')}"
                    )
                if expected_identity and branch.get("instance_identity") != expected_identity:
                    return (
                        f"监听 {listener} 别名 /{alias}/* 实例身份不匹配：期望 {expected_identity}，"
                        f"实际 {branch.get('instance_identity')}"
                    )
                actual_ranges = set(branch.get("remoteRanges") or [])
                if not _branch_ranges_match(
                    branch, {f"/{alias}/*"}, expected_route_ranges
                ):
                    return (
                        f"监听 {listener} 别名 /{alias}/* 来源限制不匹配："
                        f"期望 {sorted(expected_route_ranges)}，实际 {sorted(actual_ranges)}"
                    )
        else:
            candidates = [
                branch
                for branch in branches
                if not set(branch.get("paths") or ())
                and branch.get("dials") == [expected_dial]
                and (not expected_iid or branch.get("instance_id") == expected_iid)
                and (
                    not expected_identity
                    or branch.get("instance_identity") == expected_identity
                )
            ]
            if len(candidates) != 1:
                return (
                    f"监听 {listener} 反代分支与实例/上游映射不匹配："
                    f"期望 {expected_dial} / {expected_iid or '-'} / {expected_identity or '-'}"
                )
            actual_ranges = set(candidates[0].get("remoteRanges") or [])
            if not _branch_ranges_match(candidates[0], None, expected_route_ranges):
                return (
                    f"监听 {listener} 来源限制不匹配（可能存在未限制来源的分支）："
                    f"期望 {sorted(expected_route_ranges)}，实际 {sorted(actual_ranges)}"
                )
    return None


def _structured_runtime_diagnostics(
    actual: dict[str, Any], plan: RoutePlan
) -> dict[str, Any]:
    """逐监听核对结构化运行配置，返回每条监听的状态与全局差异。"""
    apps = actual.get("apps")
    if not isinstance(apps, dict):
        detail = "运行配置缺少 apps 结构"
        return {
            "matched": False,
            "detail": detail,
            "listeners": {},
            "globalIssues": [detail],
            "unattributableIssues": [detail],
        }
    http_app = apps.get("http") or {}
    servers = http_app.get("servers") if isinstance(http_app, dict) else None
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        detail = "运行配置 servers 结构非法"
        return {
            "matched": False,
            "detail": detail,
            "listeners": {},
            "globalIssues": [detail],
            "unattributableIssues": [detail],
        }
    actual_listeners: dict[str, dict[str, Any]] = {}
    for _name, server in servers.items():
        if not isinstance(server, dict):
            continue
        for listen in server.get("listen") or []:
            key = _parse_listen(str(listen))
            if key in actual_listeners:
                detail = f"运行配置监听重复：{key}"
                return {
                    "matched": False,
                    "detail": detail,
                    "listeners": {},
                    "globalIssues": [detail],
                    "unattributableIssues": [detail],
                }
            actual_listeners[key] = server
    expected_by_listener: dict[str, list[RouteEntry]] = {}
    for route in plan.routes:
        key = _norm_addr(route.listen_host, route.listen_port)
        expected_by_listener.setdefault(key, []).append(route)
    listener_status: dict[str, dict[str, Any]] = {}
    issues: list[str] = []
    unattributable: list[str] = []
    for listener, routes in expected_by_listener.items():
        server = actual_listeners.get(listener)
        if server is None:
            detail = f"运行配置缺少监听：{listener}"
            listener_status[listener] = {"matched": False, "detail": detail}
            if detail not in issues:
                issues.append(detail)
            continue
        detail = _listener_routes_mismatch(server, routes, listener, all_aliases={alias for route in plan.routes for alias in route.aliases})
        listener_status[listener] = {"matched": detail is None, "detail": detail or ""}
        if detail and detail not in issues:
            issues.append(detail)
    for extra in sorted(set(actual_listeners) - set(expected_by_listener)):
        extra_detail = f"运行配置存在多余监听：{extra}"
        issues.append(extra_detail)
        unattributable.append(extra_detail)
    # HTTPS 内部证书策略必须覆盖所有期望主体；禁止 caddy adapt 静默丢弃前序
    # 站点 subjects 导致某些 IP 走公网 ACME。
    expected_https: set[str] = set()
    for route in plan.routes:
        if route.protocol != "https":
            continue
        for candidate in (route.listen_host, *route.hosts, *route.tls_names):
            raw = str(candidate or "").strip().strip("[]").lower()
            if raw:
                expected_https.add(raw)
    if expected_https:
        tls_app = apps.get("tls") or {}
        automation = tls_app.get("automation") if isinstance(tls_app, dict) else {}
        policies = automation.get("policies") if isinstance(automation, dict) else None
        covered: set[str] = set()
        if isinstance(policies, list):
            for policy in policies:
                if not isinstance(policy, dict):
                    continue
                issuers = policy.get("issuers") or []
                internal = any(
                    isinstance(issuer, dict) and issuer.get("module") == "internal"
                    for issuer in issuers
                )
                if not internal:
                    continue
                for subject in policy.get("subjects") or []:
                    covered.add(str(subject).strip().strip("[]").lower())
        missing_tls = sorted(expected_https - covered)
        if missing_tls:
            issues.append(
                "运行配置 TLS internal 证书策略缺少主体：" + ", ".join(missing_tls[:8])
            )
            # W08-B07.3：把缺失主体归因到受影响监听，避免该实例仍推荐 HTTPS 地址，
            # 也避免其他健康实例继承本次 TLS 故障。
            for subject in missing_tls:
                affected: set[str] = set()
                for route in plan.routes:
                    if route.protocol != "https":
                        continue
                    route_subjects = {
                        str(candidate or "").strip().strip("[]").lower()
                        for candidate in (route.listen_host, *route.hosts, *route.tls_names)
                        if str(candidate or "").strip()
                    }
                    if subject in route_subjects:
                        affected.add(_norm_addr(route.listen_host, route.listen_port))
                if not affected:
                    unattributable.append(
                        f"TLS internal 证书策略缺少未归属主体：{subject}"
                    )
                for listener in affected:
                    previous = listener_status.get(listener)
                    tls_detail = (
                        f"监听 {listener} 的 TLS internal 证书策略缺少主体：{subject}"
                    )
                    if previous is None or previous.get("matched"):
                        listener_status[listener] = {
                            "matched": False,
                            "detail": tls_detail,
                        }
                    elif tls_detail not in str(previous.get("detail") or ""):
                        listener_status[listener] = {
                            "matched": False,
                            "detail": f"{previous.get('detail')}；{tls_detail}",
                        }
    matched = not issues
    return {
        "matched": matched,
        "detail": issues[0] if issues else "",
        "listeners": listener_status,
        "globalIssues": issues,
        "unattributableIssues": unattributable,
    }


def _structured_runtime_match(actual: dict[str, Any], plan: RoutePlan) -> tuple[bool, str]:
    diag = _structured_runtime_diagnostics(actual, plan)
    return bool(diag["matched"]), str(diag["detail"])


def runtime_config_diagnostics(actual: Any, plan: RoutePlan) -> dict[str, Any]:
    """逐监听诊断运行配置，供按实例隔离状态判断（W08-B07）。"""
    keys = {
        _norm_addr(route.listen_host, route.listen_port)
        for route in plan.routes
    }
    if actual is None:
        detail = "运行配置为空"
        return {
            "matched": False,
            "detail": detail,
            "listeners": {key: {"matched": False, "detail": detail} for key in keys},
            "globalIssues": [detail],
            "unattributableIssues": [detail],
        }
    if isinstance(actual, str):
        try:
            actual = json.loads(actual)
        except json.JSONDecodeError:
            ok, detail = runtime_config_matches(actual, plan)
            return {
                "matched": ok,
                "detail": detail,
                "listeners": {
                    key: {"matched": ok, "detail": "" if ok else detail} for key in keys
                },
                "globalIssues": [] if ok else [detail],
                "unattributableIssues": [] if ok else [detail],
            }
    if not isinstance(actual, dict):
        detail = "运行配置结构未知"
        return {
            "matched": False,
            "detail": detail,
            "listeners": {key: {"matched": False, "detail": detail} for key in keys},
            "globalIssues": [detail],
            "unattributableIssues": [detail],
        }
    if "apps" in actual:
        return _structured_runtime_diagnostics(actual, plan)
    ok, detail = runtime_config_matches(actual, plan)
    return {
        "matched": ok,
        "detail": detail,
        "listeners": {
            key: {"matched": ok, "detail": "" if ok else detail} for key in keys
        },
        "globalIssues": [] if ok else [detail],
        "unattributableIssues": [] if ok else [detail],
    }


def runtime_config_matches(actual: Any, plan: RoutePlan) -> tuple[bool, str]:
    """对比运行配置与清单；真实 Caddy JSON 必须逐监听/上游/别名/静态根核实。"""
    if actual is None:
        return False, "运行配置为空"
    if isinstance(actual, str):
        try:
            actual = json.loads(actual)
        except json.JSONDecodeError:
            if plan.digest_marker() not in actual:
                return False, "运行配置不是合法 JSON 且缺少清单摘要"
            # 非 JSON 文本至少不能仅凭摘要通过：必须同时包含所有预期监听与上游。
            text = actual
            for route in plan.routes:
                addr = _norm_addr(route.listen_host, route.listen_port)
                if addr not in text and f"{route.listen_host}:{route.listen_port}" not in text:
                    return False, f"运行配置缺少监听 {addr}"
                if route.serve == "proxy" and route.upstream_port is not None:
                    expected = f"{route.upstream_host}:{route.upstream_port}"
                    if expected not in text:
                        return False, f"运行配置缺少上游 {expected}"
            return False, "非结构化文本不能证明路由清单与旧入口清理状态"
    if not isinstance(actual, dict):
        return False, "运行配置结构未知"
    # 真实 Caddy 运行配置（带 apps 结构）绝不允许摘要快捷通过。
    if "apps" in actual:
        return _structured_runtime_match(actual, plan)
    if not plan.routes and _empty_runtime_config_safe(actual):
        return True, ""
    keys = set(actual)
    digest = actual.get("_lwa_plan_digest") or actual.get("digest")
    if digest is not None:
        if digest != plan.digest():
            return False, f"运行配置摘要不匹配：{digest} != {plan.digest()}"
        if keys <= {"_lwa_plan_digest", "digest", "workspace_id", "policy_revision"}:
            return True, ""
        return False, "运行配置含结构化内容但缺少 apps，无法核实清单"
    if "servers" in actual or "listeners" in actual:
        return False, "运行配置结构不完整，无法核实监听与路由"
    text = _flatten_text(actual)
    missing: list[str] = []
    for route in plan.routes:
        host = route.listen_host
        host_token = _norm_addr(host, route.listen_port)
        if host_token not in text and str(route.listen_port) not in text:
            missing.append(f"listen {host_token}")
        if route.serve == "proxy" and route.upstream_port is not None:
            if str(route.upstream_port) not in text:
                missing.append(f"upstream {route.upstream_host}:{route.upstream_port}")
    if missing:
        return False, "运行配置缺少/不匹配：" + ", ".join(missing[:5])
    return False, "非 Caddy apps 结构无法证明路由清单与旧入口清理状态"


def _parse_lsof_socket_address(
    value: str, *, address_type: str = ""
) -> tuple[str, int] | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end <= 0:
            return None
        host = raw[1:end]
        port_text = raw[end + 1 :].lstrip(":")
    else:
        if ":" not in raw:
            return None
        host, port_text = raw.rsplit(":", 1)
    host = str(host).strip().strip("[]")
    if host == "*":
        # W08-B07.4：lsof -Fpcn 对 IPv4/IPv6 通配监听都输出 n*:port；
        # 必须结合 -Fpcnt 的 tIPv4/tIPv6 才能确定地址族，无法确认时保留 *。
        kind = str(address_type or "").strip().lower()
        if kind == "ipv4":
            host = "0.0.0.0"
        elif kind == "ipv6":
            host = "::"
        else:
            host = "*"
    try:
        port = int(port_text)
    except ValueError:
        return None
    return _canonical_host(host) or host, port


def _lsof_listeners_for_port(port: int) -> list[dict[str, Any]] | None:
    """用 lsof 列出指定端口所有 LISTEN 进程；lsof 不可用/失败返回 None（未知）。"""
    lsof = shutil.which("lsof")
    timeout = _probe_timeout(3)
    if not lsof or not timeout:
        return None
    try:
        proc = subprocess.run(
            [lsof, "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-Fpcnt"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode not in (0, 1):
        return None
    entries: list[dict[str, Any]] = []
    pid = ""
    command = ""
    address_type = ""
    for line in proc.stdout.splitlines():
        if line.startswith("p"):
            pid = line[1:].strip()
            command = ""
            address_type = ""
        elif line.startswith("c"):
            command = line[1:].strip()
        elif line.startswith("f"):
            address_type = ""
        elif line.startswith("t"):
            address_type = line[1:].strip()
        elif line.startswith("n"):
            parsed = _parse_lsof_socket_address(line[1:], address_type=address_type)
            if parsed is None:
                continue
            host, parsed_port = parsed
            if parsed_port == int(port):
                family = _address_family(host)
                if host == "*":
                    family = 0
                entries.append(
                    {
                        "pid": pid,
                        "command": command,
                        "host": host,
                        "port": parsed_port,
                        "addressType": address_type,
                        "family": family,
                    }
                )
    return entries


def _address_family(host: str) -> int:
    try:
        return ipaddress.ip_address(host).version
    except ValueError:
        return 0


def gateway_listener_owned(
    host: str,
    port: int,
    *,
    workspace_root: str | None = None,
    expected_pid: int | None = None,
) -> bool | None:
    """判断指定地址端口上的 LISTEN 进程是否属于目标工作区 LWA Caddy 网关。

    W08-B07.4：先按目标地址/地址族/覆盖通配地址过滤 lsof 条目，并优先采用精确
    地址匹配；其他地址监听同一端口的进程（例如 127.0.0.1 与 LAN IP）互不干扰。
    提供 workspace_root/expected_pid 时进一步核对进程命令行，避免把其他 Caddy
    实例误认为本工作区网关。
    """
    entries = _lsof_listeners_for_port(int(port))
    if entries is None or not entries:
        return None
    target = _canonical_host(host)
    if target:
        target_family = _address_family(target)
        exact = [
            entry
            for entry in entries
            if _canonical_host(str(entry.get("host") or "")) == target
        ]
        if exact:
            candidates = exact
        else:
            # lsof 已将已知地址族的通配监听解析为 0.0.0.0 或 ::。
            # 单独的 * 缺少覆盖目标地址的证据，即使 PID 匹配也不能确认归属。
            wildcard = {4: "0.0.0.0", 6: "::"}.get(target_family)
            candidates = [
                entry
                for entry in entries
                if _canonical_host(str(entry.get("host") or "")) == wildcard
            ]
        if not candidates:
            return None
    else:
        candidates = entries
    for entry in candidates:
        command = str(entry.get("command") or "").strip().lower()
        basename = os.path.basename(command)
        if "caddy" not in basename and "caddy" not in command:
            continue
        pid_value: int | None = None
        with contextlib.suppress(TypeError, ValueError):
            pid_value = int(str(entry.get("pid") or "").strip())
        if expected_pid is not None and pid_value == int(expected_pid):
            return True
        if workspace_root:
            if pid_value is None or pid_value <= 0:
                continue
            cmdline = _pid_cmdline(pid_value)
            if not cmdline or not _cmdline_matches_workspace(cmdline, str(workspace_root)):
                continue
        return True
    return False


def _cmdline_matches_workspace(cmdline: str, workspace_root: str) -> bool:
    """比较进程命令行是否包含目标工作区路径（Windows 兼容斜杠与大小写）。"""
    if not cmdline or not workspace_root:
        return False
    if workspace_root in cmdline:
        return True
    if sys.platform == "win32":
        norm_root = workspace_root.replace("\\", "/").rstrip("/").casefold()
        norm_cmd = cmdline.replace("\\", "/").casefold()
        return bool(norm_root) and norm_root in norm_cmd
    return False


def _socket_connect_host(host: str) -> str:
    """连接通配地址时改用本机回环地址，兼容 Windows（WinError 10049）。"""
    value = _canonical_host(str(host or "").strip().strip("[]"))
    if value == "0.0.0.0":
        return "127.0.0.1"
    if value == "::":
        return "::1"
    return value


def _check_loopback_listeners(
    plan: RoutePlan, timeout: float = 0.4, workspace: Any = None
) -> list[str]:
    missing: list[str] = []
    seen: set[tuple[str, int]] = set()
    workspace_root = str(getattr(workspace, "root", workspace) or "") or None
    for route in plan.routes:
        host = str(route.listen_host).strip("[]")
        port = int(route.listen_port)
        norm_key = (_canonical_host(host), port)
        if norm_key in seen:
            continue
        seen.add(norm_key)
        label = _norm_addr(route.listen_host, port)
        try:
            with socket.create_connection(
                (_socket_connect_host(host), port), timeout=timeout
            ):
                pass
        except (TimeoutError, socket.timeout):
            # 超时不能视为已验证；Tailscale IPv6 路由由 apply_route_plan
            # 的隔离逻辑移除并保留其他健康入口，其余入口按核实失败回滚。
            missing.append(label)
            continue
        except OSError:
            # 拒绝连接同样进入隔离剪枝；不直接把整条路由视为健康。
            missing.append(label)
            continue
        # TCP 建连成功且运行配置已匹配时，只有明确的第三方监听证据才判失败。
        # lsof 缺失、权限不足或平台不支持会返回 None，不能据此阻断应用和回滚。
        if workspace_root:
            owned = gateway_listener_owned(
                host, port, workspace_root=workspace_root
            )
        else:
            owned = gateway_listener_owned(host, port)
        if owned is False:
            missing.append(label)
    return missing


def _uncovered_routes(plan: RoutePlan, probes: list[dict[str, Any]]) -> list[str]:
    if not probes:
        return [
            f"{route.scope}:{route.entry_id}" for route in plan.routes if route.scope != "management"
        ]
    uncovered: list[str] = []
    for route in plan.routes:
        if route.scope == "management":
            continue
        if not any(_probe_covers_route(probe, route) for probe in probes):
            uncovered.append(f"{route.scope}:{route.entry_id}")
    return uncovered


def _probe_status_ok(probe: dict[str, Any], status: int) -> bool:
    """目标可达状态判定：普通入口接受任意 <500 响应（401/403/404 属应用正常响应）。"""
    accepted = probe.get("accepted_statuses")
    if isinstance(accepted, (list, tuple, set)) and accepted:
        try:
            return int(status) in {int(item) for item in accepted}
        except (TypeError, ValueError):
            pass
    if probe.get("accept_any_status"):
        return 100 <= int(status) < 500
    expected = int(probe.get("expected_status", 200))
    return not expected or int(status) == expected


def _default_probe(
    probe: dict[str, Any],
    timeout: float = 3.0,
    ssl_context: Any = None,
) -> bool:
    """直连目标探针：不经环境代理、不跟随重定向，按探针声明校验状态码。"""
    import http.client

    url = str(probe.get("url") or "")
    parsed = urllib.parse.urlsplit(url)
    if not parsed.hostname or parsed.scheme not in {"http", "https"}:
        return False
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    headers = {str(k): str(v) for k, v in dict(probe.get("headers") or {}).items()}
    expected_headers = {
        str(k).lower(): str(v)
        for k, v in dict(probe.get("expected_headers") or {}).items()
    }
    conn: http.client.HTTPConnection
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(
                parsed.hostname, parsed.port, timeout=timeout, context=ssl_context
            )
        else:
            conn = http.client.HTTPConnection(
                parsed.hostname, parsed.port, timeout=timeout
            )
        with contextlib.closing(conn):
            conn.request("GET", target, headers=headers)
            response = conn.getresponse()
            status = int(response.status)
            response_headers = response.headers
            body = response.read(4096).decode("utf-8", "replace")
    except (TimeoutError, socket.timeout):
        # 超时表示目标入口不可核实，不得当作探针通过。
        return False
    except Exception:  # noqa: BLE001
        return False
    if parsed.scheme == "http" and 300 <= status < 400:
        location = str(response_headers.get("Location") or "").strip().lower()
        if location.startswith("https://"):
            return False
    if not _probe_status_ok(probe, status):
        return False
    for name, expected in expected_headers.items():
        if hasattr(response_headers, "get_all"):
            actual_values = [str(v).strip() for v in (response_headers.get_all(name) or [])]
        else:
            raw_val = response_headers.get(name)
            actual_values = [] if raw_val is None else [str(raw_val).strip()]
        if len(actual_values) != 1 or actual_values[0] != expected.strip():
            return False
    marker = probe.get("marker")
    if marker and str(marker) not in body:
        return False
    forbidden = probe.get("forbidden_marker")
    if forbidden and str(forbidden) in body:
        return False
    return True


def rollback_intersection(
    previous_plan: RoutePlan | None, new_plan: RoutePlan, workspace_id: str
) -> RoutePlan:
    """回滚清单 = 旧清单与当前新清单的授权交集（不恢复已撤回旧授权）。"""
    if previous_plan is None:
        baseline = [
            route
            for route in new_plan.routes
            if route.scope == "local"
        ]
        return RoutePlan(
            workspace_id=workspace_id,
            routes=tuple(sorted(baseline, key=RouteEntry.route_key)),
            policy_revision=new_plan.policy_revision,
        )
    allowed = {_authorization_key(route) for route in new_plan.routes}
    kept = [route for route in previous_plan.routes if _authorization_key(route) in allowed]
    plan = RoutePlan(
        workspace_id=workspace_id,
        routes=tuple(sorted(kept, key=RouteEntry.route_key)),
        policy_revision=previous_plan.policy_revision,
    )
    validate_route_plan(plan)
    return plan


def _rollback_plan(
    previous_plan: RoutePlan | None, new_plan: RoutePlan, workspace_id: str
) -> RoutePlan:
    return rollback_intersection(previous_plan, new_plan, workspace_id)


def _probe_covers_route(probe: dict[str, Any], route: RouteEntry) -> bool:
    try:
        parsed = urllib.parse.urlsplit(str(probe.get("url") or ""))
        port = parsed.port
    except ValueError:
        return False
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    if (
        port != route.listen_port or parsed.scheme != route.protocol
        or parsed.hostname != route.listen_host.strip("[]")
    ):
        return False
    path = parsed.path or "/"
    if route.scope == "management":
        # 管理入口探针固定命中 /api/health；不能被别名/根路径规则过滤掉。
        return path.rstrip("/") == "/api/health"
    if route.aliases:
        return any(
            path == f"/{alias}" or path.startswith(f"/{alias}/")
            for alias in route.aliases
        )
    return path == "/" or path == ""


def _probes_for_plan(
    plan: RoutePlan, probes: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """仅保留覆盖回滚清单仍在授权路由的探测；撤回目标的新入口不再探测。"""
    probe_list = list(probes)
    selected: list[dict[str, Any]] = []
    for probe in probe_list:
        if any(_probe_covers_route(probe, route) for route in plan.routes):
            selected.append(probe)
    return selected


def listener_socket_state(host: str, port: int, timeout: float = 0.4) -> str:
    """返回本机连接探测结果：open / closed / unknown。"""
    probe_host = _socket_connect_host(str(host).strip().strip("[]"))
    try:
        with socket.create_connection((probe_host, int(port)), timeout=timeout):
            return "open"
    except ConnectionRefusedError:
        return "closed"
    except OSError:
        return "unknown"


def listener_closed(host: str, port: int, timeout: float = 0.4) -> bool:
    """只有明确拒绝连接才能证明端口关闭。超时、不可达等情况应继续保留资源。"""
    return listener_socket_state(host, port, timeout) == "closed"


def _listener_entry_label(entry: dict[str, Any], port: int) -> str:
    host = str(entry.get("host") or "")
    display = host
    if host in ("", "*"):
        display = "0.0.0.0"
    if ":" in display and not display.startswith("["):
        display = f"[{display}]"
    label = f"{display}:{int(port)}"
    command = str(entry.get("command") or "").strip()
    if "docker-proxy" in command.lower():
        label += " (docker-proxy)"
    return label


def _withdrawn_listeners_still_open(
    previous_plan: RoutePlan | None,
    attempted_plan: RoutePlan,
    rollback_plan: RoutePlan,
    *,
    timeout: float = 0.4,
    runtime_config: Any = None,
    unknown_lan: set[str] | None = None,
) -> list[str]:
    """回滚后单独核实已撤回/未恢复的监听端口确实关闭。

    * 运行配置仍含旧监听时绝不判成功；
    * 通过 lsof 检测通配地址（0.0.0.0 / ::）与 docker-proxy 等残留监听；
    * 连接探测为 open 或有其他进程监听同端口时保留风险；
    * 超时/不可达在无运行配置佐证时继续按仍开放处理（fail-closed）。
    """
    keep = {
        (_canonical_host(str(route.listen_host)), int(route.listen_port))
        for route in rollback_plan.routes
    }
    candidates: dict[tuple[str, int], tuple[str, bool]] = {}
    non_lan: set[tuple[str, int]] = set()
    for source in (previous_plan, attempted_plan):
        if source is None:
            continue
        for route in source.routes:
            host = str(route.listen_host).strip("[]")
            port = int(route.listen_port)
            canon = _canonical_host(host)
            if (canon, port) not in keep:
                key = (canon, port)
                if route.scope not in ("private", "management") or route.access_mode != "lan":
                    non_lan.add(key)
                is_ts6 = _is_tailscale_ipv6_route(route)
                if key not in candidates:
                    candidates[key] = (host, is_ts6)
                else:
                    prev_host, prev_ts6 = candidates[key]
                    # 仅当该 (host, port) 上所有待撤回路由均为 Tailscale IPv6 时才可豁免 unknown；
                    # 若混有公网或其他路由，必须保持严格 fail-closed。
                    candidates[key] = (prev_host, prev_ts6 and is_ts6)
    still_open: list[str] = []
    lsof_cache: dict[int, list[dict[str, Any]] | None] = {}
    for (canon, port), (host, is_tailscale_ipv6) in candidates.items():
        label = _norm_addr(host, port)
        if not _probe_timeout(timeout):
            still_open.append(label)
            continue
        runtime_present: bool | None = None
        if runtime_config is not None:
            runtime_present = _runtime_listener_present(runtime_config, host, port)
            if runtime_present is True:
                still_open.append(label)
                continue
        if port not in lsof_cache:
            lsof_cache[port] = _lsof_listeners_for_port(port)
        entries = lsof_cache[port]
        if entries:
            target_host = _canonical_host(host)
            target_family = _address_family(target_host)
            labels: list[str] = []
            for entry in entries:
                actual_host = _canonical_host(str(entry.get("host") or ""))
                command = str(entry.get("command") or "").lower()
                is_docker_proxy = "docker-proxy" in command
                family_known = entry.get("family")
                is_wildcard = actual_host in ("0.0.0.0", "::", "") or _host_wildcard(actual_host)
                if actual_host == "" and is_wildcard:
                    # 通配监听缺少地址族证据：无法排除它就是撤回地址，按仍需关注处理。
                    covers_target = True
                elif isinstance(family_known, int) and family_known == 0 and is_wildcard:
                    covers_target = True
                elif is_docker_proxy and actual_host == "::" and target_family == 4:
                    # Linux/macOS 双栈 docker-proxy 绑 [::] 时常同时转发 IPv4 流量。
                    covers_target = True
                else:
                    covers_target = actual_host == target_host or (
                        is_wildcard
                        and (
                            target_family == 0
                            or _address_family(actual_host) == target_family
                        )
                    )
                if not covers_target:
                    # 同端口其他地址的合法/保留监听与本候选撤回地址无关。
                    continue
                candidate_label = _listener_entry_label(entry, port)
                if candidate_label not in labels:
                    labels.append(candidate_label)
            if labels:
                for item in labels:
                    if item not in still_open:
                        still_open.append(item)
                continue
            # 同端口存在其他地址监听（例如保留的 127.0.0.1）但未覆盖本候选：
            # 继续做连接探测，不能直接判为残留或直接放行。
        remaining = _probe_timeout(timeout)
        if not remaining:
            still_open.append(label)
            continue
        socket_state = listener_socket_state(host, port, remaining)
        if not _probe_timeout(timeout):
            still_open.append(label)
            continue
        if socket_state == "closed":
            continue
        if socket_state == "open":
            if label not in still_open:
                still_open.append(label)
            continue
        if (
            socket_state == "unknown"
            and is_tailscale_ipv6
            and runtime_present is False
            and entries is not None
        ):
            # 仅自连结果为 unknown 时才允许结合权威运行配置与 lsof 证据放行；
            # 明确 open 已在上方阻断。
            continue
        if (
            unknown_lan is not None and socket_state == "unknown"
            and (canon, port) not in non_lan
            and runtime_present is False and entries is not None
        ):
            unknown_lan.add(label)
        # unknown：即使运行配置不含旧监听，也无法排除不可见的 root/docker-proxy
        # 进程，继续 fail-closed 保留风险（W08 P1）。
        if label not in still_open:
            still_open.append(label)
    return still_open


def _has_listener_config(actual: Any) -> bool:
    """仅真实运行配置或可核实的空配置可作为 OS 监听核验基线，单独摘要不触发 OS 核验。"""
    return isinstance(actual, dict) and ("apps" in actual or _empty_runtime_config_safe(actual))


def _verify_withdrawal_after_reload(
    previous: RoutePlan, plan: RoutePlan, actual: dict[str, Any], load_runtime: Callable[[], Any],
) -> list[str]:
    """先撤路由，再为 Wi-Fi 短暂掉线造成的 LAN 自连未知留出一次 DHCP 恢复窗口。"""
    # 所有端口共享时限。仅重试纯局域网（private/lan 或 management/lan）且运行配置和系统均无残留的未知项。
    # 明确监听、混合公网/Tailscale、证据缺失或到期仍未知，均走原回滚和阻断流程。
    deadline = time.monotonic() + _LAN_WITHDRAWAL_RETRY_SECONDS
    token = _withdrawal_deadline.set(deadline)
    try:
        while True:
            unknown_lan: set[str] = set()
            unresolved = _withdrawn_listeners_still_open(
                previous, plan, plan, runtime_config=actual, unknown_lan=unknown_lan,
            )
            remaining = deadline - time.monotonic()
            if not unresolved or remaining <= 0 or not unknown_lan.issuperset(unresolved):
                return unresolved
            time.sleep(min(1.0, remaining))
            if deadline - time.monotonic() <= 0:
                return unresolved
            try:
                latest = load_runtime()
                if (time.monotonic() >= deadline or not _has_listener_config(latest)
                        or not runtime_config_matches(latest, plan)[0]):
                    return unresolved
                actual = latest
            except Exception as exc:  # noqa: BLE001 — 无法重新核实则保留风险，交由回滚处理
                log.warning("重试核验撤回的 LAN 入口时读取运行配置失败：%s", exc)
                return unresolved
    finally:
        _withdrawal_deadline.reset(token)


def _is_tailscale_ipv6_route(route: RouteEntry) -> bool:
    return (
        route.scope in ("private", "management")
        and route.access_mode == "tailscale"
        and ":" in str(route.listen_host).strip("[]")
    )


def _route_listen_text(route: RouteEntry) -> str:
    host = str(route.listen_host).strip("[]")
    return f"{host}:{int(route.listen_port)}"


def _tailscale_ipv6_routes_from_listener_failures(
    plan: RoutePlan, failed: Any
) -> list[RouteEntry]:
    if not isinstance(failed, (list, tuple)) or not failed:
        return []
    doomed: dict[str, RouteEntry] = {}
    for raw in failed:
        label = str(raw)
        matched = [
            route
            for route in plan.routes
            if _route_listen_text(route) == label
            or f"[{str(route.listen_host).strip('[]')}]:{int(route.listen_port)}" == label
        ]
        if not matched or not all(_is_tailscale_ipv6_route(route) for route in matched):
            return []
        for route in matched:
            doomed[route.entry_id] = route
    return list(doomed.values())


def _tailscale_ipv6_routes_from_probe_failures(
    plan: RoutePlan, failed_probes: list[dict[str, Any]]
) -> list[RouteEntry]:
    doomed: dict[str, RouteEntry] = {}
    for probe in failed_probes:
        matched = [route for route in plan.routes if _probe_covers_route(probe, route)]
        if not matched or not all(_is_tailscale_ipv6_route(route) for route in matched):
            return []
        for route in matched:
            doomed[route.entry_id] = route
    return list(doomed.values())


def _prune_tailscale_ipv6_routes(plan: RoutePlan, doomed: list[RouteEntry]) -> RoutePlan:
    doomed_ids = {route.entry_id for route in doomed}
    kept = [route for route in plan.routes if route.entry_id not in doomed_ids]
    labels = sorted({_route_listen_text(route) for route in doomed})
    scopes = {route.scope for route in doomed}
    affected = "及".join(
        name for scope, name in (("management", "管理"), ("private", "应用")) if scope in scopes
    )
    pruned = RoutePlan(
        workspace_id=plan.workspace_id,
        routes=tuple(sorted(kept, key=RouteEntry.route_key)),
        policy_revision=plan.policy_revision,
        warnings=plan.warnings
        + (
            f"Tailscale IPv6 自连接不可核实，已移除对应{affected}入口并保留其他入口："
            + ", ".join(labels),
        ),
    )
    validate_route_plan(pruned)
    return pruned


def apply_route_plan(
    gateway: Any,
    plan: RoutePlan,
    *,
    reload_plan: Callable[[], RoutePlan] | None = None,
    render_globals: Iterable[str] | None = None,
    admin_port: int | None = None,
    access_log: Path | str | None = None,
    validator: Callable[[Path, str], Any] | None = None,
    reloader: Callable[[], Any] | None = None,
    runtime_config_loader: Callable[[], Any] | None = None,
    listener_verifier: Callable[[RoutePlan], Any] | None = None,
    target_probes: Iterable[dict[str, Any]] | None = None,
    probe_runner: Callable[[dict[str, Any]], bool] | None = None,
    caddy_bin: str = "caddy",
    timeout: float = 30.0,
    _allow_tailscale_ipv6_prune: bool = True,
    _source_digest: str | None = None,
    _recovery_confirmed_by: str | None = None,
    _recovery_reason: str | None = None,
) -> dict[str, Any]:
    """应用并核实路由清单；任何阶段失败都保留诊断并安全回滚。"""
    validate_route_plan(plan)
    ws = getattr(gateway, "ws", None)
    workspace_id = plan.workspace_id
    with _lock_for(gateway):
        assert_workspace_gateway_owned(gateway)
        recovery_meta: dict[str, Any] | None = None
        is_recovery = False
        existing_state: dict[str, Any] | None = None
        if ws is not None:
            # BUG-1711：锁内严格读取状态文件，读取失败直接中止，且复用已读快照
            # 不做无谓二次盲读，防止瞬时 OSError 把保护字段清为空状态。
            existing_state = read_apply_state_strict(ws)
            if existing_state and existing_state.get("block_reuse"):
                if not _recovery_confirmed_by or not _recovery_reason:
                    raise GatewayApplyError(
                        "上次路由回滚结果未知，已阻止复用；请先人工核对运行网关配置",
                        stage="blocked",
                        diagnostics={"state": existing_state},
                    )
                is_recovery = True
            if reload_plan is not None:
                # 必须在解除 block_reuse 之前完成锁内计划复核，避免并发变化抛出
                # stale_plan 时提前清除阻断状态（BUG-1695）。
                latest = reload_plan()
                if latest is not None and latest.digest() != plan.digest():
                    raise GatewayApplyError(
                        "路由清单在等待网关锁期间已变化，请重新生成预览",
                        stage="stale_plan",
                        detail=f"expected={plan.digest()} latest={latest.digest()}",
                    )
            if is_recovery and _recovery_confirmed_by and _recovery_reason:
                recovery_loader = runtime_config_loader or (
                    lambda: _load_runtime_config(gateway)
                )
                try:
                    recovery_runtime = recovery_loader()
                except Exception as exc:  # noqa: BLE001 — 恢复前必须能读取当前运行配置
                    raise GatewayApplyError(
                        "受保护恢复失败：无法读取当前运行配置",
                        stage="recovery_runtime_unavailable",
                        detail=str(exc),
                        diagnostics={"state": existing_state},
                    ) from exc
                if not isinstance(recovery_runtime, dict):
                    raise GatewayApplyError(
                        "受保护恢复失败：当前运行配置不可核验",
                        stage="recovery_runtime_unavailable",
                        detail=type(recovery_runtime).__name__,
                        diagnostics={"state": existing_state},
                    )
                # BUG-1706：受保护恢复在写备份/渲染/校验/reload/核实全部通过之前，
                # 绝不提前把 block_reuse=False 落盘；仅暂存恢复审计字段待 verified 时提交。
                recovery_started_at = now_iso()
                recovery_meta = {
                    "recovery_confirmed_by": _recovery_confirmed_by.strip(),
                    "recovery_reason": _recovery_reason.strip(),
                    "recovery_started_at": recovery_started_at,
                    "recovery_target_digest": plan.digest(),
                    "recovery_runtime_sha256": _sha256(
                        json.dumps(
                            recovery_runtime,
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                    ),
                }
            current = dict(existing_state) if isinstance(existing_state, dict) else None
        else:
            current = None
        previous_plan = None
        if current and isinstance(current.get("applied_plan"), dict):
            try:
                previous_plan = RoutePlan.from_dict(current["applied_plan"])
            except Exception:  # noqa: BLE001
                previous_plan = None

        main = (
            gateway.main_config_path()
            if hasattr(gateway, "main_config_path")
            else Path(getattr(gateway, "ws").root) / "static-gateway" / "Caddyfile"
        )
        candidate = main.with_name(main.name + ".candidate")
        previous_text = main.read_text(encoding="utf-8") if main.is_file() else None
        backup = main.with_name(main.name + ".prev")
        if previous_text is not None:
            _atomic_write(backup, previous_text)
        effective_admin = admin_port
        if effective_admin is None:
            ws_obj = getattr(gateway, "ws", None)
            effective_admin = (read_admin_port(ws_obj) if ws_obj is not None else None) or 2019
        if access_log is None:
            ws_obj = getattr(gateway, "ws", None)
            access_log = (
                Path(ws_obj.root) / "logs" / "static-access.log" if ws_obj is not None else None
            )
        options = (
            list(render_globals)
            if render_globals is not None
            else _default_global_options(getattr(gateway, "config", None))
        )
        render_config = getattr(gateway, "config", None)
        rate_limit_supported = None
        if render_config is not None:
            rl = getattr(render_config, "staticRateLimit", None)
            rl_enabled = bool(
                rl.get("enabled") if isinstance(rl, dict) else getattr(rl, "enabled", False)
            )
            if rl_enabled and callable(getattr(gateway, "supports_rate_limit", None)):
                try:
                    rate_limit_supported = bool(gateway.supports_rate_limit())
                except Exception:  # noqa: BLE001
                    rate_limit_supported = False
        candidate_text = render_plan_config(
            plan,
            admin_port=int(effective_admin),
            access_log=access_log,
            global_options=options,
            config=render_config,
            rate_limit_supported=rate_limit_supported,
        )
        _atomic_write(candidate, candidate_text)
        state = dict(current or {})
        state.update(
            {
                "updated_at": now_iso(),
                "previous_digest": (current or {}).get("applied_digest"),
                "previous_config_sha256": _sha256(previous_text)
                if previous_text is not None
                else None,
                "previous_backup": str(backup) if previous_text is not None else None,
                "pending_digest": plan.digest(),
                "stage": "candidate_written",
            }
        )
        if ws is not None:
            _write_state(ws, state)

        # 1) 语义校验候选配置
        failure_stage: str | None = None
        failure_detail = ""
        attempted_probe_count = 0
        try:
            if validator is not None:
                verdict = validator(candidate, candidate_text)
                if verdict is False or isinstance(verdict, str):
                    raise GatewayApplyError(
                        "候选 Caddy 配置校验失败",
                        stage="validate",
                        detail=str(verdict or ""),
                    )
            else:
                ok, detail = _default_validate(candidate, caddy_bin, timeout)
                if not ok:
                    raise GatewayApplyError(
                        "候选 Caddy 配置校验失败", stage="validate", detail=detail.strip()
                    )
        except GatewayApplyError as exc:
            failure_stage = "validate"
            failure_detail = exc.detail or str(exc)
        except Exception as exc:  # noqa: BLE001
            failure_stage = "validate"
            failure_detail = str(exc)

        if failure_stage is None:
            # 2) 写入候选为主配置并重载
            _atomic_write(main, candidate_text)
            state["stage"] = "reloaded"
            if ws is not None:
                _write_state(ws, state)
            ok, stderr = _run_reloader(gateway, reloader)
            failure_stage = None
            if not ok:
                failure_stage = "reload"
                failure_detail = stderr
            if failure_stage is None:
                # 3) 核实运行配置
                load_fn = runtime_config_loader or (lambda: _load_runtime_config(gateway))
                try:
                    actual = load_fn()
                    verified, detail = runtime_config_matches(actual, plan)
                except Exception as exc:  # noqa: BLE001
                    verified, detail = False, f"读取运行配置失败：{exc}"
                if not verified:
                    failure_stage = "runtime_mismatch"
                    failure_detail = detail
                else:
                    # 4) 核实实际监听
                    if listener_verifier is not None:
                        check = listener_verifier(plan)
                    else:
                        check = _check_loopback_listeners(plan, workspace=ws)
                    if check is False or (isinstance(check, list) and check):
                        if _allow_tailscale_ipv6_prune:
                            pruned_targets = _tailscale_ipv6_routes_from_listener_failures(
                                plan, check
                            )
                            if pruned_targets:
                                pruned_plan = _prune_tailscale_ipv6_routes(
                                    plan, pruned_targets
                                )
                                return apply_route_plan(
                                    gateway,
                                    pruned_plan,
                                    reload_plan=None,
                                    render_globals=render_globals,
                                    admin_port=admin_port,
                                    access_log=access_log,
                                    validator=validator,
                                    reloader=reloader,
                                    runtime_config_loader=runtime_config_loader,
                                    listener_verifier=listener_verifier,
                                    target_probes=(
                                        _probes_for_plan(pruned_plan, target_probes)
                                        if target_probes is not None
                                        else None
                                    ),
                                    probe_runner=probe_runner,
                                    caddy_bin=caddy_bin,
                                    timeout=timeout,
                                    _allow_tailscale_ipv6_prune=True,
                                    _source_digest=_source_digest or plan.digest(),
                                )
                        failure_stage = "listener"
                        failure_detail = str(check)
                    else:
                        # 5) 核实目标响应（可选）；未执行/未覆盖关键入口时不得伪报已核实
                        probes = list(target_probes or [])
                        attempted_probe_count = len(probes)
                        probe_ssl_context = None
                        if probe_runner is None:
                            ws_probe = getattr(gateway, "ws", None)
                            if ws_probe is not None and any(
                                str(probe.get("url") or "").lower().startswith("https://")
                                for probe in probes
                            ):
                                try:
                                    from local_webpage_access.static_gateway import (
                                        make_https_ssl_context,
                                    )

                                    probe_ssl_context = make_https_ssl_context(ws_probe)
                                except Exception:  # noqa: BLE001
                                    probe_ssl_context = None
                        if probe_runner is not None:
                            run_probe = probe_runner
                        else:
                            def run_probe(probe: dict[str, Any]) -> bool:
                                if probe_ssl_context is not None:
                                    return _default_probe(probe, ssl_context=probe_ssl_context)
                                return _default_probe(probe)
                        failed = [probe for probe in probes if not run_probe(probe)]
                        if failed:
                            if _allow_tailscale_ipv6_prune:
                                pruned_targets = _tailscale_ipv6_routes_from_probe_failures(
                                    plan, failed
                                )
                                if pruned_targets:
                                    pruned_plan = _prune_tailscale_ipv6_routes(
                                        plan, pruned_targets
                                    )
                                    return apply_route_plan(
                                        gateway,
                                        pruned_plan,
                                        reload_plan=None,
                                        render_globals=render_globals,
                                        admin_port=admin_port,
                                        access_log=access_log,
                                        validator=validator,
                                        reloader=reloader,
                                        runtime_config_loader=runtime_config_loader,
                                        listener_verifier=listener_verifier,
                                        target_probes=_probes_for_plan(pruned_plan, probes),
                                        probe_runner=probe_runner,
                                        caddy_bin=caddy_bin,
                                        timeout=timeout,
                                        _allow_tailscale_ipv6_prune=True,
                                        _source_digest=_source_digest or plan.digest(),
                                    )
                            failure_stage = "probe"
                            failure_detail = (
                                f"目标响应核实失败：{len(failed)} 个（"
                                + ", ".join(str(probe.get("url") or "") for probe in failed)
                                + "）"
                            )
                        else:
                            uncovered = _uncovered_routes(plan, probes)
                            targets_verified = bool(probes) and not uncovered
                            withdrawn_open: list[str] = []
                            if previous_plan is not None and _has_listener_config(actual):
                                withdrawn_open = _verify_withdrawal_after_reload(
                                    previous_plan, plan, actual, load_fn,
                                )
                            if withdrawn_open:
                                failure_stage = "withdrawn_listener"
                                failure_detail = (
                                    "已撤回端口仍在监听或未能核实关闭：" + ", ".join(withdrawn_open[:5])
                                )
                            else:
                                # BUG-1703/1706/1711：落盘 verified 前严格读取磁盘最新保护字段
                                # （读失败中止写盘，不以空字典覆盖），保留 pending_route_withdrawals；
                                # 若非本轮受保护恢复却检测到最新磁盘已被标为 block_reuse，不解除阻断。
                                latest_disk_state = (
                                    read_apply_state_strict(ws) if ws is not None else None
                                ) or {}
                                preserved_pending = latest_disk_state.get(
                                    "pending_route_withdrawals"
                                )
                                if (
                                    not (isinstance(preserved_pending, list) and preserved_pending)
                                    and isinstance(existing_state, dict)
                                ):
                                    preserved_pending = existing_state.get(
                                        "pending_route_withdrawals"
                                    )
                                if (
                                    isinstance(preserved_pending, list)
                                    and preserved_pending
                                ):
                                    state["pending_route_withdrawals"] = preserved_pending
                                    source_for_keys = (
                                        latest_disk_state
                                        if latest_disk_state.get("pending_route_withdrawals")
                                        else (existing_state or {})
                                    )
                                    for pkey in (
                                        "pending_instance_id",
                                        "pending_host_port",
                                        "pending_previous_static_enabled",
                                        "pending_previous_host_port",
                                    ):
                                        if pkey in source_for_keys:
                                            state[pkey] = source_for_keys[pkey]
                                if recovery_meta:
                                    state.update(recovery_meta)
                                still_blocked = bool(
                                    not is_recovery
                                    and latest_disk_state.get("block_reuse")
                                )
                                state.update(
                                    {
                                        "status": "unknown" if still_blocked else "verified",
                                        "stage": (
                                            latest_disk_state.get("stage") or "blocked"
                                            if still_blocked
                                            else "verified"
                                        ),
                                        "applied_digest": plan.digest(),
                                        "source_digest": _source_digest,
                                        "applied_plan": plan.to_dict(),
                                        "error": (
                                            latest_disk_state.get("error")
                                            if still_blocked
                                            else None
                                        ),
                                        "block_reuse": still_blocked,
                                        "updated_at": now_iso(),
                                    }
                                )
                                if ws is not None:
                                    write_route_manifest(ws, plan)
                                    _write_state(ws, state)
                                if still_blocked:
                                    raise GatewayApplyError(
                                        "网关状态在应用期间进入阻断态，拒绝覆盖阻断记录",
                                        stage="blocked",
                                        diagnostics={"state": state},
                                    )
                                return {
                                    "ok": True,
                                    "status": "verified",
                                    "digest": plan.digest(),
                                    "runtimeVerified": True,
                                    "listenersVerified": True,
                                    "targetsVerified": targets_verified,
                                    "probesRun": len(probes),
                                    "probesVerified": targets_verified,
                                    "unverifiedRoutes": uncovered,
                                    "configPath": str(main),
                                }


        rollback_plan = _rollback_plan(previous_plan, plan, workspace_id)
        if failure_stage == "validate" and (
            previous_plan is None or rollback_plan.digest() == previous_plan.digest()
        ):
            # 候选校验失败且没有需要撤销的旧路由：主配置保持原样，但记录失败状态；
            # 若本轮是受保护恢复，必须继续保持 block_reuse=True，允许再次发起恢复。
            state.update(
                {
                    "status": "unknown" if is_recovery else "failed",
                    "stage": "validate",
                    "error": failure_detail or "候选 Caddy 配置校验失败",
                    "block_reuse": True if is_recovery else bool(state.get("block_reuse")),
                    "updated_at": now_iso(),
                }
            )
            if ws is not None:
                _write_state(ws, state)
            with contextlib.suppress(OSError):
                if candidate.exists():
                    candidate.unlink()
            raise GatewayApplyError(
                "候选 Caddy 配置校验失败" if not failure_detail else f"候选 Caddy 配置校验失败：{failure_detail}",
                stage="validate",
                detail=failure_detail,
            )

        # ---- 失败：回滚到与当前新清单的交集（不恢复已撤回旧授权） ----
        rollback_text = render_plan_config(
            rollback_plan,
            admin_port=int(effective_admin),
            access_log=access_log,
            global_options=options,
            config=render_config,
            rate_limit_supported=rate_limit_supported,
        )
        rollback_detail = ""
        try:
            _atomic_write(candidate, rollback_text)
            if validator is not None:
                rv = validator(candidate, rollback_text)
                if rv is False or isinstance(rv, str):
                    # 回滚清单是旧已验证清单与当前清单的授权交集（纯子集），
                    # 失败注入下的自定义校验器可能拒绝一切；仍尝试下发安全交集，
                    # 由实际重载结果决定是否收敛成功。
                    if previous_plan is None:
                        raise GatewayApplyError(
                            "回滚配置校验失败", stage="rollback_validate", detail=str(rv or "")
                        )
                    log.warning(
                        "回滚配置被自定义校验器拒绝（%s），按旧清单安全子集继续收敛",
                        rv,
                    )
            else:
                vok, vdetail = _default_validate(candidate, caddy_bin, timeout)
                if not vok:
                    raise GatewayApplyError(
                        "回滚配置校验失败", stage="rollback_validate", detail=vdetail
                    )
            _atomic_write(main, rollback_text)
            rok, rerr = _run_reloader(gateway, reloader)
            if not rok:
                raise GatewayApplyError("回滚重载失败", stage="rollback_reload", detail=rerr)
            rollback_load = runtime_config_loader or (lambda: _load_runtime_config(gateway))
            rollback_actual = rollback_load()
            rollback_verified, rollback_detail = runtime_config_matches(
                rollback_actual, rollback_plan
            )
            if failure_stage == "withdrawn_listener" and not _has_listener_config(rollback_actual):
                raise GatewayApplyError(
                    "回滚后缺少核实旧监听关闭所需的运行配置", stage="rollback_runtime",
                )
            if not rollback_verified:
                raise GatewayApplyError(
                    "回滚后的运行配置与安全交集不匹配",
                    stage="rollback_runtime",
                    detail=rollback_detail,
                )
            rollback_listeners = (
                listener_verifier(rollback_plan)
                if listener_verifier is not None
                else _check_loopback_listeners(rollback_plan, workspace=ws)
            )
            if rollback_listeners is False or (
                isinstance(rollback_listeners, list) and rollback_listeners
            ):
                raise GatewayApplyError(
                    "回滚后的实际监听与安全交集不匹配",
                    stage="rollback_listener",
                    detail=str(rollback_listeners),
                )
            # 回滚只探测回滚清单中仍被授权的路由；已撤回/新目标端口必须已关闭，
            # 不能用原目标探测对关闭的新端口发请求导致回滚被误判失败。
            if target_probes:
                rollback_probes = _probes_for_plan(rollback_plan, target_probes)
                rollback_probe_runner = probe_runner or _default_probe
                # 回滚恢复的是此前已授权的路由，某实例后端停机不是网关故障。
                # 是否豁免由探针执行器按响应与上游监听逐条判定，不按"主应用
                # 阶段失败过"整批跳过，否则来源限制失效也会记为已回滚。
                failed_rollback = [
                    probe
                    for probe in rollback_probes
                    if not rollback_probe_runner(
                        {**probe, "allow_stopped_backend": True}
                        if probe.get("backend_upstream_port")
                        else probe
                    )
                ]
                uncovered_rollback = _uncovered_routes(rollback_plan, rollback_probes)
                if failed_rollback or uncovered_rollback:
                    raise GatewayApplyError(
                        "回滚后的目标响应与安全交集不匹配",
                        stage="rollback_probe",
                        detail=(
                            f"failed={len(failed_rollback)} uncovered={uncovered_rollback}"
                        ),
                    )
            # 仅当运行配置来自真实 Caddy 结构化 JSON 时做 OS 插座核实，
            # 避免测试替身/摘要模式被宿主机无关监听端口误判。
            if _has_listener_config(rollback_actual):
                still_open = _withdrawn_listeners_still_open(
                    previous_plan, plan, rollback_plan, runtime_config=rollback_actual
                )
                if still_open:
                    raise GatewayApplyError(
                        "回滚后已撤回端口仍在监听或未能核实关闭",
                        stage="rollback_withdrawn",
                        detail=", ".join(still_open[:5]),
                    )
        except Exception as exc:  # noqa: BLE001
            rollback_detail = str(exc)
            # 回滚也无法核实：标记未知并阻止复用，不保留“已成功”的假象。
            state.update(
                {
                    "status": "unknown",
                    "stage": "rollback_failed",
                    "error": failure_detail,
                    "block_reuse": True,
                    "updated_at": now_iso(),
                }
            )
            if ws is not None:
                _write_state(ws, state)
            raise GatewayApplyError(
                f"路由应用失败（{failure_stage}），且回滚未完成，状态未知",
                stage="rollback_failed",
                detail=f"{failure_detail}; rollback={rollback_detail}",
                rolled_back=False,
                diagnostics={
                    "failureStage": failure_stage,
                    "failureDetail": failure_detail,
                    "rollbackDetail": rollback_detail,
                    "blockReuse": True,
                    "probesRun": attempted_probe_count,
                },
            ) from exc

        latest_disk_state = (read_apply_state_strict(ws) if ws is not None else None) or {}
        preserved_pending = latest_disk_state.get("pending_route_withdrawals")
        if isinstance(preserved_pending, list) and preserved_pending:
            state["pending_route_withdrawals"] = preserved_pending
            for pkey in (
                "pending_instance_id",
                "pending_host_port",
                "pending_previous_static_enabled",
                "pending_previous_host_port",
            ):
                if pkey in latest_disk_state:
                    state[pkey] = latest_disk_state[pkey]
        keep_blocked = bool(is_recovery or latest_disk_state.get("block_reuse"))
        state.update(
            {
                "status": "unknown" if keep_blocked else "rolled_back",
                "stage": "rolled_back",
                "error": failure_detail,
                "applied_digest": rollback_plan.digest(),
                "source_digest": None,
                "applied_plan": rollback_plan.to_dict(),
                "block_reuse": keep_blocked,
                "updated_at": now_iso(),
            }
        )
        if ws is not None:
            write_route_manifest(ws, rollback_plan)
            _write_state(ws, state)
        with contextlib.suppress(OSError):
            if candidate.exists():
                candidate.unlink()
        raise GatewayApplyError(
            f"路由应用在 {failure_stage} 阶段失败，已安全回滚：{failure_detail}",
            stage=failure_stage,
            detail=failure_detail,
            rolled_back=True,
            diagnostics={
                "failureStage": failure_stage,
                "failureDetail": failure_detail,
                "rolledBack": True,
                "rollbackDigest": rollback_plan.digest(),
                "probesRun": attempted_probe_count,
            },
        )



def recover_blocked_plan(
    gateway: Any,
    plan: RoutePlan,
    *,
    confirmed_by: str,
    reason: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """受保护恢复 block_reuse：记录确认人与原因，核实运行配置后重放给定交集清单。"""
    if not isinstance(confirmed_by, str) or not confirmed_by.strip():
        raise VisibilityPolicyError("受保护恢复必须记录确认人")
    if not isinstance(reason, str) or not reason.strip():
        raise VisibilityPolicyError("受保护恢复必须记录原因")
    validate_route_plan(plan)
    ws = getattr(gateway, "ws", None)
    if ws is None:
        raise GatewayApplyError(
            "受保护恢复需要工作区网关状态文件",
            stage="recovery_requires_workspace",
        )
    state = read_apply_state_strict(ws)
    if not state or not state.get("block_reuse"):
        raise GatewayApplyError(
            "当前路由网关未处于 block_reuse 阻断状态",
            stage="not_blocked",
            diagnostics={"state": state},
        )
    kwargs.pop("_recovery_confirmed_by", None)
    kwargs.pop("_recovery_reason", None)
    return apply_route_plan(
        gateway,
        plan,
        _recovery_confirmed_by=confirmed_by.strip(),
        _recovery_reason=reason.strip(),
        **kwargs,
    )

def conflict_report(plan: RoutePlan) -> list[str]:
    """返回清单校验问题列表（空列表表示无冲突），供预览/诊断使用。"""
    try:
        validate_route_plan(plan)
    except RouteConflictError as exc:
        return [str(exc)]
    return []


__all__ = [
    "GatewayApplyError",
    "GatewayIsolationError",
    "apply_route_plan",
    "assert_workspace_gateway_owned",
    "conflict_report",
    "read_apply_state",
    "read_apply_state_strict",
    "record_restart_sync",
    "rebase_apply_state_after_move",
    "recover_blocked_plan",
    "rollback_intersection",
    "runtime_config_diagnostics",
    "runtime_config_matches",
    "state_path",
]
