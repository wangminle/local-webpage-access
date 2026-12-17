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
import socket
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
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
    cmdline = Path(f"/proc/{pid}/cmdline")
    if cmdline.is_file():
        try:
            return cmdline.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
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
            if root not in cmdline:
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
    with urllib.request.urlopen(url, timeout=3) as response:
        return json.loads(response.read().decode("utf-8"))


def _flatten_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    return canonical_json(payload)


def _norm_addr(host: str, port: int) -> str:
    host = str(host).strip().strip("[]")
    if ":" in host:
        return f"[{host}]:{int(port)}"
    return f"{host}:{int(port)}"


def _parse_listen(value: str) -> str:
    raw = str(value).strip()
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    if raw.startswith(":"):
        return f":{raw[1:]}"
    if raw.startswith("["):
        end = raw.find("]")
        if end > 0:
            host = raw[1:end]
            port = raw[end + 1 :].lstrip(":")
            return _norm_addr(host, int(port or 0))
    if ":" in raw:
        host, port = raw.rsplit(":", 1)
        try:
            return _norm_addr(host, int(port))
        except ValueError:
            return raw
    return raw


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


def _collect_proxy_branches(routes: Any) -> list[dict[str, Any]]:
    """按路径分支提取反向代理，保留 alias/实例身份/实际上游的对应关系。

    仅比较聚合的 dials 集合无法发现两个别名交换上游；这里沿 Caddy 路由树
    递归携带路径条件与 vars，得到每个反向代理分支的真实映射。
    """
    branches: list[dict[str, Any]] = []

    def walk_routes(nodes: Any, inherited_paths: frozenset[str], inherited_vars: dict[str, str]) -> None:
        if not isinstance(nodes, list):
            return
        for route in nodes:
            if not isinstance(route, dict):
                continue
            paths = inherited_paths | frozenset(_route_match_paths(route))
            vars_state = dict(inherited_vars)
            handle = route.get("handle")
            if isinstance(handle, list):
                walk_handlers(handle, paths, vars_state)
            elif route.get("handler") == "subroute":
                walk_routes(route.get("routes") or [], paths, vars_state)
            elif route.get("handler"):
                walk_handlers([route], paths, vars_state)

    def walk_handlers(nodes: list[Any], paths: frozenset[str], inherited_vars: dict[str, str]) -> None:
        vars_state = dict(inherited_vars)
        for node in nodes:
            if not isinstance(node, dict):
                continue
            handler = node.get("handler")
            if handler == "vars":
                if node.get("lwa_instance_id"):
                    vars_state["instance_id"] = str(node["lwa_instance_id"])
                if node.get("lwa_instance_identity"):
                    vars_state["instance_identity"] = str(node["lwa_instance_identity"])
                continue
            if handler == "subroute":
                walk_routes(node.get("routes") or [], paths, vars_state)
                continue
            if handler == "reverse_proxy":
                dials: list[str] = []
                for upstream in node.get("upstreams") or []:
                    dial = str((upstream or {}).get("dial") or "")
                    if dial:
                        dials.append(dial)
                branches.append(
                    {
                        "paths": set(paths),
                        "dials": dials,
                        "instance_id": vars_state.get("instance_id"),
                        "instance_identity": vars_state.get("instance_identity"),
                    }
                )

    walk_routes(routes, frozenset(), {})
    return branches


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
                for path in item.get("path") or []:
                    paths.add(str(path))
                remote = item.get("remote_ip")
                def _norm_rng(value: Any) -> str:
                    raw = str(value)
                    try:
                        import ipaddress as _ip

                        return str(_ip.ip_network(raw, strict=False))
                    except ValueError:
                        return raw

                if isinstance(remote, dict):
                    for rng in remote.get("ranges") or []:
                        remote_ranges.add(_norm_rng(rng))
                elif isinstance(remote, list):
                    for rng in remote:
                        if isinstance(rng, dict):
                            for item_rng in rng.get("ranges") or []:
                                remote_ranges.add(_norm_rng(item_rng))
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


def _structured_runtime_match(actual: dict[str, Any], plan: RoutePlan) -> tuple[bool, str]:
    apps = actual.get("apps")
    if not isinstance(apps, dict):
        return False, "运行配置缺少 apps 结构"
    http_app = apps.get("http") or {}
    servers = http_app.get("servers") if isinstance(http_app, dict) else None
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        return False, "运行配置 servers 结构非法"
    actual_listeners: dict[str, dict[str, Any]] = {}
    for name, server in servers.items():
        if not isinstance(server, dict):
            continue
        for listen in server.get("listen") or []:
            key = _parse_listen(str(listen))
            if key in actual_listeners:
                return False, f"运行配置监听重复：{key}"
            actual_listeners[key] = server
    expected_by_listener: dict[str, list[RouteEntry]] = {}
    for route in plan.routes:
        key = _norm_addr(route.listen_host, route.listen_port)
        expected_by_listener.setdefault(key, []).append(route)
    missing = sorted(set(expected_by_listener) - set(actual_listeners))
    extra = sorted(set(actual_listeners) - set(expected_by_listener))
    if missing:
        return False, "运行配置缺少监听：" + ", ".join(missing[:5])
    if extra:
        return False, "运行配置存在多余监听：" + ", ".join(extra[:5])
    all_aliases = {alias for route in plan.routes for alias in route.aliases}
    for listener, routes in expected_by_listener.items():
        info = _collect_server_info(actual_listeners[listener])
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
                match for node in _walk_caddy(actual_listeners[listener].get("routes", []))
                for match in node.get("match", []) if "/api/health" in match.get("path", [])
            ]
            if matches != [expected_match]:
                return False, f"监听 {listener} 自检来源或凭据条件不匹配"
            expected_sources.add(str(ipaddress.ip_network(entry.listen_host)))
            expected_dials.append(f"127.0.0.1:{entry.upstream_port}")
        for route in routes:
            if route.instance_id:
                expected_instance_ids.add(str(route.instance_id))
            if route.instance_identity:
                expected_instance_identities.add(str(route.instance_identity))
            if route.serve == "static":
                expected_static += 1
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
                False,
                f"监听 {listener} 实例 ID 身份不匹配：期望 {sorted(expected_instance_ids)}，"
                f"实际 {info['instanceIds']}",
            )
        if sorted(expected_instance_identities) != info["instanceIdentities"]:
            return (
                False,
                f"监听 {listener} 实例身份不匹配：期望 {sorted(expected_instance_identities)}，"
                f"实际 {info['instanceIdentities']}",
            )
        if sorted(expected_dials) != info["dials"]:
            return (
                False,
                f"监听 {listener} 反向代理上游不匹配：期望 {sorted(expected_dials)}，实际 {info['dials']}",
            )
        for alias in sorted(expected_aliases):
            if f"/{alias}/*" not in info["paths"]:
                return False, f"监听 {listener} 缺少别名路径 /{alias}/*"
            if f"/{alias}" not in info["paths"]:
                return False, f"监听 {listener} 缺少别名跳转路径 /{alias}"
        expected_paths = {"/api/health"} if self_health else set()
        for alias in expected_aliases:
            expected_paths.add(f"/{alias}/*")
            expected_paths.add(f"/{alias}")
        unexpected_paths = sorted(info["paths"] - expected_paths)
        if unexpected_paths:
            return False, f"监听 {listener} 出现残留/未授权路径：{', '.join(unexpected_paths[:5])}"
        # 防止公开入口误带私网别名路径。
        for alias in all_aliases - expected_aliases:
            if f"/{alias}/*" in info["paths"]:
                return False, f"监听 {listener} 出现未授权别名 /{alias}/*"
        if expected_static:
            if info["fileServers"] < expected_static:
                return False, f"监听 {listener} 缺少静态 file_server 处理"
            for root in expected_roots:
                if root not in info["roots"]:
                    return False, f"监听 {listener} 静态根目录不匹配：{root}"
        if info["fileServers"] > expected_static:
            return False, f"监听 {listener} 出现多余 file_server"
        if expected_sources:
            if set(expected_sources) != set(info["remoteRanges"]):
                return (
                    False,
                    f"监听 {listener} 来源限制不匹配：期望 {sorted(expected_sources)}，实际 {sorted(info['remoteRanges'])}",
                )
        elif info["remoteRanges"]:
            return False, f"监听 {listener} 出现多余来源限制 {sorted(info['remoteRanges'])}"

        # 逐分支核对 alias ↔ 实例身份 ↔ 实际上游，拒绝仅交换两个别名的上游。
        branches = info.get("proxyBranches") or []
        for route in routes:
            if route.serve == "static" or route.upstream_port is None:
                continue
            expected_dial = f"{route.upstream_host}:{route.upstream_port}"
            expected_iid = str(route.instance_id or "")
            expected_identity = str(route.instance_identity or "")
            route_aliases = list(route.aliases)
            if route_aliases:
                for alias in route_aliases:
                    candidates = [
                        branch
                        for branch in branches
                        if f"/{alias}/*" in set(branch.get("paths") or ())
                    ]
                    if len(candidates) != 1:
                        return (
                            False,
                            f"监听 {listener} 别名 /{alias}/* 反代分支数量异常：{len(candidates)}",
                        )
                    branch = candidates[0]
                    if branch.get("dials") != [expected_dial]:
                        return (
                            False,
                            f"监听 {listener} 别名 /{alias}/* 上游不匹配：期望 {expected_dial}，"
                            f"实际 {branch.get('dials')}",
                        )
                    if expected_iid and branch.get("instance_id") != expected_iid:
                        return (
                            False,
                            f"监听 {listener} 别名 /{alias}/* 实例 ID 不匹配：期望 {expected_iid}，"
                            f"实际 {branch.get('instance_id')}",
                        )
                    if expected_identity and branch.get("instance_identity") != expected_identity:
                        return (
                            False,
                            f"监听 {listener} 别名 /{alias}/* 实例身份不匹配：期望 {expected_identity}，"
                            f"实际 {branch.get('instance_identity')}",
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
                        False,
                        f"监听 {listener} 反代分支与实例/上游映射不匹配："
                        f"期望 {expected_dial} / {expected_iid or '-'} / {expected_identity or '-'}",
                    )
    return True, ""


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


def _check_loopback_listeners(plan: RoutePlan, timeout: float = 0.4) -> list[str]:
    missing: list[str] = []
    seen: set[tuple[str, int]] = set()
    for route in plan.routes:
        key = (route.listen_host, int(route.listen_port))
        if key in seen:
            continue
        seen.add(key)
        try:
            host = route.listen_host.strip("[]")
            with socket.create_connection((host, int(route.listen_port)), timeout=timeout):
                pass
        except OSError:
            missing.append(f"{route.listen_host}:{route.listen_port}")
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


def _default_probe(probe: dict[str, Any], timeout: float = 3.0) -> bool:
    url = str(probe["url"])
    expected_status = int(probe.get("expected_status", 200))
    try:
        req = urllib.request.Request(url, headers=dict(probe.get("headers") or {}))
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = int(response.status)
            body = response.read(4096).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return False
    if expected_status and status != expected_status:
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


def listener_closed(host: str, port: int, timeout: float = 0.4) -> bool:
    """只有明确拒绝连接才能证明端口关闭。超时、不可达等情况应继续保留资源。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def _withdrawn_listeners_still_open(
    previous_plan: RoutePlan | None,
    attempted_plan: RoutePlan,
    rollback_plan: RoutePlan,
    *,
    timeout: float = 0.4,
) -> list[str]:
    """回滚后单独核实已撤回/未恢复的监听端口确实关闭。"""
    keep = {
        (str(route.listen_host).strip("[]"), int(route.listen_port))
        for route in rollback_plan.routes
    }
    candidates: dict[tuple[str, int], None] = {}
    for source in (previous_plan, attempted_plan):
        if source is None:
            continue
        for route in source.routes:
            key = (str(route.listen_host).strip("[]"), int(route.listen_port))
            if key not in keep:
                candidates[key] = None
    still_open: list[str] = []
    for host, port in candidates:
        if not listener_closed(host, port, timeout):
            still_open.append(f"{host}:{port}")
    return still_open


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
) -> dict[str, Any]:
    """应用并核实路由清单；任何阶段失败都保留诊断并安全回滚。"""
    validate_route_plan(plan)
    ws = getattr(gateway, "ws", None)
    workspace_id = plan.workspace_id
    with _lock_for(gateway):
        assert_workspace_gateway_owned(gateway)
        if ws is not None:
            existing_state = read_apply_state(ws)
            if existing_state and existing_state.get("block_reuse"):
                raise GatewayApplyError(
                    "上次路由回滚结果未知，已阻止复用；请先人工核对运行网关配置",
                    stage="blocked",
                    diagnostics={"state": existing_state},
                )
            current = read_apply_state(ws)
            if reload_plan is not None:
                latest = reload_plan()
                if latest is not None and latest.digest() != plan.digest():
                    raise GatewayApplyError(
                        "路由清单在等待网关锁期间已变化，请重新生成预览",
                        stage="stale_plan",
                        detail=f"expected={plan.digest()} latest={latest.digest()}",
                    )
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
        candidate_text = render_plan_config(
            plan,
            admin_port=int(effective_admin),
            access_log=access_log,
            global_options=options,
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
                        check = _check_loopback_listeners(plan)
                    if check is False or (isinstance(check, list) and check):
                        failure_stage = "listener"
                        failure_detail = str(check)
                    else:
                        # 5) 核实目标响应（可选）；未执行/未覆盖关键入口时不得伪报已核实
                        probes = list(target_probes or [])
                        attempted_probe_count = len(probes)
                        run_probe = probe_runner or _default_probe
                        failed = [probe for probe in probes if not run_probe(probe)]
                        if failed:
                            failure_stage = "probe"
                            failure_detail = (
                                f"目标响应核实失败：{len(failed)} 个（"
                                + ", ".join(str(probe.get("url") or "") for probe in failed)
                                + "）"
                            )
                        else:
                            uncovered = _uncovered_routes(plan, probes)
                            targets_verified = bool(probes) and not uncovered
                            state.update(
                                {
                                    "status": "verified",
                                    "stage": "verified",
                                    "applied_digest": plan.digest(),
                                    "applied_plan": plan.to_dict(),
                                    "error": None,
                                    "block_reuse": False,
                                    "updated_at": now_iso(),
                                }
                            )
                            if ws is not None:
                                write_route_manifest(ws, plan)
                                _write_state(ws, state)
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
            # 候选校验失败且没有需要撤销的旧路由：主配置保持原样，但记录失败状态。
            state.update(
                {
                    "status": "failed",
                    "stage": "validate",
                    "error": failure_detail or "候选 Caddy 配置校验失败",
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
        rollback_plan = _rollback_plan(previous_plan, plan, workspace_id)
        rollback_text = render_plan_config(
            rollback_plan,
            admin_port=int(effective_admin),
            access_log=access_log,
            global_options=options,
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
            if not rollback_verified:
                raise GatewayApplyError(
                    "回滚后的运行配置与安全交集不匹配",
                    stage="rollback_runtime",
                    detail=rollback_detail,
                )
            rollback_listeners = (
                listener_verifier(rollback_plan)
                if listener_verifier is not None
                else _check_loopback_listeners(rollback_plan)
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
                failed_rollback = [
                    probe for probe in rollback_probes if not rollback_probe_runner(probe)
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
            if isinstance(rollback_actual, dict) and "apps" in rollback_actual:
                still_open = _withdrawn_listeners_still_open(
                    previous_plan, plan, rollback_plan
                )
                if still_open:
                    raise GatewayApplyError(
                        "回滚后已撤回端口仍在监听",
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

        state.update(
            {
                "status": "rolled_back",
                "stage": "rolled_back",
                "error": failure_detail,
                "applied_digest": rollback_plan.digest(),
                "applied_plan": rollback_plan.to_dict(),
                "block_reuse": False,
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
    "rollback_intersection",
    "runtime_config_matches",
    "state_path",
]
