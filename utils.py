import asyncio
import httpx
import os
import re
import sqlite3
import time
from telegram import Update
from telegram.ext import ContextTypes
from telegram.helpers import escape_markdown

BASE_UTILS = os.path.dirname(os.path.abspath(__file__))
DB_CLIMA = os.path.join(BASE_UTILS, "clima.db")


def _db_clima():
    conn = sqlite3.connect(DB_CLIMA, timeout=15)
    conn.execute("CREATE TABLE IF NOT EXISTS cfg (chat_id INTEGER PRIMARY KEY, cidade TEXT)")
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


_MOEDAS_CACHE = {"ts": 0.0, "texto": None}
MOEDAS_TTL = 15 * 60  # cotações valem 15min (evita 429 da API)


async def _moedas_awesome():
    """Fonte primária: AwesomeAPI (moedas + crypto, com variação)."""
    url = "https://economia.awesomeapi.com.br/json/last/USD-BRL,EUR-BRL,BTC-BRL,ETH-BRL"
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            r = await client.get(url)
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 429:
                raise
            espera = 5
            try:
                espera = max(1, min(20, int(e.response.headers.get("retry-after", 5))))
            except (ValueError, TypeError):
                pass
            await asyncio.sleep(espera)
            r = await client.get(url)
            r.raise_for_status()
        d = r.json()
    u, e, b, t = d["USDBRL"], d["EURBRL"], d["BTCBRL"], d["ETHBRL"]

    def var(x):
        try:
            v = float(x.get("pctChange", 0))
        except (ValueError, TypeError):
            v = 0
        return f"{'🔺' if v >= 0 else '🔻'} {v:+.2f}%"

    return (
        "💵 **Cotações**\n\n"
        f"🇺🇸 Dólar: R$ {float(u['bid']):,.2f} {var(u)}\n"
        f"🇪🇺 Euro: R$ {float(e['bid']):,.2f} {var(e)}\n"
        f"₿ BTC: R$ {float(b['bid']):,.2f} {var(b)}\n"
        f"Ξ ETH: R$ {float(t['bid']):,.2f} {var(t)}"
    ).replace(",", "X").replace(".", ",").replace("X", ".")


async def _moedas_reserva():
    """Fonte reserva (sem chave): er-api p/ fiat + Binance p/ crypto em BRL."""
    async with httpx.AsyncClient(timeout=15) as client:
        f = await client.get("https://open.er-api.com/v6/latest/USD")
        f.raise_for_status()
        fx = (f.json() or {}).get("rates") or {}
        usd = float(fx.get("BRL") or 0)
        eur = float(fx.get("EUR") or 0)
        if not usd or not eur:
            raise ValueError("câmbio incompleto")
        b = await client.get(
            "https://api.binance.com/api/v3/ticker/24hr",
            params={"symbols": '["BTCBRL","ETHBRL"]'})
        b.raise_for_status()
        tick = {t.get("symbol"): t for t in b.json() if isinstance(t, dict)}
        btc = tick.get("BTCBRL") or {}
        eth = tick.get("ETHBRL") or {}
        if not btc.get("lastPrice") or not eth.get("lastPrice"):
            raise ValueError("crypto incompleto")

        def var(x):
            try:
                v = float(x.get("priceChangePercent", 0))
            except (ValueError, TypeError):
                v = 0
            return f"{'🔺' if v >= 0 else '🔻'} {v:+.2f}%"

        return (
            "💵 **Cotações** (reserva)\n\n"
            f"🇺🇸 Dólar: R$ {usd:,.2f}\n"
            f"🇪🇺 Euro: R$ {usd / eur:,.2f}\n"
            f"₿ BTC: R$ {float(btc['lastPrice']):,.2f} {var(btc)}\n"
            f"Ξ ETH: R$ {float(eth['lastPrice']):,.2f} {var(eth)}"
        ).replace(",", "X").replace(".", ",").replace("X", ".")


async def moedas_texto():
    agora = time.time()
    fresca = _MOEDAS_CACHE["texto"]
    if fresca and agora - _MOEDAS_CACHE["ts"] < MOEDAS_TTL:
        return fresca
    texto = None
    try:
        texto = await _moedas_awesome()
    except Exception as e:
        print(f"dolar: primária falhou ({type(e).__name__}: {str(e)[:150]})")
    if texto is None:
        try:
            texto = await _moedas_reserva()
        except Exception as e:
            print(f"dolar: reserva falhou ({type(e).__name__}: {str(e)[:150]})")
    if texto is not None:
        _MOEDAS_CACHE.update(ts=agora, texto=texto)
        return texto
    if fresca:
        return fresca + "\n\n⚠️ API instável agora — última cotação salva."
    print("dolar: sem cache e sem API")
    return None


async def cmd_dolar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = await moedas_texto()
    if t:
        await update.message.reply_text(t, parse_mode='Markdown')
    else:
        await update.message.reply_text("❌ Não consegui buscar a cotação agora.")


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
            for q in cands:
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
                    # guarda o 1º estrangeiro da busca COMPLETA: aceitar o de um
                    # pedaço encurtado ("New" de "New York") devolve cidade errada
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
    if not context.args:
        await update.message.reply_text("💡 Use: `/clima São Paulo`")
        return
    if context.args[0].lower() == 'auto':
        if len(context.args) < 2:
            atual = [c for cid, c in clima_chats() if cid == update.effective_chat.id]
            await update.message.reply_text(
                "💡 Use: `/clima auto São Paulo` (posta 07:30, 13:30 e 19:30) ou `/clima off`."
                + (f"\nAtual: {atual[0]}" if atual else ""))
            return
        cidade = " ".join(context.args[1:])
        if (await clima_texto(cidade)) is None:
            await update.message.reply_text("❌ Não achei essa cidade.")
            return
        clima_set(update.effective_chat.id, cidade)
        await update.message.reply_text(
            f"⛅ Clima automático ligado para *{escape_markdown(cidade)}* (07:30, 13:30, 19:30). `/clima off` desliga.",
            parse_mode='Markdown')
        return
    if context.args[0].lower() == 'off':
        clima_del(update.effective_chat.id)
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
    # ARM Ampere: "Neoverse-N1" etc. já é curto — mantém.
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

        async with httpx.AsyncClient(timeout=180, limits=httpx.Limits(max_connections=10)) as client:
            await client.get("https://www.google.com/generate_204")
            p0 = _t.time()
            await client.get("https://www.google.com/generate_204")
            ping = (_t.time() - p0) * 1000
            t1 = _t.time()
            try:
                res = await _aio.gather(*[
                    _baixa(client, "https://cachefly.cachefly.net/100mb.test") for _ in range(6)])
            except Exception:
                res = await _aio.gather(*[
                    _baixa(client, "https://speed.cloudflare.com/__down?bytes=50000000") for _ in range(6)])
            mbps = sum(res) * 8 / max(_t.time() - t1, 0.01) / 1e6
        await status.edit_text(f"🚀 Servidor\n\n⬇️ {mbps:.0f} Mbps\n📶 {ping:.0f} ms", parse_mode='Markdown')
    except Exception:
        await status.edit_text("❌ Não consegui medir agora.")


async def cmd_specs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not _dono(update.effective_user.id):
        return
    try:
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
                        # ARM (ex. Raspberry / alguns hypervisors)
                        arm_model = line.split(':', 1)[1].strip()
                    elif line.startswith('cpu cores') and not nucleos:
                        nucleos = int(line.split(':')[1])
                    elif line.startswith('siblings') and not threads:
                        threads = int(line.split(':')[1])
        except Exception:
            pass
        # ARM Ampere: cpuinfo raramente tem 'model name' — cai em aarch64 puro.
        # Tenta lscpu como fallback (mostra Neoverse-N1).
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
        await update.message.reply_text(
            "🖥️ Máquina\n\n"
            f"💻 CPU:  {cpu_linha}\n"
            + (f"🧠 RAM:  {(mem_t - mem_f) / 1024:.1f}/{mem_t / 1024:.1f} GB em uso\n" if mem_t else "")
            + f"💾 DISCO: {disco_txt}\n"
            + (f"⏱️ TEMPO ATIVO: {up}" if up else ""))
    except Exception:
        await update.message.reply_text("❌ Não consegui ler o hardware.")
