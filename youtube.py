import os
import re
import uuid
import time
import asyncio
import httpx
import tempfile
import yt_dlp
import subprocess
import concurrent.futures
from asyncio import Queue
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo
)
from telegram.ext import ContextTypes

# ================= CONFIG =================

MAX_WORKERS = 12
COOKIES_FILE = "cookies.txt"
thread_pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS)
download_queue = Queue()
active_downloads = set()

user_flood_map = {}
FLOOD_THRESHOLD = 7
MAX_BURST = 2

# ================= UTILS =================

def safe_file_name(name):
    return re.sub(r'[\\/*?:"<>|]', "", name).strip()

class DownloadProgressBar:
    def __init__(self, loop, message):
        self.loop = loop
        self.message = message
        self.last_update = 0

    def __call__(self, d):
        if d['status'] == 'downloading':
            now = time.time()
            if now - self.last_update < 2.5: return
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            downloaded = d.get('downloaded_bytes', 0)
            if total > 0:
                percent = downloaded / total * 100
                self.last_update = now
                bar = '█' * int(percent / 10) + '░' * (10 - int(percent / 10))
                text = f"🚀 **Processando Mídia**\n`[{bar}] {percent:.1f}%`"
                asyncio.run_coroutine_threadsafe(self.safe_edit(text), self.loop)

    async def safe_edit(self, text):
        try:
            if self.message.caption: await self.message.edit_caption(text, parse_mode='Markdown')
            else: await self.message.edit_text(text, parse_mode='Markdown')
        except: pass

# ================= WORKER =================

async def download_worker():
    while True:
        data = await download_queue.get()
        try:
            await process_download(*data)
        except Exception as e:
            print(f"Erro Worker YouTube: {e}")
        finally:
            active_downloads.discard(data[2])
            download_queue.task_done()

# ================= DOWNLOAD + UPLOAD (ESTILO GO + MP3 CONVERSION) =================

async def process_download(update, context, url, status_msg, mode, resolution, title_hint):
    chat_id = update.effective_chat.id

    with tempfile.TemporaryDirectory() as tmpdir:
        loop = asyncio.get_running_loop()
        progress = DownloadProgressBar(loop, status_msg)

        # Configuração Turbo com Aria2c e suporte a Cookies
        ydl_opts = {
            'outtmpl': os.path.join(tmpdir, 'media.%(ext)s'),
            'quiet': True,
            'cookiefile': COOKIES_FILE if os.path.exists(COOKIES_FILE) else None,
            'external_downloader': 'aria2c',
            'external_downloader_args': ['--min-split-size=1M', '--max-connection-per-server=16', '--split=16'],
            'progress_hooks': [progress],
            'merge_output_format': 'mp4',
        }

        if mode == 'audio':
            ydl_opts['format'] = 'bestaudio[ext=m4a]/bestaudio/best'
        else:
            res = f'[height<={resolution}]' if resolution else ''
            ydl_opts['format'] = f'bestvideo{res}[ext=mp4]+bestaudio[ext=m4a]/best{res}[ext=mp4]/best'

        info = None
        for attempt in range(1, 6):
            try:
                info = await loop.run_in_executor(thread_pool, lambda: yt_dlp.YoutubeDL(ydl_opts).extract_info(url, download=True))
                if info: break
            except Exception as e:
                if attempt == 5:
                    await status_msg.edit_text("❌ Falha após 5 tentativas.")
                    return
                await asyncio.sleep(2)

        title = info.get("title", title_hint)
        temp_file = next((os.path.join(tmpdir, f) for f in os.listdir(tmpdir) if os.path.isfile(os.path.join(tmpdir, f))), None)
        if not temp_file: return

        final_path = temp_file
        thumb_path = None

        # --- LÓGICA DE ÁUDIO (MP3 + CAPA) ---
        if mode == 'audio':
            thumb_url = info.get("thumbnail")
            if thumb_url:
                try:
                    t_path = os.path.join(tmpdir, "cover.jpg")
                    async with httpx.AsyncClient() as client:
                        r = await client.get(thumb_url, timeout=10)
                        with open(t_path, "wb") as f: f.write(r.content)
                    thumb_path = t_path
                except: pass

            final_mp3 = os.path.join(tmpdir, f"{safe_file_name(title)}.mp3")
            cmd = ['ffmpeg', '-y', '-i', temp_file]
            if thumb_path: cmd.extend(['-i', thumb_path, '-map', '0:a', '-map', '1:v', '-disposition:v', 'attached_pic'])
            cmd.extend(['-c:a', 'libmp3lame', '-q:a', '2', final_mp3])

            try:
                subprocess.run(cmd, check=True, capture_output=True)
                if os.path.exists(final_mp3): final_path = final_mp3
            except: pass

        # --- UPLOAD VIA BUFFER (ESTILO GO) ---
        try:
            with open(final_path, "rb") as f:
                if mode == 'audio':
                    await context.bot.send_audio(
                        chat_id=chat_id, audio=f, title=title,
                        performer=info.get("uploader"),
                        thumbnail=open(thumb_path, "rb") if thumb_path else None,
                        caption=f"✅ **{title}**\n💿 *High Fidelity MP3*",
                        parse_mode='Markdown'
                    )
                else:
                    # Usando send_media_group para arquivos grandes (Buffer/Stream)
                    media = InputMediaVideo(
                        media=f, filename=f"{safe_file_name(title)}.mp4",
                        caption=f"✅ **{title}**", supports_streaming=True,
                        parse_mode='Markdown'
                    )
                    await context.bot.send_media_group(chat_id=chat_id, media=[media], write_timeout=600)

            await status_msg.delete()
        except Exception as e:
            print(f"Erro Upload: {e}")
            await status_msg.edit_text("❌ Erro no envio.")

# ================= COMANDO /YT =================

async def cmd_yt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    now = time.time()

    u_data = user_flood_map.get(user_id, {'count': 0, 'last_seen': 0})
    if now - u_data['last_seen'] < FLOOD_THRESHOLD: u_data['count'] += 1
    else: u_data['count'] = 1
    u_data['last_seen'] = now
    user_flood_map[user_id] = u_data
    if u_data['count'] > MAX_BURST: return 

    if not context.args:
        await update.message.reply_text("💡 Use: `/yt nome da musica` ou `link`")
        return

    query = " ".join(context.args)
    status = await update.message.reply_text("🔍 Buscando...")

    try:
        ydl_opts = {'quiet': True, 'extract_flat': True, 'noplaylist': True}
        search_target = query if query.startswith("http") else f"ytsearch10:{query}"

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = await asyncio.get_running_loop().run_in_executor(
                thread_pool, lambda: ydl.extract_info(search_target, download=False)
            )

        results = info.get('entries', [info]) if query.startswith("http") else info.get('entries', [])

        if not results:
            await status.edit_text("❌ Nada encontrado.")
            return

        sid = str(uuid.uuid4())[:8]
        context.user_data[f'search_{sid}'] = {'results': results, 'owner': user_id}

        await status.delete()
        item = results[0]
        await update.message.reply_photo(
            photo=item.get('thumbnails', [{}])[-1].get('url', ""),
            caption=f"🎵 **{item['title']}**\n👤 {item.get('uploader', 'Desconhecido')}",
            reply_markup=get_slide_keyboard(0, len(results), sid), 
            parse_mode='Markdown'
        )
    except Exception as e:
        await status.edit_text(f"❌ Erro: {e}")

# ================= TECLADO SLIDE =================

def get_slide_keyboard(index, total, sid, state="main"):
    kb = []
    if state == "main":
        nav = []
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"nav:{index-1}:{sid}") if index > 0 else InlineKeyboardButton("⏹️", callback_data="noop"))
        nav.append(InlineKeyboardButton(f"{index+1}/{total}", callback_data="noop"))
        nav.append(InlineKeyboardButton("➡️", callback_data=f"nav:{index+1}:{sid}") if index < total-1 else InlineKeyboardButton("⏹️", callback_data="noop"))
        kb.append(nav)
        kb.append([InlineKeyboardButton("🎵 Áudio", callback_data=f"dl_a:{index}:{sid}"),
                   InlineKeyboardButton("🎬 Vídeo", callback_data=f"ask_v:{index}:{sid}")])
    elif state == "video_res":
        kb.append([InlineKeyboardButton("1080p", callback_data=f"dl_v:{index}:{sid}:1080"),
                   InlineKeyboardButton("720p", callback_data=f"dl_v:{index}:{sid}:720")])
        kb.append([InlineKeyboardButton("🔙 Voltar", callback_data=f"back:{index}:{sid}")])

    kb.append([InlineKeyboardButton("❌ Fechar", callback_data=f"cancel:0:{sid}")])
    return InlineKeyboardMarkup(kb)

# ================= CALLBACK HANDLER =================

async def youtube_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data.split(':')
    action = data[0]
    if action == "noop": return

    sid = data[2] if len(data) > 2 else None
    session = context.user_data.get(f'search_{sid}')

    if not session or query.from_user.id != session['owner']:
        await query.answer("❌ Acesso negado ou busca expirada.", show_alert=True)
        return

    if action == "cancel":
        await query.message.delete()
        return

    index = int(data[1])
    results = session['results']
    item = results[index]
    url = f"https://www.youtube.com/watch?v={item['id']}"

    try:
        if action in ['nav', 'back']:
            media = InputMediaPhoto(item.get('thumbnails', [{}])[-1].get('url', ""),
                                    caption=f"🎵 **{item['title']}**\n👤 {item.get('uploader')}",
                                    parse_mode='Markdown')
            await query.edit_message_media(media, reply_markup=get_slide_keyboard(index, len(results), sid, "main"))

        elif action == 'ask_v':
            await query.edit_message_reply_markup(get_slide_keyboard(index, len(results), sid, "video_res"))

        elif action in ['dl_a', 'dl_v']:
            if url in active_downloads:
                await query.answer("Este vídeo já está sendo processado.", show_alert=True)
                return
            active_downloads.add(url)
            await query.edit_message_caption("⚡ Processando mídia turbo...")

            mode = 'audio' if action == 'dl_a' else 'video'
            res = data[3] if len(data) > 3 else "1080"
            await download_queue.put((update, context, url, query.message, mode, res, item['title']))

    except Exception as e:
        print(f"Erro Callback: {e}")
    await query.answer()

