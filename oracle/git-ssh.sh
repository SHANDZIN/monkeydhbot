#!/usr/bin/env bash
# Configura auth SSH (deploy key read-only) p/ repo PRIVADO SHANDZIN/monkeydhbot na VM Oracle.
# Rode COMO O MESMO USUÁRIO do serviço (`User=` no oracle/bot.service) —
# senão o /atualizar continua sem acesso.
# Uso:
#   chmod +x oracle/git-ssh.sh && ./oracle/git-ssh.sh
#   # cadastre a chave exibida em GitHub > SHANDZIN/monkeydhbot > Settings > Deploy keys (read-only)
#   ./oracle/git-ssh.sh --test
set -euo pipefail

KEY="$HOME/.ssh/bot_github"
CFG="$HOME/.ssh/config"

if [ "${1:-}" = "--test" ]; then
  echo "== testando auth =="
  ssh -o BatchMode=yes -T git@github.com 2>&1 || true
  echo "== remote atual =="
  git -C "$(cd "$(dirname "$0")/.." && pwd)" remote -v
  exit 0
fi

mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"

if [ ! -f "$KEY" ]; then
  ssh-keygen -t ed25519 -f "$KEY" -N "" -C "monkeydhbot-oracle"
  echo "Chave criada."
else
  echo "Chave já existe, reaproveitando."
fi
chmod 600 "$KEY"

# força o ssh a usar ESTA chave no github.com
if ! grep -q "Host github.com" "$CFG" 2>/dev/null; then
  printf '\nHost github.com\n  HostName github.com\n  User git\n  IdentityFile %s\n  IdentitiesOnly yes\n' "$KEY" >> "$CFG"
  chmod 600 "$CFG"
  echo "Adicionado bloco github.com em ~/.ssh/config"
else
  echo "~/.ssh/config já tem Host github.com — confira se IdentityFile aponta p/ $KEY"
fi

echo ""
echo "1) Copie a chave abaixo e cadastre em:"
echo "   GitHub > SHANDZIN/monkeydhbot > Settings > Deploy keys > Add (read-only, sem write):"
echo "---"
cat "$KEY.pub"
echo "---"
read -r -p "2) Já cadastrou? [Enter p/ trocar o remote p/ SSH, Ctrl+C p/ sair] " _
BOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
URL_ATUAL="$(git -C "$BOT_DIR" remote get-url origin)"
echo "Remote atual: $URL_ATUAL"
# converte https://github.com/USER/REPO(.git) -> git@github.com:USER/REPO.git
if [[ "$URL_ATUAL" == https://github.com/* ]]; then
  PATH_PART="${URL_ATUAL#https://github.com/}"
  PATH_PART="${PATH_PART%.git}"
  git -C "$BOT_DIR" remote set-url origin "git@github.com:${PATH_PART}.git"
  echo "Remote trocado p/ SSH."
elif [[ "$URL_ATUAL" == git@github.com:* ]]; then
  echo "Remote já é SSH, nada a trocar."
else
  echo "Remote desconhecido, ajuste manual: git remote set-url origin git@github.com:SHANDZIN/monkeydhbot.git"
fi
echo ""
echo "3) Testando (esperado: 'Hi USER! You've successfully authenticated'):"
ssh -o BatchMode=yes -T git@github.com 2>&1 || true
echo ""
echo "Pronto. /atualizar e ./oracle/update.sh passam a funcionar sem senha."
