#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"

export PATH="$HOME/.comagic/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

exec /usr/bin/python3 -u "$ROOT/agents/web.py" \
  --host "${COMAGIC_WEB_HOST:-0.0.0.0}" \
  --port "${COMAGIC_WEB_PORT:-4910}" \
  --directory "${COMAGIC_WEB_DIR:-$HOME}" \
  --name "${COMAGIC_WEB_NAME:-web@$(hostname)}"
