import os
import gc
import asyncio
import warnings
import psutil
import time

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes
)

from dotenv import load_dotenv
# Forca
from forca import cmd_forca, callback_forca
# Figurinhas
from kang import cmd_kang
# YouTube
from youtube import cmd_yt, youtube_button_handler, download_worker, download_queue, user_flood_map

load_dotenv()
warnings.filterwarnings("ignore", message="Tasks created via `Application.create_task`")

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", 0))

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

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    try:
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

def main():
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .base_url("http://localhost:8081/bot")
        .base_file_url("http://localhost:8081/file/bot")
        .local_mode(True)
        .connect_timeout(30)
        .read_timeout(30)
        .build()
    )

    # Handlers da Forca
    app.add_handler(CommandHandler("forca", cmd_forca))
    app.add_handler(CallbackQueryHandler(callback_forca, pattern="^(letra_.*|desistir|novo_jogo)$"))

    # Handlers de Sistema e Kang
    app.add_handler(CommandHandler("kang", cmd_kang))
    app.add_handler(CommandHandler("status", cmd_status))

    # Handlers do YouTube
    app.add_handler(CommandHandler("yt", cmd_yt))
    app.add_handler(CallbackQueryHandler(youtube_button_handler))

    app.post_init = on_startup
    app.run_polling()

if __name__ == "__main__":
    print(f"🐒 MONKEYDHBOT : RODANDO...")
    main()
