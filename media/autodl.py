"""Baixa vídeo automaticamente quando alguém manda link (sem comando)."""
import re
import time
import uuid
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

DOMINIOS = (
    'tiktok.com', 'vt.tiktok.com', 'vm.tiktok.com',
    'instagram.com', 'x.com', 'twitter.com',
    'facebook.com', 'fb.watch', 'kwai.com',
)
URL_RE = re.compile(r'https?://[^\s]+')
cooldown = {}
fast_inflight = set()


async def auto_dl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text:
        return
    alvo = next((u for u in URL_RE.findall(msg.text)
                 if any(d in u for d in DOMINIOS)), None)
    if alvo:
        alvo = alvo.rstrip(').,;:!?*_"')
    if not alvo or 'youtube.com' in alvo or 'youtu.be' in alvo:
        return
    uid = update.effective_user.id

    from media.downloader import download_queue, active_downloads, cancel_tokens
    from media.fastpath import try_fast_send

    if alvo in fast_inflight or alvo in active_downloads:
        await msg.reply_text("Já estou baixando esse. 🔄")
        return

    # Fast path (cache/URL direta) é barato: tenta antes do antiflood,
    # então repetir o link funciona na hora em vez de cair no cooldown.
    fast_inflight.add(alvo)
    try:
        if await try_fast_send(msg, alvo):
            return
    except Exception:
        pass
    finally:
        fast_inflight.discard(alvo)

    # Antiflood só para o download lento (yt-dlp). Antes era 30s e
    # silencioso — parecia que o bot tinha morrido. Agora avisa.
    agora = time.time()
    if agora - cooldown.get(uid, 0) < 10:
        await msg.reply_text("⏳ Aguarde alguns segundos antes de enviar outro link.")
        return
    cooldown[uid] = agora
    if len(cooldown) > 500:
        cooldown.clear()

    status = await msg.reply_text("⬇️ Baixando vídeo...")
    if alvo in active_downloads:
        await status.edit_text("Já estou baixando esse.")
        return
    active_downloads.add(alvo)
    tup = (update, context, alvo, status, 'video', '720', 'video')
    await download_queue.put(tup)
    ctok = uuid.uuid4().hex[:6]
    # mesmo formato do /yt (youtube.py): {'job':..., 'owner':...}
    # — o handler ytx lê entry['owner']/entry['job'].
    cancel_tokens[ctok] = {'job': tup, 'owner': uid}
    if len(cancel_tokens) > 200:
        cancel_tokens.pop(next(iter(cancel_tokens)), None)
    try:
        await status.edit_text(
            "⬇️ Baixando vídeo...",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Cancelar", callback_data=f"ytx:{ctok}")]]))
    except Exception:
        pass
