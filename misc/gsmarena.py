"""Busca e consulta de especificações de celulares no GSMArena."""
import asyncio
import html
import json
import logging
import re
import time
import unicodedata
import uuid

import httpx
from bs4 import BeautifulSoup
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

BASE = "https://m.gsmarena.com/%s"
logger = logging.getLogger(__name__)
DEVICE_URL = "%s.php"
PER_PAGE = 9

HEADERS = {
    "accept-language": "en-US,en;q=0.9",
    "user-agent": "Dalvik/2.1.0 (Linux; U; Android 12; M2012K11AG Build/SQ1D.211205.017)",
    "referer": "https://m.gsmarena.com",
}


_searches = {}
_inflight = set()
_catalog = ([], 0.0)
_catalog_lock = asyncio.Lock()


class GSMArenaUnavailable(RuntimeError):
    pass


def _sweep():
    now = time.time()
    for sid in [s for s, v in _searches.items() if now - v['ts'] > 900]:
        _searches.pop(sid, None)
    while len(_searches) > 200:
        _searches.pop(next(iter(_searches)))


async def _get(path):
    async with httpx.AsyncClient(timeout=20, headers=HEADERS,
                                 follow_redirects=True) as client:
        r = await client.get(BASE % path)
        if r.status_code == 429:
            raise GSMArenaUnavailable('⏳ GSMArena limitou as buscas (429). Tente novamente em alguns minutos.')
        if r.status_code == 403:
            raise GSMArenaUnavailable('⏳ O GSMArena bloqueou temporariamente a consulta. Tente novamente mais tarde.')
        r.raise_for_status()
        if re.search(r'<title[^>]*>[^<]*(?:turnstile|just a moment|access denied|attention required)', r.text, re.I):
            raise GSMArenaUnavailable('⏳ O GSMArena está exigindo uma verificação. Tente novamente mais tarde.')
        return r.text


def _catalog_devices(raw):
    try:
        makers, phones = json.loads(raw)
    except (ValueError, TypeError) as error:
        raise GSMArenaUnavailable('⏳ O GSMArena não retornou o catálogo de aparelhos. Tente novamente mais tarde.') from error
    if not isinstance(makers, dict) or not isinstance(phones, list):
        raise GSMArenaUnavailable('⏳ O catálogo do GSMArena está indisponível. Tente novamente mais tarde.')
    out = []
    for row in phones:
        if not isinstance(row, list) or len(row) < 5:
            continue
        maker = makers.get(str(row[0]))
        if not isinstance(maker, str) or not isinstance(row[1], int) or row[1] <= 0 or not isinstance(row[2], str):
            continue
        name = f'{maker} {row[2]}'.strip()
        slug = re.sub(r'[\s/.-]+', '_', name.lower())
        aliases = row[3] if isinstance(row[3], str) else ''
        override = row[5] if len(row) > 5 and isinstance(row[5], str) else ''
        out.append(dict(id=f'{slug}-{row[1]}', name=name, image='', desc=aliases,
                        words=_words(name + ' ' + aliases + ' ' + override)))
    if not out:
        raise GSMArenaUnavailable('⏳ O GSMArena retornou um catálogo vazio. Tente novamente mais tarde.')
    return out


def _words(value):
    value = ''.join(c for c in unicodedata.normalize('NFKD', value.lower().replace('+', ' plus '))
                    if not unicodedata.combining(c))
    return set(re.findall(r'[a-z0-9]+', value))


async def search_device(query):
    """Pesquisa no catálogo público utilizado pelo autocompletar do próprio site."""
    global _catalog
    terms = _words(query)
    if not terms:
        return []
    async with _catalog_lock:
        if time.monotonic() >= _catalog[1]:
            home = await _get('')
            match = re.search(r'''AUTOCOMPLETE_LIST_URL\s*=\s*["'](/quicksearch-\d+\.jpg)["']''', home)
            if not match:
                raise GSMArenaUnavailable('⏳ Não consegui consultar o catálogo do GSMArena. Tente novamente mais tarde.')
            raw = await _get(match.group(1).lstrip('/'))
            devices = await asyncio.to_thread(_catalog_devices, raw)
            _catalog = (devices, time.monotonic() + 3600)
        return [{k: v for k, v in device.items() if k != 'words'}
                for device in _catalog[0] if terms <= device['words']]


async def fetch_device(device_id):
    """Retorna {'name','url','image','details': {categoria: [(attr, valor)]}}."""
    doc = BeautifulSoup(await _get(DEVICE_URL % device_id), "html.parser")
    h1 = doc.find("h1")
    if not h1 or not doc.select_one('#specs-list table'):
        raise GSMArenaUnavailable('⏳ O GSMArena não disponibilizou a ficha técnica. Tente novamente mais tarde.')
    img = doc.select_one(".specs-cp-pic-rating a img")
    details = {}
    for table in doc.select("#specs-list table"):
        th = table.find("th")
        cat = th.get_text(strip=True) if th else ""
        if not cat:
            continue
        specs = []
        for tr in table.find_all("tr"):
            ttl = tr.find("td", class_="ttl")
            nfo = tr.find("td", class_="nfo")
            if ttl and nfo:
                t, n = ttl.get_text(" ", strip=True), nfo.get_text(" ", strip=True)
                if t and n:
                    specs.append((t, n))
        if specs:
            details[cat] = specs
    return {
        "name": h1.get_text(strip=True) if h1 else device_id,
        "url": BASE % (DEVICE_URL % device_id),
        "image": img.get("src", "") if img else "",
        "details": details,
    }


def _spec(details, category, attrs=()):
    specs = details.get(category) or []
    if not attrs:
        return "\n".join(v for _, v in specs if v)
    return "\n".join(v for k, v in specs if k in attrs and v)


LABELS = (
    ("Status", ("Launch", ("Status",))),
    ("Rede", ("Network", ("Technology",))),
    ("Dimensões", ("Body", ("Dimensions",))),
    ("Peso", ("Body", ("Weight",))),
    ("P2", ("Sound", ("3.5mm jack",))),
    ("USB", ("Comms", ("USB",))),
    ("Sensores", ("Features", ("Sensors",))),
    ("Bateria", ("Battery", ("Type",))),
    ("Carregamento", ("Battery", ("Charging",))),
    ("Tela", ("Display", ("Type", "Size", "Resolution"))),
    ("Chipset", ("Platform", ("Chipset", "CPU", "GPU"))),
    ("Câmera traseira", ("Main Camera", ())),
    ("Câmera frontal", ("Selfie camera", ())),
    ("Memória", ("Memory", ("Internal",))),
)


def _escape_limited(value, limit):
    """Limita o HTML sem cortar uma entidade no meio."""
    escaped = html.escape(value)
    if len(escaped) <= limit:
        return escaped
    pieces = []
    used = 0
    for char in value:
        piece = html.escape(char)
        if used + len(piece) > limit - 3:
            break
        pieces.append(piece)
        used += len(piece)
    return "".join(pieces) + "..."


def format_specs(dev):
    parts = []
    if dev["image"]:
        parts.append(f'<a href="{html.escape(dev["image"], quote=True)}">\u2000</a>')
    parts.append(f'<a href="{html.escape(dev["url"], quote=True)}"><b>'
                 f'{_escape_limited(dev["name"], 300)}</b></a>\n')
    for label, (cat, attrs) in LABELS:
        v = _spec(dev["details"], cat, attrs).strip()
        if not v or v == "-":
            continue
        prefix, suffix = f"<b>{label}:</b> <i>", "</i>\n"
        remaining = 4000 - len("\n".join(parts)) - 1 - len(prefix) - len(suffix)
        if remaining < 3:
            break
        value = _escape_limited(v, remaining)
        parts.append(prefix + value + suffix)
        if len(html.escape(v)) > remaining:
            break
    return "\n".join(parts).strip()


def _keyboard(results, owner, sid, page):
    total = len(results)
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = min(max(1, page), pages)
    chunk = results[(page - 1) * PER_PAGE:page * PER_PAGE]
    rows, row = [], []

    for i, d in enumerate(chunk):
        idx = (page - 1) * PER_PAGE + i
        row.append(InlineKeyboardButton(d["name"][:30],
                                       callback_data=f"gsm_d|{idx}|{owner}|{sid}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if pages > 1:
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton("⬅️", callback_data=f"gsm_p|{page-1}|{owner}|{sid}"))
        nav.append(InlineKeyboardButton(f"{page}/{pages}", callback_data="gsm_nop"))
        if page < pages:
            nav.append(InlineKeyboardButton("➡️", callback_data=f"gsm_p|{page+1}|{owner}|{sid}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton("❌ Fechar", callback_data=f"gsm_x|0|{owner}|{sid}")])
    return InlineKeyboardMarkup(rows), page


async def cmd_gsm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return

    m = re.match(r"^!d\s+(.+)$", (update.message.text or "").strip(), re.S)
    query = m.group(1).strip() if m else ""
    if not query:
        await update.message.reply_text("💡 Use: `!d s23 ultra`")
        return
    if len(query) > 120:
        await update.message.reply_text("Digite um modelo com até 120 caracteres.")
        return
    uid = update.effective_user.id
    if uid in _inflight:
        await update.message.reply_text("🔍 Sua busca anterior ainda está em andamento.")
        return
    if len(_inflight) >= 4:
        await update.message.reply_text("⏳ Estou consultando outros aparelhos. Tente novamente em instantes.")
        return
    _inflight.add(uid)
    try:
        await _show_search(update, query)
    finally:
        _inflight.discard(uid)


async def _show_search(update, query):
    status = await update.message.reply_text("🔍 Buscando no GSMArena...")
    try:
        results = await search_device(query)
    except GSMArenaUnavailable as error:
        logger.warning('GSMArena indisponível: %s', error)
        await status.edit_text(str(error))
        return
    except Exception as e:
        logger.exception("Falha na busca de celular")

        err = "⏳ GSMArena limitou as buscas (429). Tente novamente em alguns minutos." \
            if "ratelimit" in str(e) else f"❌ Erro ao buscar: {str(e)[:150]}"
        await status.edit_text(err)
        return
    if not results:
        await status.edit_text(f"❌ Nada encontrado para \"{query}\".")
        return
    if len(results) == 1:
        try:
            dev = await fetch_device(results[0]["id"])
            await status.edit_text(format_specs(dev), parse_mode='HTML',
                                   disable_web_page_preview=False)
        except GSMArenaUnavailable as error:
            logger.warning('Ficha do GSMArena indisponível: %s', error)
            await status.edit_text(str(error))
        except Exception as e:
            logger.exception("Falha ao consultar especificações do celular")
            await status.edit_text(f"❌ Erro ao abrir specs: {str(e)[:150]}")
        return
    _sweep()
    sid = uuid.uuid4().hex[:12]
    _searches[sid] = {"results": results, "owner": update.effective_user.id,
                      "ts": time.time()}
    kb, _ = _keyboard(results, update.effective_user.id, sid, 1)

    await status.edit_text(f"📱 {len(results)} aparelhos para \"{query}\":",
                           reply_markup=kb)


async def gsm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split("|")
    action = parts[0]
    if action == "gsm_nop":
        await query.answer()
        return
    if len(parts) != 4:
        return
    _, arg, owner, sid = parts
    try:
        if query.from_user.id != int(owner):
            await query.answer("❌ Só quem buscou pode mexer.", show_alert=True)
            return
    except (ValueError, TypeError):
        return
    _sweep()
    entry = _searches.get(sid)
    if not entry:
        await query.answer("❌ Busca expirada (15min). Manda um !d novo.", show_alert=True)
        return
    if query.from_user.id != entry["owner"]:
        await query.answer("❌ Só quem buscou pode mexer.", show_alert=True)
        return
    if action == "gsm_x":
        _searches.pop(sid, None)
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.answer()
        return
    if action == "gsm_p":
        if entry.get('_busy'):
            await query.answer('Aguarde a ficha que está sendo carregada.')
            return
        try:
            page = int(arg)
        except (ValueError, TypeError):
            page = 1
        kb, _ = _keyboard(entry["results"], int(owner), sid, page)
        try:
            await query.edit_message_reply_markup(kb)
        except Exception:
            pass
        await query.answer()
    elif action == "gsm_d":
        uid = query.from_user.id
        if entry.get('_busy') or uid in _inflight:
            await query.answer('A ficha anterior ainda está sendo carregada.')
            return
        if len(_inflight) >= 4:
            await query.answer('Estou consultando outros aparelhos. Tente novamente em instantes.')
            return
        try:
            idx = int(arg)
            if idx < 0:
                raise IndexError(idx)
            dev_id = entry["results"][idx]["id"]
        except (ValueError, TypeError, IndexError, KeyError):
            await query.answer("❌ Opção expirada. Manda um !d novo.", show_alert=True)
            return
        entry['_busy'] = True
        _inflight.add(uid)
        try:
            await query.answer()
            dev = await fetch_device(dev_id)
            if _searches.get(sid) is not entry:
                return  # Fechar durante a consulta não pode recriar o painel.
            await query.edit_message_text(format_specs(dev), parse_mode='HTML')
        except Exception as e:
            if isinstance(e, GSMArenaUnavailable):
                logger.warning('Ficha do GSMArena indisponível: %s', e)
                text = str(e)
            else:
                logger.exception("Falha ao abrir especificações pelo botão")
                text = f"❌ Erro ao abrir specs: {str(e)[:100]}. Tente novamente."
            if _searches.get(sid) is not entry:
                return
            kb, _ = _keyboard(entry["results"], int(owner), sid, idx // PER_PAGE + 1)
            await query.edit_message_text(
                text,
                reply_markup=kb)
            return
        finally:
            _inflight.discard(uid)
            entry.pop('_busy', None)
        _searches.pop(sid, None)
