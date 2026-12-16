"""Baixa vídeo automaticamente quando alguém manda link (sem comando)."""
import logging
import re
import time
import uuid
from asyncio import QueueFull
from urllib.parse import urlparse, parse_qs
from media.social import post_kind, resolve_post_url
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)
URL_RE = re.compile(r'https?://[^\s]+')
cooldown = {}
fast_inflight = set()
_recent_sent = {}
_ASK_TTL = 1800
_ASK_DEDUPE = 120
_RECENT_TTL = 120


def _youtube_prompt_target(url):
    try:
        p = urlparse(url)
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    if host not in ("youtube.com", "youtu.be", "music.youtube.com",
                    "youtube-nocookie.com") \
            and not host.endswith((".youtube.com", ".youtube-nocookie.com")):
        return None
    path = p.path.rstrip("/")
    params = parse_qs(p.query)
    if host == "youtu.be":
        return "video" if re.fullmatch(r"/[\w-]{11}", path) else None
    if re.fullmatch(r"/(?:live|embed)/[\w-]{11}", path):
        return "video"
    lista = (params.get("list") or [""])[0]
    lista_valida = bool(re.fullmatch(r"[\w-]+", lista))
    if path == "/playlist":
        return "playlist" if lista_valida else None
    if path == "/watch":
        video = (params.get("v") or [""])[0]
        if re.fullmatch(r"[\w-]{11}", video):
            return "video"
        return "playlist" if lista_valida else None
    return None


def _chat_id(update, msg):
    chat = getattr(update, 'effective_chat', None)
    if chat is not None and getattr(chat, 'id', None) is not None:
        return chat.id
    if getattr(msg, 'chat_id', None) is not None:
        return msg.chat_id
    chat = getattr(msg, 'chat', None)
    return getattr(chat, 'id', None)


def _cooldown_bloqueado(uid, agora):
    return agora - cooldown.get(uid, 0) < 10


def _tocar_cooldown(uid, agora):
    for old_uid in [u for u, ts in cooldown.items() if agora - ts >= 10]:
        cooldown.pop(old_uid, None)
    cooldown[uid] = agora


def _ask_text(kind):
    return "📃 Baixar essa playlist do YouTube?" if kind == 'playlist' \
        else "🎵 Baixar esse vídeo do YouTube?"


def _ask_keyboard(kind, sid):
    if kind == 'playlist':
        kb = [[InlineKeyboardButton("📥 Baixar playlist (áudios)", callback_data=f"askdl_pl:{sid}")],
              [InlineKeyboardButton("❌ Não", callback_data=f"askdl_no:{sid}")]]
    else:
        kb = [[InlineKeyboardButton("🎵 Áudio", callback_data=f"askdl_a:{sid}"),
               InlineKeyboardButton("🎬 Vídeo", callback_data=f"askdl_v:{sid}")],
              [InlineKeyboardButton("❌ Não", callback_data=f"askdl_no:{sid}")]]
    return InlineKeyboardMarkup(kb)


async def _painel_existe(context, key, val):
    bot = getattr(context, 'bot', None)
    message_id = val.get('message_id')
    chat_id = val.get('chat_id')
    if bot is None or not message_id or chat_id is None:
        return None
    sid = key[4:]
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id,
            text=_ask_text(val.get('kind')),
            reply_markup=_ask_keyboard(val.get('kind'), sid))
    except Exception as e:
        low = str(e).lower()
        if 'not modified' in low:
            return True
        if 'not found' in low or 'message_id_invalid' in low:
            return False
        return None
    return True


async def _ask_youtube_download(update, context, url, *, checar_cooldown=True):
    msg = update.message
    uid = update.effective_user.id
    user_data = getattr(context, 'user_data', None)
    if user_data is None:
        return False
    kind = _youtube_prompt_target(url)
    if kind is None:
        return False
    agora = time.time()
    chat_id = _chat_id(update, msg)
    recriando = False
    for key in [k for k in list(user_data) if k.startswith('ask_')]:
        val = user_data.get(key)
        if val is None:
            continue
        if not isinstance(val, dict) or (
                agora - val.get('ts', agora) > _ASK_TTL and not val.get('_submitted')):
            user_data.pop(key, None)
        elif val.get('url') == url and val.get('chat_id') == chat_id:
            if val.get('_submitted'):
                return False
            if agora - val.get('ts', agora) < _ASK_DEDUPE:
                return False
            existe = await _painel_existe(context, key, val)
            if user_data.get(key) is not val:
                continue
            if existe:
                return False
            user_data.pop(key, None)
            recriando = True
    if checar_cooldown and not recriando and _cooldown_bloqueado(uid, agora):
        await msg.reply_text("⏳ Aguarde alguns segundos antes de enviar outro link.")
        return False
    if checar_cooldown:
        _tocar_cooldown(uid, agora)
    ask_keys = [k for k in user_data if k.startswith('ask_')
                and not (isinstance(user_data.get(k), dict)
                         and user_data[k].get('_submitted'))]
    total = len([k for k in user_data if k.startswith('ask_')])
    while total >= 20 and ask_keys:
        user_data.pop(ask_keys.pop(0), None)
        total -= 1
    sid = uuid.uuid4().hex[:8]
    while f'ask_{sid}' in user_data:
        sid = uuid.uuid4().hex[:8]
    user_data[f'ask_{sid}'] = {'url': url, 'owner': uid, 'kind': kind,
                               'chat_id': chat_id, 'ts': agora}
    try:
        sent = await msg.reply_text(_ask_text(kind), reply_markup=_ask_keyboard(kind, sid))
    except Exception:
        user_data.pop(f'ask_{sid}', None)
        raise
    entrada = user_data.get(f'ask_{sid}')
    if entrada is not None:
        entrada['message_id'] = getattr(sent, 'message_id', None)
    return True


def _dom_alvo(url):
    return bool(post_kind(url))


def _recent(chat_id, url):
    agora = time.time()
    for key in [k for k, ts in _recent_sent.items() if agora - ts >= _RECENT_TTL]:
        _recent_sent.pop(key, None)
    return (chat_id, url) in _recent_sent


def _mark_recent(chat_id, *urls):
    agora = time.time()
    for url in urls:
        if url:
            _recent_sent[(chat_id, url)] = agora
    while len(_recent_sent) > 200:
        _recent_sent.pop(next(iter(_recent_sent)), None)


async def _baixar_social(update, context, alvo, *, checar_cooldown=True):
    msg = update.message
    uid = update.effective_user.id
    chat_id = _chat_id(update, msg)

    from media.downloader import download_queue, active_downloads, cancel_tokens, reservar_job, liberar_job, carimbar_job, registrar_profundidade_fila
    from media.fastpath import try_fast_send

    agora = time.time()
    if checar_cooldown and _cooldown_bloqueado(uid, agora):
        return False
    if alvo in fast_inflight or (alvo, 'video') in active_downloads:
        if checar_cooldown:
            _tocar_cooldown(uid, agora)
        await msg.reply_text("Já estou baixando esse. 🔄")
        return False
    if _recent(chat_id, alvo):
        if checar_cooldown:
            _tocar_cooldown(uid, agora)
        await msg.reply_text("Já enviei esse agora há pouco. 🔄")
        return False
    if checar_cooldown:
        _tocar_cooldown(uid, agora)

    fast_inflight.add(alvo)
    original = alvo
    try:
        resolved = await resolve_post_url(alvo)
        if resolved and resolved != alvo:
            if _recent(chat_id, resolved):
                await msg.reply_text("Já enviei esse agora há pouco. 🔄")
                return False
            if resolved in fast_inflight or (resolved, 'video') in active_downloads:
                await msg.reply_text("Já estou baixando esse. 🔄")
                return False
            alvo = resolved
            fast_inflight.add(alvo)
        try:
            if await try_fast_send(msg, alvo):
                _mark_recent(chat_id, original, alvo)
                return True
        except Exception as e:
            logger.warning("Envio rápido falhou, caindo p/ fila: %s", e)

        status = await msg.reply_text("⬇️ Baixando mídia...")
        if (alvo, 'video') in active_downloads:
            await status.edit_text("Já estou baixando esse.")
            return False
        if not reservar_job(uid):
            await status.edit_text("⏳ Você já tem 5 downloads na fila. Aguarde alguns terminarem.")
            return False
        tup = carimbar_job((update, context, alvo, status, 'video', '720', 'Mídia', uid))
        ctok = uuid.uuid4().hex[:6]
        while ctok in cancel_tokens:
            ctok = uuid.uuid4().hex[:6]
        active_downloads.add((alvo, 'video'))
        cancel_tokens[ctok] = {'job': tup, 'owner': uid}
        try:
            download_queue.put_nowait(tup)
            registrar_profundidade_fila()
        except QueueFull:
            active_downloads.discard((alvo, 'video'))
            liberar_job(uid)
            cancel_tokens.pop(ctok, None)
            await status.edit_text("⏳ A fila de downloads está cheia. Tente novamente em alguns instantes.")
            return False
        except Exception:
            active_downloads.discard((alvo, 'video'))
            liberar_job(uid)
            cancel_tokens.pop(ctok, None)
            raise
        try:
            await status.edit_text(
                "⬇️ Baixando mídia...",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("❌ Cancelar", callback_data=f"ytx:{ctok}")]]))
        except Exception:
            pass
        return True
    finally:
        fast_inflight.discard(alvo)
        fast_inflight.discard(original)


def _limpar_url(url):
    while url:
        ultimo = url[-1]
        if ultimo in '.,;:!?*_"<>|}':
            url = url[:-1]
        elif ultimo == ')' and url.count(')') > url.count('('):
            url = url[:-1]
        elif ultimo == ']' and url.count(']') > url.count('['):
            url = url[:-1]
        else:
            break
    return url


async def auto_dl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not update.effective_user:
        return
    texto = getattr(msg, 'text', None) or getattr(msg, 'caption', None)
    if not texto:
        return
    urls = list(dict.fromkeys(_limpar_url(u) for u in URL_RE.findall(texto)))
    alvo = next((u for u in urls if _dom_alvo(u)), None)
    yt_url = next((u for u in urls if _youtube_prompt_target(u)), None)
    if alvo and yt_url:
        uid = update.effective_user.id
        agora = time.time()
        if _cooldown_bloqueado(uid, agora):
            await msg.reply_text("⏳ Aguarde alguns segundos antes de enviar outro link.")
            return
        _tocar_cooldown(uid, agora)
        try:
            await _ask_youtube_download(update, context, yt_url, checar_cooldown=False)
        except Exception:
            logger.exception("Prompt do YouTube falhou; seguindo p/ link social")
        try:
            await _baixar_social(update, context, alvo, checar_cooldown=False)
        except Exception:
            logger.exception("Download social falhou; prompt do YouTube já tratado")
    elif yt_url:
        await _ask_youtube_download(update, context, yt_url)
    elif alvo:
        await _baixar_social(update, context, alvo)
