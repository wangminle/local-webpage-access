"""自有服务启动失败观测与自动拉起熔断（IMP-064.01 / 064.04）。

``run/{manager,daemon,gateway}.json`` 的 ``enabled`` 回归纯用户意图
（§16.2 写入契约）；失败事实由本模块的字段承载：

* ``last_start_error``：最近一次启动失败（message / at / source）；
* ``consecutive_start_failures``：连续失败计数——启动成功（含已在运行
  早退）清零，用户级 ``off`` 重置。

熔断（064.04）只拦 ``updater`` reconcile 的**自动拉起**（连续 ≥3 次且
24h 内），不进 ``start_*``、不挡手动 ``lwa <svc> on``、不约束监督器
KeepAlive / JobRestart。纯函数无 IO 副作用。

存量污染（本 IMP 落地前已写成 ``enabled=false`` 且无失败记录的文件）与
真·用户 off 无法区分，读侧按 disabled 处理、不自动翻回（§16.2）。
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import Any

from local_webpage_access.logging import now_iso

# 连续失败达到该次数且最近一次失败在窗口内 → 熔断自动拉起（064.04）。
START_FAILURE_THRESHOLD = 3
# 熔断冷却窗口：最近一次失败距今超过该秒数则放行再试一次（计数保留）。
START_FAILURE_WINDOW_SECONDS = 24 * 3600

# 网关故障分类（P05.04）：诊断与恢复指引共用同一闭集。
FAILURE_MANUAL_STOP = "manual_stop"
FAILURE_PROCESS_EXIT = "process_exit"
FAILURE_BINARY_MISSING = "binary_missing"
FAILURE_CONFIG_INVALID = "config_invalid"
FAILURE_TLS_ERROR = "tls_error"
FAILURE_RELOAD = "reload_failure"
FAILURE_OWNERSHIP_CONFLICT = "ownership_conflict"
FAILURE_BLOCKED = "blocked"
FAILURE_ROUTE_VERIFY = "route_verify_failed"

# 每类故障的自动重试上限策略（监督器读取）：永久性依赖/配置/归属问题不再盲目重试。
PERMANENT_RECOVERY_CATEGORIES = frozenset(
    {
        FAILURE_BINARY_MISSING,
        FAILURE_CONFIG_INVALID,
        FAILURE_OWNERSHIP_CONFLICT,
        FAILURE_BLOCKED,
    }
)

_FAILURE_GUIDANCE: dict[str, tuple[str, ...]] = {
    FAILURE_MANUAL_STOP: (
        "网关已按用户意图停用，不自动启动；需要时运行 `lwa gateway on`",
    ),
    FAILURE_PROCESS_EXIT: (
        "检查 `logs/caddy-runtime.log` 与 `lwa gateway status`；",
        "确认无外部进程占用后运行 `lwa gateway on` 手动恢复；未安装监管器时不会自动重启",
    ),
    FAILURE_BINARY_MISSING: (
        "安装 Caddy 并确认 `caddy version` 可用（或按 `lwa doctor` 指引修复 PATH），",
        "然后运行 `lwa gateway on`；期间本机管理页仍可访问",
    ),
    FAILURE_CONFIG_INVALID: (
        "运行 `lwa doctor` 检查 local-web.yml 与 static-gateway/Caddyfile 语法和端口配置，",
        "修复后运行 `lwa gateway on`；不会回退到 builtin",
    ),
    FAILURE_TLS_ERROR: (
        "检查 `logs/caddy-runtime.log` 与 `run/caddy-data/` 证书状态并运行 `lwa doctor`，",
        "修复后运行 `lwa gateway on`；TLS 失败不会降级明文",
    ),
    FAILURE_RELOAD: (
        "检查 Caddy admin 端口占用与 `lwa doctor`，确认进程归属后运行 `lwa gateway on`",
    ),
    FAILURE_OWNERSHIP_CONFLICT: (
        "运行 `lwa gateway status` / `lwa doctor` 核对 Caddy admin 端口归属；",
        "禁止接管外部进程或启动 builtin，需先停止冲突进程后手动 `lwa gateway on`",
    ),
    FAILURE_BLOCKED: (
        "运行 `lwa doctor` 查看迁移/恢复阻断原因，修复配置或 registry 后重试 `lwa gateway on`",
    ),
    FAILURE_ROUTE_VERIFY: (
        "恢复后路由/监听/证书核实未通过：运行 `lwa doctor` 与 `lwa access show --json` 核对；",
        "已撤销的 HTTP 分享不会被复活，修复后重试 `lwa gateway on`",
    ),
}


def classify_start_failure(message: str | None) -> str:
    """把启动/恢复错误文本归类到固定故障类别（用于退避、停止条件与指引）。"""
    text = str(message or "").lower()
    if not text:
        return FAILURE_PROCESS_EXIT
    if any(
        token in text
        for token in (
            "非本工作区",
            "外部进程",
            "归属",
            "owner=",
            "孤儿 master",
            "认领",
            "被非 lwa",
            "拒绝停止 builtin",
        )
    ):
        return FAILURE_OWNERSHIP_CONFLICT
    if any(
        token in text
        for token in (
            "path 中的 caddy",
            "caddy 未找到",
            "未找到 caddy",
            "caddy 不存在",
            "caddy 不可用",
            "caddy 版本",
            "no such file",
            "not found",
            "未安装 caddy",
        )
    ):
        return FAILURE_BINARY_MISSING
    if any(
        token in text
        for token in (
            "caddyfile",
            "配置校验",
            "配置无效",
            "语法",
            "adapt",
            "parse",
            "validate",
            "invalid",
        )
    ):
        return FAILURE_CONFIG_INVALID
    if any(
        token in text
        for token in (
            "https 入口",
            "tls",
            "证书",
            "certificate",
            "ca 根",
        )
    ):
        return FAILURE_TLS_ERROR
    if any(token in text for token in ("reload", "重载")):
        return FAILURE_RELOAD
    if any(
        token in text
        for token in (
            "recovery_required",
            "迁移",
            "阻断",
            "blocked",
            "工作区启动守卫",
            "启动守卫",
        )
    ):
        return FAILURE_BLOCKED
    if any(token in text for token in ("路由核实", "探测", "监听", "probe")):
        return FAILURE_ROUTE_VERIFY
    return FAILURE_PROCESS_EXIT


def start_failure_guidance(category: str | None) -> list[str]:
    """返回指定故障类别的可执行恢复步骤；未知类别按进程退出处理。"""
    key = category if category in _FAILURE_GUIDANCE else classify_start_failure(category)
    return list(_FAILURE_GUIDANCE.get(key, _FAILURE_GUIDANCE[FAILURE_PROCESS_EXIT]))


# last_start_error.source 闭集（§16.2）：谁触发了这次启动。
START_FAILURE_SOURCES = frozenset({"manual", "update-restart", "reconcile", "autostart"})


@dataclass
class LastStartError:
    """最近一次启动失败的观测记录（非用户意图）。"""

    message: str
    at: str
    source: str = "manual"

    def to_dict(self) -> dict[str, Any]:
        return {"message": self.message, "at": self.at, "source": self.source}


def parse_last_start_error(data: dict[str, Any]) -> LastStartError | None:
    """从状态文件 JSON 解析 ``last_start_error``；缺失/损坏返回 ``None``。

    旧状态文件无此字段 → ``None``（默认值语义，不做 schema 迁移）。
    """
    raw = data.get("last_start_error")
    if not isinstance(raw, dict):
        return None
    message = raw.get("message")
    if not isinstance(message, str) or not message:
        return None
    at = raw.get("at")
    source = raw.get("source")
    return LastStartError(
        message=message,
        at=str(at) if isinstance(at, str) and at else now_iso(),
        source=str(source) if source in START_FAILURE_SOURCES else "manual",
    )


def parse_consecutive_failures(data: dict[str, Any]) -> int:
    """解析 ``consecutive_start_failures``；缺失/非法按 0。"""
    raw = data.get("consecutive_start_failures", 0)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def record_start_failure(
    state: Any,
    message: str,
    *,
    source: str = "manual",
) -> None:
    """把一次启动失败写入状态对象（调用方负责 ``write_state`` 落盘）。

    仅更新观测字段，不改 ``enabled``（064.02 去污染核心契约）。
    """
    count = int(getattr(state, "consecutive_start_failures", 0) or 0)
    state.consecutive_start_failures = count + 1
    state.last_start_error = LastStartError(
        message=str(message)[:500],
        at=now_iso(),
        source=source if source in START_FAILURE_SOURCES else "manual",
    )
    with contextlib.suppress(Exception):
        state.last_failure_category = classify_start_failure(message)


def clear_start_failures(state: Any) -> None:
    """启动成功 / 用户级 off 时清零失败观测（064.02 / 064.06）。"""
    state.consecutive_start_failures = 0
    state.last_start_error = None
    with contextlib.suppress(Exception):
        state.last_failure_category = None
    for name, empty in (
        ("recovery_attempts", 0),
        ("recovery_next_retry_at", None),
        ("recovery_stopped_reason", None),
    ):
        if hasattr(state, name):
            setattr(state, name, empty)


def has_start_failures(state: Any) -> bool:
    """状态是否携带未清零的失败观测（供「仅在变化时写盘」判断）。"""
    return bool(
        getattr(state, "consecutive_start_failures", 0)
        or getattr(state, "last_start_error", None)
    )


def _parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def start_failure_circuit_open(
    state: Any,
    *,
    now: float | None = None,
    threshold: int = START_FAILURE_THRESHOLD,
    window_seconds: float = START_FAILURE_WINDOW_SECONDS,
) -> bool:
    """064.04 熔断判定（纯函数）：是否应跳过 reconcile 自动拉起。

    连续失败 ≥ ``threshold`` 且最近一次失败距今 ≤ ``window_seconds`` → True。
    冷却过期（>窗口）返回 False（放行再试一次；计数保留，再失败按新 at
    重新熔断）。无失败记录恒 False。
    """
    import time as time_mod

    count = int(getattr(state, "consecutive_start_failures", 0) or 0)
    if count < threshold:
        return False
    err = getattr(state, "last_start_error", None)
    if err is None:
        return False
    at = _parse_iso_ts(getattr(err, "at", None))
    if at is None:
        return False
    now_ts = now if now is not None else time_mod.time()
    return (now_ts - at) <= window_seconds


def failure_note(state: Any) -> str | None:
    """doctor / status 用的失败摘要；无失败记录返回 ``None``。"""
    err = getattr(state, "last_start_error", None)
    if err is None:
        return None
    count = int(getattr(state, "consecutive_start_failures", 0) or 0)
    note = f"上次启动失败：{err.message}（{err.at}，source={err.source}）"
    if count > 1:
        note += f"；连续失败 {count} 次"
    return note


__all__ = [
    "FAILURE_BINARY_MISSING",
    "FAILURE_BLOCKED",
    "FAILURE_CONFIG_INVALID",
    "FAILURE_MANUAL_STOP",
    "FAILURE_OWNERSHIP_CONFLICT",
    "FAILURE_PROCESS_EXIT",
    "FAILURE_RELOAD",
    "FAILURE_ROUTE_VERIFY",
    "FAILURE_TLS_ERROR",
    "LastStartError",
    "PERMANENT_RECOVERY_CATEGORIES",
    "classify_start_failure",
    "START_FAILURE_SOURCES",
    "START_FAILURE_THRESHOLD",
    "START_FAILURE_WINDOW_SECONDS",
    "clear_start_failures",
    "failure_note",
    "has_start_failures",
    "parse_consecutive_failures",
    "parse_last_start_error",
    "record_start_failure",
    "start_failure_circuit_open",
    "start_failure_guidance",
]
