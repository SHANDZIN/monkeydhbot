#!/usr/bin/env bash
# Configura a chave SSH; execute como o mesmo usuário do serviço do bot.
set -euo pipefail

KEY="$HOME/.ssh/bot_github"
CFG="$HOME/.ssh/config"

testar_ssh() {
  local saida
  saida="$(ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 -T git@github.com 2>&1 || true)"
  echo "$saida"
  case "$saida" in
    *"successfully authenticated"*) return 0 ;;
    *) return 1 ;;
  esac
}

if [ "${1:-}" = "--test" ]; then
  echo "== testando auth =="
  if testar_ssh; then
    AUTH_OK=1
  else
    AUTH_OK=0
  fi
  echo "== remote atual =="
  git -C "$(cd "$(dirname "$0")/.." && pwd)" remote -v
  if [ "$AUTH_OK" != 1 ]; then
    echo "ERRO: autenticação SSH no GitHub falhou." >&2
    exit 1
  fi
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
if [ ! -f "$KEY.pub" ]; then
  ssh-keygen -y -f "$KEY" > "$KEY.pub"
  chmod 644 "$KEY.pub"
  echo "Chave pública regenerada a partir da privada."
fi

# força o ssh a usar ESTA chave no github.com
if ! grep -Eq "^[[:space:]]*Host[[:space:]]+([^[:space:]]+[[:space:]]+)*github\.com([[:space:]]|$)" "$CFG" 2>/dev/null; then
  CFG_TMP="$(mktemp)"
  printf 'Host github.com\n  HostName github.com\n  User git\n  IdentityFile %s\n  IdentitiesOnly yes\n\n' "$KEY" > "$CFG_TMP"
  [ -f "$CFG" ] && cat "$CFG" >> "$CFG_TMP"
  mv "$CFG_TMP" "$CFG"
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
URL_ATUAL="$(git -C "$BOT_DIR" remote get-url origin 2>/dev/null || true)"
if [ -z "$URL_ATUAL" ]; then
  echo "ERRO: repositório sem remote origin; ajuste manual: git remote add origin git@github.com:SHANDZIN/monkeydhbot.git" >&2
  exit 1
fi
echo "Remote atual: $URL_ATUAL"
if [[ "$URL_ATUAL" == https://github.com/* ]]; then
  PATH_PART="${URL_ATUAL#https://github.com/}"
  PATH_PART="${PATH_PART%.git}"
  git -C "$BOT_DIR" remote set-url origin "git@github.com:${PATH_PART}.git"
  echo "Remote trocado p/ SSH."
elif [[ "$URL_ATUAL" == git@github.com:* ]]; then
  echo "Remote já é SSH, nada a trocar."
else
  echo "ERRO: remote desconhecido ($URL_ATUAL), ajuste manual: git remote set-url origin git@github.com:SHANDZIN/monkeydhbot.git" >&2
  exit 1
fi
echo ""
echo "3) Testando (esperado: 'Hi USER! You've successfully authenticated'):"
if ! testar_ssh; then
  echo "" >&2
  echo "ERRO: autenticação SSH falhou; confira se a chave acima foi cadastrada como Deploy key (read-only) e rode bash oracle/git-ssh.sh --test." >&2
  exit 1
fi
echo ""
echo "Pronto. /atualizar e bash oracle/update.sh passam a funcionar sem senha."
