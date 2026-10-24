import os
import gc
import asyncio
import warnings
import time
import logging

from telegram import Update
from telegram.error import BadRequest, NetworkError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters
)

from dotenv import load_dotenv
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"), override=True)
from diagnostics import cmd_logs, configure_logging, update_context

# Captura inclusive mensagens emitidas durante os imports, sem efeitos ao importar em testes.
DIAGNOSTICS = configure_logging(BASE_DIR) if __name__ == "__main__" else None
logger = logging.getLogger(__name__)
from games.forca import callback_forca
from media.kang import cmd_kang, callback_kang, kang_creation_reply, KANG_CREATION_REPLIES
from games.velha import callback_velha
from games.damas import callback_damas
from games.memoria import callback_memoria, shutdown_memoria
from games.minas import callback_minas
from lobby import cmd_jogar, callback_lobby
from media.youtube import cmd_yt, youtube_button_handler, YOUTUBE_API_KEY, api_selftest
from media.downloader import download_worker, user_flood_map, cookies_status, find_cookies, N_DL_WORKERS, MAX_WORKERS, cookies_doc_handler, _has_impersonate
from media.autodl import auto_dl
from rotina import contar_msg, rotina_loop, cmd_backup, limpeza_diaria, cmd_restart, cmd_atualizar, cmd_restaurar
from utils import cmd_clima, cmd_speed, cmd_specs
from misc.gsmarena import cmd_gsm, gsm_callback
from misc.help import cmd_help, help_callback
from misc.ask import cmd_pergunta, log_ia_config
from settings import telegram_api_config
from dispatch import MessageUpdateProcessor

warnings.filterwarnings("ignore", message="Tasks created via `Application.create_task`")

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip().strip("'\"")

async def system_maintenance():
    last_clean = ""
    while True:
        await asyncio.sleep(600)
        gc.collect()
        now = time.time()
        expired = [uid for uid, data in user_flood_map.items() if now - data['last_seen'] > 300]
        for uid in expired: del user_flood_map[uid]
        dia = time.strftime('%Y-%m-%d', time.gmtime(now - 3 * 3600))
        if dia != last_clean:
            last_clean = dia
            try:
                await limpeza_diaria()
            except Exception:
                logger.exception("Falha na limpeza diária")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    if (getattr(context, 'args', None) == ['stickers']
            and getattr(update.effective_chat, 'type', None) == 'private'):
        await cmd_kang(update, context)
        return
    await update.message.reply_text(
        "🐒 <b>MonkeyDhBot</b>\n\n"
        "Baixo vídeos e músicas, copio figurinhas para o seu pacote, "
        "mostro fichas de celular e organizo jogos no grupo.\n\n"
        "📖 Envie /help para ver todos os comandos.",
        parse_mode='HTML'
    )

async def on_startup(app):
    log_ia_config()
    if DIAGNOSTICS is not None:
        app.bot_data["_diagnostics"] = DIAGNOSTICS
        DIAGNOSTICS.start(app.bot)
    tasks = app.bot_data.setdefault("_background_tasks", [])
    for _ in range(N_DL_WORKERS):
        tasks.append(app.create_task(download_worker()))
    tasks.append(app.create_task(system_maintenance()))
    tasks.append(app.create_task(rotina_loop(app)))
    try:
        rp = os.path.join(BASE_DIR, ".restart.json")
        if os.path.exists(rp):
            import json
            with open(rp) as f:
                d = json.load(f)
            os.remove(rp)
            await app.bot.edit_message_text(
                d.get("text", "✅ Reiniciado com sucesso."),
                chat_id=d["chat"], message_id=d["msg"])
    except Exception as e:
        logger.warning("Não foi possível confirmar o reinício: %s", e)
    if YOUTUBE_API_KEY:
        await api_selftest()

async def on_shutdown(app):
    await shutdown_memoria()

    tasks = app.bot_data.pop("_background_tasks", [])
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    service = app.bot_data.get("_diagnostics")
    if service is not None:
        await service.stop()


async def on_error(update, context):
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
    error = context.error
    # O Updater já repete getUpdates automaticamente. Preserve o primeiro
    # traceback por intervalo e registre as repetições de forma compacta.
    traceback = error.__traceback__
    polling = False
    while traceback is not None:
        if traceback.tb_frame.f_code.co_name == "polling_action_cb":
            polling = True
            break
        traceback = traceback.tb_next
    if update is None and polling and isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        application = getattr(context, "application", None)
        data = application.bot_data if application is not None else {}
        service = data.get("_diagnostics")
        interval = service.interval if service is not None else 300
        now = time.monotonic()
        if now < data.get("_next_polling_alert", 0):
            logger.warning("Falha de conexão ao receber mensagens; Telegram será consultado novamente | %s", error)
        else:
            data["_next_polling_alert"] = now + interval
            logger.error("Falha de conexão ao receber mensagens; reconexão automática em andamento | %s", error,
                         exc_info=(type(error), error, error.__traceback__))
        return
    logger.error("Erro não tratado | %s", update_context(update),
                 exc_info=(type(error), error, error.__traceback__))

def main():
    if not BOT_TOKEN:
        print("❌ BOT_TOKEN não encontrado no .env! Preencha com o token do @BotFather.")
        return

    print(f"🍪 cookies: {cookies_status()} [{find_cookies()}]")
    try:
        if _has_impersonate():
            print("🕵️ impersonate: OK (curl-cffi)")
        else:
            print("⚠️ impersonate: INATIVO (curl-cffi ausente/incompatível) — extrações degradadas. Rode: pip install -U -r requirements.txt")
    except Exception as e:
        print(f"⚠️ impersonate: verificação falhou ({e})")
    print("🛡️ Instagram: sempre anônimo (cookies valem só p/ YouTube)")
    print(f"⚙️ workers: {N_DL_WORKERS} downloads simultâneos, {MAX_WORKERS} threads")
    print(f"📱 perfil: Oracle Ampere ARM ({N_DL_WORKERS} downloads, {MAX_WORKERS} threads, tmpfs na RAM)")
    if YOUTUBE_API_KEY:
        print(f"🔑 YouTube API: configurada ({len(YOUTUBE_API_KEY)} chars) — busca reserva ativa")
    else:
        print("🔑 YouTube API: AUSENTE — busca reserva desativada (ponha YOUTUBE_API_KEY no .env ao lado do main.py)")

    builder = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .concurrent_updates(MessageUpdateProcessor())
        .post_init(on_startup)
        .post_stop(on_shutdown)
        .post_shutdown(on_shutdown)
    )

    use_local, local_url, _ = telegram_api_config()
    if use_local:
        builder = (
            builder
            .base_url(f"{local_url}/bot")
            .base_file_url(f"{local_url}/file/bot")
            .local_mode(True)
        )
        print(f"⚠️ Modo LOCAL_API ativado: {local_url}")

    app = builder.build()

    app.add_handler(CallbackQueryHandler(callback_forca, pattern="^(letra_.*|desistir|novo_jogo|dica|lobby|f_solo|f_vs|f_placar|f_pback|f_back|f_tema_.*|f_tback)$"))
    app.add_handler(CallbackQueryHandler(callback_velha, pattern=r"^vh_"))
    app.add_handler(CallbackQueryHandler(callback_damas, pattern=r"^dm_"))
    app.add_handler(CallbackQueryHandler(callback_memoria, pattern=r"^mm_"))
    app.add_handler(CallbackQueryHandler(callback_minas, pattern=r"^mi_"))
    app.add_handler(CommandHandler("jogar", cmd_jogar))
    app.add_handler(CallbackQueryHandler(callback_lobby, pattern=r"^lb_"))
    app.add_handler(MessageHandler(~filters.COMMAND & KANG_CREATION_REPLIES,
                                   kang_creation_reply, block=False))
    app.add_handler(CommandHandler("kang", cmd_kang, block=False))
    app.add_handler(CallbackQueryHandler(callback_kang, pattern=r"^kg_", block=False))
    app.add_handler(CommandHandler("clima", cmd_clima, block=False))
    app.add_handler(CommandHandler("speed", cmd_speed, block=False))
    app.add_handler(CommandHandler("specs", cmd_specs))
    app.add_handler(CommandHandler("backup", cmd_backup, block=False))
    app.add_handler(CommandHandler("logs", cmd_logs, block=False))
    app.add_handler(CommandHandler("restaurar", cmd_restaurar, block=False))
    app.add_handler(CommandHandler("reiniciar", cmd_restart, block=False))
    app.add_handler(CommandHandler("atualizar", cmd_atualizar, block=False))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(help_callback, pattern=r"^help_"))
    app.add_handler(CommandHandler("yt", cmd_yt, block=False))
    app.add_handler(CommandHandler("pergunta", cmd_pergunta, block=False))
    app.add_handler(CallbackQueryHandler(gsm_callback, pattern=r"^gsm_", block=False))
    app.add_handler(CallbackQueryHandler(youtube_button_handler,
                                        pattern=r"^(?:noop$|(?:nav|back|cancel|ask_v|dl_a|dl_v|dl_pl|ytx):)",
                                        block=False))


    app.add_handler(MessageHandler(filters.Regex(r"^!d(\s|$)"), cmd_gsm, block=False))
    app.add_handler(MessageHandler(
        filters.Document.ALL & filters.ChatType.PRIVATE, cookies_doc_handler, block=False))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, auto_dl, block=False))
    # Conta atividade do usuário, não só texto: foto, vídeo, sticker, voz,
    # áudio, documento etc. Comandos, mensagens do próprio bot (filtradas em
    # contar_msg) e avisos de serviço (entrada/saída de membro etc.) continuam
    # fora da contagem.
    app.add_handler(MessageHandler(
        filters.ALL & ~filters.COMMAND & ~filters.StatusUpdate.ALL, contar_msg), group=1)

    app.add_error_handler(on_error)
    app.run_polling(drop_pending_updates=False)

if __name__ == "__main__":
    try:
        logger.info("MonkeyDhBot iniciando")
        main()
    except Exception:
        logger.exception("O processo do bot foi encerrado por uma falha")
        raise SystemExit(1) from None
    finally:
        if DIAGNOSTICS is not None:
            DIAGNOSTICS.close()
