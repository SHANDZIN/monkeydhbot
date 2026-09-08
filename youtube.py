import os
import re
import uuid
import time
import shutil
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
)
from telegram.ext import ContextTypes
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
YOUTUBE_API_KEY = (os.getenv("YOUTUBE_API_KEY") or "").strip().strip("'\"")

# ================= CONFIG =================

MAX_WORKERS = 4
# Caminho absoluto: vale mesmo se você rodar o bot de outra pasta
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")
thread_pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS)
download_queue = Queue()
active_downloads = set()
# token -> tupla enfileirada (p/ cancelar antes de começar)
cancel_tokens = {}

user_flood_map = {}
FLOOD_THRESHOLD = 7
MAX_BURST = 2

USE_LOCAL_API = os.getenv("USE_LOCAL_API", "false").lower() == "true"
# Limite do Bot API: nuvem = 50MB, local = 2000MB
MAX_UPLOAD_MB = 1900 if USE_LOCAL_API else 48

def has_aria2c() -> bool:
    return shutil.which("aria2c") is not None

def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None

def cookies_status() -> str:
    """Diz se o cookies.txt existe e é legível (formato Netscape)."""
    if not os.path.exists(COOKIES_FILE):
        return "ausente — bot vai sem login (YouTube limita qualidade)"
    try:
        import http.cookiejar as cookiejar
        jar = cookiejar.MozillaCookieJar(COOKIES_FILE)
        jar.load(ignore_discard=True, ignore_expires=True)
        all_c = list(jar)
        yt = sum(1 for c in all_c if 'youtube' in (c.domain or ''))
        if not all_c:
            return "vazio (0 cookies) — exporte de novo logado no youtube.com"
        if yt == 0:
            return f"{len(all_c)} cookies mas NENHUM do youtube — exporte com youtube.com aberto e logado"
        return f"OK ({len(all_c)} cookies, {yt} do youtube)"
    except Exception as e:
        return f"inválido ({str(e)[:100]}) — precisa ser Netscape (extensão 'Get cookies.txt LOCALLY'), não JSON"

def base_ydl_opts(extra=None) -> dict:
    """Opções base anti-bloqueio YouTube 2024-2026. Otimizado p/ Termux/S23."""
    opts = {
        'quiet': True,
        'no_warnings': True,
        'nocheckcertificate': True,
        'geo_bypass': True,
        'noplaylist': True,
        'retries': 3,
        'socket_timeout': 20,
        # Sem barra no console do Termux (a barra vai no Telegram via progress_hooks)
        'noprogress': True,
        # Paralelismo: acelera DASH/HLS (música longa, vídeo fragmentado)
        'concurrent_fragment_downloads': 4,
        'buffersize': 16 * 1024,
        'http_chunk_size': 5 * 1024 * 1024,
        'user_agent': 'Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36',
        # Node vem instalado mas o yt-dlp o deixa DESABILITADO por padrão (só deno
        # é automático). Sem habilitar, sig/n Solving falha mesmo com node presente.
        'js_runtimes': {'node': {}},
        # Mais clients = mais formatos visíveis sem login (mweb/embedded às vezes liberam o que o web nega)
        'extractor_args': {'youtube': {'player_client': ['android', 'web', 'mweb', 'web_embedded']}},
    }
    if os.path.exists(COOKIES_FILE):
        opts['cookiefile'] = COOKIES_FILE
    if extra:
        opts.update(extra)
    return opts

# ================= UTILS =================

def safe_file_name(name):
    return re.sub(r'[\\/*?:"<>|]', "", name).strip()

def probe_dims(path):
    """Dimensões REAIS do arquivo final via ffprobe (0,0 se indisponível)."""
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
        if now - self.last_update < 1.5 and status == 'downloading':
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
                # Total desconhecido (aria2c/DASH): mostra ao menos o acumulado p/ não parecer travado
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
            pass  # "message not modified" / flood — ignora

async def edit_status(msg, text, parse_mode='Markdown'):
    """Edita foto (caption) ou texto — os status do /yt são foto."""
    try:
        try:
            await msg.edit_caption(text, parse_mode=parse_mode)
        except Exception:
            await msg.edit_text(text, parse_mode=parse_mode)
    except Exception:
        pass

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
            for t, tup in list(cancel_tokens.items()):
                try:
                    if tup[2] == data[2]:
                        cancel_tokens.pop(t, None)
                except Exception:
                    pass
            download_queue.task_done()

# ================= DOWNLOAD + UPLOAD (ESTILO GO + MP3 CONVERSION) =================

async def process_download(update, context, url, status_msg, mode, resolution, title_hint):
    chat_id = update.effective_chat.id

    with tempfile.TemporaryDirectory() as tmpdir:
        loop = asyncio.get_running_loop()
        progress = DownloadProgressBar(loop, status_msg)
        print(f"🍪 cookies.txt: {cookies_status()}")

        # Configuração Turbo (aria2c só se instalado) + suporte a Cookies
        ydl_opts = base_ydl_opts({
            'outtmpl': os.path.join(tmpdir, 'media.%(ext)s'),
            'progress_hooks': [progress],
            'merge_output_format': 'mp4',
        })

        # aria2c é opcional — acelera, mas quebra se não estiver instalado
        if has_aria2c():
            ydl_opts['external_downloader'] = 'aria2c'
            ydl_opts['external_downloader_args'] = ['--min-split-size=1M', '--max-connection-per-server=8', '--split=8']
        elif not os.path.exists(COOKIES_FILE):
            print("⚠️ Sem cookies.txt e sem aria2c: usando download nativo.")

        if mode == 'audio':
            format_chain = ['bestaudio[ext=m4a]/bestaudio/best']
            want_h = 0
            no_ffmpeg_video = False
        else:
            try:
                res_int = int(resolution) if resolution else 720
            except (ValueError, TypeError):
                res_int = 720
            want_h = res_int
            no_ffmpeg_video = not has_ffmpeg()
            if has_ffmpeg():
                # 1080p no YouTube SÓ existe em DASH (vídeo+áudio separados) — sem
                # esse seletor bv*+ba o yt-dlp cai p/ o progressivo 360p (itag 18).
                format_chain = [
                    f'bv*[height<={res_int}][ext=mp4]+ba[ext=m4a]/'
                    f'bv*[height<={res_int}]+ba/'
                    f'b[height<={res_int}]/b',
                    'bv*+ba/b',  # ignora altura: melhor que o YouTube liberar
                    'b',         # último recurso: melhor arquivo único
                ]
            else:
                # Sem ffmpeg não dá p/ juntar DASH: só arquivo único (capa em 720p)
                format_chain = [
                    f'best[height<={res_int}][ext=mp4]/best[height<={res_int}]/best',
                    'best',
                ]

        info = None
        last_err = ""
        downloaded = False
        for fmt in format_chain:
            ydl_opts['format'] = fmt
            for attempt in (1, 2):
                try:
                    snapshot = dict(ydl_opts)
                    info = await loop.run_in_executor(
                        thread_pool,
                        lambda o=snapshot: yt_dlp.YoutubeDL(o).extract_info(url, download=True),
                    )
                    if info:
                        downloaded = True
                        break
                except Exception as e:
                    last_err = str(e)[:500]
                    if 'requested format is not available' in last_err.lower():
                        print(f"Formato indisponível ({fmt}), tentando fallback...")
                        break  # pula direto p/ o próximo formato da lista
                    print(f"Tentativa falhou ({fmt}): {last_err}")
                    await asyncio.sleep(2)
            if downloaded:
                break

        if not downloaded:
            msg = "❌ Falha no download após 3 tentativas."
            low = last_err.lower()
            if "sign in" in low or "bot" in low or "login" in low or "cookies" in low:
                msg += "\n\n🍪 YouTube pediu login. Crie/atualize o arquivo `cookies.txt` (exporte do navegador logado) e tente de novo."
            elif "signature" in low or "challenge" in low or "reload" in low or "javascript" in low or "ejs" in low:
                msg += ("\nFalta o motor JavaScript do yt-dlp (comum no Termux)."
                        "\nRode no Termux: `pkg install nodejs -y` + `pip install -U \"yt-dlp[default]\"` e reinicie o bot.")
            elif "private" in low or "unavailable" in low or "not available" in low:
                msg += "\nVídeo privado/indisponível ou sem formato liberado sem login. Teste com `cookies.txt`."
            else:
                msg += f"\n`{last_err[:200]}`"
            try:
                await edit_status(status_msg, msg)
            except Exception:
                pass
            return

        title = (info.get("title", title_hint) if info else title_hint) or "media"
        try:
            _fmt = info.get('format_id', '?') if info else '?'
            _res = info.get('resolution', '?') if info else '?'
            _vc = info.get('vcodec', '?') if info else '?'
            print(f"📦 formato escolhido: {_fmt} ({_res}, {_vc}) p/ pedido {want_h or 'audio'}p | url={url}")
            _files = [(f, os.path.getsize(os.path.join(tmpdir, f)) / (1024*1024))
                      for f in os.listdir(tmpdir)
                      if os.path.isfile(os.path.join(tmpdir, f))]
            print(f"📁 tmpdir: {[(f, f'{s:.2f}MB') for f, s in _files]}")
        except Exception as e:
            print(f"⚠️ log pós-download falhou: {e}")
        temp_file = next((os.path.join(tmpdir, f) for f in os.listdir(tmpdir) if os.path.isfile(os.path.join(tmpdir, f))), None)
        if not temp_file:
            await edit_status(status_msg, "❌ Download vazio (nada foi baixado).")
            return

        final_path = temp_file
        thumb_path = None

        # Verdade do arquivo final (yt-dlp pode rotular uma coisa e entregar outra)
        real_w, real_h = (0, 0)
        if mode == 'video':
            real_w, real_h = probe_dims(temp_file)
            print(f"🎞 dimensões reais do baixado: {real_w}x{real_h}")

        # --- LÓGICA DE ÁUDIO (MP3 + CAPA) ---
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
                cmd = ['ffmpeg', '-y', '-threads', '8', '-i', temp_file]
                if thumb_path: cmd.extend(['-i', thumb_path, '-map', '0:a', '-map', '1:v', '-disposition:v', 'attached_pic'])
                cmd.extend(['-c:a', 'libmp3lame', '-q:a', '4', final_mp3])

                try:
                    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
                    if os.path.exists(final_mp3): final_path = final_mp3
                except Exception as e:
                    print(f"ffmpeg falhou, enviando original: {e}")
            else:
                print("⚠️ ffmpeg não encontrado: enviando áudio sem converter para MP3.")

        # Checa tamanho antes de enviar (limite da nuvem é 50MB)
        size_mb = os.path.getsize(final_path) / (1024 * 1024)
        if size_mb > MAX_UPLOAD_MB:
            await edit_status(status_msg,
                f"❌ Arquivo muito grande ({size_mb:.1f}MB > {MAX_UPLOAD_MB}MB).\n"
                f"Tente 720p ou áudio. Para arquivos grandes, ative USE_LOCAL_API=true com Bot API local."
            )
            return

        # --- UPLOAD ---
        try:
            if mode == 'audio':
                thumb_file = open(thumb_path, "rb") if thumb_path and os.path.exists(thumb_path) else None
                try:
                    with open(final_path, "rb") as f:
                        await context.bot.send_audio(
                            chat_id=chat_id, audio=f, title=title[:100],
                            performer=(info.get("uploader") if info else None),
                            thumbnail=thumb_file,
                            caption=f"✅ **{title[:200]}**",
                            parse_mode='Markdown',
                            write_timeout=300, read_timeout=300,
                        )
                finally:
                    if thumb_file: thumb_file.close()
            else:
                # Avisa honestamente se o YouTube entregou menos do que o pedido.
                # Usa a dimensão REAL (ffprobe); cai p/ o rótulo do yt-dlp se falhar.
                got_h = real_h
                if not got_h:
                    try:
                        got_h = int((info.get("height") if info else 0) or 0)
                    except (ValueError, TypeError):
                        got_h = 0
                qual_warn = ""
                if want_h and got_h and got_h < want_h - 100:
                    qual_warn = (
                        f"\n⚠️ Veio em ~{got_h}p (pedido {want_h}p). "
                        f"Sem login válido o YouTube limita — atualize o `cookies.txt`."
                    )
                if no_ffmpeg_video:
                    qual_warn += (
                        "\n⚠️ `ffmpeg` ausente no servidor: sem ele não dá p/ juntar "
                        "720p+ (máx. 360p). No Termux: `pkg install ffmpeg -y`."
                    )
                print(f"📤 enviando: {os.path.getsize(final_path)/(1024*1024):.2f}MB (real {real_w}x{real_h})")
                with open(final_path, "rb") as f:
                    await context.bot.send_video(
                        chat_id=chat_id, video=f,
                        filename=f"{safe_file_name(title)[:80] or 'video'}.mp4",
                        caption=f"✅ **{title[:200]}**{qual_warn}",
                        supports_streaming=True,
                        parse_mode='Markdown',
                        write_timeout=600, read_timeout=600,
                    )

            try:
                await status_msg.delete()
            except Exception:
                pass
        except Exception as e:
            print(f"Erro Upload: {e}")
            await edit_status(status_msg, f"❌ Erro no envio: {str(e)[:300]}")

# ================= BUSCA (yt-dlp + fallback Data API) =================

async def yt_search_ydl(target):
    """Busca via yt-dlp: tenta com cookies, senão sem login."""
    loop = asyncio.get_running_loop()

    def _search(opts):
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(target, download=False)

    try:
        return await loop.run_in_executor(
            thread_pool, _search, base_ydl_opts({'extract_flat': True})
        )
    except Exception as e_cookies:
        # Cookies vencidos costumam quebrar a busca ("Wrong type of the web page
        # content") — tenta de novo sem login antes de desistir.
        print(f"Busca com cookies falhou ({str(e_cookies)[:120]}), tentando sem cookies...")
        opts_nocookies = base_ydl_opts({'extract_flat': True})
        opts_nocookies.pop('cookiefile', None)
        return await loop.run_in_executor(thread_pool, _search, opts_nocookies)


async def yt_search_api(query, max_results=10):
    """Busca via YouTube Data API v3 (precisa de YOUTUBE_API_KEY no .env)."""
    params = {
        'part': 'snippet', 'type': 'video',
        'maxResults': max_results, 'q': query, 'key': YOUTUBE_API_KEY,
    }
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get('https://www.googleapis.com/youtube/v3/search', params=params)
        r.raise_for_status()
        data = r.json()
    if 'error' in data:
        raise RuntimeError(str(data['error'])[:200])
    out = []
    for it in data.get('items', []):
        vid = (it.get('id') or {}).get('videoId')
        sn = it.get('snippet') or {}
        if not vid:
            continue
        thumbs = sn.get('thumbnails') or {}
        turl = ((thumbs.get('high') or thumbs.get('medium') or thumbs.get('default')) or {}).get('url', '')
        out.append({
            'id': vid,
            'title': sn.get('title', 'Sem título'),
            'uploader': sn.get('channelTitle', 'Desconhecido'),
            'thumbnails': [{'url': turl}] if turl else [],
        })
    return out


async def cmd_fila(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Mostra downloads esperando na fila."""
    try:
        pend = list(download_queue._queue)
    except Exception:
        pend = []
    if not pend:
        await update.message.reply_text("✅ Fila vazia — nada esperando.")
        return
    linhas = [f"⏳ Fila: {len(pend)} esperando\n"]
    for i, item in enumerate(pend[:10], 1):
        try:
            tag = "🎵" if item[4] == 'audio' else "🎬"
            titulo = str(item[6] or 'mídia')[:60].replace('\n', ' ')
        except Exception:
            tag, titulo = "❓", "mídia"
        linhas.append(f"{i}. {tag} {titulo}")
    if len(pend) > 10:
        linhas.append(f"... +{len(pend) - 10} (cancele na mensagem de cada um)")
    await update.message.reply_text("\n".join(linhas))


# ================= COMANDO /YT =================

async def cmd_yt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    now = time.time()

    u_data = user_flood_map.get(user_id, {'count': 0, 'last_seen': 0})
    if now - u_data['last_seen'] < FLOOD_THRESHOLD: u_data['count'] += 1
    else: u_data['count'] = 1
    u_data['last_seen'] = now
    user_flood_map[user_id] = u_data
    if u_data['count'] > MAX_BURST:
        # Antes era return silencioso — parecia que o bot "morreu"
        try:
            await update.message.reply_text("⏳ Calma! Aguarde alguns segundos entre um /yt e outro.")
        except Exception:
            pass
        return

    if not context.args:
        await update.message.reply_text("💡 Use: `/yt nome da musica` ou `link`")
        return

    query = " ".join(context.args)
    status = await update.message.reply_text("🔍 Buscando...")

    try:
        if query.startswith("http"):
            info = await yt_search_ydl(query)
            results = info.get('entries', [info])
            used_query = query
        else:
            # Se "neffex primal" não retorna nada, tenta "neffex" (corta última palavra)
            variants = [query]
            _w = query.split()
            while len(_w) > 1:
                _w = _w[:-1]
                variants.append(" ".join(_w))
            results = []
            used_query = query
            last_search_err = None
            for q in variants:
                try:
                    try:
                        info = await yt_search_ydl(f"ytsearch10:{q}")
                        cand = info.get('entries', [])
                    except Exception as e_ydl:
                        # HTML da busca bloqueado: plano B via Data API (se houver chave)
                        if YOUTUBE_API_KEY:
                            print(f"Busca yt-dlp falhou, tentando Data API: {str(e_ydl)[:150]}")
                            await status.edit_text("🔍 Busca direta bloqueada, tentando via API do YouTube...")
                            cand = await yt_search_api(q)
                        else:
                            raise
                    cand = [r for r in cand if r and r.get('id')]
                    if cand:
                        results = cand
                        used_query = q
                        break
                    print(f"Busca '{q}' sem resultados, encurtando...")
                except Exception as e_q:
                    last_search_err = e_q
                    print(f"Busca '{q}' falhou: {str(e_q)[:120]}")
                    continue
            if not results and last_search_err is not None:
                raise last_search_err

        # (results já vem do yt-dlp ou da Data API acima)
        # Filtra entradas vazias (comuns quando o YouTube bloqueia)
        results = [r for r in results if r and r.get('id')]

        if not results:
            await status.edit_text(
                "❌ Nada encontrado. O YouTube pode estar bloqueando buscas sem login.\n"
                "👉 Se for link direto, tente `/yt <link>`.\n"
                "🍪 Se persistir, adicione um `cookies.txt` válido na pasta do bot."
            )
            return

        sid = str(uuid.uuid4())[:8]
        context.user_data[f'search_{sid}'] = {'results': results, 'owner': user_id}

        await status.delete()
        item = results[0]
        thumbs = item.get('thumbnails') or [{}]
        thumb_url = thumbs[-1].get('url', "") if thumbs else ""
        if not thumb_url and item.get('id'):
            thumb_url = f"https://i.ytimg.com/vi/{item.get('id')}/hqdefault.jpg"
        caption = f"🎵 **{(item.get('title') or 'Sem título')[:200]}**\n👤 {item.get('uploader', 'Desconhecido')}"
        if not query.startswith("http") and used_query != query:
            caption += f"\n🔎 Nada p/ \"{query[:60]}\", mostrando \"{used_query}\""
        await update.message.reply_photo(
            photo=thumb_url,
            caption=caption,
            reply_markup=get_slide_keyboard(0, len(results), sid), 
            parse_mode='Markdown'
        )
    except Exception as e:
        err = str(e)[:600]
        print(f"Erro busca: {err}")
        low = err.lower()

        async def _responder_erro(texto, com_markdown=False):
            try:
                if com_markdown:
                    await status.edit_text(texto, parse_mode='Markdown')
                else:
                    await status.edit_text(texto)
            except Exception as e_edit:
                print(f"edit do erro falhou ({e_edit}), mandando msg nova")
                try:
                    await update.message.reply_text(texto, parse_mode='Markdown' if com_markdown else None)
                except Exception:
                    pass

        if "sign in" in low or "bot" in low or "cookies" in low or "login" in low:
            await _responder_erro(
                "❌ YouTube bloqueou a busca (anti-bot).\n\n"
                "🍪 **Solução:** coloque um `cookies.txt` na pasta do bot:\n"
                "1. No PC, instale a extensão 'Get cookies.txt LOCALLY'\n"
                "2. Logue no youtube.com, exporte, salve como `cookies.txt` ao lado do `main.py`\n"
                "3. Reinicie o bot e tente de novo com link direto.",
                com_markdown=True,
            )
        elif "wrong type" in low:
            await _responder_erro(
                "❌ A busca voltou com página estranha (cookies vencidos costumam causar isso).\n\n"
                "🍪 Exporte um `cookies.txt` novo e reinicie o bot.\n"
                "🔑 Ou ponha `YOUTUBE_API_KEY` no `.env` (grátis, console.cloud.google.com → YouTube Data API v3) p/ busca reserva.\n"
                "👉 Enquanto isso, use link direto: `/yt <link do vídeo>`."
            )
        else:
            await _responder_erro(f"❌ Erro na busca: `{err[:300]}`", com_markdown=True)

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
        # 1080p quase sempre estoura o limite de 50MB da nuvem — só mostra com Bot API local
        if USE_LOCAL_API:
            kb.append([InlineKeyboardButton("1080p", callback_data=f"dl_v:{index}:{sid}:1080"),
                       InlineKeyboardButton("720p", callback_data=f"dl_v:{index}:{sid}:720")])
        else:
            kb.append([InlineKeyboardButton("🎬 Baixar em 720p", callback_data=f"dl_v:{index}:{sid}:720")])
        kb.append([InlineKeyboardButton("🔙 Voltar", callback_data=f"back:{index}:{sid}")])

    kb.append([InlineKeyboardButton("❌ Fechar", callback_data=f"cancel:0:{sid}")])
    return InlineKeyboardMarkup(kb)

# ================= CALLBACK HANDLER =================

async def youtube_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    data = query.data.split(':')
    action = data[0]
    if action == "noop":
        try:
            await query.answer()
        except Exception:
            pass
        return

    # ===== CANCELAR DOWNLOAD (não precisa de sessão de busca) =====
    if action == "ytx":
        token = data[1] if len(data) > 1 else ""
        tup = cancel_tokens.pop(token, None)
        if tup is None:
            await query.answer("Esse download já saiu da fila.")
            return
        try:
            download_queue._queue.remove(tup)
            active_downloads.discard(tup[2])
            await edit_status(tup[3], "❌ Download cancelado por você.")
            await query.answer("Download cancelado.")
        except ValueError:
            await query.answer("Já está baixando — não dá mais p/ cancelar.", show_alert=True)
        except Exception as e:
            print(f"Erro cancelar: {e}")
            await query.answer("Não consegui cancelar.")
        return

    sid = data[2] if len(data) > 2 else None
    session = context.user_data.get(f'search_{sid}') if sid else None

    if not session or query.from_user.id != session['owner']:
        await query.answer("❌ Acesso negado ou busca expirada. Faça um /yt novo.", show_alert=True)
        return

    if action == "cancel":
        try:
            await query.message.delete()
        except Exception:
            pass
        try:
            await query.answer()
        except Exception:
            pass
        return

    try:
        index = int(data[1])
    except (ValueError, IndexError):
        await query.answer("❌ Índice inválido.")
        return

    results = session['results']
    if not 0 <= index < len(results):
        await query.answer("❌ Item expirado.", show_alert=True)
        return
    item = results[index]
    vid = item.get('id') or ""
    # Quando busca é por link direto, o id pode vir com URL completa
    if vid.startswith("http"):
        url = vid
    else:
        url = f"https://www.youtube.com/watch?v={vid}"

    try:
        if action in ['nav', 'back']:
            thumbs = item.get('thumbnails') or [{}]
            t_url = thumbs[-1].get('url', "") if thumbs else ""
            if not t_url and vid:
                t_url = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            media = InputMediaPhoto(t_url or "https://i.ytimg.com/vi/placeholder/hqdefault.jpg",
                                    caption=f"🎵 **{(item.get('title') or 'Sem título')[:200]}**\n👤 {item.get('uploader', 'Desconhecido')}",
                                    parse_mode='Markdown')
            await query.edit_message_media(media, reply_markup=get_slide_keyboard(index, len(results), sid, "main"))

        elif action == 'ask_v':
            await query.edit_message_reply_markup(get_slide_keyboard(index, len(results), sid, "video_res"))

        elif action in ['dl_a', 'dl_v']:
            if url in active_downloads:
                await query.answer("Este vídeo já está sendo processado.", show_alert=True)
                return
            active_downloads.add(url)
            try:
                await query.edit_message_caption("⚡ Na fila... baixe em breve. Não clique de novo 🙏")
            except Exception:
                pass

            mode = 'audio' if action == 'dl_a' else 'video'
            res = data[3] if len(data) > 3 else "720"
            tup = (update, context, url, query.message, mode, res, item.get('title', 'media'))
            await download_queue.put(tup)
            ctok = uuid.uuid4().hex[:6]
            cancel_tokens[ctok] = tup
            if len(cancel_tokens) > 200:
                cancel_tokens.pop(next(iter(cancel_tokens)), None)
            try:
                await query.edit_message_reply_markup(InlineKeyboardMarkup(
                    [[InlineKeyboardButton("❌ Cancelar download", callback_data=f"ytx:{ctok}")]]
                ))
            except Exception:
                pass

    except Exception as e:
        print(f"Erro Callback: {e}")
    try:
        await query.answer()
    except Exception:
        pass

