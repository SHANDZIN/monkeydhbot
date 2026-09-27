# 🐵 MonkeyDhBot (branch Oracle)

Bot de Telegram: downloads, figurinhas, ficha de celular e jogos.

Manda `/help` no bot p/ ver os comandos.

## Rodar na Oracle Cloud (Ampere A1 — ARM 4c/24GB, recomendado)

Pré-requisitos: VM Ampere A1 com Ubuntu 22.04/24.04, acesso SSH com sudo
e o repo clonável pela VM. Telegram só usa saída HTTPS — não precisa
abrir porta de entrada além do SSH.

### 1. Instalação

```bash
git clone git@github.com:SHANDZIN/monkeydhbot.git ~/bot && cd ~/bot
chmod +x oracle/*.sh && ./oracle/install.sh
```

O `install.sh` instala `python3-venv`, `ffmpeg`, `aria2`, `nodejs` e `git`
(builds `arm64` via apt), cria a venv, configura downloads na RAM
(`/dev/shm/bot-tmp`, zero disco e mais rápido no ffmpeg) e registra o
serviço systemd `bot` (restart automático + journal limitado a 100MB).

### 2. Configuração (.env)

```bash
nano .env   # copiado de oracle/env.example no install
```

```
BOT_TOKEN=            # obrigatório (@BotFather)
OWNER_ID=             # seu id (trava /backup, /specs, /atualizar, cookies)
YOUTUBE_API_KEY=      # opcional, busca reserva
DL_WORKERS=4          # defaults já otimizados p/ 4c/24GB
DL_THREADS=16
DL_FRAGMENTS=8
ARIA_SPLIT=16
BOT_TMPDIR=/dev/shm/bot-tmp
```

O bot auto-detecta a VM (`/specs` mostra `Oracle Ampere ARM`).

### 3. Subir e acompanhar

```bash
sudo systemctl start bot && sudo journalctl -u bot -f
```

Confirme no Telegram (como dono): `/specs` (4 cores / ~24GB) e `/speed`.

### 4. Repo privado (SSH, uma vez só)

O `/atualizar` faz `git pull` na VM, então repo privado precisa de auth
não-interativa. Rode **como o mesmo usuário do serviço** (`User=` no
`bot.service`, geralmente o seu login):

```bash
./oracle/git-ssh.sh
# cadastre a chave exibida em GitHub > SHANDZIN/monkeydhbot > Settings > Deploy keys (read-only)
./oracle/git-ssh.sh --test   # esperado: "Hi USER! You've successfully authenticated"
sudo systemctl restart bot
```

### 5. Atualizar e reiniciar

- `/atualizar` (dono, no Telegram): `git pull` + `pip install` + restart.
  Se o `pip` falhar, ele **não reinicia** (mantém a versão antiga).
- `/reiniciar` (dono): só reinicia, sem `git pull`. Funciona sob systemd.
- Via SSH: `./oracle/update.sh` (pull + deps + `systemctl restart`) e
  `./oracle/check.sh` (CPU/RAM/disco/rede + dica de expansão de disco).

### 6. Problemas comuns

- `/atualizar` diz "privado sem auth": refaça o passo 4 com o usuário certo
  (`whoami` ≠ usuário do serviço é a causa mais comum).
- Disco cheio (`df -h /`): a Oracle dá até 200GB grátis no boot volume.
  Amplie no console OCI (volume de inicialização → 100-150GB) e na VM:
  `sudo growpart /dev/sda 1 && sudo resize2fs /dev/sda1` (ajuste o device
  via `lsblk` se for diferente).
- YouTube pedindo login / qualidade baixa: mande um `cookies.txt`
  Netscape no PV do bot (ele substitui os cookies do YouTube e ativa na hora) — `🍪` no log do boot mostra o status.
- Instagram falhando ("empty media response"): o acesso é sempre anônimo e
  só posts públicos são suportados. Cookies enviados ao bot são usados apenas
  no YouTube. Posts de foto (Insta/X) são enviados como foto/álbum.
- Não use Docker aqui: a imagem come ~1GB à toa; systemd + venv é mais leve.


## Testes locais

Com as dependências instaladas, execute dentro da pasta do projeto:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Os testes usam respostas simuladas para Telegram e sites, bancos temporários e
partidas geradas localmente. Não iniciam o bot nem enviam mensagens reais.
Downloads e autenticação nos serviços externos ainda precisam de validação
no ambiente de uso.

No jogo da memória, cliques de uma rodada anterior são descartados. Em grupos,
pares diferentes permanecem visíveis até a próxima escolha, evitando uma edição
extra para escondê-los. O bot também espaça mais as atualizações em grupos e
avisa quando precisa aguardar o Telegram. Os
[limites do Telegram](https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this)
continuam se aplicando.

As correções de captura, coroação e contagem de lances nas damas seguem as
[regras da Confederação Brasileira de Damas](https://midiasstoragesec.blob.core.windows.net/001/2019/04/cbjd-regras-damas-010113.pdf).

Mídias que permanecerem em outros formatos após a conversão são enviadas como
arquivo, preservando a extensão original, conforme os formatos aceitos pela
[API do Telegram](https://core.telegram.org/bots/api#sendvideo).
