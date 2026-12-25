#!/usr/bin/env bash
# LWA 本地门禁（PLN-052 S0-02）。
#
# 依次执行：
#   1. ruff check src tests          （规则集固定在 pyproject，见 ADJ-033）
#   2. pytest                        （含 Caddyfile 语义测试；缺 caddy 时这些用例跳过）
#   3. git diff --check / --cached   （尾随空白、冲突标记）
#
# 每一步都会执行，最后汇总；任一步失败则退出码非 0。后续工作包以本脚本全绿为完成条件。
#
# 用法：
#   bash tests/gate.sh             # 全量（Windows 用 Git Bash）
#   bash tests/gate.sh -k alias -x # 额外参数原样透传给 pytest
#
# 环境变量：
#   LWA_GATE_PYTHON   指定 Python 解释器（默认依次尝试 .venv、uv run、python3、python）
#   LWA_TEST_CADDY    指定 caddy 可执行文件，只用于 Caddyfile 语义测试（tests/scripts/_caddy.py）
#   LWA_GATE_REQUIRE_PLAYWRIGHT  设为 1 时要求所选 Python 可导入 playwright，否则门禁直接失败（防静默跳过真实浏览器回归）
#   LWA_GATE_JOBS     pytest 并行 worker 数（DEV-166）：默认 5（精简 real-ports 后兼顾吞吐与资源）；1 或 0 强制串行，auto 用全部核
#                     （调试 -s / --pdb 时用）。需要 pytest-xdist，缺失时自动退回串行。
#                     分组策略见 tests/scripts/conftest.py 的 _REAL_PORT_FILES：占用固定测试
#                     端口池的文件固定同组串行，其余每个文件独立成组。

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 2

# ---- 选择解释器 ----------------------------------------------------------------
# 只接受“真能跑起来”的候选：跨平台同步的 .venv 可能是另一台机器的符号链接。
PY=()
_try_python() {
    "$@" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 13) else 1)' >/dev/null 2>&1
}
if [[ -n "${LWA_GATE_PYTHON:-}" ]]; then
    PY=("$LWA_GATE_PYTHON")
else
    for candidate in ".venv/bin/python" ".venv/Scripts/python.exe"; do
        if [[ -e "$candidate" ]] && _try_python "$candidate"; then
            PY=("$candidate")
            break
        fi
    done
    if [[ ${#PY[@]} -eq 0 ]] && command -v uv >/dev/null 2>&1 \
        && _try_python uv run --extra dev python; then
        PY=(uv run --extra dev python)
    fi
    if [[ ${#PY[@]} -eq 0 ]]; then
        for candidate in python3 python; do
            if command -v "$candidate" >/dev/null 2>&1 && _try_python "$candidate"; then
                PY=("$candidate")
                break
            fi
        done
    fi
fi
if [[ ${#PY[@]} -eq 0 ]]; then
    echo "gate: 找不到 Python >= 3.13（可用 LWA_GATE_PYTHON 指定）" >&2
    exit 2
fi

echo "gate: python = ${PY[*]} ($("${PY[@]}" -c 'import sys; print(sys.version.split()[0])'))"
if [[ -n "${LWA_TEST_CADDY:-}" ]]; then
    echo "gate: caddy  = ${LWA_TEST_CADDY}（LWA_TEST_CADDY）"
elif command -v caddy >/dev/null 2>&1; then
    echo "gate: caddy  = $(command -v caddy)"
else
    echo "gate: caddy  = 未找到 —— Caddyfile 语义测试将跳过（CI 中必须可用）"
fi
if "${PY[@]}" -c 'import playwright.sync_api' >/dev/null 2>&1; then
    echo "gate: playwright = 可用（将执行真实浏览器回归）"
    if [[ "${LWA_GATE_REQUIRE_PLAYWRIGHT:-0}" == "1" ]]; then
        if ! "${PY[@]}" - <<'PY'
import sys

try:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        browser.close()
except Exception as exc:  # noqa: BLE001
    print(f"playwright chrome preflight failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    sys.exit(1)
PY
        then
            echo "gate: LWA_GATE_REQUIRE_PLAYWRIGHT=1 且无法启动 Chrome（channel=chrome），阻断门禁" >&2
            exit 1
        fi
        echo "gate: LWA_GATE_REQUIRE_PLAYWRIGHT=1 已确认 Chrome 可启动"
    fi
else
    echo "gate: playwright = 未找到 —— 真实浏览器回归将跳过（可用 LWA_GATE_PYTHON=python3 或设 LWA_GATE_REQUIRE_PLAYWRIGHT=1 强制检查）"
    if [[ "${LWA_GATE_REQUIRE_PLAYWRIGHT:-0}" == "1" ]]; then
        echo "gate: LWA_GATE_REQUIRE_PLAYWRIGHT=1 且当前 Python 缺少 playwright，阻断门禁" >&2
        exit 1
    fi
fi

# ---- 执行各步骤 ----------------------------------------------------------------
declare -a RESULTS=()
FAILED=0

run_step() {
    local name="$1"
    shift
    echo
    echo "==> [$name] $*"
    local start=$SECONDS
    if "$@"; then
        RESULTS+=("PASS  $name ($((SECONDS - start))s)")
    else
        RESULTS+=("FAIL  $name ($((SECONDS - start))s)")
        FAILED=1
    fi
}

# ---- pytest 并行参数 -----------------------------------------------------------
_ARCHIVED_NODE="tests/scripts/test_visibility_acceptance.py::test_archived_acceptance_checkpoint_is_current_and_traceable"
_SERIAL_NODES=(
    "tests/scripts/test_visibility_acceptance.py::test_acceptance_scenario_evidence_actually_passes_this_run"
    "tests/scripts/test_visibility_acceptance.py::test_acceptance_checkpoint_is_current_and_traceable"
    "$_ARCHIVED_NODE"
)
PYTEST_PAR=()
PYTEST_SERIAL_EVIDENCE=()
JOBS="${LWA_GATE_JOBS:-5}"
if [[ "$JOBS" != "0" && "$JOBS" != "1" ]]; then
    if "${PY[@]}" -c 'import xdist' >/dev/null 2>&1; then
        PYTEST_PAR=(-n "$JOBS" --dist loadgroup)
        echo "gate: pytest 并行 = -n $JOBS --dist loadgroup（LWA_GATE_JOBS=1 可强制串行）"
        # 这三条用例会在子进程重跑全部 W12 证据节点（含真实浏览器/固定端口），
        # 并行阶段统一排除（避免与外层 worker 重叠）；无过滤参数时并行结束后自动串行补跑。
        for _node in "${_SERIAL_NODES[@]}"; do
            PYTEST_PAR+=(--deselect "$_node")
        done
    else
        echo "gate: 未安装 pytest-xdist —— pytest 串行执行（uv sync --extra dev 可启用并行）"
    fi
else
    echo "gate: pytest 串行（LWA_GATE_JOBS=${JOBS}）"
fi


# 显式指定的归档不受 -k、-m、路径或 xdist 可用性影响。收集模式不执行验收。
_HAS_TEST_FILTER=0
_COLLECT_ONLY=0
_SKIP_NEXT=0
for _arg in "$@"; do
    if [[ $_SKIP_NEXT -eq 1 ]]; then
        _SKIP_NEXT=0
        continue
    fi
    case "$_arg" in
        -k|-m|--lf|--last-failed|--sw|--stepwise|--deselect|--deselect=*|--ignore|--ignore=*|--ignore-glob|--ignore-glob=*)
            _HAS_TEST_FILTER=1
            if [[ "$_arg" == "-k" || "$_arg" == "-m" ]]; then
                _SKIP_NEXT=1
            fi
            ;;
        -k*|-m*)
            _HAS_TEST_FILTER=1
            ;;
        --co|--collect-only)
            _COLLECT_ONLY=1
            _HAS_TEST_FILTER=1
            ;;
        -p|-o|-r|-c|--tb|--maxfail|--durations|--capture|--show-capture|--color|--basetemp|--junitxml|--log-level|--override-ini|--rootdir|--confcutdir)
            _SKIP_NEXT=1
            ;;
        -*)
            ;;
        *)
            _HAS_TEST_FILTER=1
            ;;
    esac
done
if [[ $_COLLECT_ONLY -eq 0 ]]; then
    if [[ ${#PYTEST_PAR[@]} -gt 0 && $_HAS_TEST_FILTER -eq 0 ]]; then
        PYTEST_SERIAL_EVIDENCE=("${_SERIAL_NODES[@]}")
    elif [[ ${LWA_W12_CHECKPOINT+x} == x && ( $_HAS_TEST_FILTER -eq 1 || -n "${PYTEST_ADDOPTS:-}" ) ]]; then
        PYTEST_SERIAL_EVIDENCE=("$_ARCHIVED_NODE")
    fi
fi

run_step "ruff" "${PY[@]}" -m ruff check src tests
# Bash 3.2 在 set -u + LC_ALL=C 下展开空数组会报 unbound variable；按是否有参数分支调用。
if [[ ${#PYTEST_PAR[@]} -gt 0 ]]; then
    run_step "pytest" env LC_ALL=C LANG=C "${PY[@]}" -m pytest "${PYTEST_PAR[@]}" "$@"
else
    run_step "pytest" env LC_ALL=C LANG=C "${PY[@]}" -m pytest "$@"
fi
if [[ ${#PYTEST_SERIAL_EVIDENCE[@]} -gt 0 ]]; then
    run_step "pytest-acceptance-serial" env PYTEST_ADDOPTS= LC_ALL=C LANG=C "${PY[@]}" -m pytest -p no:xdist "${PYTEST_SERIAL_EVIDENCE[@]}"
fi
run_step "diff-check(工作区)" git diff --check
run_step "diff-check(暂存区)" git diff --cached --check

echo
echo "==== gate 汇总 ===="
for line in "${RESULTS[@]}"; do
    echo "  $line"
done
if [[ $FAILED -ne 0 ]]; then
    echo "gate: 未通过"
    exit 1
fi
echo "gate: 全绿"
