#!/usr/bin/env bash
# MonkeyDhBot — instalador Oracle Cloud Ampere A1 (ARM, 4 OCPU / 24GB). Requer sudo.
# Ubuntu 22.04/24.04 aarch64. Serviço systemd de SISTEMA (roda mesmo sem login).
# Uso:
#   git clone git@github.com:SHANDZIN/monkeydhbot.git ~/bot && cd ~/bot
#   chmod +x oracle/install.sh && ./oracle/install.sh
#   nano .env   # BOT_TOKEN, OWNER_ID, YOUTUBE_API_KEY...
#   sudo systemctl start bot && sudo journalctl -u bot -f
set -euo pipefail

BOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENV="$BOT_DIR/.venv"

echo "== [1/7] checando disco e SO =="
df -h / /dev/shm || true
lsb_release -a 2>/dev/null || cat /etc/os-release
uname -m  # esperado: aarch64

echo "== [2/7] pacotes do sistema (mínimo, sem recommends p/ economizar disco) =="
sudo apt-get update -qq
# python + ffmpeg (x264/vp9) + aria2 (download paralelo) + nodejs (desafio JS do yt-dlp) + git
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  python3 python3-venv python3-pip \
  ffmpeg aria2 nodejs git curl ca-certificates procps
sudo apt-get clean
sudo rm -rf /var/lib/apt/lists/*
node --version || echo "AVISO: nodejs ausente — yt-dlp pode falhar em challenge JS"
# Deno: runtime JS preferido do yt-dlp p/ o challenge EJS do YouTube (tem build ARM64)
if ! command -v deno >/dev/null; then
  echo "Instalando Deno..."
  curl -fsSL https://deno.land/install.sh | sudo DENO_INSTALL=/usr/local sh \
    || echo "AVISO: Deno falhou — vídeos com challenge EJS podem falhar"
fi
deno --version || true
ffmpeg -version | sed -n '1p'
aria2c --version | sed -n '1p'

echo "== [3/7] venv + dependências Python (sem cache p/ economizar disco) =="
export PYTHONDONTWRITEBYTECODE=1
if [ ! -x "$VENV/bin/python" ]; then
  python3 -m venv "$VENV"
fi
"$VENV/bin/pip" install --upgrade --no-cache-dir pip
"$VENV/bin/pip" install --no-cache-dir -r "$BOT_DIR/requirements.txt"
"$VENV/bin/python" -c "import platform; print(platform.machine(), platform.python_version())"

echo "== [4/7] RAM-disk p/ downloads (zero uso de disco + mais rápido) =="
# /dev/shm na Oracle = metade da RAM (~12GB). 4 downloads de até 2GB cabem com folga.
sudo mkdir -p /dev/shm/bot-tmp
sudo chmod 1777 /dev/shm/bot-tmp

echo "== [5/7] .env (não sobrescreve o seu) =="
if [ ! -f "$BOT_DIR/.env" ]; then
  cp "$BOT_DIR/oracle/env.example" "$BOT_DIR/.env"
  echo "Edite: nano $BOT_DIR/.env  (BOT_TOKEN é obrigatório)"
else
  echo ".env já existe, mantido."
  # garante as chaves de performance mesmo em .env antigo
  grep -q '^DL_WORKERS=' "$BOT_DIR/.env" || echo "DL_WORKERS=4" >> "$BOT_DIR/.env"
  grep -q '^DL_THREADS=' "$BOT_DIR/.env" || echo "DL_THREADS=16" >> "$BOT_DIR/.env"
  grep -q '^DL_FRAGMENTS=' "$BOT_DIR/.env" || echo "DL_FRAGMENTS=8" >> "$BOT_DIR/.env"
  grep -q '^ARIA_SPLIT=' "$BOT_DIR/.env" || echo "ARIA_SPLIT=16" >> "$BOT_DIR/.env"
  grep -q '^BOT_TMPDIR=' "$BOT_DIR/.env" || echo "BOT_TMPDIR=/dev/shm/bot-tmp" >> "$BOT_DIR/.env"
  grep -q '^USE_ARIA2=' "$BOT_DIR/.env" || echo "USE_ARIA2=0" >> "$BOT_DIR/.env"
  grep -q '^PYTHONDONTWRITEBYTECODE=' "$BOT_DIR/.env" || echo "PYTHONDONTWRITEBYTECODE=1" >> "$BOT_DIR/.env"
fi

echo "== [6/7] systemd (restart automático + limites altos) =="
sudo cp "$BOT_DIR/oracle/bot.service" /etc/systemd/system/bot.service
# ajusta usuário e caminho reais (template usa ubuntu/$HOME)
sudo sed -i "s|^User=.*|User=$(whoami)|; s|^WorkingDirectory=.*|WorkingDirectory=$BOT_DIR|; s|^ExecStart=.*|ExecStart=$VENV/bin/python $BOT_DIR/main.py|" /etc/systemd/system/bot.service
# journal pequeno p/ não comer disco à toa
sudo mkdir -p /etc/systemd/journald.conf.d
echo -e "[Journal]\nSystemMaxUse=100M\nRuntimeMaxUse=100M" | sudo tee /etc/systemd/journald.conf.d/bot.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable bot

echo "== [7/7] firewall (abre só SSH; Telegram usa saída HTTPS, não precisa entrada) =="
sudo ufw allow OpenSSH 2>/dev/null || true

echo ""
echo "PRONTO. Próximos passos:"
echo "  nano $BOT_DIR/.env        # preencha BOT_TOKEN / OWNER_ID"
echo "  sudo systemctl start bot && sudo journalctl -u bot -f"
echo "  /specs no Telegram (dono) p/ confirmar 4 cores / ~24GB"
