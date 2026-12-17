"""访问地址刷新 / 复核的共享编排（IMP-038 / IMP-040）。

供 ``lwa update``、``lwa gateway on``、``lwa doctor --access``、管理页列表旁路
与 daemon reconcile 共用，避免各入口各写一套 refresh/review 时序与结果模型。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

from local_webpage_access.access import (
    AccessReviewReport,
    RefreshReport,
    _extract_host_port_alias,
    refresh_network_entries,
    review_access,
)
from local_webpage_access.config import Config
from local_webpage_access.lan_network import lan_url_host
from local_webpage_access.lan_policy import config_with_latest_lan_policy
from local_webpage_access.logging import get_logger
from local_webpage_access.paths import Workspace
from local_webpage_access.ports import lan_entry_port, resolve_lan_ip
from local_webpage_access.registry import Registry

log = get_logger("access_workflow")

# 管理页 / daemon 节流落盘默认间隔（秒）
DEFAULT_LAN_REFRESH_INTERVAL = 60.0
# resolve_lan_ip 短 TTL 缓存，避免列表接口每请求 UDP 探测
_LAN_IP_CACHE_TTL = 10.0

#: DEV-114：update 后台重启后的 access review 防抖重试间隔（秒）。
#: 容器/静态服务重启后有启动窗口，立即探活会把「还没就绪」误报成 FAIL
#: （实测第二次手动 review 即通过）；首次立即检查后，在 0.5/1/2/4s 各
#: 复查一次，任一次通过即算通过（指数退避式防抖，总窗口 ≤7.5s）。
ACCESS_REVIEW_DEBOUNCE_DELAYS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)

_throttle_lock = threading.Lock()
_inflight = False
_last_refresh_mono: float = 0.0
_last_resolved_lan_ip: str | None = None
_lan_ip_cache: tuple[float, tuple[str, str | None], str | None] | None = None


@dataclass
class AccessPassResult:
    """一次 refresh（+ 可选 review）的编排结果。"""

    refresh: RefreshReport | None = None
    review: AccessReviewReport | None = None
    refresh_error: str | None = None
    review_error: str | None = None
    skipped: bool = False
    skip_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"skipped": self.skipped}
        if self.skip_reason:
            d["skipReason"] = self.skip_reason
        if self.refresh is not None:
            d["refresh"] = self.refresh.to_dict()
        if self.refresh_error:
            d["refreshError"] = self.refresh_error
        if self.review is not None:
            d["review"] = self.review.to_dict()
        if self.review_error:
            d["reviewError"] = self.review_error
        return d


def reset_lan_refresh_throttle_state() -> None:
    """测试钩子：清空节流 / 单飞 / IP 缓存状态。"""
    global _inflight, _last_refresh_mono, _last_resolved_lan_ip, _lan_ip_cache
    with _throttle_lock:
        _inflight = False
        _last_refresh_mono = 0.0
        _last_resolved_lan_ip = None
        _lan_ip_cache = None


def cached_resolve_lan_ip(config: Config, *, ttl: float = _LAN_IP_CACHE_TTL) -> str | None:
    """进程内短 TTL 缓存的 :func:`resolve_lan_ip`。"""
    global _lan_ip_cache
    now = time.monotonic()
    policy = (config.lanIpStrategy, config.manualLanIp)
    cached = _lan_ip_cache
    if cached is not None and cached[1] == policy and (now - cached[0]) <= ttl:
        return cached[2]
    ip = resolve_lan_ip(config)
    _lan_ip_cache = (now, policy, ip)
    return ip


DEFAULT_ACCESS_LOCK_TIMEOUT = 10.0
DEFAULT_ACCESS_LOCK_POLL_INTERVAL = 0.5


def refresh_with_lock_retry(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    timeout: float = DEFAULT_ACCESS_LOCK_TIMEOUT,
    poll_interval: float = DEFAULT_ACCESS_LOCK_POLL_INTERVAL,
) -> RefreshReport:
    """只重试锁竞争实例，并在总等待上限后保留部分完成结果。"""
    config = config_with_latest_lan_policy(workspace, config)
    report = refresh_network_entries(workspace, config, registry)
    if not report.lock_skipped or not report.lan_ip:
        return report
    started = time.monotonic()
    deadline = started + timeout
    other_skipped = dict.fromkeys(iid for iid in report.skipped if iid not in report.lock_skipped)
    while report.lock_skipped:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))
        if time.monotonic() >= deadline:
            break
        if config_with_latest_lan_policy(workspace, config) is not config:
            report.lan_reason = "policy_changed"
            break
        retry = refresh_network_entries(
            workspace, config, registry, instance_ids=set(report.lock_skipped), lan_ip=report.lan_ip,
        )
        report.lock_retries += 1
        report.refreshed.extend(retry.refreshed)
        report.lock_skipped = retry.lock_skipped
        other_skipped.update(dict.fromkeys(iid for iid in retry.skipped if iid not in retry.lock_skipped))
        report.skipped = [*other_skipped, *retry.lock_skipped]
        log.info(
            "访问地址锁竞争重试第 %d 次：仍占用=%s",
            report.lock_retries,
            ", ".join(report.lock_skipped) or "无",
        )
    report.lock_waited = time.monotonic() - started
    return report


def run_access_pass(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    review: bool = True,
    dry_run: bool = False,
    refresh_lock_timeout: float = 0.0,
    refresh_lock_poll_interval: float = DEFAULT_ACCESS_LOCK_POLL_INTERVAL,
) -> AccessPassResult:
    """执行 access refresh，可选轻量 review（update / gateway / doctor 共用）。

    ``dry_run=True`` 时不探测、不写盘。refresh / review 异常彼此独立记录。
    """
    if dry_run:
        return AccessPassResult(skipped=True, skip_reason="dry-run")

    result = AccessPassResult()
    try:
        if refresh_lock_timeout > 0:
            result.refresh = refresh_with_lock_retry(
                workspace,
                config,
                registry,
                timeout=refresh_lock_timeout,
                poll_interval=refresh_lock_poll_interval,
            )
        else:
            result.refresh = refresh_network_entries(workspace, config, registry)
    except Exception as exc:  # noqa: BLE001 — 单步失败不阻断后续 review
        result.refresh_error = str(exc)
        log.warning("access refresh 失败：%s", exc)

    if review:
        try:
            result.review = review_access(workspace, config, registry)
        except Exception as exc:  # noqa: BLE001
            result.review_error = str(exc)
            log.warning("access review 失败：%s", exc)
    return result


@dataclass
class DebouncedReviewResult:
    """防抖 review 的结果：最终报告 + 尝试过程（供 update 报告展示）。

    ``passed_on_attempt`` 为 ``None`` 表示全部尝试仍存在 FAIL/异常——
    返回的是**最后一次**结果，由调用方按原语义报 FAIL（不掩盖真故障）。
    """

    review: AccessReviewReport | None = None
    review_error: str | None = None
    attempts: int = 0
    passed_on_attempt: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "passedOnAttempt": self.passed_on_attempt,
            "review": self.review.to_dict() if self.review is not None else None,
            "reviewError": self.review_error,
        }


def _review_needs_debounce_retry(review: AccessReviewReport | None, error: str | None) -> bool:
    """是否值得防抖重试（DEV-114）：探测**异常**或存在 **FAIL**。

    WARN（LAN 漂移 / IMP-023 别名资源错位等）是真实发现，不是启动窗口
    噪声，重试只会浪费时间——不靠重试洗白。
    """
    if error is not None:
        return True
    return review is not None and review.has_failures


def review_access_with_debounce(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    delays: tuple[float, ...] = ACCESS_REVIEW_DEBOUNCE_DELAYS,
) -> DebouncedReviewResult:
    """立即执行一次 access review；存在 FAIL/异常时按 ``delays`` 防抖重试。

    共 ``1 + len(delays)`` 次尝试（首次立即，其后按 0.5/1/2/4s 间隔）。
    任一次「无 FAIL 且无异常」即通过并返回该次报告；全部失败返回最后
    一次（``passed_on_attempt=None``）。单次探测异常视为可重试的瞬时失败。
    """
    result = DebouncedReviewResult()
    for index in range(len(delays) + 1):
        if index:
            time.sleep(delays[index - 1])
        review: AccessReviewReport | None = None
        error: str | None = None
        try:
            review = review_access(workspace, config, registry)
        except Exception as exc:  # noqa: BLE001 — 单次探测异常可重试
            error = str(exc)
            log.warning("access review 第 %d 次尝试异常：%s", index + 1, exc)
        if not _review_needs_debounce_retry(review, error):
            return DebouncedReviewResult(
                review=review,
                review_error=None,
                attempts=index + 1,
                passed_on_attempt=index + 1,
            )
        result = DebouncedReviewResult(review=review, review_error=error, attempts=index + 1)
        if index < len(delays):
            log.info(
                "access review 第 %d/%d 次仍有 FAIL，%.1fs 后防抖重试（DEV-114 启动窗口）",
                index + 1,
                len(delays) + 1,
                delays[index],
            )
    log.warning(
        "access review 防抖重试 %d 次后仍失败（非启动窗口瞬时问题，请 lwa doctor 复核）",
        result.attempts,
    )
    return result


def _persisted_lan_hosts_differ(
    workspace: Workspace, registry: Registry, lan_ip: str, *, config: Config | None = None,
) -> bool:
    """地址异常或当前可生成的入口缺失时，需要刷新。"""
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if config is not None and uses_visibility_model(config):
        # 新模型不再以 manifest 旧明文 URL 判断漂移，改由可见范围路由同步。
        return False

    for row in registry.list_instances():
        path = workspace.app_manifest_path(row["id"])
        if not path.is_file():
            continue
        try:
            manifest = InstanceManifest.load(path)
        except Exception:  # noqa: BLE001
            continue
        network = manifest.network
        lan_url = network.lanUrl if network else None
        route_url = network.routeUrl if network else None
        if config is not None and (not lan_url or not route_url):
            port, alias, _ = _extract_host_port_alias(manifest, for_review=False)
            if port is not None and (not lan_url or (alias and lan_entry_port(config) and not route_url)):
                return True
        for url in (lan_url, route_url):
            if url and lan_url_host(url) not in (lan_ip, "127.0.0.1", "::1", "localhost"):
                return True
    return False


def maybe_throttled_lan_refresh(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    min_interval: float = DEFAULT_LAN_REFRESH_INTERVAL,
    force: bool = False,
) -> RefreshReport | None:
    """发现 LAN 漂移后节流 + 单飞调用 :func:`refresh_network_entries`（IMP-040 R2/R3）。

    * ``lanIpStrategy=manual``：**不**自动写盘（仅读时合成由 status 负责）。
    * 探测失败（``None``）：不写盘，避免批量写坏 manifest。
    * 同进程最短间隔 ``min_interval``；并发请求只跑一次。
    """
    global _inflight, _last_refresh_mono, _last_resolved_lan_ip

    config = config_with_latest_lan_policy(workspace, config)

    if config.lanIpStrategy == "manual" and not force:
        # 手工策略不自动改写 manifest，但在线 Caddy 的 TLS 主机集合（如 Tailscale
        # 晚于网关上线、地址变化）仍须自愈；该同步幂等，网关关闭时不会被拉起。
        manual_ip = cached_resolve_lan_ip(config)
        from local_webpage_access.access import sync_caddy_tls_bind

        sync_caddy_tls_bind(workspace, config, manual_ip)
        return None

    lan_ip = cached_resolve_lan_ip(config)
    if not lan_ip:
        log.debug("LAN IP 探测失败，跳过节流 refresh（不写盘）")
        from local_webpage_access.access import sync_caddy_tls_bind

        sync_caddy_tls_bind(workspace, config, None)
        return None

    with _throttle_lock:
        drifted = bool(force)
        if not drifted:
            if _last_resolved_lan_ip is not None and _last_resolved_lan_ip != lan_ip:
                drifted = True
            elif _persisted_lan_hosts_differ(workspace, registry, lan_ip, config=config):
                drifted = True
        if not drifted:
            _last_resolved_lan_ip = lan_ip
            heal_caddy_only = True
        else:
            heal_caddy_only = False
            now = time.monotonic()
            if not force and _last_refresh_mono and (now - _last_refresh_mono) < min_interval:
                return None
            if _inflight:
                return None
            _inflight = True

    if heal_caddy_only:
        # issue #44：manifest 已是新 IP 时不再全量刷新，但在线 Caddy 的 TLS
        # 站点块可能仍绑旧 IP（上次刷新漏了 reload，或开机时网络未就绪）。
        from local_webpage_access.access import sync_caddy_tls_bind

        sync_caddy_tls_bind(workspace, config, lan_ip)
        return None

    try:
        report = refresh_network_entries(workspace, config, registry)
        with _throttle_lock:
            _last_refresh_mono = time.monotonic()
            _last_resolved_lan_ip = lan_ip
        return report
    except Exception as exc:  # noqa: BLE001
        log.warning("节流 LAN refresh 失败：%s", exc)
        return None
    finally:
        with _throttle_lock:
            _inflight = False


__all__ = [
    "AccessPassResult",
    "ACCESS_REVIEW_DEBOUNCE_DELAYS",
    "DebouncedReviewResult",
    "DEFAULT_ACCESS_LOCK_POLL_INTERVAL",
    "DEFAULT_ACCESS_LOCK_TIMEOUT",
    "DEFAULT_LAN_REFRESH_INTERVAL",
    "cached_resolve_lan_ip",
    "maybe_throttled_lan_refresh",
    "refresh_network_entries",
    "refresh_with_lock_retry",
    "reset_lan_refresh_throttle_state",
    "review_access",
    "review_access_with_debounce",
    "run_access_pass",
]
