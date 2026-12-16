import contextvars
import copy
import os
import logging
import re
import uuid
import time
import asyncio
from urllib.parse import parse_qs, urlparse

import httpx
import yt_dlp
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
)
from telegram.ext import ContextTypes
from media.downloader import (
    base_ydl_opts, md_esc, edit_status,
    download_queue, active_downloads, cancel_tokens, reservar_job, liberar_job,
    carimbar_job, registrar_profundidade_fila,
    pool_busca, txt,
    send_with_retry, is_youtube_url, url_publica, url_publica_com_dns,
    info_urls_publicas,
)
from media.fastpath import get_cached_kind

YOUTUBE_API_KEY = (os.getenv("YOUTUBE_API_KEY") or "").strip().strip("'\"")
logger = logging.getLogger(__name__)

_SEARCH_TTL = 1800
_SEARCH_TIMEOUT = 60
_MAX_SEARCHING = 4
_MAX_SESSIONS = 20
_searching = set()
_ultima_busca = {}
_busca_cache = {}
_busca_uid = contextvars.ContextVar('busca_uid', default=None)
_search_futures = {}
_search_gen = {}


def _sweep_searches(user_data):
    agora = time.time()
    for k in [k for k, v in user_data.items()
              if k.startswith(('search_', 'ask_'))
              and isinstance(v, dict) and not v.get('_submitted')
              and agora - v.get('ts', agora) > _SEARCH_TTL]:
        user_data.pop(k, None)
    chaves = [k for k in user_data if k.startswith(('search_', 'ask_'))
              and not (isinstance(user_data.get(k), dict)
                       and user_data[k].get('_submitted'))]
    chaves += [k for k in user_data if k.startswith(('search_', 'ask_'))
               and isinstance(user_data.get(k), dict)
               and user_data[k].get('_submitted')]
    total = len([k for k in user_data if k.startswith(('search_', 'ask_'))])
    while total >= _MAX_SESSIONS and chaves:
        user_data.pop(chaves.pop(0), None)
        total -= 1


def _sem_chave(texto):
    texto = re.sub(r'key=[^&\s"\x27]+', "key=***", str(texto))
    if YOUTUBE_API_KEY:
        texto = texto.replace(YOUTUBE_API_KEY, "***")
    return texto


def _remover_sessao(context, session):
    user_data = getattr(context, 'user_data', None) or {}
    for k in [k for k, v in list(user_data.items()) if v is session]:
        user_data.pop(k, None)


def _reservar_busca(uid):
    agora = time.time()
    if uid in _searching:
        return '🔍 Sua busca anterior ainda está em andamento.'
    if agora - _ultima_busca.get(uid, 0) < 5:
        return '⏳ Aguarde alguns segundos entre buscas.'
    if len(_searching) >= _MAX_SEARCHING:
        return '⏳ Estou fazendo outras buscas. Tente novamente em instantes.'
    _searching.add(uid)
    if len(_ultima_busca) >= 500:
        _ultima_busca.clear()
    _ultima_busca[uid] = agora
    if len(_search_gen) >= 500 and uid not in _search_gen:
        for _uid in [u for u in _search_gen if u not in _searching]:
            del _search_gen[_uid]
    _search_gen[uid] = _search_gen.get(uid, 0) + 1
    _busca_uid.set(uid)
    return None


def _liberar_busca(uid, gen=None):
    atual = _search_gen.get(uid)
    if gen is None:
        gen = atual
    elif gen != atual:
        return
    if _busca_uid.get() == uid:
        _busca_uid.set(None)
    pendentes = [f for f in _search_futures.get(uid, ()) if not f.done()]
    if not pendentes:
        _search_futures.pop(uid, None)
        _searching.discard(uid)
        return
    for futuro in pendentes:
        futuro.add_done_callback(lambda _f, uid=uid, gen=gen: _liberar_busca(uid, gen))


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


def _erro_login(error):
    low = str(error).lower()
    return any(marca in low for marca in (
        'sign in', 'login', 'log in', 'cookie', 'confirm your age',
        'age-restricted', 'age restricted')) or bool(re.search(r'\bbot\b', low))


async def yt_search_ydl(target):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SEARCH_TIMEOUT

    def _search(opts):
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(target, download=False)

    async def _run(opts):
        restante = deadline - loop.time()
        if restante <= 0:
            raise TimeoutError('Busca do YouTube excedeu o prazo.')
        futuro = loop.run_in_executor(pool_busca, _search, opts)
        uid = _busca_uid.get()
        if uid is not None:
            _search_futures.setdefault(uid, set()).add(futuro)
        try:
            return await asyncio.wait_for(asyncio.shield(futuro), timeout=restante)
        except asyncio.TimeoutError:
            raise TimeoutError('Busca do YouTube excedeu o prazo.') from None

    opts = base_ydl_opts({'extract_flat': True, 'playlistend': 21},
                         url=target if is_youtube_url(target) else 'https://www.youtube.com/' if target.startswith('ytsearch') else target)
    if not (target.startswith('ytsearch') or is_youtube_url(target)):
        opts.pop('cookiefile', None)
    try:
        return await _run(opts)
    except Exception as e_cookies:
        if not opts.get('cookiefile') or not _erro_login(e_cookies):
            raise
        logger.warning(f"Busca com cookies falhou ({_sem_chave(e_cookies)[:120]}), tentando sem cookies...")
        opts_nocookies = base_ydl_opts({'extract_flat': True, 'playlistend': 21}, url=target)
        opts_nocookies.pop('cookiefile', None)
        return await _run(opts_nocookies)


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
            logger.info("🔑 API selftest: OK")
        else:
            logger.info(f"🔑 API selftest: resposta estranha: {_sem_chave(data)[:120]}")
    except Exception as e:
        logger.warning(f"🔑 API selftest FALHOU: {_sem_chave(e)[:200]}")


async def yt_buscar(query, limite=20):
    """Busca do /yt reutilizável no modo inline. Retorna (results, used_query)."""
    query = (query or "").strip()
    chave = (query.lower(), limite)
    if not query.startswith("http"):
        cached = _busca_cache.get(chave)
        if cached and time.time() - cached[0] < 300:
            return copy.deepcopy(cached[1]), cached[2]
    if query.startswith("http"):
        if not await url_publica_com_dns(query):
            raise ValueError("Link interno ou inválido não é aceito.")
        info = await yt_search_ydl(query)
        info = info if isinstance(info, dict) else {}
        if not await info_urls_publicas(info):
            raise ValueError("Link interno ou inválido não é aceito.")
        entries = info.get('entries')
        results = list(entries) if entries else [info]
        used_query = query
        try:
            params = parse_qs(urlparse(query).query)
        except ValueError:
            params = {}
        vid = (params.get('v') or [''])[0]
        if entries and re.fullmatch(r'[\w-]{11}', vid):
            pos = next((i for i, r in enumerate(results)
                        if isinstance(r, dict) and r.get('id') == vid), None)
            if pos:
                results.insert(0, results.pop(pos))
            elif pos is None and (params.get('list') or [''])[0]:
                try:
                    single = await yt_search_ydl(
                        f'https://www.youtube.com/watch?v={vid}')
                except Exception as e_single:
                    logger.warning(f"Vídeo do link watch+list falhou: {_sem_chave(e_single)[:120]}")
                    single = None
                if isinstance(single, dict) and single.get('id') == vid:
                    results.insert(0, single)
                else:
                    results.insert(0, {'id': vid})
    else:
        variants = [query]
        _w = query.split()
        while len(_w) > 1:
            _w = _w[:-1]
            variants.append(" ".join(_w))
        results = []
        used_query = query
        last_search_err = None
        api_vazia = False
        tentativas = variants[:3]
        for q in tentativas:
            try:
                if YOUTUBE_API_KEY:
                    try:
                        cand = await yt_search_api(q)
                    except Exception as e_api:
                        logger.warning(f"Data API falhou ({_sem_chave(e_api)[:150]}), caindo p/ yt-dlp...")
                        info = await yt_search_ydl(f"ytsearch20:{q}")
                        cand = (info or {}).get('entries') or []
                    else:
                        if not cand:
                            api_vazia = True
                else:
                    info = await yt_search_ydl(f"ytsearch20:{q}")
                    cand = (info or {}).get('entries') or []
                cand = [r for r in cand if isinstance(r, dict) and r.get('id')]
                if cand:
                    results = cand
                    used_query = q
                    break
                logger.info(f"Busca '{q}' sem resultados, encurtando...")
            except Exception as e_q:
                last_search_err = e_q
                logger.warning(f"Busca '{q}' falhou: {_sem_chave(e_q)[:120]}")
                continue
        if not results and api_vazia:
            try:
                info = await yt_search_ydl(f"ytsearch20:{query}")
                cand = [r for r in ((info or {}).get('entries') or [])
                        if isinstance(r, dict) and r.get('id')]
            except Exception as e_fb:
                logger.warning(f"Fallback yt-dlp da Data API vazia falhou: {str(e_fb)[:120]}")
                cand = []
            if cand:
                results = cand
                used_query = query
        elif not results and last_search_err is not None:
            raise last_search_err
    results = [r for r in results if isinstance(r, dict) and r.get('id')]
    try:
        results = copy.deepcopy(results)
    except Exception:
        pass
    for r in results:
        if r.get('title'):
            r['title'] = txt(r['title'])
        if r.get('uploader'):
            r['uploader'] = txt(r['uploader'])
    results = results[:max(limite, 21)] if query.startswith("http") else results[:limite]
    if results and not query.startswith("http"):
        if len(_busca_cache) >= 50:
            _busca_cache.pop(next(iter(_busca_cache)), None)
        _busca_cache[chave] = (time.time(), copy.deepcopy(results), used_query)
    return results, used_query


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


async def cmd_yt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    query = ' '.join(context.args or [])
    limit = 2048 if query.startswith('http') else 200
    if len(query) > limit:
        await update.message.reply_text(f'Digite uma busca com até {limit} caracteres.')
        return
    if not context.args:
        await update.message.reply_text("💡 Use: `/yt nome da musica` ou `link`")
        return
    uid = update.effective_user.id
    bloqueio = _reservar_busca(uid)
    if bloqueio:
        await update.message.reply_text(bloqueio)
        return
    try:
        await _cmd_yt(update, context)
    finally:
        _liberar_busca(uid)


async def _cmd_yt(update, context):
    user_id = update.effective_user.id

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

        _sweep_searches(context.user_data)
        sid = str(uuid.uuid4())[:8]
        while f'search_{sid}' in context.user_data or f'ask_{sid}' in context.user_data:
            sid = str(uuid.uuid4())[:8]
        is_playlist = query.startswith("http") and len(results) > 1
        truncated = is_playlist and len(results) > 20
        results = results[:20]
        playlist_n = min(len(results), 20) if is_playlist else 0
        context.user_data[f'search_{sid}'] = {'results': results, 'owner': user_id,
                                              'ts': time.time(), 'playlist': is_playlist,
                                              'truncated': truncated}

        try:
            await status.delete()
        except Exception:
            pass
        item = results[0]
        thumb_url = _thumbnail_url(item)
        caption = f"🎵 **{md_esc((item.get('title') or 'Sem título')[:200])}**\n👤 {md_esc(item.get('uploader', 'Desconhecido'))}"
        if not query.startswith("http") and used_query != query:
            caption += f"\n🔎 Nada para \"{md_esc(query[:60])}\", mostrando \"{md_esc(used_query)}\""
        if truncated:
            caption += f"\n📃 Playlist detectada (mais de 20 faixas — botão baixa até {playlist_n} áudios separados)."
        elif is_playlist:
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
        err = _sem_chave(e)[:600]
        logger.error("Falha na busca de mídia | user=%s | %s", user_id, err)
        low = err.lower()

        async def _responder_erro(texto, com_markdown=False):
            try:
                if com_markdown:
                    await status.edit_text(texto, parse_mode='Markdown')
                else:
                    await status.edit_text(texto)
            except Exception as e_edit:
                logger.warning(f"edit do erro falhou ({e_edit}), mandando msg nova")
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
        elif "members-only" in low or "join this channel" in low:
            await _responder_erro("🔒 Esse vídeo é só para membros do canal no YouTube.\nO bot não consegue acessar conteúdo de membros — tente outro vídeo.")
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


async def _download_selection(update, context, query, url, mode, res, title, session=None):
    """A espera de cache/flood não pode ocupar o processador dos callbacks."""
    queued = False
    completed = False
    try:
        if not url_publica(url):
            await query.answer("❌ Link interno ou inválido não é aceito.", show_alert=True)
            return False
        chat_id = update.effective_chat.id
        cache_resolution = res if mode == 'video' and is_youtube_url(url) else None
        fid = await asyncio.to_thread(get_cached_kind, url, mode, cache_resolution)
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
                completed = True
                await _remove_download_panel(query.message)
                return True
        if not await url_publica_com_dns(url):
            await query.answer("❌ Link interno ou inválido não é aceito.", show_alert=True)
            return False

        # Preserva o painel até confirmar que o pedido entrou na fila.
        ctok = uuid.uuid4().hex[:6]
        while ctok in cancel_tokens:
            ctok = uuid.uuid4().hex[:6]
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("❌ Cancelar download", callback_data=f"ytx:{ctok}")]])
        status = await send_with_retry(
            lambda: query.message.reply_text(
                "⚡ Na fila! Aguarde o download. 🙏", reply_markup=keyboard),
            chat_id, "status do download")
        if not reservar_job(query.from_user.id):
            await edit_status(status, "⏳ Você já tem 5 downloads na fila. Aguarde alguns terminarem.")
            return False
        tup = carimbar_job((update, context, url, status, mode, res, title, query.from_user.id))
        cancel_tokens[ctok] = {'job': tup, 'owner': query.from_user.id}
        try:
            download_queue.put_nowait(tup)
            registrar_profundidade_fila()
        except asyncio.QueueFull:
            liberar_job(query.from_user.id)
            cancel_tokens.pop(ctok, None)
            await edit_status(status, "⏳ A fila de downloads está cheia. Tente novamente em alguns instantes.")
            return False
        except BaseException:
            liberar_job(query.from_user.id)
            cancel_tokens.pop(ctok, None)
            raise
        queued = True  # O worker passa a ser responsável por liberar a reserva.
        await _remove_download_panel(query.message)
        return True
    finally:
        if queued or completed:
            if completed and not queued:
                active_downloads.discard((url, mode))
            if session is not None:
                _remover_sessao(context, session)
        else:
            active_downloads.discard((url, mode))
            if session is not None:
                session.pop('_submitted', None)


class _StatusFaixa:
    def __init__(self, message, chat_id):
        self._message = message
        self._chat_id = chat_id

    async def edit_text(self, text, parse_mode=None, **kwargs):
        if isinstance(text, str) and text.startswith('❌'):
            try:
                await send_with_retry(
                    lambda: self._message.reply_text(text, parse_mode=parse_mode),
                    self._chat_id, "erro da faixa")
            except Exception:
                pass

    async def edit_caption(self, text, parse_mode=None, **kwargs):
        await self.edit_text(text, parse_mode=parse_mode)

    async def delete(self, **kwargs):
        pass


async def _enqueue_playlist(update, context, query, session):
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
        return False
    session['_submitted'] = True
    try:
        await query.answer(f"📥 Playlist na fila: {len(tracks)} áudios.")
    except Exception:
        pass
    chat_id = update.effective_chat.id
    try:
        summary = await send_with_retry(
            lambda: query.message.reply_text(
                f"📥 Playlist na fila: {len(tracks)} áudios — cada faixa sai separada conforme pronta."
                + (" (limite de 20 por vez)" if session.get('truncated')
                   or len(session.get('results') or []) > 20 else "")),
            chat_id, "status da playlist")
    except Exception:
        summary = None
    queued = 0
    cached_sent = 0
    sem_vaga = False
    for url, title in tracks:
        fid = await asyncio.to_thread(get_cached_kind, url, 'audio', None)
        if fid:
            try:
                await send_with_retry(
                    lambda fid=fid: query.message.reply_audio(audio=fid),
                    chat_id, "reenvio áudio da playlist")
                cached_sent += 1
                continue
            except Exception:
                pass
        if (url, 'audio') in active_downloads or sem_vaga:
            continue
        if not reservar_job(query.from_user.id, limite=25):
            sem_vaga = True
            continue
        active_downloads.add((url, 'audio'))
        try:
            tup = carimbar_job((update, context, url,
                                _StatusFaixa(query.message, chat_id),
                                'audio', '720', title, query.from_user.id))
            try:
                download_queue.put_nowait(tup)
                registrar_profundidade_fila()
            except BaseException:
                active_downloads.discard((url, 'audio'))
                liberar_job(query.from_user.id)
                raise
            else:
                queued += 1
        except asyncio.QueueFull:
            active_downloads.discard((url, 'audio'))
            sem_vaga = True
            continue
        except Exception:
            active_downloads.discard((url, 'audio'))
            logger.exception("Falha ao enfileirar faixa da playlist")
    remaining = len(tracks) - queued - cached_sent
    if queued or cached_sent:
        if remaining:
            session.pop('_submitted', None)
        else:
            _remover_sessao(context, session)
            await _remove_download_panel(query.message)
    else:
        session.pop('_submitted', None)
    if summary is not None:
        try:
            if cached_sent == len(tracks):
                text = "✅ Playlist pronta — tudo já estava em cache."
            else:
                text = f"📥 Playlist: {queued} faixas na fila, {cached_sent} enviadas do cache."
                if remaining:
                    text += f"\n⏳ {remaining} faixas não entraram na fila. Toque em Playlist de novo mais tarde para tentar o restante."
            await edit_status(summary, text)
        except Exception:
            pass
    return bool(queued or cached_sent)


def _askdl_keyboard(sid, kind):
    if kind == 'playlist':
        kb = [[InlineKeyboardButton("📥 Baixar playlist (áudios)", callback_data=f"askdl_pl:{sid}")],
              [InlineKeyboardButton("❌ Não", callback_data=f"askdl_no:{sid}")]]
    else:
        kb = [[InlineKeyboardButton("🎵 Áudio", callback_data=f"askdl_a:{sid}"),
               InlineKeyboardButton("🎬 Vídeo", callback_data=f"askdl_v:{sid}")],
              [InlineKeyboardButton("❌ Não", callback_data=f"askdl_no:{sid}")]]
    return InlineKeyboardMarkup(kb)


async def _askdl_fail(query, error, sid=None, kind=None):
    low = str(error).lower() if error else ""
    if "members-only" in low or "join this channel" in low:
        text = "🔒 Esse vídeo é só para membros do canal no YouTube.\nO bot não consegue acessar conteúdo de membros."
    else:
        text = "❌ Não consegui abrir esse link do YouTube."
    if sid:
        text += "\nToque de novo para tentar outra vez."
    try:
        if sid:
            await query.edit_message_text(text, reply_markup=_askdl_keyboard(sid, kind))
        else:
            await query.edit_message_text(text)
    except Exception:
        pass
    try:
        await query.answer()
    except Exception:
        pass


async def _askdl_callback(update, context, action, data):
    query = update.callback_query
    sid = data[1] if len(data) > 1 else None
    ask = context.user_data.get(f'ask_{sid}') if sid else None
    if not ask or time.time() - ask.get('ts', 0) > _SEARCH_TTL:
        if ask:
            context.user_data.pop(f'ask_{sid}', None)
        await query.answer("❌ Essa pergunta expirou. Cole o link de novo.", show_alert=True)
        return
    if query.from_user.id != ask['owner']:
        await query.answer("❌ Só quem mandou o link pode responder.", show_alert=True)
        return
    url = ask['url']
    if ask.get('_submitted'):
        await query.answer("Este pedido já foi recebido.")
        return
    if action == 'askdl_no':
        context.user_data.pop(f'ask_{sid}', None)
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.answer()
        return
    mode = 'audio' if action == 'askdl_a' else 'video'
    if action != 'askdl_pl' and (url, mode) in active_downloads:
        await query.answer("Já está baixando nesse formato.", show_alert=True)
        return
    bloqueio = _reservar_busca(query.from_user.id)
    if bloqueio:
        await query.answer(bloqueio, show_alert=True)
        return
    ask['_submitted'] = True
    try:
        try:
            results, _ = await asyncio.wait_for(yt_buscar(url), timeout=_SEARCH_TIMEOUT + 15)
        except Exception as e:
            ask.pop('_submitted', None)
            _ultima_busca.pop(query.from_user.id, None)
            await _askdl_fail(query, e, sid, ask.get('kind'))
            return
    finally:
        _liberar_busca(query.from_user.id)
    if not results:
        ask.pop('_submitted', None)
        _ultima_busca.pop(query.from_user.id, None)
        await _askdl_fail(query, None, sid, ask.get('kind'))
        return
    if action == 'askdl_pl':
        session = {'results': results, 'owner': query.from_user.id,
                   'ts': time.time(), 'playlist': True, 'truncated': len(results) > 20}
        if await _enqueue_playlist(update, context, query, session):
            context.user_data.pop(f'ask_{sid}', None)
        else:
            ask.pop('_submitted', None)
            _ultima_busca.pop(query.from_user.id, None)
        return
    title = str((results[0].get('title') if results else None) or 'media')[:200]
    if (url, mode) in active_downloads:
        ask.pop('_submitted', None)
        _ultima_busca.pop(query.from_user.id, None)
        await query.answer("Já está baixando nesse formato.", show_alert=True)
        return
    active_downloads.add((url, mode))
    try:
        await query.answer()
    except Exception:
        pass
    try:
        confirmado = await _download_selection(
            update, context, query, url, mode, '720', title, ask)
    except Exception as e:
        active_downloads.discard((url, mode))
        ask.pop('_submitted', None)
        _ultima_busca.pop(query.from_user.id, None)
        logger.exception("Falha ao enfileirar download do prompt")
        await _askdl_fail(query, e, sid, ask.get('kind'))
        return
    if confirmado:
        context.user_data.pop(f'ask_{sid}', None)
    else:
        ask.pop('_submitted', None)
        _ultima_busca.pop(query.from_user.id, None)


async def _download_selection_task(update, context, query, url, mode, res, title, session):
    try:
        return await _download_selection(update, context, query, url, mode, res,
                                         title, session)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Falha ao enfileirar download do botão")
        try:
            await query.message.reply_text(
                "❌ Não consegui iniciar esse download. Toque de novo para tentar outra vez.")
        except Exception:
            pass
        return False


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
        respondido = False

        async def _responder(texto, show_alert=False):
            nonlocal respondido
            if respondido:
                return
            respondido = True
            try:
                await query.answer(texto, show_alert=show_alert)
            except Exception:
                pass

        try:
            entry = cancel_tokens.get(token)
            if entry is None:
                await _responder("Esse download já saiu da fila.")
                return
            if query.from_user.id != entry.get('owner'):
                await _responder("Só quem pediu pode cancelar.")
                return
            tup = entry.get('job')
            try:
                download_queue._queue.remove(tup)
            except ValueError:
                await _responder("Já está baixando — não é mais possível cancelar.",
                                 show_alert=True)
                return
            cancel_tokens.pop(token, None)
            try:
                download_queue.task_done()
            except Exception:
                pass
            try:
                active_downloads.discard((tup[2], tup[4]))
                liberar_job(tup[7] if len(tup) > 7 else None)
            except Exception as e:
                logger.warning(f"Erro cancelar: {e}")
            try:
                await edit_status(tup[3], "❌ Download cancelado por você.")
            except Exception:
                pass
            await _responder("Download cancelado.")
        except Exception as e:
            logger.warning(f"Erro cancelar: {e}")
            await _responder("Não consegui cancelar.")
        finally:
            await _responder("Não consegui cancelar.")
        return

    if action in ("askdl_a", "askdl_v", "askdl_pl", "askdl_no"):
        await _askdl_callback(update, context, action, data)
        return

    sid = data[2] if len(data) > 2 else None
    session = context.user_data.get(f'search_{sid}') if sid else None
    if session and time.time() - session.get('ts', 0) > _SEARCH_TTL:
        context.user_data.pop(f'search_{sid}', None)
        session = None

    if action == "cancel":
        if session and query.from_user.id != session['owner']:
            await query.answer("❌ Acesso negado ou busca expirada. Faça um /yt novo.", show_alert=True)
            return
        if sid:
            context.user_data.pop(f'search_{sid}', None)
            context.user_data.pop(f'ask_{sid}', None)
        try:
            await query.message.delete()
        except Exception:
            pass
        try:
            await query.answer()
        except Exception:
            pass
        return

    if not session or query.from_user.id != session['owner']:
        await query.answer("❌ Acesso negado ou busca expirada. Faça um /yt novo.", show_alert=True)
        return

    if action in ('dl_a', 'dl_v', 'dl_pl') and session.get('_submitted'):
        await query.answer("Este pedido já foi recebido.")
        return

    if action == "dl_pl":
        await _enqueue_playlist(update, context, query, session)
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
            session['_submitted'] = True
            try:
                context.application.create_task(_download_selection_task(
                    update, context, query, url, mode, res, item.get('title', 'media'), session),
                    update=update)
            except Exception:
                active_downloads.discard((url, mode))
                session.pop('_submitted', None)
                raise

    except Exception:
        logger.exception("Falha no botão de mídia | ação=%s", action)
    try:
        await query.answer()
    except Exception:
        pass
