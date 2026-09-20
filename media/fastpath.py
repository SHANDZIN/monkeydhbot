"""Fast path: evita baixar com yt-dlp.

Estratégia, nesta ordem:
1. cache persistente url -> file_id (48h). Segundo envio do mesmo link
   vira instantâneo, sem download.
2. URL direta de CDN passada ao Telegram (send_video(video=url)).
   O servidor do Telegram baixa do CDN — o bot não gasta banda/CPU.
   - TikTok: API pública TikWM.
   - Demais: yt-dlp com download=False só para extrair a URL direta.
3. Fallback: retorna False e o caller usa a fila lenta (yt-dlp download).
"""
import asyncio
import json
import os
import sqlite3
import time
from urllib.parse import urlparse

import httpx
import yt_dlp

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "media_cache.db")
CACHE_TTL = 48 * 3600


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cache "
        "(url TEXT PRIMARY KEY, file_id TEXT, kind TEXT, ts REAL)"
    )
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
        return file_id, kind
    except Exception:
        return None


def set_cached(url, file_id, kind="video"):
    try:
        if kind == 'photo_album':
            file_id = json.dumps(file_id)
        conn = _db()
        try:
            # limpa expirados junto
            conn.execute("DELETE FROM cache WHERE ts < ?", (time.time() - CACHE_TTL,))
            conn.execute(
                "INSERT INTO cache (url, file_id, kind, ts) VALUES (?,?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET file_id=excluded.file_id, "
                "kind=excluded.kind, ts=excluded.ts",
                (url, file_id, kind, time.time()),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def get_cached_kind(url, kind):
    """file_id do cache só se o kind bater (audio vs video)."""
    row = get_cached(url)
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
        "nocheckcertificate": True,
        "geo_bypass": True,
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "extractor_args": {
            "youtube": {"player_client": ["android", "web", "mweb"]}
        },
    }
    if cookiefile and os.path.exists(cookiefile):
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
    fmts = info.get("formats") or []
    # Se há lista de formatos, EXIGE mp4 progressivo com áudio.
    # Retornar URL video-only (vcodec sem acodec) = vídeo mudo no Telegram.
    if fmts:
        best = None
        for f in fmts:
            u = f.get("url", "")
            if not u.startswith("http") or ".m3u8" in u:
                continue
            if f.get("vcodec") in (None, "none"):
                continue
            if f.get("acodec") in (None, "none"):
                continue  # sem áudio — pula
            score = (f.get("ext") == "mp4", f.get("height") or 0)
            if best is None or score > best[0]:
                best = (score, u)
        if best:
            return best[1]
        return None  # só tem DASH separado → deixa p/ o worker lento (merge ffmpeg)
    # sem lista de formatos: usa url direta
    direct = info.get("url") or ""
    if direct.startswith("http") and ".m3u8" not in direct:
        return direct
    # playlist curta (carrossel): pega primeiro item progressivo com áudio
    entries = info.get("entries")
    if entries:
        for e in entries:
            if not e:
                continue
            efmts = e.get("formats") or []
            if efmts:
                ebest = None
                for f in efmts:
                    u = f.get("url", "")
                    if not u.startswith("http") or ".m3u8" in u:
                        continue
                    if f.get("vcodec") in (None, "none"):
                        continue
                    if f.get("acodec") in (None, "none"):
                        continue
                    score = (f.get("ext") == "mp4", f.get("height") or 0)
                    if ebest is None or score > ebest[0]:
                        ebest = (score, u)
                if ebest:
                    return ebest[1]
                continue
            if (e.get("url") or "").startswith("http"):
                return e.get("url")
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
    # Anônimo primeiro (sessão logada vive recusada); com cookies depois.
    # Instagram nunca usa cookies (só YouTube).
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
            from media.downloader import is_instagram_url
            if is_instagram_url(url):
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
    from telegram import InputMediaPhoto
    from telegram.constants import ParseMode
    from media.downloader import send_with_retry

    async def send(factory, what):
        return await send_with_retry(factory, msg.chat_id, what)

    cached = get_cached(url)
    if cached and cached[1] in ('photo', 'photo_album', 'video'):
        file_id, kind = cached
        try:
            if kind == "photo":
                await send(lambda: msg.reply_photo(photo=file_id), 'reenvio foto')
            elif kind == "photo_album":
                await send(lambda: msg.reply_media_group(
                    media=[InputMediaPhoto(media=fid) for fid in file_id]), 'reenvio álbum')
            else:
                await send(lambda: msg.reply_video(video=file_id, supports_streaming=True),
                           'reenvio vídeo')
            return True
        except Exception:
            pass

    # og:image também é a capa de um vídeo. Fotos sem URL direta seguem
    # para o worker, que só usa esse fallback após identificar um post de fotos.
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
                    set_cached(url, sent.photo[-1].file_id, 'photo')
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
                set_cached(url, vid, "video")
        except Exception:
            pass
        return True
    except Exception:
        return False
