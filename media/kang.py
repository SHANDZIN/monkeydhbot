import io
import html
import logging
import os
import re
import time
import asyncio
import sqlite3
import tempfile
import subprocess
from contextlib import asynccontextmanager, closing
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
from utils import owner_id

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kang.db")
logger = logging.getLogger(__name__)
MAX_PACKS = 10
MAX_STICKERS = 120
MAX_INPUT_BYTES = 64 * 1024 * 1024
MENU_TTL = 600
_user_operations = {}
_preparing = 0


@asynccontextmanager
async def _user_operation(user_id, operation):
    key = (user_id, operation)
    entry = _user_operations.setdefault(key, {"lock": asyncio.Lock(), "users": 0})
    entry["users"] += 1
    try:
        async with entry["lock"]:
            yield
    finally:
        entry["users"] -= 1
        if not entry["users"]:
            _user_operations.pop(key, None)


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

def init_db():
    conn = sqlite3.connect(DB_PATH, timeout=0.5)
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
    # A tabela antiga podia memorizar um pack alheio depois de /kang.
    # Só vínculos com propriedade comprovada entram nesta tabela.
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
    conn.close()


def get_active_pack(user_id: int, pack_type: str):
    conn = sqlite3.connect(DB_PATH, timeout=0.5)
    cur = conn.cursor()
    cur.execute("""
        SELECT p.pack_name, p.sticker_count
        FROM packs p JOIN pack_owners o ON o.pack_name=p.pack_name AND o.user_id=p.user_id
        WHERE p.user_id=? AND p.pack_type=?
        ORDER BY p.is_default DESC, sticker_count DESC
        LIMIT 1
    """, (user_id, pack_type))
    row = cur.fetchone()
    conn.close()
    return row


def save_pack(user_id: int, pack_type: str, pack_name: str, count: int):
    if not _owns_pack(user_id, pack_name):
        raise PermissionError("Pack não pertence a este usuário.")
    conn = sqlite3.connect(DB_PATH, timeout=0.5)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO packs
        (user_id, pack_type, pack_name, sticker_count)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id, pack_type, pack_name) DO UPDATE SET sticker_count=excluded.sticker_count
    """, (user_id, pack_type, pack_name, count))
    conn.commit()
    conn.close()


def _owner_of_pack(pack_name):
    with closing(sqlite3.connect(DB_PATH, timeout=0.5)) as conn:
        row = conn.execute("SELECT user_id FROM pack_owners WHERE pack_name=?",
                           (pack_name,)).fetchone()
    return row[0] if row else None


def _owns_pack(user_id, pack_name):
    return user_id is not None and _owner_of_pack(pack_name) == user_id


def _register_owned_pack(user_id, pack_type, pack_name, count):
    """Só chamar após criar o pack, comprovar nome por ID ou vinculação administrativa."""
    with closing(sqlite3.connect(DB_PATH, timeout=0.5)) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO pack_owners VALUES (?, ?)", (pack_name, user_id))
        row = conn.execute("SELECT user_id FROM pack_owners WHERE pack_name=?", (pack_name,)).fetchone()
        if row[0] != user_id:
            raise PermissionError("Pack já vinculado a outro usuário.")
        conn.execute(
            "INSERT INTO packs (user_id, pack_type, pack_name, sticker_count) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, pack_type, pack_name) DO UPDATE SET sticker_count=excluded.sticker_count",
            (user_id, pack_type, pack_name, count))


def get_default_pack(user_id):
    with closing(sqlite3.connect(DB_PATH, timeout=0.5)) as conn:
        row = conn.execute(
            "SELECT p.pack_name FROM packs p JOIN pack_owners o ON o.pack_name=p.pack_name AND o.user_id=p.user_id "
            "WHERE p.user_id=? AND p.is_default=1 LIMIT 1", (user_id,)).fetchone()
    return row[0] if row else None


def set_default_pack(user_id, name=None):
    with closing(sqlite3.connect(DB_PATH, timeout=0.5)) as conn, conn:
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
    if isinstance(title, str) and title.strip():
        with closing(sqlite3.connect(DB_PATH, timeout=0.5)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO pack_titles VALUES (?, ?)", (name, title.strip()[:64]))


def _pack_title(name):
    with closing(sqlite3.connect(DB_PATH, timeout=0.5)) as conn:
        row = conn.execute("SELECT title FROM pack_titles WHERE pack_name=?", (name,)).fetchone()
    return row[0] if row else name.split("_by_", 1)[0]


def resize_static(raw: bytes) -> bytes:
    with Image.open(io.BytesIO(raw)) as source:
        if source.width * source.height > 40_000_000:
            raise ValueError('Imagem grande demais para criar figurinha.')
        img = ImageOps.exif_transpose(source).convert("RGBA")
    w, h = img.size
    scale = min(512 / w, 512 / h)
    img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)

    out = io.BytesIO()
    img.save(out, "WEBP", lossless=True)
    if out.tell() > 450 * 1024:

        out = io.BytesIO()
        img.save(out, "WEBP", quality=80, method=6)
    return out.getvalue()


def video_to_webm(inp: str, out: str):
    """Converte p/ sticker .webm ≤256KB (escada de perfis até caber)."""
    profiles = [(30, "500k"), (24, "350k"), (20, "280k"),
                (15, "180k"), (10, "120k")]

    nth = str(max(1, min(8, os.cpu_count() or 4)))
    last = 0
    for fps, bitrate in profiles:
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
            timeout=120,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        last = os.path.getsize(out) if os.path.exists(out) else 0
        if 0 < last <= 256 * 1024:
            return
    raise ValueError(f"vídeo não coube em 256KB (menor perfil: {last} bytes)")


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
    try:
        conn = sqlite3.connect(DB_PATH, timeout=0.5)
        try:
            conn.execute(
                "DELETE FROM packs WHERE user_id=? AND pack_type=? AND pack_name=?",
                (user_id, pack_type, pack_name))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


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


def _remember_pending(chat_id, msg_id, payload):
    now = time.time()
    payload["ts"] = now
    pending_kang[(chat_id, msg_id)] = payload
    for k in [k for k, v in pending_kang.items() if now - v.get("ts", now) > MENU_TTL]:
        pending_kang.pop(k, None)
    while len(pending_kang) > 200:
        pending_kang.pop(next(iter(pending_kang)), None)


async def _sync_user_packs(bot, user, me, pack_type=None, src=None):
    """Valida vínculos seguros; só redescobre nomes legados por ID, nunca pelo sticker de origem."""
    stored = {n: t for t, n, _c in await asyncio.to_thread(list_packs, user.id) if pack_type is None or t == pack_type}
    rows = list(stored)

    async def _check(name):
        try:
            s = await _com_retry(lambda: bot.get_sticker_set(name))
        except Exception as e:
            if _is_not_found_error(e):
                await asyncio.to_thread(del_pack, user.id, stored[name], name)
                return None
            raise
        sts = getattr(s, "stickers", None) or []
        if getattr(s, "sticker_type", "regular") != "regular":
            return None
        if pack_type is not None and not _set_matches_type(s, pack_type):
            return None
        await asyncio.to_thread(save_pack, user.id, stored[name], name, len(sts))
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
    return out




async def _com_retry(coro_fn, tents=3):
    """Executa coro_fn() com backoff em erro transitório de rede.

    Erro definitivo (pack cheio, emoji, sem direito) sai na hora;
    timeout/rede tenta de novo. Evita 'Erro interno' em soluço do Telegram.
    """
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




async def _create_new(bot, user, me, pack_type: str, emoji, mk, title=None):
    async with _user_operation(user.id, "create"):
        return await _create_new_locked(bot, user, me, pack_type, emoji, mk, title)


async def _create_new_locked(bot, user, me, pack_type: str, emoji, mk, title=None):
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
                    # A criação pode ter sido concluída antes de perdermos a
                    # resposta. O nome contém nosso ID, e a adição é idempotente.
                    return await bot.add_sticker_to_set(user_id=user.id, name=name, sticker=mk(emojis))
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
        await asyncio.to_thread(_register_owned_pack, user.id, pack_type, name, 1)
        await asyncio.to_thread(_remember_title, name, base_title if title or num == 0 else f"{base_title[:58]} {num + 1}")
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
            await _com_retry(lambda: bot.add_sticker_to_set(
                user_id=user.id, name=name, sticker=_prepared_input(payload)))
        except Exception as error:
            if _is_full_error(error):
                raise PackFullError("Pack cheio.") from error
            if not _is_emoji_error(error):
                raise
            await _com_retry(lambda: bot.add_sticker_to_set(
                user_id=user.id, name=name, sticker=_prepared_input(payload, ["😄"])))
    kind = next((t for t, n, _c in await asyncio.to_thread(list_packs, user.id) if n.lower() == name.lower()), payload["pack_type"])
    # Não perca o vínculo nem o padrão se a atualização da contagem falhar.
    count = previous_count + (not already)
    try:
        updated = await bot.get_sticker_set(name)
        count = len(getattr(updated, "stickers", None) or [])
        await asyncio.to_thread(_remember_title, name, getattr(updated, "title", None))
    except NetworkError as error:
        logger.warning("Não consegui atualizar a contagem do pack: %s", error)
    await asyncio.to_thread(save_pack, user.id, kind, name, count)
    await asyncio.to_thread(_remember_title, name, getattr(pack, "title", None))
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
    if mode == "default":
        lines.append("\n⭐ O pack padrão recebe os próximos /kang automaticamente.")
    elif payload.get("full"):
        lines.append("\nO pack escolhido está cheio. Escolha outro ou crie um novo.")
    return "\n".join(lines)


def _panel_keyboard(payload, page=0):
    packs = payload.get("packs") or []
    mode = payload.get("mode", "save")
    rows = []
    start = page * MAX_PACKS
    for i, (name, count) in enumerate(packs[start:start + MAX_PACKS], start):
        if count < MAX_STICKERS:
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
    elif "PEER_ID_INVALID" in str(error):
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
    message = update.message
    user = getattr(message, 'from_user', None)
    if not message or not user or getattr(message, 'sender_chat', None):
        return
    if _preparing >= 4:
        await message.reply_text('⏳ Estou preparando outras figurinhas. Tente novamente em instantes.')
        return
    _preparing += 1
    try:
        await _cmd_kang(update, context, create_only=create_only)
    finally:
        _preparing -= 1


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
        # Gerenciamento privado, acessível pelo mesmo /kang.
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
            # Figurinhas existentes já são válidas no Telegram; preserve .TGS,
            # .WEBM e transparência usando file_id, sem baixar nem converter.
            payload.update(file_id=sticker.file_id, pack_type=_sticker_kind(sticker),
                           src=getattr(sticker, "set_name", None),
                           fid=getattr(sticker, "file_unique_id", None))
            emoji = getattr(sticker, "emoji", None) or emoji
        elif getattr(reply, "photo", None):
            tg = await bot.get_file(reply.photo[-1].file_id)
            raw = bytes(await tg.download_as_bytearray())
            payload.update(data=await asyncio.to_thread(resize_static, raw),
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
            tg = await bot.get_file(media.file_id)
            if "tgsticker" in mime or filename.endswith(".tgs"):
                raw = bytes(await tg.download_as_bytearray())
                if not raw or len(raw) > 64 * 1024:
                    await status.edit_text("❌ A figurinha .TGS precisa ter até 64KB.")
                    return
                payload.update(data=raw, filename="sticker.tgs", pack_type="animated")
            elif mime.startswith("image/"):
                raw = bytes(await tg.download_as_bytearray())
                payload.update(data=await asyncio.to_thread(resize_static, raw),
                               filename="sticker.webp", pack_type="static")
            elif mime.startswith("video/"):
                with tempfile.TemporaryDirectory(prefix="bot-kang-", dir=_KANG_TMP) as td:
                    inp, out = os.path.join(td, "in"), os.path.join(td, "out.webm")
                    await tg.download_to_drive(inp)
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
                                 lambda emojis: _prepared_input(payload, emojis))
        if not name:
            raise ValueError("Nenhum nome disponível para criar pack.")
        await _success(status, user, name)
    else:
        await _show_panel(status, payload, packs)


def list_packs(user_id: int):
    conn = sqlite3.connect(DB_PATH, timeout=0.5)
    try:
        return conn.execute(
            "SELECT p.pack_type, p.pack_name, p.sticker_count FROM packs p "
            "JOIN pack_owners o ON o.pack_name=p.pack_name AND o.user_id=p.user_id "
            "WHERE p.user_id=? ORDER BY p.pack_type, p.sticker_count DESC",
            (user_id,)).fetchall()
    finally:
        conn.close()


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
    pending_creation[key] = state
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
            lambda emojis: _prepared_input(payload, emojis), title=payload["title"])
        if not name:
            raise ValueError("Nenhum nome de pack disponível.")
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
            raise
        next_state = _remember_creation(prompt, user, state, "emoji")
        _remember_pending(prompt.chat_id, prompt.message_id, {**next_state, "mode": "creation_emoji"})
        return
    emojis = extract_emojis(text)
    if not emojis or len(emojis) > 20:
        await message.reply_text("Envie de 1 a 20 emojis respondendo à pergunta acima, ou toque em Pular.")
        return
    pending_creation.pop(key, None)
    pending_kang.pop((message.chat_id, state["prompt"]), None)
    state["emojis"] = emojis
    status = await message.reply_text("✨ Criando seu pack...")
    await _finish_creation(status, user, context, state)


async def callback_kang(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.message:
        return
    key = (query.message.chat.id, query.message.message_id)
    payload = pending_kang.get(key)
    if payload and query.from_user and query.from_user.id == payload.get("user_id"):
        lock = payload.setdefault("_lock", asyncio.Lock())
        async with lock:
            await _callback_kang_locked(update, context)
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
        creation = pending_creation.get((key[0], user.id))
        if creation and creation["prompt"] == key[1]:
            pending_creation.pop((key[0], user.id), None)
        await query.answer()
        await _edit_kang(query, "❌ Cancelado.")
        return
    packs = payload.get("packs") or []
    mode = payload.get("mode", "save")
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
            await _start_creation(query, user, payload)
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


init_db()
