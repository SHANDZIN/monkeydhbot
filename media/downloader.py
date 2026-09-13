import os
import re
import html
import time
import shutil
import asyncio
import functools
import httpx
import tempfile
import yt_dlp
import subprocess
import threading as _th
import concurrent.futures
from asyncio import Queue

def _int_env(key, default):
    try:
        return max(1, int(os.getenv(key, default)))
    except (ValueError, TypeError):
        return default


# Branch Oracle Ampere A1 (4 OCPU ARM / 24GB): sem perfis, defaults fixos altos.
# Ajuste fino via .env: DL_THREADS / DL_WORKERS / DL_FRAGMENTS / ARIA_SPLIT.
MAX_WORKERS = _int_env("DL_THREADS", 16)
N_DL_WORKERS = _int_env("DL_WORKERS", 4)
N_FRAGMENTS = _int_env("DL_FRAGMENTS", 8)
ARIA_SPLIT = _int_env("ARIA_SPLIT", 16)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def find_cookies():
    for p in (os.path.join(BASE_DIR, "cookies.txt"),
              os.path.normpath(os.path.join(BASE_DIR, "..", "cookies.txt"))):
        if os.path.isfile(p):
            return p
    return os.path.join(BASE_DIR, "cookies.txt")


pool_dl = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS)
pool_busca = concurrent.futures.ThreadPoolExecutor(max_workers=4)
download_queue = Queue()
active_downloads = set()
cancel_tokens = {}

user_flood_map = {}
FLOOD_THRESHOLD = 7
MAX_BURST = 2

USE_LOCAL_API = os.getenv("USE_LOCAL_API", "false").lower() == "true"
MAX_UPLOAD_MB = 1900 if USE_LOCAL_API else 48


# Rate limit de envio: evita 429 com workers paralelos.

_SEND_INTERVAL = 0.2  # 200ms por chat
_send_lock = _th.Lock()
_next_allowed_by_chat = {}
_flood_wait_until = 0.0


def parse_flood_wait(err) -> int:
    """Extrai 'retry after N' de erro 429. Retorna 0 se não for flood."""
    try:
        msg = str(err).lower()
    except Exception:
        return 0
    if "too many requests" not in msg and "flood" not in msg:
        return 0
    m = re.search(r"retry after (\d+)", msg)
    return int(m.group(1)) if m else 5


def handle_flood_wait(seconds: int):
    global _flood_wait_until
    with _send_lock:
        _flood_wait_until = max(
            _flood_wait_until, time.time() + max(1, seconds) + 2
        )
    print(f"⚠️ flood wait: pausando envios por ~{seconds + 2}s")


async def wait_for_send_slot(chat_id):
    """Pacing por chat + espera global de flood (não-bloqueante p/ o loop)."""
    now = time.time()
    with _send_lock:
        wait_until = _flood_wait_until
        slot = _next_allowed_by_chat.get(chat_id, 0.0)
        send_at = max(now, wait_until, slot)
        _next_allowed_by_chat[chat_id] = send_at + _SEND_INTERVAL
        if len(_next_allowed_by_chat) > 2000:
            _next_allowed_by_chat.clear()
    delay = send_at - now
    if delay > 0:
        await asyncio.sleep(delay)


_TRANSIENT_HINTS = (
    "eof", "connection reset", "broken pipe", "timeout",
    "deadline exceeded", "connection refused", "unexpected eof",
    "timed out", "temporary failure",
)


def _is_transient(err) -> bool:
    try:
        msg = str(err).lower()
    except Exception:
        return False
    return any(h in msg for h in _TRANSIENT_HINTS)


# Indicador "enviando vídeo...": a action expira em ~5s, o loop renova até o fim.
async def _chat_action_loop(bot, chat_id, action):
    try:
        while True:
            try:
                await bot.send_chat_action(chat_id=chat_id, action=action)
            except Exception:
                pass
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        pass


def _silence_task(t):
    try:
        if not t.cancelled():
            t.exception()
    except Exception:
        pass


def start_chat_action(bot, chat_id, action):
    """Liga o indicador e retorna um stop() (chamar em todo exit path)."""
    try:
        task = asyncio.get_running_loop().create_task(
            _chat_action_loop(bot, chat_id, action))
        task.add_done_callback(_silence_task)

        def _stop():
            try:
                task.cancel()
            except Exception:
                pass
        return _stop
    except Exception:
        return lambda: None


async def send_with_retry(coro_factory, chat_id, what="envio", retries=3):
    """Executa coro_factory() com pacing, retry em flood-wait e rede instável.

    coro_factory é um callable sem args que retorna o coroutine do send.
    Retorna o Message enviado ou levanta a última exceção.
    """
    last = None
    for attempt in range(retries + 1):
        await wait_for_send_slot(chat_id)
        try:
            return await coro_factory()
        except Exception as e:
            last = e
            wait = parse_flood_wait(e)
            if wait:
                handle_flood_wait(wait)
                continue  # flood não consome tentativa
            if attempt < retries and _is_transient(e):
                backoff = 2 ** attempt
                print(f"⚠️ {what} falhou (rede), retry em {backoff}s: {str(e)[:120]}")
                await asyncio.sleep(backoff)
                continue
            raise
    raise last


async def cookies_doc_handler(update, context):
    """Restore reverso: recebe cookies.txt no PV e ativa na hora.

    Só documento .txt no privado (e só o dono: OWNER_ID ou ADMIN_ID no .env).
    Valida formato Netscape + conta cookies do youtube, rotaciona o
    antigo p/ .bak e limpa o cache do cookies_status().
    """
    msg = update.message
    if not msg or not msg.document:
        return
    try:
        owner = int(os.getenv("OWNER_ID") or os.getenv("ADMIN_ID") or 0)
    except (ValueError, TypeError):
        owner = 0
    if not owner or update.effective_user.id != owner:
        await msg.reply_text("🔒 Somente o dono pode atualizar o cookies.txt (OWNER_ID no .env).")
        return
    doc = msg.document
    if not (doc.file_name or "").lower().endswith(".txt"):
        return  # silencioso: não é cookies

    status = await msg.reply_text("🍪 Validando cookies...")
    try:
        tg = await context.bot.get_file(doc.file_id)
        raw = bytes(await tg.download_as_bytearray())
        if len(raw) > 2 * 1024 * 1024:
            await status.edit_text("❌ Grande demais para cookies.txt.")
            return

        import http.cookiejar as cookiejar
        import tempfile as _tf
        with _tf.NamedTemporaryFile(delete=False, suffix=".txt") as tf:
            tf.write(raw)
            tmpp = tf.name
        try:
            jar = cookiejar.MozillaCookieJar(tmpp)
            jar.load(ignore_discard=True, ignore_expires=True)
            all_c = list(jar)
        finally:
            try:
                os.unlink(tmpp)
            except Exception:
                pass
        if not all_c:
            await status.edit_text(
                "❌ Arquivo sem cookies. Exporte logado no youtube.com "
                "(extensão 'Get cookies.txt LOCALLY').")
            return
        yt = sum(1 for c in all_c if 'youtube' in (c.domain or ''))

        dest = find_cookies()
        if os.path.exists(dest):
            os.replace(dest, dest + f".bak.{int(time.time())}")
            baks = sorted(
                f for f in os.listdir(os.path.dirname(dest) or ".")
                if f.startswith(os.path.basename(dest) + ".bak."))
            for old in baks[:-2]:
                try:
                    os.unlink(os.path.join(os.path.dirname(dest) or ".", old))
                except Exception:
                    pass
        with open(dest, "wb") as f:
            f.write(raw)
        _cookies_cache.clear()
        warn = "" if yt else "\n⚠️ NENHUM cookie do youtube — exporte com youtube.com aberto e logado."
        await status.edit_text(
            f"✅ cookies.txt ativo ({len(all_c)} cookies, {yt} do youtube).{warn}\n"
            f"Vale na hora, sem reiniciar.")
    except Exception as e:
        await status.edit_text(
            f"❌ Cookies inválidos (`{str(e)[:120]}`). Precisa ser Netscape, não JSON.")


def truncate_caption(text, limit=1024):
    """Corta legenda no limite do Telegram sem quebrar palavra."""
    if not text or len(text) <= limit:
        return text or ""
    cut = (text[:limit - 3] + "...")
    return cut


def resize_thumb_file(path, max_side=320, max_kb=190):
    """Redimensiona thumb p/ spec do Telegram (JPEG ≤320px). Retorna path ou None."""
    try:
        from PIL import Image
        img = Image.open(path)
        img.thumbnail((max_side, max_side))
        if img.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", img.size, (0, 0, 0))
            bg.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
            img = bg
        img.save(path, "JPEG", quality=85)
        if os.path.getsize(path) > max_kb * 1024:
            img.save(path, "JPEG", quality=60)
        return path
    except Exception as e:
        print(f"⚠️ thumb resize falhou: {str(e)[:100]}")
        return path  # tenta original mesmo assim


def has_aria2c() -> bool:
    return _has_cmd("aria2c")


def has_ffmpeg() -> bool:
    return _has_cmd("ffmpeg")


@functools.lru_cache(maxsize=8)
def _has_cmd(nome: str) -> bool:
    return shutil.which(nome) is not None


_cookies_cache = {}


def cookies_status() -> str:
    found = find_cookies()
    try:
        st = os.stat(found)
        key = (found, st.st_mtime, st.st_size)
    except OSError:
        return "ausente — bot vai sem login (YouTube limita qualidade)"
    if key in _cookies_cache:
        return _cookies_cache[key]
    try:
        import http.cookiejar as cookiejar
        jar = cookiejar.MozillaCookieJar(found)
        jar.load(ignore_discard=True, ignore_expires=True)
        all_c = list(jar)
        yt = sum(1 for c in all_c if 'youtube' in (c.domain or ''))
        if not all_c:
            res = "vazio (0 cookies) — exporte de novo logado no youtube.com"
        elif yt == 0:
            res = f"{len(all_c)} cookies mas NENHUM do youtube — exporte com youtube.com aberto e logado"
        else:
            res = f"OK ({len(all_c)} cookies, {yt} do youtube)"
    except Exception as e:
        res = f"inválido ({str(e)[:100]}) — precisa ser Netscape (extensão 'Get cookies.txt LOCALLY'), não JSON"
    _cookies_cache.clear()
    _cookies_cache[key] = res
    return res


def _tmp_base():
    """Diretório-pai p/ downloads temporários: RAM (/dev/shm, ~12GB na VM).
    tmpfs é mais rápido que SSD p/ ffmpeg e poupa o disco."""
    env = (os.getenv("BOT_TMPDIR") or "").strip()
    if env:
        try:
            os.makedirs(env, exist_ok=True)
            return env
        except Exception:
            pass
    for cand in ("/dev/shm/bot-tmp", "/run/user/1000/bot-tmp"):
        try:
            os.makedirs(cand, exist_ok=True)
            if os.access(cand, os.W_OK):
                return cand
        except Exception:
            continue
    return None


_TMP_BASE = _tmp_base()


def base_ydl_opts(extra=None) -> dict:
    opts = {
        'quiet': True,
        'no_warnings': True,
        'nocheckcertificate': True,
        'geo_bypass': True,
        'noplaylist': True,
        'retries': 3,
        'socket_timeout': 20,
        'noprogress': True,
        'concurrent_fragment_downloads': N_FRAGMENTS,
        'buffersize': 4 * 1024 * 1024,
        # VPS Oracle: IPv6 de datacenter vive com rota quebrada/lenta e trava
        # o download em stall; força IPv4. Chunks de 10MB mitigam o throttle
        # do YouTube no downloader nativo (quando o aria2c não assume).
        'force_ipv4': True,
        'http_chunk_size': 10 * 1024 * 1024,
        'user_agent': 'Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36',
        # Deno resolve o challenge EJS do YouTube melhor que o Node;
        # node fica de fallback. (Forçar só node quebrava vídeos com challenge novo.)
        'js_runtimes': {'deno': {}, 'node': {}},
        'extractor_args': {'youtube': {'player_client': ['android', 'web', 'mweb', 'web_embedded']}},
    }
    if os.path.exists(cp := find_cookies()):
        opts['cookiefile'] = cp
    if extra:
        opts.update(extra)
    return opts


def safe_file_name(name):
    return re.sub(r'[\\/*?:"<>|]', "", name).strip()


def md_esc(t):
    return re.sub(r'([\\_*`\[])', r'\\\1', t or '')


def txt(t):
    return html.unescape(t or '')


def probe_dims(path):
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=width,height', '-of', 'csv=p=0', path],
            capture_output=True, text=True, timeout=30,
        )
        w, h = r.stdout.strip().split(',')[:2]
        return int(w), int(h)
    except Exception:
        return 0, 0


class DownloadProgressBar:
    def __init__(self, loop, message):
        self.loop = loop
        self.message = message
        self.last_update = 0
        self.start = time.time()

    def __call__(self, d):
        status = d.get('status')
        now = time.time()
        if now - self.last_update < 3.0 and status == 'downloading':
            return

        text = None
        if status == 'downloading':
            downloaded = d.get('downloaded_bytes', 0) or 0
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            speed = d.get('speed') or 0
            eta = d.get('eta')
            frag_i = d.get('fragment_index')
            frag_n = d.get('fragment_count')

            mb_down = downloaded / (1024 * 1024)
            if total > 0:
                percent = downloaded / total * 100
                bar = '█' * int(percent / 10) + '░' * (10 - int(percent / 10))
                text = f"🚀 **Baixando...**\n`[{bar}] {percent:.1f}%` ({mb_down:.1f}MB)"
            elif frag_i and frag_n:
                percent = frag_i / frag_n * 100
                bar = '█' * int(percent / 10) + '░' * (10 - int(percent / 10))
                text = f"🚀 **Baixando...**\n`[{bar}] parte {frag_i}/{frag_n}` ({mb_down:.1f}MB)"
            else:
                text = f"🚀 **Baixando...** `{mb_down:.1f}MB`"
            if speed:
                text += f"\n⚡ `{speed / (1024*1024):.1f} MB/s`"
                if eta:
                    text += f" • ⏳ `{int(eta)}s`"
            self.last_update = now
            asyncio.run_coroutine_threadsafe(self.safe_edit(text), self.loop)
        elif status == 'finished':
            self.last_update = now
            asyncio.run_coroutine_threadsafe(
                self.safe_edit("🔧 **Finalizando...** (convertendo/enviando)"), self.loop
            )

    async def safe_edit(self, text):
        try:
            try:
                await self.message.edit_caption(text, parse_mode='Markdown')
            except Exception:
                await self.message.edit_text(text, parse_mode='Markdown')
        except Exception:
            pass


async def edit_status(msg, text, parse_mode='Markdown'):
    try:
        try:
            await msg.edit_caption(text, parse_mode=parse_mode)
        except Exception:
            await msg.edit_text(text, parse_mode=parse_mode)
    except Exception:
        pass


async def _marca_tempo(m, t0, t_dl):
    try:
        up = time.time() - t0 - t_dl
        await m.edit_caption((m.caption or "") + f" • ⬆️ {up:.0f}s", parse_mode='Markdown')
    except Exception:
        pass


@functools.lru_cache(maxsize=8)
def _tem_encoder(nome):
    try:
        r = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'],
                           capture_output=True, text=True, timeout=15)
        return nome in r.stdout
    except Exception:
        return False


async def _comprimir(final_path, tmpdir, duracao):
    saida = os.path.join(tmpdir, "compactado.mp4")
    orc_mb = MAX_UPLOAD_MB - 3
    if duracao and duracao > 0:
        vkbps = int(orc_mb * 8192 / duracao - 128)
        if vkbps < 900:
            print(f"🗜️ compressão recusada: {vkbps}kbps ficaria ruim p/ {duracao:.0f}s")
            return None
    else:
        vkbps = 1500
    cands = []
    if _tem_encoder('h264_nvenc'):
        cands.append(['-c:v', 'h264_nvenc', '-preset', 'p4', '-b:v', f'{vkbps}k',
                      '-maxrate', f'{vkbps * 2}k', '-bufsize', f'{vkbps * 4}k'])
    cands.append(['-c:v', 'libx264', '-preset', 'veryfast', '-b:v', f'{vkbps}k',
                  '-maxrate', f'{vkbps * 2}k', '-bufsize', f'{vkbps * 4}k'])
    for cv in cands:
        cmd = ['ffmpeg', '-y', '-i', final_path] + cv + [
            '-movflags', '+faststart', '-c:a', 'aac', '-b:a', '128k', saida]
        try:
            await asyncio.to_thread(subprocess.run, cmd,
                                    check=True, capture_output=True, timeout=900)
            mb = os.path.getsize(saida) / (1024 * 1024) if os.path.exists(saida) else 0
            print(f"🗜️ comprimido ({cv[1]}): {mb:.1f}MB")
            if 0 < mb <= MAX_UPLOAD_MB:
                return saida
        except Exception as e:
            print(f"compressão falhou ({cv[1]}): {str(e)[:150]}")
    return None


def _first_entry(info):
    """Se o extract voltou playlist/carrossel, usa o 1º item útil."""
    if isinstance(info, dict) and info.get('entries'):
        for e in info['entries']:
            if e and (e.get('formats') or e.get('url')):
                return e
    return info


def _fmt_mb(f):
    try:
        sz = f.get('filesize') or f.get('filesize_approx') or 0
        return sz / (1024 * 1024)
    except Exception:
        return 0.0


def _pick_format(info, mode, cap_h, can_merge):
    """Escolhe o formato UMA vez a partir da lista (sem baixar).

    Retorna (format_spec, descricao, est_mb). Nunca retorna DASH só-vídeo
    (vídeo mudo): sem progressivo com áudio, vai de merge bv+ba.
    """
    fmts = info.get('formats') or []

    if mode == 'audio':
        # Só faixa de ÁUDIO real (exclui storyboard mhtml, que não tem som).
        cands = [f for f in fmts
                 if (f.get('vcodec') or 'none') == 'none'
                 and (f.get('acodec') or 'none') != 'none'
                 and (f.get('url') or '').startswith('http')
                 and (f.get('ext') or '') in ('m4a', 'webm', 'mp3', 'opus',
                                              'ogg', 'm4b', 'aac')]
        best = None
        for f in cands:
            score = (f.get('ext') == 'm4a', f.get('abr') or 0)
            if best is None or score > best[0]:
                best = (score, f)
        if best:
            f = best[1]
            return f.get('format_id'), f"áudio {f.get('ext')}", _fmt_mb(f)
        return 'bestaudio[ext=m4a]/bestaudio/best', 'áudio (fallback)', 0.0

    def _ok(f, need_audio):
        if (f.get('vcodec') or 'none') == 'none':
            return False
        if need_audio and (f.get('acodec') or 'none') == 'none':
            return False
        h = f.get('height') or 0
        if cap_h > 0 and h > cap_h:
            return False
        if '.m3u8' in (f.get('url') or ''):
            return False
        return bool((f.get('url') or '').startswith('http'))

    # 1) progressivo mp4 COM áudio (sem merge ffmpeg)
    prog = [f for f in fmts if _ok(f, True)]
    if prog:
        f = max(prog, key=lambda x: (x.get('ext') == 'mp4', x.get('height') or 0,
                                     x.get('tbr') or 0))
        return (f.get('format_id'),
                f"{f.get('format_id')} ({f.get('resolution') or '?'})",
                _fmt_mb(f))

    if not can_merge:
        spec = ('best[ext=mp4][acodec!=none]/best[acodec!=none]/best'
                + (f'[height<={cap_h}]' if cap_h > 0 else ''))
        return spec, 'progressivo (fallback)', 0.0

    # 2) merge: melhor vídeo-only + melhor áudio
    vids = [f for f in fmts if _ok(f, False)
            and (f.get('acodec') or 'none') == 'none']
    auds = [f for f in fmts
            if (f.get('vcodec') or 'none') == 'none'
            and (f.get('acodec') or 'none') != 'none'
            and (f.get('url') or '').startswith('http')
            and (f.get('ext') or '') != 'mhtml']
    if vids and auds:
        v = max(vids, key=lambda x: (x.get('ext') == 'mp4', x.get('height') or 0))
        a = max(auds, key=lambda x: (x.get('ext') == 'm4a', x.get('abr') or 0))
        return (f"{v.get('format_id')}+{a.get('format_id')}",
                f"merge {v.get('format_id')}+{a.get('format_id')}",
                _fmt_mb(v) + _fmt_mb(a))
    return 'bv*+ba/b', 'merge (fallback)', 0.0


def _generic_fallback(mode, cap_h, can_merge):
    """Spec genérico p/ 2ª chance se o format_id escolhido expirou."""
    if mode == 'audio':
        return 'bestaudio[ext=m4a]/bestaudio/best'
    if cap_h > 0:
        if can_merge:
            return (f'bv*[height<={cap_h}][ext=mp4]+ba[ext=m4a]/'
                    f'bv*[height<={cap_h}]+ba/b[height<={cap_h}]/b')
        return (f'best[height<={cap_h}][ext=mp4][acodec!=none]/'
                f'best[height<={cap_h}][acodec!=none]/best')
    if can_merge:
        return ('best[ext=mp4][acodec!=none]/best[acodec!=none]/best/'
                'bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b')
    return 'best[ext=mp4][acodec!=none]/best[acodec!=none]/best'


def _fits_budget(est_mb, duration, mode):
    """Cabe direto? Se não, a compressão aceitaria? (mesma regra do _comprimir)"""
    if est_mb <= MAX_UPLOAD_MB:
        return True
    if mode != 'video':
        return False
    try:
        dur = float(duration or 0)
    except (ValueError, TypeError):
        dur = 0
    return dur > 0 and int((MAX_UPLOAD_MB - 3) * 8192 / dur - 128) >= 900


def _id_youtube_ok(url):
    m = re.search(r'(?:youtube\.com/(?:watch\?[^ ]*?v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]+)', url or '')
    if not m:
        return None
    return len(m.group(1)) == 11


async def download_worker():
    while True:
        data = await download_queue.get()
        try:
            await process_download(*data)
        except Exception as e:
            print(f"Erro Worker YouTube: {e}")
        finally:
            active_downloads.discard(data[2])
            for t, e in list(cancel_tokens.items()):
                try:
                    if e['job'][2] == data[2]:
                        cancel_tokens.pop(t, None)
                except Exception:
                    pass
            download_queue.task_done()


async def process_download(update, context, url, status_msg, mode, resolution, title_hint):
    chat_id = update.effective_chat.id
    t0 = time.time()
    t_conv = 0.0

    if _id_youtube_ok(url) is False:
        await edit_status(status_msg, "❌ Link do YouTube incompleto (ID cortado). Copie o link inteiro.")
        return

    with tempfile.TemporaryDirectory(dir=_TMP_BASE) as tmpdir:
        loop = asyncio.get_running_loop()
        progress = DownloadProgressBar(loop, status_msg)
        stop_action = start_chat_action(
            context.bot, chat_id,
            "upload_video" if mode == "video" else "upload_document")

        can_merge = has_ffmpeg()
        if mode == 'audio':
            want_h, cap_h = 0, 0
        elif 'youtube.com' not in url and 'youtu.be' not in url:
            want_h, cap_h = 0, 0
        else:
            try:
                res_int = int(resolution) if resolution else 720
            except (ValueError, TypeError):
                res_int = 720
            want_h, cap_h = res_int, res_int
        no_ffmpeg_video = (not can_merge) and mode == 'video'

        async def _fail(last_err):
            msg = "❌ Falha no download."
            low = (last_err or "").lower()
            if "sign in" in low or "bot" in low or "login" in low or "cookies" in low:
                msg += "\n\n🍪 YouTube pediu login. Crie/atualize o arquivo `cookies.txt` (exporte do navegador logado) e tente de novo."
            elif "signature" in low or "challenge" in low or "reload" in low or "javascript" in low or "ejs" in low:
                msg += ("\nFalta o motor JavaScript do yt-dlp (challenge EJS do YouTube)."
                        "\nNa VM: instale o Deno (`curl -fsSL https://deno.land/install.sh | sudo DENO_INSTALL=/usr/local sh`) e reinicie o bot.")
            elif "private" in low or "unavailable" in low or "not available" in low:
                msg += "\nVídeo privado/indisponível ou sem formato liberado sem login. Teste com `cookies.txt`."
            elif "max-filesize" in low or "larger than" in low:
                msg += "\nÁudio grande demais (mix/show longo >60MB). Tente um vídeo mais curto."
            elif last_err:
                msg += f"\n`{last_err[:200]}`"
            try:
                await edit_status(status_msg, msg)
            except Exception:
                pass
            stop_action()

        # ÁUDIO = fase única: pula a extração prévia (poupa ~5s de challenge
        # EJS por música). Formato genérico m4a + teto de 60MB que aborta o
        # download antes de estourar o limite do Telegram (fail-fast sem a fase 1).
        # VÍDEO = duas fases (escolha de resolução + fail-fast de tamanho).
        last_err = ""
        info = None
        t_extract = 0.0
        spec = 'bestaudio[ext=m4a]/bestaudio/best'
        if mode == 'audio':
            print(f"📦 áudio direto (fase única) | url={url}")
        else:
            # FASE 1 — extrai metadados SEM baixar (1x).
            for attempt in (1, 2):
                try:
                    snapshot = dict(base_ydl_opts())
                    info = await loop.run_in_executor(
                        pool_dl,
                        lambda o=snapshot: yt_dlp.YoutubeDL(o).extract_info(url, download=False),
                    )
                    if info:
                        break
                except Exception as e:
                    last_err = str(e)[:500]
                    print(f"Extração falhou (tent. {attempt}): {last_err[:150]}")
                    await asyncio.sleep(2)

            if not info:
                await _fail(last_err)
                return

            t_extract = time.time() - t0

            info = _first_entry(info)
            try:
                _fmts = info.get('formats') or []
                _n_url = sum(1 for f in _fmts if (f.get('url') or '').startswith('http'))
                _n_aud = sum(1 for f in _fmts
                             if (f.get('vcodec') or 'none') == 'none'
                             and (f.get('acodec') or 'none') != 'none')
                print(f"🔎 formatos: {len(_fmts)} total, {_n_url} com URL, {_n_aud} faixas áudio | url={url}")
            except Exception:
                pass
            spec, desc, est_mb = _pick_format(info, mode, cap_h, can_merge)
            try:
                dur0 = float(info.get('duration') or 0)
            except (ValueError, TypeError):
                dur0 = 0
            print(f"📦 formato escolhido: {desc} ~{est_mb:.1f}MB p/ modo={mode} | url={url}")

            # Fail-fast ANTES de baixar.
            if est_mb > MAX_UPLOAD_MB and not _fits_budget(est_mb, dur0, mode):
                await edit_status(status_msg,
                    f"❌ Grande demais (~{est_mb:.0f}MB > {MAX_UPLOAD_MB}MB) mesmo comprimindo.")
                stop_action()
                return

        # FASE 2 — download único no formato já escolhido.
        ydl_opts = base_ydl_opts({
            'outtmpl': os.path.join(tmpdir, 'media.%(ext)s'),
            'progress_hooks': [progress],
            'merge_output_format': 'mp4',
            'format': spec,
        })
        if mode == 'audio':
            # teto que aborta mix longo antes de desperdiçar banda (sem fase 1)
            ydl_opts['max_filesize'] = 60 * 1024 * 1024

        if has_aria2c() and os.getenv("USE_ARIA2", "1") == "1":
            ydl_opts['external_downloader'] = 'aria2c'
            ydl_opts['external_downloader_args'] = ['--min-split-size=1M', f'--max-connection-per-server={ARIA_SPLIT}', f'--split={ARIA_SPLIT}']
        else:
            print("ℹ️ downloader nativo (USE_ARIA2=0 ou aria2c ausente).")

        downloaded = False
        dl_info = None
        for attempt in (1, 2):
            try:
                snapshot = dict(ydl_opts)
                dl_info = await loop.run_in_executor(
                    pool_dl,
                    lambda o=snapshot: yt_dlp.YoutubeDL(o).extract_info(url, download=True),
                )
                if dl_info:
                    downloaded = True
                    break
            except Exception as e:
                last_err = str(e)[:500]
                if 'requested format is not available' in last_err.lower() and attempt == 1:
                    ydl_opts['format'] = _generic_fallback(mode, cap_h, can_merge)
                    print(f"Format_id expirou, 2ª chance genérica: {ydl_opts['format']}")
                    continue
                print(f"Download falhou (tent. {attempt}): {last_err[:150]}")
                await asyncio.sleep(2)

        if not downloaded:
            await _fail(last_err)
            return

        if mode == 'audio' and info is None:
            # fase única: metadados (título, capa, uploader) vêm do próprio download
            info = _first_entry(dl_info)

        t_download = time.time() - t0 - t_extract
        print(f"⏱️ extração: {t_extract:.1f}s • download: {t_download:.1f}s • conversão: {t_conv:.1f}s | url={url}")

        title = (txt(info.get("title", title_hint)) if info else txt(title_hint)) or "media"
        try:
            _files = [(f, os.path.getsize(os.path.join(tmpdir, f)) / (1024*1024))
                      for f in os.listdir(tmpdir)
                      if os.path.isfile(os.path.join(tmpdir, f))]
            print(f"📁 tmpdir: {[(f, f'{s:.2f}MB') for f, s in _files]}")
        except Exception as e:
            print(f"⚠️ log pós-download falhou: {e}")
        temp_file = next((os.path.join(tmpdir, f) for f in os.listdir(tmpdir) if os.path.isfile(os.path.join(tmpdir, f))), None)
        if not temp_file:
            await edit_status(status_msg, "❌ Download vazio (nada foi baixado).")
            stop_action()
            return
        # Guarda contra formato lixo (ex. storyboard .mhtml enviado como áudio):
        # falha explícita em vez de mandar arquivo quebrado sem som.
        _bad_ext = os.path.splitext(temp_file)[1].lower() in (
            '.mhtml', '.html', '.json', '.txt', '.xml')
        _tiny_audio = (mode == 'audio'
                       and os.path.getsize(temp_file) < 50 * 1024)
        if _bad_ext or _tiny_audio:
            print(f"⚠️ download inválido descartado: {temp_file} "
                  f"({os.path.getsize(temp_file)} bytes)")
            await edit_status(status_msg,
                "❌ Download veio inválido (sem faixa de áudio). "
                "Tente novamente ou atualize o yt-dlp/cookies.")
            stop_action()
            return

        final_path = temp_file
        thumb_path = None

        real_w, real_h = (0, 0)

        if mode == 'audio':
            if has_ffmpeg():
                thumb_url = info.get("thumbnail") if info else None
                if thumb_url:
                    try:
                        t_path = os.path.join(tmpdir, "cover.jpg")
                        async with httpx.AsyncClient() as client:
                            r = await client.get(thumb_url, timeout=15)
                            r.raise_for_status()
                            with open(t_path, "wb") as f: f.write(r.content)
                        thumb_path = t_path
                    except Exception:
                        pass

                final_mp3 = os.path.join(tmpdir, f"{safe_file_name(title)[:80] or 'audio'}.mp3")
                nth = str(min(12, os.cpu_count() or 8))
                # libshine codifica MP3 ~3-5x mais rápido que o libmp3lame
                # (single-thread); lame fica de fallback se o ffmpeg não tiver shine.
                if _tem_encoder('libshine'):
                    acodec = ['-c:a', 'libshine', '-b:a', '128k']
                    codec_nome = 'shine'
                else:
                    acodec = ['-c:a', 'libmp3lame', '-q:a', '4']
                    codec_nome = 'lame'
                cmd = ['ffmpeg', '-y', '-threads', nth, '-i', temp_file]
                if thumb_path: cmd.extend(['-i', thumb_path, '-map', '0:a', '-map', '1:v', '-disposition:v', 'attached_pic'])
                cmd.extend(acodec + [final_mp3])

                t0_conv = time.time()
                try:
                    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
                    if os.path.exists(final_mp3): final_path = final_mp3
                except Exception as e:
                    print(f"ffmpeg falhou, enviando original: {e}")
                finally:
                    t_conv = time.time() - t0_conv
                    print(f"🎧 conversão mp3 ({codec_nome}): {t_conv:.1f}s")
            else:
                print("⚠️ ffmpeg não encontrado: enviando áudio sem converter para MP3.")

        size_mb = os.path.getsize(final_path) / (1024 * 1024)
        if size_mb > MAX_UPLOAD_MB:
            if mode != 'video':
                await edit_status(status_msg,
                    f"❌ Arquivo muito grande ({size_mb:.1f}MB > {MAX_UPLOAD_MB}MB)."
                )
                stop_action()
                return
            await edit_status(status_msg,
                f"📦 Arquivo grande ({size_mb:.1f}MB), comprimindo p/ caber...")
            try:
                dur = float((info.get("duration") if info else 0) or 0)
            except (ValueError, TypeError):
                dur = 0
            novo = await _comprimir(final_path, tmpdir, dur)
            if novo:
                final_path = novo
            else:
                await edit_status(status_msg,
                    f"❌ Arquivo muito grande ({size_mb:.1f}MB) mesmo comprimindo."
                )
                stop_action()
                return

        t_dl = time.time() - t0
        base = truncate_caption(f"✅ **{md_esc(title[:200])}**\n⏱️ ⬇️ {t_dl:.0f}s")
        if thumb_path and os.path.exists(thumb_path):
            resize_thumb_file(thumb_path)
        try:
            from telegram import InputFile

            if mode == 'audio':
                with open(final_path, "rb") as f:
                    data = f.read()
                thumb_data = None
                if thumb_path and os.path.exists(thumb_path):
                    try:
                        with open(thumb_path, "rb") as tf:
                            thumb_data = tf.read()
                    except Exception:
                        thumb_data = None

                def _send_audio():
                    # objetos novos a cada tentativa (retry consome o stream)
                    audio_in = InputFile(data, filename=os.path.basename(final_path))
                    th_in = InputFile(thumb_data, filename="thumb.jpg") if thumb_data else None
                    return context.bot.send_audio(
                        chat_id=chat_id, audio=audio_in, title=title[:100],
                        performer=(info.get("uploader") if info else None),
                        thumbnail=th_in,
                        caption=base,
                        parse_mode='Markdown',
                        write_timeout=300, read_timeout=300,
                    )

                m = await send_with_retry(_send_audio, chat_id, "envio áudio")
                await _marca_tempo(m, t0, t_dl)
            else:
                print(f"📤 enviando: {os.path.getsize(final_path)/(1024*1024):.2f}MB (real {real_w}x{real_h})")
                with open(final_path, "rb") as f:
                    data = f.read()

                def _send_video():
                    return context.bot.send_video(
                        chat_id=chat_id, video=data,
                        filename=f"{safe_file_name(title)[:80] or 'video'}.mp4",
                        caption=base,
                        supports_streaming=True,
                        parse_mode='Markdown',
                        write_timeout=600, read_timeout=600,
                    )

                m = await send_with_retry(_send_video, chat_id, "envio vídeo")
                await _marca_tempo(m, t0, t_dl)
            # alimenta o cache do fastpath: próx. vez é instantâneo
            try:
                from media.fastpath import set_cached
                if mode == 'audio' and getattr(m, 'audio', None):
                    set_cached(url, m.audio.file_id, 'audio')
                elif getattr(m, 'video', None):
                    set_cached(url, m.video.file_id, 'video')
            except Exception:
                pass

            try:
                await status_msg.delete()
            except Exception:
                pass
        except Exception as e:
            print(f"Erro Upload: {e}")
            await edit_status(status_msg, f"❌ Erro no envio: {str(e)[:300]}")
        finally:
            stop_action()
