import os
import gc
import asyncio
import warnings
import time
try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    psutil = None
    HAS_PSUTIL = False
    print("⚠️ psutil não instalado (normal no Termux/Android) — /status vai mostrar só a fila.")

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes
)

from dotenv import load_dotenv
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))
# Forca (só via lobby /jogar)
from forca import callback_forca
# Figurinhas
from kang import cmd_kang
# Velha (tudo inline: versus, solo, placar)
from velha import callback_velha
# Damas brasileiras (tudo inline: versus, solo)
from damas import callback_damas
# Lobby único de games
from lobby import cmd_jogar, callback_lobby
# YouTube
from youtube import cmd_yt, cmd_fila, youtube_button_handler, download_worker, download_queue, user_flood_map, cookies_status, COOKIES_FILE, YOUTUBE_API_KEY

warnings.filterwarnings("ignore", message="Tasks created via `Application.create_task`")

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip().strip("'\"")
_admin_raw = (os.getenv("ADMIN_ID") or "0").strip().strip("'\"")
try:
    ADMIN_ID = int(_admin_raw) if _admin_raw else 0
except ValueError:
    print(f"⚠️ ADMIN_ID inválido no .env: '{_admin_raw}'. Usando 0 (comando /status desativado).")
    ADMIN_ID = 0

# ================= MANUTENÇÃO =================

async def system_maintenance():
    """Limpeza automática de RAM e cache de usuários."""
    while True:
        await asyncio.sleep(600)
        gc.collect()
        now = time.time()
        # Limpa o flood map importado do youtube.py
        expired = [uid for uid, data in user_flood_map.items() if now - data['last_seen'] > 300]
        for uid in expired: del user_flood_map[uid]

# ================= COMANDOS GERAIS =================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🐒 **MonkeyDhBot de volta!**\n\n"
        "Comandos:\n"
        "🎮 /jogar - lobby: forca, velha ou damas 🎲\n"
        "⏳ /fila - downloads na espera\n"
        "🦹 /kang - roube figurinhas (responda uma mídia)\n"
        "🎵 /yt nome ou link - buscar e baixar áudio/vídeo",
        parse_mode='Markdown'
    )

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    try:
        if not HAS_PSUTIL:
            await update.message.reply_text(
                f"📊 **Estatísticas do MonkeyDhBot**\n\n"
                f"⏳ Fila de Downloads: `{download_queue.qsize()}`\n"
                f"_psutil indisponível no Termux/Android_",
                parse_mode='Markdown'
            )
            return
        p = psutil.Process(os.getpid())
        p.cpu_percent(interval=None)
        await asyncio.sleep(0.1)
        cpu = p.cpu_percent(interval=None)
        ram = p.memory_info().rss / (1024 * 1024)
        await update.message.reply_text(
            f"📊 **Estatísticas do MonkeyDhBot**\n\n"
            f"🖥 Uso da CPU: `{cpu:.1f}%` \n"
            f"💾 Uso de RAM: `{ram:.1f}MB` \n"
            f"⏳ Fila de Downloads: `{download_queue.qsize()}`",
            parse_mode='Markdown'
        )
    except Exception as e:
        print(f"Erro no status: {e}")

# ================= RUN =================

async def on_startup(app):
    # Inicia os workers importados
    app.create_task(download_worker())
    app.create_task(system_maintenance())

async def on_error(update, context):
    """Engole corridas benignas (msg apagada no meio do edit, callback velho)
    em vez de despejar traceback no log do Termux."""
    err = str(context.error)
    benign = (
        "Message to edit not found" in err
        or "Message to delete not found" in err
        or "message is not modified" in err
        or "Query is too old" in err
        or "query is too old" in err
    )
    if benign:
        return
    print(f"⚠️ Erro não tratado: {err[:300]}")

def main():
    if not BOT_TOKEN:
        print("❌ BOT_TOKEN não encontrado no .env! Preencha com o token do @BotFather.")
        return

    print(f"🍪 cookies: {cookies_status()} [{COOKIES_FILE}]")
    if YOUTUBE_API_KEY:
        print(f"🔑 YouTube API: configurada ({len(YOUTUBE_API_KEY)} chars) — busca reserva ativa")
    else:
        print("🔑 YouTube API: AUSENTE — busca reserva desativada (ponha YOUTUBE_API_KEY no .env ao lado do main.py)")

    builder = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .post_init(on_startup)
    )

    # Modo Bot API local é OPCIONAL (só se você rodar telegram-bot-api em localhost:8081).
    # No Termux / PC normal / hospedagem grátis, deixe USE_LOCAL_API=false (padrão).
    use_local = os.getenv("USE_LOCAL_API", "false").lower() == "true"
    if use_local:
        local_url = os.getenv("LOCAL_API_URL", "http://localhost:8081")
        builder = (
            builder
            .base_url(f"{local_url}/bot")
            .base_file_url(f"{local_url}/file/bot")
            .local_mode(True)
        )
        print(f"⚠️ Modo LOCAL_API ativado: {local_url}")

    app = builder.build()

    # Handlers da Forca (jogo só abre pelo lobby /jogar)
    app.add_handler(CallbackQueryHandler(callback_forca, pattern="^(letra_.*|desistir|novo_jogo|dica|lobby)$"))

    # Handlers da Velha (antes do catch-all do YouTube)
    app.add_handler(CallbackQueryHandler(callback_velha, pattern=r"^vh_"))

    # Handlers das Damas (antes do catch-all do YouTube)
    app.add_handler(CallbackQueryHandler(callback_damas, pattern=r"^dm_"))

    # Lobby de games (única entrada: /jogar)
    app.add_handler(CommandHandler("jogar", cmd_jogar))
    app.add_handler(CallbackQueryHandler(callback_lobby, pattern=r"^lb_"))

    # Handlers de Sistema e Kang
    app.add_handler(CommandHandler("kang", cmd_kang))
    app.add_handler(CommandHandler("status", cmd_status))

    # Handlers do YouTube
    app.add_handler(CommandHandler("yt", cmd_yt))
    app.add_handler(CommandHandler("fila", cmd_fila))
    app.add_handler(CallbackQueryHandler(youtube_button_handler))

    app.add_error_handler(on_error)
    app.run_polling()

if __name__ == "__main__":
    print(f"🐒 MONKEYDHBOT : RODANDO...")
    main()
