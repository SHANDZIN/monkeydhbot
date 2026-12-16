#!/usr/bin/env bash
# Atualiza o bot na VM Oracle e reinicia o serviço.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "ERRO: há alterações locais em arquivos versionados; guarde ou desfaça (git status) e rode de novo." >&2
  exit 1
fi
if [ ! -x .venv/bin/python ]; then
  echo "ERRO: .venv ausente; rode bash oracle/install.sh primeiro." >&2
  exit 1
fi
ANTES="$(git rev-parse HEAD)"
SNAPSHOT="$(mktemp)"
trap 'rm -f "$SNAPSHOT"' EXIT
if ! .venv/bin/pip freeze > "$SNAPSHOT" 2>/dev/null || [ ! -s "$SNAPSHOT" ]; then
  echo "AVISO: não consegui salvar o snapshot das dependências; rollback do venv indisponível nesta atualização." >&2
  : > "$SNAPSHOT"
fi
reverter() {
  if [ "$(git rev-parse HEAD)" != "$ANTES" ]; then
    git reset --hard "$ANTES" >/dev/null && echo "Código revertido para o commit anterior." >&2
  fi
  if [ -s "$SNAPSHOT" ]; then
    echo "Reinstalando o snapshot das dependências anteriores..." >&2
    if timeout 600 .venv/bin/pip install --no-cache-dir -q -r "$SNAPSHOT"; then
      echo "Dependências revertidas para o snapshot anterior." >&2
    else
      echo "AVISO: rollback das dependências falhou; o venv pode estar inconsistente. Rode bash oracle/install.sh para reconstruí-lo." >&2
    fi
  fi
}
git pull --ff-only origin master
if ! timeout 120 .venv/bin/python -m compileall -q \
     -x '(^|[/\\])(tests|__pycache__|\.venv|venv)([/\\]|$)' .; then
  echo "ERRO: o código novo não compila; não reiniciei o serviço." >&2
  reverter
  exit 1
fi
if ! .venv/bin/pip install --no-cache-dir -r requirements.txt; then
  echo "ERRO: pip falhou; não reiniciei o serviço, o bot segue rodando a versão antiga." >&2
  reverter
  echo "Corrija o erro acima e rode bash oracle/update.sh de novo." >&2
  exit 1
fi
.venv/bin/pip install --no-cache-dir -q -U "yt-dlp[default]" || echo "AVISO: upgrade do yt-dlp falhou, seguindo com a versão atual"
sudo systemctl restart bot
sleep 2
sudo systemctl is-active bot
sudo journalctl -u bot -n 20 --no-pager
