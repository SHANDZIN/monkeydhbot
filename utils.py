import httpx
import os
import re
import sqlite3
import logging
import asyncio
from telegram import Update
from telegram.ext import ContextTypes
from telegram.helpers import escape_markdown

BASE_UTILS = os.path.dirname(os.path.abspath(__file__))
DB_CLIMA = os.path.join(BASE_UTILS, "clima.db")
logger = logging.getLogger(__name__)
_clima_inflight = set()


def _db_clima():
    conn = sqlite3.connect(DB_CLIMA, timeout=0.5)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS cfg (chat_id INTEGER PRIMARY KEY, cidade TEXT)")
    except BaseException:
        conn.close()
        raise
    return conn


def clima_set(chat_id, cidade):
    conn = _db_clima()
    try:
        conn.execute("INSERT INTO cfg (chat_id, cidade) VALUES (?,?) "
                     "ON CONFLICT(chat_id) DO UPDATE SET cidade=excluded.cidade",
                     (chat_id, cidade))
        conn.commit()
    finally:
        conn.close()


def clima_del(chat_id):
    conn = _db_clima()
    try:
        conn.execute("DELETE FROM cfg WHERE chat_id=?", (chat_id,))
        conn.commit()
    finally:
        conn.close()


def clima_chats():
    conn = _db_clima()
    try:
        return conn.execute("SELECT chat_id, cidade FROM cfg").fetchall()
    finally:
        conn.close()




WMO = {
    0: ("Céu limpo", "☀️"), 1: ("Quase limpo", "🌤️"),
    2: ("Parcialmente nublado", "⛅"), 3: ("Nublado", "☁️"),
    45: ("Nevoeiro", "🌫️"), 48: ("Nevoeiro com geada", "🌫️"),
    51: ("Garoa fraca", "🌦️"), 53: ("Garoa", "🌦️"), 55: ("Garoa forte", "🌧️"),
    56: ("Garoa congelante", "🌧️"), 57: ("Garoa congelante", "🌧️"),
    61: ("Chuva fraca", "🌧️"), 63: ("Chuva", "🌧️"), 65: ("Chuva forte", "🌧️"),
    66: ("Chuva congelante", "🌧️"), 67: ("Chuva congelante", "🌧️"),
    71: ("Neve fraca", "❄️"), 73: ("Neve", "❄️"), 75: ("Neve forte", "❄️"),
    77: ("Granizo fino", "❄️"), 80: ("Pancadas fracas", "🌦️"),
    81: ("Pancadas", "🌧️"), 82: ("Pancadas fortes", "⛈️"),
    85: ("Neve fraca", "❄️"), 86: ("Neve forte", "❄️"),
    95: ("Tempestade", "⛈️"), 96: ("Tempestade com granizo", "⛈️"),
    99: ("Tempestade com granizo", "⛈️"),
}


async def clima_texto(cidade):
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            palavras = cidade.split()
            cands = [" ".join(palavras[:i]) for i in range(len(palavras), 0, -1)]
            loc = None
            estrangeiro = None
            for q in cands[:4]:
                try:
                    g = await client.get(
                        "https://geocoding-api.open-meteo.com/v1/search",
                        params={"name": q, "count": 5, "language": "pt", "format": "json"})
                    g.raise_for_status()
                    res = (g.json() or {}).get("results") or []
                    br = [r for r in res if r.get("country_code") == "BR"]
                    if br:
                        loc = br[0]
                        break


                    if res and estrangeiro is None and q == cands[0]:
                        estrangeiro = res[0]
                        break
                except Exception:
                    continue
            if loc is None:
                loc = estrangeiro
            if loc is None:
                return None
            f = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={"latitude": loc["latitude"], "longitude": loc["longitude"],
                        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
                        "timezone": "auto"})
            f.raise_for_status()
            cur = (f.json() or {}).get("current") or {}
        desc, emoji = WMO.get(int(cur.get("weather_code", 3)), ("—", "🌤️"))
        nome = loc.get("name", cidade)
        adm = loc.get("admin1")
        onde = f"{nome} ({adm})" if adm and adm != nome else nome
        return (
            f"{emoji} *{escape_markdown(onde)} agora*\n\n"
            f"🌡️ {cur.get('temperature_2m', '?')}°C "
            f"(sensação {cur.get('apparent_temperature', '?')}°C)\n"
            f"☁️ {desc}\n"
            f"💧 {cur.get('relative_humidity_2m', '?')}% • "
            f"💨 {cur.get('wind_speed_10m', '?')} km/h"
        )
    except Exception:
        return None


async def cmd_clima(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    if len(' '.join(context.args or [])) > 120:
        await update.message.reply_text('Digite uma cidade com até 120 caracteres.')
        return
    uid = update.effective_user.id
    if uid in _clima_inflight:
        await update.message.reply_text('⛅ Sua consulta anterior ainda está em andamento.')
        return
    if len(_clima_inflight) >= 4:
        await update.message.reply_text('⏳ Estou consultando o clima. Tente novamente em instantes.')
        return
    _clima_inflight.add(uid)
    try:
        await _cmd_clima(update, context)
    finally:
        _clima_inflight.discard(uid)


async def _cmd_clima(update, context):
    if not context.args:
        await update.message.reply_text("💡 Use: `/clima São Paulo`")
        return
    changing = context.args[0].lower() == 'off' or (context.args[0].lower() == 'auto' and len(context.args) > 1)
    chat = update.effective_chat
    if changing and chat.type in ('group', 'supergroup') and not _dono(update.effective_user.id):
        try:
            member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
            allowed = member.status in ('administrator', 'creator')
        except Exception:
            logger.warning("Não foi possível verificar a administração do grupo", exc_info=True)
            allowed = False
        if not allowed:
            await update.message.reply_text("🔒 Só administradores do grupo podem mudar o clima automático.")
            return
    if context.args[0].lower() == 'auto':
        if len(context.args) < 2:
            try:
                atual = [c for cid, c in await asyncio.to_thread(clima_chats) if cid == update.effective_chat.id]
            except sqlite3.Error:
                logger.exception('Falha ao consultar configuração do clima')
                await update.message.reply_text('❌ Não consegui consultar a configuração agora. Tente novamente.')
                return
            await update.message.reply_text(
                "💡 Use: `/clima auto São Paulo` (posta 07:30, 13:30 e 19:30) ou `/clima off`."
                + (f"\nAtual: {atual[0]}" if atual else ""))
            return
        cidade = " ".join(context.args[1:])
        if (await clima_texto(cidade)) is None:
            await update.message.reply_text("❌ Não achei essa cidade.")
            return
        try:
            await asyncio.to_thread(clima_set, update.effective_chat.id, cidade)
        except sqlite3.Error:
            logger.exception('Falha ao salvar clima automático')
            await update.message.reply_text('❌ Não consegui salvar a configuração. Tente novamente em instantes.')
            return
        await update.message.reply_text(
            f"⛅ Clima automático ligado para *{escape_markdown(cidade)}* (07:30, 13:30, 19:30). `/clima off` desliga.",
            parse_mode='Markdown')
        return
    if context.args[0].lower() == 'off':
        try:
            await asyncio.to_thread(clima_del, update.effective_chat.id)
        except sqlite3.Error:
            logger.exception('Falha ao desligar clima automático')
            await update.message.reply_text('❌ Não consegui salvar a configuração. Tente novamente em instantes.')
            return
        await update.message.reply_text("⛅ Clima automático desligado.")
        return
    t = await clima_texto(" ".join(context.args))
    if t:
        await update.message.reply_text(t, parse_mode='Markdown')
    else:
        await update.message.reply_text("❌ Não achei. Tente só o nome da cidade (`/clima Valença`).")


def owner_id():
    """ID do dono: OWNER_ID (atual) ou ADMIN_ID (legado, mantido p/ .env antigo)."""
    try:
        return int(os.getenv("OWNER_ID") or os.getenv("ADMIN_ID") or 0)
    except (ValueError, TypeError):
        return 0


def _dono(uid):
    oid = owner_id()
    return bool(oid) and oid == uid


def _curto(cpu_model):
    nome = cpu_model or ""
    for p in ("AMD ", "Intel(R) Core(TM) ", "Intel(R) ", "Intel "):
        if nome.startswith(p):
            nome = nome[len(p):]
            break
    nome = re.sub(r"\s+\d+-Core Processor", "", nome)
    nome = re.sub(r"\s+Processor$", "", nome)
    nome = re.sub(r"\s+", " ", nome.split("@")[0]).strip()

    return nome or cpu_model


async def cmd_speed(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not _dono(update.effective_user.id):
        return
    status = await update.message.reply_text("📏 Medindo (6 fluxos)...")
    try:
        import time as _t
        import asyncio as _aio

        async def _baixa(client, url):
            n = 0
            async with client.stream("GET", url) as r:
                r.raise_for_status()
                async for ch in r.aiter_bytes(262144):
                    n += len(ch)
            return n

        async def measure(client, url):
            tasks = [asyncio.create_task(_baixa(client, url)) for _ in range(6)]
            try:
                return await _aio.wait_for(_aio.gather(*tasks), timeout=60)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await _aio.gather(*tasks, return_exceptions=True)

        async with httpx.AsyncClient(timeout=180, limits=httpx.Limits(max_connections=10)) as client:
            await client.get("https://www.google.com/generate_204")
            p0 = _t.time()
            await client.get("https://www.google.com/generate_204")
            ping = (_t.time() - p0) * 1000
            t1 = _t.time()
            try:
                res = await measure(client, 'https://cachefly.cachefly.net/100mb.test')
            except Exception:
                t1 = _t.time()
                res = await measure(client, 'https://speed.cloudflare.com/__down?bytes=50000000')
            mbps = sum(res) * 8 / max(_t.time() - t1, 0.01) / 1e6
        await status.edit_text(f"🚀 Servidor\n\n⬇️ {mbps:.0f} Mbps\n📶 {ping:.0f} ms", parse_mode='Markdown')
    except Exception:
        await status.edit_text("❌ Não consegui medir agora.")


async def cmd_specs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or not _dono(update.effective_user.id):
        return
    try:
        text = await asyncio.to_thread(_specs_text)
    except Exception:
        await update.message.reply_text("❌ Não consegui ler o hardware.")
    else:
        await update.message.reply_text(text)


def _specs_text():
    import shutil
    import platform
    cpu_model = platform.machine()
    nucleos = threads = 0
    arm_model = ""
    try:
        with open('/proc/cpuinfo') as f:
            for line in f:
                if line.startswith(('model name', 'Hardware', 'Processor')) and cpu_model == platform.machine():
                    cpu_model = line.split(':', 1)[1].strip()
                elif line.startswith('Model') and not arm_model:

                    arm_model = line.split(':', 1)[1].strip()
                elif line.startswith('cpu cores') and not nucleos:
                    nucleos = int(line.split(':')[1])
                elif line.startswith('siblings') and not threads:
                    threads = int(line.split(':')[1])
    except Exception:
        pass


    if cpu_model in ("aarch64", "arm64", "ARM"):
        try:
            import subprocess as _sp
            r = _sp.run(['lscpu'], capture_output=True, text=True, timeout=5)
            for ln in (r.stdout or "").splitlines():
                if ln.strip().startswith(("Model name:", "Model:")):
                    cpu_model = ln.split(":", 1)[1].strip()
                    break
            else:
                if arm_model:
                    cpu_model = arm_model
                else:
                    cpu_model = "Ampere Neoverse-N1 (ARM)"
        except Exception:
            cpu_model = arm_model or "Ampere Neoverse-N1 (ARM)"
    n_log = os.cpu_count() or 0
    if nucleos and threads and threads != nucleos:
        cpu_linha = f"{_curto(cpu_model)} ({nucleos}/{threads})"
    elif nucleos:
        cpu_linha = f"{_curto(cpu_model)} ({nucleos})"
    else:
        cpu_linha = f"{_curto(cpu_model)} ({n_log})"
    mem_t = mem_f = 0
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith('MemTotal:'):
                    mem_t = int(line.split()[1]) // 1024
                elif line.startswith('MemAvailable:'):
                    mem_f = int(line.split()[1]) // 1024
    except Exception:
        pass
    up = ''
    try:
        with open('/proc/uptime') as f:
            s = int(float(f.read().split()[0]))
            up = f"{s // 86400}d {s % 86400 // 3600}h"
    except Exception:
        pass
    du = shutil.disk_usage(os.path.expanduser("~"))
    free_gb = du.free / (1024**3)
    disco_txt = f"{free_gb:.1f} GB livres" if free_gb < 10 else f"{free_gb:.0f} GB livres"
    return (
        "🖥️ Máquina\n\n"
        f"💻 CPU:  {cpu_linha}\n"
        + (f"🧠 RAM:  {(mem_t - mem_f) / 1024:.1f}/{mem_t / 1024:.1f} GB em uso\n" if mem_t else "")
        + f"💾 DISCO: {disco_txt}\n"
        + (f"⏱️ TEMPO ATIVO: {up}" if up else ""))
