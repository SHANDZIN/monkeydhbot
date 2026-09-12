#!/usr/bin/env bash
# Atualiza o bot na VM Oracle e reinicia o serviço.
set -euo pipefail
cd "$(dirname "$0")/.."
git pull --ff-only
.venv/bin/pip install --no-cache-dir -r requirements.txt
sudo systemctl restart bot
sleep 2
sudo systemctl is-active bot
sudo journalctl -u bot -n 20 --no-pager
