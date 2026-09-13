import io
import os
import re
import time
import asyncio
import sqlite3
import tempfile
import subprocess
from PIL import Image

from telegram import (
    Update,
    InputSticker,
    InlineKeyboardButton,
    InlineKeyboardMarkup
)
from telegram.ext import ContextTypes

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kang.db")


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
    conn.commit()
    conn.close()


def get_active_pack(user_id: int, pack_type: str):
    conn = sqlite3.connect(DB_PATH, timeout=15)
    cur = conn.cursor()
    cur.execute("""
        SELECT pack_name, sticker_count
        FROM packs
        WHERE user_id=? AND pack_type=?
        ORDER BY sticker_count DESC
        LIMIT 1
    """, (user_id, pack_type))
    row = cur.fetchone()
    conn.close()
    return row


def save_pack(user_id: int, pack_type: str, pack_name: str, count: int):
    conn = sqlite3.connect(DB_PATH, timeout=15)
    cur = conn.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO packs
        (user_id, pack_type, pack_name, sticker_count)
        VALUES (?, ?, ?, ?)
    """, (user_id, pack_type, pack_name, count))
    conn.commit()
    conn.close()


def resize_static(raw: bytes) -> bytes:
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    w, h = img.size
    scale = min(512 / w, 512 / h)
    img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)

    out = io.BytesIO()
    img.save(out, "WEBP", lossless=True, quality=95)
    return out.getvalue()


def video_to_webm(inp: str, out: str):
    """Converte p/ sticker .webm ≤256KB (escada de perfis até caber)."""
    profiles = [(30, "500k"), (24, "350k"), (20, "280k"),
                (15, "180k"), (10, "120k")]
    # Ampere 4c: libvpx-vp9 escala bem com threads + row-mt.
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


_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u200d\ufe00-\ufe0f"
    "\U0001F1E6-\U0001F1FF\U0001F1E6-\U0001F1E6]"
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


def get_default_pack(user_id: int, pack_type: str):
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        row = conn.execute(
            "SELECT pack_name FROM packs WHERE user_id=? AND pack_type=? AND is_default=1",
            (user_id, pack_type)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def set_default_pack(user_id: int, pack_type: str, pack_name: str):
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        conn.execute(
            "UPDATE packs SET is_default=0 WHERE user_id=? AND pack_type=?",
            (user_id, pack_type))
        conn.execute(
            "UPDATE packs SET is_default=1 WHERE user_id=? AND pack_type=? AND pack_name=?",
            (user_id, pack_type, pack_name))
        conn.commit()
    finally:
        conn.close()


def clear_default_pack(user_id: int, pack_type: str):
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        conn.execute(
            "UPDATE packs SET is_default=0 WHERE user_id=? AND pack_type=?",
            (user_id, pack_type))
        conn.commit()
    finally:
        conn.close()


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
    """Nomes p/ sondar: base por username, cadeia legada por id, resto por username.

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
    if len(pending_kang) > 200:
        for k in [k for k, v in pending_kang.items() if now - v.get("ts", now) > 600]:
            pending_kang.pop(k, None)
    while len(pending_kang) > 200:
        pending_kang.pop(next(iter(pending_kang)), None)


async def _sync_user_packs(bot, user, me, pack_type: str, src=None):
    """Valida o db (apaga linhas mortas) e redescobre packs se não sobrar nada."""
    rows = [n for t, n, _c in list_packs(user.id) if t == pack_type]

    async def _check(name):
        try:
            s = await bot.get_sticker_set(name)
        except Exception as e:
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
        valid = [c for c in checked if isinstance(c, tuple)]

    if valid:
        return valid

    # nada válido (db vazio ou só linhas mortas): redescobre em paralelo
    uname = _clean_username(getattr(user, "username", None))
    prefix = "v" if pack_type == "video" else "a"
    probes = []
    if uname:
        probes.append(_fit_pack_name(prefix, uname, me.username))
        probes += [_fit_pack_name(prefix, uname, me.username, i) for i in range(10)]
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
        except Exception:
            return None
        sts = getattr(s, "stickers", None) or []
        if len(sts) >= 120 or not _set_matches_type(s, pack_type):
            return None
        save_pack(user.id, pack_type, name, len(sts))
        return (name, len(sts))

    found = await asyncio.gather(*[_probe(p) for p in uniq], return_exceptions=True)
    out = [f for f in found if isinstance(f, tuple)]
    if src and src not in seen:
        # origem da figurinha: valida mas não salva (dono só se prova no add)
        try:
            s = await bot.get_sticker_set(src)
        except Exception:
            s = None
        if s is not None:
            sts = getattr(s, "stickers", None) or []
            if len(sts) < 120 and _set_matches_type(s, pack_type):
                out.append((src, len(sts)))
    return out


async def _sticker_no_set(bot, set_name, file_unique_id):
    """Confere se a figurinha já está no pack (evita vincular pack alheio
    como seu e evita duplicar a sua própria)."""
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


async def _steal_loop(bot, user, me, pack_type: str, title, emoji, mk, extra_first=None):
    """Tenta adicionar ao pack existente ou criar. Retorna o nome ou None."""
    async def _create_with_fallback(name):
        try:
            await bot.create_new_sticker_set(
                user_id=user.id, name=name, title=title, stickers=[mk(emoji)])
        except Exception as e:
            if _is_emoji_error(e) and emoji != "😄":
                await bot.create_new_sticker_set(
                    user_id=user.id, name=name, title=title, stickers=[mk("😄")])
            else:
                raise

    async def _add_with_fallback(name):
        try:
            await bot.add_sticker_to_set(
                user_id=user.id, name=name, sticker=mk(emoji))
        except Exception as e:
            if _is_emoji_error(e) and emoji != "😄":
                await bot.add_sticker_to_set(
                    user_id=user.id, name=name, sticker=mk("😄"))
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
                continue  # nunca cria pack novo com id
            if first_free is None:
                first_free = pack_name
            continue
        if len(s.stickers) >= 120:
            continue
        if not _set_matches_type(s, pack_type):
            continue
        try:
            await _add_with_fallback(pack_name)
        except Exception as e:
            if (_is_not_found_error(e) or _is_occupied_error(e)
                    or _is_full_error(e)):
                del_pack(user.id, pack_type, pack_name)  # dono diferente/sumiu/encheu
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
            save_pack(user.id, pack_type, first_free, 1)
            return first_free
        except Exception as e2:
            if not (_is_occupied_error(e2) or _is_not_found_error(e2)
                    or _is_full_error(e2)):
                raise
    try:
        uname = _clean_username(getattr(user, "username", None)) or "pack"
        fb = _fit_pack_name("v" if pack_type == "video" else "a",
                            f"{uname}{int(time.time()) % 100000}", me.username)
        await _create_with_fallback(fb)
        save_pack(user.id, pack_type, fb, 1)
        return fb
    except Exception:
        return None


async def _create_new(bot, user, me, pack_type: str, title, emoji, mk):
    """Cria um pack novo por username (nunca id). Retorna o nome ou None."""
    uname = _clean_username(getattr(user, "username", None))
    if not uname:
        raise ValueError("no_username")
    prefix = "v" if pack_type == "video" else "a"

    async def _create(name):
        try:
            await bot.create_new_sticker_set(
                user_id=user.id, name=name, title=title, stickers=[mk(emoji)])
        except Exception as e:
            if _is_emoji_error(e) and emoji != "😄":
                await bot.create_new_sticker_set(
                    user_id=user.id, name=name, title=title, stickers=[mk("😄")])
            else:
                raise

    chain = [_fit_pack_name(prefix, uname, me.username)]
    chain += [_fit_pack_name(prefix, uname, me.username, i) for i in range(20)]
    seen = set()
    for name in chain:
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
            await _create(name)
        except Exception as e:
            if (_is_occupied_error(e) or _is_not_found_error(e)
                    or _is_full_error(e)):
                continue
            raise
        save_pack(user.id, pack_type, name, 1)
        return name
    return None


def _done_kb(name, uid, pack_type, show_switch):
    rows = [[InlineKeyboardButton(
        "📦 Abrir pack", url=f"https://t.me/addstickers/{name}")]]
    if show_switch:
        rows.append([InlineKeyboardButton(
            "🔀 Trocar pack",
            callback_data=f"kgc_{uid}_{'v' if pack_type == 'video' else 's'}")])
    return InlineKeyboardMarkup(rows)

async def cmd_kang(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    bot = context.bot

    if not msg or not msg.reply_to_message:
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

            with tempfile.TemporaryDirectory(dir=_KANG_TMP) as td:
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
                with tempfile.TemporaryDirectory(dir=_KANG_TMP) as td:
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

        # Emoji do /kang tem prioridade sobre o da mídia
        cmd_emo = extract_emojis(" ".join(context.args or []))
        if cmd_emo:
            emoji = cmd_emo[0]

        if pack_type == "video" and len(data) > 256 * 1024:
            await status.edit_text("❌ Sticker animado excede 256KB.")
            return

        src = getattr(reply.sticker, "set_name", None) if reply.sticker else None
        try:
            valid = await _sync_user_packs(bot, user, me, pack_type, src)
        except Exception:
            valid = []
        usable = [(n, c) for n, c in valid if c < 120]
        dflt = get_default_pack(user.id, pack_type)
        dname = dflt if dflt and any(n == dflt for n, _ in usable) else None
        if not dname and dflt:
            clear_default_pack(user.id, pack_type)

        def mk(emo):
            return _mk_input(data, filename, pack_type, emo)

        title = f"{user.first_name}'s Stickers"
        if dname or len(usable) == 1:
            target = dname or usable[0][0]
            if src and target == src:
                fid = getattr(reply.sticker, "file_unique_id", None) if reply.sticker else None
                if fid and await _sticker_no_set(bot, src, fid):
                    # figurinha já é desse pack: só vincula, sem duplicar
                    tcount = next((c for n, c in usable if n == target), 0)
                    save_pack(user.id, pack_type, target, tcount)
                    await status.edit_text(
                        "✅ <b>Pack reencontrado!</b>\n"
                        "Essa figurinha já está nele — os próximos /kang vão para cá.",
                        parse_mode="HTML",
                        reply_markup=_done_kb(target, user.id, pack_type, False))
                    return
                # senão cai no _steal_loop: tenta adicionar (se o pack for seu,
                # vincula); se for alheio, o add falha e ele usa os seus packs
            name = await _steal_loop(bot, user, me, pack_type, title, emoji, mk,
                                     extra_first=[target])
            if not name:
                await status.edit_text(
                    "❌ Não consegui salvar no pack agora, tente de novo em 1 min.")
                return
            show_sw = get_default_pack(user.id, pack_type) is not None
            await status.edit_text(
                "✨ <b>Figurinha roubada com sucesso!</b>",
                parse_mode="HTML",
                reply_markup=_done_kb(name, user.id, pack_type, show_sw))
            return
        if not usable:
            name = await _create_new(bot, user, me, pack_type, title, emoji, mk)
            if not name:
                await status.edit_text(
                    "❌ Não consegui salvar no pack agora, tente de novo em 1 min.")
                return
            await status.edit_text(
                "✨ <b>Figurinha roubada com sucesso!</b>",
                parse_mode="HTML",
                reply_markup=_done_kb(name, user.id, pack_type, False))
            return
        # vários packs sem padrão: menu de escolha
        rows = []
        for i, (nm, qtd) in enumerate(usable[:10]):
            label = nm
            suf = "_by_" + (me.username or "")
            if suf.lower() != "_by_" and label.lower().endswith(suf.lower()):
                label = label[: -len(suf)]
            rows.append([InlineKeyboardButton(
                    f"📦 {label} ({qtd}/120)", callback_data=f"kg_{i}"),
                InlineKeyboardButton("⭐", callback_data=f"kgd_{i}")])
        rows.append([InlineKeyboardButton("✨ Novo pack", callback_data="kg_new")])
        rows.append([InlineKeyboardButton("⚙️ Gerenciar no @Stickers",
                                          url="https://t.me/stickers")])
        rows.append([InlineKeyboardButton("❌ Cancelar", callback_data="kg_x")])
        tipo = "animado" if pack_type == "video" else "estático"
        await status.edit_text(
            f"📦 Salvar sticker <b>{tipo}</b> onde?\n⭐ = sempre usar este",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(rows))
        _remember_pending(status.chat_id, status.message_id, {
            "user_id": user.id,
            "packs": [nm for nm, _q in usable[:10]],
            "data": data,
            "filename": filename,
            "emoji": emoji,
            "pack_type": pack_type,
        })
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
        # o Telegram exige /start no PV p/ criar pack (PEER_ID_INVALID)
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
        import traceback
        traceback.print_exc()
        await status.edit_text("❌ Erro interno ao roubar figurinha.")


def list_packs(user_id: int):
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        return conn.execute(
            "SELECT pack_type, pack_name, sticker_count FROM packs "
            "WHERE user_id=? ORDER BY pack_type, sticker_count DESC",
            (user_id,)).fetchall()
    finally:
        conn.close()


async def callback_kang(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Botões do /kang (kg_N / kgd_N / kg_new / kg_x / kgc_uid_t)."""
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("kg_"):
        return
    bot = context.bot
    try:
        key = (query.message.chat.id, query.message.message_id)
    except Exception:
        return
    act = query.data[3:]
    if act.startswith("c_"):
        # 🔀 desfaz o padrão (dono vai no botão, sem estado pendente)
        parts = act.split("_")
        try:
            owner = int(parts[1])
        except (ValueError, IndexError):
            return
        if not query.from_user or query.from_user.id != owner:
            try:
                await query.answer("Só quem chamou pode mexer.", show_alert=True)
            except Exception:
                pass
            return
        clear_default_pack(owner, "video" if len(parts) > 2 and parts[2] == "v" else "static")
        try:
            await query.answer("✅ Padrão removido. O próximo /kang mostra o menu.",
                               show_alert=True)
        except Exception:
            pass
        return
    pend = pending_kang.get(key)
    if not pend:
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
    set_as_default = False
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
        elif act.startswith("d_"):
            idx = int(act[2:])
            set_as_default = True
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
            name = await _create_new(bot, user, me, pack_type, title, emoji, mk)
        else:
            name = await _steal_loop(bot, user, me, pack_type, title, emoji, mk,
                                     extra_first=[packs[idx]])
        if not name:
            await query.edit_message_text(
                "❌ Não consegui salvar no pack agora, tente de novo em 1 min.")
            return
        if set_as_default:
            set_default_pack(user.id, pack_type, name)
        show_sw = get_default_pack(user.id, pack_type) is not None
        await query.edit_message_text(
            "✨ <b>Figurinha roubada com sucesso!</b>",
            parse_mode="HTML",
            reply_markup=_done_kb(name, user.id, pack_type, show_sw))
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
        import traceback
        traceback.print_exc()
        try:
            await query.edit_message_text("❌ Erro interno ao roubar figurinha.")
        except Exception:
            pass


pending_pack = {}


def _texto_packs(uid, sta, vid):
    def _bloco(titulo, packs, pt):
        if not packs:
            return ""
        dflt = get_default_pack(uid, pt)
        linhas = [f"<b>{titulo}</b>"]
        for nm, qtd in packs:
            marca = " ⭐" if nm == dflt else ""
            linhas.append(f"📦 <code>{nm}</code> ({qtd}/120){marca}")
        return "\n".join(linhas)
    partes = ["📦 <b>Seus packs</b>\nToque num pack p/ definir como padrão do /kang.",
              _bloco("Estáticos", sta, "static"),
              _bloco("Animados", vid, "video")]
    return "\n\n".join(p for p in partes if p)


def _teclado_packs(uid, sta, vid):
    rows = []
    for tag, packs, pt in (("s", sta[:10], "static"), ("v", vid[:10], "video")):
        dflt = get_default_pack(uid, pt)
        for i, (nm, qtd) in enumerate(packs):
            estrela = "⭐" if nm == dflt else "📦"
            rows.append([
                InlineKeyboardButton(f"{estrela} {i + 1} ({qtd}/120)",
                                     callback_data=f"pk_{tag}{i}"),
                InlineKeyboardButton("🗑", callback_data=f"pkd_{tag}{i}"),
            ])
    rows.append([InlineKeyboardButton("❌ Fechar", callback_data="pk_x")])
    return InlineKeyboardMarkup(rows)


async def cmd_pack(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/pack: gerencia seus packs (ver, definir padrão, esquecer).

    Independente do /kang — aqui nada é roubado, só organiza.
    Útil p/ desfazer vínculo errado (ex. pack alheio marcado como seu).
    """
    msg = update.message
    if not msg or not msg.from_user:
        return
    bot = context.bot
    user = msg.from_user
    try:
        me = await bot.get_me()
    except Exception:
        me = None
    if me is None:
        await msg.reply_text("❌ Não consegui falar com o Telegram agora.")
        return
    status = await msg.reply_text("📦 Lendo seus packs...")
    try:
        sta = [(n, c) for n, c in await _sync_user_packs(bot, user, me, "static") if c < 120]
        vid = [(n, c) for n, c in await _sync_user_packs(bot, user, me, "video") if c < 120]
    except Exception:
        sta, vid = [], []
    if not sta and not vid:
        await status.edit_text(
            "📦 Você ainda não tem packs utilizáveis comigo.\n"
            "Roube uma figurinha com /kang que eu crio o primeiro.")
        return
    pending_pack[(status.chat_id, status.message_id)] = {
        "user_id": user.id,
        "s": sta[:10],
        "v": vid[:10],
        "ts": time.time(),
    }
    if len(pending_pack) > 200:
        pending_pack.pop(next(iter(pending_pack)), None)
    await status.edit_text(_texto_packs(user.id, sta, vid),
                           parse_mode="HTML",
                           reply_markup=_teclado_packs(user.id, sta, vid))


async def callback_pack(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Botões do /pack (pk_sN / pk_vN / pkd_sN / pkd_vN / pk_x)."""
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("pk_"):
        return
    try:
        key = (query.message.chat.id, query.message.message_id)
    except Exception:
        return
    act = query.data[3:]
    if act == "x":
        pending_pack.pop(key, None)
        try:
            await query.message.delete()
        except Exception:
            pass
        try:
            await query.answer()
        except Exception:
            pass
        return
    pend = pending_pack.get(key)
    if not pend or time.time() - pend.get("ts", 0) > 900:
        pending_pack.pop(key, None)
        try:
            await query.answer("Menu expirado — mande /pack de novo.")
        except Exception:
            pass
        return
    if not query.from_user or query.from_user.id != pend.get("user_id"):
        try:
            await query.answer("Só quem chamou pode mexer.", show_alert=True)
        except Exception:
            pass
        return
    uid = pend["user_id"]
    try:
        rest = act[1:] if act.startswith("d") else act
        tag, idx = rest[0], int(rest[1:])
        if tag not in ("s", "v") or idx < 0:
            raise ValueError("opção")
        is_forget = act.startswith("d")
        pt = "static" if tag == "s" else "video"
        lista = pend["s"] if tag == "s" else pend["v"]
        nome = lista[idx][0]
        if is_forget:
            del_pack(uid, pt, nome)
            if tag == "s":
                pend["s"] = [p for p in pend["s"] if p[0] != nome]
            else:
                pend["v"] = [p for p in pend["v"] if p[0] != nome]
            await query.answer("🗑 Esqueci esse pack. O próximo /kang redescobre os seus.")
        elif get_default_pack(uid, pt) == nome:
            clear_default_pack(uid, pt)
            await query.answer("Padrão removido.")
        else:
            set_default_pack(uid, pt, nome)
            await query.answer("⭐ Padrão do /kang definido!")
    except (ValueError, IndexError, KeyError):
        try:
            await query.answer("Opção expirada — mande /pack de novo.", show_alert=True)
        except Exception:
            pass
        return
    sta, vid = pend["s"], pend["v"]
    if not sta and not vid:
        pending_pack.pop(key, None)
        try:
            await query.edit_message_text("📦 Sem packs na lista. Manda /pack p/ reler.")
        except Exception:
            pass
        return
    try:
        await query.edit_message_text(_texto_packs(uid, sta, vid),
                                      parse_mode="HTML",
                                      reply_markup=_teclado_packs(uid, sta, vid))
    except Exception:
        pass
    try:
        await query.answer()
    except Exception:
        pass


init_db()
