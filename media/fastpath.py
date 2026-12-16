"""Cache de mídia e envio direto, com fallback para a fila de downloads."""
import asyncio
import concurrent.futures
import json
import logging
import os
import re
import sqlite3
import threading
import time
from urllib.parse import urlparse

import httpx
import yt_dlp
from settings import telegram_api_config
from telegram.error import BadRequest, Forbidden, NetworkError
from utils import escrita_autorizada

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "media_cache.db")
CACHE_TTL = 48 * 3600
USE_LOCAL_API, _, _ = telegram_api_config()
logger = logging.getLogger(__name__)
_CACHE_WRITE_LOCK = threading.Lock()
_SCHEMA_LOCK = threading.Lock()
_schema_ready = set()
_last_cache_cleanup = 0.0
pool_fastpath = concurrent.futures.ThreadPoolExecutor(max_workers=2)
_pool_slots = threading.BoundedSemaphore(2)


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=2)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=2000")
        if DB_PATH not in _schema_ready:
            with _SCHEMA_LOCK:
                if DB_PATH not in _schema_ready:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS cache "
                        "(url TEXT PRIMARY KEY, file_id TEXT, kind TEXT, ts REAL)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_cache_ts ON cache(ts)")
                    conn.commit()
                    _schema_ready.add(DB_PATH)
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _valid_cached(file_id, kind, ts):
    if time.time() - (ts or 0) > CACHE_TTL:
        return None
    if kind == 'photo_album':
        file_id = json.loads(file_id)
        if (not isinstance(file_id, list) or not 2 <= len(file_id) <= 10
                or not all(isinstance(fid, str) and fid.strip() for fid in file_id)):
            return None
    elif kind == 'media_album':
        file_id = json.loads(file_id)
        if (not isinstance(file_id, list) or not 1 <= len(file_id) <= 50
                or not all(isinstance(item, list) and len(item) == 2
                           and item[0] in ('photo', 'video')
                           and isinstance(item[1], str) and item[1].strip()
                           for item in file_id)):
            return None
    elif kind in ('photo', 'video', 'audio', 'social_title'):
        if not isinstance(file_id, str) or not file_id.strip():
            return None
    else:
        return None
    return file_id, kind


def _get_cached_many(keys):
    keys = list(dict.fromkeys(k for k in keys if k))
    if not keys:
        return {}
    try:
        conn = _db()
        try:
            marks = ','.join('?' * len(keys))
            rows = conn.execute(
                f"SELECT url, file_id, kind, ts FROM cache WHERE url IN ({marks})",
                keys).fetchall()
        finally:
            conn.close()
        out = {}
        for url, file_id, kind, ts in rows:
            try:
                valid = _valid_cached(file_id, kind, ts)
            except Exception:
                valid = None
            if valid:
                out[url] = valid
        return out
    except Exception:
        return {}


def get_cached(url):
    return _get_cached_many([url]).get(url)


def _post_key(url):
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or '').lower()
        path = parsed.path or ''
        query = parsed.query or ''
    except Exception:
        return None
    if host.startswith('www.'):
        host = host[4:]
    if host in ('x.com', 'twitter.com'):
        found = re.search(r'/status/(\d+)', path)
        if found:
            return 'post:x:' + found.group(1)
    if host in ('threads.com', 'threads.net'):
        found = re.search(r'/(?:@[^/]+/post|t)/([\w-]+)', path)
        if found:
            return 'post:threads:' + found.group(1)
    if host == 'instagram.com' or host.endswith('.instagram.com'):
        found = re.search(r'/(?:p|reel|reels)/([\w-]+)', path)
        if found:
            return 'post:instagram:' + found.group(1)
    if host == 'tiktok.com' or host.endswith('.tiktok.com'):
        found = re.search(r'/video/(\d+)', path)
        if found:
            return 'post:tiktok:' + found.group(1)
    if host == 'facebook.com' or host.endswith('.facebook.com') or host == 'fb.watch':
        found = re.search(r'/(?:[^/]+/videos|reel|posts)/(\d+)', path)
        if found:
            return 'post:facebook:' + found.group(1)
        if path in ('/watch', '/video.php'):
            found = re.search(r'(?:^|&)v=(\d+)', query)
            if found:
                return 'post:facebook:' + found.group(1)
    if host == 'bsky.app':
        found = re.search(r'/profile/([^/]+)/post/([\w-]+)', path)
        if found:
            return 'post:bluesky:' + found.group(1) + ':' + found.group(2)
    if host == 'reddit.com' or host.endswith('.reddit.com'):
        found = re.search(r'/comments/([\w-]+)', path)
        if found:
            return 'post:reddit:' + found.group(1)
    if host == 'youtube.com' or host.endswith('.youtube.com'):
        found = re.search(r'/shorts/([\w-]+)', path)
        if found:
            return 'post:youtube:' + found.group(1)
    if host == 'kwai.com' or host.endswith('.kwai.com'):
        found = re.search(r'/(?:p|photo|video)/([\w-]+)', path)
        if found:
            return 'post:kwai:' + found.group(1)
    return None


def _cache_key(url, kind, resolution=None):
    if kind == 'social_title':
        return json.dumps([url, kind])
    if kind == 'media_album':
        return json.dumps([url, kind, 'local' if USE_LOCAL_API else 'cloud', 'v1'])
    if kind == "audio":
        # Invalida o cache quando o formato ou a qualidade do áudio muda.
        return json.dumps([url, kind, "mp3-vbr0-v1"])
    if kind == "video":
        policy = "original-v1" if USE_LOCAL_API else "cloud-v1"
        if url.startswith('post:'):
            plat = url.split(':')[1] if ':' in url else None
        else:
            from media.social import platform
            plat = platform(url)
        if plat in ('instagram', 'facebook', 'x', 'tiktok'):
            policy += '-social-v2'  # Exige carrosséis completos.
        return json.dumps([url, kind, str(resolution) if resolution is not None else None, policy])
    return url


def set_cached(url, file_id, kind="video", resolution=None, *, title=None):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Cache de mídia não gravado durante o restore")
            return
        entradas = [(_cache_key(url, 'social_title'), _cache_key(url, kind, resolution))]
        post = _post_key(url)
        if post and post != url:
            entradas.append((_cache_key(post, 'social_title'),
                             _cache_key(post, kind, resolution)))
        with _CACHE_WRITE_LOCK:
            _set_cached_locked(entradas, file_id, kind, title)


def _set_cached_locked(entradas, file_id, kind, title):
    global _last_cache_cleanup
    try:
        if kind in ('photo_album', 'media_album'):
            file_id = json.dumps(file_id)
        conn = _db()
        try:
            agora = time.time()
            if agora - _last_cache_cleanup >= 3600:
                _last_cache_cleanup = agora
                conn.execute("DELETE FROM cache WHERE ts < ?", (agora - CACHE_TTL,))
            for title_key, url in entradas:
                conn.execute(
                    "INSERT INTO cache (url, file_id, kind, ts) VALUES (?,?,?,?) "
                    "ON CONFLICT(url) DO UPDATE SET file_id=excluded.file_id, "
                    "kind=excluded.kind, ts=excluded.ts",
                    (url, file_id, kind, agora),
                )
                if title is not None:
                    conn.execute('INSERT OR REPLACE INTO cache (url, file_id, kind, ts) VALUES (?,?,?,?)',
                                 (title_key, str(title)[:200], 'social_title', agora))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.warning("Falha ao gravar cache de mídia: %s", e)


def _cache_keys(url, kind, resolution=None):
    keys = [_cache_key(url, kind, resolution)]
    post = _post_key(url)
    if post and post != url:
        keys.append(_cache_key(post, kind, resolution))
    return keys


def get_cached_kind(url, kind, resolution=None):
    keys = _cache_keys(url, kind, resolution)
    rows = _get_cached_many(keys)
    for key in keys:
        row = rows.get(key)
        if row and row[1] == kind:
            return row[0]
    return None


def _numero(valor):
    if isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        numero = float(valor)
    elif isinstance(valor, str):
        try:
            numero = float(valor.strip())
        except ValueError:
            return None
    else:
        return None
    return numero if numero == numero and numero not in (float('inf'), float('-inf')) else None


def _extract_direct_sync(url, cookiefile=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 10,
        "geo_bypass": True,
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "extractor_args": {
            "youtube": {"player_client": ["android", "web", "mweb"]}
        },
    }
    from media.downloader import is_youtube_url
    if cookiefile and is_youtube_url(url) and os.path.exists(cookiefile):
        opts["cookiefile"] = cookiefile
        from media.downloader import _configure_youtube_client
        _configure_youtube_client(opts, url)
    try:
        from media.downloader import impersonate_opt
        opts.update(impersonate_opt())
    except Exception:
        pass
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not isinstance(info, dict) or not info:
        return None
    if info.get("entries") is not None:
        return None  # O envio completo de álbuns fica com o downloader.
    fmts = info.get("formats") or []
    teto = (200 if USE_LOCAL_API else 19) * 1024 * 1024

    def _tamanho(fmt):
        size = _numero(fmt.get("filesize")) or _numero(fmt.get("filesize_approx"))
        if size and size > 0:
            return size
        tbr = _numero(fmt.get("tbr")) or ((_numero(fmt.get("vbr")) or 0)
                                          + (_numero(fmt.get("abr")) or 0)) or None
        duration = _numero(fmt.get("duration")) or _numero(info.get("duration"))
        if tbr and tbr > 0 and duration and duration > 0:
            return tbr * 1000 / 8 * duration
        return None

    if fmts:
        best = None
        for f in fmts:
            if not isinstance(f, dict):
                continue
            u = f.get("url", "")
            if not isinstance(u, str) or not u.startswith("http") or ".m3u8" in u:
                continue
            if f.get("vcodec") in (None, "none"):
                continue
            if f.get("acodec") in (None, "none"):
                continue
            size = _tamanho(f)
            if not size or size > teto:
                continue
            score = (f.get("ext") == "mp4", _numero(f.get("height")) or 0, -size)
            if best is None or score > best[0]:
                best = (score, u)
        if best:
            return best[1]
        return None

    direct = info.get("url") if isinstance(info.get("url"), str) else ""
    # Não envia URLs de páginas/playlist como se fossem um arquivo de vídeo.
    known_media = (info.get("ext") in ("mp4", "webm", "mov", "jpg", "jpeg", "png", "webp")
                   or info.get("vcodec") not in (None, "none") or _looks_like_image(direct))
    if known_media and direct.startswith("http") and ".m3u8" not in direct:
        size = _tamanho(info)
        if _looks_like_image(direct) or info.get("ext") in ("jpg", "jpeg", "png", "webp"):
            return direct if not size or size <= teto else None
        return direct if size and size <= teto else None

    return None


def _extract_direct_slot(url, cookiefile):
    try:
        return _extract_direct_sync(url, cookiefile)
    finally:
        _pool_slots.release()


async def get_direct_url(url, cookiefile=None):
    loop = asyncio.get_running_loop()

    async def _tentar(cookies):
        if not _pool_slots.acquire(blocking=False):
            return None
        try:
            futuro = loop.run_in_executor(pool_fastpath, _extract_direct_slot, url, cookies)
        except BaseException:
            _pool_slots.release()
            raise
        return await asyncio.wait_for(asyncio.shield(futuro), timeout=25)

    try:
        direct = await _tentar(None)
        if direct:
            return direct
    except Exception as e:
        logger.warning("Extração direta anônima falhou: %s", e)
    if cookiefile:
        try:
            from media.downloader import is_youtube_url
            if not is_youtube_url(url):
                return None
        except Exception:
            pass
        try:
            return await _tentar(cookiefile)
        except Exception as e:
            logger.warning("Extração direta com cookies falhou: %s", e)
            return None
    return None


def _looks_like_image(u):
    try:
        path = (urlparse(u).path or '').lower()
        return path.endswith(('.jpg', '.jpeg', '.png', '.webp'))
    except Exception:
        return False


def _erro_validacao_cache(error):
    low = str(error).lower()
    return any(marca in low for marca in (
        'file_id', 'file id', 'invalid file', 'wrong file', 'file reference',
        'media_invalid', 'wrong type', 'file is too big', 'too large',
        'invalid media', 'media not found', 'file not found'))


def _erro_ambiguo_cache(error):
    if isinstance(error, (Forbidden, BadRequest)) or _erro_validacao_cache(error):
        return False
    low = str(error).lower()
    if any(marca in low for marca in (
            'forbidden', 'bot was blocked', 'chat not found', 'parse entities',
            "can't parse", 'cannot parse', 'message is too long',
            'reply message not found', 'user is deactivated',
            "bot can't initiate", 'bad request')):
        return False
    if isinstance(error, (NetworkError, httpx.TransportError, TimeoutError, asyncio.TimeoutError,
                          ConnectionError)):
        return True
    return any(marca in low for marca in (
        'timed out', 'timeout', 'networkerror', 'network error',
        'connection reset', 'connection refused', 'broken pipe',
        'unexpected eof', 'temporary failure', 'deadline exceeded',
        'readerror', 'connecterror', 'remoteprotocolerror'))


async def try_fast_send(msg, url):
    """Tenta enviar sem baixar. Retorna True se resolveu (cache ou URL direta)."""
    from telegram import InputMediaPhoto, InputMediaVideo
    from telegram.constants import ParseMode
    from media.downloader import send_with_retry, md_esc, _marca_tempo
    from media.social import platform

    async def send(factory, what):
        started = time.time()
        result = await send_with_retry(factory, msg.chat_id, what)
        messages = result if isinstance(result, (list, tuple)) else [result]
        if messages and isinstance(getattr(messages[0], 'caption', None), str) and '⏱️' in messages[0].caption:
            await _marca_tempo(messages[0], started, 0)
        return result

    def read_cache():
        post = _post_key(url)
        album_keys = _cache_keys(url, 'media_album')
        video_keys = _cache_keys(url, 'video')
        title_keys = _cache_keys(url, 'social_title')
        rows = _get_cached_many([url, post, *album_keys, *video_keys, *title_keys])

        def pick(keys, kind):
            for key in keys:
                row = rows.get(key)
                if row and row[1] == kind:
                    return row[0]
            return None

        cached = rows.get(url) or (rows.get(post) if post and post != url else None)
        return (cached, pick(album_keys, 'media_album'), pick(video_keys, 'video'),
                pick(title_keys, 'social_title'))

    cached, album, video_id, title = await asyncio.to_thread(read_cache)

    def caption(kind, count=1):
        label = ('Foto' if count == 1 else 'Fotos') if kind == 'photo' else (
            ('Vídeo' if count == 1 else 'Vídeos') if kind == 'video' else 'Álbum de fotos e vídeos')
        return f'✅ **{md_esc(title or label)}**\n⏱️ ⬇️ 0s'

    if album:
        offset = 0
        try:
            for offset in range(0, len(album), 10):
                batch = album[offset:offset + 10]
                if len(batch) == 1:
                    kind, fid = batch[0]
                    legenda = caption(kind, len(batch)) if offset == 0 else None
                    if kind == 'photo':
                        await send(lambda fid=fid, legenda=legenda: msg.reply_photo(photo=fid, caption=legenda, parse_mode='Markdown'), 'reenvio foto')
                    else:
                        await send(lambda fid=fid, legenda=legenda: msg.reply_video(video=fid, supports_streaming=True,
                                                                  caption=legenda, parse_mode='Markdown'), 'reenvio vídeo')
                else:
                    kinds = {kind for kind, _ in batch}
                    album_kind = next(iter(kinds)) if len(kinds) == 1 else 'mixed'
                    media = []
                    for i, (kind, fid) in enumerate(batch):
                        kw = dict(media=fid,
                                  caption=caption(album_kind, len(batch)) if offset == 0 and i == 0 else None,
                                  parse_mode='Markdown')
                        media.append(InputMediaPhoto(**kw) if kind == 'photo' else
                                     InputMediaVideo(**kw, supports_streaming=True))
                    await send(lambda media=media: msg.reply_media_group(media=media), 'reenvio álbum')
            return True
        except Exception as e:
            if offset:
                # Parte já foi enviada. Não repetir todo o post pela fila.
                try:
                    await msg.reply_text('⚠️ Não consegui reenviar o restante do álbum. Tente novamente mais tarde.')
                except Exception:
                    pass
                return True
            if _erro_ambiguo_cache(e):
                logger.warning("Reenvio de álbum falhou sem confirmar processamento: %s", e)
                return True
            logger.warning("Reenvio de álbum recusado, caindo p/ fila: %s", e)
    if not cached or cached[1] not in ('photo', 'photo_album'):
        cached = (video_id, 'video') if video_id else None
    if cached and cached[1] in ('photo', 'photo_album', 'video'):
        file_id, kind = cached
        try:
            if kind == "photo":
                await send(lambda: msg.reply_photo(photo=file_id, caption=caption('photo'), parse_mode='Markdown'), 'reenvio foto')
            elif kind == "photo_album":
                await send(lambda: msg.reply_media_group(
                    media=[InputMediaPhoto(media=fid, caption=caption('photo', len(file_id)) if i == 0 else None,
                                           parse_mode='Markdown') for i, fid in enumerate(file_id)]), 'reenvio álbum')
            else:
                await send(lambda: msg.reply_video(video=file_id, supports_streaming=True,
                                                   caption=caption('video'), parse_mode='Markdown'),
                           'reenvio vídeo')
            return True
        except Exception as e:
            logger.warning("Reenvio pelo cache falhou: %s", e)
            if _erro_ambiguo_cache(e):
                return True


    # A extração nativa identifica fotos e carrosséis sem repetir o yt-dlp.
    if platform(url) in ("instagram", "facebook", "x", "tiktok", "threads"):
        return False

    cookiefile = None
    for p in (os.path.join(BASE, "cookies.txt"),
              os.path.normpath(os.path.join(BASE, "..", "cookies.txt"))):
        if os.path.isfile(p):
            cookiefile = p
            break

    direct = await get_direct_url(url, cookiefile)
    if not direct:
        return False
    if _looks_like_image(direct):
        try:
            sent = await send(lambda: msg.reply_photo(photo=direct), 'envio foto')
            try:
                if getattr(sent, 'photo', None):
                    await asyncio.to_thread(set_cached, url, sent.photo[-1].file_id, 'photo')
            except Exception:
                pass
            return True
        except Exception as e:
            logger.warning("Envio direto de foto falhou: %s", e)
            return False
    try:
        await msg.chat.send_action("upload_video")
    except Exception:
        pass
    try:
        sent = await send(lambda: msg.reply_video(
            video=direct, supports_streaming=True,
            parse_mode=ParseMode.HTML), 'envio vídeo')
        try:
            vid = sent.video.file_id if getattr(sent, "video", None) else None
            if vid:
                await asyncio.to_thread(set_cached, url, vid, "video")
        except Exception:
            pass
        return True
    except Exception as e:
        logger.warning("Envio direto de vídeo falhou: %s", e)
        return False
