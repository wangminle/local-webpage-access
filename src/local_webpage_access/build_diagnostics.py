"""构建失败分类与探针失败摘要（issue #35 建议 3 / CHK-326）。"""

from __future__ import annotations

import re
from dataclasses import dataclass

_REGISTRY_RE = re.compile(
    r"auth\.docker\.io|registry-1\.docker\.io|registry\.docker\.io|"
    r"failed to fetch anonymous token",
    re.IGNORECASE,
)
_FAIL_MARK_RE = re.compile(
    r"(?:^|\n)(?:#\d+\s+ERROR:|ERROR:|failed to solve|failed to receive status:|E: )",
    re.IGNORECASE,
)
# 收窄：不得把 Docker Hub「failed to fetch anonymous token」误判为 apt（issue #36）。
_APT_FETCH_RE = re.compile(
    r"Unable to fetch some archives|Err:\d+|Failed to fetch \S+://",
    re.IGNORECASE,
)
_OOM_RE = re.compile(
    r"cannot allocate memory|ResourceExhausted|OOMKilled",
    re.IGNORECASE,
)
_KILLED_RE = re.compile(r"\bKilled\b", re.IGNORECASE)
_DISK_RE = re.compile(r"No space left on device", re.IGNORECASE)
# BUG-947：pip/gcc 编译失败常和「Failed to fetch」字样同时出现，但根因是
# 缺编译器或头文件，不是镜像源。必须先于 apt 分类。
_COMPILE_RE = re.compile(
    r"Failed building wheel|error: command|subprocess-exited-with-error|"
    r"fatal error:.*No such file or directory|pcre\.h",
    re.IGNORECASE,
)
# pip / uv / pipenv 在当前索引找不到可用版本。``lwa: 依赖安装失败`` 是 Dockerfile
# 模板在安装命令失败后必定打印的出口提示（命令回显已被 _strip_docker_echo 去掉）。
_PIP_INDEX_RE = re.compile(
    r"No matching distribution found|Could not find a version that satisfies the requirement|"
    r"lwa: 依赖安装失败",
    re.IGNORECASE,
)
_PIP_NET_RE = re.compile(
    r"Connection refused|Failed to establish a new connection|NewConnectionError|"
    r"Read timed out|ReadTimeoutError|ConnectTimeoutError|"
    r"Temporary failure in name resolution|Network is unreachable",
    re.IGNORECASE,
)
# 内置 apt 切源链整体失败后的出口提示，以及「索引里没有这个包」的直接表现。
_APT_CHAIN_RE = re.compile(
    r"lwa: apt 安装失败|Unable to locate package|has no installation candidate",
    re.IGNORECASE,
)
# BUG-1064：BuildKit 守护进程 RPC 中断、Node/npm/Yarn/Corepack 网络类失败。
_BUILDKIT_RPC_RE = re.compile(
    r"failed to receive status:\s*rpc error:\s*code\s*=\s*Unavailable|"
    r"rpc error:\s*code\s*=\s*Unavailable[^\n]*EOF",
    re.IGNORECASE,
)
# BUG-1067：buildx 非默认驱动（docker-container 等）默认不授权 network.host。
_BUILDKIT_HOST_NET_RE = re.compile(
    r"network\.host|network mode \"host\" (?:requires|is not allowed)|"
    r"entitlement[^\n]*network",
    re.IGNORECASE,
)
_NODE_NET_RE = re.compile(
    r"npm (?:error|ERR!) (?:network|code E(?:CONNRESET|TIMEDOUT|NOTFOUND|AI_AGAIN|CONNREFUSED|SOCKET_TIMEOUT))|"
    r"YN0001[^\n]*(?:TLS connect error|Connection reset by peer|ECONNRESET|ETIMEDOUT|ENOTFOUND)|"
    r"syscall:\s*'connect'|"
    r"Connection reset by peer",
    re.IGNORECASE,
)
# BUG-1065：容器启动即崩时的异常主因行特征（用于按行截断时优先保留主因上下文）。
_PROBE_ERROR_RE = re.compile(
    r"(?:^|[\s|:])(?:[A-Za-z_]*Error|Exception|FATAL|CRITICAL|Traceback|panic)\b|"
    r"Cannot find module|MODULE_NOT_FOUND|EACCES|ENOENT|EADDRINUSE",
    re.IGNORECASE,
)
# ``set -eux`` 跟踪行（``#8 0.067 + rc=100``）：只是命令回显，不携带分类特征。
# ERROR 行之后 BuildKit 重复回显的步骤尾行不带 ``#N`` 前缀（``0.998 Looking in …``）。
_TRACE_LINE_RE = re.compile(r"^\s*(?:#\d+\s+)?[\d.]+\s+\+\s")
_ECHO_TIME_RE = re.compile(r"^\d+(?:\.\d+)?\s+")
# BuildKit 失败后回显的 Dockerfile 摘录：定位行（``Dockerfile:19`` / ``x.Dockerfile:2``，
# 名字即构建时传入的文件名）、摘录行（``  19 | >>> RUN …``）与分隔线。
_DOCKERFILE_EXCERPT_RE = re.compile(r"^\s*\d+\s+\|")
_EXCERPT_LOCATION_RE = re.compile(r"^[\w.-]*dockerfile[\w.-]*:\d+(?:-\d+)?$", re.IGNORECASE)
_BUILDKIT_RULE_RE = re.compile(r"^-{6}(?:-{14})?$")
# ``failed to solve: process "<长命令>" did not complete successfully: exit code: 1``；
# ``docker buildx build``（非 compose 路径）在行首多一层 ``ERROR: failed to build: ``。
_SOLVE_PROCESS_HEAD_RE = re.compile(r'^(?:ERROR: failed to build: )?failed to solve: process "')
_SOLVE_PROCESS_RE = re.compile(
    r'^((?:ERROR: failed to build: )?failed to solve: process ")(.*)("\s+\S.*)$'
)
_SOLVE_COMMAND_LIMIT = 80


@dataclass(frozen=True)
class FailureHint:
    """分类结果：保留原始证据，并区分 likely / uncertain。"""

    kind: str
    summary: str
    confidence: str = "likely"
    evidence: str = ""

    def __str__(self) -> str:
        return self.summary


def _clip_evidence(blob: str, limit: int = 400) -> str:
    text = blob.strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


def _tail_window(lines: list[str], *, significant: int = 8, hard: int = 40) -> list[str]:
    """步骤前文的末尾窗口：按**非跟踪行**计 ``significant`` 行，总行数不超过 ``hard``。

    ``set -eux`` 下一次失败会连打十余行 ``+ rc=100`` / ``+ [ 100 -eq 124 ]`` /
    ``+ exit 1``，按物理行截尾会把真正的 ``Err:`` / ``Failed to fetch`` 挤出窗口
    （apt 源全部失败时只剩 ``E: Unable to locate package``，归因随之漏判；BUG-1057）。
    窗口内的跟踪行原样保留作上下文。
    """
    positions = [i for i, line in enumerate(lines) if not _TRACE_LINE_RE.match(line)]
    if not positions:
        return lines[-significant:]
    wanted = positions[-significant] if len(positions) >= significant else 0
    return lines[max(wanted, len(lines) - hard) :]


def _failure_region(blob: str) -> str:
    """BUG-682/687：取失败步骤上下文，避免成功 registry 日志抢归因。

    ``failed to solve`` 常只是摘要行，证据在其前；优先从最后一次
    ``#N ERROR:`` / ``ERROR:`` / ``E: `` 截取。真实失败特征（如 ``Killed``）
    常出现在**同一步骤**的 ERROR 行之前——按步骤号保留该步骤此前的有界
    前文；无步骤编号时保留有界前文。其它步骤的日志（如成功的 registry
    拉取）仍被排除，维持 BUG-682 的收窄意图。
    """
    matches = list(_FAIL_MARK_RE.finditer(blob))
    if not matches:
        return blob
    error_marks = [
        m
        for m in matches
        if re.search(r"(?:#\d+\s+ERROR:|ERROR:|E: )", m.group(0), re.IGNORECASE)
    ]
    if not error_marks:
        start = matches[-1].start()
        return _failure_window(blob[:start], step_tag=None) + blob[start:]
    last_error = error_marks[-1]
    step_m = re.search(r"#(\d+)\s+ERROR:", last_error.group(0))
    if step_m is None:
        # ``docker buildx build`` 在 ``#N ERROR:`` 之后还有一行
        # ``ERROR: failed to build: failed to solve: …``：它只是汇总、不带步骤号。
        # 以它定位时窗口落在其前的 Dockerfile 摘录上，步骤输出整段丢失（BUG-1057）。
        for earlier_m in reversed(error_marks[:-1]):
            earlier = re.search(r"#(\d+)\s+ERROR:", earlier_m.group(0))
            if earlier:
                last_error, step_m = earlier_m, earlier
                break
    start = last_error.start()
    return _failure_window(blob[:start], step_tag=step_m) + blob[start:]


def _failure_window(prefix: str, *, step_tag: re.Match | None) -> str:
    lines = prefix.splitlines()
    if step_tag:
        # build.log 是追加写，一份文件里有多次构建，同号的步骤头会出现多次：
        # 只取 ERROR 之前最后一次步骤头之后的输出，即失败的那次构建（BUG-1057）。
        header = re.compile(rf"^#{step_tag.group(1)} \[")
        starts = [i for i, line in enumerate(lines) if header.match(line)]
        if starts:
            lines = lines[starts[-1] :]
        else:
            lines = [line for line in lines if line.startswith(f"#{step_tag.group(1)} ")]
    keep = "\n".join(_tail_window(lines))
    return f"{keep}\n" if keep else ""


_STEP_OUTPUT_RE = re.compile(r"^#\d+\s+\d+(?:\.\d+)?\s+")
_BUILDKIT_META_RE = re.compile(
    r"^#\d+\s+(?:\[|DONE|CACHED|ERROR: process |internal)",
    re.IGNORECASE,
)


def _solve_process_line(line: str, *, for_display: bool) -> str:
    """``failed to solve: process "<命令>" did not complete successfully: exit code: N``。

    命令部分是 Dockerfile 原文回显，不是构建输出：分类时整段去掉，只留结果；
    展示时保留开头一小段并注明已截断，结尾的退出码等信息两种情况都保留。
    ``failed to solve:`` 的其它形态（镜像元数据、ResourceExhausted 等）原样返回。
    """
    head = _SOLVE_PROCESS_HEAD_RE.match(line)
    if not head:
        return line
    match = _SOLVE_PROCESS_RE.match(line)
    # 没有闭合引号的异常形态：整行都按命令回显处理
    outcome = match.group(3) if match else ""
    command = match.group(2) if match else line[head.end() :]
    if not for_display:
        return f"{line[: head.end()]}process{outcome}"
    if len(command) <= _SOLVE_COMMAND_LIMIT and match:
        return line
    note = "…（命令回显已截断，完整命令见 build.log）"
    return f"{line[: head.end()]}{command[:_SOLVE_COMMAND_LIMIT]}{note}{outcome}"


def _strip_docker_echo(region: str, *, drop_trace: bool = False) -> str:
    """去掉 BuildKit 的 RUN 命令回显与 Dockerfile 摘录，只留步骤实际输出。

    失败 RUN 的命令文本里常含「Failed building wheel」等分类正则（CHK-460），
    纯网络失败会被误判为 compile；失败后回显的 Dockerfile 摘录、``failed to
    solve`` 里的命令同理。``drop_trace`` 面向给人看的摘要：另去掉 ``set -x``
    跟踪行、空行，以及 BuildKit 在 ERROR 行之后重复回显的步骤尾行，并保留
    ``failed to solve`` 的命令开头（分类不需要这些）。
    """
    kept: list[str] = []
    seen: set[str] = set()

    def add(line: str, step_payload: str | None = None) -> None:
        """``step_payload`` 非空：步骤自身的输出行（带 ``#N`` 前缀）。

        步骤行不去重——多个源依次失败时会打出内容相同的报错行，都是证据；
        只登记内容。为空：ERROR 行之后 BuildKit 重复回显的尾行（无 ``#N``
        前缀），内容已在步骤行里出现过的丢弃。
        """
        if drop_trace:
            if not line.strip() or _TRACE_LINE_RE.match(line):
                return
            payload = (
                step_payload
                if step_payload is not None
                else _ECHO_TIME_RE.sub("", line.strip(), count=1)
            )
            if step_payload is None and payload in seen:
                return
            seen.add(payload)
        kept.append(_solve_process_line(line, for_display=drop_trace))

    skipping_run_echo = False
    for line in region.splitlines():
        if _STEP_OUTPUT_RE.match(line):
            skipping_run_echo = False
            add(line, _STEP_OUTPUT_RE.sub("", line, count=1))
            continue
        if _BUILDKIT_META_RE.match(line) or (line.startswith("#") and " RUN " in line):
            skipping_run_echo = " RUN " in line or line.rstrip().endswith("\\")
            continue
        if skipping_run_echo:
            if not line.startswith("#") or line.rstrip().endswith("\\"):
                continue
            skipping_run_echo = False
        stripped = line.strip()
        if (
            _BUILDKIT_RULE_RE.match(stripped)
            or stripped.startswith("> [")
            or _DOCKERFILE_EXCERPT_RE.match(line)
            or _EXCERPT_LOCATION_RE.match(stripped)
        ):
            continue
        add(line)
    return "\n".join(kept)


def strip_buildkit_echo(text: str | None, *, drop_trace: bool = False) -> str:
    """构建输出里**失败步骤**的实际输出（供摘要展示；分类与摘要共用同一口径）。"""
    return _strip_docker_echo(_failure_region((text or "").strip()), drop_trace=drop_trace)


def classify_build_failure(text: str | None) -> FailureHint | None:
    """从构建输出识别可行动根因；未命中返回 ``None``。"""
    blob = (text or "").strip()
    if not blob:
        return None
    region = strip_buildkit_echo(blob)
    evidence = _clip_evidence(region)
    if _COMPILE_RE.search(region):
        return FailureHint(
            kind="compile",
            summary=(
                "依赖编译失败（Failed building wheel / gcc / 缺少头文件）。"
                "这不是镜像源不可达。请按日志补 systemDeps 或确认模板已安装对应编译包后重试。"
            ),
            confidence="likely",
            evidence=evidence,
        )
    if _APT_FETCH_RE.search(region):
        return FailureHint(
            kind="apt",
            summary=(
                "镜像源不可达：apt 拉取失败（Failed to fetch / Connection failed）。"
                "可在 local-web.yml 配置 buildMirrors.aptFallbacks / aptRetries / aptTimeout / aptBudget，"
                "或把系统包装入 manifest.systemDeps 走内置切源链后重试构建。"
            ),
            confidence="likely",
            evidence=evidence,
        )
    if _OOM_RE.search(region):
        return FailureHint(
            kind="oom",
            summary=(
                "内存不足：构建输出含 cannot allocate memory / ResourceExhausted / OOMKilled。"
                "请提高 Docker Desktop 内存上限，避免并发构建，或错开长 apt 下载。"
            ),
            confidence="likely",
            evidence=evidence,
        )
    if _DISK_RE.search(region):
        return FailureHint(
            kind="disk",
            summary=(
                "磁盘不足（No space left on device）。"
                "可执行 docker builder prune 清理构建缓存后重试。"
            ),
            confidence="likely",
            evidence=evidence,
        )
    if _KILLED_RE.search(region):
        return FailureHint(
            kind="killed",
            summary=(
                "进程被杀死（Killed），原因未确认：可能是 OOM、cgroup 限制或外部 kill，"
                "不能单凭该词断言 Docker VM OOM。请结合 ExitCode / OOMKilled 与日志尾部。"
            ),
            confidence="uncertain",
            evidence=evidence,
        )
    if _PIP_INDEX_RE.search(region):
        if _PIP_NET_RE.search(region):
            return FailureHint(
                kind="pip",
                summary=(
                    "pip 源不可达：安装命令连接源失败（Connection refused / timeout），"
                    "随后找不到可用版本。可在 local-web.yml 的 buildMirrors 中调整 "
                    "pip / pipFallbacks / pipRetries / pipTimeout，或 enabled: false 走官方 PyPI。"
                ),
                confidence="likely",
                evidence=evidence,
            )
        return FailureHint(
            kind="pip",
            summary=(
                "pip 在当前源找不到可用版本（No matching distribution）：可能是源不可达或"
                "未同步，也可能是包名、版本号写错。可在 local-web.yml 的 buildMirrors 中"
                "调整 pip / pipFallbacks / pipRetries / pipTimeout，或 enabled: false 走官方 "
                "PyPI；换源后仍报错请核对依赖清单。"
            ),
            confidence="uncertain",
            evidence=evidence,
        )
    if _APT_CHAIN_RE.search(region):
        return FailureHint(
            kind="apt",
            summary=(
                "apt 安装失败，但失败步骤里没有拉取失败特征：常见原因是包名写错、当前镜像源"
                "没有该包，或 apt-get update 失败导致索引为空。请核对 manifest.systemDeps "
                "的包名；换源可调 buildMirrors.aptMirror / aptFallbacks / aptRetries / "
                "aptTimeout / aptBudget。"
            ),
            confidence="uncertain",
            evidence=evidence,
        )
    if _REGISTRY_RE.search(region):
        return FailureHint(
            kind="registry",
            summary=(
                "镜像仓库不可达：拉取 Docker Hub / registry token 失败"
                "（auth.docker.io / failed to fetch anonymous token）。"
                "请检查本机到 Docker Hub 的网络、代理或镜像加速，然后重试构建。"
            ),
            confidence="likely",
            evidence=evidence,
        )
    if _BUILDKIT_HOST_NET_RE.search(region) or _BUILDKIT_HOST_NET_RE.search(blob):
        return FailureHint(
            kind="buildkit_network",
            summary=(
                "当前 buildx 构建器未授权宿主网络（network.host entitlement）："
                "构建代理设置了 network: host，但构建器不是默认 docker 驱动。"
                "请改用默认构建器（docker buildx use default），或把 buildProxy.network 留空，"
                "并让代理监听 0.0.0.0 经 host-gateway 访问。"
            ),
            confidence="likely",
            evidence=evidence,
        )
    if _BUILDKIT_RPC_RE.search(region) or _BUILDKIT_RPC_RE.search(blob):
        return FailureHint(
            kind="buildkit",
            summary=(
                "Docker BuildKit 守护进程通信中断（rpc error: Unavailable / EOF）："
                "通常是 Docker daemon 瞬时断开、重启或资源不足。请确认 Docker 服务正常后重试构建。"
            ),
            confidence="likely",
            evidence=evidence,
        )
    if _NODE_NET_RE.search(region):
        return FailureHint(
            kind="node_network",
            summary=(
                "Node/npm/Yarn 包管理网络异常（连接重置 / TLS 失败 / 连接失败）："
                "请检查网络连通性、工作区 buildProxy 或 npm 镜像源配置，然后重试构建。"
            ),
            confidence="likely",
            evidence=evidence,
        )
    return None


def _clip_probe_logs(logs: str, max_chars: int = 800) -> str:
    """BUG-1065：按完整行截取容器日志，避免切出首半行或丢掉异常主因行。"""
    tail = (logs or "").strip()
    if not tail or len(tail) <= max_chars:
        return tail
    lines = tail.splitlines()
    # 1. 先算末尾按整行能装下的范围
    tail_lines: list[str] = []
    used = 0
    for line in reversed(lines):
        add_len = len(line) + (1 if tail_lines else 0)
        if used + add_len > max_chars:
            break
        tail_lines.append(line)
        used += add_len
    tail_lines.reverse()
    tail_start = len(lines) - len(tail_lines)

    # 2. 若最后一条异常主因行落在末尾窗口之前，优先从该主因行（前留 1 行上下文）往后截取
    err_idx: int | None = None
    for idx in range(len(lines) - 1, -1, -1):
        if _PROBE_ERROR_RE.search(lines[idx]):
            err_idx = idx
            break
    if err_idx is not None and err_idx < tail_start:
        # 主因行必选（自身超长时保留行首，Error 消息在行首）；其余按预算纳入上下文：
        # 先放前 1 行，再依次放后续堆栈行，剩余预算再向前补。
        lo = hi = err_idx
        used = min(len(lines[err_idx]), max_chars)
        if used >= max_chars:
            return lines[err_idx][:max_chars]
        if lo > 0 and used + 1 + len(lines[lo - 1]) <= max_chars:
            lo -= 1
            used += 1 + len(lines[lo])
        while hi + 1 < len(lines) and used + 1 + len(lines[hi + 1]) <= max_chars:
            hi += 1
            used += 1 + len(lines[hi])
        while lo > 0 and used + 1 + len(lines[lo - 1]) <= max_chars:
            lo -= 1
            used += 1 + len(lines[lo])
        return "\n".join(lines[lo : hi + 1])

    if tail_lines:
        return "\n".join(tail_lines)
    # 极端情况：最后一行本身超过 max_chars
    return lines[-1][-max_chars:]


def format_probe_failure(
    base_error: str,
    *,
    container_state: str | None = None,
    restart_count: int | None = None,
    logs: str | None = None,
    exit_code: int | None = None,
    oom_killed: bool | None = None,
    stage: str | None = None,
    build_log: str | None = None,
    limit: int = 1800,
) -> str:
    """探针失败文案：原超时信息 + 容器状态 + 原始证据。"""
    parts = [base_error.strip()]
    if stage:
        parts.append(f"失败阶段：{stage}")
    state = (container_state or "").strip().lower()
    # BUG-665：RestartCount 未知时不伪造数值，标「未知」。
    known_restarts = restart_count if isinstance(restart_count, int) else None
    count_txt = (
        f"RestartCount={known_restarts}" if known_restarts is not None else "RestartCount=未知"
    )
    frequent = state in {"restarting", "exited"} or (
        known_restarts is not None and known_restarts >= 2
    )
    if frequent:
        parts.append(
            f"容器反复重启（state={container_state or '?'}，{count_txt}），"
            "启动即崩，见容器日志。"
        )
    elif container_state:
        parts.append(f"容器状态：{container_state}（{count_txt}）")
    inspect_bits: list[str] = []
    if exit_code is not None:
        inspect_bits.append(f"ExitCode={exit_code}")
    if oom_killed is not None:
        inspect_bits.append(f"OOMKilled={'true' if oom_killed else 'false'}")
    if inspect_bits:
        parts.append("容器 inspect 原始证据：" + "，".join(inspect_bits))
    if build_log:
        parts.append(f"构建日志：{build_log}")
    clipped = _clip_probe_logs(logs or "", max_chars=800)
    if clipped:
        parts.append("容器日志尾部：\n" + clipped)
    return "\n".join(parts)[:limit]


__all__ = [
    "FailureHint",
    "classify_build_failure",
    "format_probe_failure",
    "strip_buildkit_echo",
]
