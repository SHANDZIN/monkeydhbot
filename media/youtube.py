import os
import logging
import re
import uuid
import time
import asyncio
from types import SimpleNamespace as _NS
import httpx
import yt_dlp
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InlineQueryResultsButton,
    InputTextMessageContent,
)
from telegram.ext import ContextTypes
from dotenv import load_dotenv
from media.downloader import (
    base_ydl_opts, md_esc, edit_status, user_flood_map,
    download_queue, active_downloads, cancel_tokens,
    FLOOD_THRESHOLD, MAX_BURST, pool_busca, txt,
    send_with_retry, is_youtube_url,
)
from media.fastpath import get_cached_kind

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env"), override=True)
YOUTUBE_API_KEY = (os.getenv("YOUTUBE_API_KEY") or "").strip().strip("'\"")
logger = logging.getLogger(__name__)

_SEARCH_TTL = 1800


def _sweep_searches(user_data):
    agora = time.time()
    for k in [k for k, v in user_data.items()
              if k.startswith('search_') and agora - v.get('ts', agora) > _SEARCH_TTL]:
        user_data.pop(k, None)


def _thumbnail_url(item):
    for thumb in reversed(item.get('thumbnails') or []):
        if isinstance(thumb, dict) and thumb.get('url'):
            return thumb['url']
    if item.get('thumbnail'):
        return item['thumbnail']
    vid = item.get('id') or ''
    if re.fullmatch(r'[A-Za-z0-9_-]{11}', vid):
        return f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg'
    return None


async def yt_search_ydl(target):
    loop = asyncio.get_running_loop()

    def _search(opts):
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(target, download=False)

    opts = base_ydl_opts({'extract_flat': True})
    if not (target.startswith('ytsearch') or is_youtube_url(target)):
        opts.pop('cookiefile', None)
    try:
        return await loop.run_in_executor(pool_busca, _search, opts)
    except Exception as e_cookies:
        print(f"Busca com cookies falhou ({str(e_cookies)[:120]}), tentando sem cookies...")
        opts_nocookies = base_ydl_opts({'extract_flat': True})
        opts_nocookies.pop('cookiefile', None)
        return await loop.run_in_executor(pool_busca, _search, opts_nocookies)


async def yt_search_api(query, max_results=20):
    params = {
        'part': 'snippet', 'type': 'video',
        'maxResults': max_results, 'q': query, 'key': YOUTUBE_API_KEY,
    }
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get('https://www.googleapis.com/youtube/v3/search', params=params)
        r.raise_for_status()
        data = r.json()
    if 'error' in data:
        raise RuntimeError(str(data['error'])[:200])
    out = []
    for it in data.get('items', []):
        vid = (it.get('id') or {}).get('videoId')
        sn = it.get('snippet') or {}
        if not vid:
            continue
        thumbs = sn.get('thumbnails') or {}
        turl = ((thumbs.get('high') or thumbs.get('medium') or thumbs.get('default')) or {}).get('url', '')
        out.append({
            'id': vid,
            'title': sn.get('title', 'Sem título'),
            'uploader': sn.get('channelTitle', 'Desconhecido'),
            'thumbnails': [{'url': turl}] if turl else [],
        })
    return out


async def api_selftest():
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(
                'https://www.googleapis.com/youtube/v3/videos',
                params={'part': 'snippet', 'id': 'dQw4w9WgXcQ', 'key': YOUTUBE_API_KEY})
            data = r.json()
        if data.get('items'):
            print("🔑 API selftest: OK")
        else:
            print(f"🔑 API selftest: resposta estranha: {str(data)[:120]}")
    except Exception as e:
        print(f"🔑 API selftest FALHOU: {str(e)[:200]}")


async def yt_buscar(query, limite=20):
    """Busca do /yt reutilizável no modo inline. Retorna (results, used_query)."""
    query = (query or "").strip()
    if query.startswith("http"):
        info = await yt_search_ydl(query)
        results = (info or {}).get('entries') or [info]
        used_query = query
    else:
        variants = [query]
        _w = query.split()
        while len(_w) > 1:
            _w = _w[:-1]
            variants.append(" ".join(_w))
        results = []
        used_query = query
        last_search_err = None
        for q in variants:
            try:
                if YOUTUBE_API_KEY:
                    try:
                        cand = await yt_search_api(q)
                    except Exception as e_api:
                        print(f"Data API falhou ({str(e_api)[:150]}), caindo p/ yt-dlp...")
                        info = await yt_search_ydl(f"ytsearch20:{q}")
                        cand = (info or {}).get('entries') or []
                else:
                    info = await yt_search_ydl(f"ytsearch20:{q}")
                    cand = (info or {}).get('entries') or []
                cand = [r for r in cand if isinstance(r, dict) and r.get('id')]
                if cand:
                    results = cand
                    used_query = q
                    break
                print(f"Busca '{q}' sem resultados, encurtando...")
            except Exception as e_q:
                last_search_err = e_q
                print(f"Busca '{q}' falhou: {str(e_q)[:120]}")
                continue
        if not results and last_search_err is not None:
            raise last_search_err
    results = [r for r in results if isinstance(r, dict) and r.get('id')]
    for r in results:
        if isinstance(r, dict):
            if r.get('title'):
                r['title'] = txt(r['title'])
            if r.get('uploader'):
                r['uploader'] = txt(r['uploader'])
    return results[:limite], used_query


def _watch_url(item):
    vid = item.get('id') or ""
    page = item.get('webpage_url') or ""
    if page.startswith("http"):
        return page
    if vid.startswith("http"):
        return vid
    if len(vid) == 11 and re.match(r'^[A-Za-z0-9_-]+$', vid):
        return f"https://www.youtube.com/watch?v={vid}"
    return None


async def yt_inline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Modo inline do /yt: @bot música → links com botão de baixar no privado."""
    iq = update.inline_query
    if not iq:
        return
    q = (iq.query or "").strip()
    if len(q) < 2:
        try:
            await iq.answer([], button=InlineQueryResultsButton(
                text="Digite o nome da música…", start_parameter="yt"), cache_time=0)
        except Exception:
            pass
        return
    try:
        results, _used = await yt_buscar(q, limite=15)
    except Exception:
        logger.exception("Falha na busca inline | query=%s", q[:60])
        try:
            await iq.answer([], button=InlineQueryResultsButton(
                text="Erro na busca — abrir bot", start_parameter="yt"), cache_time=10)
        except Exception:
            pass
        return
    if not results:
        try:
            await iq.answer([], button=InlineQueryResultsButton(
                text="Nada encontrado — abrir bot", start_parameter="yt"), cache_time=10)
        except Exception:
            pass
        return
    articles = []
    for item in results:
        url = _watch_url(item)
        if not url:
            continue
        title = str(item.get('title') or 'Sem título')[:200]
        uploader = str(item.get('uploader') or 'Desconhecido')[:100]
        thumb = _thumbnail_url(item)
        vid = item.get('id') if isinstance(item.get('id'), str) else None
        aid = vid if vid and len(vid) <= 64 else uuid.uuid4().hex
        try:
            fid = get_cached_kind(url, 'audio', None)
        except Exception:
            fid = None
        if fid:
            try:
                articles.append(InlineQueryResultCachedAudio(
                    id=aid, audio_file_id=fid,
                    caption=f"🎵 {title}\n👤 {uploader}",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("▶️ Ver no YouTube", url=url)]]),
                ))
                continue
            except Exception:
                pass
        text = f"🎵 {title}\n👤 {uploader}\n{url}\n\n⬇️ Baixe com /yt no privado do bot."
        try:
            articles.append(InlineQueryResultArticle(
                id=aid, title=title, description=uploader,
                thumbnail_url=thumb,
                input_message_content=InputTextMessageContent(text),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("▶️ Ver no YouTube", url=url)]]),
            ))
        except Exception:
            continue
    try:
        await iq.answer(articles, button=InlineQueryResultsButton(
            text="⬇️ Baixar — abrir privado", start_parameter="yt"), cache_time=60)
    except Exception:
        logger.exception("Falha ao responder inline")


async def yt_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Escolheu um resultado no inline → o áudio cai no privado.

    O Telegram não informa ao bot o chat onde o inline foi usado e não
    deixa o bot postar arquivo num chat onde ele não está. O possível é:
    música em cache vai na hora; música nova entra na fila e o worker
    entrega no privado de quem escolheu (precisa ter dado /start).
    """
    chosen = update.chosen_inline_result
    if not chosen or not chosen.from_user:
        return
    vid = (chosen.result_id or "").strip()
    if len(vid) != 11 or not re.fullmatch(r'[A-Za-z0-9_-]{11}', vid):
        return
    url = f"https://www.youtube.com/watch?v={vid}"
    uid = chosen.from_user.id
    if (url, 'audio') in active_downloads:
        try:
            await context.bot.send_message(chat_id=uid, text="Já estou baixando esse. 🔄")
        except Exception:
            logger.warning("Escolha inline duplicada sem privado acessível | user=%s", uid)
        return
    try:
        fid = get_cached_kind(url, 'audio', None)
    except Exception:
        fid = None
    if fid:
        try:
            await send_with_retry(
                lambda: context.bot.send_audio(chat_id=uid, audio=fid,
                                               caption=f"🎵 Escolha do inline\n{url}"),
                uid, "áudio da escolha inline")
        except Exception:
            logger.warning("Sem privado para entregar escolha inline | user=%s", uid)
        return
    try:
        status = await send_with_retry(
            lambda: context.bot.send_message(
                chat_id=uid, text="⬇️ Baixando sua escolha do inline..."),
            uid, "status da escolha inline")
    except Exception:
        logger.warning("Sem privado para entregar escolha inline | user=%s", uid)
        return
    active_downloads.add((url, 'audio'))
    tup = (_NS(effective_chat=_NS(id=uid)), context, url, status,
           'audio', '720', f'youtube {vid}')
    try:
        download_queue.put_nowait(tup)
    except BaseException:
        active_downloads.discard((url, 'audio'))
        raise


async def cmd_yt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user:
        return
    user_id = update.effective_user.id
    now = time.time()

    u_data = user_flood_map.get(user_id, {'count': 0, 'last_seen': 0})
    if now - u_data['last_seen'] < FLOOD_THRESHOLD: u_data['count'] += 1
    else: u_data['count'] = 1
    u_data['last_seen'] = now
    user_flood_map[user_id] = u_data
    if u_data['count'] > MAX_BURST:
        try:
            await update.message.reply_text("⏳ Aguarde alguns segundos entre um comando /yt e outro.")
        except Exception:
            pass
        return

    if not context.args:
        await update.message.reply_text("💡 Use: `/yt nome da musica` ou `link`")
        return

    query = " ".join(context.args)
    status = await update.message.reply_text("🔍 Buscando...")

    try:
        results, used_query = await yt_buscar(query)

        if not results:
            await status.edit_text(
                "❌ Nada encontrado. O YouTube pode estar bloqueando buscas sem login.\n"
                "👉 Se for link direto, tente `/yt <link>`.\n"
                "🍪 Se persistir, adicione um `cookies.txt` válido na pasta do bot."
            )
            return

        sid = str(uuid.uuid4())[:8]
        _sweep_searches(context.user_data)
        is_playlist = query.startswith("http") and len(results) > 1
        playlist_n = min(len(results), 20) if is_playlist else 0
        context.user_data[f'search_{sid}'] = {'results': results, 'owner': user_id,
                                              'ts': time.time(), 'playlist': is_playlist}

        await status.delete()
        item = results[0]
        thumb_url = _thumbnail_url(item)
        caption = f"🎵 **{md_esc((item.get('title') or 'Sem título')[:200])}**\n👤 {md_esc(item.get('uploader', 'Desconhecido'))}"
        if not query.startswith("http") and used_query != query:
            caption += f"\n🔎 Nada para \"{md_esc(query[:60])}\", mostrando \"{md_esc(used_query)}\""
        if is_playlist:
            caption += f"\n📃 Playlist detectada ({len(results)} faixas — botão baixa até {playlist_n} áudios separados)."
        kb = get_slide_keyboard(0, len(results), sid, playlist=is_playlist, playlist_n=playlist_n)
        if thumb_url:
            try:
                await update.message.reply_photo(
                    photo=thumb_url, caption=caption, reply_markup=kb, parse_mode='Markdown')
                return
            except Exception:
                pass
        await update.message.reply_text(caption, reply_markup=kb, parse_mode='Markdown')
    except Exception as e:
        err = str(e)[:600]
        logger.exception("Falha na busca de mídia | user=%s", user_id)
        low = err.lower()

        async def _responder_erro(texto, com_markdown=False):
            try:
                if com_markdown:
                    await status.edit_text(texto, parse_mode='Markdown')
                else:
                    await status.edit_text(texto)
            except Exception as e_edit:
                print(f"edit do erro falhou ({e_edit}), mandando msg nova")
                try:
                    await update.message.reply_text(texto, parse_mode='Markdown' if com_markdown else None)
                except Exception:
                    pass

        if "sign in" in low or re.search(r"\bbot\b", low) or "cookies" in low or "login" in low:
            await _responder_erro(
                "❌ YouTube bloqueou a busca (anti-bot).\n\n"
                "🍪 **Solução:** coloque um `cookies.txt` na pasta do bot:\n"
                "1. No PC, instale a extensão 'Get cookies.txt LOCALLY'\n"
                "2. Logue no youtube.com, exporte, salve como `cookies.txt` ao lado do `main.py`\n"
                "3. Reinicie o bot e tente de novo com link direto.",
                com_markdown=True,
            )
        elif "wrong type" in low:
            await _responder_erro("❌ Não encontrado.")
        else:
            await _responder_erro(f"❌ Erro na busca: `{md_esc(err[:300])}`", com_markdown=True)


def get_slide_keyboard(index, total, sid, state="main", playlist=False, playlist_n=0):
    kb = []
    if state == "main":
        nav = []
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"nav:{index-1}:{sid}") if index > 0 else InlineKeyboardButton("⏹️", callback_data="noop"))
        nav.append(InlineKeyboardButton(f"{index+1}/{total}", callback_data="noop"))
        nav.append(InlineKeyboardButton("➡️", callback_data=f"nav:{index+1}:{sid}") if index < total-1 else InlineKeyboardButton("⏹️", callback_data="noop"))
        kb.append(nav)
        kb.append([InlineKeyboardButton("🎵 Áudio", callback_data=f"dl_a:{index}:{sid}"),
                   InlineKeyboardButton("🎬 Vídeo", callback_data=f"ask_v:{index}:{sid}")])
        if playlist and total > 1 and playlist_n > 1:
            kb.append([InlineKeyboardButton(f"📥 Playlist completa ({playlist_n} áudios)",
                                            callback_data=f"dl_pl:0:{sid}")])
    elif state == "video_res":
        kb.append([InlineKeyboardButton("1080p", callback_data=f"dl_v:{index}:{sid}:1080"),
                   InlineKeyboardButton("720p", callback_data=f"dl_v:{index}:{sid}:720")])
        kb.append([InlineKeyboardButton("🔙 Voltar", callback_data=f"back:{index}:{sid}")])

    kb.append([InlineKeyboardButton("❌ Fechar", callback_data=f"cancel:0:{sid}")])
    return InlineKeyboardMarkup(kb)


async def _remove_download_panel(message):
    try:
        await send_with_retry(message.delete, message.chat_id, "remover painel do YouTube")
    except Exception:
        # Falhar na limpeza não pode repetir um envio que já deu certo.
        logger.warning("Não foi possível remover o painel do YouTube", exc_info=True)


async def _download_selection(update, context, query, url, mode, res, title):
    """A espera de cache/flood não pode ocupar o processador dos callbacks."""
    queued = False
    try:
        chat_id = update.effective_chat.id
        cache_resolution = res if mode == 'video' and is_youtube_url(url) else None
        fid = get_cached_kind(url, mode, cache_resolution)
        if fid:
            try:
                if mode == 'audio':
                    await send_with_retry(
                        lambda: query.message.reply_audio(audio=fid), chat_id, "reenvio áudio")
                else:
                    await send_with_retry(
                        lambda: query.message.reply_video(video=fid, supports_streaming=True),
                        chat_id, "reenvio vídeo")
            except Exception:
                pass  # Cache inválido: baixa de novo.
            else:
                await _remove_download_panel(query.message)
                return

        # Preserva o painel até confirmar que o pedido entrou na fila.
        ctok = uuid.uuid4().hex[:6]
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("❌ Cancelar download", callback_data=f"ytx:{ctok}")]])
        status = await send_with_retry(
            lambda: query.message.reply_text(
                "⚡ Na fila! Aguarde o download. 🙏", reply_markup=keyboard),
            chat_id, "status do download")
        tup = (update, context, url, status, mode, res, title)
        cancel_tokens[ctok] = {'job': tup, 'owner': query.from_user.id}
        try:
            download_queue.put_nowait(tup)
        except BaseException:
            cancel_tokens.pop(ctok, None)
            raise
        queued = True  # O worker passa a ser responsável por liberar a reserva.
        await _remove_download_panel(query.message)
    finally:
        if not queued:
            active_downloads.discard((url, mode))


async def youtube_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    data = query.data.split(':')
    action = data[0]
    if action == "noop":
        try:
            await query.answer()
        except Exception:
            pass
        return

    if action == "ytx":
        token = data[1] if len(data) > 1 else ""
        entry = cancel_tokens.get(token)
        if entry is None:
            await query.answer("Esse download já saiu da fila.")
            return
        if query.from_user.id != entry['owner']:
            await query.answer("Só quem pediu pode cancelar.")
            return
        cancel_tokens.pop(token, None)
        tup = entry['job']
        try:
            download_queue._queue.remove(tup)
            download_queue.task_done()
            active_downloads.discard((tup[2], tup[4]))
            await edit_status(tup[3], "❌ Download cancelado por você.")
            await query.answer("Download cancelado.")
        except ValueError:
            await query.answer("Já está baixando — não é mais possível cancelar.", show_alert=True)
        except Exception as e:
            print(f"Erro cancelar: {e}")
            await query.answer("Não consegui cancelar.")
        return

    sid = data[2] if len(data) > 2 else None
    session = context.user_data.get(f'search_{sid}') if sid else None
    if session and time.time() - session.get('ts', 0) > _SEARCH_TTL:
        context.user_data.pop(f'search_{sid}', None)
        session = None

    if not session or query.from_user.id != session['owner']:
        await query.answer("❌ Acesso negado ou busca expirada. Faça um /yt novo.", show_alert=True)
        return

    if action == "cancel":
        try:
            await query.message.delete()
        except Exception:
            pass
        try:
            await query.answer()
        except Exception:
            pass
        return

    if action == "dl_pl":
        items = [r for r in (session.get('results') or []) if isinstance(r, dict) and r.get('id')][:20]
        tracks = []
        seen = set()
        for item in items:
            url = _watch_url(item)
            if not url or url in seen:
                continue
            seen.add(url)
            if (url, 'audio') in active_downloads:
                continue
            tracks.append((url, str(item.get('title') or 'media')[:200]))
        if not tracks:
            await query.answer("Nada novo — tudo já está na fila.", show_alert=True)
            return
        try:
            await query.answer(f"📥 Playlist na fila: {len(tracks)} áudios.")
        except Exception:
            pass
        chat_id = update.effective_chat.id
        try:
            summary = await send_with_retry(
                lambda: query.message.reply_text(
                    f"📥 Playlist na fila: {len(tracks)} áudios — cada faixa sai separada conforme pronta."
                    + (" (limite de 20 por vez)" if len(session.get('results') or []) > 20 else "")),
                chat_id, "status da playlist")
        except Exception:
            summary = None
        queued = 0
        for pos, (url, title) in enumerate(tracks, 1):
            fid = get_cached_kind(url, 'audio', None)
            if fid:
                try:
                    await send_with_retry(
                        lambda fid=fid: query.message.reply_audio(audio=fid),
                        chat_id, "reenvio áudio da playlist")
                    continue
                except Exception:
                    pass
            if (url, 'audio') in active_downloads:
                continue
            active_downloads.add((url, 'audio'))
            try:
                try:
                    st = await send_with_retry(
                        lambda url=url, pos=pos, title=title: query.message.reply_text(
                            f"⏳ ({pos}/{len(tracks)}) {title[:60]} — na fila"),
                        chat_id, "status da faixa")
                except Exception:
                    st = summary
                tup = (update, context, url, st if st is not None else query.message,
                       'audio', '720', title)
                try:
                    download_queue.put_nowait(tup)
                except BaseException:
                    active_downloads.discard((url, 'audio'))
                    raise
                else:
                    queued += 1
            except Exception:
                active_downloads.discard((url, 'audio'))
                logger.exception("Falha ao enfileirar faixa da playlist")
        try:
            await _remove_download_panel(query.message)
        except Exception:
            pass
        if summary is not None and queued == 0:
            try:
                await edit_status(summary, "✅ Playlist pronta — tudo já estava em cache.")
            except Exception:
                pass
        return

    try:
        index = int(data[1])
    except (ValueError, IndexError):
        await query.answer("❌ Índice inválido.")
        return

    results = session['results']
    if not 0 <= index < len(results):
        await query.answer("❌ Item expirado.", show_alert=True)
        return
    item = results[index]
    vid = item.get('id') or ""
    page = item.get('webpage_url') or ""
    if page.startswith("http"):
        url = page
    elif vid.startswith("http"):
        url = vid
    elif len(vid) == 11 and re.match(r'^[A-Za-z0-9_-]+$', vid):
        url = f"https://www.youtube.com/watch?v={vid}"
    else:
        url = None
    if not url:
        await query.answer("❌ Não consegui resolver esse link.", show_alert=True)
        return

    try:
        if action in ['nav', 'back']:
            t_url = _thumbnail_url(item)
            caption = (f"🎵 **{md_esc((item.get('title') or 'Sem título')[:200])}**\n"
                       f"👤 {md_esc(item.get('uploader', 'Desconhecido'))}")
            playlist = bool(session.get('playlist'))
            keyboard = get_slide_keyboard(index, len(results), sid, "main",
                                          playlist=playlist,
                                          playlist_n=min(len(results), 20))
            if getattr(query.message, 'photo', None):
                if t_url:
                    media = InputMediaPhoto(t_url, caption=caption, parse_mode='Markdown')
                    try:
                        await query.edit_message_media(media, reply_markup=keyboard)
                    except Exception:
                        await query.edit_message_caption(
                            caption, reply_markup=keyboard, parse_mode='Markdown')
                else:
                    await query.edit_message_caption(
                        caption, reply_markup=keyboard, parse_mode='Markdown')
            else:
                await query.edit_message_text(
                    caption, reply_markup=keyboard, parse_mode='Markdown')

        elif action == 'ask_v':
            await query.edit_message_reply_markup(get_slide_keyboard(index, len(results), sid, "video_res"))

        elif action in ['dl_a', 'dl_v']:
            mode = 'audio' if action == 'dl_a' else 'video'
            if (url, mode) in active_downloads:
                await query.answer("Este item já está sendo processado neste formato.", show_alert=True)
                return
            res = data[3] if len(data) > 3 else "720"
            if mode == 'video' and res not in ("720", "1080"):
                await query.answer("❌ Resolução inválida.")
                return
            active_downloads.add((url, mode))
            try:
                context.application.create_task(_download_selection(
                    update, context, query, url, mode, res, item.get('title', 'media')),
                    update=update)
            except Exception:
                active_downloads.discard((url, mode))
                raise

    except Exception:
        logger.exception("Falha no botão de mídia | ação=%s", action)
    try:
        await query.answer()
    except Exception:
        pass
