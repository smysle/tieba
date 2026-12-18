#!/usr/bin/env bash
# 用法：bash deploy/deploy.sh <host> [user] [key] [port]
# 示例：
#   bash deploy/deploy.sh <server-ip> root ~/.ssh/id_ed25519 22
#   PASSWORD='your-password' bash deploy/deploy.sh <server-ip> root '' 22
set -euo pipefail

HOST="${1:-${HOST:-}}"
if [ -z "$HOST" ]; then
  echo "用法：bash deploy/deploy.sh <host> [user] [key] [port]" >&2
  exit 1
fi
USER="${2:-root}"
KEY="${3:-}"
PORT="${4:-22}"
APP_DIR="${APP_DIR:-/opt/guatan}"
APP_PORT="${APP_PORT:-8788}"
GUATAN_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# BSD mktemp 只替换模板末尾的 X。每次传输用独立文件，远端也一样。
TAR="$(mktemp "${TMPDIR:-/tmp}/guatan-deploy.XXXXXX")"
trap 'rm -f "$TAR"' EXIT
trap 'exit 1' HUP INT TERM

SSH=(ssh -T -p "$PORT" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15)

if [ -n "${PASSWORD:-}" ]; then
  command -v sshpass >/dev/null || { echo "需要 sshpass" >&2; exit 1; }
  export SSHPASS="$PASSWORD"
  SSH=(sshpass -e "${SSH[@]}")
elif [ -n "$KEY" ]; then
  SSH+=(-i "$KEY")
fi

bash "$GUATAN_ROOT/deploy/install.sh" --pack > "$TAR"

# SSH 先经过目标机的登录 shell，参数使用 POSIX 单引号保护。
quote_arg() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# 一条连接内完成接收和清理。只从新包读取安装脚本，避免执行旧目录里可被服务修改的脚本。
REMOTE_SCRIPT="$(cat <<'REMOTE_EOF'
set -euo pipefail
work="$(mktemp -d /tmp/guatan-deploy.XXXXXX)"
trap 'rm -f "$work/package" "$work/install.sh"; rmdir "$work"' EXIT
trap 'exit 1' HUP INT TERM
cat > "$work/package"
tar -xOzf "$work/package" deploy/install.sh > "$work/install.sh"
test -s "$work/install.sh"
APP_DIR="$1" PORT="$2" SERVICE_USER="$3" SERVICE_GROUP="$4" \
  bash "$work/install.sh" "$work/package"
REMOTE_EOF
)"
"${SSH[@]}" -- "$USER@$HOST" bash -c "$(quote_arg "$REMOTE_SCRIPT")" guatan \
  "$(quote_arg "$APP_DIR")" "$(quote_arg "$APP_PORT")" \
  "$(quote_arg "${SERVICE_USER:-guatan}")" "$(quote_arg "${SERVICE_GROUP:-guatan}")" < "$TAR"

echo "部署完成。服务默认监听目标机 127.0.0.1:${APP_PORT}。"
echo "本地访问示例：ssh -p $PORT -L ${APP_PORT}:127.0.0.1:${APP_PORT} $USER@$HOST"
