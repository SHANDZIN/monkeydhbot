"""Cache de mídia e envio direto, com fallback para a fila de downloads."""
import asyncio
import json
import os
import sqlite3
import time
from urllib.parse import urlparse

import httpx
import yt_dlp
from settings import telegram_api_config

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "media_cache.db")
CACHE_TTL = 48 * 3600
USE_LOCAL_API, _, _ = telegram_api_config()


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=0.25)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cache "
            "(url TEXT PRIMARY KEY, file_id TEXT, kind TEXT, ts REAL)"
        )
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def get_cached(url):
    try:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT file_id, kind, ts FROM cache WHERE url=?", (url,)
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        file_id, kind, ts = row
        if time.time() - (ts or 0) > CACHE_TTL:
            return None
        if kind == 'photo_album':
            file_id = json.loads(file_id)
            if (not isinstance(file_id, list) or not 2 <= len(file_id) <= 10
                    or not all(isinstance(fid, str) and fid for fid in file_id)):
                return None
        if kind == 'media_album':
            file_id = json.loads(file_id)
            if (not isinstance(file_id, list) or not 1 <= len(file_id) <= 50
                    or not all(isinstance(item, list) and len(item) == 2
                               and item[0] in ('photo', 'video')
                               and isinstance(item[1], str) and item[1] for item in file_id)):
                return None
        return file_id, kind
    except Exception:
        return None


def _cache_key(url, kind, resolution=None):
    if kind.startswith('book_'):
        return json.dumps([url, kind])
    if kind == 'social_title':
        return json.dumps([url, kind])
    if kind == 'media_album':
        return json.dumps([url, kind, 'local' if USE_LOCAL_API else 'cloud', 'v1'])
    if kind == "audio":
        # Invalida o cache quando o formato ou a qualidade do áudio muda.
        return json.dumps([url, kind, "mp3-vbr0-v1"])
    if kind == "video":
        policy = "original-v1" if USE_LOCAL_API else "cloud-v1"
        from media.social import platform
        if platform(url) in ('instagram', 'facebook', 'x', 'tiktok'):
            policy += '-social-v2'  # Exige carrosséis completos.
        return json.dumps([url, kind, str(resolution) if resolution is not None else None, policy])
    return url


def set_cached(url, file_id, kind="video", resolution=None, *, title=None):
    title_key = _cache_key(url, 'social_title')
    url = _cache_key(url, kind, resolution)
    try:
        if kind in ('photo_album', 'media_album'):
            file_id = json.dumps(file_id)
        conn = _db()
        try:

            conn.execute("DELETE FROM cache WHERE ts < ?", (time.time() - CACHE_TTL,))
            conn.execute(
                "INSERT INTO cache (url, file_id, kind, ts) VALUES (?,?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET file_id=excluded.file_id, "
                "kind=excluded.kind, ts=excluded.ts",
                (url, file_id, kind, time.time()),
            )
            if title is not None:
                conn.execute('INSERT OR REPLACE INTO cache (url, file_id, kind, ts) VALUES (?,?,?,?)',
                             (title_key, str(title)[:200], 'social_title', time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def get_cached_kind(url, kind, resolution=None):
    """Separa áudio MP3 atual, vídeo e resolução."""
    key = _cache_key(url, kind, resolution)
    row = get_cached(key)
    if row and row[1] == kind:
        return row[0]
    return None


async def _tikwm_play(url):
    """Retorna mp4 direto via TikWM (rápido, sem yt-dlp)."""
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                "https://tikwm.com/api/", data={"url": url}
            )
            r.raise_for_status()
            data = r.json().get("data") or {}
            play = data.get("play") or ""
            if play and play.startswith("http"):
                return play
    except Exception:
        pass
    return None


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
    try:
        from media.downloader import impersonate_opt
        opts.update(impersonate_opt())
    except Exception:
        pass
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        return None
    if info.get("entries") is not None:
        return None  # O envio completo de álbuns fica com o downloader.
    fmts = info.get("formats") or []


    if fmts:
        best = None
        for f in fmts:
            u = f.get("url", "")
            if not u.startswith("http") or ".m3u8" in u:
                continue
            if f.get("vcodec") in (None, "none"):
                continue
            if f.get("acodec") in (None, "none"):
                continue
            score = (f.get("ext") == "mp4", f.get("height") or 0)
            if best is None or score > best[0]:
                best = (score, u)
        if best:
            return best[1]
        return None

    direct = info.get("url") or ""
    # Não envia URLs de páginas/playlist como se fossem um arquivo de vídeo.
    known_media = (info.get("ext") in ("mp4", "webm", "mov", "jpg", "jpeg", "png", "webp")
                   or info.get("vcodec") not in (None, "none") or _looks_like_image(direct))
    if known_media and direct.startswith("http") and ".m3u8" not in direct:
        return direct

    return None


async def get_direct_url(url, cookiefile=None):
    try:
        host = (urlparse(url).hostname or '').lower()
    except Exception:
        host = ''
    if host == 'tiktok.com' or host.endswith('.tiktok.com'):
        play = await _tikwm_play(url)
        if play:
            return play
    loop = asyncio.get_running_loop()


    try:
        direct = await asyncio.wait_for(
            loop.run_in_executor(None, _extract_direct_sync, url, None),
            timeout=25,
        )
        if direct:
            return direct
    except Exception:
        pass
    if cookiefile:
        try:
            from media.downloader import is_youtube_url
            if not is_youtube_url(url):
                return None
        except Exception:
            pass
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(None, _extract_direct_sync, url, cookiefile),
                timeout=25,
            )
        except Exception:
            return None
    return None


def _looks_like_image(u):
    try:
        path = (urlparse(u).path or '').lower()
        return path.endswith(('.jpg', '.jpeg', '.png', '.webp'))
    except Exception:
        return False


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
        return (get_cached(url), get_cached_kind(url, 'media_album'), get_cached_kind(url, 'video'),
                get_cached_kind(url, 'social_title'))

    cached, album, video_id, title = await asyncio.to_thread(read_cache)
    if not title and platform(url) in ('instagram', 'facebook', 'x', 'tiktok'):
        return False

    def caption(kind, count=1):
        label = ('Foto' if count == 1 else 'Fotos') if kind == 'photo' else (
            ('Vídeo' if count == 1 else 'Vídeos') if kind == 'video' else 'Álbum de fotos e vídeos')
        return f'✅ **{md_esc(title or label)}**\n⏱️ ⬇️ 0s'

    if album:
        try:
            for offset in range(0, len(album), 10):
                batch = album[offset:offset + 10]
                if len(batch) == 1:
                    kind, fid = batch[0]
                    if kind == 'photo':
                        await send(lambda fid=fid: msg.reply_photo(photo=fid, caption=caption('photo'), parse_mode='Markdown'), 'reenvio foto')
                    else:
                        await send(lambda fid=fid: msg.reply_video(video=fid, supports_streaming=True,
                                                                  caption=caption('video'), parse_mode='Markdown'), 'reenvio vídeo')
                else:
                    kinds = {kind for kind, _ in album}
                    album_kind = next(iter(kinds)) if len(kinds) == 1 else 'mixed'
                    media = []
                    for i, (kind, fid) in enumerate(batch):
                        kw = dict(media=fid, caption=caption(album_kind, len(album)) if i == 0 else None,
                                  parse_mode='Markdown')
                        media.append(InputMediaPhoto(**kw) if kind == 'photo' else
                                     InputMediaVideo(**kw, supports_streaming=True))
                    await send(lambda media=media: msg.reply_media_group(media=media), 'reenvio álbum')
            return True
        except Exception:
            if offset:
                # Parte já foi enviada. Não repetir todo o post pela fila.
                await msg.reply_text('⚠️ Não consegui reenviar o restante do álbum. Tente novamente mais tarde.')
                return True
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
        except Exception:
            pass


    # A extração nativa identifica fotos e carrosséis sem repetir o yt-dlp.
    if platform(url) in ("instagram", "facebook", "x", "tiktok"):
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
        except Exception:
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
    except Exception:
        return False
