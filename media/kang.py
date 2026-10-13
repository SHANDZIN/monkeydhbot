import io
import logging
import os
import re
import time
import asyncio
import sqlite3
import tempfile
import subprocess
from contextlib import closing
from PIL import Image, ImageOps

from telegram import (
    Update,
    InputSticker,
    InlineKeyboardButton,
    InlineKeyboardMarkup
)
from telegram.ext import ContextTypes
from telegram.error import BadRequest, NetworkError
from utils import owner_id

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kang.db")
logger = logging.getLogger(__name__)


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
    conn = sqlite3.connect(DB_PATH, timeout=15)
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
    for uid, kind, name in cur.execute(
            "SELECT user_id, pack_type, pack_name FROM packs").fetchall():
        if not isinstance(uid, int) or uid <= 0 or kind not in ("static", "video") or not isinstance(name, str):
            continue
        prefix = "v" if kind == "video" else "a"
        # Nomes legados por ID são imutáveis; @username pode mudar de dono.
        if re.fullmatch(rf"{prefix}_(?:\d+_)?{uid}_by_[A-Za-z0-9_]+", name):
            cur.execute("INSERT OR IGNORE INTO pack_owners VALUES (?, ?)", (name, uid))
    conn.commit()
    conn.close()


def get_active_pack(user_id: int, pack_type: str):
    conn = sqlite3.connect(DB_PATH, timeout=15)
    cur = conn.cursor()
    cur.execute("""
        SELECT p.pack_name, p.sticker_count
        FROM packs p JOIN pack_owners o ON o.pack_name=p.pack_name AND o.user_id=p.user_id
        WHERE p.user_id=? AND p.pack_type=?
        ORDER BY sticker_count DESC
        LIMIT 1
    """, (user_id, pack_type))
    row = cur.fetchone()
    conn.close()
    return row


def save_pack(user_id: int, pack_type: str, pack_name: str, count: int):
    if not _owns_pack(user_id, pack_name):
        raise PermissionError("Pack não pertence a este usuário.")
    conn = sqlite3.connect(DB_PATH, timeout=15)
    cur = conn.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO packs
        (user_id, pack_type, pack_name, sticker_count)
        VALUES (?, ?, ?, ?)
    """, (user_id, pack_type, pack_name, count))
    conn.commit()
    conn.close()


def _owns_pack(user_id, pack_name):
    with closing(sqlite3.connect(DB_PATH, timeout=15)) as conn:
        row = conn.execute("SELECT user_id FROM pack_owners WHERE pack_name=?",
                           (pack_name,)).fetchone()
    return bool(row and row[0] == user_id)


def _register_owned_pack(user_id, pack_type, pack_name, count):
    """Só chamar após criar o pack, comprovar nome por ID ou vinculação administrativa."""
    with closing(sqlite3.connect(DB_PATH, timeout=15)) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO pack_owners VALUES (?, ?)", (pack_name, user_id))
        row = conn.execute("SELECT user_id FROM pack_owners WHERE pack_name=?", (pack_name,)).fetchone()
        if row[0] != user_id:
            raise PermissionError("Pack já vinculado a outro usuário.")
        conn.execute(
            "INSERT OR REPLACE INTO packs (user_id, pack_type, pack_name, sticker_count) VALUES (?, ?, ?, ?)",
            (user_id, pack_type, pack_name, count))


def resize_static(raw: bytes) -> bytes:
    with Image.open(io.BytesIO(raw)) as source:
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


def _clean_username(username=None):
    """Normaliza @username p/ usar no nome do pack (só letras, dígitos e _)."""
    if not username:
        return None
    u = username.strip().lstrip("@")
    u = re.sub(r"[^A-Za-z0-9_]", "", u).strip("_").lower()
    if not u or not u[0].isalpha():
        return None
    return u


def _texto_menu_kang(pack_type):
    tipo = "animado" if pack_type == "video" else "estático"
    return f"📦 Salvar sticker <b>{tipo}</b> onde?"


def _menu_kang(usable, me_un, so_criar=False):
    """Menu: lista de packs + cancelar (+ criar só no modo cego)."""
    rows = []
    if not so_criar:
        for i, (nm, qtd) in enumerate(usable[:10]):
            label = nm
            suf = "_by_" + (me_un or "")
            if suf.lower() != "_by_" and label.lower().endswith(suf.lower()):
                label = label[: -len(suf)]
            rows.append([InlineKeyboardButton(
                f"📦 {label} ({qtd}/120)", callback_data=f"kg_{i}")])
    else:
        rows.append([InlineKeyboardButton("✨ Criar pack novo", callback_data="kg_new")])
    rows.append([InlineKeyboardButton("❌ Cancelar", callback_data="kg_x")])
    return InlineKeyboardMarkup(rows)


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
        conn = sqlite3.connect(DB_PATH, timeout=15)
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
            or "not found" in low or "not exist" in low
            or "nvalid" in low)


def _is_occupied_error(e):
    low = str(e).lower()
    return ("occupied" in low or "taken" in low
            or "already exist" in low or "already occupied" in low)


def _is_full_error(e):
    low = str(e).lower()
    return "too_many" in low or "too many" in low or "full" in low


def _set_matches_type(s, pack_type: str):
    """Evita add estático em pack de vídeo e vice-versa (daria Stickerset_invalid)."""
    try:
        sts = getattr(s, "stickers", None) or []
        if not sts:
            return True
        f = sts[0]
        is_v = bool(getattr(f, "is_video", False))
        is_a = bool(getattr(f, "is_animated", False))
        if pack_type == "video":
            return is_v
        return (not is_v) and (not is_a)
    except Exception:
        return True


def _pack_candidates(user, me, pack_type: str):
    """Nomes para criação e packs registrados; o nome sozinho não autoriza gravação.

    Packs novos usam username, nunca id. Nomes com id só reaproveitam
    packs antigos (db perdido). A ordem deixa o caso comum em 1-2 consultas.
    """
    uname = _clean_username(getattr(user, "username", None))
    if not uname:
        raise ValueError("no_username")
    prefix = "v" if pack_type == "video" else "a"
    cands = [_fit_pack_name(prefix, uname, me.username)]
    row = get_active_pack(user.id, pack_type)
    if row and row[1] < 120:
        cands.insert(0, row[0])
    cands += [f"{prefix}_{user.id}_by_{me.username}"]
    cands += [f"{prefix}_{i}_{user.id}_by_{me.username}" for i in range(20)]
    cands += [_fit_pack_name(prefix, uname, me.username, i) for i in range(20)]
    seen = set()
    out = []
    for n in cands:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _mk_input(data: bytes, filename: str, pack_type: str, emo: str):
    bio = io.BytesIO(data)
    bio.name = filename
    return InputSticker(
        sticker=bio,
        emoji_list=[emo],
        format="video" if pack_type == "video" else "static")


pending_kang = {}


def _remember_pending(chat_id, msg_id, payload):
    now = time.time()
    payload["ts"] = now
    pending_kang[(chat_id, msg_id)] = payload
    for k in [k for k, v in pending_kang.items() if now - v.get("ts", now) > 600]:
        pending_kang.pop(k, None)
    while len(pending_kang) > 200:
        pending_kang.pop(next(iter(pending_kang)), None)


async def _sync_user_packs(bot, user, me, pack_type: str, src=None):
    """Valida vínculos seguros; só redescobre nomes legados por ID, nunca pelo sticker de origem."""
    rows = [n for t, n, _c in list_packs(user.id) if t == pack_type]

    async def _check(name):
        try:
            s = await bot.get_sticker_set(name)
        except Exception as e:
            if isinstance(e, NetworkError) and not isinstance(e, BadRequest):
                raise
            if _is_not_found_error(e):
                del_pack(user.id, pack_type, name)
            return None
        sts = getattr(s, "stickers", None) or []
        if not _set_matches_type(s, pack_type):
            return None
        return (name, len(sts))

    valid = []
    if rows:
        checked = await asyncio.gather(*[_check(n) for n in rows], return_exceptions=True)
        for result in checked:
            if isinstance(result, NetworkError) and not isinstance(result, BadRequest):
                raise result
        valid = [c for c in checked if isinstance(c, tuple)]

    if valid:
        return valid


    prefix = "v" if pack_type == "video" else "a"
    probes = []
    probes.append(f"{prefix}_{user.id}_by_{me.username}")
    probes += [f"{prefix}_{i}_{user.id}_by_{me.username}" for i in range(10)]
    seen = set()
    uniq = []
    for p in probes:
        if p and p not in seen:
            seen.add(p)
            uniq.append(p)

    async def _probe(name):
        try:
            s = await bot.get_sticker_set(name)
        except NetworkError as e:
            if not isinstance(e, BadRequest):
                raise
            return None
        except Exception:
            return None
        sts = getattr(s, "stickers", None) or []
        if len(sts) >= 120 or not _set_matches_type(s, pack_type):
            return None


        return (name, len(sts))

    found = await asyncio.gather(*[_probe(p) for p in uniq], return_exceptions=True)
    for result in found:
        if isinstance(result, NetworkError) and not isinstance(result, BadRequest):
            raise result
    out = [f for f in found if isinstance(f, tuple)]
    for name, count in out:
        _register_owned_pack(user.id, pack_type, name, count)
    return out


async def _sticker_no_set(bot, set_name, file_unique_id):
    """Evita duplicatas em um pack cuja propriedade já foi verificada."""
    if not set_name or not file_unique_id:
        return False
    try:
        s = await bot.get_sticker_set(set_name)
    except Exception:
        return False
    try:
        return any(getattr(st, "file_unique_id", None) == file_unique_id
                   for st in (getattr(s, "stickers", None) or []))
    except Exception:
        return False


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


async def _steal_loop(bot, user, me, pack_type: str, title, emoji, mk, extra_first=None):
    """Tenta adicionar ao pack existente ou criar. Retorna o nome ou None."""
    async def _create_with_fallback(name):
        try:
            await _com_retry(lambda: bot.create_new_sticker_set(
                user_id=user.id, name=name, title=title, stickers=[mk(emoji)]))
        except Exception as e:
            if _is_emoji_error(e) and emoji != "😄":
                await _com_retry(lambda: bot.create_new_sticker_set(
                    user_id=user.id, name=name, title=title, stickers=[mk("😄")]))
            else:
                raise

    async def _add_with_fallback(name):
        if not _owns_pack(user.id, name):
            raise PermissionError("Pack não pertence a este usuário.")
        try:
            await _com_retry(lambda: bot.add_sticker_to_set(
                user_id=user.id, name=name, sticker=mk(emoji)))
        except Exception as e:
            if _is_emoji_error(e) and emoji != "😄":
                await _com_retry(lambda: bot.add_sticker_to_set(
                    user_id=user.id, name=name, sticker=mk("😄")))
            else:
                raise

    names = list(extra_first or []) + _pack_candidates(user, me, pack_type)
    seen = set()
    cands = []
    for n in names:
        if n not in seen:
            seen.add(n)
            cands.append(n)
    first_free = None
    for pack_name in cands:
        is_legacy = f"_{user.id}_by_" in pack_name
        try:
            s = await bot.get_sticker_set(pack_name)
        except Exception as e:
            if not _is_not_found_error(e):
                continue
            if is_legacy:
                continue
            if first_free is None:
                first_free = pack_name
            continue
        if len(s.stickers) >= 120:
            continue
        if not _set_matches_type(s, pack_type):
            continue
        if not _owns_pack(user.id, pack_name):
            continue
        try:
            await _add_with_fallback(pack_name)
        except Exception as e:
            if (_is_not_found_error(e) or _is_occupied_error(e)
                    or _is_full_error(e)):
                del_pack(user.id, pack_type, pack_name)
                continue
            raise
        try:
            s2 = await bot.get_sticker_set(pack_name)
            save_pack(user.id, pack_type, pack_name, len(s2.stickers))
        except Exception:
            row = get_active_pack(user.id, pack_type)
            save_pack(user.id, pack_type, pack_name, (row[1] if row else 0) + 1)
        return pack_name
    if first_free is not None:
        try:
            await _create_with_fallback(first_free)
            _register_owned_pack(user.id, pack_type, first_free, 1)
            return first_free
        except Exception as e2:
            if not (_is_occupied_error(e2) or _is_not_found_error(e2)
                    or _is_full_error(e2)):
                raise
    try:
        return await _create_new(bot, user, me, pack_type, emoji, mk)
    except Exception:
        return None


async def _create_new(bot, user, me, pack_type: str, emoji, mk):
    """Cria um pack novo por username (nunca id). Título numerado
    (Pack 2, 3...) p/ distinguir no @Stickers. Retorna o nome ou None."""
    uname = _clean_username(getattr(user, "username", None))
    if not uname:
        raise ValueError("no_username")
    prefix = "v" if pack_type == "video" else "a"
    base_title = f"{user.first_name}'s Stickers"

    async def _create(name, num):
        title = base_title if num == 0 else f"{base_title} {num + 1}"
        try:
            await _com_retry(lambda: bot.create_new_sticker_set(
                user_id=user.id, name=name, title=title, stickers=[mk(emoji)]))
        except Exception as e:
            if _is_emoji_error(e) and emoji != "😄":
                await _com_retry(lambda: bot.create_new_sticker_set(
                    user_id=user.id, name=name, title=title, stickers=[mk("😄")]))
            else:
                raise

    chain = [(_fit_pack_name(prefix, uname, me.username), 0)]
    chain += [(_fit_pack_name(prefix, uname, me.username, i), i + 1) for i in range(20)]
    seen = set()
    for name, num in chain:
        if name in seen:
            continue
        seen.add(name)
        try:
            await bot.get_sticker_set(name)
            continue
        except Exception as e:
            if not _is_not_found_error(e):
                continue
        try:
            await _create(name, num)
        except Exception as e:
            if (_is_occupied_error(e) or _is_not_found_error(e)
                    or _is_full_error(e)):
                continue
            raise
        _register_owned_pack(user.id, pack_type, name, 1)
        return name
    return None


def _done_kb(name):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📦 Abrir pack", url=f"https://t.me/addstickers/{name}")]])

async def cmd_kang(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    bot = context.bot

    if not msg:
        return
    if context.args and context.args[0].lower() == "vincular":
        await _cmd_vincular(msg, context)
        return
    if not msg.reply_to_message:
        await msg.reply_text("❌ Responda uma figurinha, foto, gif ou vídeo com /kang")
        return

    reply = msg.reply_to_message
    user = msg.from_user
    if not user:
        return
    if not _clean_username(getattr(user, "username", None)):
        await msg.reply_text(
            "❌ Você precisa ter um @username no Telegram para usar /kang.\n"
            "Crie em Configurações → Nome de usuário e tente de novo.")
        return
    status = await msg.reply_text("🦹‍♂️ Roubando figurinha...")
    me = None

    try:
        try:
            me = await bot.get_me()
        except Exception:
            me = None
        if me is None:
            await status.edit_text("❌ Não consegui falar com o Telegram agora.")
            return

        data = None
        filename = None
        emoji = "😄"
        pack_type = None

        if reply.sticker:
            s = reply.sticker

            if s.is_animated:
                await status.edit_text("❌ Stickers .tgs não são suportados.")
                return

            tg = await bot.get_file(s.file_id)
            raw = bytes(await tg.download_as_bytearray())
            emoji = s.emoji or emoji

            if s.is_video:
                if len(raw) > 256 * 1024:
                    await status.edit_text("❌ Sticker animado excede 256KB.")
                    return

                pack_type = "video"
                data = raw
                filename = "sticker.webm"

            else:
                pack_type = "static"
                data = await asyncio.to_thread(resize_static, raw)
                filename = "sticker.webp"

        elif reply.photo:
            pack_type = "static"
            photo = reply.photo[-1]
            tg = await bot.get_file(photo.file_id)
            raw = bytes(await tg.download_as_bytearray())
            data = await asyncio.to_thread(resize_static, raw)
            filename = "sticker.webp"
            emoji = "📸"

        elif reply.animation or reply.video:
            pack_type = "video"
            media = reply.animation or reply.video
            tg = await bot.get_file(media.file_id)

            with tempfile.TemporaryDirectory(prefix="bot-kang-", dir=_KANG_TMP) as td:
                inp = os.path.join(td, "in")
                out = os.path.join(td, "out.webm")
                await tg.download_to_drive(inp)
                try:
                    await asyncio.to_thread(video_to_webm, inp, out)
                except ValueError:
                    await status.edit_text("❌ Vídeo não coube em 256KB nem no menor perfil.")
                    return

                with open(out, "rb") as f:
                    data = f.read()

            filename = "sticker.webm"
            emoji = "😂"

        elif reply.document:
            mime = (reply.document.mime_type or "").lower()
            if "tgsticker" in mime:
                await status.edit_text("❌ Stickers .tgs não são suportados.")
                return
            tg = await bot.get_file(reply.document.file_id)
            if mime.startswith("image/"):
                pack_type = "static"
                raw = bytes(await tg.download_as_bytearray())
                data = await asyncio.to_thread(resize_static, raw)
                filename = "sticker.webp"
                emoji = "📄"
            elif mime.startswith("video/"):
                pack_type = "video"
                with tempfile.TemporaryDirectory(prefix="bot-kang-", dir=_KANG_TMP) as td:
                    inp = os.path.join(td, "in")
                    out = os.path.join(td, "out.webm")
                    await tg.download_to_drive(inp)
                    try:
                        await asyncio.to_thread(video_to_webm, inp, out)
                    except ValueError:
                        await status.edit_text("❌ Vídeo não coube em 256KB nem no menor perfil.")
                        return
                    with open(out, "rb") as f:
                        data = f.read()
                filename = "sticker.webm"
                emoji = "😂"
            else:
                await status.edit_text("❌ Tipo de mídia não suportado.")
                return

        else:
            await status.edit_text("❌ Tipo de mídia não suportado.")
            return


        cmd_emo = extract_emojis(" ".join(context.args or []))
        if cmd_emo:
            emoji = cmd_emo[0]

        if pack_type == "video" and len(data) > 256 * 1024:
            await status.edit_text("❌ Sticker animado excede 256KB.")
            return

        src = getattr(reply.sticker, "set_name", None) if reply.sticker else None
        fid = getattr(reply.sticker, "file_unique_id", None) if reply.sticker else None
        try:
            valid = await _sync_user_packs(bot, user, me, pack_type, src)
        except NetworkError as e:
            if not isinstance(e, BadRequest):
                logger.warning("Falha de rede ao consultar packs: %s", e)
                await status.edit_text("❌ Não consegui consultar seus packs no Telegram agora. Tente /kang novamente em alguns instantes.")
                return
            raise
        except Exception:
            logger.exception("Falha ao consultar packs cadastrados")
            await status.edit_text("❌ Não consegui consultar seus packs agora. Tente /kang novamente em alguns instantes.")
            return
        usable = [(n, c) for n, c in valid if c < 120]

        def mk(emo):
            return _mk_input(data, filename, pack_type, emo)

        if not usable:
            if valid:

                name = await _create_new(bot, user, me, pack_type, emoji, mk)
                if not name:
                    await status.edit_text(
                        "❌ Não consegui salvar no pack agora, tente de novo em 1 min.")
                    return
                await status.edit_text(
                    "✨ <b>Figurinha roubada com sucesso!</b>",
                    parse_mode="HTML",
                    reply_markup=_done_kb(name))
                return

            _remember_pending(status.chat_id, status.message_id, {
                "user_id": user.id,
                "packs": [],
                "src": src,
                "fid": fid,
                "me_un": me.username if me else "",
                "data": data,
                "filename": filename,
                "emoji": emoji,
                "pack_type": pack_type,
            })
            tipo0 = "animado" if pack_type == "video" else "estático"
            recovery = (
                "Para recuperar seu pack antigo, responda a uma figurinha dele com /kang vincular.\n"
                if user.id == owner_id() else
                "Para recuperar um pack antigo, peça ao dono do bot para vinculá-lo ao seu ID.\n")
            await status.edit_text(
                f"📦 Não achei nenhum pack seu de sticker {tipo0}.\n\n"
                + recovery + "Ou toque abaixo para criar um novo:",
                parse_mode="HTML",
                reply_markup=_menu_kang([], "", so_criar=True))
            return

        _remember_pending(status.chat_id, status.message_id, {
            "user_id": user.id,
            "packs": usable[:10],
            "src": src,
            "fid": fid,
            "me_un": me.username if me else "",
            "data": data,
            "filename": filename,
            "emoji": emoji,
            "pack_type": pack_type,
        })
        await status.edit_text(
            _texto_menu_kang(pack_type),
            parse_mode="HTML",
            reply_markup=_menu_kang(usable, me.username if me else ""))
        return

    except Exception as e:
        if str(e) == "no_username" or "sem @username" in str(e):
            try:
                await status.edit_text(
                    "❌ Você precisa ter um @username no Telegram para usar /kang.\n"
                    "Crie em Configurações → Nome de usuário e tente de novo.")
            except Exception:
                pass
            return

        if "PEER_ID_INVALID" in str(e):
            try:
                username = (me.username if me and me.username
                            else (await bot.get_me()).username)
                await status.edit_text(
                    "❌ Você precisa dar <b>/start</b> no privado do bot primeiro. "
                    "É exigência do Telegram, não do bot.",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton(
                            "▶️ Abrir privado do bot",
                            url=f"https://t.me/{username}?start=stickers")]]),
                )
            except Exception:
                await status.edit_text("❌ Dê /start no privado do bot e tente de novo.")
            return
        logger.exception("Falha ao preparar figurinha")
        await status.edit_text("❌ Erro interno ao roubar figurinha.")


def list_packs(user_id: int):
    conn = sqlite3.connect(DB_PATH, timeout=15)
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
        if not stickers or getattr(stickers[0], "is_animated", False):
            await msg.reply_text("❌ Pack vazio ou formato não suportado.")
            return
        kind = "video" if getattr(stickers[0], "is_video", False) else "static"
        _register_owned_pack(uid, kind, name, len(stickers))
        await msg.reply_text(f"✅ Pack vinculado ao usuário {uid}. Use /kang novamente.")
    except PermissionError:
        await msg.reply_text("❌ Esse pack já está vinculado a outro usuário.")
    except Exception:
        logger.exception("Falha ao vincular pack antigo")
        await msg.reply_text("❌ Não consegui verificar e vincular esse pack.")


async def callback_kang(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Botões do /kang (kg_N / kg_x)."""
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("kg_"):
        return
    bot = context.bot
    try:
        key = (query.message.chat.id, query.message.message_id)
    except Exception:
        return
    act = query.data[3:]
    pend = pending_kang.get(key)
    if not pend or time.time() - pend.get("ts", 0) > 600:
        pending_kang.pop(key, None)
        try:
            await query.answer("Menu expirado — mande /kang de novo.")
        except Exception:
            pass
        return
    if not query.from_user or query.from_user.id != pend.get("user_id"):
        try:
            await query.answer("Só quem chamou pode escolher.", show_alert=True)
        except Exception:
            pass
        return
    if act == "x":
        pending_kang.pop(key, None)
        try:
            await query.message.delete()
        except Exception:
            try:
                await query.edit_message_text("Cancelado.")
            except Exception:
                pass
        try:
            await query.answer()
        except Exception:
            pass
        return
    try:
        if act == "new":
            idx = None
        else:
            idx = int(act)
    except (ValueError, TypeError):
        try:
            await query.answer("Opção inválida.")
        except Exception:
            pass
        return
    packs = pend.get("packs") or []
    if idx is not None and (idx < 0 or idx >= len(packs)):
        pending_kang.pop(key, None)
        try:
            await query.answer("Opção expirada — mande /kang de novo.", show_alert=True)
        except Exception:
            pass
        return
    if idx is not None and not _owns_pack(query.from_user.id, packs[idx][0]):
        pending_kang.pop(key, None)
        await query.answer("Esse pack não está vinculado a você. Mande /kang novamente.", show_alert=True)
        try:
            await query.edit_message_text("❌ Pack não autorizado. Use /kang novamente.")
        except Exception:
            pass
        return
    pending_kang.pop(key, None)
    try:
        await query.answer("Salvando...")
    except Exception:
        pass
    try:
        await query.edit_message_text("🦹‍♂️ Roubando figurinha...")
    except Exception:
        pass

    me = None
    try:
        try:
            me = await bot.get_me()
        except Exception:
            me = None
        if me is None:
            await query.edit_message_text("❌ Não consegui falar com o Telegram agora.")
            return
        user = query.from_user
        data = pend["data"]
        filename = pend["filename"]
        emoji = pend.get("emoji") or "😄"
        pack_type = pend["pack_type"]

        def mk(emo):
            return _mk_input(data, filename, pack_type, emo)

        title = f"{user.first_name}'s Stickers"
        if act == "new":
            name = await _create_new(bot, user, me, pack_type, emoji, mk)
        else:
            chosen = packs[idx][0]
            src0 = pend.get("src")
            fid0 = pend.get("fid")
            known_pack = bool(src0 and chosen == src0 and any(
                t == pack_type and n == chosen for t, n, _ in list_packs(user.id)))
            if known_pack and fid0 and await _sticker_no_set(bot, src0, fid0):

                tc0 = next((c for n, c in packs if n == chosen), 0)
                save_pack(user.id, pack_type, chosen, tc0)
                await query.edit_message_text(
                    "✅ Essa figurinha <b>já está</b> nesse pack — memorizei ele p/ os próximos /kang.",
                    parse_mode="HTML",
                    reply_markup=_done_kb(chosen))
                return

            try:
                s0 = await bot.get_sticker_set(chosen)
                vivos = len(getattr(s0, "stickers", None) or [])
            except Exception as e0:
                vivos = -1
                if _is_not_found_error(e0):
                    del_pack(user.id, pack_type, chosen)
            if vivos < 0 or vivos >= 120:
                pend["packs"] = [(n, c) for n, c in packs if n != chosen]


                if not pend["packs"]:
                    await query.edit_message_text(
                        "❌ Esse pack foi apagado ou ficou cheio. Mande /kang de novo.")
                    return
                _remember_pending(query.message.chat.id, query.message.message_id, pend)
                try:
                    await query.answer("Esse pack sumiu — escolhe outro.")
                except Exception:
                    pass
                try:
                    await query.edit_message_text(
                        _texto_menu_kang(pack_type),
                        parse_mode="HTML",
                        reply_markup=_menu_kang(pend["packs"], pend.get("me_un") or ""))
                except Exception:
                    pass
                return
            name = await _steal_loop(bot, user, me, pack_type, title, emoji, mk,
                                     extra_first=[chosen])
        if not name:
            await query.edit_message_text(
                "❌ Não consegui salvar no pack agora, tente de novo em 1 min.")
            return
        await query.edit_message_text(
            "✨ <b>Figurinha roubada com sucesso!</b>",
            parse_mode="HTML",
            reply_markup=_done_kb(name))
    except Exception as e:
        if str(e) == "no_username" or "sem @username" in str(e):
            try:
                await query.edit_message_text(
                    "❌ Você precisa ter um @username no Telegram para usar /kang.\n"
                    "Crie em Configurações → Nome de usuário e tente de novo.")
            except Exception:
                pass
            return
        if "PEER_ID_INVALID" in str(e):
            try:
                username = (me.username if me and me.username
                            else (await bot.get_me()).username)
                await query.edit_message_text(
                    "❌ Você precisa dar <b>/start</b> no privado do bot primeiro. "
                    "É exigência do Telegram, não do bot.",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton(
                            "▶️ Abrir privado do bot",
                            url=f"https://t.me/{username}?start=stickers")]]),
                )
            except Exception:
                try:
                    await query.edit_message_text(
                        "❌ Dê /start no privado do bot e tente de novo.")
                except Exception:
                    pass
            return
        logger.exception("Falha ao salvar figurinha no pacote")
        try:
            await query.edit_message_text("❌ Erro interno ao roubar figurinha.")
        except Exception:
            pass


init_db()
