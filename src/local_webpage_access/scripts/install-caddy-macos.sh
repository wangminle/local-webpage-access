#!/usr/bin/env bash
# LWA：在 macOS 上安装 Caddy（最低兼容 2.10.0，建议安全版本 2.11.9）。
#
# 优先：Homebrew `brew install caddy` / `brew upgrade caddy`
# 参考：https://caddyserver.com/docs/install
#
# 版本来源说明：Homebrew 安装其仓库当前提供的版本，不固定为 2.11.9；
# 脚本校验必需模块与最低版本，低于建议安全版本时告警，包完整性由 Homebrew 校验。
#
# 用法：bash install-caddy-macos.sh
#
set -euo pipefail

SCRIPT_NAME="$(basename "$0")"
MIN_CADDY_VERSION="${LWA_MIN_CADDY_VERSION:-2.10.0}"
RECOMMENDED_CADDY_VERSION="${LWA_RECOMMENDED_CADDY_VERSION:-2.11.9}"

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

already_good() {
  command -v caddy >/dev/null 2>&1 || return 1
  local raw ver
  raw="$(caddy version 2>/dev/null | head -n1 || true)"
  ver="$(extract_semver "$raw")"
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

install_brew() {
  need_cmd brew
  if brew list caddy >/dev/null 2>&1; then
    log "升级 caddy…"
    brew upgrade caddy || true
  else
    log "brew install caddy…"
    brew install caddy
  fi
}

verify() {
  local raw ver
  raw="$(caddy version 2>/dev/null | head -n1 || true)"
  ver="$(extract_semver "$raw")"
  [[ -n "$ver" ]] || die "无法读取 caddy version"
  version_ge "$ver" "$MIN_CADDY_VERSION" || die "Caddy $ver < $MIN_CADDY_VERSION"
  verify_modules
  if ! version_ge "$ver" "$RECOMMENDED_CADDY_VERSION"; then
    warn "Caddy $ver 低于建议安全版本 $RECOMMENDED_CADDY_VERSION；建议在维护窗口升级并核对模块与包摘要"
  fi
  log "完成：Caddy $ver（最低兼容 $MIN_CADDY_VERSION，建议安全 $RECOMMENDED_CADDY_VERSION）"
}

main() {
  [[ "$(uname -s)" == "Darwin" ]] || die "本脚本仅支持 macOS"
  if already_good; then exit 0; fi
  if [[ "${LWA_CADDY_PRESERVE_SYSTEM_SERVICE:-0}" == "1" ]]; then
    if command -v pgrep >/dev/null 2>&1 && pgrep -x caddy >/dev/null 2>&1; then
      die "检测到正在运行的 Caddy 进程；默认推荐流程不覆盖/接管已有服务，请交由运维处理"
    fi
  fi
  install_brew
  verify
}

main "$@"
