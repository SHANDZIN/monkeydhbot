"""Fast path inspirado no bot Go (reference/): evita baixar com yt-dlp.

Estratégia, nesta ordem:
1. cache persistente url -> file_id (igual ao media-cache do Go, 48h).
   Segundo envio do mesmo link vira instantâneo, sem download.
2. URL direta de CDN passada ao Telegram (send_video(video=url)).
   O servidor do Telegram baixa do CDN — o bot não gasta banda/CPU.
   - TikTok: API pública TikWM (mesma ideia do tiktok.go do Go).
   - Demais: yt-dlp com download=False só para extrair a URL direta.
3. Fallback: retorna False e o caller usa a fila lenta (yt-dlp download).
"""
import asyncio
import os
import sqlite3
import time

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
        return file_id, kind
    except Exception:
        return None


def set_cached(url, file_id, kind="video"):
    try:
        conn = _db()
        try:
            # limpa expirados junto (o get só ignorava, mas nunca apagava)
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


def _precheck_sync(url, res, max_mb, cookiefile=None):
    """Estima se o vídeo cabe (direto ou via compressão). (ok, size_mb)."""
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
    }
    if cookiefile and os.path.exists(cookiefile):
        opts["cookiefile"] = cookiefile
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        return True, 0.0
    try:
        res_int = int(res or 720)
    except (ValueError, TypeError):
        res_int = 720
    best_mb, best_h = 0.0, 0
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none"):
            continue
        h = f.get("height") or 0
        if h > res_int:
            continue
        sz = f.get("filesize") or f.get("filesize_approx") or 0
        # prefere progressivo com áudio (igual ao worker)
        bonus = 1.15 if f.get("acodec") not in (None, "none") else 1.0
        mb = sz / (1024 * 1024) * bonus
        if h >= best_h and mb > best_mb:
            best_mb, best_h = mb, h
    if best_mb <= max_mb:
        return True, best_mb
    # maior que o limite: só passa se a compressão aceitar
    try:
        dur = float(info.get("duration") or 0)
    except (ValueError, TypeError):
        dur = 0
    if dur > 0 and int((max_mb - 3) * 8192 / dur - 128) >= 900:
        return True, best_mb
    return False, best_mb


async def precheck_video(url, res, max_mb, cookiefile=None):
    """Fail-open: se não der p/ estimar, deixa enfileirar."""
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, _precheck_sync, url, res, max_mb, cookiefile),
            timeout=20,
        )
    except Exception:
        return True, 0.0


async def _tikwm_play(url):
    """Retorna mp4 direto via TikWM (rápido, sem yt-dlp)."""
    try:
        # timeout com folga p/ wifi instável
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
                continue  # este item só tem DASH → tenta próximo
            if (e.get("url") or "").startswith("http"):
                return e.get("url")
    return None


async def get_direct_url(url, cookiefile=None):
    if "tiktok.com" in url or "vt.tiktok" in url or "vm.tiktok" in url:
        play = await _tikwm_play(url)
        if play:
            return play
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, _extract_direct_sync, url, cookiefile),
            timeout=25,
        )
    except Exception:
        return None


async def try_fast_send(msg, url):
    """Tenta enviar sem baixar. Retorna True se resolveu (cache ou URL direta)."""
    from telegram.constants import ParseMode

    cached = get_cached(url)
    if cached:
        file_id, kind = cached
        try:
            if kind == "photo":
                await msg.reply_photo(photo=file_id)
            else:
                await msg.reply_video(video=file_id, supports_streaming=True)
            return True
        except Exception:
            pass  # file_id expirado — segue p/ direct

    cookiefile = None
    for p in (os.path.join(BASE, "cookies.txt"),
              os.path.normpath(os.path.join(BASE, "..", "cookies.txt"))):
        if os.path.isfile(p):
            cookiefile = p
            break

    direct = await get_direct_url(url, cookiefile)
    if not direct:
        return False
    try:
        await msg.chat.send_action("upload_video")
    except Exception:
        pass
    try:
        sent = await msg.reply_video(
            video=direct, supports_streaming=True,
            parse_mode=ParseMode.HTML,
        )
        try:
            vid = sent.video.file_id if getattr(sent, "video", None) else None
            if vid:
                set_cached(url, vid, "video")
        except Exception:
            pass
        return True
    except Exception:
        return False
