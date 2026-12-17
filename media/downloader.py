import copy
import ipaddress
import os
import logging
import re
import html
import math
import signal
import socket
import unicodedata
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
from telegram.error import BadRequest, NetworkError, RetryAfter
import subprocess
import threading as _th
import concurrent.futures
from asyncio import Queue
from media.social import (PostAccessError, PostMedia, fetch_post_images, fetch_post_media, media_url,
                          platform, post_kind, resolve_threads_post_url, UA as _UA_EMBED)
from settings import telegram_api_config
from utils import owner_id, restore_ativo
try:
    from metricas import registrar
except ImportError:
    def registrar(nome, segundos):
        pass

logger = logging.getLogger(__name__)


def _registrar_metrica(nome, segundos):
    try:
        registrar(nome, max(0.0, float(segundos)))
    except Exception:
        pass


def carimbar_job(tup):
    return tuple(tup) + (time.monotonic(),)


def registrar_profundidade_fila():
    _registrar_metrica("fila_profundidade", download_queue.qsize())
_monotonic = time.monotonic

def _int_env(key, default):
    try:
        return max(1, int(os.getenv(key, default)))
    except (ValueError, TypeError):
        return default


MAX_WORKERS = _int_env("DL_THREADS", 16)
N_DL_WORKERS = _int_env("DL_WORKERS", 6)
N_FRAGMENTS = _int_env("DL_FRAGMENTS", 8)
ARIA_SPLIT = _int_env("ARIA_SPLIT", 16)
_anon_bloqueado_ate = 0.0
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def find_cookies():
    for p in (os.path.join(BASE_DIR, "cookies.txt"),
              os.path.normpath(os.path.join(BASE_DIR, "..", "cookies.txt"))):
        if os.path.isfile(p):
            return p
    return os.path.join(BASE_DIR, "cookies.txt")


pool_dl = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS)
_JOB_DEADLINE_SECONDS = 45 * 60
pool_busca = concurrent.futures.ThreadPoolExecutor(max_workers=4)
download_queue = Queue(maxsize=100)
active_downloads = set()
cancel_tokens = {}
MAX_JOBS_POR_USUARIO = 5
_conversao_sems = {}
_TMP_BUDGET_MB = _int_env("DL_TMP_BUDGET_MB", 8192)
_TMP_MARGEM_MB = _int_env("DL_TMP_MARGEM_MB", 512)
_TMP_ESPERA_MAX_SEGUNDOS = _int_env("DL_TMP_ESPERA_SEGUNDOS", 900)
_tmp_budget = {}


def _conversao_sem():
    loop = asyncio.get_running_loop()
    sem = _conversao_sems.get(loop)
    if sem is None:
        _conversao_sems.clear()
        sem = _conversao_sems[loop] = asyncio.Semaphore(4)
    return sem
_jobs_por_usuario = {}


def _livre_tmp_mb():
    try:
        return shutil.disk_usage(_tmp_dir()).free // (1024 * 1024)
    except OSError:
        return None


_PREFIXO_TMP_DOWNLOAD = "bot-download-"
_LIMITE_ENTRADAS_SCAN_TMP = 20000


def _escrito_bot_mb():
    total = 0
    entradas = 0
    pilha = []
    with os.scandir(_tmp_dir()) as itens:
        for item in itens:
            entradas += 1
            if entradas > _LIMITE_ENTRADAS_SCAN_TMP:
                break
            try:
                if item.name.startswith(_PREFIXO_TMP_DOWNLOAD) and \
                        item.is_dir(follow_symlinks=False):
                    pilha.append(item.path)
            except OSError:
                continue
    while pilha and entradas <= _LIMITE_ENTRADAS_SCAN_TMP:
        try:
            itens = os.scandir(pilha.pop())
        except OSError:
            continue
        with itens:
            for item in itens:
                entradas += 1
                if entradas > _LIMITE_ENTRADAS_SCAN_TMP:
                    break
                try:
                    if item.is_dir(follow_symlinks=False):
                        pilha.append(item.path)
                    elif item.is_file(follow_symlinks=False):
                        st = item.stat(follow_symlinks=False)
                        blocos = getattr(st, "st_blocks", None)
                        total += blocos * 512 if blocos is not None \
                            else st.st_size
                except OSError:
                    continue
    return total // (1024 * 1024)


class _OrcamentoTmp:
    def __init__(self, teto_mb=None, margem_mb=None, espera_max=None,
                 livre_mb=None, poll=1.0, escrito_mb=None):
        self.usado = 0
        self.cond = asyncio.Condition()
        self.teto_mb = _TMP_BUDGET_MB if teto_mb is None else teto_mb
        self.margem_mb = _TMP_MARGEM_MB if margem_mb is None else margem_mb
        self.espera_max = (_TMP_ESPERA_MAX_SEGUNDOS
                           if espera_max is None else espera_max)
        self.livre_mb = _livre_tmp_mb if livre_mb is None else livre_mb
        self.escrito_mb = _escrito_bot_mb if escrito_mb is None else escrito_mb
        self.poll = poll

    async def adquirir(self, mb):
        inicio = time.monotonic()
        if mb > self.teto_mb:
            logger.warning(
                "Reserva temporária de %sMB maior que o orçamento "
                "configurado de %sMB; download recusado", mb, self.teto_mb)
            _registrar_metrica("tmpfs_espera", time.monotonic() - inicio)
            return None
        limite = time.monotonic() + self.espera_max
        async with self.cond:
            while True:
                livre = self.livre_mb()
                pendente = self.usado
                if self.usado + mb <= self.teto_mb and livre is not None \
                        and livre < self.margem_mb + pendente + mb \
                        and self.usado > 0:
                    try:
                        escrito = self.escrito_mb()
                    except Exception:
                        escrito = 0
                    pendente = max(0, self.usado - max(0, escrito or 0))
                if self.usado + mb <= self.teto_mb and (
                        livre is not None
                        and livre >= self.margem_mb + pendente + mb):
                    self.usado += mb
                    _registrar_metrica("tmpfs_espera",
                                       time.monotonic() - inicio)
                    return mb
                restante = limite - time.monotonic()
                if restante <= 0:
                    logger.warning(
                        "Sem espaço temporário: reserva de %sMB, usado %sMB, "
                        "pendente %sMB, livre %sMB, margem %sMB", mb,
                        self.usado, pendente, livre, self.margem_mb)
                    _registrar_metrica("tmpfs_espera",
                                       time.monotonic() - inicio)
                    return None
                try:
                    await asyncio.wait_for(self.cond.wait(),
                                           min(self.poll, restante))
                except (asyncio.TimeoutError, TimeoutError):
                    pass

    async def liberar(self, mb):
        async with self.cond:
            self.usado = max(0, self.usado - mb)
            self.cond.notify_all()


def _orcamento_tmp():
    loop = asyncio.get_running_loop()
    orc = _tmp_budget.get(loop)
    if orc is None:
        _tmp_budget.clear()
        orc = _tmp_budget[loop] = _OrcamentoTmp()
    return orc


def reservar_job(uid, limite=MAX_JOBS_POR_USUARIO):
    if uid is None:
        return True
    if _jobs_por_usuario.get(uid, 0) >= limite:
        return False
    _jobs_por_usuario[uid] = _jobs_por_usuario.get(uid, 0) + 1
    return True


def liberar_job(uid):
    if uid is None:
        return
    restante = _jobs_por_usuario.get(uid, 0) - 1
    if restante <= 0:
        _jobs_por_usuario.pop(uid, None)
    else:
        _jobs_por_usuario[uid] = restante

user_flood_map = {}
FLOOD_THRESHOLD = 7
MAX_BURST = 2

USE_LOCAL_API, _, MAX_UPLOAD_MB = telegram_api_config()


_SEND_INTERVAL = 1.0
_send_lock = _th.Lock()
_next_allowed_by_chat = {}
_flood_wait_until = 0.0


def parse_flood_wait(err) -> int:
    """Extrai 'retry after N' de erro 429. Retorna 0 se não for flood."""
    try:
        msg = str(err).lower()
        status = getattr(err, "status_code", None)
        if status is None:
            status = getattr(getattr(err, "response", None), "status_code", None)
        if not isinstance(err, RetryAfter) and status != 429 \
                and "too many requests" not in msg \
                and not re.search(r"\b429\b", msg):
            return 0
        retry_after = getattr(err, "retry_after", None)
        if isinstance(retry_after, timedelta):
            retry_after = retry_after.total_seconds()
        if retry_after is not None:
            return max(1, math.ceil(float(retry_after)))
    except Exception:
        return 0
    m = re.search(r"retry after (\d+)", msg)
    return int(m.group(1)) if m else 5


def handle_flood_wait(seconds: int):
    global _flood_wait_until
    with _send_lock:
        _flood_wait_until = max(
            _flood_wait_until, time.time() + max(1, seconds) + 2
        )
    logger.warning(f"⚠️ flood wait: pausando envios por ~{seconds + 2}s")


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


_AGE_RE = re.compile(
    r"age[-_ ]restricted|age[_ -]?gate|confirm your age|verify your age"
    r"|age verification|\bage\b|inappropriate for some users")
_PRIVATE_RE = re.compile(r"\bprivate\b")
_LOGIN_RE = re.compile(
    r"\bsign in\b|\blog ?in\b|login_required|\bnot a bot\b|\bcookies?\b"
    r"|\bauthentication\b|members-only")


def _is_login_error(low):
    if _AGE_RE.search(low) or _PRIVATE_RE.search(low) \
            or "members-only" in low or "join this channel" in low:
        return False
    return bool(_LOGIN_RE.search(low))


def _num(value, default=0.0):
    if isinstance(value, bool):
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _download_error_message(url, error):
    low = str(error or "").lower()
    site = platform(url)
    if "audio-conversion" in low:
        return ("❌ Não consegui preparar a música em MP3.\n"
                "Confira o FFmpeg do servidor e tente novamente. O erro foi registrado nos logs.")
    if "source-limit" in low or "larger than max-filesize" in low:
        return ("❌ O arquivo original é grande demais para processar neste servidor.\n"
                "Tente uma mídia mais curta ou em qualidade menor.")
    if "download-timeout" in low:
        return ("❌ O download demorou demais e foi interrompido.\n"
                "Tente novamente em alguns instantes.")
    if "download-incomplete" in low:
        return ("❌ O download foi interrompido antes de concluir o arquivo.\n"
                "Tente novamente em alguns instantes.")
    if "cannot access local variable" in low:
        return ("❌ O extrator quebrou nessa tentativa (bug interno do yt-dlp).\n"
                "Tente de novo em alguns minutos. Se continuar, o dono pode rodar "
                "/atualizar para atualizar o yt-dlp.")
    if "no video could be found" in low:
        return "❌ Esse post não tem vídeo para baixar."
    if site == "tiktok" and "unsupported url" in low:
        return ("❌ Não consegui baixar esse post do TikTok agora.\n"
                "Tente de novo em alguns minutos.")
    if "private video" in low or "video unavailable" in low or "this video is private" in low:
        return ("❌ Esse vídeo está privado ou indisponível (privado ou removido).\n"
                "Não dá para baixar sem acesso à conta do dono.")
    if "members-only" in low or "join this channel" in low:
        return ("🔒 Esse vídeo é só para membros do canal no YouTube.\n"
                "O bot não consegue acessar conteúdo de membros.")
    if site == "instagram" and ("only available for registered users" in low
                                 or "follow this account" in low
                                 or "only followers" in low):
        return ("❌ Esse conteúdo é só para seguidores da conta no Instagram.\n"
                "Só quem segue a conta consegue ver — o bot acessa sem login.")
    if _PRIVATE_RE.search(low):
        label = {"tiktok": "TikTok", "instagram": "Instagram", "facebook": "Facebook", "x": "X"}.get(site, "o site")
        return (f"❌ Esse conteúdo está privado ou restrito no {label}.\n"
                "Só conteúdo público baixa sem login.")
    if _AGE_RE.search(low):
        return ("❌ Esse conteúdo tem restrição de idade e o bot acessa sem login.\n"
                "Só conteúdo público e sem restrição de idade baixa.")
    if "no video could be found" in low or "no video formats found" in low:
        return ("❌ Não consegui acessar a mídia desse post.\n"
                "Pode estar apagado, privado ou restrito, e nenhuma foto ou vídeo público acessível foi encontrado.")
    if "ip address is blocked" in low:
        label = {"tiktok": "TikTok", "instagram": "Instagram", "facebook": "Facebook", "x": "X"}.get(site, "O site")
        return (f"❌ {label} bloqueou o IP do servidor para esse conteúdo.\n"
                "Não consegui baixar por essa conexão. Tente novamente mais tarde.")
    if site == "instagram" and (any(h in low for h in (
            "empty media response", "video info extraction failed", "http error 400",
            "rate-limit", "redirected")) or _LOGIN_RE.search(low)):
        return ("❌ O Instagram não liberou a mídia desse post para o bot.\n"
                "Isso pode ocorrer por restrição do post ou bloqueio temporário de acesso. "
                "O bot acessa o Instagram sem login. Tente novamente mais tarde.")
    if is_youtube_url(url) and "requested format is not available" in low:
        return ("❌ O YouTube não liberou nenhum formato para esse vídeo.\n"
                "Pode ser bloqueio temporário ou cookies expirados. "
                "O dono do bot pode atualizar os cookies do YouTube enviando cookies.txt no privado do bot.")
    if "requested format is not available" in low:
        label = {"tiktok": "O TikTok", "instagram": "O Instagram",
                 "facebook": "O Facebook", "x": "O X"}.get(site, "A plataforma")
        return (f"❌ {label} não liberou nenhum formato para esse vídeo.\n"
                "Pode ser restrição temporária da plataforma. "
                "Tente de novo em alguns minutos ou outro link.")
    if is_youtube_url(url) and _LOGIN_RE.search(low):
        return ("❌ O YouTube pediu confirmação de acesso.\n"
                "O dono do bot pode atualizar os cookies do YouTube enviando cookies.txt no privado do bot.")
    if site and _LOGIN_RE.search(low):
        return "❌ Esse site exige autenticação ou restringiu o acesso do servidor a essa publicação."
    return None


_ultimo_chat_action = {}


async def _chat_action_loop(bot, chat_id, action):
    try:
        while True:
            chave = (chat_id, action)
            agora = time.monotonic()
            if agora - _ultimo_chat_action.get(chave, 0) >= 4:
                _ultimo_chat_action[chave] = agora
                if len(_ultimo_chat_action) > 500:
                    _ultimo_chat_action.clear()
                    _ultimo_chat_action[chave] = agora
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
    attempt = 0
    floods = 0
    flood_total = 0
    while attempt <= retries:
        await wait_for_send_slot(chat_id)
        try:
            return await coro_factory()
        except Exception as e:
            last = e
            wait = parse_flood_wait(e)
            if wait and floods < 20 and flood_total + wait <= 300:
                floods += 1
                flood_total += wait
                handle_flood_wait(wait)
                continue
            if attempt < retries and _is_transient(e):
                backoff = 2 ** attempt
                logger.warning(f"⚠️ {what} falhou (rede), retry em {backoff}s: {str(e)[:120]}")
                await asyncio.sleep(backoff)
                attempt += 1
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
    owner = owner_id()
    if not update.effective_user or not owner or update.effective_user.id != owner:
        return

    async def _edit(status, text):
        try:
            await status.edit_text(text)
        except Exception:
            pass
    if (getattr(doc, 'file_size', None) or 0) > 2 * 1024 * 1024:
        await msg.reply_text("❌ Grande demais para cookies.txt (máximo 2 MB).")
        return

    try:
        status = await msg.reply_text("🍪 Validando cookies...")
    except Exception:
        return
    try:
        tg = await context.bot.get_file(doc.file_id)
        raw = bytes(await tg.download_as_bytearray())
        if len(raw) > 2 * 1024 * 1024:
            await _edit(status, "❌ Grande demais para cookies.txt.")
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
            await _edit(status,
                "❌ Arquivo sem cookies. Exporte logado no youtube.com "
                "(extensão 'Get cookies.txt LOCALLY').")
            return

        dest = find_cookies()


        agora = int(time.time())
        try:
            yt = [c for c in all_c
                  if _cookie_vivo(c, agora) and any(
                      (c.domain or '').lstrip('.').lower() == dominio
                      or (c.domain or '').lower().endswith('.' + dominio)
                      for dominio in ('youtube.com', 'google.com'))]
            descartados = len(all_c) - len(yt)
            if not yt:
                await _edit(status,
                    "❌ Nenhum cookie válido do youtube/google nesse arquivo. "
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
            await _edit(status, f"❌ Não consegui salvar os cookies (`{str(e)[:120]}`).")
            return
        _cookies_cache.clear()
        extra = f" ({descartados} descartados: expirados ou de outros sites)" if descartados > 0 else ""
        await _edit(status,
            f"✅ cookies.txt substituído ({len(yt)} cookies do youtube/google).{extra}\n"
            f"Vale na hora, sem reiniciar.")
    except Exception as e:
        await _edit(status,
            f"❌ Cookies inválidos (`{str(e)[:120]}`). Precisa ser Netscape, não JSON.")


def truncate_caption(text, limit=1024):
    """Corta legenda no limite do Telegram."""
    if not text:
        return ""
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    unidades = 0
    fim = 0
    for ch in text:
        largura = 2 if ord(ch) > 0xFFFF else 1
        if unidades + largura > limit - 3:
            break
        unidades += largura
        fim += 1
    cut = text[:fim]
    cut = re.sub(r"&[#\w]*$", "", cut)
    while cut.endswith("\\") and len(cut) - len(cut.rstrip("\\")) % 2:
        cut = cut[:-1]
    while cut and (cut[-1] == "\u200d" or unicodedata.combining(cut[-1])
                   or cut[-1] in "\ufe0e\ufe0f"
                   or "\U0001f3fb" <= cut[-1] <= "\U0001f3ff"):
        cut = cut[:-1]
    if cut.endswith("\u200d"):
        cut = cut[:-1]
    indicators = sum(1 for ch in cut if "\U0001f1e6" <= ch <= "\U0001f1ff")
    if indicators % 2 and cut:
        cut = cut[:-1]
    bold = []
    i = 0
    while i < len(cut):
        if cut[i] == "\\":
            i += 2
        elif cut.startswith("**", i):
            bold.append(i)
            i += 2
        else:
            i += 1
    if len(bold) % 2:
        cut = cut[:bold[-1]]
    return cut.rstrip() + "..."


def resize_thumb_file(path, max_side=320, max_kb=190):
    """Prepara uma capa JPEG válida; capa inválida não impede o envio da música."""
    staging = None
    try:
        from PIL import Image, ImageOps
        with Image.open(path) as source:
            if source.width * source.height > 20_000_000:
                return None
            img = ImageOps.exif_transpose(source).convert('RGB')
        limit = max_kb * 1024
        sides = []
        side = max_side
        while side >= 48:
            sides.append(side)
            side = int(side * 0.75)
        fd, staging = tempfile.mkstemp(
            prefix=".thumb-", suffix=".jpg",
            dir=os.path.dirname(os.path.abspath(path)))
        os.close(fd)
        for side in sides:
            candidate = img.copy()
            candidate.thumbnail((side, side))
            for quality in (85, 70, 55, 40, 25, 15):
                candidate.save(staging, "JPEG", quality=quality)
                if os.path.getsize(staging) > limit:
                    continue
                with Image.open(staging) as check:
                    check.verify()
                os.replace(staging, path)
                staging = None
                return path
        return None
    except Exception as e:
        logger.warning(f"⚠️ thumb resize falhou: {str(e)[:100]}")
        return None
    finally:
        if staging:
            try:
                os.unlink(staging)
            except OSError:
                pass


def has_aria2c() -> bool:
    return _has_cmd("aria2c")


def has_ffmpeg() -> bool:
    return _has_cmd("ffmpeg")


_has_cmd_cache = {}
_HAS_CMD_TTL = 60.0


def _has_cmd(nome: str) -> bool:
    now = time.monotonic()
    cached = _has_cmd_cache.get(nome)
    if cached and now - cached[0] < _HAS_CMD_TTL:
        return cached[1]
    result = shutil.which(nome) is not None
    _has_cmd_cache[nome] = (now, result)
    return result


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
    except Exception as e:
        logger.warning("cookies.txt ilegível: %s", e)
        return None
    total = yt = ig = 0
    for c in jar:
        total += 1
        d = (c.domain or '').lstrip('.').lower()
        if d in ('youtube.com', 'google.com') \
                or d.endswith(('.youtube.com', '.google.com')):
            yt += 1
        if d == 'instagram.com' or d.endswith('.instagram.com'):
            ig += 1
    return total, yt, ig


_COOKIES_AUTH = {"SID", "HSID", "SSID", "APISID", "SAPISID",
                 "__Secure-1PSID", "__Secure-3PSID"}


def cookies_dias_restantes(path=None, now=None):
    path = path or find_cookies()
    rows = []
    try:
        with open(path, encoding='utf-8', errors='ignore') as handle:
            for line in handle:
                line = line.rstrip('\n')
                if line.startswith('#HttpOnly_'):
                    line = line[len('#HttpOnly_'):]
                fields = line.split('\t')
                if len(fields) >= 7 and not line.startswith('#'):
                    rows.append((fields[5], fields[0], fields[4]))
    except OSError:
        return None
    if not rows:
        try:
            jar = http.cookiejar.MozillaCookieJar(path)
            jar.load(ignore_discard=True, ignore_expires=True)
            rows = [(c.name, c.domain, c.expires) for c in jar]
        except Exception:
            return None
    newest = {}
    for name, raw_domain, raw_expires in rows:
        domain = (raw_domain or '').lstrip('.').lower()
        if name not in _COOKIES_AUTH or not raw_expires:
            continue
        if not any(domain == d or domain.endswith('.' + d)
                   for d in ('youtube.com', 'google.com')):
            continue
        key = name
        try:
            expires = int(raw_expires)
        except (TypeError, ValueError):
            continue
        newest[key] = max(expires, newest.get(key, expires))
    if not newest:
        return None
    return (min(newest.values()) - (now or int(time.time()))) / 86400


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
    def _usable(path, reject_symlink):
        try:
            if reject_symlink and os.path.islink(path):
                return False
            os.makedirs(path, exist_ok=True)
            if reject_symlink and os.path.islink(path):
                return False
            if not os.path.isdir(path) or not os.access(path, os.W_OK | os.X_OK):
                return False
            fd, probe = tempfile.mkstemp(prefix=".probe-", dir=path)
            os.close(fd)
            os.unlink(probe)
            return True
        except Exception:
            return False

    env = (os.getenv("BOT_TMPDIR") or "").strip()
    if env and _usable(env, reject_symlink=False):
        return env
    for cand in ("/dev/shm/bot-tmp", "/run/user/1000/bot-tmp"):
        if _usable(cand, reject_symlink=True):
            return cand
    return None


_TMP_BASE = _tmp_base()


def _tmp_dir():
    if (_TMP_BASE and os.path.isdir(_TMP_BASE)
            and os.access(_TMP_BASE, os.W_OK | os.X_OK)
            and not (_TMP_BASE in ("/dev/shm/bot-tmp", "/run/user/1000/bot-tmp")
                     and os.path.islink(_TMP_BASE))):
        return _TMP_BASE
    base = _tmp_base()
    return base or "/tmp"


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
    if not is_youtube_url(url):
        return opts
    if opts.get('cookiefile'):
        opts['extractor_args'] = {'youtube': {'player_client': ['web_embedded', 'tv_samsung', 'visionos', 'android', 'web']}}
    else:
        args = opts.get('extractor_args')
        if isinstance(args, dict):
            args.pop('youtube', None)
            if not args:
                opts.pop('extractor_args', None)
    return opts


def base_ydl_opts(extra=None, url=None) -> dict:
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
    if url and is_youtube_url(url) and os.path.exists(cp := find_cookies()):
        opts['cookiefile'] = cp
    if extra:
        opts.update(extra)
    return opts


def safe_file_name(name):
    return re.sub(r'[\\/*?:"<>|]', "", name).strip()


def md_esc(t):
    return re.sub(r'([\\_*`\[\])])', r'\\\1', t or '')


def txt(t):
    return html.unescape(t or '')


class DownloadProgressBar:
    def __init__(self, loop, message):
        self.loop = loop
        self.message = message
        self.last_update = 0
        self.start = time.time()
        self._edit_pending = False
        self._queued_edit = None
        self._finished = False

    def __call__(self, d):
        status = d.get('status')
        if status == 'downloading':
            self._finished = False
        now = time.time()
        if now - self.last_update < 5.0 and status == 'downloading':
            return

        text = None
        if status == 'downloading':
            downloaded = _num(d.get('downloaded_bytes'))
            total = _num(d.get('total_bytes')) or _num(d.get('total_bytes_estimate'))
            speed = _num(d.get('speed'))
            eta = _num(d.get('eta'))
            frag_i = int(_num(d.get('fragment_index')))
            frag_n = int(_num(d.get('fragment_count')))

            mb_down = downloaded / (1024 * 1024)
            if total > 0:
                percent = min(100.0, max(0.0, downloaded / total * 100))
                bar = '█' * int(percent / 10) + '░' * (10 - int(percent / 10))
                text = f"🚀 **Baixando...**\n`[{bar}] {percent:.1f}%` ({mb_down:.1f}MB)"
            elif frag_i and frag_n:
                percent = min(100.0, max(0.0, frag_i / frag_n * 100))
                bar = '█' * int(percent / 10) + '░' * (10 - int(percent / 10))
                text = f"🚀 **Baixando...**\n`[{bar}] parte {frag_i}/{frag_n}` ({mb_down:.1f}MB)"
            else:
                text = f"🚀 **Baixando...** `{mb_down:.1f}MB`"
            if speed:
                text += f"\n⚡ `{speed / (1024*1024):.1f} MB/s`"
                if eta:
                    text += f" • ⏳ `{int(eta)}s`"
            self.last_update = now
            self._schedule_edit(text)
        elif status == 'finished':
            self.last_update = now
            self._schedule_edit("🔧 **Finalizando...** (convertendo/enviando)",
                                force=True)

    def _schedule_edit(self, text, force=False):
        if force:
            self._finished = True
        elif self._finished:
            return
        if self._edit_pending:
            if force:
                self._queued_edit = text
            return
        self._edit_pending = True
        try:
            asyncio.run_coroutine_threadsafe(self.safe_edit(text), self.loop)
        except Exception:
            self._edit_pending = False

    async def safe_edit(self, text):
        try:
            if getattr(self.message, 'caption', None) is not None:
                await self.message.edit_caption(text, parse_mode='Markdown')
            else:
                await self.message.edit_text(text, parse_mode='Markdown')
        except Exception:
            pass
        finally:
            self._edit_pending = False
            queued, self._queued_edit = self._queued_edit, None
            if queued and queued != text:
                self._schedule_edit(queued, force=True)


async def edit_status(msg, text, parse_mode='Markdown'):
    try:
        if getattr(msg, 'caption', None) is not None:
            await msg.edit_caption(text, parse_mode=parse_mode)
        else:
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
        *cmd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    async def _drain(stream, keep):
        tail = bytearray()
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return bytes(tail)
            if keep:
                tail.extend(chunk)
                del tail[:-65536]

    readers = [asyncio.create_task(_drain(process.stdout, False)),
               asyncio.create_task(_drain(process.stderr, True))]
    limite = None if timeout is None else time.monotonic() + timeout
    try:
        _, stderr = await asyncio.wait_for(
            asyncio.gather(*readers), timeout)
        restante = None if limite is None else limite - time.monotonic()
        if restante is not None and restante <= 0:
            raise asyncio.TimeoutError
        await asyncio.wait_for(process.wait(), restante)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        try:
            process.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(
                asyncio.gather(process.wait(), *readers,
                               return_exceptions=True), 5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            for reader in readers:
                reader.cancel()
        raise
    if process.returncode:
        raise subprocess.CalledProcessError(
            process.returncode, cmd, b"", stderr)


class AudioTooLargeError(ValueError):
    pass


def _remaining(deadline, cap):
    if deadline is None:
        return cap
    return min(cap, deadline - time.monotonic())


async def _acquire_conversao(deadline):
    sem = _conversao_sem()
    if deadline is None:
        await sem.acquire()
        return sem
    restante = deadline - time.monotonic()
    if restante <= 0:
        raise RuntimeError(
            "download-timeout: limite de tempo do download excedido "
            "aguardando conversão")
    try:
        await asyncio.wait_for(sem.acquire(), restante)
    except asyncio.TimeoutError:
        raise RuntimeError(
            "download-timeout: limite de tempo do download excedido "
            "aguardando conversão") from None
    return sem


async def _prepare_mp3(source, tmpdir, title, info, deadline=None):
    sem = await _acquire_conversao(deadline)
    try:
        return await _prepare_mp3_locked(source, tmpdir, title, info, deadline)
    finally:
        sem.release()


async def _prepare_mp3_locked(source, tmpdir, title, info, deadline=None):
    """Converte uma vez em alta qualidade; MP3 existente nunca é recodificado."""
    if os.path.splitext(source)[1].lower() == '.mp3':
        return source
    if not has_ffmpeg():
        raise RuntimeError("audio-conversion: FFmpeg não está instalado")
    timeout = _remaining(deadline, 1800)
    if timeout <= 0:
        raise RuntimeError("download-timeout: limite de tempo do download excedido")
    output = os.path.join(tmpdir, 'audio.mp3')
    title = str(title or 'audio')
    cmd = ['ffmpeg', '-nostdin', '-y', '-loglevel', 'error', '-i', source,
           '-map', '0:a:0', '-vn', '-c:a', 'libmp3lame', '-q:a', '0',
           '-id3v2_version', '3', '-metadata', f'title={title[:200]}']
    info = info if isinstance(info, dict) else {}
    artist = info.get('artist') or info.get('uploader')
    if artist:
        cmd.extend(['-metadata', f'artist={str(artist)[:200]}'])
    cmd.append(output)
    conversion = asyncio.create_task(_run_ffmpeg(cmd, timeout=timeout))
    try:
        while not conversion.done():
            await asyncio.wait((conversion,), timeout=0.5)
            if deadline is not None and time.monotonic() > deadline:
                raise RuntimeError(
                    "download-timeout: limite de tempo do download excedido")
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


def _ip_do_host(host):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if re.fullmatch(r"[0-9a-fx.]+", host) and any(c.isdigit() for c in host):
        try:
            return ipaddress.ip_address(socket.inet_aton(host))
        except (OSError, ValueError):
            return ipaddress.ip_address("0.0.0.0")
    return None


_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _endereco_publico(address, fake_ip=False):
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    if fake_ip and address in _FAKE_IP_NET:
        return True
    return (address.is_global and not address.is_private
            and not address.is_loopback and not address.is_link_local
            and not address.is_multicast and not address.is_reserved
            and not address.is_unspecified)


def _host_publico(host):
    if not host or "%" in host:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    address = _ip_do_host(host)
    return address is None or _endereco_publico(address)


def _partes_url(url, https_only=False):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
        if (parsed.scheme not in ("http", "https") or not host
                or parsed.username or parsed.password
                or (https_only and (parsed.scheme != "https"
                                    or port not in (None, 443)))):
            return None
    except ValueError:
        return None
    if not _host_publico(host):
        return None
    return host, port or (443 if parsed.scheme == "https" else 80)


def url_publica(url):
    return _partes_url(url) is not None


def _public_https_url(url):
    return _partes_url(url, https_only=True) is not None


async def _dns_publico(host, port=443):
    if not _host_publico(host):
        return False
    if _ip_do_host(host) is not None:
        return True
    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host, port,
                              type=socket.SOCK_STREAM),
            timeout=5)
    except asyncio.CancelledError:
        raise
    except Exception:
        return False
    enderecos = {info[4][0] for info in infos if info[4]}
    if not enderecos:
        return False
    try:
        return all(_endereco_publico(
            ipaddress.ip_address(str(e).split("%", 1)[0]), fake_ip=True)
            for e in enderecos)
    except ValueError:
        return False


async def url_publica_com_dns(url):
    partes = _partes_url(url)
    if partes is None:
        return False
    host, port = partes
    return await _dns_publico(host, port)


async def info_urls_publicas(info):
    if not isinstance(info, dict):
        return True
    fontes = [info]
    entries = info.get("entries")
    if isinstance(entries, (list, tuple)):
        fontes.extend(e for e in entries if isinstance(e, dict))
    vistos = set()
    for fonte in fontes:
        for key in ("webpage_url", "original_url"):
            url = fonte.get(key)
            if not (isinstance(url, str)
                    and url.startswith(("http://", "https://"))):
                continue
            partes = _partes_url(url)
            if partes is None:
                return False
            if partes in vistos:
                continue
            vistos.add(partes)
            if not await _dns_publico(*partes):
                return False
    return True


async def _audio_thumbnail(info, tmpdir):
    url = (info or {}).get('thumbnail') if isinstance(info, dict) else None
    if not _public_https_url(url):
        return None
    try:
        return await asyncio.wait_for(_audio_thumbnail_locked(url, tmpdir), timeout=20)
    except Exception:
        return None


async def _audio_thumbnail_locked(url, tmpdir):
    if not await _dns_publico((urlparse(url).hostname or "").lower()):
        return None
    try:
        chunks, size = [], 0
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            async with client.stream('GET', url) as response:
                if response.is_redirect:
                    return None
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > 3 * 1024 * 1024:
                        return None
                    chunks.append(chunk)
        path = os.path.join(tmpdir, 'cover.jpg')
        with open(path, 'wb') as target:
            target.write(b''.join(chunks))
        return await asyncio.to_thread(resize_thumb_file, path)
    except (httpx.HTTPError, OSError, ValueError):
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


class _SourceSizeGuard:
    def __init__(self, limit, shared=None, directory=None):
        self.limit = limit
        self.shared = shared if shared is not None else {}
        self.directory = directory
        self._last_dir_check = 0.0
        self._lock = _th.Lock()

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def reset(self):
        with self._lock:
            self.shared.clear()
            self._last_dir_check = 0.0

    def __call__(self, progress):
        if not isinstance(progress, dict):
            return
        downloaded = _num(progress.get("downloaded_bytes"))
        info_dict = progress.get("info_dict")
        name = (progress.get("filename") or progress.get("tmpfilename")
                or (info_dict.get("_filename")
                    if isinstance(info_dict, dict) else None))
        with self._lock:
            if name:
                self.shared[name] = max(downloaded, self.shared.get(name, 0))
                total = sum(self.shared.values())
            else:
                total = downloaded
            exceeded = total > self.limit
            check_dir = False
            if not exceeded and self.directory:
                now = time.monotonic()
                if now - self._last_dir_check >= 0.5:
                    self._last_dir_check = now
                    check_dir = True
        if not exceeded and check_dir:
            exceeded = _dir_size(self.directory) > self.limit
        if exceeded:
            raise yt_dlp.utils.DownloadCancelled(
                "source-limit: original excede o limite de processamento")


def _source_size_guard(limit, shared=None, directory=None):
    return _SourceSizeGuard(limit, shared, directory)


def _video_source_limit(duration=0):
    if USE_LOCAL_API:
        return MAX_UPLOAD_MB * 1024 * 1024
    if duration and _fits_budget(MAX_UPLOAD_MB + 1, duration, 'video'):
        return max(8 * MAX_UPLOAD_MB, 512) * 1024 * 1024
    if not duration:
        return max(4 * MAX_UPLOAD_MB, 256) * 1024 * 1024
    return MAX_UPLOAD_MB * 1024 * 1024


def _dir_size(path):
    try:
        names = os.listdir(path)
    except OSError:
        return 0
    downloading = any(name.endswith(('.part', '.aria2')) or '.f' in name
                      for name in names)
    parciais = {name[:-len(ext)] for name in names
                for ext in ('.part', '.aria2') if name.endswith(ext)}
    total = 0
    for name in names:
        if downloading and name not in parciais and re.fullmatch(
                r'media\.(mp4|mkv|webm|mov|m4a|mp3|opus|ogg)', name):
            continue
        try:
            total += os.path.getsize(os.path.join(path, name))
        except OSError:
            pass
    return total


def _external_downloader_pids(directory):
    needle = os.fsencode(os.path.abspath(directory))
    try:
        pids = os.listdir('/proc')
    except OSError:
        return []
    found = []
    for pid in pids:
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as handle:
                cmdline = handle.read()
            if b'aria2c' in cmdline and needle in cmdline:
                found.append(int(pid))
        except (OSError, ValueError):
            continue
    return found


def _kill_external_downloaders(directory, grace=1.0):
    if not directory:
        return
    pids = _external_downloader_pids(directory)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if not pids:
        return

    def _escalar():
        vivos = set(_external_downloader_pids(directory))
        for pid in pids:
            if pid in vivos:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

    timer = _th.Timer(grace, _escalar)
    timer.daemon = True
    timer.start()


_extract_sems = {}


def _extract_sem():
    loop = asyncio.get_running_loop()
    sem = _extract_sems.get(loop)
    if sem is None:
        _extract_sems.clear()
        sem = _extract_sems[loop] = asyncio.Semaphore(8)
    return sem


async def _extract_info_async(url, opts, download, info=None, deadline=None):
    stopped = _th.Event()
    if deadline is None:
        deadline = time.monotonic() + _JOB_DEADLINE_SECONDS
    snapshot = dict(opts)
    if not is_youtube_url(url):
        snapshot.pop('cookiefile', None)
    if not download:
        snapshot['socket_timeout'] = min(_num(snapshot.get('socket_timeout')) or 20, 10)
    capture = _DownloadLog(snapshot.get('logger'))
    snapshot['logger'] = capture

    def check_cancel(_):
        if time.monotonic() > deadline:
            raise yt_dlp.utils.DownloadCancelled(
                'download-timeout: limite de tempo do download excedido')
        if stopped.is_set():
            raise yt_dlp.utils.DownloadCancelled('Download cancelado')

    hooks = snapshot.get('progress_hooks') or []
    snapshot['progress_hooks'] = [check_cancel, *hooks]
    snapshot['postprocessor_hooks'] = [check_cancel,
                                       *(snapshot.get('postprocessor_hooks') or [])]
    external = bool(download and snapshot.get('external_downloader'))
    outtmpl = snapshot.get('outtmpl') or ''
    directory = os.path.dirname(outtmpl) if isinstance(outtmpl, str) else ''
    guard_limit = next((h.limit for h in hooks
                        if isinstance(h, _SourceSizeGuard)), None)
    if external and guard_limit is None:
        guard_limit = _num(snapshot.get('max_filesize')) or None

    def extract():
        check_cancel(None)
        with yt_dlp.YoutubeDL(snapshot) as ydl:
            if info is not None:
                result = ydl.process_ie_result(copy.deepcopy(info), download=download)
            else:
                result = ydl.extract_info(url, download=download)
            if download and capture.limit_error:
                raise yt_dlp.utils.DownloadError(capture.limit_error)
            return result

    if time.monotonic() > deadline:
        raise yt_dlp.utils.DownloadError(
            'download-timeout: limite de tempo do download excedido')
    sem = _extract_sem()
    restante = deadline - time.monotonic()
    if restante <= 0:
        raise yt_dlp.utils.DownloadError(
            'download-timeout: limite de tempo do download excedido')
    try:
        await asyncio.wait_for(sem.acquire(), restante)
    except asyncio.TimeoutError:
        raise yt_dlp.utils.DownloadError(
            'download-timeout: limite de tempo do download excedido') from None
    try:
        future = asyncio.get_running_loop().run_in_executor(pool_dl, extract)
    except BaseException:
        sem.release()
        raise
    future.add_done_callback(lambda _f: sem.release())
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stopped.set()
                if external:
                    _kill_external_downloaders(directory)
                raise yt_dlp.utils.DownloadError(
                    'download-timeout: limite de tempo do download excedido')
            wait = min(remaining, 0.5) if external else remaining
            done, _ = await asyncio.wait({future}, timeout=wait)
            if done:
                return future.result()
            if external and guard_limit and directory \
                    and _dir_size(directory) > guard_limit:
                stopped.set()
                _kill_external_downloaders(directory)
                await asyncio.wait({future}, timeout=5)
                raise yt_dlp.utils.DownloadError(
                    'source-limit: original excede o limite de processamento')
    except asyncio.CancelledError:
        stopped.set()
        if external:
            _kill_external_downloaders(directory)
        await asyncio.wait({future}, timeout=2)
        raise


async def _comprimir(final_path, tmpdir, duracao, deadline=None):
    if USE_LOCAL_API:
        return None
    sem = await _acquire_conversao(deadline)
    try:
        return await _comprimir_locked(final_path, tmpdir, duracao, deadline)
    finally:
        sem.release()


async def _comprimir_locked(final_path, tmpdir, duracao, deadline=None):
    saida = os.path.join(tmpdir, "compactado.mp4")
    orc_mb = MAX_UPLOAD_MB - 3
    duracao = _num(duracao)
    if duracao > 0:
        vkbps = int(orc_mb * 8192 / duracao - 128)
        if vkbps < 900:
            logger.info(f"🗜️ compressão recusada: {vkbps}kbps ficaria ruim p/ {duracao:.0f}s")
            return None
    else:
        vkbps = 1500
    cands = []
    if await asyncio.to_thread(_tem_encoder, 'h264_nvenc'):
        cands.append(['-c:v', 'h264_nvenc', '-preset', 'p4', '-b:v', f'{vkbps}k',
                      '-maxrate', f'{vkbps * 2}k', '-bufsize', f'{vkbps * 4}k'])
    cands.append(['-c:v', 'libx264', '-preset', 'veryfast', '-b:v', f'{vkbps}k',
                  '-maxrate', f'{vkbps * 2}k', '-bufsize', f'{vkbps * 4}k'])
    for cv in cands:
        timeout = _remaining(deadline, 900)
        if timeout <= 0:
            return None
        try:
            os.unlink(saida)
        except OSError:
            pass
        cmd = ['ffmpeg', '-nostdin', '-y', '-loglevel', 'error',
               '-i', final_path, '-map', '0:v:0', '-map', '0:a:0?',
               '-vf', "scale='min(1280,iw)':-2"] + cv + [
            '-movflags', '+faststart', '-c:a', 'aac', '-b:a', '128k', saida]
        try:
            await _run_ffmpeg(cmd, timeout=timeout)
            mb = os.path.getsize(saida) / (1024 * 1024) if os.path.exists(saida) else 0
            logger.info(f"🗜️ comprimido ({cv[1]}): {mb:.1f}MB")
            if 0 < mb <= MAX_UPLOAD_MB:
                return saida
        except Exception as e:
            logger.warning(f"compressão falhou ({cv[1]}): {str(e)[:150]}")
        try:
            os.unlink(saida)
        except OSError:
            pass
    return None


def _entries_of(info):
    if not isinstance(info, dict):
        return []
    entries = info.get('entries')
    if entries is None:
        return []
    try:
        lista = [e for e in entries if isinstance(e, dict)]
    except TypeError:
        return []
    if not isinstance(entries, list):
        info['entries'] = lista
    return lista


def _first_entry(info):
    """Se o extract voltou playlist/carrossel, usa o 1º item útil."""
    for entry in _entries_of(info):
        if entry.get('formats') or entry.get('url'):
            return entry
    return info


def _entry_has_video(entry) -> bool:
    if not isinstance(entry, dict):
        return False
    url = entry.get('url')
    if isinstance(url, str) and url.startswith('http') and (
            entry.get('ext') in ('mp4', 'webm', 'mov', 'mkv')
            or entry.get('vcodec') not in (None, 'none')):
        return True
    formats = entry.get('formats')
    if isinstance(formats, (list, tuple)):
        for f in formats:
            if (isinstance(f, dict) and (f.get('vcodec') or 'none') != 'none'
                    and isinstance(f.get('url'), str)
                    and f['url'].startswith('http')):
                return True
    return False


def _info_has_video(info) -> bool:
    return _entry_has_video(info) or any(
        _entry_has_video(e) for e in _entries_of(info))


def _largest_thumb_url(entry):
    """Maior thumbnail do item (p/ foto é tudo que o yt-dlp entrega)."""
    if not isinstance(entry, dict):
        return None
    best = None
    thumbs = entry.get('thumbnails')
    if isinstance(thumbs, (list, tuple)):
        for t in thumbs:
            if not isinstance(t, dict):
                continue
            u = t.get('url')
            if not isinstance(u, str) or not u.startswith('http'):
                continue
            score = _num(t.get('width')) * _num(t.get('height'))
            if best is None or score > best[0]:
                best = (score, u)
    if best:
        return best[1]
    th = entry.get('thumbnail')
    return th if isinstance(th, str) and th.startswith('http') else None


def _collect_photo_urls(info, limit=10):
    """Aceita arquivos de imagem; thumbnails isoladas não comprovam uma foto."""
    urls = []
    entries = _entries_of(info)
    items = entries if entries else [info]
    for e in items:
        if not isinstance(e, dict) or _entry_has_video(e):
            continue
        direct = e.get('url') if isinstance(e.get('url'), str) else ''
        image_ext = e.get('ext') in ('jpg', 'jpeg', 'png', 'webp')
        image_path = urlparse(direct).path.lower().endswith(
            ('.jpg', '.jpeg', '.png', '.webp'))
        u = direct if direct.startswith(('http://', 'https://')) and (
            image_ext or image_path) else None
        if not u and image_ext:
            u = _largest_thumb_url(e)
        if u and u not in urls:
            urls.append(u)
        if len(urls) >= limit:
            break
    return urls


class _ItensPost(list):
    total = 0


def _metadata_post_media(info, url):
    """Carrossel do yt-dlp também preserva tipos e ordem, sem usar capas de vídeo."""
    site = platform(url)
    entries = _entries_of(info)
    if len(entries) < 2 or not site:
        return []
    items = _ItensPost()
    items.total = len(entries)
    for entry in entries:
        author = next((v for v in (entry.get('uploader_id'),
                                   entry.get('uploader'),
                                   info.get('uploader_id'),
                                   info.get('uploader'))
                       if isinstance(v, str) and v), '')
        if _entry_has_video(entry):
            formats = entry.get('formats')
            candidates = [f for f in formats
                          if isinstance(f, dict)
                          and f.get('vcodec') not in (None, 'none')
                          and f.get('acodec') not in (None, 'none')
                          and f.get('ext') == 'mp4'
                          and media_url(f.get('url'), site, 'video')] \
                if isinstance(formats, (list, tuple)) else []
            best = max(candidates, key=lambda f: (
                _num(f.get('height')), _num(f.get('tbr')))) if candidates else {}
            direct = best.get('url') or (
                entry.get('url') if entry.get('acodec') != 'none' else '')
            media = media_url(direct, site, 'video')
            if media:
                items.append(PostMedia('video', media, author))
        else:
            photos = _collect_photo_urls(entry)
            media = media_url(photos[0], site, 'photo') if photos else ''
            if media:
                items.append(PostMedia('photo', media, author))
    return items


async def _send_post_photos(context, chat_id, status_msg, title, url, urls, stop_action, failure_reason=None, deadline=None):
    if deadline is None:
        deadline = _monotonic() + _JOB_DEADLINE_SECONDS
    if not urls:
        try:
            urls = await asyncio.wait_for(
                fetch_post_images(url),
                timeout=max(0, deadline - _monotonic()))
        except asyncio.TimeoutError:
            urls = []
            failure_reason = 'download-timeout: limite de tempo do download excedido'
        except PostAccessError as error:
            logger.warning('Post bloqueado pela plataforma | site=%s | motivo=%s',
                           platform(url), error.reason)
            await edit_status(status_msg,
                '📸 Esse post possui restrição de idade no Instagram e não foi liberado para download sem login.'
                if error.reason == 'age_restricted' else
                '📸 O Instagram restringiu o acesso a esse post e não liberou a mídia na consulta sem login.')
            stop_action()
            return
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
                                  [PostMedia('photo', u) for u in urls], stop_action,
                                  deadline=deadline):
        await edit_status(status_msg, "❌ Achei os links, mas nenhuma mídia válida baixou. Tente de novo.")
        stop_action()


async def _download_post_item(client, item, url, path, deadline=None):
    """Streaming limitado, sem carregar vídeos inteiros na memória ou recomprimir."""
    site = platform(url)
    direct = media_url(item.url, site, item.kind)
    limit = (32 if item.kind == 'photo' else MAX_UPLOAD_MB) * 1024 * 1024
    for _ in range(5):
        if deadline is not None and _monotonic() > deadline:
            raise TimeoutError(
                'download-timeout: limite de tempo do download excedido')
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
                    if deadline is not None and _monotonic() > deadline:
                        raise TimeoutError(
                            'download-timeout: limite de tempo do download excedido')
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


async def _send_post_media(context, chat_id, status_msg, title, url, items, stop_action, *, started_at=None, deadline=None, total_esperado=None):
    """Preserva a ordem de carrosséis, dividindo em grupos de até dez mídias."""
    from telegram import InputFile, InputMediaPhoto, InputMediaVideo
    from contextlib import ExitStack
    if not items:
        return False
    total_esperado = max(total_esperado or 0, getattr(items, 'total', 0) or 0, len(items))
    items = items[:20]
    started_at = time.time() if started_at is None else started_at
    if deadline is None:
        deadline = _monotonic() + _JOB_DEADLINE_SECONDS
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
    # Só o servidor na mesma máquina pode ler os arquivos temporários diretamente.
    bot = getattr(context, 'bot', None)
    local_paths = (USE_LOCAL_API and getattr(bot, 'local_mode', False) is True
                   and urlparse(str(getattr(bot, 'base_url', ''))).hostname
                   in ('localhost', '127.0.0.1', '::1'))
    sent = []
    fetched = 0
    fetched_kinds = []
    base = None
    encerrar = False
    with tempfile.TemporaryDirectory(prefix='bot-download-', dir=_tmp_dir()) as tmpdir:
        try:
            async with httpx.AsyncClient(
                    timeout=min(60, max(1, deadline - _monotonic())),
                    headers={'User-Agent': _UA_EMBED,
                             'Referer': f'https://{urlparse(url).hostname}/'}) as client:
                sem = asyncio.Semaphore(4)

                async def _fetch_one(i, item):
                    async with sem:
                        return await _fetch_one_locked(i, item)

                async def _fetch_one_locked(i, item):
                    path = os.path.join(tmpdir, f'media{i}.jpg' if item.kind == 'photo' else f'media{i}.mp4')
                    try:
                        await _download_post_item(client, item, url, path)
                        return (item.kind, path)
                    except Exception as e:
                        logger.warning("Item %s do post falhou, retry: %s", i + 1, e)
                    if _monotonic() > deadline:
                        return None
                    try:
                        await asyncio.sleep(min(1.5, max(0, deadline - _monotonic())))
                        await _download_post_item(client, item, url, path)
                        return (item.kind, path)
                    except Exception as e:
                        logger.warning('Item %s/%s de %s falhou: %s', i + 1, len(items), platform(url), e)
                        if os.path.isfile(path):
                            os.remove(path)
                        return None

                for offset in range(0, len(items), 10):
                    if _monotonic() > deadline:
                        raise RuntimeError(
                            'download-timeout: limite de tempo do download excedido')
                    batch_items = items[offset:offset + 10]
                    try:
                        results = await asyncio.wait_for(
                            asyncio.gather(*(_fetch_one(offset + i, item)
                                             for i, item in enumerate(batch_items))),
                            timeout=max(0, deadline - _monotonic()))
                    except asyncio.TimeoutError:
                        raise RuntimeError(
                            'download-timeout: limite de tempo do download excedido') from None
                    batch = [r for r in results if r]
                    fetched += len(batch)
                    fetched_kinds.extend(kind for kind, _ in batch)
                    if not batch:
                        continue
                    encerrar = True
                    if base is None:
                        t_dl = max(0, time.time() - started_at)
                        base = truncate_caption(
                            f"✅ **{md_esc(title[:200])}**\n⏱️ ⬇️ {t_dl:.0f}s")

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

                    async def submit_batch(batch, use_paths, base=base):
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

                    if _monotonic() > deadline:
                        raise RuntimeError(
                            'download-timeout: limite de tempo do download excedido')
                    upload_started = time.time()
                    try:
                        messages = await asyncio.wait_for(
                            send_with_retry(send_batch, chat_id, 'envio mídia social'),
                            timeout=max(0, deadline - _monotonic()))
                        _registrar_metrica("upload",
                                           time.time() - upload_started)
                    except asyncio.TimeoutError:
                        raise RuntimeError(
                            'download-timeout: limite de tempo do download excedido') from None
                    finally:
                        for _, p in batch:
                            try:
                                os.unlink(p)
                            except OSError:
                                pass
                    if not isinstance(messages, (list, tuple)):
                        messages = [messages] if messages else []
                    sent.extend(messages)
                    if messages:
                        await _marca_tempo(messages[0], upload_started, 0)
            if not fetched:
                return False
            if fetched < total_esperado:
                await edit_status(status_msg, f"⚠️ Enviei {fetched} de {total_esperado} mídias. "
                                  "Alguns itens estão indisponíveis ou excedem o limite de envio.")
            else:
                from media.fastpath import set_cached
                ids = []
                for kind, message in zip(fetched_kinds, sent, strict=False):
                    fid = (message.photo[-1].file_id if kind == 'photo' and getattr(message, 'photo', None)
                           else message.video.file_id if kind == 'video' and getattr(message, 'video', None) else None)
                    if fid:
                        ids.append([kind, fid])
                if fetched >= total_esperado and len(sent) == fetched and len(ids) == len(items):
                    if all(kind == 'photo' for kind, _ in ids) and len(ids) <= 10:
                        value = ids[0][1] if len(ids) == 1 else [fid for _, fid in ids]
                        value_kind = 'photo' if len(ids) == 1 else 'photo_album'
                    else:
                        value = ids
                        value_kind = 'media_album'
                    await asyncio.to_thread(set_cached, url, value, value_kind, title=title)
                    if platform(url) == 'threads' and '/share/' in (urlparse(url).path or ''):
                        try:
                            canonical = await resolve_threads_post_url(url)
                        except Exception:
                            canonical = None
                        if canonical and canonical != url:
                            await asyncio.to_thread(set_cached, canonical, value, value_kind, title=title)
                try:
                    await status_msg.delete()
                except Exception:
                    pass
        except Exception as e:
            encerrar = True
            logger.exception("Falha no envio de mídia social | chat=%s", chat_id)
            if 'download-timeout' in str(e):
                await edit_status(status_msg, _download_error_message(url, e))
            else:
                await edit_status(status_msg, f"❌ Falha no envio após {len(sent)} mídias: {md_esc(str(e)[:250])}")
        finally:
            if encerrar:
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


def _fmt_mb(f, duration=0):
    if not isinstance(f, dict):
        return 0.0
    size = _num(f.get('filesize')) or _num(f.get('filesize_approx'))
    if size > 0:
        return size / (1024 * 1024)
    bitrate = _num(f.get('tbr')) or _num(f.get('abr'))
    duration = _num(f.get('duration')) or _num(duration)
    if bitrate > 0 and duration > 0:
        return bitrate * 1000 * duration / 8 / (1024 * 1024)
    return 0.0


def _fmt_height(f):
    height = _num(f.get('height'))
    if height > 0:
        return height
    resolution = f.get('resolution')
    if isinstance(resolution, str):
        match = re.search(r'x(\d+)', resolution) or re.search(r'(\d+)p\b', resolution)
        if match:
            return float(match.group(1))
    return 0.0


def _pick_format(info, cap_h, can_merge):
    """Retorna formato, descrição e tamanho estimado, exigindo vídeo com áudio."""
    cap_h = _num(cap_h)
    duration = _num(info.get('duration')) if isinstance(info, dict) else 0
    formats = info.get('formats') if isinstance(info, dict) else None
    fmts = [f for f in formats if isinstance(f, dict)] \
        if isinstance(formats, (list, tuple)) else []

    def _valid(f):
        url = f.get('url')
        return (isinstance(f.get('format_id'), (str, int))
                and str(f['format_id']) != ''
                and url_publica(url)
                and '.m3u8' not in url)

    def _ok(f, need_audio):
        if not _valid(f) or (f.get('vcodec') or 'none') == 'none':
            return False
        if need_audio and (f.get('acodec') or 'none') == 'none':
            return False
        height = _fmt_height(f)
        return cap_h <= 0 or 0 < height <= cap_h

    def quality(f, progressive):
        return (_fmt_height(f), progressive, f.get('ext') == 'mp4',
                _num(f.get('tbr')))

    candidates = []
    for f in fmts:
        if _ok(f, True):
            candidates.append((quality(f, True), str(f['format_id']),
                               f"{f['format_id']} ({f.get('resolution') or '?'})",
                               _fmt_mb(f, duration)))
    auds = [f for f in fmts if _valid(f)
            and (f.get('vcodec') or 'none') == 'none'
            and (f.get('acodec') or 'none') != 'none'
            and (f.get('ext') or '') != 'mhtml']
    auds.sort(key=lambda f: (f.get('ext') == 'm4a', _num(f.get('abr'))),
              reverse=True)
    if can_merge and auds:
        for video in fmts:
            if not _ok(video, False) or (video.get('acodec') or 'none') != 'none':
                continue
            audio = next(
                (a for a in auds
                 if 0 < _fmt_mb(video, duration) + _fmt_mb(a, duration) <= MAX_UPLOAD_MB),
                auds[0])
            spec = f"{video['format_id']}+{audio['format_id']}"
            candidates.append((quality(video, False), spec, f"merge {spec}",
                               _fmt_mb(video, duration) + _fmt_mb(audio, duration)))
    if not candidates:
        return _generic_fallback('video', cap_h, can_merge), 'formato alternativo', 0.0
    best = max(candidates, key=lambda c: c[0])
    if best[3] > MAX_UPLOAD_MB:
        fitting = [c for c in candidates if 0 < c[3] <= MAX_UPLOAD_MB]
        if fitting:
            best = max(fitting, key=lambda c: c[0])
    return best[1], best[2], best[3]


def _generic_fallback(mode, cap_h, can_merge):
    """Todas as alternativas respeitam a resolução solicitada."""
    if mode == 'audio':
        return 'bestaudio/best'
    cap_h = int(_num(cap_h))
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
    if not isinstance(url, str) or not is_youtube_url(url):
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower()
    video_id = None
    if host == 'youtu.be':
        match = re.match(r'/([A-Za-z0-9_-]+)', parsed.path or '')
        video_id = match.group(1) if match else None
    else:
        match = re.match(r'/(?:shorts|live|embed|v)/([A-Za-z0-9_-]+)',
                         parsed.path or '')
        if match:
            video_id = match.group(1)
        elif (parsed.path or '').rstrip('/') == '/watch':
            match = re.search(r'(?:^|&)v=([A-Za-z0-9_-]+)', parsed.query or '')
            video_id = match.group(1) if match else None
    if not video_id:
        return None
    return len(video_id) == 11


def _downloaded_file(tmpdir, info, mode=None):
    """Só devolve mídia concluída; arquivos .part e fragmentos não são uploads."""
    info = _first_entry(info) or {}
    if mode == 'video':
        extensions = {'.mp4', '.mkv', '.webm', '.mov', '.avi', '.flv',
                      '.m4v', '.ts'}
    else:
        extensions = {'.mp4', '.mkv', '.webm', '.mov', '.avi', '.flv', '.m4v',
                      '.m4a', '.mp3', '.aac', '.ogg', '.opus', '.wav',
                      '.flac', '.wma', '.ts'}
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


_running_downloads = {}
_RESTORE_ESPERA_MAX_SEGUNDOS = 1800


async def _aguardar_fim_restore(espera_max=None):
    espera = (_RESTORE_ESPERA_MAX_SEGUNDOS
              if espera_max is None else espera_max)
    limite = time.monotonic() + espera
    while restore_ativo():
        restante = limite - time.monotonic()
        if restante <= 0:
            logger.warning("Restore ainda ativo após %ss; download cancelado",
                           espera)
            return False
        await asyncio.sleep(min(0.5, restante))
    return True


async def download_worker():
    while True:
        data = await download_queue.get()
        try:
            if not isinstance(data, (list, tuple)) or len(data) < 7:
                logger.warning("Job de download malformado descartado: %r", data)
                if isinstance(data, (list, tuple)):
                    if len(data) > 7:
                        liberar_job(data[7])
                    if len(data) >= 5:
                        active_downloads.discard((data[2], data[4]))
                continue
            if len(data) > 8 and isinstance(data[8], (int, float)):
                _registrar_metrica("fila_espera",
                                   time.monotonic() - data[8])
            liberado = await _aguardar_fim_restore()
            chave = (data[2], data[4])
            _running_downloads[chave] = _running_downloads.get(chave, 0) + 1
            try:
                if not liberado:
                    await edit_status(
                        data[3],
                        "❌ Restore em andamento demorou demais; download "
                        "cancelado. Tente de novo depois.")
                else:
                    await process_download(*data[:7])
            except Exception:
                logger.exception("Falha no worker de download | modo=%s", data[4])
                try:
                    await edit_status(data[3], "❌ Não consegui concluir o download. Tente novamente.")
                except Exception:
                    pass
            finally:
                restantes = _running_downloads.get(chave, 1) - 1
                if restantes > 0:
                    _running_downloads[chave] = restantes
                else:
                    _running_downloads.pop(chave, None)
                    fila = getattr(download_queue, '_queue', ())
                    if not any(isinstance(job, (list, tuple))
                               and len(job) >= 5
                               and (job[2], job[4]) == chave
                               for job in list(fila)):
                        active_downloads.discard(chave)
                liberar_job(data[7] if len(data) > 7 else None)
                for t, e in list(cancel_tokens.items()):
                    if isinstance(e, dict) and e.get('job') is data:
                        cancel_tokens.pop(t, None)
        finally:
            download_queue.task_done()


def _chat_id_of(update, status_msg):
    chat = getattr(update, 'effective_chat', None)
    chat_id = getattr(chat, 'id', None)
    if chat_id is None:
        chat_id = getattr(status_msg, 'chat_id', None)
    return chat_id


def _reserva_mb(mode):
    if mode == "video":
        return 2048
    return min(2048, max(512, MAX_UPLOAD_MB + 148))


async def process_download(update, context, url, status_msg, mode, resolution, title_hint):
    chat_id = _chat_id_of(update, status_msg)
    if chat_id is None:
        await edit_status(status_msg, "❌ Não consegui identificar o chat do download.")
        return
    stop_action = start_chat_action(
        getattr(context, 'bot', None), chat_id,
        "upload_video" if mode == "video" else "upload_document")
    orc = _orcamento_tmp()
    reserva = await orc.adquirir(_reserva_mb(mode))
    if reserva is None:
        stop_action()
        await edit_status(
            status_msg,
            "❌ Sem espaço temporário suficiente agora. "
            "Tente de novo em alguns minutos.")
        return
    try:
        await _process_download(update, context, url, status_msg, mode, resolution,
                                title_hint, stop_action)
    finally:
        await orc.liberar(reserva)
        stop_action()


async def _fail_download(status_msg, stop_action, url, mode, last_err):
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
            _LOGIN_RE.search(low) or "rate-limit" in low
            or "redirected" in low or "empty" in low))):
        if is_instagram_url(url):
            msg += ("\n\n📸 Esse post exige login (privado/restrito ou limite "
                    "do Instagram) e o bot não usa login no Instagram. "
                    "Só post público baixa.")
        else:
            msg += ("\n\n📸 Não foi possível acessar esse post. "
                    "O bot usa cookies apenas no YouTube.")


    elif is_youtube_url(url) and (_LOGIN_RE.search(low) or re.search(r"\bbot\b", low)):
        msg += "\n\n🍪 YouTube pediu login. Crie/atualize o arquivo `cookies.txt` (exporte do navegador logado) e tente de novo."
    elif "signature" in low or "challenge" in low or "reload" in low or "javascript" in low or "ejs" in low:
        msg += ("\nFalta o motor JavaScript do yt-dlp (challenge EJS do YouTube)."
                "\nNa VM: instale o Deno (`curl -fsSL https://deno.land/install.sh | sudo DENO_INSTALL=/usr/local sh`) e reinicie o bot.")
    elif _PRIVATE_RE.search(low) or "unavailable" in low or "not available" in low:
        msg += "\nVídeo privado/indisponível ou removido. Sem acesso à conta do dono, não dá para baixar."
    elif last_err:
        msg += f"\n`{md_esc(last_err[:200])}`"
    try:
        await edit_status(status_msg, msg)
    except Exception:
        pass
    stop_action()


async def _extract_with_retries(url, pode_cookies, deadline=None):
    global _anon_bloqueado_ate
    info = None
    usar_cookies = False
    last_err = ""
    cookies_first = pode_cookies and time.time() < _anon_bloqueado_ate
    sequence = [cookies_first, not cookies_first] if pode_cookies else [False, False]
    impersonate_retried = False
    index = 0
    while index < len(sequence):
        com_cookies = sequence[index]
        attempt = index + 1
        index += 1
        if deadline is not None and time.monotonic() > deadline:
            last_err = 'download-timeout: limite de tempo do download excedido'
            break
        opts1 = base_ydl_opts(url=url)
        if com_cookies:
            logger.info("🍪 extração com cookies (tent. %s)", attempt)
        else:
            opts1.pop('cookiefile', None)
            if pode_cookies:
                logger.info("🔎 extração anônima (tent. %s sem cookies)", attempt)
        _configure_youtube_client(opts1, url)
        try:
            info = await _extract_info_async(
                url, opts1, download=False, deadline=deadline)
            if info:
                usar_cookies = 'cookiefile' in opts1
                if not usar_cookies:
                    _anon_bloqueado_ate = 0.0
                break
            last_err = 'extração vazia: o extrator não retornou dados'
            logger.warning("Extração vazia | tentativa=%s", attempt)
        except Exception as e:
            last_err = str(e)[:500]
            low = last_err.lower()
            logger.warning("Extração falhou | tentativa=%s | %s", attempt,
                           last_err.replace("\n", " ")[:200],
                           exc_info=index >= len(sequence))
            if 'impersonate' in low and not impersonate_retried:
                impersonate_retried = True
                disable_impersonate()
                sequence.insert(index, com_cookies)
                logger.warning("⚠️ impersonate indisponível — extrações seguem sem ele")
                continue
            if 'ip address is blocked' in low:
                break
            if 'not a bot' in low or 'sign in to confirm' in low:
                _anon_bloqueado_ate = time.time() + 1800
                continue
            if index < len(sequence):
                await asyncio.sleep(max(0, _remaining(deadline, 2)) if deadline else 2)
    return info, usar_cookies, last_err


def _limpar_parciais(tmpdir):
    try:
        names = os.listdir(tmpdir)
    except OSError:
        return
    for name in names:
        if (name.startswith('media.') or name.endswith(
                ('.part', '.aria2', '.ytdl', '.tmp'))):
            path = os.path.join(tmpdir, name)
            try:
                if os.path.isfile(path) or os.path.islink(path):
                    os.unlink(path)
            except OSError:
                pass


async def _download_with_retries(url, ydl_opts, tmpdir, mode, cap_h, can_merge,
                                 pode_cookies, cookie_path, info=None,
                                 deadline=None):
    last_err = ""
    downloaded = False
    dl_info = None
    sequence = [1, 2]
    impersonate_retried = False
    first_try = True
    index = 0
    while index < len(sequence):
        attempt = sequence[index]
        index += 1
        if deadline is not None and time.monotonic() > deadline:
            last_err = 'download-timeout: limite de tempo do download excedido'
            break
        try:
            extra = {'info': info} if info is not None and first_try else {}
            first_try = False
            dl_info = await _extract_info_async(
                url, ydl_opts, download=True, deadline=deadline, **extra)
            if dl_info and _downloaded_file(tmpdir, dl_info, mode):
                downloaded = True
                break
            raise yt_dlp.utils.DownloadError(
                "download-incomplete: nenhum arquivo de mídia foi concluído")
        except Exception as e:
            last_err = str(e)[:500]
            low = last_err.lower()
            logger.warning("Download falhou | tentativa=%s | %s", attempt,
                           last_err.replace("\n", " ")[:200],
                           exc_info=index >= len(sequence))
            if ("source-limit" in low or "download-timeout" in low
                    or "larger than max-filesize" in low):
                break
            if 'ip address is blocked' in low:
                break
            if index >= len(sequence) and not (
                    'impersonate' in low and not impersonate_retried):
                break
            _limpar_parciais(tmpdir)
            for hook in ydl_opts.get('progress_hooks') or []:
                reset = getattr(hook, 'reset', None)
                if callable(reset):
                    reset()
            if 'impersonate' in low and not impersonate_retried:
                impersonate_retried = True
                disable_impersonate()
                ydl_opts.pop('impersonate', None)
                sequence.insert(index, attempt)
                continue
            if attempt == 1:
                if 'requested format is not available' in low:
                    ydl_opts['format'] = _generic_fallback(mode, cap_h, can_merge)
                    logger.warning(f"Format_id expirou, 2ª chance genérica: {ydl_opts['format']}")
                if _is_login_error(low) and 'cookiefile' in ydl_opts:
                    ydl_opts.pop('cookiefile', None)
                elif _is_login_error(low) and pode_cookies:
                    ydl_opts['cookiefile'] = cookie_path
                _configure_youtube_client(ydl_opts, url)
    return downloaded, dl_info, last_err


async def _send_downloaded(context, chat_id, status_msg, final_path, title, info,
                           mode, tmpdir, t0, url, resolution, cap_h, stop_action,
                           thumb_task=None, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + 900
    title = str(title or 'media')
    t_dl = time.time() - t0
    base = truncate_caption(f"✅ **{md_esc(title[:200])}**\n⏱️ ⬇️ {t_dl:.0f}s")
    thumb_path = None
    if mode == 'audio':
        inicio_capa = time.monotonic()
        try:
            espera = max(0, min(20, deadline - time.monotonic()))
            thumb_path = await asyncio.wait_for(
                thumb_task if thumb_task is not None else _audio_thumbnail(info, tmpdir),
                timeout=espera)
        except Exception:
            logger.warning("Capa do áudio indisponível; enviando sem capa")
            thumb_path = None
        _registrar_metrica("capa_espera", time.monotonic() - inicio_capa)

    t_upload = [None]

    async def _enviar(factory, what):
        restante = deadline - time.monotonic()
        if restante <= 0:
            raise TimeoutError('download-timeout: limite de tempo do download excedido')
        inicio = time.monotonic()
        t_upload[0] = time.time()
        try:
            resultado = await asyncio.wait_for(
                send_with_retry(factory, chat_id, what), timeout=restante)
        except asyncio.TimeoutError:
            raise TimeoutError(
                'download-timeout: limite de tempo do download excedido') from None
        _registrar_metrica("upload", time.monotonic() - inicio)
        return resultado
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
                    performer = (info.get("artist") or info.get("uploader")) if isinstance(info, dict) else None
                    return await context.bot.send_audio(
                        chat_id=chat_id, audio=audio_in, title=title[:64],
                        performer=str(performer)[:64] if performer else None,
                        thumbnail=th_in,
                        caption=base,
                        parse_mode='Markdown',
                        write_timeout=300, read_timeout=300,
                    )

            m = await _enviar(_send_audio, "envio áudio")
            await _marca_tempo(m, t_upload[0] or t0, 0)
        elif mode == 'video' and extension == '.mp4':
            logger.info(f"📤 enviando: {os.path.getsize(final_path)/(1024*1024):.2f}MB")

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

            m = await _enviar(_send_video, "envio vídeo")
            await _marca_tempo(m, t_upload[0] or t0, 0)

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
            m = await _enviar(_send_document, "envio arquivo")
            await _marca_tempo(m, t_upload[0] or t0, 0)

        try:
            from media.fastpath import set_cached
            if mode == 'audio' and getattr(m, 'audio', None):
                await asyncio.to_thread(set_cached, url, m.audio.file_id, 'audio')
            elif getattr(m, 'video', None):
                await asyncio.to_thread(set_cached, url, m.video.file_id, 'video',
                           resolution=resolution if cap_h else None)
                if cap_h:
                    await asyncio.to_thread(set_cached, url, m.video.file_id, 'video')
        except Exception as e:
            logger.warning("Falha ao gravar cache de mídia: %s", e)

        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as e:
        logger.exception("Falha no envio da mídia | chat=%s modo=%s", chat_id, mode)
        await edit_status(status_msg, f"❌ Erro no envio: {md_esc(str(e)[:300])}")
    finally:
        stop_action()


async def _cancel_thumb(task):
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _process_download(update, context, url, status_msg, mode, resolution,
                            title_hint, stop_action):
    chat_id = _chat_id_of(update, status_msg)
    if chat_id is None:
        await edit_status(status_msg, "❌ Não consegui identificar o chat do download.")
        stop_action()
        return
    deadline = time.monotonic() + _JOB_DEADLINE_SECONDS
    t0 = time.time()
    t_conv = 0.0

    if _id_youtube_ok(url) is False:
        await edit_status(status_msg, "❌ Link do YouTube incompleto (ID cortado). Copie o link inteiro.")
        return

    if mode == 'video' and platform(url) in ('instagram', 'facebook', 'x', 'tiktok', 'threads'):
        try:
            items = await asyncio.wait_for(
                fetch_post_media(url),
                timeout=max(0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            try:
                await edit_status(status_msg, _download_error_message(
                    url, 'download-timeout: limite de tempo do download excedido'))
            finally:
                stop_action()
            return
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
        except Exception as error:
            logger.warning('Extração nativa do post falhou, caindo p/ yt-dlp: %s', error)
            items = []
        if items and await _send_post_media(context, chat_id, status_msg, title_hint, url, items, stop_action, started_at=t0, deadline=deadline):
            return

    with tempfile.TemporaryDirectory(prefix='bot-download-', dir=_tmp_dir()) as tmpdir:
        loop = asyncio.get_running_loop()
        progress = DownloadProgressBar(loop, status_msg)

        can_merge = has_ffmpeg()
        if mode == 'audio':
            cap_h = 0
        elif not is_youtube_url(url):
            cap_h = 1080
        else:
            try:
                cap_h = int(resolution) if resolution else 720
            except (ValueError, TypeError):
                cap_h = 720

        async def _fail(last_err):
            await _fail_download(status_msg, stop_action, url, mode, last_err)


        last_err = ""
        info = None
        dur0 = 0
        t_extract = 0.0
        usar_cookies = False
        spec = _generic_fallback('audio', 0, can_merge)


        pode_cookies = pode_usar_cookies(url)
        _cookie_path = find_cookies()
        if mode == 'audio':
            logger.info(f"📦 áudio direto (fase única) | site={platform(url)}")
        else:

            info, usar_cookies, last_err = await _extract_with_retries(
                url, pode_cookies, deadline=deadline)
            if not info:
                if platform(url) in ('instagram', 'facebook', 'x') and post_kind(url):

                    await _send_post_photos(
                        context, chat_id, status_msg, title_hint, url, None,
                        stop_action, failure_reason=last_err, deadline=deadline)
                    return
                await _fail(last_err)
                return
            if not await info_urls_publicas(info):
                logger.warning("URL final interna recusada | site=%s", platform(url))
                await edit_status(status_msg, "❌ Link interno ou inválido não é aceito.")
                stop_action()
                return

            t_extract = time.time() - t0
            _registrar_metrica("extracao", t_extract)

            if platform(url) in ('instagram', 'facebook', 'x', 'tiktok'):
                items = _metadata_post_media(info, url)
                if items:
                    if not await _send_post_media(context, chat_id, status_msg, title_hint, url, items, stop_action, deadline=deadline, total_esperado=getattr(items, 'total', None)):
                        await _fail('Não consegui baixar os itens do carrossel. Tente novamente mais tarde.')
                    return

            photo_urls = _collect_photo_urls(info)
            if (not photo_urls and not _info_has_video(info)
                    and platform(url) in ('instagram', 'facebook', 'x') and post_kind(url)):
                await _send_post_photos(
                    context, chat_id, status_msg, title_hint, url, None, stop_action,
                    deadline=deadline)
                return
            if photo_urls and not _info_has_video(info):
                try:
                    _ptitle = txt(info.get("title")) if isinstance(info, dict) else ""
                except Exception:
                    _ptitle = ""
                await _send_post_photos(
                    context, chat_id, status_msg, _ptitle or title_hint,
                    url, photo_urls, stop_action, deadline=deadline)
                return

            info = _first_entry(info)
            try:
                _fmts = [f for f in (info.get('formats') or [])
                         if isinstance(f, dict)] \
                    if isinstance(info, dict) else []
                _n_url = sum(1 for f in _fmts
                             if isinstance(f.get('url'), str)
                             and f['url'].startswith('http'))
                _n_aud = sum(1 for f in _fmts
                             if (f.get('vcodec') or 'none') == 'none'
                             and (f.get('acodec') or 'none') != 'none')
                logger.info(f"🔎 formatos: {len(_fmts)} total, {_n_url} com URL, {_n_aud} faixas áudio | site={platform(url)}")
            except Exception:
                pass
            spec, desc, est_mb = _pick_format(info, cap_h, can_merge)
            try:
                dur0 = float(info.get('duration') or 0)
            except (ValueError, TypeError):
                dur0 = 0
            logger.info(f"📦 formato escolhido: {desc} ~{est_mb:.1f}MB p/ modo={mode} | site={platform(url)}")


            if est_mb > MAX_UPLOAD_MB and not _fits_budget(est_mb, dur0, mode):
                await edit_status(status_msg,
                    f"❌ O arquivo estimado (~{est_mb:.0f} MB) ultrapassa o limite de envio de {MAX_UPLOAD_MB} MB.")
                stop_action()
                return


        ydl_opts = base_ydl_opts({
            'outtmpl': os.path.join(tmpdir, 'media.%(ext)s'),
            'progress_hooks': [] if mode == 'audio' else [progress],
            'merge_output_format': 'mp4',
            'format': spec,
        }, url=url)
        if not usar_cookies:
            if mode == 'audio' and pode_cookies:
                ydl_opts['cookiefile'] = _cookie_path
            else:
                ydl_opts.pop('cookiefile', None)
                if pode_cookies:
                    logger.info("🔁 download anônimo primeiro (cookies na reserva)")
        _configure_youtube_client(ydl_opts, url)
        shared_sizes = {}
        if mode == 'audio':
            source_limit = _audio_source_limit()
            ydl_opts['max_filesize'] = source_limit
        else:
            source_limit = _video_source_limit(dur0)
        ydl_opts['progress_hooks'].insert(
            0, _source_size_guard(source_limit, shared_sizes, tmpdir))

        if has_aria2c() and os.getenv("USE_ARIA2", "0") == "1":
            ydl_opts['max_filesize'] = source_limit
            ydl_opts['external_downloader'] = 'aria2c'
            ydl_opts['external_downloader_args'] = ['--min-split-size=1M', f'--max-connection-per-server={ARIA_SPLIT}', f'--split={ARIA_SPLIT}']
        else:
            logger.info("ℹ️ downloader nativo (USE_ARIA2=0 ou aria2c ausente).")

        downloaded, dl_info, last_err = await _download_with_retries(
            url, ydl_opts, tmpdir, mode, cap_h, can_merge, pode_cookies, _cookie_path,
            info=info if mode != 'audio' else None, deadline=deadline)
        if not downloaded:
            await _fail(last_err)
            return

        if mode == 'audio' and info is None:

            info = _first_entry(dl_info)

        t_download = time.time() - t0 - t_extract
        _registrar_metrica("download", t_download)

        title = (txt(info.get("title", title_hint))
                 if isinstance(info, dict) else txt(title_hint)) or "media"
        try:
            _files = [(f, os.path.getsize(os.path.join(tmpdir, f)) / (1024*1024))
                      for f in os.listdir(tmpdir)
                      if os.path.isfile(os.path.join(tmpdir, f))]
            logger.info(f"📁 tmpdir: {[(f, f'{s:.2f}MB') for f, s in _files]}")
        except Exception as e:
            logger.warning(f"⚠️ log pós-download falhou: {e}")
        temp_file = _downloaded_file(tmpdir, dl_info, mode)
        if not temp_file:
            await _fail("download-incomplete: arquivo concluído não foi encontrado")
            return


        _bad_ext = os.path.splitext(temp_file)[1].lower() in (
            '.mhtml', '.html', '.json', '.txt', '.xml')
        if _bad_ext:
            logger.warning(f"⚠️ download inválido descartado: {temp_file} "
                  f"({os.path.getsize(temp_file)} bytes)")
            await edit_status(status_msg,
                "❌ Download veio inválido (sem faixa de áudio). "
                "Tente novamente ou atualize o yt-dlp/cookies.")
            stop_action()
            return

        final_path = temp_file
        thumb_task = asyncio.create_task(_audio_thumbnail(info, tmpdir)) if mode == 'audio' else None

        if mode == 'audio':
            await edit_status(status_msg, "🎧 Preparando música em MP3...")
            t0_conv = time.time()
            try:
                final_path = await _prepare_mp3(
                    temp_file, tmpdir, title, info, deadline=deadline)
            except AudioTooLargeError:
                await _cancel_thumb(thumb_task)
                await edit_status(status_msg, f"❌ Arquivo muito grande: o MP3 ultrapassa {MAX_UPLOAD_MB} MB. Tente um áudio mais curto.")
                return
            except Exception as e:
                await _cancel_thumb(thumb_task)
                if 'download-timeout' in str(e):
                    await _fail(str(e))
                    return
                logger.exception("Falha na conversão para MP3")
                await _fail("audio-conversion: falha ao preparar MP3")
                return
            t_conv = time.time() - t0_conv
            _registrar_metrica("conversao", t_conv)
            logger.info(f"🎧 MP3 pronto: {t_conv:.1f}s (sem redução automática de qualidade).")

        size_mb = os.path.getsize(final_path) / (1024 * 1024)
        if size_mb > MAX_UPLOAD_MB:
            if USE_LOCAL_API or mode != 'video':
                await _cancel_thumb(thumb_task)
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
            t0_conv = time.time()
            try:
                novo = await _comprimir(final_path, tmpdir, dur, deadline=deadline)
                t_conv = time.time() - t0_conv
                _registrar_metrica("conversao", t_conv)
            except Exception as e:
                await _cancel_thumb(thumb_task)
                if 'download-timeout' in str(e):
                    await _fail(str(e))
                else:
                    logger.exception("Falha na compressão do vídeo")
                    await _fail("download-incomplete: falha ao comprimir o vídeo")
                return
            if novo:
                final_path = novo
            else:
                await _cancel_thumb(thumb_task)
                await edit_status(status_msg,
                    f"❌ Arquivo muito grande ({size_mb:.1f}MB) mesmo comprimindo."
                )
                stop_action()
                return

        logger.info(
            f"⏱️ extração: {t_extract:.1f}s • download: {t_download:.1f}s • "
            f"conversão: {t_conv:.1f}s | plataforma={platform(url) or 'youtube'} "
            f"tipo={mode}")
        await _send_downloaded(context, chat_id, status_msg, final_path, title, info,
                               mode, tmpdir, t0, url, resolution, cap_h, stop_action,
                               thumb_task=thumb_task, deadline=deadline)
