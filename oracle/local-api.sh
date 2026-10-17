#!/usr/bin/env bash
# Execute como o mesmo usuário da instalação do bot, sem sudo no comando inteiro.
set -euo pipefail
set +x
BOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
if [ ! -x "$BOT_DIR/.venv/bin/python" ]; then
  echo "Execute primeiro o instalador normal: bash oracle/install.sh" >&2
  exit 1
fi
exec "$BOT_DIR/.venv/bin/python" "$BOT_DIR/oracle/local_api.py"
