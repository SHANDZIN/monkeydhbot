import os
import logging
import re
import html
import math
from datetime import timedelta
import time
import shutil
import asyncio
import functools
import http.cookiejar
import httpx
import tempfile
from pathlib import Path
from urllib.parse import urlparse
import yt_dlp
from telegram.error import BadRequest, NetworkError
import subprocess
import threading as _th
import concurrent.futures
from asyncio import Queue
from media.social import (PostAccessError, PostMedia, fetch_post_images, fetch_post_media, media_url,
                          platform, post_kind, UA as _UA_EMBED)
from settings import telegram_api_config

logger = logging.getLogger(__name__)

def _int_env(key, default):
    try:
        return max(1, int(os.getenv(key, default)))
    except (ValueError, TypeError):
        return default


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
download_queue = Queue(maxsize=100)
active_downloads = set()
cancel_tokens = {}

user_flood_map = {}
FLOOD_THRESHOLD = 7
MAX_BURST = 2

USE_LOCAL_API, _, MAX_UPLOAD_MB = telegram_api_config()


_SEND_INTERVAL = 0.2
_send_lock = _th.Lock()
_next_allowed_by_chat = {}
_flood_wait_until = 0.0


def parse_flood_wait(err) -> int:
    """Extrai 'retry after N' de erro 429. Retorna 0 se não for flood."""
    try:
        retry_after = getattr(err, "retry_after", None)
        if isinstance(retry_after, timedelta):
            retry_after = retry_after.total_seconds()
        if retry_after is not None:
            return max(1, math.ceil(float(retry_after)))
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
    while True:
        now = time.time()
        with _send_lock:
            slot = _next_allowed_by_chat.get(chat_id, 0.0)
            delay = max(_flood_wait_until, slot) - now
            if delay <= 0:
                _next_allowed_by_chat[chat_id] = now + _SEND_INTERVAL
                if len(_next_allowed_by_chat) > 2000:
                    expired = [cid for cid, deadline in _next_allowed_by_chat.items()
                               if deadline <= now]
                    for cid in expired:
                        _next_allowed_by_chat.pop(cid, None)
                return
        # Outro envio pode receber um 429 durante o sono. Revalidar antes de enviar.
        await asyncio.sleep(delay)


_TRANSIENT_HINTS = (
    "eof", "connection reset", "broken pipe", "timeout",
    "deadline exceeded", "connection refused", "unexpected eof",
    "timed out", "temporary failure",
)


def _is_transient(err) -> bool:
    # NetworkError pode chegar como "httpx.ReadError:" sem texto adicional.
    # BadRequest herda NetworkError, mas é uma rejeição definitiva da API.
    if isinstance(err, BadRequest):
        return False
    if isinstance(err, (NetworkError, httpx.TransportError)):
        return True
    try:
        msg = str(err).lower()
    except Exception:
        return False
    return any(h in msg for h in _TRANSIENT_HINTS)


def _download_error_message(url, error):
    low = str(error or "").lower()
    site = platform(url)
    if "audio-conversion" in low:
        return ("❌ Não consegui preparar a música em MP3.\n"
                "Confira o FFmpeg do servidor e tente novamente. O erro foi registrado nos logs.")
    if "audio-source-limit" in low or "larger than max-filesize" in low:
        return ("❌ O arquivo original é grande demais para processar neste servidor.\n"
                "Tente um áudio mais curto.")
    if "download-incomplete" in low:
        return ("❌ O download foi interrompido antes de concluir o arquivo.\n"
                "Tente novamente em alguns instantes.")
    if "ip address is blocked" in low:
        label = {"tiktok": "TikTok", "instagram": "Instagram", "facebook": "Facebook", "x": "X"}.get(site, "O site")
        return (f"❌ {label} bloqueou o IP do servidor para esse conteúdo.\n"
                "Não consegui baixar por essa conexão. Tente novamente mais tarde.")
    if site == "instagram" and any(h in low for h in (
            "empty media response", "video info extraction failed", "http error 400",
            "login", "rate-limit", "redirected")):
        return ("❌ O Instagram não liberou a mídia desse post para o bot.\n"
                "Isso pode ocorrer por restrição do post ou bloqueio temporário de acesso. "
                "O bot acessa o Instagram sem login. Tente novamente mais tarde.")
    if is_youtube_url(url) and any(h in low for h in ("sign in", "login", "cookies", "not a bot")):
        return ("❌ O YouTube pediu confirmação de acesso.\n"
                "O dono do bot pode atualizar os cookies do YouTube enviando cookies.txt no privado do bot.")
    if site and any(h in low for h in ("sign in", "login", "cookies", "not a bot")):
        return "❌ Esse site exige autenticação ou restringiu o acesso do servidor a essa publicação."
    return None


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
    """Executa uma fábrica de envios com pacing e repetição de falhas transitórias."""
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
                continue
            if attempt < retries and _is_transient(e):
                backoff = 2 ** attempt
                print(f"⚠️ {what} falhou (rede), retry em {backoff}s: {str(e)[:120]}")
                await asyncio.sleep(backoff)
                continue
            raise
    raise last


async def cookies_doc_handler(update, context):
    """Valida e substitui cookies do YouTube enviados pelo dono no privado."""
    msg = update.message
    if not msg or not msg.document:
        return
    doc = msg.document
    if not (doc.file_name or "").lower().endswith(".txt"):
        return
    try:
        owner = int(os.getenv("OWNER_ID") or os.getenv("ADMIN_ID") or 0)
    except (ValueError, TypeError):
        owner = 0
    if not update.effective_user or not owner or update.effective_user.id != owner:
        await msg.reply_text("🔒 Somente o dono pode atualizar o cookies.txt (OWNER_ID no .env).")
        return
    if (getattr(doc, 'file_size', None) or 0) > 2 * 1024 * 1024:
        await msg.reply_text("❌ Grande demais para cookies.txt (máximo 2 MB).")
        return

    status = await msg.reply_text("🍪 Validando cookies...")
    try:
        tg = await context.bot.get_file(doc.file_id)
        raw = bytes(await tg.download_as_bytearray())
        if len(raw) > 2 * 1024 * 1024:
            await status.edit_text("❌ Grande demais para cookies.txt.")
            return

        with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as tf:
            tf.write(raw)
            tmpp = tf.name
        try:
            jar = http.cookiejar.MozillaCookieJar(tmpp)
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

        dest = find_cookies()


        agora = int(time.time())
        try:
            yt = [c for c in all_c
                  if _cookie_vivo(c, agora) and
                  ((c.domain or '').lstrip('.').lower() == 'youtube.com'
                   or (c.domain or '').lower().endswith('.youtube.com'))]
            descartados = len(all_c) - len(yt)
            if not yt:
                await status.edit_text(
                    "❌ Nenhum cookie válido do youtube nesse arquivo. "
                    "Exporte com youtube.com aberto e logado.")
                return
            d = os.path.dirname(dest) or "."
            prefix = os.path.basename(dest)
            try:
                nomes = os.listdir(d)
            except Exception:
                nomes = []
            # Só troca o arquivo ativo depois de gravar o novo por completo.
            fd, staging = tempfile.mkstemp(prefix=prefix + ".", suffix=".tmp", dir=d)
            os.close(fd)
            try:
                jar = http.cookiejar.MozillaCookieJar(staging)
                for c in yt:
                    jar.set_cookie(c)
                jar.save(staging, ignore_discard=True, ignore_expires=True)
                os.replace(staging, dest)
            finally:
                if os.path.exists(staging):
                    os.unlink(staging)
            for name in nomes:
                if name.startswith(prefix + ".bak."):
                    try:
                        os.unlink(os.path.join(d, name))
                    except OSError:
                        pass
        except Exception as e:
            await status.edit_text(f"❌ Não consegui salvar os cookies (`{str(e)[:120]}`).")
            return
        _cookies_cache.clear()
        extra = f" ({descartados} descartados: expirados ou não-youtube)" if descartados > 0 else ""
        await status.edit_text(
            f"✅ cookies.txt substituído ({len(yt)} cookies do youtube).{extra}\n"
            f"Vale na hora, sem reiniciar.")
    except Exception as e:
        await status.edit_text(
            f"❌ Cookies inválidos (`{str(e)[:120]}`). Precisa ser Netscape, não JSON.")


def truncate_caption(text, limit=1024):
    """Corta legenda no limite do Telegram."""
    if not text or len(text) <= limit:
        return text or ""
    cut = (text[:limit - 3] + "...")
    return cut


def resize_thumb_file(path, max_side=320, max_kb=190):
    """Prepara uma capa JPEG válida; capa inválida não impede o envio da música."""
    try:
        from PIL import Image, ImageOps
        with Image.open(path) as source:
            if source.width * source.height > 20_000_000:
                return None
            img = ImageOps.exif_transpose(source).convert('RGB')
            img.thumbnail((max_side, max_side))
        img.save(path, "JPEG", quality=85)
        if os.path.getsize(path) > max_kb * 1024:
            img.save(path, "JPEG", quality=60)
        return path
    except Exception as e:
        print(f"⚠️ thumb resize falhou: {str(e)[:100]}")
        return None


def has_aria2c() -> bool:
    return _has_cmd("aria2c")


def has_ffmpeg() -> bool:
    return _has_cmd("ffmpeg")


@functools.lru_cache(maxsize=8)
def _has_cmd(nome: str) -> bool:
    return shutil.which(nome) is not None


_cookies_cache = {}


def _cookie_vivo(c, now=None):
    """Cookie aproveitável? Descarta expirado e sem nome (lixo acumulado)."""
    try:
        if not (c.name or '').strip():
            return False
        exp = getattr(c, 'expires', None)
        if exp and int(exp) < (now or int(time.time())):
            return False
    except Exception:
        pass
    return True


def _count_cookies(path=None):
    """(total, youtube, instagram) do cookies.txt. None se ausente/inválido."""
    try:
        jar = http.cookiejar.MozillaCookieJar(path or find_cookies())
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        return None
    total = yt = ig = 0
    for c in jar:
        total += 1
        d = (c.domain or '').lower()
        if 'youtube' in d:
            yt += 1
        if 'instagram' in d:
            ig += 1
    return total, yt, ig


def cookies_status() -> str:
    found = find_cookies()
    try:
        st = os.stat(found)
        key = (found, st.st_mtime, st.st_size)
    except OSError:
        return "ausente — bot vai sem login (YouTube pode limitar, Instagram é anônimo)"
    if key in _cookies_cache:
        return _cookies_cache[key]
    total, yt, ig = _count_cookies(found) or (0, 0, 0)
    if total == 0:
        try:
            jar = http.cookiejar.MozillaCookieJar(found)
            jar.load(ignore_discard=True, ignore_expires=True)
            res = "vazio (0 cookies) — exporte de novo logado no youtube.com"
        except Exception as e:
            res = (f"inválido ({str(e)[:100]}) — precisa ser Netscape "
                   "(extensão 'Get cookies.txt LOCALLY'), não JSON")
    elif yt == 0:
        res = (f"{total} cookies mas NENHUM do youtube — exporte com "
               "youtube.com aberto e logado (só YouTube vale aqui)")
    else:
        res = f"OK ({yt} cookies do youtube)"
        if total > yt:
            res += (f" — {total - yt} não-youtube ignorados "
                    "(saem no próximo upload)")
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


@functools.lru_cache(maxsize=1)
def _has_impersonate() -> bool:


    try:
        from yt_dlp.networking._curlcffi import CurlCFFIRH
        from yt_dlp.networking.impersonate import ImpersonateTarget
        want = ImpersonateTarget.from_str('chrome')
        return any(want in t for t in CurlCFFIRH.supported_targets)
    except Exception:
        return False


_sem_impersonate = False


def disable_impersonate():
    """Kill-switch: desliga o impersonate no processo (curl_cffi incompatível)."""
    global _sem_impersonate
    _sem_impersonate = True


def impersonate_opt() -> dict:
    """Impersonate do yt-dlp (via curl-cffi): Instagram exige p/ extração anônima/API."""
    if _sem_impersonate or not _has_impersonate():
        return {}
    from yt_dlp.networking.impersonate import ImpersonateTarget
    return {'impersonate': ImpersonateTarget.from_str('chrome')}


def is_instagram_url(url) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == "instagram.com" or host.endswith(".instagram.com")


def is_youtube_url(url) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("youtube.com", "youtu.be") or host.endswith(".youtube.com")


def pode_usar_cookies(url) -> bool:
    """Há cookiefile E ele pode ser usado neste host? Instagram NUNCA
    (o bot só usa cookies no YouTube; IG é sempre anônimo p/ proteger contas)."""
    if not os.path.exists(find_cookies()):
        return False
    return is_youtube_url(url)


def _configure_youtube_client(opts: dict, url: str) -> dict:
    """Escolhe clientes compatíveis com autenticação do YouTube.

    O cliente Android/web/mweb forçado em conjunto pode entrar em conflito com
    cookies de sessão. Para requests autenticados usamos o cliente web; sem
    cookies deixamos o yt-dlp selecionar os clientes padrão da versão instalada.
    A função altera e devolve o próprio dicionário para manter o fluxo existente.
    """
    if not is_youtube_url(url):
        return opts
    if opts.get('cookiefile'):
        opts['extractor_args'] = {'youtube': {'player_client': ['web']}}
    else:
        args = opts.get('extractor_args')
        if isinstance(args, dict):
            args.pop('youtube', None)
            if not args:
                opts.pop('extractor_args', None)
    return opts


def base_ydl_opts(extra=None) -> dict:
    opts = {
        'quiet': True,
        'no_warnings': True,
        'geo_bypass': True,
        'noplaylist': True,
        'retries': 3,
        'socket_timeout': 20,
        'noprogress': True,
        'concurrent_fragment_downloads': N_FRAGMENTS,
        'buffersize': 4 * 1024 * 1024,


        'force_ipv4': True,
        'http_chunk_size': 10 * 1024 * 1024,
        'user_agent': 'Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36',


        'js_runtimes': {'deno': {}, 'node': {}},
    }
    opts.update(impersonate_opt())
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
        await m.edit_caption((m.caption or "") + f" • ⬆️ {up:.0f}s",
                             caption_entities=m.caption_entities)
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


async def _run_ffmpeg(cmd, timeout):
    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.communicate()
        raise
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, cmd, stdout, stderr)


class AudioTooLargeError(ValueError):
    pass


async def _prepare_mp3(source, tmpdir, title, info):
    """Converte uma vez em alta qualidade; MP3 existente nunca é recodificado."""
    if os.path.splitext(source)[1].lower() == '.mp3':
        return source
    if not has_ffmpeg():
        raise RuntimeError("audio-conversion: FFmpeg não está instalado")
    output = os.path.join(tmpdir, 'audio.mp3')
    cmd = ['ffmpeg', '-nostdin', '-y', '-loglevel', 'error', '-i', source,
           '-map', '0:a:0', '-vn', '-c:a', 'libmp3lame', '-q:a', '0',
           '-id3v2_version', '3', '-metadata', f'title={title[:200]}']
    artist = (info or {}).get('artist') or (info or {}).get('uploader')
    if artist:
        cmd.extend(['-metadata', f'artist={str(artist)[:200]}'])
    cmd.append(output)
    conversion = asyncio.create_task(_run_ffmpeg(cmd, timeout=1800))
    try:
        while not conversion.done():
            await asyncio.wait((conversion,), timeout=0.5)
            if os.path.isfile(output) and os.path.getsize(output) > MAX_UPLOAD_MB * 1024 * 1024:
                raise AudioTooLargeError('O MP3 ultrapassou o limite de envio')
            if not conversion.done() and shutil.disk_usage(tmpdir).free < 64 * 1024 * 1024:
                raise OSError(28, 'Espaço temporário insuficiente para concluir o MP3')
        await conversion
    finally:
        if not conversion.done():
            conversion.cancel()
        await asyncio.gather(conversion, return_exceptions=True)
    if not os.path.isfile(output) or os.path.getsize(output) == 0:
        raise RuntimeError("audio-conversion: conversão não produziu um MP3 completo")
    return output


async def _audio_thumbnail(info, tmpdir):
    url = (info or {}).get('thumbnail')
    if not isinstance(url, str) or not url.startswith('https://'):
        return None
    try:
        chunks, size = [], 0
        async with httpx.AsyncClient(timeout=15) as client:
            async with client.stream('GET', url) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > 3 * 1024 * 1024:
                        return None
                    chunks.append(chunk)
        path = os.path.join(tmpdir, 'cover.jpg')
        with open(path, 'wb') as target:
            target.write(b''.join(chunks))
        return resize_thumb_file(path)
    except (httpx.HTTPError, OSError):
        return None  # A capa é opcional; a música deve continuar sendo enviada.


class _DownloadLog:
    """Registra abortos por tamanho que o yt-dlp retorna sem lançar exceção."""
    def __init__(self, delegate=None):
        self.limit_error = None
        self.delegate = delegate

    def debug(self, message):
        if "larger than max-filesize" in str(message).lower():
            self.limit_error = str(message)
            logger.warning("yt-dlp interrompeu o download: %s", message)
        if self.delegate:
            self.delegate.debug(message)

    def warning(self, message):
        if self.delegate:
            self.delegate.warning(message)

    def error(self, message):
        if self.delegate:
            self.delegate.error(message)
        else:
            logger.warning("yt-dlp: %s", message)


def _audio_source_limit():
    # Limite de processamento, separado do tamanho final permitido pelo Telegram.
    return max(256, MAX_UPLOAD_MB) * 1024 * 1024


def _source_size_guard(limit):
    def check(progress):
        if (progress.get("downloaded_bytes") or 0) > limit:
            raise yt_dlp.utils.DownloadCancelled("audio-source-limit: original excede o limite de processamento")
    return check


async def _extract_info_async(url, opts, download):

    stopped = _th.Event()
    snapshot = dict(opts)
    capture = _DownloadLog(snapshot.get('logger'))
    snapshot['logger'] = capture

    def check_cancel(_):
        if stopped.is_set():
            raise yt_dlp.utils.DownloadCancelled('Download cancelado')

    snapshot['progress_hooks'] = [check_cancel, *snapshot.get('progress_hooks', [])]

    def extract():
        check_cancel(None)
        with yt_dlp.YoutubeDL(snapshot) as ydl:
            result = ydl.extract_info(url, download=download)
            if download and capture.limit_error:
                raise yt_dlp.utils.DownloadError(capture.limit_error)
            return result

    future = asyncio.get_running_loop().run_in_executor(pool_dl, extract)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        stopped.set()
        try:
            await asyncio.shield(future)
        except Exception:
            pass
        raise


async def _comprimir(final_path, tmpdir, duracao):
    if USE_LOCAL_API:
        return None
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
            await _run_ffmpeg(cmd, timeout=900)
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


def _entry_has_video(entry) -> bool:
    try:
        if ((entry or {}).get('ext') in ('mp4', 'webm', 'mov', 'mkv')
                and ((entry or {}).get('url') or '').startswith('http')):
            return True
        if ((entry or {}).get('vcodec') not in (None, 'none')
                and ((entry or {}).get('url') or '').startswith('http')):
            return True
        for f in (entry or {}).get('formats') or []:
            if ((f.get('vcodec') or 'none') != 'none'
                    and (f.get('url') or '').startswith('http')):
                return True
    except Exception:
        pass
    return False


def _info_has_video(info) -> bool:
    if _entry_has_video(info):
        return True
    try:
        for e in (info or {}).get('entries') or []:
            if e and _entry_has_video(e):
                return True
    except Exception:
        pass
    return False


def _largest_thumb_url(entry):
    """Maior thumbnail do item (p/ foto é tudo que o yt-dlp entrega)."""
    best = None
    try:
        for t in (entry or {}).get('thumbnails') or []:
            u = t.get('url') or ''
            if not u.startswith('http'):
                continue
            score = (t.get('width') or 0) * (t.get('height') or 0)
            if best is None or score > best[0]:
                best = (score, u)
    except Exception:
        pass
    if best:
        return best[1]
    try:
        th = (entry or {}).get('thumbnail') or ''
        if th.startswith('http'):
            return th
    except Exception:
        pass
    return None


def _collect_photo_urls(info, limit=10):
    """Aceita arquivos de imagem; thumbnails isoladas não comprovam uma foto."""
    urls = []
    try:
        entries = (info or {}).get('entries')
        items = [e for e in entries if e] if entries else [info]
        for e in items:
            if _entry_has_video(e):
                continue
            direct = e.get('url') or ''
            image_ext = e.get('ext') in ('jpg', 'jpeg', 'png', 'webp')
            image_path = urlparse(direct).path.lower().endswith(('.jpg', '.jpeg', '.png', '.webp'))
            u = direct if direct.startswith(('http://', 'https://')) and (image_ext or image_path) else None
            if not u and image_ext:
                u = _largest_thumb_url(e)
            if u and u not in urls:
                urls.append(u)
            if len(urls) >= limit:
                break
    except Exception:
        pass
    return urls


def _metadata_post_media(info, url):
    """Carrossel do yt-dlp também preserva tipos e ordem, sem usar capas de vídeo."""
    entries = (info or {}).get('entries')
    if not entries or len(entries) < 2 or not platform(url):
        return []
    items = []
    site = platform(url)
    for entry in entries:
        entry = entry or {}
        author = entry.get('uploader_id') or entry.get('uploader') or info.get('uploader_id') or info.get('uploader') or ''
        if _entry_has_video(entry):
            candidates = [f for f in entry.get('formats', [])
                          if f.get('vcodec') not in (None, 'none')
                          and f.get('acodec') not in (None, 'none')
                          and f.get('ext') == 'mp4' and media_url(f.get('url'), site, 'video')]
            best = max(candidates, key=lambda f: (f.get('height') or 0, f.get('tbr') or 0)) if candidates else {}
            direct = best.get('url') or (entry.get('url') if entry.get('acodec') != 'none' else '')
            items.append(PostMedia('video', media_url(direct, site, 'video'), author))
        else:
            photos = _collect_photo_urls(entry)
            items.append(PostMedia('photo', media_url(photos[0], site, 'photo') if photos else '', author))
    return items


async def _send_post_photos(context, chat_id, status_msg, title, url, urls, stop_action, failure_reason=None):
    if not urls:
        urls = await fetch_post_images(url)
    if not urls:
        reason = _download_error_message(url, failure_reason) if failure_reason else None
        if failure_reason:
            logger.error("Mídia social não acessível | motivo=%s", failure_reason)
        await edit_status(status_msg,
            reason or "❌ Não encontrei fotos ou vídeos públicos acessíveis nesse link.\n"
            "O post pode não ter mídia ou estar restrito/indisponível.")
        stop_action()
        return
    if not await _send_post_media(context, chat_id, status_msg, title, url,
                                  [PostMedia('photo', u) for u in urls], stop_action):
        await edit_status(status_msg, "❌ Achei os links, mas nenhuma mídia válida baixou. Tente de novo.")
        stop_action()


async def _download_post_item(client, item, url, path):
    """Streaming limitado, sem carregar vídeos inteiros na memória ou recomprimir."""
    site = platform(url)
    direct = media_url(item.url, site, item.kind)
    limit = (10 if item.kind == 'photo' else MAX_UPLOAD_MB) * 1024 * 1024
    for _ in range(5):
        if not direct:
            raise ValueError('URL de mídia ausente ou fora do CDN esperado')
        async with client.stream('GET', direct, follow_redirects=False) as response:
            if response.is_redirect:
                from urllib.parse import urljoin
                direct = media_url(urljoin(direct, response.headers.get('location', '')), site, item.kind)
                continue
            response.raise_for_status()
            if int(response.headers.get('content-length') or 0) > limit:
                raise ValueError(f'Mídia excede o limite de {limit // (1024 * 1024)} MB')
            size = 0
            with open(path, 'wb') as target:
                async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise ValueError('Mídia excede o limite de envio')
                    if shutil.disk_usage(os.path.dirname(path)).free < 64 * 1024 * 1024:
                        raise OSError(28, 'Espaço temporário insuficiente')
                    target.write(chunk)
            if not size:
                raise ValueError('Download vazio')
            if item.kind == 'photo':
                with open(path, 'rb') as source:
                    blob = source.read()
                await asyncio.to_thread(_save_telegram_photo, blob, path)
            else:
                await asyncio.to_thread(_validate_post_video, path)
            return
    raise ValueError('Redirecionamentos demais no CDN')


def _validate_post_video(path):
    import json
    probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                            'stream=codec_type', '-of', 'json', path],
                           capture_output=True, text=True, timeout=30)
    if probe.returncode or not any(s.get('codec_type') == 'video' for s in
                                   json.loads(probe.stdout).get('streams', [])):
        raise ValueError('O CDN não retornou um vídeo válido')


async def _send_post_media(context, chat_id, status_msg, title, url, items, stop_action, *, started_at=None):
    """Preserva a ordem de carrosséis, dividindo em grupos de até dez mídias."""
    from telegram import InputFile, InputMediaPhoto, InputMediaVideo
    from contextlib import ExitStack
    if not items:
        return False
    started_at = time.time() if started_at is None else started_at
    # Só o servidor na mesma máquina pode ler os arquivos temporários diretamente.
    bot = getattr(context, 'bot', None)
    local_paths = (USE_LOCAL_API and getattr(bot, 'local_mode', False) is True
                   and urlparse(str(getattr(bot, 'base_url', ''))).hostname
                   in ('localhost', '127.0.0.1', '::1'))
    with tempfile.TemporaryDirectory(prefix='bot-download-', dir=_TMP_BASE) as tmpdir:
        paths = []
        async with httpx.AsyncClient(timeout=60, headers={
                'User-Agent': _UA_EMBED, 'Referer': f'https://{urlparse(url).hostname}/'}) as client:
            for i, item in enumerate(items):
                path = os.path.join(tmpdir, f'media{i}.jpg' if item.kind == 'photo' else f'media{i}.mp4')
                try:
                    await _download_post_item(client, item, url, path)
                    paths.append((item.kind, path))
                except Exception as e:
                    logger.warning('Item %s/%s de %s falhou: %s', i + 1, len(items), platform(url), e)
                    if os.path.isfile(path):
                        os.remove(path)
        if not paths:
            return False  # Permite tentar yt-dlp quando um CDN expira ou bloqueia.
        if not title or title.strip().lower() in ('video', 'vídeo', 'foto', 'fotos', 'mídia', 'midia', 'post'):
            kinds = {item.kind for item in items}
            if kinds == {'photo'}:
                title = 'Foto' if len(items) == 1 else 'Fotos'
            elif kinds == {'video'}:
                title = 'Vídeo' if len(items) == 1 else 'Vídeos'
            else:
                title = 'Álbum de fotos e vídeos'
        author = ' '.join(str(next((item.author for item in items if item.author), '')).split())[:80]
        if author:
            kinds = {item.kind for item in items}
            label = ('Foto' if len(items) == 1 else 'Fotos') if kinds == {'photo'} else (
                ('Video' if len(items) == 1 else 'Vídeos') if kinds == {'video'} else 'Álbum de fotos e vídeos')
            title = f'{label} by {author}'
        t_dl = max(0, time.time() - started_at)
        base = truncate_caption(f"✅ **{md_esc(title[:200])}**\n⏱️ ⬇️ {t_dl:.0f}s")
        sent = []
        try:
            for offset in range(0, len(paths), 10):
                batch = paths[offset:offset + 10]

                async def send_batch(batch=batch):
                    nonlocal local_paths
                    try:
                        return await submit_batch(batch, local_paths)
                    except BadRequest:
                        if not local_paths:
                            raise
                        # Um servidor em contêiner pode não compartilhar o diretório do bot.
                        local_paths = False
                        return await submit_batch(batch, False)

                async def submit_batch(batch, use_paths):
                    with ExitStack() as st:
                        media = []
                        for i, (kind, p) in enumerate(batch):
                            if use_paths:
                                upload = Path(p)
                            else:
                                f = st.enter_context(open(p, 'rb'))
                                upload = InputFile(f, filename=os.path.basename(p), read_file_handle=False)
                            kw = dict(media=upload)
                            if i == 0:
                                kw.update(caption=base, parse_mode='Markdown')
                            if kind == 'video':
                                kw['supports_streaming'] = True
                            media.append((InputMediaPhoto if kind == 'photo' else InputMediaVideo)(**kw))
                        if len(media) == 1:
                            item = media[0]
                            kw = dict(chat_id=chat_id, caption=base, parse_mode='Markdown')
                            if item.type == 'photo':
                                message = await context.bot.send_photo(photo=item.media, **kw)
                            else:
                                message = await context.bot.send_video(video=item.media, supports_streaming=True, **kw)
                            return [message]
                        return await context.bot.send_media_group(chat_id=chat_id, media=media)
                upload_started = time.time()
                messages = await send_with_retry(send_batch, chat_id, 'envio mídia social')
                sent.extend(messages)
                if messages:
                    await _marca_tempo(messages[0], upload_started, 0)
            if len(paths) < len(items):
                await edit_status(status_msg, f"⚠️ Enviei {len(paths)} de {len(items)} mídias. "
                                  "Alguns itens estão indisponíveis ou excedem o limite de envio.")
            else:
                from media.fastpath import set_cached
                ids = []
                for (kind, _), message in zip(paths, sent, strict=True):
                    fid = (message.photo[-1].file_id if kind == 'photo' and getattr(message, 'photo', None)
                           else message.video.file_id if kind == 'video' and getattr(message, 'video', None) else None)
                    if fid:
                        ids.append([kind, fid])
                if len(ids) == len(items):
                    if all(kind == 'photo' for kind, _ in ids) and len(ids) <= 10:
                        await asyncio.to_thread(set_cached, url, ids[0][1] if len(ids) == 1 else [fid for _, fid in ids],
                                                'photo' if len(ids) == 1 else 'photo_album', title=title)
                    else:
                        await asyncio.to_thread(set_cached, url, ids, 'media_album', title=title)
                try:
                    await status_msg.delete()
                except Exception:
                    pass
        except Exception as e:
            logger.exception("Falha no envio de mídia social | chat=%s", chat_id)
            await edit_status(status_msg, f"❌ Falha no envio após {len(sent)} mídias: {md_esc(str(e)[:250])}")
        finally:
            stop_action()
        return True


def _save_telegram_photo(blob, path):
    import io
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(blob)) as source:
        if source.width * source.height > 40_000_000:
            raise ValueError("Imagem grande demais")
        image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((4096, 4096))
        if max(image.size) > min(image.size) * 20:
            raise ValueError("Proporção de imagem não suportada")
        for quality in (90, 80, 65):
            image.save(path, "JPEG", quality=quality)
            if os.path.getsize(path) <= 10 * 1024 * 1024:
                return
        raise ValueError("Foto excede o limite de envio")


def _fmt_mb(f):
    try:
        sz = f.get('filesize') or f.get('filesize_approx') or 0
        return sz / (1024 * 1024)
    except Exception:
        return 0.0


def _pick_format(info, cap_h, can_merge):
    """Retorna formato, descrição e tamanho estimado, exigindo vídeo com áudio."""
    fmts = info.get('formats') or []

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


    def quality(f):
        return (f.get('height') or 0, f.get('ext') == 'mp4', f.get('tbr') or 0)

    prog = [f for f in fmts if _ok(f, True) and f.get('format_id')]
    best = max(prog, key=quality) if prog else None
    vids = [f for f in fmts if _ok(f, False) and f.get('format_id')
            and (f.get('acodec') or 'none') == 'none']
    auds = [f for f in fmts
            if (f.get('vcodec') or 'none') == 'none'
            and (f.get('acodec') or 'none') != 'none'
            and f.get('format_id')
            and (f.get('url') or '').startswith('http')
            and (f.get('ext') or '') != 'mhtml']
    if can_merge and vids and auds:
        video = max(vids, key=quality)
        if best is None or (video.get('height') or 0) > (best.get('height') or 0):
            audio = max(auds, key=lambda f: (f.get('ext') == 'm4a', f.get('abr') or 0))
            spec = f"{video['format_id']}+{audio['format_id']}"
            return spec, f"merge {spec}", _fmt_mb(video) + _fmt_mb(audio)
    if best:
        return best['format_id'], f"{best['format_id']} ({best.get('resolution') or '?'})", _fmt_mb(best)
    return _generic_fallback('video', cap_h, can_merge), 'formato alternativo', 0.0


def _generic_fallback(mode, cap_h, can_merge):
    """Todas as alternativas respeitam a resolução solicitada."""
    if mode == 'audio':
        return 'bestaudio/best'
    cap = f'[height<={cap_h}]' if cap_h > 0 else ''
    progressive = f'best{cap}[ext=mp4][acodec!=none]/best{cap}[acodec!=none]'
    if can_merge:
        return (f'bv*{cap}[ext=mp4]+ba[ext=m4a]/'
                f'bv*{cap}+ba/{progressive}')
    return progressive


def _fits_budget(est_mb, duration, mode):
    """Cabe direto? Se não, a compressão aceitaria? (mesma regra do _comprimir)"""
    if est_mb <= MAX_UPLOAD_MB:
        return True
    if USE_LOCAL_API or mode != 'video':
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


def _downloaded_file(tmpdir, info):
    """Só devolve mídia concluída; arquivos .part e fragmentos não são uploads."""
    info = _first_entry(info) or {}
    extensions = {'.mp4', '.mkv', '.webm', '.mov', '.avi', '.flv', '.m4v',
                  '.m4a', '.mp3', '.aac', '.ogg', '.opus', '.wav', '.flac', '.wma', '.ts'}
    candidates = []
    ext = info.get('ext')
    if ext:
        candidates.append(os.path.join(tmpdir, f'media.{ext}'))
    candidates.extend(info.get(key) for key in ('filepath', '_filename'))
    candidates.extend(os.path.join(tmpdir, name) for name in sorted(os.listdir(tmpdir)))
    root = os.path.realpath(tmpdir)
    for path in candidates:
        if not isinstance(path, str):
            continue
        path = os.path.realpath(path)
        try:
            if os.path.commonpath((root, path)) != root:
                continue
        except ValueError:
            continue
        name = os.path.basename(path)
        if (os.path.splitext(name)[1].lower() in extensions
                and not re.search(r'\.f[^.]+\.', name)
                and os.path.isfile(path) and os.path.getsize(path) > 0):
            return path
    return None


async def download_worker():
    while True:
        data = await download_queue.get()
        try:
            await process_download(*data)
        except Exception:
            logger.exception("Falha no worker de download | modo=%s", data[4])
            await edit_status(data[3], "❌ Não consegui concluir o download. Tente novamente.")
        finally:
            active_downloads.discard((data[2], data[4]))
            for t, e in list(cancel_tokens.items()):
                try:
                    if e['job'] is data:
                        cancel_tokens.pop(t, None)
                except Exception:
                    pass
            download_queue.task_done()


async def process_download(update, context, url, status_msg, mode, resolution, title_hint):
    stop_action = start_chat_action(
        context.bot, update.effective_chat.id,
        "upload_video" if mode == "video" else "upload_document")
    try:
        await _process_download(update, context, url, status_msg, mode, resolution,
                                title_hint, stop_action)
    finally:
        stop_action()


async def _process_download(update, context, url, status_msg, mode, resolution,
                            title_hint, stop_action):
    chat_id = update.effective_chat.id
    t0 = time.time()
    t_conv = 0.0

    if _id_youtube_ok(url) is False:
        await edit_status(status_msg, "❌ Link do YouTube incompleto (ID cortado). Copie o link inteiro.")
        return

    if mode == 'video' and platform(url) in ('instagram', 'facebook', 'x', 'tiktok'):
        try:
            items = await fetch_post_media(url)
        except PostAccessError as error:
            logger.warning('Post bloqueado pela plataforma | site=%s | motivo=%s', platform(url), error.reason)
            text = ('📸 Esse post possui restrição de idade no Instagram e não foi liberado para download sem login.'
                    if error.reason == 'age_restricted' else
                    '📸 O Instagram restringiu o acesso a esse post e não liberou a mídia na consulta sem login.')
            try:
                await edit_status(status_msg, text)
            finally:
                stop_action()
            return
        if items and await _send_post_media(context, chat_id, status_msg, title_hint, url, items, stop_action, started_at=t0):
            return

    with tempfile.TemporaryDirectory(prefix='bot-download-', dir=_TMP_BASE) as tmpdir:
        loop = asyncio.get_running_loop()
        progress = DownloadProgressBar(loop, status_msg)

        can_merge = has_ffmpeg()
        if mode == 'audio' or not is_youtube_url(url):
            cap_h = 0
        else:
            try:
                cap_h = int(resolution) if resolution else 720
            except (ValueError, TypeError):
                cap_h = 720

        async def _fail(last_err):
            logger.error("Download não concluído | modo=%s | motivo=%s", mode, last_err)
            specific = _download_error_message(url, last_err)
            if specific:
                try:
                    await edit_status(status_msg, specific)
                except Exception:
                    pass
                finally:
                    stop_action()
                return
            msg = "❌ Falha no download."
            low = (last_err or "").lower()
            if "instagram" in low and ("video info extraction failed" in low
                                       or "http error 400" in low):


                msg += ("\n\n📸 Instagram recusou a extração (HTTP 400). "
                        "O bot não usa login no Instagram — se o post é público, "
                        "tente de novo em alguns minutos (limite da rede); "
                        "se é privado/restrito, não há como baixar.")
                if not _has_impersonate():
                    msg += ("\n\n⚠️ `curl-cffi` NÃO está instalado neste bot — "
                            "causa provável. Na VM: `pip install -U -r requirements.txt` "
                            "e reinicie o bot.")
            elif ("empty media response" in low or ("instagram" in low and (
                    "login" in low or "rate-limit" in low
                    or "redirected" in low or "empty" in low))):
                if is_instagram_url(url):
                    msg += ("\n\n📸 Esse post exige login (privado/restrito ou limite "
                            "do Instagram) e o bot não usa login no Instagram. "
                            "Só post público baixa.")
                else:
                    msg += ("\n\n📸 Não foi possível acessar esse post. "
                            "O bot usa cookies apenas no YouTube.")


            elif is_youtube_url(url) and ("sign in" in low or re.search(r"\bbot\b", low) or "login" in low or "cookies" in low):
                msg += "\n\n🍪 YouTube pediu login. Crie/atualize o arquivo `cookies.txt` (exporte do navegador logado) e tente de novo."
            elif "signature" in low or "challenge" in low or "reload" in low or "javascript" in low or "ejs" in low:
                msg += ("\nFalta o motor JavaScript do yt-dlp (challenge EJS do YouTube)."
                        "\nNa VM: instale o Deno (`curl -fsSL https://deno.land/install.sh | sudo DENO_INSTALL=/usr/local sh`) e reinicie o bot.")
            elif "private" in low or "unavailable" in low or "not available" in low:
                msg += "\nVídeo privado/indisponível ou sem formato liberado sem login. Teste com `cookies.txt`."
            elif last_err:
                msg += f"\n`{md_esc(last_err[:200])}`"
            try:
                await edit_status(status_msg, msg)
            except Exception:
                pass
            stop_action()


        last_err = ""
        info = None
        t_extract = 0.0
        usar_cookies = False
        spec = _generic_fallback('audio', 0, can_merge)


        pode_cookies = pode_usar_cookies(url)
        _cookie_path = find_cookies()
        if mode == 'audio':
            print(f"📦 áudio direto (fase única) | url={url}")
        else:

            for attempt in (1, 2):
                opts1 = base_ydl_opts()
                if attempt == 1 or not pode_cookies:
                    opts1.pop('cookiefile', None)
                    if pode_cookies:
                        print("🔎 extração anônima primeiro (tent. 1 sem cookies)")
                elif pode_cookies:
                    print("🔁 2ª tentativa com cookies")
                _configure_youtube_client(opts1, url)
                try:
                    info = await _extract_info_async(url, opts1, download=False)
                    if info:
                        usar_cookies = 'cookiefile' in opts1
                        break
                except Exception as e:
                    last_err = str(e)[:500]
                    logger.warning("Extração falhou | tentativa=%s", attempt, exc_info=True)
                    if 'impersonate' in last_err.lower():

                        disable_impersonate()
                        print("⚠️ impersonate indisponível — extrações seguem sem ele")
                        continue
                    if 'ip address is blocked' in last_err.lower():
                        break
                    await asyncio.sleep(2)

            if not info:
                if platform(url) in ('instagram', 'facebook', 'x') and post_kind(url):

                    await _send_post_photos(
                        context, chat_id, status_msg, title_hint, url, None,
                        stop_action, failure_reason=last_err)
                    return
                await _fail(last_err)
                return

            t_extract = time.time() - t0

            if platform(url) in ('instagram', 'facebook', 'x', 'tiktok'):
                items = _metadata_post_media(info, url)
                if items:
                    if not await _send_post_media(context, chat_id, status_msg, title_hint, url, items, stop_action):
                        await _fail('Não consegui baixar os itens do carrossel. Tente novamente mais tarde.')
                    return

            photo_urls = _collect_photo_urls(info)
            if (not photo_urls and not _info_has_video(info)
                    and platform(url) in ('instagram', 'facebook', 'x') and post_kind(url)):
                await _send_post_photos(
                    context, chat_id, status_msg, title_hint, url, None, stop_action)
                return
            if photo_urls and not _info_has_video(info):
                try:
                    _ptitle = txt(info.get("title")) if isinstance(info, dict) else ""
                except Exception:
                    _ptitle = ""
                await _send_post_photos(
                    context, chat_id, status_msg, _ptitle or title_hint,
                    url, photo_urls, stop_action)
                return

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
            spec, desc, est_mb = _pick_format(info, cap_h, can_merge)
            try:
                dur0 = float(info.get('duration') or 0)
            except (ValueError, TypeError):
                dur0 = 0
            print(f"📦 formato escolhido: {desc} ~{est_mb:.1f}MB p/ modo={mode} | url={url}")


            if est_mb > MAX_UPLOAD_MB and not _fits_budget(est_mb, dur0, mode):
                await edit_status(status_msg,
                    f"❌ O arquivo estimado (~{est_mb:.0f} MB) ultrapassa o limite de envio de {MAX_UPLOAD_MB} MB.")
                stop_action()
                return


        ydl_opts = base_ydl_opts({
            'outtmpl': os.path.join(tmpdir, 'media.%(ext)s'),
            'progress_hooks': [progress],
            'merge_output_format': 'mp4',
            'format': spec,
        })
        if not usar_cookies:


            ydl_opts.pop('cookiefile', None)
            if pode_cookies:
                print("🔁 download anônimo primeiro (cookies na reserva)")
        _configure_youtube_client(ydl_opts, url)
        if mode == 'audio':
            ydl_opts['max_filesize'] = _audio_source_limit()
            ydl_opts['progress_hooks'].insert(0, _source_size_guard(_audio_source_limit()))

        if has_aria2c() and os.getenv("USE_ARIA2", "1") == "1":
            ydl_opts['external_downloader'] = 'aria2c'
            ydl_opts['external_downloader_args'] = ['--min-split-size=1M', f'--max-connection-per-server={ARIA_SPLIT}', f'--split={ARIA_SPLIT}']
        else:
            print("ℹ️ downloader nativo (USE_ARIA2=0 ou aria2c ausente).")

        downloaded = False
        dl_info = None
        for attempt in (1, 2):
            try:
                dl_info = await _extract_info_async(url, ydl_opts, download=True)
                if dl_info and _downloaded_file(tmpdir, dl_info):
                    downloaded = True
                    break
                raise yt_dlp.utils.DownloadError("download-incomplete: nenhum arquivo de mídia foi concluído")
            except Exception as e:
                last_err = str(e)[:500]
                logger.warning("Download falhou | tentativa=%s", attempt, exc_info=True)
                if "audio-source-limit" in last_err.lower() or "larger than max-filesize" in last_err.lower():
                    break
                if 'ip address is blocked' in last_err.lower():
                    break
                if 'impersonate' in last_err.lower():
                    disable_impersonate()
                    ydl_opts.pop('impersonate', None)
                    continue
                if attempt == 1:
                    if 'requested format is not available' in last_err.lower():
                        ydl_opts['format'] = _generic_fallback(mode, cap_h, can_merge)
                        print(f"Format_id expirou, 2ª chance genérica: {ydl_opts['format']}")
                    if 'cookiefile' in ydl_opts:
                        ydl_opts.pop('cookiefile', None)
                    elif pode_cookies:
                        ydl_opts['cookiefile'] = _cookie_path
                    _configure_youtube_client(ydl_opts, url)
                    continue
                await asyncio.sleep(2)

        if not downloaded:
            await _fail(last_err)
            return

        if mode == 'audio' and info is None:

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
        temp_file = _downloaded_file(tmpdir, dl_info)
        if not temp_file:
            await _fail("download-incomplete: arquivo concluído não foi encontrado")
            return


        _bad_ext = os.path.splitext(temp_file)[1].lower() in (
            '.mhtml', '.html', '.json', '.txt', '.xml')
        if _bad_ext:
            print(f"⚠️ download inválido descartado: {temp_file} "
                  f"({os.path.getsize(temp_file)} bytes)")
            await edit_status(status_msg,
                "❌ Download veio inválido (sem faixa de áudio). "
                "Tente novamente ou atualize o yt-dlp/cookies.")
            stop_action()
            return

        final_path = temp_file
        thumb_path = None

        if mode == 'audio':
            await edit_status(status_msg, "🎧 Preparando música em MP3...")
            t0_conv = time.time()
            try:
                final_path = await _prepare_mp3(temp_file, tmpdir, title, info)
            except AudioTooLargeError:
                await edit_status(status_msg, f"❌ Arquivo muito grande: o MP3 ultrapassa {MAX_UPLOAD_MB} MB. Tente um áudio mais curto.")
                return
            except Exception:
                logger.exception("Falha na conversão para MP3")
                await _fail("audio-conversion: falha ao preparar MP3")
                return
            t_conv = time.time() - t0_conv
            print(f"🎧 MP3 pronto: {t_conv:.1f}s (sem redução automática de qualidade).")

        size_mb = os.path.getsize(final_path) / (1024 * 1024)
        if size_mb > MAX_UPLOAD_MB:
            if USE_LOCAL_API or mode != 'video':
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
        if mode == 'audio':
            thumb_path = await _audio_thumbnail(info, tmpdir)
        try:
            from telegram import InputFile
            from contextlib import ExitStack

            extension = os.path.splitext(final_path)[1].lower()
            if mode == 'audio' and extension in ('.mp3', '.m4a'):
                has_thumb = bool(thumb_path and os.path.exists(thumb_path))

                async def _send_audio():


                    with ExitStack() as st:
                        f = st.enter_context(open(final_path, "rb"))
                        audio_in = InputFile(f, filename=f"{safe_file_name(title)[:80] or 'audio'}.mp3",
                                             read_file_handle=False)
                        th_in = None
                        if has_thumb:
                            try:
                                tf = st.enter_context(open(thumb_path, "rb"))
                                th_in = InputFile(tf, filename="thumb.jpg")
                            except Exception:
                                th_in = None
                        return await context.bot.send_audio(
                            chat_id=chat_id, audio=audio_in, title=title[:100],
                            performer=((info.get("artist") or info.get("uploader")) if info else None),
                            thumbnail=th_in,
                            caption=base,
                            parse_mode='Markdown',
                            write_timeout=300, read_timeout=300,
                        )

                m = await send_with_retry(_send_audio, chat_id, "envio áudio")
                await _marca_tempo(m, t0, t_dl)
            elif mode == 'video' and extension == '.mp4':
                print(f"📤 enviando: {os.path.getsize(final_path)/(1024*1024):.2f}MB")

                async def _send_video():
                    with open(final_path, "rb") as f:
                        video_in = InputFile(
                            f, filename=f"{safe_file_name(title)[:80] or 'video'}.mp4",
                            read_file_handle=False)
                        return await context.bot.send_video(
                            chat_id=chat_id, video=video_in,
                            caption=base,
                            supports_streaming=True,
                            parse_mode='Markdown',
                            write_timeout=600, read_timeout=600,
                        )

                m = await send_with_retry(_send_video, chat_id, "envio vídeo")
                await _marca_tempo(m, t0, t_dl)

            else:
                # WebM/Opus/etc. conservam o formato real, inclusive sem ffmpeg.
                async def _send_document():
                    with open(final_path, "rb") as source:
                        return await context.bot.send_document(
                            chat_id=chat_id,
                            document=InputFile(
                                source, filename=f"{safe_file_name(title)[:80] or 'media'}{extension}",
                                read_file_handle=False),
                            caption=base, parse_mode='Markdown',
                            write_timeout=600, read_timeout=600)
                m = await send_with_retry(_send_document, chat_id, "envio arquivo")
                await _marca_tempo(m, t0, t_dl)

            try:
                from media.fastpath import set_cached
                if mode == 'audio' and getattr(m, 'audio', None):
                    await asyncio.to_thread(set_cached, url, m.audio.file_id, 'audio')
                elif getattr(m, 'video', None):
                    await asyncio.to_thread(set_cached, url, m.video.file_id, 'video',
                               resolution=resolution if cap_h else None)
            except Exception:
                pass

            try:
                await status_msg.delete()
            except Exception:
                pass
        except Exception as e:
            logger.exception("Falha no envio da mídia | chat=%s modo=%s", chat_id, mode)
            await edit_status(status_msg, f"❌ Erro no envio: {md_esc(str(e)[:300])}")
        finally:
            stop_action()
