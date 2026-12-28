#!/usr/bin/env bash
# LWA：在 Ubuntu 22.04+ / Debian 12+ / Fedora 43+（含 WSL）上安装 Caddy（最低兼容 2.10.0，推荐安全版 2.11.9）。
#
# Debian 系：优先官方 Cloudsmith apt 仓库
#   https://caddyserver.com/docs/install#debian-ubuntu-raspbian
# Fedora：优先官方仓库 dnf 包
#   https://caddyserver.com/docs/install#fedora-centos-rhel
# 备选（通用）：官方 GitHub Release 二进制（仓库不可达、或仍落到旧包时）
#   https://github.com/caddyserver/caddy/releases
#
# 用法：bash install-caddy-linux.sh
#
# 环境变量：
#   LWA_MIN_CADDY_VERSION     最低兼容版本（默认 2.10.0）
#   LWA_RECOMMENDED_CADDY_VERSION 建议安全版本（默认 2.11.9）
#   LWA_CADDY_RELEASE_VERSION GitHub 回退时下载的版本（默认 2.11.9）
#   LWA_CADDY_TARBALL_SHA256  可选覆盖：GitHub 回退 tarball 的 SHA-256 校验值；
#                             默认使用内置官方发布摘要（2.11.9 linux amd64/arm64/armv7）
#   LWA_CADDY_GITHUB_BASE     Release 下载根 URL（可换镜像；默认 github.com）
#
# 版本来源说明：
#   - apt/dnf 安装各自仓库当前提供的版本（脚本只保证 ≥ 最低兼容版本，低于建议安全版本告警）；
#   - GitHub 回退默认固定下载 2.11.9 并强制校验内置官方 SHA-256，不受镜像切换影响。
#
set -euo pipefail

SCRIPT_NAME="$(basename "$0")"
MIN_CADDY_VERSION="${LWA_MIN_CADDY_VERSION:-2.10.0}"
RECOMMENDED_CADDY_VERSION="${LWA_RECOMMENDED_CADDY_VERSION:-2.11.9}"
# GitHub 回退用的稳定版；勿用 MIN（门槛号未必有对应 release asset）
CADDY_RELEASE_VERSION="${LWA_CADDY_RELEASE_VERSION:-2.11.9}"
GITHUB_BASE="${LWA_CADDY_GITHUB_BASE:-https://github.com/caddyserver/caddy/releases/download}"

KEYRING_PATH="/usr/share/keyrings/caddy-stable-archive-keyring.gpg"
LIST_PATH="/etc/apt/sources.list.d/caddy-stable.list"

log()  { printf '==> [%s] %s\n' "$SCRIPT_NAME" "$*"; }
warn() { printf '⚠️  [%s] %s\n' "$SCRIPT_NAME" "$*" >&2; }
die()  { printf '❌ [%s] %s\n' "$SCRIPT_NAME" "$*" >&2; exit 1; }

need_cmd() { command -v "$1" >/dev/null 2>&1 || die "缺少命令: $1"; }

version_ge() {
  local a="$1" b="$2" IFS=.
  # shellcheck disable=SC2206
  local -a aa=($a) bb=($b)
  local i x y
  for ((i = 0; i < ${#aa[@]} || i < ${#bb[@]}; i++)); do
    x="${aa[i]:-0}"; y="${bb[i]:-0}"
    x="${x%%[!0-9]*}"; y="${y%%[!0-9]*}"
    x="${x:-0}"; y="${y:-0}"
    if ((10#$x > 10#$y)); then return 0; fi
    if ((10#$x < 10#$y)); then return 1; fi
  done
  return 0
}

extract_semver() {
  [[ "$1" =~ ([0-9]+\.[0-9]+(\.[0-9]+)?) ]] && echo "${BASH_REMATCH[1]}" || echo ""
}

run_sudo() {
  if [[ "$(id -u)" -eq 0 ]]; then "$@"
  else need_cmd sudo; sudo "$@"
  fi
}

# #55：安装前一次性完成 sudo 认证，避免中途卡在密码提示（非交互环境直接失败）。
ensure_sudo() {
  if [[ "$(id -u)" -eq 0 ]]; then return 0; fi
  need_cmd sudo
  if sudo -n true 2>/dev/null; then return 0; fi
  [[ -t 0 ]] || die "需要 sudo 密码，但当前为非交互环境。请在交互终端执行 sudo -v 后重试。"
  sudo -v || die "sudo 认证失败，已中止安装。"
}

caddy_installed_version() {
  command -v caddy >/dev/null 2>&1 || { echo ""; return 0; }
  local raw
  raw="$(caddy version 2>/dev/null | head -n1 || true)"
  extract_semver "$raw"
}

already_good() {
  local ver
  ver="$(caddy_installed_version)"
  [[ -n "$ver" ]] || return 1
  version_ge "$ver" "$MIN_CADDY_VERSION" || {
    warn "Caddy $ver < $MIN_CADDY_VERSION，将继续安装/升级"
    return 1
  }
  if ! version_ge "$ver" "$RECOMMENDED_CADDY_VERSION"; then
    warn "Caddy $ver 满足最低兼容版本 $MIN_CADDY_VERSION，但低于建议安全版本 $RECOMMENDED_CADDY_VERSION；请在维护窗口升级并核对 PATH 与实际运行二进制"
  else
    log "已满足：Caddy $ver（≥ $RECOMMENDED_CADDY_VERSION，最低兼容 $MIN_CADDY_VERSION）"
  fi
  verify_modules
  return 0
}

verify_modules() {
  local modules m
  modules="$(caddy list-modules 2>/dev/null || true)"
  [[ -n "$modules" ]] || die "无法读取 caddy list-modules"
  for m in http.handlers.file_server http.handlers.reverse_proxy http.handlers.encode http.encoders.gzip caddy.logging.encoders.filter; do
    if ! grep -qx "$m" <<<"$modules"; then
      die "Caddy 缺少必要模块：$m"
    fi
  done
}

# detect 后置的发行版家族（ubuntu|debian|fedora），供 main 分支选择安装路径
DISTRO_FAMILY="unknown"
# 默认推荐流程（保留模式）在安装开始前记录系统 caddy.service 是否本来就存在。
# 安装前已 active/enabled 的服务绝不接管；仅本次安装新启用的服务可在安装后停用，
# 避免出现“刚被 apt/dnf 启用 → 检测到 enabled → die 退出留下冲突服务”。
PRESERVE_SERVICE_PREEXISTING="0"

preserve_preexisting_service_state() {
  if [[ "${LWA_CADDY_PRESERVE_SYSTEM_SERVICE:-0}" != "1" ]]; then
    return 0
  fi
  if ! command -v systemctl >/dev/null 2>&1; then
    return 0
  fi
  local active="" enabled=""
  active="$(systemctl is-active caddy.service 2>/dev/null || true)"
  enabled="$(systemctl is-enabled caddy.service 2>/dev/null || true)"
  if [[ "$active" == "active" || "${enabled}" == "enabled" || "${enabled}" == "enabled-runtime" ]]; then
    PRESERVE_SERVICE_PREEXISTING="1"
    # 已有服务必须在任何安装动作之前拒绝，避免先升级软件包再失败留下冲突。
    die "检测到已有系统 caddy.service（active=$active enabled=${enabled}）；默认推荐流程不接管/停止已有服务，请交由运维处理"
  fi
}

detect_distro_family() {
  [[ -f /etc/os-release ]] || die "仅支持 Ubuntu 22.04 LTS+ / Debian 12+ Stable / Fedora 43+（含 WSL）"
  # shellcheck disable=SC1091
  . /etc/os-release
  case "${ID:-}" in
    ubuntu|debian|fedora) ;;
    *) die "当前 ID=${ID:-?}，仅支持 Ubuntu LTS / Debian Stable / Fedora" ;;
  esac
  DISTRO_FAMILY="${ID}"
  local ver="${VERSION_ID:-}"
  local major="${ver%%.*}"
  local codename="${VERSION_CODENAME:-}"
  if [[ "${ID}" == "ubuntu" ]]; then
    codename="${UBUNTU_CODENAME:-$codename}"
    local minor="0"
    if [[ "$ver" == *.* ]]; then
      minor="${ver#*.}"
      minor="${minor%%.*}"
    fi
    # BUG-261：仅允许 platform_support.SUPPORTED_UBUNTU_LTS
    if [[ -z "$ver" ]] || [[ "$major" -lt 22 ]] || [[ $((major % 2)) -ne 0 ]] || [[ "$minor" -ne 4 ]]; then
      die "Ubuntu ${ver:-unknown}（${codename:-?}）不是正式支持的 LTS（需 22.04/24.04/26.04）"
    fi
    case "$codename" in
      jammy|noble|resolute) ;;
      *) die "Ubuntu 代号 '${codename:-?}' 不在 LTS 允许列表（jammy/noble/resolute；见 SUPPORTED_UBUNTU_LTS）" ;;
    esac
    # 版本/代号配对
    if [[ "$ver" == 22.04* && "$codename" != "jammy" ]]; then
      die "Ubuntu 版本/代号不匹配：VERSION_ID=$ver 应对 jammy，实际为 ${codename}"
    fi
    if [[ "$ver" == 24.04* && "$codename" != "noble" ]]; then
      die "Ubuntu 版本/代号不匹配：VERSION_ID=$ver 应对 noble，实际为 ${codename}"
    fi
    if [[ "$ver" == 26.04* && "$codename" != "resolute" ]]; then
      die "Ubuntu 版本/代号不匹配：VERSION_ID=$ver 应对 resolute，实际为 ${codename}"
    fi
    # 未纳入矩阵的未来 LTS（如 28.04）
    if [[ "$major" -gt 26 ]]; then
      die "Ubuntu $ver 尚未纳入正式支持矩阵（当前 22.04/24.04/26.04）"
    fi
  fi
  if [[ "${ID}" == "debian" ]]; then
    case "$codename" in
      sid|unstable|testing|rc-buggy)
        die "Debian ${codename} 不是 Stable；仅支持 bookworm/trixie（12/13）"
        ;;
    esac
    if [[ -z "$ver" ]] || [[ "$major" -lt 12 ]]; then
      die "Debian ${ver:-unknown} 低于最低要求 12"
    fi
    if [[ "$major" -gt 13 ]]; then
      die "Debian $ver 尚未纳入正式支持的 Stable 矩阵（当前 12/13）"
    fi
    case "$codename" in
      bookworm|trixie) ;;
      *) die "Debian 代号 '${codename:-?}' 不在 Stable 允许列表（bookworm/trixie；见 SUPPORTED_DEBIAN_STABLE）" ;;
    esac
    if [[ "$major" -eq 12 && "$codename" != "bookworm" ]]; then
      die "Debian 版本/代号不匹配：VERSION_ID=$ver 应对 bookworm，实际为 ${codename}"
    fi
    if [[ "$major" -eq 13 && "$codename" != "trixie" ]]; then
      die "Debian 版本/代号不匹配：VERSION_ID=$ver 应对 trixie，实际为 ${codename}"
    fi
  fi
  if [[ "${ID}" == "fedora" ]]; then
    local code_lower
    code_lower="$(printf '%s' "${codename}" | tr '[:upper:]' '[:lower:]')"
    case "$code_lower" in
      rawhide) die "Fedora Rawhide 不是正式发布；仅支持 43/44（见 SUPPORTED_FEDORA_RELEASES）" ;;
    esac
    if [[ -z "$ver" ]] || [[ "$major" -lt 43 ]]; then
      die "Fedora ${ver:-unknown} 低于最低要求 43"
    fi
    # 须与 platform_support.SUPPORTED_FEDORA_RELEASES 保持同步
    case "$major" in
      43|44) ;;
      *) die "Fedora $ver 尚未纳入正式支持矩阵（当前 43/44；新版本发布后随矩阵滚动更新）" ;;
    esac
  fi
  log "检测到 ${ID} ${ver:-?}（${codename:-?}）"
}

detect_arch() {
  case "$(uname -m)" in
    x86_64|amd64) echo "amd64" ;;
    aarch64|arm64) echo "arm64" ;;
    armv7l|armhf) echo "armv7" ;;
    *) die "不支持的架构: $(uname -m)" ;;
  esac
}

# 内置官方 Caddy GitHub Release tarball 的 SHA-256（按版本与架构）。
# 2.11.9 三个 Linux 架构摘要由官方发布文件实际下载计算并核对；
# 其他自定义版本/架构不猜测，要求显式提供 LWA_CADDY_TARBALL_SHA256。
default_caddy_tarball_sha256() {
  local ver="$1" arch="$2"
  case "${ver}:${arch}" in
    2.11.9:amd64) echo "5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb" ;;
    2.11.9:arm64) echo "5e377cff994fc9362a6fcf695c53f226cfca3a3ef85bd3a3687cf252d6310165" ;;
    2.11.9:armv7) echo "8c191dd2688c30dbe19793a0a3f532ede64547c5a70a47eebf7d8ab43a4d7514" ;;
    *) echo "" ;;
  esac
}

# 候选包是否来自 Cloudsmith，且版本 ≥ MIN
cloudsmith_candidate_ok() {
  local policy candidate ver
  policy="$(apt-cache policy caddy 2>/dev/null || true)"
  [[ -n "$policy" ]] || return 1
  echo "$policy" | grep -qiE 'cloudsmith\.io|dl\.cloudsmith' || return 1
  candidate="$(echo "$policy" | awk '/Candidate:/ {print $2; exit}')"
  [[ -n "$candidate" && "$candidate" != "(none)" ]] || return 1
  ver="$(extract_semver "$candidate")"
  [[ -n "$ver" ]] || return 1
  version_ge "$ver" "$MIN_CADDY_VERSION"
}

apt_policy_hint() {
  apt-cache policy caddy 2>/dev/null | head -n 20 || true
}

refresh_apt_with_retry() {
  local attempt
  for attempt in 1 2 3; do
    log "apt-get update（第 ${attempt}/3 次）…"
    if run_sudo apt-get update -y; then
      return 0
    fi
    warn "apt-get update 失败，稍后重试…"
    sleep $((attempt * 2))
  done
  return 1
}

disable_system_caddy_service() {
  # apt 包会启用 caddy.service，与 lwa gateway on 争用 :2019；由 LWA 托管时必须停掉。
  # IMP-033 / BUG-231：fail-closed——disable 失败不得假装成功。
  if [[ "${LWA_CADDY_PRESERVE_SYSTEM_SERVICE:-0}" == "1" ]]; then
    # W03.06：默认推荐 Caddy 流程不得接管安装前已存在的系统服务；若本次包安装
    # 刚刚启用了 caddy.service，则只停用本次新产生的单元并核实其已禁用。
    if command -v systemctl >/dev/null 2>&1; then
      local preserve_active="" preserve_enabled=""
      preserve_active="$(systemctl is-active caddy.service 2>/dev/null || true)"
      preserve_enabled="$(systemctl is-enabled caddy.service 2>/dev/null || true)"
      if [[ "$PRESERVE_SERVICE_PREEXISTING" == "1" ]]; then
        if [[ "$preserve_active" == "active" || "$preserve_enabled" == "enabled" || "$preserve_enabled" == "enabled-runtime" ]]; then
          die "检测到已有系统 caddy.service（active=$preserve_active enabled=$preserve_enabled）；默认推荐流程不接管/停止已有服务，请交由运维处理"
        fi
      elif [[ "$preserve_active" == "active" || "$preserve_enabled" == "enabled" || "$preserve_enabled" == "enabled-runtime" ]]; then
        log "停用本次安装新启用的系统 caddy.service（避免与 lwa gateway 争用 :2019）…"
        if ! run_sudo systemctl disable --now caddy.service; then
          die "无法停用本次安装启用的 caddy.service（active=$preserve_active enabled=$preserve_enabled）；请手动处理后重跑"
        fi
        preserve_active="$(systemctl is-active caddy.service 2>/dev/null || true)"
        preserve_enabled="$(systemctl is-enabled caddy.service 2>/dev/null || true)"
        if [[ "$preserve_active" == "active" || "$preserve_enabled" == "enabled" || "$preserve_enabled" == "enabled-runtime" ]]; then
          die "系统 caddy.service 停用后仍处于 active=$preserve_active enabled=$preserve_enabled；默认推荐流程拒绝留下冲突服务"
        fi
      fi
    fi
    log "保留模式：不修改安装前已有的系统 caddy.service"
    return 0
  fi
  if ! command -v systemctl >/dev/null 2>&1; then
    return 0
  fi
  if ! systemctl list-unit-files caddy.service >/dev/null 2>&1; then
    return 0
  fi
  local active=""
  active="$(systemctl is-active caddy.service 2>/dev/null || true)"
  local enabled=""
  enabled="$(systemctl is-enabled caddy.service 2>/dev/null || true)"
  if [[ "$active" != "active" && "${enabled}" != "enabled" && "${enabled}" != "enabled-runtime" ]]; then
    log "系统 caddy.service 未启用（active=$active enabled=${enabled}），跳过停用"
    return 0
  fi
  log "禁用系统 caddy.service（避免与 lwa gateway 争用 :2019）…"
  if ! run_sudo systemctl disable --now caddy.service; then
    die "无法停用系统 caddy.service（active=$active）。请手动：sudo systemctl disable --now caddy.service 后重跑。Full Profile 禁止与系统 Caddy 双托管。"
  fi
  # 确认 admin 端口释放（best-effort 探测）
  if command -v ss >/dev/null 2>&1; then
    if ss -ltn 2>/dev/null | grep -qE ':2019\s'; then
      warn ":2019 仍被占用；若非即将由 LWA 接管的进程，请手动排查"
    fi
  fi
}

install_via_cloudsmith() {
  # 官方文档：Debian/Ubuntu 使用 Caddy 的 cloudsmith apt 源
  # 返回 0=成功装到达标版本；1=应回退 GitHub（网络/索引/旧包）
  log "按官方方式配置 Caddy apt 源并安装…"
  run_sudo apt-get update -y || warn "预更新 apt 失败，继续尝试…"
  run_sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gpg

  log "下载 Cloudsmith GPG key…"
  run_sudo rm -f "$KEYRING_PATH"
  # -S：静默模式下仍打印错误（旧版 -sLf 失败时几乎无输出，易被当成「脚本莫名退出」）
  if ! curl -1sSfL 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
      | run_sudo gpg --dearmor -o "$KEYRING_PATH"; then
    warn "无法从 dl.cloudsmith.io 获取 GPG key（网络受限或暂时不可达）"
    return 1
  fi

  log "写入 Cloudsmith apt 源列表…"
  if ! curl -1sSfL 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
      | run_sudo tee "$LIST_PATH" >/dev/null; then
    warn "无法获取 Cloudsmith debian.deb.txt"
    return 1
  fi
  # 官方文档要求：keyring / list 对 apt 可读
  run_sudo chmod o+r "$KEYRING_PATH" "$LIST_PATH" 2>/dev/null || true

  if ! refresh_apt_with_retry; then
    warn "添加 Cloudsmith 源后 apt-get update 仍失败"
    return 1
  fi

  if ! cloudsmith_candidate_ok; then
    warn "Cloudsmith 候选包未就绪或版本 < $MIN_CADDY_VERSION"
    warn "当前 apt-cache policy caddy："
    apt_policy_hint >&2
    # 再刷一次索引（偶发首次未拉全）
    refresh_apt_with_retry || true
    if ! cloudsmith_candidate_ok; then
      warn "二次刷新后仍无达标的 Cloudsmith 候选；避免 apt 静默装上 Ubuntu universe 旧包"
      return 1
    fi
  fi

  local candidate
  candidate="$(apt-cache policy caddy 2>/dev/null | awk '/Candidate:/ {print $2; exit}')"
  log "安装 Caddy（候选 $candidate）…"
  if ! run_sudo apt-get install -y caddy; then
    warn "apt-get install caddy 失败"
    return 1
  fi

  local ver
  ver="$(caddy_installed_version)"
  if [[ -z "$ver" ]] || ! version_ge "$ver" "$MIN_CADDY_VERSION"; then
    warn "apt 安装后版本为 ${ver:-unknown}，不满足 ≥ $MIN_CADDY_VERSION"
    warn "当前 apt-cache policy caddy："
    apt_policy_hint >&2
    # 尝试按 madison 中 cloudsmith 行强制钉版本
    local pin
    pin="$(apt-cache madison caddy 2>/dev/null | grep -i cloudsmith | head -1 | awk '{print $3}' || true)"
    if [[ -n "$pin" ]]; then
      log "尝试强制安装 caddy=$pin …"
      run_sudo apt-get install -y "caddy=$pin" || true
      ver="$(caddy_installed_version)"
    fi
    if [[ -z "$ver" ]] || ! version_ge "$ver" "$MIN_CADDY_VERSION"; then
      return 1
    fi
  fi

  disable_system_caddy_service
  return 0
}

install_via_dnf() {
  # Fedora 官方仓库自带 caddy 包；安装失败或版本 < MIN 时返回 1，
  # 由调用方回退 GitHub Release 二进制（发行版无关）。
  # https://caddyserver.com/docs/install#fedora-centos-rhel
  log "通过 dnf 安装 Fedora 官方仓库的 caddy…"
  if ! run_sudo dnf install -y caddy; then
    warn "dnf install caddy 失败"
    return 1
  fi
  local ver
  ver="$(caddy_installed_version)"
  if [[ -z "$ver" ]] || ! version_ge "$ver" "$MIN_CADDY_VERSION"; then
    warn "dnf 安装的 caddy 版本为 ${ver:-unknown}，不满足 ≥ $MIN_CADDY_VERSION"
    return 1
  fi
  disable_system_caddy_service
  return 0
}

precheck_existing_caddy_binary() {
  # 覆盖旧二进制前先核对现有版本/所属位置；保留模式下拒绝直接覆盖系统包管理的旧文件。
  local existing_path old_ver
  existing_path="$(command -v caddy 2>/dev/null || true)"
  [[ -n "$existing_path" ]] || return 0
  old_ver="$(extract_semver "$("$existing_path" version 2>/dev/null | head -n1 || true)")"
  if [[ -n "$old_ver" ]] && version_ge "$old_ver" "$MIN_CADDY_VERSION"; then
    return 0
  fi
  if [[ "${LWA_CADDY_PRESERVE_SYSTEM_SERVICE:-0}" == "1" && "$existing_path" == "/usr/bin/caddy" ]]; then
    if command -v dpkg >/dev/null 2>&1 && dpkg -S /usr/bin/caddy >/dev/null 2>&1; then
      die "检测到系统包管理的旧版 Caddy ${old_ver:-unknown}（/usr/bin/caddy）；默认推荐流程不直接覆盖系统包文件，请使用发行版包升级或交由运维处理"
    fi
    if command -v rpm >/dev/null 2>&1 && rpm -qf /usr/bin/caddy >/dev/null 2>&1; then
      die "检测到系统包管理的旧版 Caddy ${old_ver:-unknown}（/usr/bin/caddy）；默认推荐流程不直接覆盖系统包文件，请使用发行版包升级或交由运维处理"
    fi
  fi
  warn "将覆盖旧版 Caddy ${old_ver:-unknown}：$existing_path（新版本 $CADDY_RELEASE_VERSION）"
  return 0
}

install_via_github_release() {
  local arch ver url tmpdir tarball
  arch="$(detect_arch)"
  ver="$CADDY_RELEASE_VERSION"
  version_ge "$ver" "$MIN_CADDY_VERSION" || die "LWA_CADDY_RELEASE_VERSION=$ver < $MIN_CADDY_VERSION"

  url="${GITHUB_BASE}/v${ver}/caddy_${ver}_linux_${arch}.tar.gz"
  log "从 GitHub Release 安装 Caddy $ver（$arch）…"
  log "下载：$url"

  tmpdir="$(mktemp -d)"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmpdir'" RETURN
  tarball="$tmpdir/caddy.tgz"

  if ! curl -fsSL --retry 3 --retry-delay 2 -o "$tarball" "$url"; then
    warn "GitHub Release 下载失败。可设 LWA_CADDY_GITHUB_BASE 换镜像后重试。"
    return 1
  fi
  local expected_sha actual_sha
  if [[ -n "${LWA_CADDY_TARBALL_SHA256:-}" ]]; then
    expected_sha="${LWA_CADDY_TARBALL_SHA256}"
  else
    expected_sha="$(default_caddy_tarball_sha256 "$ver" "$arch")"
  fi
  expected_sha="$(printf '%s' "$expected_sha" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
  if [[ -z "$expected_sha" ]]; then
    warn "未内置 Caddy ${ver}（${arch}）官方 tarball SHA-256；请设置 LWA_CADDY_TARBALL_SHA256 后重试。"
    return 1
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    actual_sha="$(sha256sum "$tarball" | awk '{print $1}')"
  else
    actual_sha="$(shasum -a 256 "$tarball" | awk '{print $1}')"
  fi
  actual_sha="$(printf '%s' "$actual_sha" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
  if [[ "$actual_sha" != "$expected_sha" ]]; then
    warn "Caddy tarball SHA-256 不匹配：期望 ${expected_sha}，实际 ${actual_sha}"
    return 1
  fi
  log "已校验 Caddy tarball SHA-256（${expected_sha}）"

  tar -xzf "$tarball" -C "$tmpdir" caddy
  precheck_existing_caddy_binary
  run_sudo install -m 0755 "$tmpdir/caddy" /usr/local/bin/caddy

  # 若 PATH 上仍优先命中 /usr/bin/caddy（旧 apt 包），升级或替换
  if [[ -x /usr/bin/caddy ]]; then
    local bin_ver
    bin_ver="$(extract_semver "$(/usr/bin/caddy version 2>/dev/null | head -n1 || true)")"
    if [[ -z "$bin_ver" ]] || ! version_ge "$bin_ver" "$MIN_CADDY_VERSION"; then
      warn "/usr/bin/caddy 仍为旧版 ${bin_ver:-unknown}，一并覆盖为 $ver"
      run_sudo install -m 0755 "$tmpdir/caddy" /usr/bin/caddy
    fi
  fi

  disable_system_caddy_service
  hash -r 2>/dev/null || true
  return 0
}

verify() {
  local raw ver
  raw="$(caddy version 2>/dev/null | head -n1 || true)"
  ver="$(extract_semver "$raw")"
  [[ -n "$ver" ]] || die "无法读取 caddy version"
  if ! version_ge "$ver" "$MIN_CADDY_VERSION"; then
    if [[ "$DISTRO_FAMILY" == "fedora" ]]; then
      die "Caddy $ver < $MIN_CADDY_VERSION。请确认 Fedora 官方仓库版本后执行：sudo dnf install -y caddy；或重跑本脚本走 GitHub 回退。"
    fi
    warn "当前 apt-cache policy caddy："
    apt_policy_hint >&2
    die "Caddy $ver < $MIN_CADDY_VERSION。请勿使用 Ubuntu universe 旧包；确认 Cloudsmith 源可用后执行：sudo apt update && sudo apt install -y caddy；或重跑本脚本走 GitHub 回退。"
  fi
  verify_modules
  if ! version_ge "$ver" "$RECOMMENDED_CADDY_VERSION"; then
    warn "Caddy $ver 低于建议安全版本 $RECOMMENDED_CADDY_VERSION；建议在维护窗口升级并核对模块与包摘要"
  fi
  log "完成：Caddy $ver（最低兼容 $MIN_CADDY_VERSION，建议安全 $RECOMMENDED_CADDY_VERSION）"
  warn "若启用发行版 caddy.service，请勿与 lwa gateway on 同时托管（争用 :2019）；推荐由 LWA 管理 Caddy（脚本已尝试 disable）。"
}

main() {
  need_cmd curl
  need_cmd tar
  ensure_sudo
  detect_distro_family
  preserve_preexisting_service_state
  precheck_existing_caddy_binary
  if [[ "$DISTRO_FAMILY" == "fedora" ]]; then
    need_cmd dnf
  else
    need_cmd apt-get
  fi
  # IMP-033 / BUG-231：版本已达标也必须处理系统 caddy.service，不得跳过 disable
  if already_good; then
    log "Caddy 版本已达标，仍检查并停用系统 caddy.service…"
    disable_system_caddy_service
    exit 0
  fi

  if [[ "$DISTRO_FAMILY" == "fedora" ]]; then
    if install_via_dnf; then
      verify
      exit 0
    fi
    warn "dnf 路径未装到达标版本，回退 GitHub Release…"
  elif install_via_cloudsmith; then
    verify
    exit 0
  else
    warn "Cloudsmith apt 路径未装到达标版本，回退 GitHub Release…"
  fi

  install_via_github_release || die "仓库安装与 GitHub 安装均失败。可手动：https://caddyserver.com/docs/install"
  verify
}

main "$@"
