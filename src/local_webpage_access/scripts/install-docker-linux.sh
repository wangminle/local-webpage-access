#!/usr/bin/env bash
# LWA：在 Ubuntu 22.04+ / Debian 12+ / Fedora 43+（含 WSL）上安装 Docker Engine + Compose 插件。
#
# 流程对齐官方文档（Debian 系走 apt 仓库、Fedora 走 dnf 仓库）：
#   https://docs.docker.com/engine/install/ubuntu/
#   https://docs.docker.com/engine/install/fedora/
# 默认将 download.docker.com 替换为阿里云 Docker CE 镜像：
#   https://mirrors.aliyun.com/docker-ce/
#   https://developer.aliyun.com/mirror/docker-ce
#
# 用法：
#   bash install-docker-linux.sh
#   bash install-docker-linux.sh --official          # 使用官方 download.docker.com
#   LWA_DOCKER_REGISTRY_MIRRORS='https://xxxx.mirror.aliyuncs.com' bash install-docker-linux.sh
#
# 环境变量：
#   LWA_DOCKER_APT_MIRROR        apt/dnf 仓库根 URL（默认阿里云；--official 时忽略）
#   LWA_DOCKER_REGISTRY_MIRRORS  逗号分隔的 registry-mirrors（默认不注入；
#                                仅在显式设置时合并，设 none 跳过写入）
#   LWA_MIN_DOCKER_VERSION       最低 Engine 版本（默认 29.0.0）
#   LWA_MIN_COMPOSE_VERSION      最低 Compose 插件版本（默认 2.40.2）
#   LWA_SKIP_HELLO_WORLD=1       跳过 hello-world 拉取验证
#
set -euo pipefail

SCRIPT_NAME="$(basename "$0")"
USE_OFFICIAL=0
MIN_DOCKER_VERSION="${LWA_MIN_DOCKER_VERSION:-29.0.0}"
MIN_COMPOSE_VERSION="${LWA_MIN_COMPOSE_VERSION:-2.40.2}"
DEFAULT_APT_MIRROR="https://mirrors.aliyun.com/docker-ce"
OFFICIAL_APT_ROOT="https://download.docker.com"
# 测试/隔离环境可覆盖系统文件位置；生产默认保持真实路径。
OS_RELEASE_FILE="${LWA_OS_RELEASE_PATH:-/etc/os-release}"
DAEMON_JSON_PATH="${LWA_DOCKER_DAEMON_JSON_PATH:-/etc/docker/daemon.json}"
DAEMON_MIRRORS_CHANGED=0
# 已达标环境默认不注入第三方 mirror；只有显式设置 LWA_DOCKER_REGISTRY_MIRRORS
# 才合并配置。设 none 可跳过写入。
_REGISTRY_RAW="${LWA_DOCKER_REGISTRY_MIRRORS:-}"
if [[ "$_REGISTRY_RAW" == "none" || "$_REGISTRY_RAW" == "-" ]]; then
  DEFAULT_REGISTRY_MIRRORS=""
else
  DEFAULT_REGISTRY_MIRRORS="$_REGISTRY_RAW"
fi
DOCKER_GPG_FINGERPRINT="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"

log()  { printf '==> [%s] %s\n' "$SCRIPT_NAME" "$*"; }
warn() { printf '⚠️  [%s] %s\n' "$SCRIPT_NAME" "$*" >&2; }
die()  { printf '❌ [%s] %s\n' "$SCRIPT_NAME" "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: install-docker-linux.sh [--official] [--help]

  --official   使用官方 https://download.docker.com（而非阿里云 docker-ce 镜像）
  --help       显示本帮助

参考：https://docs.docker.com/engine/install/ubuntu/
      https://docs.docker.com/engine/install/debian/
      https://docs.docker.com/engine/install/fedora/
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --official) USE_OFFICIAL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $1（试 --help）" ;;
  esac
done

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "缺少命令: $1"
}

# BUG-203：宿主 Python 3.13 与 python3-apt（仅提供 cpython-312 .so）不匹配时，
# apt 的 command-not-found 钩子会在 apt-get update 阶段 import apt_pkg 失败。
check_apt_pkg() {
  if ! command -v python3 >/dev/null 2>&1; then
    return 0
  fi
  if python3 -c "import apt_pkg" 2>/dev/null; then
    return 0
  fi
  warn "当前 python3 无法 import apt_pkg（常见于 Python 3.13 + 仅含 3.12 的 python3-apt）。"
  warn "将设置 APT::Update::Post-Invoke-Success 跳过 command-not-found 钩子后继续。"
  export LWA_APT_PKG_BROKEN=1
  # 尽量让本会话 apt 跳过会炸的钩子（不改系统配置文件，避免越权写盘失败）
  export APT_CONFIG="${APT_CONFIG:-}"
}

apt_get() {
  # 包装 apt-get：apt_pkg 损坏时用 -o 关掉 Update Post-Invoke hooks
  if [[ "${LWA_APT_PKG_BROKEN:-0}" == "1" ]]; then
    run_sudo apt-get \
      -o "APT::Update::Post-Invoke-Success::=" \
      -o "APT::Update::Post-Invoke::=" \
      "$@"
  else
    run_sudo apt-get "$@"
  fi
}

version_ge() {
  # 返回 0 表示 $1 >= $2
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
  if [[ "$(id -u)" -eq 0 ]]; then
    "$@"
  else
    need_cmd sudo
    sudo "$@"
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

# 输出两行：distro_family（ubuntu|debian|fedora）与发行版代号/版本。
# 严禁把 Debian 伪装成 Ubuntu 代号去拉 /linux/ubuntu 源。
detect_distro_family() {
  [[ -f "$OS_RELEASE_FILE" ]] || die "未找到 /etc/os-release，本脚本仅支持 Ubuntu 22.04 LTS+ / Debian 12+ Stable / Fedora 43+（含 WSL）"
  # shellcheck disable=SC1091
  . "$OS_RELEASE_FILE"
  local id="${ID:-}"
  local ver="${VERSION_ID:-}"
  local codename="${VERSION_CODENAME:-}"
  case "$id" in
    ubuntu)
      codename="${UBUNTU_CODENAME:-$codename}"
      [[ -n "$codename" ]] || die "无法解析 Ubuntu 代号（UBUNTU_CODENAME / VERSION_CODENAME）"
      # 仅 Ubuntu LTS：偶数年 .04，且 ≥ 22.04（BUG-261）
      local major="${ver%%.*}"
      local minor="0"
      if [[ "$ver" == *.* ]]; then
        minor="${ver#*.}"
        minor="${minor%%.*}"
      fi
      if [[ -z "$ver" ]] || [[ "$major" -lt 22 ]] || [[ $((major % 2)) -ne 0 ]] || [[ "$minor" -ne 4 ]]; then
        die "Ubuntu ${ver:-unknown}（${codename}）不是正式支持的 LTS（需 22.04/24.04/26.04）"
      fi
      # 未纳入矩阵的未来 LTS（如 28.04）
      if [[ "$major" -gt 26 ]]; then
        die "Ubuntu $ver 尚未纳入正式支持矩阵（当前 22.04/24.04/26.04）"
      fi
      # 版本/代号配对（须与 SUPPORTED_UBUNTU_LTS 一致）
      if [[ "$ver" == 22.04* && "$codename" != "jammy" ]]; then
        die "Ubuntu 版本/代号不匹配：VERSION_ID=$ver 应对 jammy，实际为 ${codename}"
      fi
      if [[ "$ver" == 24.04* && "$codename" != "noble" ]]; then
        die "Ubuntu 版本/代号不匹配：VERSION_ID=$ver 应对 noble，实际为 ${codename}"
      fi
      if [[ "$ver" == 26.04* && "$codename" != "resolute" ]]; then
        die "Ubuntu 版本/代号不匹配：VERSION_ID=$ver 应对 resolute，实际为 ${codename}"
      fi
      case "$codename" in
        # 须与 platform_support.SUPPORTED_UBUNTU_LTS 保持同步
        jammy|noble|resolute) ;;
        *)
          die "Ubuntu 代号 '${codename}' 不在 LTS 允许列表（jammy/noble/resolute；见 SUPPORTED_UBUNTU_LTS）"
          ;;
      esac
      printf 'ubuntu\n%s\n' "$codename"
      ;;
    debian)
      [[ -n "$codename" ]] || die "无法解析 Debian 代号（VERSION_CODENAME）"
      case "$codename" in
        sid|unstable|testing|rc-buggy)
          die "Debian ${codename} 不是 Stable；仅支持 bookworm/trixie（12/13）"
          ;;
      esac
      local major="${ver%%.*}"
      if [[ -z "$ver" ]] || [[ "$major" -lt 12 ]]; then
        die "Debian ${ver:-unknown} 低于最低要求 12（Bookworm）"
      fi
      case "$codename" in
        # 须与 platform_support.SUPPORTED_DEBIAN_STABLE 保持同步
        bookworm|trixie) ;;
        *)
          die "Debian 代号 '${codename}' 不在 Stable 允许列表（bookworm/trixie；见 SUPPORTED_DEBIAN_STABLE）"
          ;;
      esac
      # 拒绝未知未来大版本（如 99）假绿；须与 SUPPORTED_DEBIAN_STABLE 键一致
      if [[ "$major" -gt 13 ]]; then
        die "Debian $ver 尚未纳入正式支持的 Stable 矩阵（当前 12/13）"
      fi
      # 版本与代号配对（12↔bookworm、13↔trixie）
      if [[ "$major" -eq 12 && "$codename" != "bookworm" ]]; then
        die "Debian 版本/代号不匹配：VERSION_ID=$ver 应对 bookworm，实际为 ${codename}"
      fi
      if [[ "$major" -eq 13 && "$codename" != "trixie" ]]; then
        die "Debian 版本/代号不匹配：VERSION_ID=$ver 应对 trixie，实际为 ${codename}"
      fi
      printf 'debian\n%s\n' "$codename"
      ;;
    fedora)
      local major="${ver%%.*}"
      local code_lower
      code_lower="$(printf '%s' "$codename" | tr '[:upper:]' '[:lower:]')"
      case "$code_lower" in
        rawhide)
          die "Fedora Rawhide 不是正式发布；仅支持 43/44（见 SUPPORTED_FEDORA_RELEASES）"
          ;;
      esac
      if [[ -z "$ver" ]] || [[ "$major" -lt 43 ]]; then
        die "Fedora ${ver:-unknown} 低于最低要求 43"
      fi
      # 须与 platform_support.SUPPORTED_FEDORA_RELEASES 保持同步
      case "$major" in
        43|44) ;;
        *)
          die "Fedora $ver 尚未纳入正式支持矩阵（当前 43/44；新版本发布后随矩阵滚动更新）"
          ;;
      esac
      printf 'fedora\n%s\n' "${ver}"
      ;;
    *)
      die "当前发行版 ID=${id:-unknown}。仅支持 Ubuntu 22.04 LTS+ / Debian 12+ Stable / Fedora 43+；见 https://docs.docker.com/engine/install/"
      ;;
  esac
}

already_good() {
  command -v docker >/dev/null 2>&1 || return 1
  local server_raw client_raw engine_ver compose_raw compose_ver
  server_raw="$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)"
  client_raw="$(docker version --format '{{.Client.Version}}' 2>/dev/null || true)"
  engine_ver="$(extract_semver "$server_raw")"
  [[ -n "$engine_ver" ]] || return 1
  if ! version_ge "$engine_ver" "$MIN_DOCKER_VERSION"; then
    warn "已安装 Docker $engine_ver，低于最低要求 $MIN_DOCKER_VERSION，将继续安装/升级"
    return 1
  fi
  docker compose version >/dev/null 2>&1 || {
    warn "Docker 已达标但缺少 compose 插件，将继续安装"
    return 1
  }
  compose_raw="$(docker compose version --short 2>/dev/null || docker compose version 2>/dev/null || true)"
  compose_ver="$(extract_semver "$compose_raw")"
  if [[ -z "$compose_ver" ]] || ! version_ge "$compose_ver" "$MIN_COMPOSE_VERSION"; then
    warn "Compose ${compose_ver:-unknown} 低于最低要求 $MIN_COMPOSE_VERSION，将继续安装/升级"
    return 1
  fi
  log "已满足要求：Docker Engine $engine_ver，Compose $compose_ver（≥ $MIN_DOCKER_VERSION / $MIN_COMPOSE_VERSION）"
  return 0
}

uninstall_conflicts_apt() {
  # https://docs.docker.com/engine/install/ubuntu/#uninstall-old-versions
  # https://docs.docker.com/engine/install/debian/#uninstall-old-versions
  log "卸载可能冲突的旧包（docker.io / podman-docker 等）…"
  local family="$1" pkgs
  local -a conflicts=(docker.io docker-compose docker-compose-v2 docker-doc podman-docker)
  if [[ "$family" == "debian" ]]; then
    # Debian 拆分的 CLI / buildx 包分别与 CE CLI / buildx 插件文件冲突。
    conflicts+=(docker-cli docker-buildx)
  fi
  pkgs="$(dpkg --get-selections "${conflicts[@]}" 2>/dev/null | awk '$2 == "install" {print $1}' || true)"
  if [[ -n "${pkgs}" ]]; then
    # shellcheck disable=SC2086
    pkgs="$(printf '%s ' $pkgs)"
    log "将卸载冲突包：${pkgs}（影响：现有 docker.io / podman-docker / 旧 compose 命令会被移除，由 docker-ce 替代）"
    log "恢复方式：如需还原，执行 sudo apt-get install -y ${pkgs}；daemon.json 变更前的备份位于 ${DAEMON_JSON_PATH}.bak-lwa"
    # shellcheck disable=SC2086
    apt_get remove -y $pkgs || warn "卸载冲突包失败，可手动检查 dpkg 状态后重试"
  else
    log "未发现冲突包，跳过"
  fi
}

uninstall_conflicts_fedora() {
  # https://docs.docker.com/engine/install/fedora/#uninstall-old-versions
  # 官方冲突包清单；不得默认加入 containerd / runc——dnf remove 可能连带拆掉
  # 其他依赖它们的软件。额外兼容包须逐个证明必要性。
  log "卸载可能冲突的旧包（docker / docker-engine / moby-engine 等）…"
  local pkg
  local -a official extra installed=()
  official=(
    docker
    docker-client
    docker-client-latest
    docker-common
    docker-latest
    docker-latest-logrotate
    docker-logrotate
    docker-selinux
    docker-engine-selinux
    docker-engine
  )
  # docker-cli：Fedora 43/44 将 CLI 拆为可独立安装的子包并持有
  # /usr/bin/docker；显式安装时不会随 moby-engine 的依赖清理自动移除。
  # moby-engine：Fedora 仓库将发行版 Docker 打包为此名，与 docker-ce 文件冲突
  # （官方清单仍写 docker / docker-engine 旧名）。
  # podman-docker：提供 docker CLI 包装，会遮蔽 docker-ce-cli（Ubuntu 官方
  # 清单亦含此项；Fedora 默认常用 podman）。
  extra=(
    docker-cli
    moby-engine
    podman-docker
  )
  for pkg in "${official[@]}" "${extra[@]}"; do
    if rpm -q "$pkg" >/dev/null 2>&1; then
      installed+=("$pkg")
    fi
  done
  if ((${#installed[@]})); then
    log "将卸载冲突包：${installed[*]}（影响：现有 docker / moby-engine / podman-docker 运行时与命令会被移除，由 docker-ce 替代）"
    log "恢复方式：如需还原，执行 sudo dnf install -y ${installed[*]}；daemon.json 变更前的备份位于 ${DAEMON_JSON_PATH}.bak-lwa"
    run_sudo dnf remove -y "${installed[@]}"
  else
    log "未发现冲突包，跳过"
  fi
}

require_https_url() {
  local url="$1" label="$2" rest
  if [[ "$url" != https://* || "$url" =~ [[:space:]] ]]; then
    die "${label} 仅允许 https:// 可信地址，拒绝：${url}"
  fi
  rest="${url#https://}"
  if [[ -z "$rest" || "${rest:0:1}" == "/" || "${rest:0:1}" == ":" ]]; then
    die "${label} 必须包含有效主机名，拒绝：${url}"
  fi
}

verify_docker_gpg_key() {
  local key_path="$1" actual
  need_cmd gpg
  actual="$(gpg --show-keys --with-colons "$key_path" | awk -F: '/^fpr/{print $10; exit}')"
  if [[ "$actual" != "$DOCKER_GPG_FINGERPRINT" ]]; then
    die "Docker GPG key 指纹不匹配：期望 ${DOCKER_GPG_FINGERPRINT}，实际 ${actual:-未知}"
  fi
}

trusted_curl() {
  # 仅允许 https 初始协议与重定向目标，防止降级到明文/本地文件协议。
  curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 "$@"
}

setup_apt_repo() {
  # family=ubuntu|debian；严禁 Debian 使用 /linux/ubuntu
  # https://docs.docker.com/engine/install/ubuntu/
  # https://docs.docker.com/engine/install/debian/
  local family="$1"
  local codename="$2"
  local arch apt_uri gpg_url key_path
  arch="$(dpkg --print-architecture)"

  if [[ "$family" != "ubuntu" && "$family" != "debian" ]]; then
    die "内部错误：未知 distro family=$family"
  fi

  if [[ "$USE_OFFICIAL" -eq 1 ]]; then
    apt_uri="${OFFICIAL_APT_ROOT}/linux/${family}"
    gpg_url="${OFFICIAL_APT_ROOT}/linux/${family}/gpg"
    log "配置官方 apt 仓库：$apt_uri"
  else
    apt_uri="${LWA_DOCKER_APT_MIRROR:-$DEFAULT_APT_MIRROR}/linux/${family}"
    gpg_url="${LWA_DOCKER_APT_MIRROR:-$DEFAULT_APT_MIRROR}/linux/${family}/gpg"
    log "配置阿里云 Docker CE apt 仓库：$apt_uri"
  fi
  require_https_url "$apt_uri" "Docker apt 仓库地址"
  require_https_url "$gpg_url" "Docker GPG key 地址"

  log "安装 ca-certificates / curl…"
  apt_get update -y
  apt_get install -y ca-certificates curl

  run_sudo install -m 0755 -d /etc/apt/keyrings
  key_path=/etc/apt/keyrings/docker.asc
  local key_tmp
  key_tmp="$(mktemp)"
  if ! trusted_curl "$gpg_url" -o "$key_tmp"; then
    rm -f "$key_tmp"
    die "无法获取 Docker CE GPG key：$gpg_url"
  fi
  verify_docker_gpg_key "$key_tmp"
  run_sudo install -m 0644 "$key_tmp" "$key_path"
  rm -f "$key_tmp"
  run_sudo chmod a+r "$key_path"

  # 清理旧式 list，避免与 deb822 双源冲突
  if [[ -f /etc/apt/sources.list.d/docker.list ]]; then
    run_sudo rm -f /etc/apt/sources.list.d/docker.list
  fi

  run_sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<EOF
Types: deb
URIs: ${apt_uri}
Suites: ${codename}
Components: stable
Architectures: ${arch}
Signed-By: ${key_path}
EOF

  apt_get update -y
}

install_packages() {
  log "安装 docker-ce / cli / containerd / buildx / compose 插件…"
  apt_get install -y \
    docker-ce \
    docker-ce-cli \
    containerd.io \
    docker-buildx-plugin \
    docker-compose-plugin
}

setup_dnf_repo() {
  # https://docs.docker.com/engine/install/fedora/
  # 直接写 repo 文件而非 dnf config-manager --add-repo：不依赖 dnf-plugins-core，
  # dnf4 / dnf5 通用；$releasever / $basearch 由 dnf 自行展开（写入时转义）。
  local base gpg_url key_tmp
  if [[ "$USE_OFFICIAL" -eq 1 ]]; then
    base="${OFFICIAL_APT_ROOT}/linux/fedora"
    log "配置官方 dnf 仓库：$base"
  else
    base="${LWA_DOCKER_APT_MIRROR:-$DEFAULT_APT_MIRROR}/linux/fedora"
    log "配置阿里云 Docker CE dnf 仓库：$base"
  fi
  gpg_url="${base}/gpg"
  require_https_url "$base" "Docker dnf 仓库地址"
  require_https_url "$gpg_url" "Docker GPG key 地址"

  log "导入 Docker CE GPG key…"
  key_tmp="$(mktemp)"
  if ! trusted_curl "$gpg_url" -o "$key_tmp"; then
    rm -f "$key_tmp"
    die "无法获取 Docker CE GPG key：$gpg_url（可试 --official 或检查网络）"
  fi
  verify_docker_gpg_key "$key_tmp"
  run_sudo rpm --import "$key_tmp"
  rm -f "$key_tmp"

  # 清理 add-repo 时代可能残留的官方源文件，避免与新 repo 双源
  if ls /etc/yum.repos.d/download.docker.com*.repo >/dev/null 2>&1; then
    run_sudo rm -f /etc/yum.repos.d/download.docker.com*.repo
  fi

  run_sudo tee /etc/yum.repos.d/docker-ce.repo >/dev/null <<EOF
[docker-ce-stable]
name=Docker CE Stable - \$basearch
baseurl=${base}/\$releasever/\$basearch/stable
enabled=1
gpgcheck=1
gpgkey=${gpg_url}
EOF
}

install_packages_fedora() {
  log "安装 docker-ce / cli / containerd / buildx / compose 插件…"
  run_sudo dnf install -y \
    docker-ce \
    docker-ce-cli \
    containerd.io \
    docker-buildx-plugin \
    docker-compose-plugin
}

write_daemon_mirrors() {
  local mirrors_csv="${1:-}"
  DAEMON_MIRRORS_CHANGED=0
  if [[ -z "$mirrors_csv" ]]; then
    warn "跳过 registry-mirrors：未配置镜像加速（empty/none），不检测写入"
    return 0
  fi
  need_cmd python3
  local mirror_url
  IFS=',' read -ra mirror_urls <<< "$mirrors_csv"
  for mirror_url in "${mirror_urls[@]}"; do
    require_https_url "$mirror_url" "registry-mirrors 地址"
  done
  log "检测 Docker 镜像加速配置：${mirrors_csv}（仅合并 registry-mirrors，保留其他 daemon 配置）"
  log "恢复方式：变更前配置会备份为 ${DAEMON_JSON_PATH}.bak-lwa；可用 sudo cp 备份覆盖回 ${DAEMON_JSON_PATH} 并重启 docker"

  # 先只读检测：已达标且配置无差异时零写入、零重启、不要求 sudo。
  local status_rc=0
  env LWA_DAEMON_JSON_PATH="$DAEMON_JSON_PATH" MIRRORS_CSV="$mirrors_csv" python3 - <<'PYCHECK' || status_rc=$?
import json, os, pathlib, sys

path = pathlib.Path(os.environ["LWA_DAEMON_JSON_PATH"])
mirrors = [x.strip() for x in os.environ.get("MIRRORS_CSV", "").split(",") if x.strip()]

def fail(message: str, code: int) -> None:
    print(message, file=sys.stderr, flush=True)
    raise SystemExit(code)

if not path.exists():
    fail("changed: daemon.json 不存在，需要写入", 3)
try:
    data = json.loads(path.read_text(encoding="utf-8") or "{}")
    if not isinstance(data, dict):
        raise ValueError("root is not an object")
except PermissionError as exc:
    fail(f"changed: 无法读取 daemon.json（{exc}），需要提权检查", 3)
except Exception as exc:
    fail(
        f"错误：无法解析 {path} ({exc})；为避免丢失现有 Docker 配置，拒绝覆盖。"
        "请修复 JSON 后重试（原文件未被修改）。",
        2,
    )
existing = data.get("registry-mirrors") or []
if not isinstance(existing, list):
    existing = []
merged = []
for item in [*existing, *mirrors]:
    if item and item not in merged:
        merged.append(item)
if merged == existing:
    print(f"unchanged: registry-mirrors 已包含目标配置：{merged}", flush=True)
    raise SystemExit(0)
fail("changed: registry-mirrors 需要合并更新", 3)
PYCHECK
  if [[ "$status_rc" -eq 0 ]]; then
    log "镜像配置无差异：跳过写入 daemon.json 与重启 docker"
    return 0
  fi
  if [[ "$status_rc" -ne 3 ]]; then
    die "daemon.json 配置检查失败（退出码 ${status_rc}）；本次未修改任何文件"
  fi

  # 需要变更：先认证 sudo，再原子写入（备份旧配置）。
  ensure_sudo
  local write_rc=0
  run_sudo env LWA_DAEMON_JSON_PATH="$DAEMON_JSON_PATH" MIRRORS_CSV="$mirrors_csv" python3 - <<'PYWRITE' || write_rc=$?
import json, os, pathlib, shutil, stat, tempfile

path = pathlib.Path("/etc/docker/daemon.json")
_override = os.environ.get("LWA_DAEMON_JSON_PATH")
if _override:
    path = pathlib.Path(_override)
mirrors = [x.strip() for x in os.environ.get("MIRRORS_CSV", "").split(",") if x.strip()]
backup = path.with_name(path.name + ".bak-lwa")

data = {}
if path.exists():
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError("root is not an object")
    except Exception as exc:
        raise SystemExit(
            f"错误：无法解析 {path} ({exc})；为避免丢失现有 Docker 配置，拒绝覆盖（原文件未被修改）。"
        )

existing = data.get("registry-mirrors") or []
if not isinstance(existing, list):
    existing = []
merged = []
for item in [*existing, *mirrors]:
    if item and item not in merged:
        merged.append(item)
if merged == existing and path.exists():
    print(f"unchanged: registry-mirrors 已包含目标配置：{merged}", flush=True)
    raise SystemExit(3)
data["registry-mirrors"] = merged

if path.exists():
    shutil.copy2(path, backup)
path.parent.mkdir(parents=True, exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix="daemon.", suffix=".json", dir=str(path.parent))
os.close(fd)
tmp_path = pathlib.Path(tmp)
tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
tmp_path.chmod(mode)
tmp_path.replace(path)
print(f"changed: 已更新 {path} → registry-mirrors={merged}", flush=True)
PYWRITE
  if [[ "$write_rc" -eq 3 ]]; then
    log "镜像配置无差异：跳过写入 daemon.json 与重启 docker"
    return 0
  fi
  if [[ "$write_rc" -ne 0 ]]; then
    die "写入 daemon.json 失败（退出码 ${write_rc}），原配置未被破坏"
  fi
  DAEMON_MIRRORS_CHANGED=1
  log "已写入 daemon.json：registry-mirrors=${mirrors_csv}（备份：${DAEMON_JSON_PATH}.bak-lwa）"
}

restore_daemon_mirrors() {
  local path="$DAEMON_JSON_PATH" backup="${DAEMON_JSON_PATH}.bak-lwa"
  if [[ -f "$backup" ]]; then
    run_sudo cp -p "$backup" "$path" || warn "恢复 daemon.json 备份失败，请手动执行 sudo cp -p ${backup} ${path}"
    log "已恢复 daemon.json 变更前配置：${backup} → ${path}"
  elif [[ -f "$path" ]]; then
    run_sudo rm -f "$path" || warn "删除新增 daemon.json 失败，请手动检查 ${path}"
    log "已移除本次新增的 daemon.json（此前不存在备份配置）"
  fi
}

restart_docker_required() {
  ensure_sudo
  if command -v systemctl >/dev/null 2>&1; then
    if run_sudo systemctl restart docker; then
      return 0
    fi
    return 1
  fi
  run_sudo service docker restart
}

start_docker() {
  if command -v systemctl >/dev/null 2>&1; then
    log "启用并启动 docker 服务…"
    run_sudo systemctl enable --now docker || run_sudo systemctl start docker || true
  else
    warn "无 systemctl，尝试 service docker start"
    run_sudo service docker start || true
  fi
}

add_user_to_docker_group() {
  # https://docs.docker.com/engine/install/linux-postinstall/
  local user="${SUDO_USER:-${USER:-}}"
  if [[ -z "$user" || "$user" == "root" ]]; then
    warn "当前为 root 或无法识别登录用户，跳过 usermod -aG docker"
    return 0
  fi
  if getent group docker >/dev/null 2>&1; then
    log "将用户 $user 加入 docker 组（需重新登录后免 sudo）…"
    run_sudo usermod -aG docker "$user" || warn "usermod 失败，可手动：sudo usermod -aG docker $user"
  fi
}

verify_install() {
  log "校验安装…"
  run_sudo docker version
  run_sudo docker compose version

  local server_raw engine_ver compose_raw compose_ver
  server_raw="$(run_sudo docker version --format '{{.Server.Version}}' 2>/dev/null || true)"
  engine_ver="$(extract_semver "$server_raw")"
  [[ -n "$engine_ver" ]] || die "无法读取 Docker Engine 版本（daemon 是否已启动？）"
  version_ge "$engine_ver" "$MIN_DOCKER_VERSION" || die "Engine $engine_ver < 最低要求 $MIN_DOCKER_VERSION"

  compose_raw="$(run_sudo docker compose version --short 2>/dev/null || run_sudo docker compose version)"
  compose_ver="$(extract_semver "$compose_raw")"
  [[ -n "$compose_ver" ]] || die "无法读取 Compose 版本"
  version_ge "$compose_ver" "$MIN_COMPOSE_VERSION" || die "Compose $compose_ver < 最低要求 $MIN_COMPOSE_VERSION"

  if [[ "${LWA_SKIP_HELLO_WORLD:-0}" != "1" ]]; then
    log "运行 hello-world 验证（可设 LWA_SKIP_HELLO_WORLD=1 跳过）…"
    if ! run_sudo docker run --rm hello-world; then
      warn "hello-world 失败（常见于镜像加速未配置或网络受限）；Engine/Compose 版本已达标"
    fi
  fi

  log "完成：Docker Engine $engine_ver，Compose $compose_ver"
  warn "若尚未重新登录，请执行：newgrp docker   或注销后重登，再免 sudo 使用 docker"
  warn "若已运行 lwa manager/daemon：须执行 lwa manager off && lwa manager on 与 lwa daemon off && lwa daemon on"
  warn "（或 systemctl --user restart lwa-manager.service lwa-daemon.service），否则后台进程仍无 docker 组、管理页会误标容器 stopped"
}

main() {
  local family codename distro_info
  distro_info="$(detect_distro_family)"
  {
    IFS= read -r family
    IFS= read -r codename
  } <<< "$distro_info"
  log "检测到 ${family}（$codename）"
  log "镜像选择：Docker 仓库源=$([[ "$USE_OFFICIAL" -eq 1 ]] && echo official || echo "${LWA_DOCKER_APT_MIRROR:-$DEFAULT_APT_MIRROR}")；registry-mirrors=${DEFAULT_REGISTRY_MIRRORS:-（未配置）}"

  if already_good; then
    write_daemon_mirrors "$DEFAULT_REGISTRY_MIRRORS"
    if [[ "$DAEMON_MIRRORS_CHANGED" -eq 1 ]]; then
      if ! restart_docker_required; then
        restore_daemon_mirrors
        restart_docker_required || true
        die "重启 docker 失败，已恢复变更前 daemon.json；请检查 journalctl -u docker 后重试"
      fi
      log "已重启 docker 使镜像配置生效"
    fi
    log "无需重装，退出"
    exit 0
  fi

  # 需要安装/升级才检查下载工具并认证 sudo；已达标无变更时不读输入。
  need_cmd curl
  if [[ "$family" == "fedora" ]]; then
    need_cmd dnf
    need_cmd rpm
  else
    need_cmd apt-get
    need_cmd dpkg
  fi
  ensure_sudo
  if [[ "$family" != "fedora" ]]; then
    check_apt_pkg
  fi

  if [[ "$family" == "fedora" ]]; then
    uninstall_conflicts_fedora
    setup_dnf_repo
    install_packages_fedora
  else
    uninstall_conflicts_apt "$family"
    setup_apt_repo "$family" "$codename"
    install_packages
  fi
  write_daemon_mirrors "$DEFAULT_REGISTRY_MIRRORS"
  start_docker
  if [[ "$DAEMON_MIRRORS_CHANGED" -eq 1 ]]; then
    if ! restart_docker_required; then
      restore_daemon_mirrors
      die "新装 Docker 后重启失败，已恢复 daemon.json；请检查服务状态（systemctl status docker / journalctl -u docker）后重试"
    fi
  fi
  add_user_to_docker_group
  verify_install
}

main "$@"
