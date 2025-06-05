import io
import os
import time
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

# ================= DATABASE =================

DB_PATH = "kang.db"

def init_db():
    conn = sqlite3.connect(DB_PATH)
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
    conn = sqlite3.connect(DB_PATH)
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
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO packs
        (user_id, pack_type, pack_name, sticker_count)
        VALUES (?, ?, ?, ?)
    """, (user_id, pack_type, pack_name, count))
    conn.commit()
    conn.close()

# ================= UTIL =================

def resize_static(raw: bytes) -> bytes:
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    w, h = img.size
    scale = min(512 / w, 512 / h)
    img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)

    out = io.BytesIO()
    img.save(out, "WEBP", lossless=True, quality=95)
    return out.getvalue()


def video_to_webm(inp: str, out: str):
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", inp,
            "-t", "3",
            "-an",
            "-vf", "scale='if(gt(iw,ih),512,-1)':'if(gt(iw,ih),-1,512)',fps=30",
            "-c:v", "libvpx-vp9",
            "-crf", "32",
            "-b:v", "0",
            "-deadline", "good",
            "-cpu-used", "2",
            "-pix_fmt", "yuv420p",
            out
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )

def build_pack_name(user, bot, pack_type: str, index: int):
    uname = user.username or f"user{user.id}"

    if pack_type == "static":
        return f"{uname}_{index}_by_{bot.username}"

    if pack_type == "video":
        return f"{uname}_video_{index}_by_{bot.username}"

    raise ValueError("Tipo inválido")

# ================= /kang =================

async def cmd_kang(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    bot = context.bot

    if not msg or not msg.reply_to_message:
        await msg.reply_text("❌ Responda uma figurinha, foto, gif ou vídeo com /kang")
        return

    reply = msg.reply_to_message
    user = msg.from_user
    status = await msg.reply_text("🦹‍♂️ Roubando figurinha...")

    try:
        me = await bot.get_me()

        data = None
        filename = None
        emoji = "😄"
        pack_type = None

        # ===== STICKER =====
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

            # STICKER ESTÁTICO
            else:
                pack_type = "static"
                data = resize_static(raw)
                filename = "sticker.webp"

        # ===== FOTO =====
        elif reply.photo:
            pack_type = "static"
            photo = reply.photo[-1]
            tg = await bot.get_file(photo.file_id)
            raw = bytes(await tg.download_as_bytearray())
            data = resize_static(raw)
            filename = "sticker.webp"
            emoji = "📸"

        # ===== GIF / VÍDEO =====
        elif reply.animation or reply.video:
            pack_type = "video"
            media = reply.animation or reply.video
            tg = await bot.get_file(media.file_id)

            with tempfile.TemporaryDirectory() as td:
                inp = os.path.join(td, "in")
                out = os.path.join(td, "out.webm")
                await tg.download_to_drive(inp)
                video_to_webm(inp, out)

                data = open(out, "rb").read()

                if len(data) > 256 * 1024:
                    await status.edit_text("❌ Sticker animado excede 256KB.")
                    return

            filename = "sticker.webm"
            emoji = "😂"

        else:
            await status.edit_text("❌ Tipo de mídia não suportado.")
            return

        bio = io.BytesIO(data)
        bio.name = filename

        input_sticker = InputSticker(
            sticker=bio,
            emoji_list=[emoji],
            format="video" if pack_type == "video" else "static"
        )

        # ===== PACK LOGIC =====

        row = get_active_pack(user.id, pack_type)

        if row and row[1] < 120:
            pack_name, count = row
        else:
            index = int(time.time())
            pack_name = build_pack_name(user, me, pack_type, index)

            await bot.create_new_sticker_set(
                user_id=user.id,
                name=pack_name,
                title=f"{user.first_name}'s Stickers",
                stickers=[input_sticker]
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

        # ===== ADD TO EXISTING PACK =====

        await bot.add_sticker_to_set(
            user_id=user.id,
            name=pack_name,
            sticker=input_sticker
        )

        save_pack(user.id, pack_type, pack_name, count + 1)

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

    except Exception:
        import traceback
        traceback.print_exc()
        await status.edit_text("❌ Erro interno ao roubar figurinha.")

# ================= INIT =================

init_db()
