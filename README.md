# MonkeyDhBot

Bot de Telegram para downloads, figurinhas, consultas e jogos. Use `/help` no bot para consultar os comandos.

## Hospedagem

O instalador do projeto foi preparado para uma VM Oracle Ampere A1 com Ubuntu 22.04 ou 24.04. É necessário ter Git, acesso ao repositório por SSH e um usuário com permissão de `sudo`.

Crie e cadastre a chave SSH **antes** do clone (o script `oracle/git-ssh.sh` só existe depois de clonar); ela é usada no clone e nas atualizações da VM. Execute com o usuário que será responsável pelo bot:

```bash
mkdir -p ~/.ssh && chmod 700 ~/.ssh
ssh-keygen -t ed25519 -f ~/.ssh/bot_github -N "" -C monkeydhbot-oracle
cat >> ~/.ssh/config <<'EOF'
Host github.com
  HostName github.com
  User git
  IdentityFile ~/.ssh/bot_github
  IdentitiesOnly yes
EOF
chmod 600 ~/.ssh/config
cat ~/.ssh/bot_github.pub
```

Cadastre a chave pública exibida em **GitHub > SHANDZIN/monkeydhbot > Settings > Deploy keys > Add deploy key**, com acesso somente de leitura (sem *write*). Se `~/.ssh/config` já tiver um bloco `Host github.com`, ajuste o `IdentityFile` dele para `~/.ssh/bot_github` em vez de duplicar o bloco. Confira o acesso e clone:

```bash
ssh -T git@github.com
git clone git@github.com:SHANDZIN/monkeydhbot.git ~/bot
cd ~/bot
bash oracle/install.sh
```

O `ssh -T` deve responder `Hi SHANDZIN/monkeydhbot! You've successfully authenticated...` (ele sai com código 1 mesmo no sucesso, pois o GitHub não oferece shell; o que vale é a mensagem).

O instalador prepara o ambiente Python, as ferramentas de mídia (FFmpeg, Node e Deno em versão fixa com checksum conferido, usados pelo yt-dlp nos desafios JS) e o serviço `bot` no systemd. O aria2c não é instalado: o downloader nativo é o padrão (`USE_ARIA2=0`); quem quiser o aria2 precisa instalá-lo à parte. Também cria o arquivo `.env` a partir de [oracle/env.example](oracle/env.example), caso ele ainda não exista.

## Configuração

Edite o arquivo na pasta do projeto:

```bash
nano .env
```

Preencha as credenciais:

```dotenv
BOT_TOKEN=seu_token_do_BotFather
OWNER_ID=seu_id_numerico_do_Telegram
YOUTUBE_API_KEY=
```

`BOT_TOKEN` é obrigatório. `OWNER_ID` libera os comandos administrativos e o envio de cookies para o dono. `YOUTUBE_API_KEY` é opcional e habilita a busca alternativa do YouTube.

Outras chaves opcionais (sem elas, o recurso correspondente fica desligado ou usa a reserva):

```dotenv
# GROQ_API_KEY=          # chatbot com IA (/chatbot on)
# X_BEARER_TOKEN=        # posts do X via GraphQL; sem ele, usa fx/vx
```

O `.env` é criado com permissão `600` (só o dono lê); mantenha assim, pois ele guarda os tokens.

Os valores abaixo são os padrões do projeto para a VM de 4 OCPU e 24 GB de RAM:

```dotenv
DL_WORKERS=6
DL_THREADS=16
DL_FRAGMENTS=8
USE_ARIA2=0
BOT_TMPDIR=/dev/shm/bot-tmp
```

`DL_WORKERS` controla quantos downloads rodam ao mesmo tempo. `BOT_TMPDIR` define a pasta temporária; o caminho acima usa memória RAM. Em servidores menores, ajuste a concorrência e a pasta conforme os recursos disponíveis.

### Músicas e vídeos

As músicas são enviadas como **MP3**, com título e artista no player do Telegram. Um MP3 já existente é preservado; outros formatos são convertidos com LAME VBR na qualidade 0, sem reduzir o bitrate automaticamente para caber no envio. A conversão para MP3 pode causar perda, pois o formato não é sem perdas. O FFmpeg é instalado pelo instalador normal do projeto.

Com a API local ativa, os vídeos são enviados na resolução escolhida, sem recompressão para diminuir o tamanho. Arquivos que ultrapassem o teto de 1900 MB são recusados. Na API pública, o teto é de 48 MB e vídeos podem ser comprimidos para caber. As figurinhas continuam sendo convertidas para cumprir os limites próprios do Telegram.


### Packs de figurinhas

O `/kang` salva apenas nos packs vinculados ao ID de quem chamou o comando. Copiar uma figurinha de outro pack não concede acesso a ele.

Responda a uma figurinha, foto, GIF ou vídeo com `/kang`, opcionalmente seguido de emojis. O primeiro pack é criado automaticamente. Com um único pack, ou com um pack padrão definido, o bot salva direto; com vários packs e sem padrão, mostra a escolha. Packs podem misturar figurinhas estáticas, animadas `.TGS` e de vídeo `.WEBM`.

No privado, envie `/kang` sem responder a uma mensagem para ver seus packs, escolher ou remover o padrão e criar outro pack. O botão **Criar pack novo** pede a primeira mídia, quando necessário, e depois título e emoji por respostas no chat. É possível ter até 10 packs, com 120 figurinhas por pack. Os packs novos usam o ID numérico do Telegram e funcionam mesmo sem `@username` ou após trocar o nome de usuário.

Para recuperar um pack antigo que não aparece no painel, o dono configurado em `OWNER_ID` pode usar `/kang vincular nome_do_pack`. Para confirmar o pack de outra pessoa, use `/kang vincular nome_do_pack ID_do_dono`. Essa vinculação é uma confirmação administrativa: confira o proprietário antes de executá-la. O nome é a parte depois de `https://t.me/addstickers/`.

Para recuperar seu próprio pack, o dono também pode responder a uma figurinha dele com `/kang vincular`, ou informar o link completo no lugar do nome. Faça isso uma vez por pack; depois ele volta a aparecer no painel.

Somente packs criados por este bot podem ser vinculados. Packs antigos com nome baseado no ID numérico são recuperados automaticamente; nomes por `@username` precisam da confirmação acima. Preserve `media/kang.db` nos backups, pois ele guarda os vínculos de propriedade.

### Cookies do YouTube

Como dono, envie um arquivo `cookies.txt` no formato Netscape no privado do bot. Ele substitui os cookies anteriores e é usado apenas no YouTube. O Instagram é acessado sem login.

### Telegram Bot API local

Para instalar e ativar na VM Ubuntu, execute como o mesmo usuário da instalação do bot:

```bash
bash oracle/local-api.sh
```

O instalador pede o `api_id` e o `api_hash`, obtidos em [my.telegram.org](https://my.telegram.org), compila o [servidor oficial](https://github.com/tdlib/telegram-bot-api), configura seu início automático e migra o bot. A primeira compilação pode demorar; o bot continua rodando durante essa etapa. O hash é digitado com entrada oculta. As credenciais e o backup do `.env` ficam em `~/.local/share/monkeydhbot/local-api/`, com acesso restrito ao usuário.

Você também pode preencher `TELEGRAM_API_ID` e `TELEGRAM_API_HASH` no `.env` antes de executar o instalador. Depois da instalação, as atualizações continuam normalmente por `/atualizar`.

O instalador configura automaticamente no `.env`:

```dotenv
USE_LOCAL_API=true
LOCAL_API_URL=http://127.0.0.1:8081
```

Com essa opção, o bot utiliza um teto de envio de 1900 MB; sem ela, utiliza 48 MB. O serviço `monkeydhbot-local-api` escuta apenas dentro da VM, sem precisar abrir porta no firewall, roda com teto de memória de 4 GB e um timer diário (`monkeydhbot-local-api-cleanup.timer`) apaga os arquivos de mídia com mais de 2 dias guardados por ele — o servidor local nunca remove esses arquivos sozinho, e sem a limpeza eles encheriam o disco. Para consultar seus registros, use `sudo journalctl -u monkeydhbot-local-api -n 50`.

Se já usa um servidor Bot API próprio na mesma máquina, basta configurar `USE_LOCAL_API=true` e `LOCAL_API_URL` com o endereço loopback dele (`127.0.0.1`/`localhost`) e reiniciar o bot; endereços remotos são recusados. Não execute o instalador acima sobre outra instalação.

## Iniciar e acompanhar

Depois de salvar o `.env`:

```bash
sudo systemctl start bot
sudo systemctl status bot
sudo journalctl -u bot -f
```

O serviço fica habilitado para iniciar com a VM. Após alterar o `.env`, reinicie:

```bash
sudo systemctl restart bot
```

Para parar o bot, use `sudo systemctl stop bot`. Para conferir os recursos do servidor, execute `bash oracle/check.sh`.

## Atualização

O acesso SSH já foi configurado antes do clone (ver [Hospedagem](#hospedagem)); para conferir ou reconfigurar a chave do serviço, execute como o mesmo usuário usado na instalação:

```bash
bash oracle/git-ssh.sh
bash oracle/git-ssh.sh --test
```

Durante a configuração, cadastre a chave pública exibida nas **Deploy keys** do repositório, com acesso somente de leitura.

Para atualizar o código, instalar as dependências e reiniciar:

```bash
bash oracle/update.sh
```

Pelo Telegram, o dono também pode usar `/atualizar` ou `/reiniciar`.

## Backup

Use `/backup` no Telegram como dono para receber um `.zip` único com todos os bancos do bot (também enviado automaticamente aos domingos). Para restaurar, responda ao arquivo `.zip` com `/restaurar` — todos os bancos são validados antes de aplicar e o bot reinicia sozinho ao final. Backups antigos com um único `.db` também são aceitos.

## Logs privados

Configure `OWNER_ID` e envie `/start` no privado do bot. Depois, use `/logs` para receber um `.txt` com as últimas 300 linhas ou `/logs 1000` para pedir mais contexto (até 2000 linhas). Mesmo chamado em um grupo, o arquivo vai somente para o privado do dono.

Erros registrados também geram relatórios automáticos, com horário, revisão do código, detalhes da falha e contexto recente. Configure no `.env`:

```dotenv
LOG_ERROR_ALERTS=true
LOG_ERROR_INTERVAL=300
```

`LOG_ERROR_INTERVAL` é o intervalo mínimo, em segundos, entre relatórios automáticos; ocorrências próximas são agrupadas. Use `LOG_ERROR_ALERTS=false` para manter apenas a consulta por `/logs`. Reinicie após alterar essas opções.

Os registros ficam em `logs/`, com rotação de três arquivos de aproximadamente 2 MB cada. Os relatórios ocultam credenciais conhecidas e não incluem o conteúdo completo das mensagens recebidas. Se o Telegram estiver indisponível, o bot mantém os erros pendentes e tenta entregá-los depois, enquanto o processo continuar rodando.

## Desenvolvimento

Instale as dependências de desenvolvimento e rode a suíte completa antes de qualquer push para a `master`:

```bash
pip install -r requirements-dev.txt
ruff check .
python -m unittest discover -s tests
```

O `ruff.toml` da raiz define as regras de lint do projeto (rode `ruff check .` antes do push; o CI roda a suíte em Python 3.10/3.12/3.14). Mudanças vão direto na `master`, agrupadas em um único commit, com o número de versão em `VERSION` incrementado (patch de 1 a 9, depois sobe o minor).
