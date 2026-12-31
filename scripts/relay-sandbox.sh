#!/usr/bin/env bash
# Codex Relay Castor macOS / Linux 独立隔离启动脚本（L3）
# 对齐 container / sandbox isolation 安全基线，绝不修改宿主机 ~/.codex 配置。
set -euo pipefail

WORKSPACE="./relay-workspace"
TOOL="codex"
MODE="auto"
MODEL="gpt-6.3-astra"
PROXY=""
IMAGE="node:22-bookworm-slim"
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workspace) WORKSPACE="$2"; shift 2 ;;
    --tool) TOOL="$2"; shift 2 ;;
    --mode) MODE="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --proxy) PROXY="$2"; shift 2 ;;
    --image) IMAGE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

# Block WSL misuse
if grep -qiE "microsoft|wsl" /proc/version 2>/dev/null; then
  echo "检测到 WSL 环境：Windows 用户请直接使用 scripts/relay-sandbox.ps1，禁止在 WSL 中运行 Linux 降级脚本。" >&2
  exit 1
fi

mkdir -p "$WORKSPACE"
RESOLVED_WS="$(cd "$WORKSPACE" && pwd -P)"
HOME_REAL="$(cd "$HOME" && pwd -P)"

for forbidden in "/" "$HOME_REAL" "$HOME_REAL/Desktop" "$HOME_REAL/Documents" "$HOME_REAL/Downloads" "$HOME_REAL/.ssh" "$HOME_REAL/.aws" "$HOME_REAL/.gnupg" "$HOME_REAL/.kube" "$HOME_REAL/.docker" "$HOME_REAL/.codex" "$HOME_REAL/.claude" "/etc" "/usr" "/var" "/System" "/Library"; do
  if [[ "$RESOLVED_WS" == "$forbidden" ]]; then
    echo "安全拦截：禁止挂载危险路径 $RESOLVED_WS" >&2
    exit 1
  fi
done

if [[ -n "$PROXY" ]]; then
  if [[ "$PROXY" == *"@"* ]]; then
    echo "安全拦截：--proxy URL 禁止包含用户名或密码凭据。" >&2
    exit 1
  fi
  MODE="docker"
fi

USE_DOCKER=0
if [[ "$MODE" == "docker" || "$MODE" == "auto" ]]; then
  if command -v docker >/dev/null 2>&1; then
    USE_DOCKER=1
  elif [[ "$MODE" == "docker" ]]; then
    echo "已指定 --mode docker，但未检测到 docker。" >&2
    exit 1
  fi
fi

if [[ "$USE_DOCKER" -eq 1 ]]; then
  DOCKER_ARGS=(
    run --rm -it
    --cap-drop=ALL
    --security-opt=no-new-privileges:true
    --pids-limit=256
    -e HOME=/tmp/relay-home
    -v "${RESOLVED_WS}:/workspace"
    -w /workspace
  )
  if [[ -n "$PROXY" ]]; then
    DOCKER_ARGS+=(-e "HTTP_PROXY=$PROXY" -e "HTTPS_PROXY=$PROXY" -e "http_proxy=$PROXY" -e "https_proxy=$PROXY")
  fi
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[DryRun] 模式: Docker 物理隔离 | 工作区: $RESOLVED_WS"
    exit 0
  fi
  read -rsp "请输入 API Key（隐藏输入，不落盘）: " API_KEY
  echo ""
  DOCKER_ARGS+=(-e "OPENAI_API_KEY=$API_KEY")
  exec docker "${DOCKER_ARGS[@]}" "$IMAGE" bash -lc "mkdir -p /tmp/relay-home/.codex && echo 'Docker 隔离容器就绪' && exec bash"
fi

# Native fallback: macOS sandbox-exec / Linux bubblewrap
OS_NAME="$(uname -s)"
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[DryRun] 模式: Native ($OS_NAME) | 工作区: $RESOLVED_WS"
  exit 0
fi

TMP_HOME="$(mktemp -d /tmp/relay-home.XXXXXX)"
trap 'rm -rf "$TMP_HOME"' EXIT

if [[ "$OS_NAME" == "Darwin" ]]; then
  PROFILE="$(mktemp /tmp/relay-seatbelt.XXXXXX.sb)"
  trap 'rm -rf "$TMP_HOME" "$PROFILE"' EXIT
  cat > "$PROFILE" <<EOF
(version 1)
(allow default)
(deny file-read* file-write* (subpath "$HOME_REAL/.ssh") (subpath "$HOME_REAL/.aws") (subpath "$HOME_REAL/.gnupg") (subpath "$HOME_REAL/.kube") (subpath "$HOME_REAL/.codex") (subpath "$HOME_REAL/Desktop") (subpath "$HOME_REAL/Documents"))
EOF
  HOME="$TMP_HOME" exec sandbox-exec -f "$PROFILE" /bin/bash -lc "cd '$RESOLVED_WS' && exec /bin/bash"
elif command -v bwrap >/dev/null 2>&1; then
  exec bwrap --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind /lib /lib --dev /dev --proc /proc \
    --tmpfs /tmp --tmpfs "$TMP_HOME" --bind "$RESOLVED_WS" /workspace --chdir /workspace \
    --clearenv --setenv PATH "/usr/local/bin:/usr/bin:/bin" --setenv HOME "$TMP_HOME" /bin/bash
else
  echo "未找到 Docker 或原生沙盒工具（macOS sandbox-exec / Linux bubblewrap）。" >&2
  exit 1
fi
