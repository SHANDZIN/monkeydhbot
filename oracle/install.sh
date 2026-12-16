#!/usr/bin/env bash
# Instala o serviço do bot em Ubuntu na Oracle Cloud Ampere A1.
set -euo pipefail

BOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENV="$BOT_DIR/.venv"

echo "== [1/7] checando disco e SO =="
df -h / /dev/shm || true
lsb_release -a 2>/dev/null || cat /etc/os-release
uname -m  # esperado: aarch64

echo "== [2/7] pacotes do sistema (mínimo, sem recommends p/ economizar disco) =="
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  python3 python3-venv \
  ffmpeg nodejs git curl ca-certificates procps unzip
sudo apt-get clean
sudo rm -rf /var/lib/apt/lists/*
node --version || echo "AVISO: nodejs ausente — yt-dlp pode falhar em challenge JS"
DENO_VERSION="2.9.8"
deno_pinado() {
  case "$(deno --version 2>/dev/null | sed -n '1p' || true)" in
    "deno $DENO_VERSION"|"deno $DENO_VERSION "*) return 0 ;;
    *) return 1 ;;
  esac
}
if ! deno_pinado; then
  echo "Instalando Deno v$DENO_VERSION (versão fixa, checksum conferido)..."
  case "$(uname -m)" in
    aarch64) DENO_ZIP="deno-aarch64-unknown-linux-gnu.zip"
             DENO_SHA256="d49596c20b9788cf8f5d8ddf644103d4bde56ed239753f0bdb92ba9361d51905" ;;
    x86_64)  DENO_ZIP="deno-x86_64-unknown-linux-gnu.zip"
             DENO_SHA256="e890975bc2549807bbcc0b584ffafda72cc7c93349dd99c80483dd784f6c4609" ;;
    *)       DENO_ZIP="" ;;
  esac
  if [ -n "$DENO_ZIP" ]; then
    DENO_TMP="$(mktemp -d)"
    if curl -fsSL --connect-timeout 10 --max-time 180 --retry 3 --retry-delay 2 \
         -o "$DENO_TMP/deno.zip" \
         "https://github.com/denoland/deno/releases/download/v$DENO_VERSION/$DENO_ZIP" \
       && echo "$DENO_SHA256  $DENO_TMP/deno.zip" | sha256sum -c - >/dev/null \
       && unzip -q -o "$DENO_TMP/deno.zip" -d "$DENO_TMP"; then
      sudo install -m 755 "$DENO_TMP/deno" /usr/local/bin/deno
    else
      echo "AVISO: Deno falhou ou checksum não confere — vídeos com challenge EJS podem falhar (Node segue como reserva)"
    fi
    rm -rf "$DENO_TMP"
  else
    echo "AVISO: arquitetura sem Deno pinado — Node segue como runtime JS"
  fi
fi
deno --version || true
if ! deno_pinado; then
  echo "AVISO: o deno em uso ($(command -v deno || echo ausente)) não é o v$DENO_VERSION pinado"
fi
ffmpeg -version | sed -n '1p'

echo "== [3/7] venv + dependências Python (sem cache p/ economizar disco) =="
export PYTHONDONTWRITEBYTECODE=1
PY_SISTEMA="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PY_VENV=""
if [ -x "$VENV/bin/python" ]; then
  PY_VENV="$("$VENV/bin/python" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
fi
BOT_PARADO=0
if [ "$PY_VENV" != "$PY_SISTEMA" ]; then
  if [ -d "$VENV" ]; then
    echo "venv com Python ${PY_VENV:-quebrado} != sistema $PY_SISTEMA: recriando..."
    if systemctl is-active --quiet bot; then
      echo "Parando o bot antes de recriar o venv..."
      sudo systemctl stop bot
      BOT_PARADO=1
      trap 'if [ "$BOT_PARADO" = 1 ]; then sudo systemctl start bot || true; fi' EXIT
    fi
    rm -rf "$VENV"
  fi
  python3 -m venv "$VENV"
fi
"$VENV/bin/pip" install --upgrade --no-cache-dir pip
"$VENV/bin/pip" install --no-cache-dir -r "$BOT_DIR/requirements.txt"
"$VENV/bin/python" -c "import platform; print(platform.machine(), platform.python_version())"

echo "== [4/7] RAM-disk p/ downloads (zero uso de disco + mais rápido) =="
sudo install -d -o "$(whoami)" -m 700 /dev/shm/bot-tmp

echo "== [5/7] .env (não sobrescreve o seu) =="
if [ ! -f "$BOT_DIR/.env" ]; then
  install -m 600 "$BOT_DIR/oracle/env.example" "$BOT_DIR/.env"
  echo "Edite: nano $BOT_DIR/.env  (BOT_TOKEN é obrigatório)"
else
  echo ".env já existe, mantido."
  chmod 600 "$BOT_DIR/.env"
  # garante as chaves de performance mesmo em .env antigo
  garante_chave() {
    if ! grep -Eq "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=" "$BOT_DIR/.env"; then
      if [ -s "$BOT_DIR/.env" ] && [ -n "$(tail -c 1 "$BOT_DIR/.env")" ]; then
        echo >> "$BOT_DIR/.env"
      fi
      echo "$1=$2" >> "$BOT_DIR/.env"
    fi
  }
  garante_chave DL_WORKERS 6
  garante_chave DL_THREADS 16
  garante_chave DL_FRAGMENTS 8
  garante_chave BOT_TMPDIR /dev/shm/bot-tmp
  garante_chave USE_ARIA2 0
fi

echo "== [6/7] systemd (restart automático + limites altos) =="
UNIT_TMP="$(mktemp)"
BOT_USER="$(whoami)" BOT_DIR="$BOT_DIR" awk '
  /^User=/ { print "User=" ENVIRON["BOT_USER"]; next }
  /^WorkingDirectory=/ { dir = ENVIRON["BOT_DIR"]; gsub(/%/, "%%", dir);
                         print "WorkingDirectory=" dir; next }
  /^ExecStart=/ { dir = ENVIRON["BOT_DIR"];
                  gsub(/\\/, "\\\\", dir); gsub(/"/, "\\\"", dir); gsub(/%/, "%%", dir);
                  print "ExecStart=\"" dir "/.venv/bin/python\" \"" dir "/main.py\""; next }
  { print }
' "$BOT_DIR/oracle/bot.service" > "$UNIT_TMP"
sudo install -m 644 "$UNIT_TMP" /etc/systemd/system/bot.service
rm -f "$UNIT_TMP"
sudo mkdir -p /etc/systemd/journald.conf.d
if [ ! -f /etc/systemd/journald.conf.d/bot.conf ]; then
  echo -e "[Journal]\nSystemMaxUse=100M\nRuntimeMaxUse=100M" | sudo tee /etc/systemd/journald.conf.d/bot.conf >/dev/null
  echo "AVISO: teto de journal criado; vale após reiniciar o journald ou a VM."
fi
sudo systemctl daemon-reload
sudo systemctl enable bot
if [ "$BOT_PARADO" = 1 ] || systemctl is-active --quiet bot; then
  echo "Bot já estava rodando: reiniciando p/ aplicar unit/dependências novas..."
  sudo systemctl restart bot
  BOT_PARADO=0
fi

echo "== [7/7] firewall (abre só SSH; Telegram usa saída HTTPS, não precisa entrada) =="
sudo ufw allow OpenSSH 2>/dev/null || true

echo ""
echo "PRONTO. Próximos passos:"
echo "  nano $BOT_DIR/.env        # preencha BOT_TOKEN / OWNER_ID"
echo "  sudo systemctl start bot && sudo journalctl -u bot -f"
echo "  /specs no Telegram (dono) p/ confirmar 4 cores / ~24GB"
