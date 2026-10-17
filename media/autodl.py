"""Baixa vídeo automaticamente quando alguém manda link (sem comando)."""
import re
import time
import uuid
from asyncio import QueueFull
from media.social import post_kind, resolve_post_url
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

URL_RE = re.compile(r'https?://[^\s]+')
cooldown = {}
fast_inflight = set()


def _dom_alvo(url):
    return bool(post_kind(url))


async def auto_dl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text or not update.effective_user:
        return
    urls = (u.rstrip(').,;:!?*_"<>') for u in URL_RE.findall(msg.text))
    alvo = next((u for u in urls if _dom_alvo(u)), None)
    if not alvo:
        return
    uid = update.effective_user.id

    from media.downloader import download_queue, active_downloads, cancel_tokens
    from media.fastpath import try_fast_send

    if alvo in fast_inflight or (alvo, 'video') in active_downloads:
        await msg.reply_text("Já estou baixando esse. 🔄")
        return


    agora = time.time()
    if agora - cooldown.get(uid, 0) < 10:
        await msg.reply_text("⏳ Aguarde alguns segundos antes de enviar outro link.")
        return
    for old_uid in [u for u, ts in cooldown.items() if agora - ts >= 10]:
        cooldown.pop(old_uid, None)
    cooldown[uid] = agora

    fast_inflight.add(alvo)
    original = alvo
    try:
        resolved = await resolve_post_url(alvo)
        if not resolved:
            return
        if resolved != alvo:
            if resolved in fast_inflight or (resolved, 'video') in active_downloads:
                return
            alvo = resolved
            fast_inflight.add(alvo)
        try:
            if await try_fast_send(msg, alvo):
                return
        except Exception:
            pass

        status = await msg.reply_text("⬇️ Baixando mídia...")
        if (alvo, 'video') in active_downloads:
            await status.edit_text("Já estou baixando esse.")
            return
        tup = (update, context, alvo, status, 'video', '720', 'video')
        ctok = uuid.uuid4().hex[:6]
        active_downloads.add((alvo, 'video'))
        cancel_tokens[ctok] = {'job': tup, 'owner': uid}
        try:
            download_queue.put_nowait(tup)
        except QueueFull:
            active_downloads.discard((alvo, 'video'))
            cancel_tokens.pop(ctok, None)
            await status.edit_text("⏳ A fila de downloads está cheia. Tente novamente em alguns instantes.")
            return
        except Exception:
            active_downloads.discard((alvo, 'video'))
            cancel_tokens.pop(ctok, None)
            raise
        if len(cancel_tokens) > 200:
            cancel_tokens.pop(next(iter(cancel_tokens)), None)
        try:
            await status.edit_text(
                "⬇️ Baixando mídia...",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("❌ Cancelar", callback_data=f"ytx:{ctok}")]]))
        except Exception:
            pass
    finally:
        fast_inflight.discard(alvo)
        fast_inflight.discard(original)
