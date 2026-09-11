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

def init_db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS packs (
            user_id INTEGER,
            pack_type TEXT,
            pack_name TEXT,
            sticker_count INTEGER,
            PRIMARY KEY (user_id, pack_type, pack_name)
        )
    """)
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
    """Converte p/ sticker .webm ≤256KB (escada de perfis, port do Go).

    O Go tenta 500k@30fps → 120k@10fps até caber; antes era 1 tentativa
    crf32 e desistia. Levanta ValueError se nem o menor perfil couber.
    """
    profiles = [(30, "500k"), (24, "350k"), (20, "280k"),
                (15, "180k"), (10, "120k")]
    last = 0
    for fps, bitrate in profiles:
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", inp,
                "-t", "3",
                "-an",
                "-vf", f"fps={fps},scale='if(gt(iw,ih),512,-2)':'if(gt(iw,ih),-2,512)'",
                "-c:v", "libvpx-vp9",
                "-b:v", bitrate,
                "-deadline", "good",
                "-cpu-used", "2",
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

def build_pack_name(user, bot, pack_type: str, index: int):
    uname = user.username or f"user{user.id}"

    if pack_type == "static":
        return f"{uname}_{index}_by_{bot.username}"

    if pack_type == "video":
        return f"{uname}_video_{index}_by_{bot.username}"

    raise ValueError("Tipo inválido")


async def _resolve_pack(bot, user, me, pack_type: str):
    """Retorna (pack_name, is_new).

    Port do Go syncUserPacks: nomes determinísticos por usuário
    (a_<uid>_by_<bot>, a_0_..., vídeo com prefixo v_) + GetStickerSet
    para redescobrir packs reais. O kang.db vira só cache — se o
    Termux for formatado e o .db sumir, nada se perde: o pack é
    reencontrado pelo nome em vez de duplicar.
    """
    prefix = "v" if pack_type == "video" else "a"
    cands = [f"{prefix}_{user.id}_by_{me.username}"]
    cands += [f"{prefix}_{i}_{user.id}_by_{me.username}" for i in range(20)]
    row = get_active_pack(user.id, pack_type)
    if row and row[1] < 120:
        cands.insert(0, row[0])
    seen = set()
    for name in cands:
        if name in seen:
            continue
        seen.add(name)
        try:
            s = await bot.get_sticker_set(name)
            if len(s.stickers) < 120:
                save_pack(user.id, pack_type, name, len(s.stickers))
                return name, False
        except Exception as e:
            low = str(e).lower()
            if "nvalid" in low or "not found" in low or "not exist" in low:
                return name, True  # nome livre
            # erro de rede/outro: tenta o próximo candidato
            continue
    uname = user.username or f"user{user.id}"
    return f"{uname}_{int(time.time())}_by_{me.username}", True

async def cmd_kang(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    bot = context.bot

    if not msg or not msg.reply_to_message:
        await msg.reply_text("❌ Responda uma figurinha, foto, gif ou vídeo com /kang")
        return

    reply = msg.reply_to_message
    user = msg.from_user
    status = await msg.reply_text("🦹‍♂️ Roubando figurinha...")
    me = None

    try:
        me = await bot.get_me()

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

            with tempfile.TemporaryDirectory() as td:
                inp = os.path.join(td, "in")
                out = os.path.join(td, "out.webm")
                await tg.download_to_drive(inp)
                try:
                    await asyncio.to_thread(video_to_webm, inp, out)
                except ValueError:
                    await status.edit_text("❌ Vídeo não coube em 256KB nem no menor perfil.")
                    return

                data = open(out, "rb").read()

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
                with tempfile.TemporaryDirectory() as td:
                    inp = os.path.join(td, "in")
                    out = os.path.join(td, "out.webm")
                    await tg.download_to_drive(inp)
                    try:
                        await asyncio.to_thread(video_to_webm, inp, out)
                    except ValueError:
                        await status.edit_text("❌ Vídeo não coube em 256KB nem no menor perfil.")
                        return
                    data = open(out, "rb").read()
                filename = "sticker.webm"
                emoji = "😂"
            else:
                await status.edit_text("❌ Tipo de mídia não suportado.")
                return

        else:
            await status.edit_text("❌ Tipo de mídia não suportado.")
            return

        # Emoji do comando tem prioridade: /kang 😎 (port do Go extractEmojis)
        cmd_emo = extract_emojis(" ".join(context.args or []))
        if cmd_emo:
            emoji = cmd_emo[0]

        if pack_type == "video" and len(data) > 256 * 1024:
            await status.edit_text("❌ Sticker animado excede 256KB.")
            return

        def _mk_sticker(emo):
            bio = io.BytesIO(data)
            bio.name = filename
            return InputSticker(
                sticker=bio,
                emoji_list=[emo],
                format="video" if pack_type == "video" else "static"
            )

        input_sticker = _mk_sticker(emoji)

        async def _create_with_fallback(name, title):
            try:
                await bot.create_new_sticker_set(
                    user_id=user.id,
                    name=name,
                    title=title,
                    stickers=[input_sticker]
                )
            except Exception as e:
                # Telegram rejeitou o emoji → tenta com o padrão (port do Go)
                if _is_emoji_error(e) and emoji != "😄":
                    await bot.create_new_sticker_set(
                        user_id=user.id,
                        name=name,
                        title=title,
                        stickers=[_mk_sticker("😄")]
                    )
                else:
                    raise

        async def _add_with_fallback(name):
            try:
                await bot.add_sticker_to_set(
                    user_id=user.id,
                    name=name,
                    sticker=input_sticker
                )
            except Exception as e:
                if _is_emoji_error(e) and emoji != "😄":
                    await bot.add_sticker_to_set(
                        user_id=user.id,
                        name=name,
                        sticker=_mk_sticker("😄")
                    )
                else:
                    raise

        pack_name, is_new = await _resolve_pack(bot, user, me, pack_type)

        if is_new:
            await _create_with_fallback(
                pack_name,
                f"{user.first_name}'s Stickers",
            )

            save_pack(user.id, pack_type, pack_name, 1)

            keyboard = InlineKeyboardMarkup(
                [[InlineKeyboardButton(
                    "📦 Abrir pack",
                    url=f"https://t.me/addstickers/{pack_name}"
                )]]
            )

            await status.edit_text(
                "✨ <b>Figurinha roubada com sucesso!</b>",
                parse_mode="HTML",
                reply_markup=keyboard
            )
            return

        await _add_with_fallback(pack_name)

        try:
            s = await bot.get_sticker_set(pack_name)
            save_pack(user.id, pack_type, pack_name, len(s.stickers))
        except Exception:
            row = get_active_pack(user.id, pack_type)
            save_pack(user.id, pack_type, pack_name, (row[1] if row else 0) + 1)

        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton(
                "📦 Abrir pack",
                url=f"https://t.me/addstickers/{pack_name}"
            )]]
        )

        await status.edit_text(
            "✨ <b>Figurinha roubada com sucesso!</b>",
            parse_mode="HTML",
            reply_markup=keyboard
        )

    except Exception as e:
        # Telegram só deixa criar/adicionar sticker set p/ quem já deu
        # /start no PV (PEER_ID_INVALID) — igual ao Go (private-start-required).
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


init_db()
