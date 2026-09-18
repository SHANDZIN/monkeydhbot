"""Baixa vídeo automaticamente quando alguém manda link (sem comando)."""
import re
import time
import uuid
from urllib.parse import urlparse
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


def _dom_alvo(url):
    """Match por hostname (exato ou subdomínio). Substring pura casa errado:
    'x.com' dá match dentro de 'olx.com'."""
    try:
        host = (urlparse(url).hostname or '').lower()
    except Exception:
        return False
    return any(host == d or host.endswith('.' + d) for d in DOMINIOS)


async def auto_dl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text or not update.effective_user:
        return
    alvo = next((u for u in URL_RE.findall(msg.text) if _dom_alvo(u)), None)
    if alvo:
        alvo = alvo.rstrip(').,;:!?*_"')
    if not alvo:
        return
    host_alvo = (urlparse(alvo).hostname or '').lower()
    if host_alvo == 'youtu.be' or host_alvo == 'youtube.com' or host_alvo.endswith('.youtube.com'):
        return
    uid = update.effective_user.id

    from media.downloader import download_queue, active_downloads, cancel_tokens
    from media.fastpath import try_fast_send

    if alvo in fast_inflight or (alvo, 'video') in active_downloads:
        await msg.reply_text("Já estou baixando esse. 🔄")
        return

    # fast path antes do antiflood: repetir o link resolve na hora
    fast_inflight.add(alvo)
    try:
        if await try_fast_send(msg, alvo):
            return
    except Exception:
        pass
    finally:
        fast_inflight.discard(alvo)

    # antiflood só p/ o download lento (yt-dlp)
    agora = time.time()
    if agora - cooldown.get(uid, 0) < 10:
        await msg.reply_text("⏳ Aguarde alguns segundos antes de enviar outro link.")
        return
    cooldown[uid] = agora
    if len(cooldown) > 500:
        cooldown.clear()

    status = await msg.reply_text("⬇️ Baixando mídia...")
    if (alvo, 'video') in active_downloads:
        await status.edit_text("Já estou baixando esse.")
        return
    active_downloads.add((alvo, 'video'))
    tup = (update, context, alvo, status, 'video', '720', 'video')
    await download_queue.put(tup)
    ctok = uuid.uuid4().hex[:6]
    # mesmo formato do /yt: o handler ytx lê entry['owner']/entry['job']
    cancel_tokens[ctok] = {'job': tup, 'owner': uid}
    if len(cancel_tokens) > 200:
        cancel_tokens.pop(next(iter(cancel_tokens)), None)
    try:
        await status.edit_text(
            "⬇️ Baixando mídia...",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Cancelar", callback_data=f"ytx:{ctok}")]]))
    except Exception:
        pass
