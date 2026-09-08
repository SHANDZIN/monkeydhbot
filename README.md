# 🐵 MonkeyDhBot

Sistema multifuncional para Telegram com arquitetura modular, focado em performance e entretenimento.

## 🚀 Módulos do Sistema

* **`main.py`**: Orquestrador central — handlers, `/status`, `/fila`, manutenção automática e tratamento global de erros.
* **`youtube.py`**: Busca e download de áudio/vídeo (yt-dlp com cascata de formatos, barra de progresso inline, fila com cancelamento, verificação real via ffprobe e fallback pela Data API).
* **`kang.py`**: Rouba e converte figurinhas estáticas ou em vídeo (WebM), com packs por usuário (SQLite).
* **`forca.py`**: Jogo da forca interativo via botões inline, com dicas e 500+ palavras PT-BR.
* **`velha.py`**: Jogo da velha 100% inline — Versus (2P), Solo vs bot (3 níveis, minimax), placar (SQLite), revanche e desistência com W.O.
* **`damas.py`**: Damas brasileiras 100% inline — Versus ou Solo vs bot (minimax com alfa-beta), placar (SQLite). Captura obrigatória (pedra come pra frente **e pra trás**), multicaptura, promoção a dama voadora, revanche e desistência com W.O.
* **`lobby.py`**: `/jogar` — lobby único que abre Forca, Velha ou Damas no botão (tabuleiro P&B limpo nas damas).

## 🛠️ Pré-requisitos

* **Python 3.10+**
* **FFmpeg** (com `ffprobe`): conversão MP3, junção DASH (720p+) e verificação de qualidade.
* **Node.js 18+**: motor JavaScript exigido pelo yt-dlp (habilitado via `js_runtimes: node`).
* **aria2c** (opcional): acelera downloads com múltiplas conexões.

No Termux (Android):

```bash
pkg update && pkg install python ffmpeg nodejs aria2 libjpeg-turbo -y
pip install -U "yt-dlp[default]" python-telegram-bot httpx python-dotenv pillow
```

> `psutil` não compila no Android — é opcional (`/status` mostra só a fila sem ele).

## 📦 Como Instalar

1. **Dependências**: `pip install -r requirements.txt`.
2. **Configuração**: preencha o `.env` (fica na pasta do `main.py`):
   * `BOT_TOKEN` — token do [@BotFather](https://t.me/BotFather).
   * `ADMIN_ID` — seu ID numérico (para `/status`).
   * `YOUTUBE_API_KEY` (opcional, grátis) — busca reserva quando o HTML do YouTube bloqueia.
   * `cookies.txt` (opcional, formato Netscape) — destrava 720p/1080p e estabiliza downloads.
3. **Execução**: `python main.py` (no Termux, use `nohup bash rodar.sh &` com wake-lock para 24/7).

## 📜 Créditos

Desenvolvido originalmente com o auxílio de:
* **Gemini (Google)**
* **ChatGPT (OpenAI)**

Revival, refatoração e novos recursos com a colaboração de:
* **Muse Spark (Meta) via OpenCode** — correção do `/yt` (EJS/Node, cascata DASH, ffprobe), fila com cancelamento, dicas na forca, velha e damas 100% inline com bots minimax, e blindagem geral anti-erro.
