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
    InlineQueryHandler,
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
from games.forca import callback_forca, restaurar_jogos_forca
from media.kang import cmd_kang, callback_kang, kang_creation_reply, KANG_CREATION_REPLIES
from games.velha import callback_velha, restaurar_jogos_velha
from games.damas import callback_damas, restaurar_jogos_damas
from games.memoria import callback_memoria, restaurar_jogos_memoria, shutdown_memoria
from games.minas import callback_minas, restaurar_jogos_minas
from lobby import cmd_jogar, callback_lobby
from media.youtube import cmd_yt, youtube_button_handler, YOUTUBE_API_KEY, api_selftest
from media.downloader import download_worker, user_flood_map, cookies_status, find_cookies, N_DL_WORKERS, MAX_WORKERS, cookies_doc_handler, _has_impersonate
from media.autodl import auto_dl as _auto_dl_impl
from rotina import contar_msg, migrar_chat, rotina_loop, cmd_backup, limpeza_diaria, cmd_restart, cmd_atualizar, cmd_restaurar
from utils import cmd_speed, cmd_specs, owner_id, restore_ativo, versao_bot
from misc.gsmarena import cmd_gsm, gsm_callback, catalog_loop
from misc.help import cmd_help, help_callback
from misc.whisper import whisper_inline, callback_whisper
from misc.afk import cmd_afk, afk_watch
from misc.chatbot import cmd_chatbot, chatbot_watch
from misc.slap import cmd_slap
from misc.transcribe import voice_transcribe
from settings import telegram_api_config
from dispatch import MessageUpdateProcessor
from metricas import cmd_perf, monitor_loop

warnings.filterwarnings("ignore", message="Tasks created via `Application.create_task`")

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip().strip("'\"")

async def system_maintenance():
    try:
        with open(os.path.join(BASE_DIR, ".last_clean"), encoding="utf-8") as f:
            last_clean = f.read().strip()
    except OSError:
        last_clean = ""
    while True:
        await asyncio.sleep(600)
        await asyncio.to_thread(gc.collect)
        now = time.time()
        expired = [uid for uid, data in list(user_flood_map.items())
                   if now - data['last_seen'] > 300]
        for uid in expired: user_flood_map.pop(uid, None)
        dia = time.strftime('%Y-%m-%d', time.gmtime(now - 3 * 3600))
        if dia != last_clean and not restore_ativo():
            try:
                await limpeza_diaria()
            except Exception:
                logger.exception("Falha na limpeza diária")
            else:
                last_clean = dia
                try:
                    with open(os.path.join(BASE_DIR, ".last_clean"), "w", encoding="utf-8") as f:
                        f.write(dia)
                except OSError:
                    pass


async def auto_dl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        await _auto_dl_impl(update, context)
    except Exception as e:
        texto = str(e).lower()
        if any(t in texto for t in (
                "message to edit not found", "message to delete not found",
                "message is not modified", "query is too old", "message_id_invalid")):
            logger.warning("Download automático ignorado: %s", e)
        else:
            logger.exception("Falha no download automático")


async def _documento_ou_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    doc = getattr(msg, "document", None) if msg else None
    caption = getattr(msg, "caption", None) if msg else None
    eh_cookies = (doc is not None
                  and (doc.file_name or "").lower().endswith(".txt")
                  and update.effective_user is not None
                  and owner_id() and update.effective_user.id == owner_id())
    if caption and not eh_cookies:
        await auto_dl(update, context)
        return
    await cookies_doc_handler(update, context)


async def _kang_reply_ou_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    texto = ((getattr(msg, "text", None) or "") + " "
             + (getattr(msg, "caption", None) or "")) if msg else ""
    if "http://" in texto or "https://" in texto:
        await auto_dl(update, context)
        return
    await kang_creation_reply(update, context)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    if (getattr(context, 'args', None) == ['stickers']
            and getattr(update.effective_chat, 'type', None) == 'private'):
        await cmd_kang(update, context)
        return
    versao = versao_bot()
    linha_versao = (f"🐒 <b>MonkeyBOT - v{versao} - Python</b>\n👨‍💻 Dev SHAND" if versao
                    else "👨‍💻 Dev SHAND")
    await update.message.reply_text(
        "🐒 <b>MonkeyDhBot</b>\n\n"
        "Um bot multifuncional para grupos no Telegram.\n\n"
        f"{linha_versao}\n\n"
        "📖 Envie /help para ver todos os comandos.",
        parse_mode='HTML'
    )

async def _supervisionar(nome, fabrica, espera_inicial=5):
    espera = espera_inicial
    while True:
        while restore_ativo():
            await asyncio.sleep(0.5)
        inicio = time.monotonic()
        try:
            await fabrica()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Tarefa de fundo %s caiu; reiniciando em %ss", nome, espera)
        else:
            logger.error("Tarefa de fundo %s terminou inesperadamente; reiniciando em %ss", nome, espera)
        if time.monotonic() - inicio >= 300:
            espera = espera_inicial
        await asyncio.sleep(espera)
        espera = min(60, espera * 2)


async def on_startup(app):
    if DIAGNOSTICS is not None:
        app.bot_data["_diagnostics"] = DIAGNOSTICS
        DIAGNOSTICS.start(app.bot)
    tasks = app.bot_data.setdefault("_background_tasks", [])
    for i in range(N_DL_WORKERS):
        tasks.append(app.create_task(_supervisionar(f"download-{i}", download_worker)))
    tasks.append(app.create_task(_supervisionar("manutencao", system_maintenance)))
    tasks.append(app.create_task(monitor_loop()))
    tasks.append(app.create_task(_supervisionar("rotina", lambda: rotina_loop(app))))
    tasks.append(app.create_task(_supervisionar("catalogo", catalog_loop)))
    for restaurar in (restaurar_jogos_forca, restaurar_jogos_velha, restaurar_jogos_damas,
                      restaurar_jogos_minas, restaurar_jogos_memoria):
        try:
            await asyncio.to_thread(restaurar)
        except Exception as e:
            logger.warning("Não foi possível restaurar jogos: %s", e)
    rp = os.path.join(BASE_DIR, ".restart.json")
    if os.path.exists(rp):
        try:
            import json
            with open(rp) as f:
                d = json.load(f)
            await app.bot.edit_message_text(
                d.get("text", "✅ Reiniciado com sucesso."),
                chat_id=d["chat"], message_id=d["msg"], parse_mode='HTML')
        except Exception as e:
            logger.warning("Não foi possível confirmar o reinício: %s", e)
        finally:
            try:
                os.remove(rp)
            except OSError:
                pass
    if YOUTUBE_API_KEY:
        tasks.append(app.create_task(api_selftest()))

async def on_shutdown(app):
    try:
        await shutdown_memoria()
    except Exception:
        logger.exception("Falha ao encerrar a memória no shutdown")
    finally:
        tasks = app.bot_data.pop("_background_tasks", [])
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        service = app.bot_data.get("_diagnostics")
        if service is not None:
            try:
                await service.stop()
            except Exception:
                logger.exception("Falha ao parar os diagnósticos no shutdown")


async def on_error(update, context):
    if getattr(context, "error", None) is None:
        logger.warning("Handler de erro chamado sem erro | %s", update_context(update))
        return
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
        logger.error("❌ BOT_TOKEN não encontrado no .env! Preencha com o token do @BotFather.")
        return

    for segredo in (os.path.join(BASE_DIR, ".env"), find_cookies()):
        try:
            if os.path.exists(segredo) and os.stat(segredo).st_mode & 0o077:
                logger.warning("⚠️ %s legível por outros usuários da VM — rode: chmod 600 %s",
                               os.path.basename(segredo), segredo)
        except OSError:
            pass
    logger.info(f"🍪 cookies: {cookies_status()} [{find_cookies()}]")
    try:
        if _has_impersonate():
            logger.info("🕵️ impersonate: OK (curl-cffi)")
        else:
            logger.warning("⚠️ impersonate: INATIVO (curl-cffi ausente/incompatível) — extrações degradadas. Rode: pip install -U -r requirements.txt")
    except Exception as e:
        logger.warning(f"⚠️ impersonate: verificação falhou ({e})")
    logger.info("🛡️ Instagram: sempre anônimo (cookies valem só p/ YouTube)")
    logger.info(f"⚙️ workers: {N_DL_WORKERS} downloads simultâneos, {MAX_WORKERS} threads")
    logger.info(f"📱 perfil: Oracle Ampere ARM ({N_DL_WORKERS} downloads, {MAX_WORKERS} threads, tmpfs na RAM)")
    if YOUTUBE_API_KEY:
        logger.info(f"🔑 YouTube API: configurada ({len(YOUTUBE_API_KEY)} chars) — busca reserva ativa")
    else:
        logger.warning("🔑 YouTube API: AUSENTE — busca reserva desativada (ponha YOUTUBE_API_KEY no .env ao lado do main.py)")

    builder = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .media_write_timeout(120)
        .pool_timeout(10)
        .concurrent_updates(MessageUpdateProcessor())
        .post_init(on_startup)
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
        logger.warning(f"⚠️ Modo LOCAL_API ativado: {local_url}")

    app = builder.build()

    app.add_handler(CallbackQueryHandler(callback_forca, pattern="^(letra_.*|desistir|novo_jogo|dica|lobby|f_solo|f_vs|f_placar|f_pback|f_back|f_tema_.*|f_tback)$"))
    app.add_handler(CallbackQueryHandler(callback_velha, pattern=r"^vh_"))
    app.add_handler(CallbackQueryHandler(callback_damas, pattern=r"^dm_"))
    app.add_handler(CallbackQueryHandler(callback_memoria, pattern=r"^mm_"))
    app.add_handler(CallbackQueryHandler(callback_minas, pattern=r"^mi_"))
    app.add_handler(CommandHandler("jogar", cmd_jogar))
    app.add_handler(CallbackQueryHandler(callback_lobby, pattern=r"^lb_"))
    app.add_handler(MessageHandler(~filters.COMMAND & KANG_CREATION_REPLIES,
                                   _kang_reply_ou_link, block=False))
    app.add_handler(CommandHandler("kang", cmd_kang, block=False))
    app.add_handler(CallbackQueryHandler(callback_kang, pattern=r"^kg_", block=False))
    app.add_handler(CommandHandler("afk", cmd_afk, block=False))
    app.add_handler(CommandHandler("chatbot", cmd_chatbot, block=False))
    app.add_handler(CommandHandler("slap", cmd_slap, block=False))
    app.add_handler(CommandHandler("speed", cmd_speed, block=False))
    app.add_handler(CommandHandler("specs", cmd_specs))
    app.add_handler(CommandHandler("backup", cmd_backup, block=False))
    app.add_handler(CommandHandler("logs", cmd_logs, block=False))
    app.add_handler(CommandHandler("perf", cmd_perf, block=False))
    app.add_handler(CommandHandler("restaurar", cmd_restaurar, block=False))
    app.add_handler(CommandHandler("reiniciar", cmd_restart, block=False))
    app.add_handler(CommandHandler("atualizar", cmd_atualizar, block=False))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(help_callback, pattern=r"^help_"))
    app.add_handler(InlineQueryHandler(whisper_inline, block=False))
    app.add_handler(CallbackQueryHandler(callback_whisper, pattern=r"^wh_"))
    app.add_handler(CommandHandler("yt", cmd_yt, block=False))
    app.add_handler(CallbackQueryHandler(gsm_callback, pattern=r"^gsm_", block=False))
    app.add_handler(CallbackQueryHandler(youtube_button_handler,
                                        pattern=r"^(?:noop$|(?:nav|back|cancel|ask_v|dl_a|dl_v|dl_pl|ytx|askdl_a|askdl_v|askdl_pl|askdl_no):)",
                                        block=False))


    app.add_handler(MessageHandler(filters.Regex(r"^!d(\s|$)"), cmd_gsm, block=False))
    app.add_handler(MessageHandler(
        filters.Document.ALL & filters.ChatType.PRIVATE, _documento_ou_link, block=False))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, auto_dl, block=False))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, migrar_chat))
    app.add_handler(MessageHandler(
        filters.ALL & ~filters.COMMAND & ~filters.StatusUpdate.ALL, contar_msg), group=1)
    app.add_handler(MessageHandler(
        filters.ChatType.GROUPS & filters.ALL & ~filters.StatusUpdate.ALL
        & ~filters.Regex(r"^/afk(@\w+)?(\s|$)"),
        afk_watch, block=False), group=2)
    app.add_handler(MessageHandler(
        filters.VOICE, voice_transcribe, block=False), group=3)
    app.add_handler(MessageHandler(
        filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND & ~filters.StatusUpdate.ALL,
        chatbot_watch, block=False), group=4)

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
