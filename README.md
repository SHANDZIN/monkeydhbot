# 🐵 MonkeyDhBot

Bot de Telegram: downloads, figurinhas, ficha de celular e jogos.

Manda `/help` no bot p/ ver os comandos.

## Rodar (Termux)

```bash
pkg install python ffmpeg nodejs aria2 -y
pip install -r requirements.txt
python main.py
```

## Config (.env)

```
BOT_TOKEN=
YOUTUBE_API_KEY=      # opcional, busca reserva
OWNER_ID=             # opcional, seu id (trava /backup e cookies)
DL_WORKERS=2          # downloads simultâneos
DL_THREADS=6
```

`cookies.txt` destrava qualidade do YouTube: mande o arquivo no PV do bot que ele ativa sozinho.
