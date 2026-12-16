import io
import html
import json
import logging
import os
import re
import time
import asyncio
import sqlite3
import threading
import tempfile
import subprocess
from contextlib import asynccontextmanager, closing
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image, ImageOps

from telegram import (
    Update,
    InputSticker,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ForceReply
)
from telegram.ext import ContextTypes, filters
from telegram.error import BadRequest, NetworkError, RetryAfter
from utils import escrita_autorizada, owner_id

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kang.db")
logger = logging.getLogger(__name__)
_KANG_INIT_LOCK = threading.RLock()
_KANG_SCHEMA_PATHS = set()
_KANG_INITIALIZED_PATHS = set()
_KANG_WRITE_LOCK = threading.Lock()
_KANG_TIMEOUT_SECONDS = 15.0
MAX_PACKS = 10
MAX_STICKERS = 120
MAX_INPUT_BYTES = 64 * 1024 * 1024
MENU_TTL = 600
_MAX_USER_PREPARATIONS = 2
_KANG_COOLDOWN_SECONDS = 2.0
_PENDING_RETRY_MAX = 100
_VIDEO_CONVERSION_TIMEOUT = 60.0
_VIDEO_MAX_DURATION = 90.0
_CONVERSION_SEMAPHORE = threading.BoundedSemaphore(2)
_user_operations = {}
_pack_locks = {}
_user_preparing = {}
_user_last_prep = {}
_ultimo_painel = {}
_sync_vazio = {}
_packs_orfaos = {}
_preparing = 0


def _connect_raw():
    conn = sqlite3.connect(DB_PATH, timeout=_KANG_TIMEOUT_SECONDS)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(_KANG_TIMEOUT_SECONDS * 1000)}")
        if DB_PATH not in _KANG_SCHEMA_PATHS:
            with _KANG_INIT_LOCK:
                if DB_PATH not in _KANG_SCHEMA_PATHS:
                    conn.execute("PRAGMA journal_mode = WAL")
                    _KANG_SCHEMA_PATHS.add(DB_PATH)
    except BaseException:
        conn.close()
        raise
    return conn


def _ensure_db():
    if DB_PATH in _KANG_INITIALIZED_PATHS and os.path.exists(DB_PATH):
        return
    with _KANG_INIT_LOCK:
        if DB_PATH in _KANG_INITIALIZED_PATHS and os.path.exists(DB_PATH):
            return
        if not os.path.exists(DB_PATH):
            _KANG_SCHEMA_PATHS.discard(DB_PATH)
        _init_db_locked()
        _KANG_INITIALIZED_PATHS.add(DB_PATH)


def _connect():
    _ensure_db()
    conn = _connect_raw()
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('packs', 'pack_owners', 'pack_titles')")}
        if len(tables) < 3:
            with _KANG_INIT_LOCK:
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('packs', 'pack_owners', 'pack_titles')")}
                if len(tables) < 3:
                    _init_db_conn(conn)
                    _KANG_INITIALIZED_PATHS.add(DB_PATH)
    except BaseException:
        conn.close()
        raise
    return conn


def _acquire_user_preparation(user_id, cooldown=False):
    if _user_preparing.get(user_id, 0) >= _MAX_USER_PREPARATIONS:
        return False
    now = time.monotonic()
    if cooldown and not _user_preparing.get(user_id):
        if now - _user_last_prep.get(user_id, -_KANG_COOLDOWN_SECONDS) < _KANG_COOLDOWN_SECONDS:
            return False
    if len(_user_last_prep) > 1000:
        for uid in [u for u, ts in _user_last_prep.items()
                    if now - ts >= _KANG_COOLDOWN_SECONDS and not _user_preparing.get(u)]:
            _user_last_prep.pop(uid, None)
    _user_preparing[user_id] = _user_preparing.get(user_id, 0) + 1
    if cooldown:
        _user_last_prep[user_id] = now
    return True


def _release_user_preparation(user_id):
    remaining = _user_preparing.get(user_id, 0) - 1
    if remaining > 0:
        _user_preparing[user_id] = remaining
    else:
        _user_preparing.pop(user_id, None)

@asynccontextmanager
async def _keyed_operation(registry, key):
    entry = registry.setdefault(key, {"lock": asyncio.Lock(), "users": 0})
    entry["users"] += 1
    try:
        async with entry["lock"]:
            yield
    finally:
        entry["users"] -= 1
        if not entry["users"]:
            registry.pop(key, None)


@asynccontextmanager
async def _user_operation(user_id, operation):
    async with _keyed_operation(_user_operations, (user_id, operation)):
        yield


@asynccontextmanager
async def _pack_operation(pack_name):
    async with _keyed_operation(_pack_locks, pack_name.lower()):
        yield


def _kang_tmp_base():
    """Mesma ideia do downloader: RAM na Oracle (/dev/shm), disco no resto."""
    env = (os.getenv("BOT_TMPDIR") or "").strip()
    if env:
        try:
            os.makedirs(env, exist_ok=True)
            return env
        except Exception:
            pass
    for cand in ("/dev/shm/bot-tmp",):
        try:
            if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK):
                os.makedirs(cand, exist_ok=True)
                return cand
        except Exception:
            pass
    return None


_KANG_TMP = _kang_tmp_base()


def _kang_tmp_dir():
    if _KANG_TMP and os.path.isdir(_KANG_TMP):
        return _KANG_TMP
    base = _kang_tmp_base()
    return base or "/tmp"


def init_db():
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Init do kang.db pulado durante o restore")
            return
        _init_db_autorizado()


def _init_db_autorizado():
    with _KANG_WRITE_LOCK, _KANG_INIT_LOCK:
        _init_db_locked()
        _KANG_INITIALIZED_PATHS.add(DB_PATH)


def _init_db_locked():
    conn = _connect_raw()
    try:
        _init_db_conn(conn)
    finally:
        conn.close()


def _init_db_conn(conn):
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS packs (
            user_id INTEGER,
            pack_type TEXT,
            pack_name TEXT,
            sticker_count INTEGER,
            is_default INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, pack_type, pack_name)
        )
    """)
    try:
        cols = [r[1] for r in cur.execute("PRAGMA table_info(packs)").fetchall()]
        if "is_default" not in cols:
            cur.execute("ALTER TABLE packs ADD COLUMN is_default INTEGER DEFAULT 0")
    except Exception:
        pass
    # Somente vínculos com propriedade comprovada entram nesta tabela.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pack_owners (
            pack_name TEXT PRIMARY KEY COLLATE NOCASE,
            user_id INTEGER NOT NULL
        )
    """)
    cur.execute("CREATE TABLE IF NOT EXISTS pack_titles (pack_name TEXT PRIMARY KEY COLLATE NOCASE, title TEXT NOT NULL)")
    for uid, kind, name in cur.execute(
            "SELECT user_id, pack_type, pack_name FROM packs").fetchall():
        if not isinstance(uid, int) or uid <= 0 or kind not in ("static", "video", "animated") or not isinstance(name, str):
            continue
        # Nomes legados por ID são imutáveis; @username pode mudar de dono.
        if re.fullmatch(rf"[avt]_(?:\d+_)?{uid}_by_[A-Za-z0-9_]+", name):
            cur.execute("INSERT OR IGNORE INTO pack_owners VALUES (?, ?)", (name, uid))
    conn.commit()


def get_active_pack(user_id: int, pack_type: str):
    with closing(_connect()) as conn:
        row = conn.execute("""
            SELECT p.pack_name, p.sticker_count
            FROM packs p JOIN pack_owners o ON o.pack_name=p.pack_name AND o.user_id=p.user_id
            WHERE p.user_id=? AND p.pack_type=?
            ORDER BY p.is_default DESC, sticker_count DESC
            LIMIT 1
        """, (user_id, pack_type)).fetchone()
    return row


def save_pack(user_id: int, pack_type: str, pack_name: str, count: int):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("save_pack pulado durante o restore")
            return
        _save_pack_autorizado(user_id, pack_type, pack_name, count)


def _save_pack_autorizado(user_id, pack_type, pack_name, count):
    if not _owns_pack(user_id, pack_name):
        raise PermissionError("Pack não pertence a este usuário.")
    with _KANG_WRITE_LOCK:
        _save_pack_locked(user_id, pack_type, pack_name, count)


def _save_pack_locked(user_id, pack_type, pack_name, count):
    with closing(_connect()) as conn, conn:
        conn.execute("""
            INSERT INTO packs
            (user_id, pack_type, pack_name, sticker_count)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, pack_type, pack_name) DO UPDATE SET sticker_count=excluded.sticker_count
        """, (user_id, pack_type, pack_name, count))


def _owner_of_pack(pack_name):
    with closing(_connect()) as conn:
        row = conn.execute("SELECT user_id FROM pack_owners WHERE pack_name=?",
                           (pack_name,)).fetchone()
    return row[0] if row else None


def _owns_pack(user_id, pack_name):
    return user_id is not None and _owner_of_pack(pack_name) == user_id


def _limpar_sync_vazio(user_id):
    for chave in [c for c in _sync_vazio if c[0] == user_id]:
        _sync_vazio.pop(chave, None)


def _register_owned_pack(user_id, pack_type, pack_name, count):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Registro de pack adiado durante o restore")
            raise RuntimeError("restore em andamento")
        _register_owned_pack_autorizado(user_id, pack_type, pack_name, count)


def _register_owned_pack_autorizado(user_id, pack_type, pack_name, count):
    """Só chamar após criar o pack, comprovar nome por ID ou vinculação administrativa."""
    with _KANG_WRITE_LOCK, closing(_connect()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO pack_owners VALUES (?, ?)", (pack_name, user_id))
        row = conn.execute("SELECT user_id FROM pack_owners WHERE pack_name=?", (pack_name,)).fetchone()
        if row[0] != user_id:
            raise PermissionError("Pack já vinculado a outro usuário.")
        conn.execute(
            "INSERT INTO packs (user_id, pack_type, pack_name, sticker_count) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, pack_type, pack_name) DO UPDATE SET sticker_count=excluded.sticker_count",
            (user_id, pack_type, pack_name, count))
    _limpar_sync_vazio(user_id)
    _packs_orfaos.pop(pack_name, None)


async def _registrar_com_retry(user_id, pack_type, name, count):
    ultimo = None
    for tentativa in range(3):
        try:
            await asyncio.to_thread(_register_owned_pack, user_id, pack_type, name, count)
            return True
        except Exception as error:
            ultimo = error
            if tentativa < 2:
                await asyncio.sleep(1 + tentativa)
    _packs_orfaos[name] = (user_id, pack_type, count, time.time())
    logger.error("Pack criado mas não registrado (órfão %s): %s", name, ultimo)
    return False


def get_default_pack(user_id):
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT p.pack_name FROM packs p JOIN pack_owners o ON o.pack_name=p.pack_name AND o.user_id=p.user_id "
            "WHERE p.user_id=? AND p.is_default=1 LIMIT 1", (user_id,)).fetchone()
    return row[0] if row else None


def set_default_pack(user_id, name=None):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("set_default_pack pulado durante o restore")
            return
        _set_default_pack_autorizado(user_id, name)


def _set_default_pack_autorizado(user_id, name=None):
    with _KANG_WRITE_LOCK, closing(_connect()) as conn, conn:
        if name:
            row = conn.execute(
                "SELECT 1 FROM packs p JOIN pack_owners o ON o.pack_name=p.pack_name AND o.user_id=p.user_id "
                "WHERE p.user_id=? AND p.pack_name=? COLLATE NOCASE", (user_id, name)).fetchone()
            if not row:
                raise PermissionError("Pack não pertence a este usuário.")
        conn.execute("UPDATE packs SET is_default=0 WHERE user_id=?", (user_id,))
        if name:
            conn.execute("UPDATE packs SET is_default=1 WHERE user_id=? AND pack_name=? COLLATE NOCASE", (user_id, name))


def _remember_title(name, title):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Título de pack não gravado durante o restore")
            return
        _remember_title_autorizado(name, title)


def _remember_title_autorizado(name, title):
    if isinstance(title, str) and title.strip():
        with _KANG_WRITE_LOCK, closing(_connect()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO pack_titles VALUES (?, ?)", (name, title.strip()[:64]))


def _pack_title(name):
    with closing(_connect()) as conn:
        row = conn.execute("SELECT title FROM pack_titles WHERE pack_name=?", (name,)).fetchone()
    return row[0] if row else name.split("_by_", 1)[0]


def resize_static(raw) -> bytes:
    if not _CONVERSION_SEMAPHORE.acquire(timeout=30):
        raise ValueError('Conversão de figurinha ocupada. Tente novamente em instantes.')
    try:
        return _resize_static_locked(raw)
    finally:
        _CONVERSION_SEMAPHORE.release()


def _resize_static_locked(raw) -> bytes:
    source_file = raw if isinstance(raw, (str, os.PathLike)) else io.BytesIO(raw)
    with Image.open(source_file) as source:
        if source.width * source.height > 40_000_000:
            raise ValueError('Imagem grande demais para criar figurinha.')
        if source.width * source.height > 16_000_000:
            source.thumbnail((4000, 4000))
        img = ImageOps.exif_transpose(source).convert("RGBA")
    w, h = img.size
    scale = min(512 / w, 512 / h)
    img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    limit = 512 * 1024
    qualities = ((90, 80, 65, 50, 35, 20, 10, 0) if img.width * img.height > 160_000
                 else (None, 90, 80, 65, 50, 35, 20, 10, 0))
    for factor in (1.0, 0.875, 0.75, 0.625, 0.5, 0.375, 0.25):
        if factor == 1.0:
            candidate = img
        else:
            candidate = img.resize(
                (max(1, int(img.width * factor)), max(1, int(img.height * factor))),
                Image.LANCZOS)
        for quality in qualities:
            out = io.BytesIO()
            if quality is None:
                if factor != 1.0:
                    continue
                candidate.save(out, "WEBP", lossless=True)
            else:
                candidate.save(out, "WEBP", quality=quality, method=4)
            if out.tell() <= limit:
                return out.getvalue()
    raise ValueError('Imagem não coube em 512KB para criar figurinha.')


def _probe_video(inp, timeout):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,duration",
             "-show_entries", "format=duration", "-of", "json", inp],
            check=True, timeout=max(1.0, min(10.0, timeout)),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        data = json.loads(result.stdout or b"{}")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError('Não consegui ler esse vídeo para criar figurinha.') from error
    streams = data.get("streams") if isinstance(data, dict) else None
    stream = streams[0] if isinstance(streams, list) and streams and isinstance(streams[0], dict) else {}
    width = stream.get("width")
    height = stream.get("height")
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        raise ValueError('Não consegui ler esse vídeo para criar figurinha.')
    if min(width, height) > 1080 or max(width, height) > 1920 or width * height > 1920 * 1080:
        raise ValueError('Vídeo acima de 1080p para criar figurinha. Envie em resolução menor.')
    duration = stream.get("duration")
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        duration = 0.0
        if isinstance(data.get("format"), dict):
            try:
                duration = float(data["format"].get("duration"))
            except (TypeError, ValueError):
                duration = 0.0
    if duration > _VIDEO_MAX_DURATION:
        raise ValueError('Vídeo longo demais para criar figurinha. Envie um trecho de até 90 segundos.')


def video_to_webm(inp: str, out: str):
    """Converte p/ sticker .webm ≤256KB (escada de perfis até caber)."""
    deadline = time.monotonic() + _VIDEO_CONVERSION_TIMEOUT
    if not _CONVERSION_SEMAPHORE.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise ValueError('Conversão de figurinha ocupada. Tente novamente em instantes.')
    try:
        if deadline - time.monotonic() <= 0:
            raise ValueError('Conversão do vídeo demorou demais. Tente um trecho menor.')
        _probe_video(inp, deadline - time.monotonic())
        profiles = [(30, "500k"), (24, "350k"), (20, "280k"),
                    (15, "180k"), (10, "120k")]
        nth = str(max(1, min(4, os.cpu_count() or 4)))
        last = 0
        for fps, bitrate in profiles:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('Conversão do vídeo demorou demais. Tente um trecho menor.')
            try:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-threads", nth,
                        "-i", inp,
                        "-t", "3",
                        "-an",
                        "-vf", f"fps={fps},scale='if(gt(iw,ih),512,-2)':'if(gt(iw,ih),-2,512)'",
                        "-c:v", "libvpx-vp9",
                        "-b:v", bitrate,
                        "-deadline", "good",
                        "-cpu-used", "4" if (os.cpu_count() or 0) >= 4 else "2",
                        "-row-mt", "1",
                        "-pix_fmt", "yuv420p",
                        out
                    ],
                    check=True,
                    timeout=remaining,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
            except subprocess.TimeoutExpired as error:
                raise ValueError('Conversão do vídeo demorou demais. Tente um trecho menor.') from error
            except (subprocess.CalledProcessError, OSError) as error:
                raise ValueError('Conversão do vídeo falhou. Tente outro trecho.') from error
            last = os.path.getsize(out) if os.path.exists(out) else 0
            if 0 < last <= 256 * 1024:
                return
        raise ValueError(f"vídeo não coube em 256KB (menor perfil: {last} bytes)")
    finally:
        _CONVERSION_SEMAPHORE.release()

_EMOJI_BASE = r"[\U0001F000-\U0001FAFF\u2600-\u27BF]\ufe0f?[\U0001F3FB-\U0001F3FF]?"
_EMOJI_RE = re.compile(
    r"[\U0001F1E6-\U0001F1FF]{2}|[#*0-9]\ufe0f?\u20e3|"
    + _EMOJI_BASE + r"(?:\u200d" + _EMOJI_BASE + r")*"
)


def extract_emojis(text):
    return _EMOJI_RE.findall(text or "")


def _is_emoji_error(e):
    msg = str(e).lower()
    return "emoji" in msg and ("invalid" in msg or "unicode" in msg
                               or "expected" in msg)


def _texto_menu_kang(pack_type):
    return "📦 <b>Escolha em qual dos seus packs salvar:</b>"


def _fit_pack_name(prefix, uname, bot_username, index=None):
    """Monta nome válido (<=64 chars, sem __ duplo)."""
    bot_username = (bot_username or "").strip()
    mid = f"{index}_{uname}" if index is not None else uname
    name = f"{prefix}_{mid}_by_{bot_username}"
    name = re.sub(r"__+", "_", name)
    if len(name) > 64:
        excesso = len(name) - 64
        uname = uname[:max(1, len(uname) - excesso)].strip("_")
        mid = f"{index}_{uname}" if index is not None else uname
        name = re.sub(r"__+", "_", f"{prefix}_{mid}_by_{bot_username}")
    return name


def del_pack(user_id: int, pack_type: str, pack_name: str):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("del_pack pulado durante o restore")
            return
        _del_pack_autorizado(user_id, pack_type, pack_name)


def _del_pack_autorizado(user_id, pack_type, pack_name):
    try:
        with _KANG_WRITE_LOCK:
            _del_pack_locked(user_id, pack_type, pack_name)
    except Exception:
        pass


def _del_pack_locked(user_id, pack_type, pack_name):
    with closing(_connect()) as conn, conn:
        conn.execute(
            "DELETE FROM packs WHERE user_id=? AND pack_type=? AND pack_name=?",
            (user_id, pack_type, pack_name))


def _is_not_found_error(e):
    low = str(e).lower()
    return ("stickerset_invalid" in low or "sticker set invalid" in low
            or "not found" in low or "not exist" in low)


def _is_occupied_error(e):
    low = str(e).lower()
    return ("occupied" in low or "taken" in low
            or "already exist" in low or "already occupied" in low)


def _is_full_error(e):
    low = str(e).lower()
    return "too_many" in low or "too many" in low or "full" in low


def _sticker_kind(sticker):
    if getattr(sticker, "is_animated", False):
        return "animated"
    return "video" if getattr(sticker, "is_video", False) else "static"


def _set_matches_type(s, pack_type: str):
    """Filtro de formato inicial para consultas legadas que pedem um formato específico."""
    try:
        sts = getattr(s, "stickers", None) or []
        if not sts:
            return True
        f = sts[0]
        return _sticker_kind(f) == pack_type
    except Exception:
        return True


def _mk_input(data: bytes, filename: str, pack_type: str, emo: str):
    bio = io.BytesIO(data)
    bio.name = filename
    return InputSticker(
        sticker=bio,
        emoji_list=(emo if isinstance(emo, list) else [emo])[:20],
        format=pack_type)


pending_kang = {}
pending_creation = {}
_RETRY_TTL = 86400
_pending_retry = {}
_PENDING_BYTES_MAX = 16 * 1024 * 1024


def _payload_bytes(value, _seen=None, _depth=0):
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    if isinstance(value, str):
        return len(value)
    if _depth > 6 or not isinstance(value, (dict, list, tuple, set)):
        return 0
    if _seen is None:
        _seen = set()
    if id(value) in _seen:
        return 0
    _seen.add(id(value))
    items = value.items() if isinstance(value, dict) else enumerate(value)
    return sum(_payload_bytes(item, _seen, _depth + 1)
               for pair in items for item in pair)


def _evict_pending_bytes(registry, keep):
    while len(registry) > 1 and sum(
            _payload_bytes(value) for value in registry.values()) > _PENDING_BYTES_MAX:
        oldest = next((key for key in registry if key != keep), None)
        if oldest is None:
            break
        registry.pop(oldest, None)


def _remember_retry(user_id, payload):
    now = time.time()
    for uid in [u for u, v in _pending_retry.items() if now - v[0] > _RETRY_TTL]:
        _pending_retry.pop(uid, None)
    _pending_retry.pop(user_id, None)
    while len(_pending_retry) >= _PENDING_RETRY_MAX:
        oldest = min(_pending_retry, key=lambda uid: _pending_retry[uid][0])
        _pending_retry.pop(oldest, None)
    _pending_retry[user_id] = (now, payload)
    _evict_pending_bytes(_pending_retry, user_id)


def _remember_pending(chat_id, msg_id, payload):
    now = time.time()
    payload["ts"] = now
    pending_kang.pop((chat_id, msg_id), None)
    pending_kang[(chat_id, msg_id)] = payload
    for k in [k for k, v in pending_kang.items() if now - v.get("ts", now) > MENU_TTL]:
        pending_kang.pop(k, None)
    while len(pending_kang) > 200:
        pending_kang.pop(next(iter(pending_kang)), None)
    _evict_pending_bytes(pending_kang, (chat_id, msg_id))


async def _sync_user_packs(bot, user, me, pack_type=None, src=None):
    """Valida vínculos seguros; só redescobre nomes legados por ID, nunca pelo sticker de origem."""
    chave_vazio = (user.id, pack_type)
    if time.time() - _sync_vazio.get(chave_vazio, 0) < 300:
        return []
    for nome, (dono, tipo, qtd, _ts) in list(_packs_orfaos.items()):
        if dono == user.id and (pack_type is None or tipo == pack_type):
            if await _registrar_com_retry(user.id, tipo, nome, qtd):
                return [(nome, qtd)]
    stored = [(t, n) for t, n, _c in await asyncio.to_thread(list_packs, user.id)
              if pack_type is None or t == pack_type]
    rows = list(dict.fromkeys(n for _t, n in stored))

    sem = asyncio.Semaphore(8)

    async def _check(name):
        async with sem:
            return await _check_locked(name)

    async def _check_locked(name):
        try:
            s = await _com_retry(lambda: bot.get_sticker_set(name))
        except Exception as e:
            if _is_not_found_error(e):
                for kind, stored_name in stored:
                    if stored_name == name:
                        await asyncio.to_thread(del_pack, user.id, kind, name)
                return None
            raise
        sts = getattr(s, "stickers", None) or []
        if getattr(s, "sticker_type", "regular") != "regular":
            return None
        if pack_type is not None and not _set_matches_type(s, pack_type):
            return None
        for kind, stored_name in stored:
            if stored_name == name:
                await asyncio.to_thread(save_pack, user.id, kind, name, len(sts))
        await asyncio.to_thread(_remember_title, name, getattr(s, "title", None))
        return (name, len(sts))

    valid = []
    if rows:
        checked = await asyncio.gather(*[_check(n) for n in rows], return_exceptions=True)
        for result in checked:
            if isinstance(result, Exception):
                raise result
        valid = [c for c in checked if isinstance(c, tuple)]

    if valid:
        return valid


    prefixes = ["v" if pack_type == "video" else "t" if pack_type == "animated" else "a"] if pack_type else ["a", "v", "t"]
    probes = []
    for prefix in prefixes:
        probes.append(f"{prefix}_{user.id}_by_{me.username}")
        probes += [f"{prefix}_{i}_{user.id}_by_{me.username}" for i in range(20)]
    seen = set()
    uniq = []
    for p in probes:
        if p and p not in seen:
            seen.add(p)
            uniq.append(p)

    async def _probe(name):
        async with sem:
            return await _probe_locked(name)

    async def _probe_locked(name):
        try:
            s = await _com_retry(lambda: bot.get_sticker_set(name))
        except BadRequest as e:
            if _is_not_found_error(e):
                return None
            raise
        sts = getattr(s, "stickers", None) or []
        if getattr(s, "sticker_type", "regular") != "regular":
            return None
        if pack_type is not None and not _set_matches_type(s, pack_type):
            return None
        kind = _sticker_kind(sts[0]) if sts else (pack_type or "static")
        await asyncio.to_thread(_register_owned_pack, user.id, kind, name, len(sts))
        await asyncio.to_thread(_remember_title, name, getattr(s, "title", None))
        return (name, len(sts))

    found = await asyncio.gather(*[_probe(p) for p in uniq], return_exceptions=True)
    for result in found:
        if isinstance(result, Exception):
            raise result
    out = [f for f in found if isinstance(f, tuple)]
    if not out:
        if len(_sync_vazio) > 500:
            _sync_vazio.clear()
        _sync_vazio[chave_vazio] = time.time()
    return out


async def _com_retry(coro_fn, tents=3):
    """Repete falhas transitórias de rede, propagando rejeições definitivas."""
    last = None
    for tent in range(tents):
        try:
            return await coro_fn()
        except Exception as e:
            last = e
            if isinstance(e, RetryAfter):
                value = e.retry_after
                delay = value.total_seconds() if hasattr(value, "total_seconds") else float(value)
                if tent < tents - 1 and delay <= 30:
                    await asyncio.sleep(max(1, delay) + 0.5)
                    continue
                raise
            low = str(e).lower()
            network = isinstance(e, NetworkError) and not isinstance(e, BadRequest)
            if tent < tents - 1 and (network or any(h in low for h in (
                    "timed out", "timeout", "timedout", "connection reset",
                    "connection refused", "unexpected eof",
                    "temporary failure", "bad gateway", "gateway timeout",
                    "service unavailable", "try again"))):
                await asyncio.sleep(2 * (tent + 1))
                continue
            raise
    raise last


def _is_ambiguous_error(error):
    if isinstance(error, BadRequest):
        return False
    if isinstance(error, NetworkError):
        return True
    low = str(error).lower()
    return any(h in low for h in (
        "timed out", "timeout", "timedout", "connection reset",
        "connection refused", "unexpected eof", "temporary failure",
        "bad gateway", "gateway timeout", "service unavailable", "try again"))


async def _add_sticker_with_recovery(bot, user, name, make_sticker, previous_count, fid=None):
    emojis = None
    ambiguous = 0
    while True:
        try:
            await bot.add_sticker_to_set(
                user_id=user.id, name=name, sticker=make_sticker(emojis))
            return
        except RetryAfter as error:
            value = error.retry_after
            delay = value.total_seconds() if hasattr(value, "total_seconds") else float(value)
            if ambiguous >= 2 or delay > 30:
                raise
            ambiguous += 1
            await asyncio.sleep(max(1, delay) + 0.5)
        except Exception as error:
            if _is_emoji_error(error) and emojis is None:
                emojis = ["😄"]
                continue
            if not _is_ambiguous_error(error) or ambiguous >= 2:
                raise
            ambiguous += 1
            pack = await _com_retry(lambda: bot.get_sticker_set(name))
            stickers = getattr(pack, "stickers", None) or []
            if fid and any(getattr(sticker, "file_unique_id", None) == fid for sticker in stickers):
                return
            if not fid and len(stickers) > previous_count:
                return
            await asyncio.sleep(2 * ambiguous)


async def _create_new(bot, user, me, pack_type: str, emoji, mk, title=None, fid=None):
    async with _user_operation(user.id, "create"):
        return await _create_new_locked(bot, user, me, pack_type, emoji, mk, title, fid)


async def _create_new_locked(bot, user, me, pack_type: str, emoji, mk, title=None, fid=None):
    """Cria um pack por ID imutável; ele pode conter os três formatos de figurinha."""
    known = {n.lower() for _t, n, _c in await asyncio.to_thread(list_packs, user.id)}
    if len(known) >= MAX_PACKS:
        raise ValueError("max_packs")
    uname = str(user.id)
    prefix = "a"
    base_title = (title or f"{user.first_name}'s Stickers").strip()[:64]

    async def _create(name, num):
        pack_title = base_title if title or num == 0 else f"{base_title[:58]} {num + 1}"
        uncertain = False

        async def request(emojis):
            nonlocal uncertain
            try:
                return await bot.create_new_sticker_set(
                    user_id=user.id, name=name, title=pack_title, stickers=[mk(emojis)])
            except NetworkError as error:
                if not isinstance(error, BadRequest):
                    uncertain = True
                elif uncertain and _is_occupied_error(error):
                    pack = await _com_retry(lambda: bot.get_sticker_set(name))
                    stickers = getattr(pack, "stickers", None) or []
                    if fid and any(getattr(sticker, "file_unique_id", None) == fid
                                   for sticker in stickers):
                        return True
                    if not fid and len(stickers) == 1:
                        return True
                    return await _add_sticker_with_recovery(
                        bot, user, name, lambda fallback, chosen=emojis: mk(fallback or chosen),
                        len(stickers), fid)
                raise

        try:
            await _com_retry(lambda: request(emoji))
        except Exception as e:
            if _is_emoji_error(e) and emoji != "😄":
                await _com_retry(lambda: request("😄"))
            else:
                raise

    chain = [(_fit_pack_name(prefix, uname, me.username), 0)]
    chain += [(_fit_pack_name(prefix, uname, me.username, i), i + 1) for i in range(20)]
    seen = set()
    for name, num in chain:
        if name in seen or name.lower() in known:
            continue
        seen.add(name)
        owner = await asyncio.to_thread(_owner_of_pack, name)
        if owner is not None and owner != user.id:
            continue
        # CreateNewStickerSet informa se o nome está ocupado. Evita uma
        # consulta extra e não confunde erros de rede com nomes disponíveis.
        try:
            await _create(name, num)
        except Exception as e:
            if (_is_occupied_error(e) or _is_not_found_error(e)
                    or _is_full_error(e)):
                continue
            raise
        await _registrar_com_retry(user.id, pack_type, name, 1)
        try:
            await asyncio.to_thread(_remember_title, name, base_title if title or num == 0 else f"{base_title[:58]} {num + 1}")
        except Exception:
            pass
        return name
    return None


def _done_kb(name):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📦 Abrir pack", url=f"https://t.me/addstickers/{name}")]])


class PackFullError(ValueError):
    pass


def _prepared_input(payload, emojis=None):
    emojis = emojis or payload.get("emojis") or [payload.get("emoji") or "😄"]
    if payload.get("file_id"):
        return InputSticker(sticker=payload["file_id"], emoji_list=emojis[:20], format=payload["pack_type"])
    return _mk_input(payload["data"], payload["filename"], payload["pack_type"], emojis)


async def _save_prepared(bot, user, name, payload):
    async with _pack_operation(name):
        return await _save_prepared_locked(bot, user, name, payload)


async def _save_prepared_locked(bot, user, name, payload):
    # Valide o proprietário antes de qualquer consulta ou gravação remota.
    if not await asyncio.to_thread(_owns_pack, user.id, name):
        raise PermissionError("Pack não pertence a este usuário.")
    pack = await _com_retry(lambda: bot.get_sticker_set(name))
    stickers = getattr(pack, "stickers", None) or []
    previous_count = len(stickers)
    if getattr(pack, "sticker_type", "regular") != "regular":
        raise ValueError("Este pack não é de figurinhas comuns.")
    fid = payload.get("fid")
    already = bool(fid and any(getattr(s, "file_unique_id", None) == fid for s in stickers))
    if len(stickers) >= MAX_STICKERS and not already:
        raise PackFullError("Pack cheio.")
    if not already:
        try:
            await _add_sticker_with_recovery(
                bot, user, name, lambda emojis: _prepared_input(payload, emojis),
                previous_count, fid)
        except Exception as error:
            if _is_full_error(error):
                raise PackFullError("Pack cheio.") from error
            raise
    kinds = [t for t, n, _c in await asyncio.to_thread(list_packs, user.id)
             if n.lower() == name.lower()] or [payload["pack_type"]]
    # Não perca o vínculo nem o padrão se a atualização da contagem falhar.
    count = previous_count + (not already)
    title = getattr(pack, "title", None)
    try:
        updated = await bot.get_sticker_set(name)
        count = len(getattr(updated, "stickers", None) or [])
        title = getattr(updated, "title", None) or title
    except NetworkError as error:
        logger.warning("Não consegui atualizar a contagem do pack: %s", error)
    for kind in kinds:
        await asyncio.to_thread(save_pack, user.id, kind, name, count)
    await asyncio.to_thread(_remember_title, name, title)
    return already


def _panel_text(payload, page=0):
    mode = payload.get("mode", "save")
    heading = ("📦 <b>Seus packs</b>\nToque em um pack para torná-lo padrão."
               if mode == "default" else _texto_menu_kang(payload.get("pack_type")))
    default = get_default_pack(payload["user_id"])
    lines = [heading, ""]
    packs = payload.get("packs") or []
    for i, (name, count) in enumerate(packs[page * MAX_PACKS:(page + 1) * MAX_PACKS], page * MAX_PACKS):
        mark = " ⭐" if name == default else ""
        full = " — cheio" if count >= MAX_STICKERS else ""
        title = html.escape(_pack_title(name))
        lines.append(f'{i + 1}. <a href="https://t.me/addstickers/{name}">{title}</a>{mark} ({count}/{MAX_STICKERS}){full}')
    if not packs:
        lines.append("Ainda não há packs vinculados a você.")
    if payload.get("full"):
        lines.append("\nO pack escolhido está cheio e não pode ser o padrão. Escolha outro ou crie um novo."
                     if mode == "default" else
                     "\nO pack escolhido está cheio. Escolha outro ou crie um novo.")
    elif mode == "default":
        lines.append("\n⭐ O pack padrão recebe os próximos /kang automaticamente.")
    return "\n".join(lines)


def _panel_keyboard(payload, page=0):
    packs = payload.get("packs") or []
    mode = payload.get("mode", "save")
    rows = []
    start = page * MAX_PACKS
    for i, (name, count) in enumerate(packs[start:start + MAX_PACKS], start):
        if count < MAX_STICKERS or mode == "default":
            rows.append([InlineKeyboardButton(
                f"{i + 1}. {_pack_title(name)}", callback_data=f"kg_{i}")])
    pages = max(1, (len(packs) + MAX_PACKS - 1) // MAX_PACKS)
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton("⬅️", callback_data=f"kg_page_{page - 1}"))
    if page + 1 < pages:
        navigation.append(InlineKeyboardButton("➡️", callback_data=f"kg_page_{page + 1}"))
    if navigation:
        rows.append(navigation)
    if mode == "default":
        rows.append([InlineKeyboardButton("Sem pack padrão", callback_data="kg_none")])
    rows.append([InlineKeyboardButton("✨ Criar pack novo", callback_data="kg_new")])
    rows.append([InlineKeyboardButton("❌ Fechar", callback_data="kg_x")])
    return InlineKeyboardMarkup(rows)


async def _show_panel(status, payload, packs, full=False, page=0):
    payload.update(packs=packs, full=full, page=page)
    message = getattr(status, "message", None) or status
    _remember_pending(message.chat_id, message.message_id, payload)
    text = await asyncio.to_thread(_panel_text, payload, page)
    keyboard = await asyncio.to_thread(_panel_keyboard, payload, page)
    await _edit_kang(status, text, parse_mode="HTML",
                     disable_web_page_preview=True, reply_markup=keyboard)


async def _edit_kang(status, text, **kwargs):
    edit = getattr(status, "edit_message_text", None) or status.edit_text
    return await edit(text, **kwargs)


async def _success(status, user, name, already=False):
    text = ("✅ Essa figurinha já está nesse pack." if already
            else "✨ <b>Figurinha roubada com sucesso!</b>")
    await _edit_kang(status, text, parse_mode="HTML", reply_markup=_done_kb(name))


async def _kang_error(status, error, bot=None):
    if isinstance(error, RetryAfter):
        await _edit_kang(status, "⏳ O Telegram pediu uma pausa. Aguarde um pouco e tente /kang novamente.")
    elif isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        logger.warning("Falha de rede no /kang: %s", error)
        await _edit_kang(status, "❌ Não consegui falar com o Telegram agora. Tente /kang novamente em alguns instantes.")
    elif str(error) == "max_packs":
        await _edit_kang(status, f"📦 Você já tem {MAX_PACKS} packs. Escolha um dos seus packs disponíveis.")
    elif "peer_id_invalid" in str(error).lower():
        markup = None
        if bot:
            try:
                me = await bot.get_me()
                markup = InlineKeyboardMarkup([[InlineKeyboardButton(
                    "▶️ Abrir privado do bot", url=f"https://t.me/{me.username}?start=stickers")]])
            except Exception:
                pass
        await _edit_kang(status, "❌ Dê /start no privado do bot antes de criar ou usar packs.",
                               reply_markup=markup)
    else:
        logger.error("Falha no /kang", exc_info=(type(error), error, error.__traceback__))
        await _edit_kang(status, "❌ Não consegui salvar a figurinha agora. Tente novamente.")


async def cmd_kang(update: Update, context: ContextTypes.DEFAULT_TYPE, *, create_only=False):
    global _preparing
    message = getattr(update, 'message', None)
    user = getattr(message, 'from_user', None)
    if not message or not user or getattr(message, 'sender_chat', None):
        return
    args = getattr(context, 'args', None) or []
    preparing_media = bool(create_only or getattr(message, 'reply_to_message', None))
    private_panel = (not preparing_media and not args
                     and getattr(getattr(message, 'chat', None), 'type', None) == 'private')
    counts_user = preparing_media or private_panel or bool(args and args[0].lower() == 'vincular')
    if private_panel:
        agora = time.monotonic()
        if agora - _ultimo_painel.get(user.id, -10) < 10:
            await message.reply_text('⏳ Aguarde alguns segundos antes de consultar seus packs de novo.')
            return
        if len(_ultimo_painel) > 500:
            _ultimo_painel.clear()
        _ultimo_painel[user.id] = agora
    acquired = False
    if counts_user:
        acquired = _acquire_user_preparation(user.id, cooldown=preparing_media or private_panel)
        if not acquired:
            await message.reply_text('⏳ Você já tem figurinhas sendo preparadas. Aguarde um instante e tente /kang novamente.')
            return
    if _preparing >= 4:
        if acquired:
            _release_user_preparation(user.id)
        await message.reply_text('⏳ Estou preparando outras figurinhas. Tente novamente em instantes.')
        return
    _preparing += 1
    try:
        await _cmd_kang(update, context, create_only=create_only)
    finally:
        _preparing -= 1
        if acquired:
            _release_user_preparation(user.id)


class _CappedFileWriter:
    def __init__(self, path, limit, message):
        self._file = open(path, "wb")
        self._limit = limit
        self._message = message
        self._total = 0

    def write(self, data):
        if self._total + len(data) > self._limit:
            raise ValueError(self._message)
        self._total += len(data)
        return self._file.write(data)

    def close(self):
        self._file.close()


def _copy_capped(source, path, limit, message):
    total = 0
    with open(source, "rb") as src, open(path, "wb") as dst:
        while chunk := src.read(256 * 1024):
            if total + len(chunk) > limit:
                raise ValueError(message)
            total += len(chunk)
            dst.write(chunk)


async def _download_capped(tg, path, limit, message):
    file_path = getattr(tg, "file_path", None)
    if isinstance(file_path, str) and os.path.isabs(file_path) and os.path.isfile(file_path):
        await asyncio.to_thread(_copy_capped, file_path, path, limit, message)
        return
    if isinstance(file_path, str) and urlparse(file_path).scheme in ("http", "https"):
        writer = _CappedFileWriter(path, limit, message)
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                url = file_path
                for _ in range(4):
                    async with client.stream("GET", url, follow_redirects=False) as response:
                        if response.is_redirect:
                            location = response.headers.get("location")
                            target = urljoin(url, location) if location else ""
                            if urlparse(target).scheme != "https":
                                raise NetworkError("Não consegui baixar a mídia do Telegram.")
                            url = target
                            continue
                        if response.status_code != 200:
                            raise NetworkError("Não consegui baixar a mídia do Telegram.")
                        declared = response.headers.get("content-length")
                        if declared and declared.isdigit() and int(declared) > limit:
                            raise ValueError(message)
                        async for chunk in response.aiter_bytes(64 * 1024):
                            writer.write(chunk)
                        return
                raise NetworkError("Não consegui baixar a mídia do Telegram.")
        except httpx.HTTPError:
            raise NetworkError("Não consegui baixar a mídia do Telegram.") from None
        finally:
            writer.close()
    writer = _CappedFileWriter(path, limit, message)
    try:
        await tg.download_to_memory(writer)
    finally:
        writer.close()


async def _download_resized_image(tg, declared_size=None):
    size = declared_size if isinstance(declared_size, int) else 0
    tg_size = getattr(tg, 'file_size', None)
    if isinstance(tg_size, int):
        size = max(size, tg_size)
    if size > MAX_INPUT_BYTES:
        raise ValueError('A mídia para criar figurinha precisa ter até 64 MB. Envie um trecho menor.')
    with tempfile.TemporaryDirectory(prefix="bot-kang-", dir=_kang_tmp_dir()) as td:
        path = os.path.join(td, "image")
        await _download_capped(
            tg, path, MAX_INPUT_BYTES,
            'A mídia para criar figurinha precisa ter até 64 MB. Envie um trecho menor.')
        return await asyncio.to_thread(resize_static, path)


async def _cmd_kang(update, context, *, create_only=False):
    msg = update.message
    if not msg or not msg.from_user or getattr(msg, "sender_chat", None):
        return
    args = getattr(context, "args", None) or []
    if args and args[0].lower() == "vincular":
        await _cmd_vincular(msg, context)
        return
    user = msg.from_user
    reply = msg if create_only else msg.reply_to_message
    bot = context.bot
    if not reply:
        if getattr(getattr(msg, "chat", None), "type", None) != "private":
            me = await bot.get_me()
            await msg.reply_text(
                "Responda a uma figurinha, foto, gif ou vídeo com /kang.\n"
                "Para ver seus packs e escolher um padrão, envie /kang no privado.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                    "📦 Abrir privado", url=f"https://t.me/{me.username}?start=stickers")]]))
            return
        status = await msg.reply_text("📦 Consultando seus packs...")
        try:
            me = await bot.get_me()
            packs = await _sync_user_packs(bot, user, me)
            retry = _pending_retry.get(user.id)
            if retry and time.time() - retry[0] <= _RETRY_TTL:
                retry_msg = await msg.reply_text(
                    "🔁 Você tem uma figurinha pendente que falhou no grupo porque faltava /start no privado.\n\nQuer tentar salvar agora, sem reenviar a mídia?",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔁 Tentar agora", callback_data="kg_retry")],
                        [InlineKeyboardButton("❌ Descartar", callback_data="kg_x")]]))
                _remember_pending(retry_msg.chat_id, retry_msg.message_id,
                                  {"user_id": user.id, "mode": "retry", "retry_payload": retry[1]})
            await _show_panel(status, {"user_id": user.id, "mode": "default"}, packs)
        except Exception as error:
            await _kang_error(status, error, bot)
        return
    status = await msg.reply_text("🦹‍♂️ Roubando figurinha...")
    payload = {"user_id": user.id, "mode": "save", "src": None, "fid": None}
    try:
        me = await bot.get_me()
        emoji = "😄"
        sticker = getattr(reply, "sticker", None)
        if sticker:
            # Preserva formato e transparência de figurinhas existentes usando file_id.
            payload.update(file_id=sticker.file_id, pack_type=_sticker_kind(sticker),
                           src=getattr(sticker, "set_name", None),
                           fid=getattr(sticker, "file_unique_id", None))
            emoji = getattr(sticker, "emoji", None) or emoji
        elif getattr(reply, "photo", None):
            photo = reply.photo[-1]
            if (getattr(photo, 'file_size', None) or 0) > MAX_INPUT_BYTES:
                await status.edit_text("❌ A mídia para criar figurinha precisa ter até 64 MB. Envie um trecho menor.")
                return
            tg = await bot.get_file(photo.file_id)
            payload.update(data=await _download_resized_image(tg, getattr(photo, 'file_size', None)),
                           filename="sticker.webp", pack_type="static")
            emoji = "📸"
        else:
            document = getattr(reply, "document", None)
            media = getattr(reply, "animation", None) or getattr(reply, "video", None) or document
            if not media:
                await status.edit_text("❌ Responda a uma figurinha, foto, gif, vídeo ou arquivo de imagem.")
                return
            if (getattr(media, 'file_size', None) or 0) > MAX_INPUT_BYTES:
                await status.edit_text("❌ A mídia para criar figurinha precisa ter até 64 MB. Envie um trecho menor.")
                return
            mime = (getattr(document, "mime_type", None) or "").lower() if document else "video/mp4"
            filename = (getattr(document, "file_name", None) or "").lower() if document else ""
            if ("tgsticker" in mime or filename.endswith('.tgs')) and (getattr(media, 'file_size', None) or 0) > 64 * 1024:
                await status.edit_text("❌ A figurinha .TGS precisa ter até 64KB.")
                return
            if mime.startswith("video/"):
                width = getattr(media, 'width', None)
                height = getattr(media, 'height', None)
                duration = getattr(media, 'duration', None)
                if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0 and (
                        min(width, height) > 1080 or max(width, height) > 1920
                        or width * height > 1920 * 1080):
                    await status.edit_text("❌ Vídeo acima de 1080p para criar figurinha. Envie em resolução menor.")
                    return
                if isinstance(duration, (int, float)) and duration > _VIDEO_MAX_DURATION:
                    await status.edit_text("❌ Vídeo longo demais para criar figurinha. Envie um trecho de até 90 segundos.")
                    return
            tg = await bot.get_file(media.file_id)
            if "tgsticker" in mime or filename.endswith(".tgs"):
                with tempfile.TemporaryDirectory(prefix="bot-kang-", dir=_kang_tmp_dir()) as td:
                    path = os.path.join(td, "sticker.tgs")
                    try:
                        await _download_capped(
                            tg, path, 64 * 1024,
                            "A figurinha .TGS precisa ter até 64KB.")
                    except ValueError:
                        await status.edit_text("❌ A figurinha .TGS precisa ter até 64KB.")
                        return
                    with open(path, "rb") as source:
                        raw = source.read()
                if not raw:
                    await status.edit_text("❌ A figurinha .TGS precisa ter até 64KB.")
                    return
                payload.update(data=raw, filename="sticker.tgs", pack_type="animated")
            elif mime.startswith("image/"):
                payload.update(data=await _download_resized_image(tg, getattr(media, 'file_size', None)),
                               filename="sticker.webp", pack_type="static")
            elif mime.startswith("video/"):
                with tempfile.TemporaryDirectory(prefix="bot-kang-", dir=_kang_tmp_dir()) as td:
                    inp, out = os.path.join(td, "in"), os.path.join(td, "out.webm")
                    await _download_capped(
                        tg, inp, MAX_INPUT_BYTES,
                        'A mídia para criar figurinha precisa ter até 64 MB. Envie um trecho menor.')
                    await asyncio.to_thread(video_to_webm, inp, out)
                    with open(out, "rb") as source:
                        payload.update(data=source.read(), filename="sticker.webm", pack_type="video")
                emoji = "😂"
            else:
                await status.edit_text("❌ Tipo de mídia não suportado.")
                return
        payload["emoji"] = emoji
        payload["emojis"] = (extract_emojis(" ".join(args)) or [emoji])[:20]
        if create_only:
            await _start_creation(status, user, payload)
            return
        async with _user_operation(user.id, "route"):
            await _route_prepared(status, user, bot, me, payload)
    except Exception as error:
        if "peer_id_invalid" in str(error).lower() and payload.get("mode") == "save":
            _remember_retry(user.id, dict(payload))
        elif isinstance(error, ValueError) and str(error).startswith(
                ('Imagem', 'Vídeo', 'vídeo', 'Conversão', 'Não consegui ler', 'A mídia')):
            await status.edit_text(f"❌ {error}")
            return
        await _kang_error(status, error, bot)


async def _route_prepared(status, user, bot, me, payload):
    try:
        packs = await _sync_user_packs(bot, user, me)
    except Exception as error:
        if isinstance(error, RetryAfter):
            await _kang_error(status, error, bot)
            return
        if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
            logger.warning("Não consegui consultar os packs: %s", error)
        else:
            logger.exception("Não consegui consultar os packs")
        await status.edit_text("❌ Não consegui consultar seus packs agora. Tente /kang novamente em alguns instantes.")
        return
    default = await asyncio.to_thread(get_default_pack, user.id)
    target = next((name for name, _count in packs if name == default), None)
    if not target and len(packs) == 1:
        target = packs[0][0]
    if target:
        try:
            already = await _save_prepared(bot, user, target, payload)
        except PackFullError:
            await _show_panel(status, payload, packs, full=True)
            return
        await _success(status, user, target, already)
    elif not packs:
        name = await _create_new(bot, user, me, payload["pack_type"], payload["emojis"],
                                 lambda emojis: _prepared_input(payload, emojis),
                                 fid=payload.get("fid"))
        if not name:
            raise ValueError("Nenhum nome disponível para criar pack.")
        await _success(status, user, name)
    else:
        await _show_panel(status, payload, packs)


def list_packs(user_id: int):
    with closing(_connect()) as conn:
        return conn.execute(
            "SELECT p.pack_type, p.pack_name, p.sticker_count FROM packs p "
            "JOIN pack_owners o ON o.pack_name=p.pack_name AND o.user_id=p.user_id "
            "WHERE p.user_id=? ORDER BY p.pack_type, p.sticker_count DESC",
            (user_id,)).fetchall()


async def _cmd_vincular(msg, context):
    """Recuperação de packs antigos por confirmação explícita do administrador."""
    admin = owner_id()
    user = msg.from_user
    if not admin or not user or user.id != admin or getattr(msg, "sender_chat", None):
        await msg.reply_text("❌ Só o dono do bot pode vincular packs antigos.")
        return
    args = context.args
    if len(args) == 1:
        reply = getattr(msg, "reply_to_message", None)
        name = getattr(getattr(reply, "sticker", None), "set_name", None)
    elif len(args) in (2, 3):
        name = args[1]
        link = re.fullmatch(r"https?://t\.me/addstickers/([A-Za-z][A-Za-z0-9_]{0,63})/?", name, re.I)
        if link:
            name = link.group(1)
    else:
        name = None
    if not name:
        await msg.reply_text(
            "Responda a uma figurinha do seu pack com /kang vincular.\n"
            "Ou use /kang vincular nome_ou_link_do_pack [ID_do_dono]. Sem ID, vincula a você.")
        return
    try:
        uid = int(args[2]) if len(args) == 3 else user.id
        if uid <= 0 or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name):
            raise ValueError
    except ValueError:
        await msg.reply_text("❌ Nome do pack ou ID inválido.")
        return
    try:
        me = await context.bot.get_me()
        if not name.lower().endswith("_by_" + me.username.lower()):
            await msg.reply_text("❌ Só é possível vincular packs criados por este bot.")
            return
        pack = await context.bot.get_sticker_set(name)
        stickers = getattr(pack, "stickers", None) or []
        if not stickers or getattr(pack, "sticker_type", "regular") != "regular":
            await msg.reply_text("❌ Pack vazio ou formato não suportado.")
            return
        kind = _sticker_kind(stickers[0])
        await asyncio.to_thread(_register_owned_pack, uid, kind, name, len(stickers))
        await asyncio.to_thread(_remember_title, name, getattr(pack, "title", None))
        await msg.reply_text(f"✅ Pack vinculado ao usuário {uid}. Use /kang novamente.")
    except PermissionError:
        await msg.reply_text("❌ Esse pack já está vinculado a outro usuário.")
    except Exception:
        logger.exception("Falha ao vincular pack antigo")
        await msg.reply_text("❌ Não consegui verificar e vincular esse pack.")


def _creation_key(message, user_id):
    return (message.chat_id, user_id)


def _remember_creation(message, user, payload, step):
    now = time.time()
    key = _creation_key(message, user.id)
    for expired in [k for k, v in pending_creation.items() if now - v["ts"] > MENU_TTL]:
        pending_creation.pop(expired, None)
    while len(pending_creation) >= 200 and key not in pending_creation:
        pending_creation.pop(next(iter(pending_creation)))
    state = {**payload, "user": user, "step": step, "prompt": message.message_id, "ts": now}
    pending_creation.pop(key, None)
    pending_creation[key] = state
    _evict_pending_bytes(pending_creation, key)
    return state


class KangCreationReplyFilter(filters.MessageFilter):
    def filter(self, message):
        user = getattr(message, "from_user", None)
        reply = getattr(message, "reply_to_message", None)
        if not user or not reply or getattr(message, "sender_chat", None):
            return False
        state = pending_creation.get(_creation_key(message, user.id))
        return bool(state and state["prompt"] == reply.message_id)


KANG_CREATION_REPLIES = KangCreationReplyFilter()


async def _start_creation(status, user, payload):
    if len({n for _t, n, _c in await asyncio.to_thread(list_packs, user.id)}) >= MAX_PACKS:
        raise ValueError("max_packs")
    message = getattr(status, "message", None) or status
    if not payload.get("pack_type"):
        prompt = await message.reply_text(
            f'<a href="tg://user?id={user.id}">{html.escape(user.first_name)}</a>, '
            "responda a esta mensagem com a figurinha, foto, GIF ou vídeo que iniciará seu novo pack.",
            parse_mode="HTML", reply_markup=ForceReply(selective=True))
        _remember_creation(prompt, user, payload, "media")
        await _edit_kang(status, "✨ Envie a mídia respondendo à mensagem abaixo.")
        return
    prompt = await message.reply_text(
        f'✨ <b>Novo pack</b>\n\n<a href="tg://user?id={user.id}">{html.escape(user.first_name)}</a>, '
        "qual será o título dele? Responda a esta mensagem com até 64 caracteres.\n"
        "Responda cancelar para desistir.",
        parse_mode="HTML",
        reply_markup=ForceReply(selective=True, input_field_placeholder="Título do pack"))
    _remember_creation(prompt, user, payload, "title")
    await _edit_kang(status, "✨ Criação iniciada. Responda à mensagem abaixo.")


async def _finish_creation(status, user, context, payload):
    try:
        me = await context.bot.get_me()
        name = await _create_new(
            context.bot, user, me, payload["pack_type"], payload["emojis"],
            lambda emojis: _prepared_input(payload, emojis), title=payload["title"],
            fid=payload.get("fid"))
        if not name:
            raise ValueError("Nenhum nome de pack disponível.")
        if payload.get("make_default"):
            try:
                await asyncio.to_thread(set_default_pack, user.id, name)
            except Exception:
                logger.exception("Não consegui tornar o novo pack o padrão")
        await _success(status, user, name)
    except Exception as error:
        await _kang_error(status, error, context.bot)


async def kang_creation_reply(update, context):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or getattr(message, "sender_chat", None):
        return
    key = _creation_key(message, user.id)
    state = pending_creation.get(key)
    reply = getattr(message, "reply_to_message", None)
    if not state or not reply or reply.message_id != state["prompt"]:
        return
    if time.time() - state["ts"] > MENU_TTL:
        pending_creation.pop(key, None)
        pending_kang.pop((message.chat_id, state["prompt"]), None)
        await message.reply_text("⏳ Criação expirada. Use /kang novamente.")
        return
    text = (message.text or "").strip()
    if text.lower() in ("cancelar", "cancel", "cancelado"):
        pending_creation.pop(key, None)
        pending_kang.pop((message.chat_id, state["prompt"]), None)
        await message.reply_text("❌ Criação cancelada.")
        return
    if state["step"] == "media":
        pending_creation.pop(key, None)
        await cmd_kang(update, context, create_only=True)
        if key not in pending_creation:
            pending_creation[key] = state
            _evict_pending_bytes(pending_creation, key)
        elif state.get("make_default"):
            pending_creation[key]["make_default"] = True
        return
    if state["step"] == "title":
        if not 1 <= len(text) <= 64:
            await message.reply_text("O título precisa ter de 1 a 64 caracteres. Responda à mensagem do título novamente.")
            return
        # Consuma a resposta antes do await, impedindo duas criações paralelas.
        pending_creation.pop(key, None)
        state["title"] = text
        try:
            prompt = await message.reply_text(
                "Escolha os emojis do pack: responda a esta mensagem com até 20 emojis ou toque em Pular.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⏭ Pular", callback_data="kg_skip")],
                    [InlineKeyboardButton("❌ Cancelar", callback_data="kg_x")]]))
        except Exception:
            pending_creation[key] = state
            _evict_pending_bytes(pending_creation, key)
            raise
        next_state = _remember_creation(prompt, user, state, "emoji")
        _remember_pending(prompt.chat_id, prompt.message_id, {**next_state, "mode": "creation_emoji"})
        return
    emojis = extract_emojis(text)
    if not emojis or len(emojis) > 20:
        await message.reply_text("Envie de 1 a 20 emojis respondendo à pergunta acima, ou toque em Pular.")
        return
    if not _acquire_user_preparation(user.id):
        await message.reply_text("⏳ Você já tem figurinhas sendo preparadas. Aguarde um instante e responda novamente.")
        return
    try:
        pending_creation.pop(key, None)
        pending_kang.pop((message.chat_id, state["prompt"]), None)
        state["emojis"] = emojis
        status = await message.reply_text("✨ Criando seu pack...")
        await _finish_creation(status, user, context, state)
    finally:
        _release_user_preparation(user.id)


async def callback_kang(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.message:
        return
    key = (query.message.chat.id, query.message.message_id)
    payload = pending_kang.get(key)
    if payload and query.from_user and query.from_user.id == payload.get("user_id"):
        action = (query.data or "")[3:] if (query.data or "").startswith("kg_") else ""
        substantive = action in ("retry", "new", "skip") or action.isdigit()
        acquired = False
        if substantive and time.time() - payload.get("ts", 0) <= MENU_TTL:
            acquired = _acquire_user_preparation(query.from_user.id)
            if not acquired:
                await query.answer("Você já tem figurinhas sendo preparadas. Aguarde um instante.",
                                   show_alert=True)
                return
        try:
            lock = payload.setdefault("_lock", asyncio.Lock())
            async with lock:
                await _callback_kang_locked(update, context)
        finally:
            if acquired:
                _release_user_preparation(query.from_user.id)
    else:
        await _callback_kang_locked(update, context)


async def _callback_kang_locked(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("kg_") or not query.message:
        return
    message = query.message
    key = (message.chat.id, message.message_id)
    payload = pending_kang.get(key)
    if not payload or time.time() - payload.get("ts", 0) > MENU_TTL:
        pending_kang.pop(key, None)
        await query.answer("Menu expirado — mande /kang novamente.", show_alert=True)
        return
    user = query.from_user
    if not user or user.id != payload["user_id"]:
        await query.answer("Só quem chamou pode escolher.", show_alert=True)
        return
    action = query.data[3:]
    if action == "x":
        pending_kang.pop(key, None)
        if payload.get("mode") == "retry":
            _pending_retry.pop(user.id, None)
        creation = pending_creation.get((key[0], user.id))
        if creation and creation["prompt"] == key[1]:
            pending_creation.pop((key[0], user.id), None)
        await query.answer()
        await _edit_kang(query, "❌ Cancelado.")
        return
    packs = payload.get("packs") or []
    mode = payload.get("mode", "save")
    if action == "retry" and mode == "retry":
        original = payload.get("retry_payload")
        pending_kang.pop(key, None)
        _pending_retry.pop(user.id, None)
        await query.answer()
        if not original:
            await _edit_kang(query, "❌ Figurinha pendente expirada. Envie /kang novamente.")
            return
        await _edit_kang(query, "🦹‍♂️ Roubando figurinha...")
        try:
            me = await context.bot.get_me()
            async with _user_operation(user.id, "route"):
                await _route_prepared(query, user, context.bot, me, original)
        except Exception as error:
            if "peer_id_invalid" in str(error).lower():
                _remember_retry(user.id, dict(original))
            await _kang_error(query, error, context.bot)
        return
    if action.startswith("page_"):
        try:
            page = int(action[5:])
            if page < 0 or page * MAX_PACKS >= len(packs):
                raise ValueError
        except ValueError:
            await query.answer("Página inválida.", show_alert=True)
            return
        await query.answer()
        await _show_panel(query, payload, packs, payload.get("full", False), page)
        return
    if mode == "creation_emoji":
        if action != "skip":
            await query.answer("Opção inválida.", show_alert=True)
            return
        creation = pending_creation.get((key[0], user.id))
        if not creation or creation["prompt"] != key[1]:
            await query.answer("Criação expirada. Use /kang novamente.", show_alert=True)
            return
        pending_kang.pop(key, None)
        pending_creation.pop((key[0], user.id), None)
        payload["emojis"] = ["😄"]
        await query.answer("Criando...")
        await _finish_creation(query, user, context, payload)
        return
    if mode == "default" and action == "none":
        pending_kang.pop(key, None)
        await asyncio.to_thread(set_default_pack, user.id)
        await query.answer()
        await _edit_kang(query, "✅ Pack padrão removido. Com vários packs, o /kang vai mostrar a escolha.")
        return
    if action == "new" and mode in ("save", "default"):
        pending_kang.pop(key, None)
        await query.answer()
        try:
            await _start_creation(query, user, {**payload, "make_default": mode == "default"})
        except Exception as error:
            await _kang_error(query, error, context.bot)
        return
    try:
        index = int(action)
        if not 0 <= index < len(packs):
            raise ValueError
    except ValueError:
        await query.answer("Opção inválida. Use /kang novamente.", show_alert=True)
        return
    name = packs[index][0]
    if not await asyncio.to_thread(_owns_pack, user.id, name):
        pending_kang.pop(key, None)
        await query.answer("Esse pack não está vinculado a você.", show_alert=True)
        await _edit_kang(query, "❌ Pack não autorizado. Use /kang novamente.")
        return
    pending_kang.pop(key, None)
    await query.answer("Salvando..." if mode == "save" else "Definindo padrão...")
    try:
        if mode == "default":
            pack = await _com_retry(lambda: context.bot.get_sticker_set(name))
            if len(getattr(pack, "stickers", None) or []) >= MAX_STICKERS:
                await _show_panel(query, payload, packs, full=True)
                return
            await asyncio.to_thread(set_default_pack, user.id, name)
            title = await asyncio.to_thread(_pack_title, name)
            await _edit_kang(query, f"⭐ Pack padrão: <b>{html.escape(title)}</b>.",
                             parse_mode="HTML", reply_markup=_done_kb(name))
        else:
            await _edit_kang(query, "🦹‍♂️ Roubando figurinha...")
            try:
                already = await _save_prepared(context.bot, user, name, payload)
            except PackFullError:
                me = await context.bot.get_me()
                refreshed = await _sync_user_packs(context.bot, user, me)
                await _show_panel(query, payload, refreshed, full=True)
                return
            await _success(query, user, name, already)
    except Exception as error:
        await _kang_error(query, error, context.bot)


