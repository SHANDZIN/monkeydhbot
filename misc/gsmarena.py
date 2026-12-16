"""Busca e consulta de especificações de celulares no GSMArena."""
import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
import uuid

import httpx
from bs4 import BeautifulSoup
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from misc.gpu import GPUUnavailable, fetch_gpu_details, format_gpu, is_gpu_query, search_gpu
from utils import escrita_autorizada, restore_ativo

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
_ultima_busca = {}
_catalog_lock = asyncio.Lock()
_catalog_task = None
_ensure_task = None
_seed_at = 0
_seed_retry_at = 0
_specs_inflight = {}
_makers = {}
_devices = None
_backfill_done = False
_BRAND_MAX_PAGES = 15
_BRAND_BATCH = 4
_CATALOG_BATCH_PAGES = 8
_CATALOG_BATCH_DELAY = 900
_CATALOG_BRAND_PAGE_CAP = 80
_CATALOG_RETRY_DELAY = 300
_RESTORE_POLL_SEGUNDOS = 5
_RESTORE_ESPERA_MAX_SEGUNDOS = 1800
_SEARCH_DEADLINE_SECONDS = 30
_MAX_RESULTS = 90
_MAX_BODY_BYTES = 5_000_000
_SPECS_MAX_AGE = 2 * 365 * 86400
_SPECS_CAP = 5000
_SEED_PRUNE_MISSES = 3

BASE_GSM = os.path.dirname(os.path.abspath(__file__))
GSM_DB = os.path.join(BASE_GSM, "gsmarena.db")
_DB_LOCK = threading.Lock()
_DEVICES_LOCK = threading.Lock()
_DB_SCHEMA = set()


class GSMArenaUnavailable(RuntimeError):
    pass


class _RankedResults(list):
    def __init__(self, items=(), total=None, warning=None):
        super().__init__(items)
        self.total = len(self) if total is None else total
        self.truncated = self.total > len(self)
        self.warning = warning


def _sane_timestamp(value):
    now = time.time()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return float(value) if 0 <= value <= now + 7 * 86400 else 0


def _sweep():
    now = time.time()
    for sid in [s for s, v in _searches.items() if now - v['ts'] > 900]:
        _searches.pop(sid, None)
    while len(_searches) > 200:
        _searches.pop(next(iter(_searches)))


_client = None
_client_loop = None
_client_lock = None
_client_lock_loop = None


async def _shared_client():
    global _client, _client_loop, _client_lock, _client_lock_loop
    loop = asyncio.get_running_loop()
    if _client is not None and _client_loop is loop \
            and not getattr(_client, 'is_closed', False):
        return _client
    if _client_lock is None or _client_lock_loop is not loop:
        _client_lock = asyncio.Lock()
        _client_lock_loop = loop
    async with _client_lock:
        if _client is not None and _client_loop is loop \
                and not getattr(_client, 'is_closed', False):
            return _client
        old = _client
        _client = httpx.AsyncClient(timeout=20, headers=HEADERS,
                                    follow_redirects=True)
        _client_loop = loop
        if old is not None and old is not _client and not getattr(old, 'is_closed', False):
            try:
                await asyncio.wait_for(old.aclose(), 5)
            except Exception:
                logger.warning('Não consegui fechar o cliente HTTP anterior do GSMArena.')
        return _client


async def _get(path):
    client = await _shared_client()
    async with client.stream('GET', BASE % path) as r:
        if r.status_code == 429:
            raise GSMArenaUnavailable('⏳ GSMArena limitou as buscas (429). Tente novamente em alguns minutos.')
        if r.status_code == 403:
            raise GSMArenaUnavailable('⏳ O GSMArena bloqueou temporariamente a consulta. Tente novamente mais tarde.')
        r.raise_for_status()
        body = bytearray()
        async for chunk in r.aiter_bytes():
            body.extend(chunk)
            if len(body) > _MAX_BODY_BYTES:
                raise GSMArenaUnavailable('⏳ O GSMArena retornou uma resposta grande demais. Tente novamente mais tarde.')
        text = bytes(body).decode(r.encoding or 'utf-8', errors='replace')
    if re.search(r'<title[^>]*>[^<]*(?:turnstile|just a moment|access denied|attention required)', text, re.I):
        raise GSMArenaUnavailable('⏳ O GSMArena está exigindo uma verificação. Tente novamente mais tarde.')
    return text


def _catalog_devices(raw):
    try:
        makers, phones = json.loads(raw)
    except (ValueError, TypeError) as error:
        raise GSMArenaUnavailable('⏳ O GSMArena não retornou o catálogo de aparelhos. Tente novamente mais tarde.') from error
    if not isinstance(makers, dict) or not isinstance(phones, list):
        raise GSMArenaUnavailable('⏳ O catálogo do GSMArena está indisponível. Tente novamente mais tarde.')
    parsed_makers = {}
    for key, name in makers.items():
        try:
            mid = int(key)
        except (TypeError, ValueError):
            continue
        if isinstance(name, str) and name.strip() and mid > 0:
            display = name.strip()[:80]
            slug = _brand_slug(display)
            if slug:
                parsed_makers.setdefault(display.lower(), (mid, slug, display))
    out = []
    for row in phones:
        if not isinstance(row, list) or len(row) < 5:
            continue
        maker = makers.get(str(row[0]))
        if isinstance(row[0], bool) or isinstance(row[1], bool) or not isinstance(maker, str) \
                or not isinstance(row[1], int) or row[1] <= 0 or not isinstance(row[2], str):
            continue
        maker = maker.strip()[:80]
        model = row[2].strip()[:160]
        if not model:
            continue
        name = f'{maker} {model}'.strip()[:200]
        slug_name = ''.join(c for c in unicodedata.normalize('NFKD', name.lower())
                            if not unicodedata.combining(c))
        slug = re.sub(r'_+', '_', re.sub(r'[^a-z0-9_()]+', '_', slug_name.replace('+', '_plus'))).strip('_') or 'device'
        aliases = row[3][:500] if isinstance(row[3], str) else ''
        override = row[5][:500] if len(row) > 5 and isinstance(row[5], str) else ''
        desc = ' '.join(part.strip() for part in (aliases, override) if part.strip())[:700]
        out.append(dict(id=f'{slug}-{row[1]}', name=name, image='', desc=desc, maker=maker,
                        words=_words(name + ' ' + desc),
                        name_words=_words(name)))
    if not out or not parsed_makers:
        raise GSMArenaUnavailable('⏳ O GSMArena retornou um catálogo vazio. Tente novamente mais tarde.')
    return out, parsed_makers


def _word_list(value):
    value = ''.join(c for c in unicodedata.normalize('NFKD', value.lower().replace('+', ' plus '))
                    if not unicodedata.combining(c))
    words = []
    for token in re.findall(r'[a-z0-9]+', value):
        parts = []
        for segment in re.findall(r'[a-z]+|[0-9]+', token):
            if parts and len(segment) == 1 and segment.isalpha():
                parts[-1] += segment
            elif parts and len(parts[-1]) == 1 and parts[-1].isalpha():
                parts[-1] += segment
            else:
                parts.append(segment)
        words.extend(parts)
    return words


def _words(value):
    normalized = ''.join(c for c in unicodedata.normalize(
        'NFKD', value.lower().replace('+', ' plus ')) if not unicodedata.combining(c))
    return set(_word_list(value)) | set(re.findall(r'[a-z0-9]+', normalized))


def _terms(value):
    return set(_word_list(value))


def _rank(results, query):
    query_words = _word_list(query)
    total = len(results)
    warning = getattr(results, 'warning', None)
    if not query_words:
        return _RankedResults(results[:_MAX_RESULTS], total=total, warning=warning)
    size = len(query_words)

    def key(device):
        name = device.get('name') if isinstance(device, dict) else ''
        name = name if isinstance(name, str) else ''
        words = _word_list(name)
        if words == query_words or words[1:] == query_words:
            category = 0
        elif words[1:size + 1] == query_words:
            category = 1
        elif words[:size] == query_words:
            category = 2
        elif words[-size:] == query_words or words[1:][-size:] == query_words:
            category = 3
        elif any(words[i:i + size] == query_words
                 for i in range(len(words) - size + 1)):
            category = 4
        else:
            category = 5
        years = [int(word) for word in words
                 if re.fullmatch(r'(?:19|20)\d\d', word)]
        return (category, len(words), -max(years, default=0), len(name),
                name.lower())

    return _RankedResults(sorted(results, key=key)[:_MAX_RESULTS],
                          total=total, warning=warning)


def _brand_slug(name):
    value = ''.join(c for c in unicodedata.normalize('NFKD', name.lower())
                    if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', '-', value).strip('-')


def _brand_page_devices(html, maker, terms):
    terms = set().union(*(set(_word_list(term)) for term in terms)) if terms else set()
    doc = BeautifulSoup(html, "html.parser")
    found = []
    total = 0
    for a in doc.find_all("a", href=True):
        href = a["href"].split('?', 1)[0].split('#', 1)[0]
        base = href.rsplit('/', 1)[-1].lower()
        if re.fullmatch(r'[a-z0-9_-]*-phones(?:-f)?-\d+(?:-0-p\d+)?\.php', base):
            continue
        match = re.fullmatch(r'([a-z0-9_+()]+-\d+)\.php', base)
        if not match:
            continue
        total += 1
        text = a.get_text(" ", strip=True)[:160]
        if not text:
            continue
        name = f"{maker.strip()[:80]} {text}".strip()[:200]
        if terms <= _words(name):
            found.append(dict(id=match.group(1), name=name, image='', desc=''))
    return found, total


def _has_listing_marker(html_text):
    return bool(re.search(r'class\s*=\s*["\'][^"\']*\bmakers\b', html_text, re.I))


async def _brand_page_html(path):
    try:
        return await _get(path)
    except GSMArenaUnavailable:
        raise
    except Exception as e:
        logger.warning('Página da marca indisponível: %s', e)
        return None


async def _search_brand_pages(terms, deadline=None):
    best = None
    for key, (mid, slug, display) in _makers.items():
        mwords = _terms(key)
        if mwords and mwords <= terms and (best is None or len(mwords) > len(_terms(best[0]))):
            best = (display, mid, slug)
    if best is None:
        return []
    name, mid, slug = best
    rest = terms - _terms(name)
    if not rest:
        return []
    return await _search_brand(name, mid, slug, rest, deadline)


async def _search_brand(name, mid, slug, rest, deadline=None):
    out = []
    seen = set()
    page = 1
    failures_all = []
    while page <= _BRAND_MAX_PAGES:
        if deadline is not None and time.monotonic() >= deadline:
            if out:
                return out
            raise GSMArenaUnavailable('⏳ A busca demorou demais. Tente novamente.')
        last = min(page + _BRAND_BATCH, _BRAND_MAX_PAGES + 1)
        pages = list(range(page, last))
        paths = [f"{slug}-phones-{mid}.php" if p == 1 else f"{slug}-phones-f-{mid}-0-p{p}.php"
                 for p in pages]
        try:
            htmls = await asyncio.wait_for(
                asyncio.gather(*[_brand_page_html(path) for path in paths],
                               return_exceptions=True),
                max(0.01, deadline - time.monotonic()) if deadline else None)
        except (TimeoutError, asyncio.TimeoutError):
            if out:
                return out
            raise GSMArenaUnavailable('⏳ A busca demorou demais. Tente novamente.') from None
        stop = False
        successes = 0
        failures = []
        for _p, page_html in zip(pages, htmls, strict=True):
            if page_html is None or isinstance(page_html, Exception):
                failures.append(page_html)
                continue
            found, total = await asyncio.to_thread(_brand_page_devices, page_html, name, rest)
            if total == 0 and not _has_listing_marker(page_html):
                failures.append(GSMArenaUnavailable(
                    '⏳ O GSMArena não retornou a lista de aparelhos. Tente novamente mais tarde.'))
                continue
            successes += 1
            for device in found:
                if device['id'] not in seen:
                    seen.add(device['id'])
                    out.append(device)
            if total == 0:
                stop = True
                break
        failures_all.extend(failures)
        blocked = next((f for f in failures if isinstance(f, GSMArenaUnavailable)), None)
        if successes == 0:
            raise blocked or GSMArenaUnavailable(
                '⏳ O GSMArena não retornou a lista de aparelhos. Tente novamente mais tarde.')
        if blocked is not None:
            if not out:
                raise blocked
            break
        if stop:
            break
        page = last
    if not out and failures_all:
        raise GSMArenaUnavailable(
            '⏳ O GSMArena não retornou a lista de aparelhos. Tente novamente mais tarde.')
    return out


def _public(device):
    return {k: v for k, v in device.items() if k not in ('words', 'name_words', 'maker')}


def _db():
    existia = os.path.exists(GSM_DB)
    conn = sqlite3.connect(GSM_DB, timeout=15)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        if not existia or GSM_DB not in _DB_SCHEMA:
            conn.execute("CREATE TABLE IF NOT EXISTS devices "
                         "(id TEXT PRIMARY KEY, name TEXT, maker TEXT, aliases TEXT, image TEXT, "
                         "in_seed INTEGER NOT NULL DEFAULT 0, "
                         "seed_misses INTEGER NOT NULL DEFAULT 0)")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(devices)")}
            if 'in_seed' not in columns:
                conn.execute("ALTER TABLE devices ADD COLUMN "
                             "in_seed INTEGER NOT NULL DEFAULT 0")
            if 'seed_misses' not in columns:
                conn.execute("ALTER TABLE devices ADD COLUMN "
                             "seed_misses INTEGER NOT NULL DEFAULT 0")
            conn.execute("CREATE TABLE IF NOT EXISTS specs "
                         "(id TEXT PRIMARY KEY, payload TEXT, updated_at REAL, retry_at REAL)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_specs_updated_at "
                         "ON specs(updated_at)")
            conn.execute("CREATE TABLE IF NOT EXISTS catalog_state "
                         "(key TEXT PRIMARY KEY, value TEXT)")
            conn.commit()
            _DB_SCHEMA.add(GSM_DB)
    except Exception:
        conn.close()
        raise
    return conn


def _state_get(key):
    with _DB_LOCK:
        conn = _db()
        try:
            row = conn.execute("SELECT value FROM catalog_state WHERE key=?", (key,)).fetchone()
        finally:
            conn.close()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except (ValueError, TypeError):
        return None


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valid_makers(raw):
    makers = {}
    if not isinstance(raw, dict):
        return makers
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, (list, tuple)) or len(value) != 3:
            continue
        mid, slug, display = value
        if isinstance(mid, bool) or not isinstance(mid, int) or mid <= 0:
            continue
        if not isinstance(slug, str) or not slug or not isinstance(display, str) or not display:
            continue
        makers[key] = (mid, slug, display)
    return makers


def _state_set(key, value):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info('Estado do catálogo não gravado durante o restore')
            return
        _state_set_locked(key, value)


def _state_set_locked(key, value):
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute("INSERT INTO catalog_state (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, json.dumps(value)))
            conn.commit()
        finally:
            conn.close()


def _merge_devices(devices, seed=False):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info('Catálogo GSMArena não gravado durante o restore')
            return 0
        return _merge_devices_locked(devices, seed)


def _merge_devices_locked(devices, seed=False):
    flag = 1 if seed else 0
    rows = [(d['id'], d['name'][:200], d.get('maker', '')[:80],
             d.get('desc', '')[:700], d.get('image', '')[:1000], flag, flag, flag)
            for d in devices]
    with _DB_LOCK:
        conn = _db()
        try:
            before = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
            conn.executemany(
                "INSERT INTO devices (id, name, maker, aliases, image, in_seed, seed_misses) "
                "VALUES (?, ?, ?, ?, ?, ?, 0) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, maker=excluded.maker, "
                "aliases=CASE WHEN ? THEN excluded.aliases "
                "WHEN excluded.aliases<>'' THEN excluded.aliases ELSE devices.aliases END, "
                "image=CASE WHEN excluded.image<>'' THEN excluded.image ELSE devices.image END, "
                "in_seed=CASE WHEN ? THEN 1 ELSE devices.in_seed END, "
                "seed_misses=CASE WHEN ? THEN 0 ELSE devices.seed_misses END",
                [(row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[7])
                 for row in rows])
            if seed:
                conn.execute("CREATE TEMP TABLE IF NOT EXISTS seed_ids "
                             "(id TEXT PRIMARY KEY)")
                conn.execute("DELETE FROM seed_ids")
                conn.executemany("INSERT OR IGNORE INTO seed_ids (id) VALUES (?)",
                                 [(row[0],) for row in rows])
                conn.execute("UPDATE devices SET seed_misses=seed_misses+1 "
                             "WHERE in_seed=1 AND id NOT IN (SELECT id FROM seed_ids)")
                conn.execute("DELETE FROM devices WHERE in_seed=1 AND seed_misses>=?",
                             (_SEED_PRUNE_MISSES,))
                conn.execute("DROP TABLE IF EXISTS seed_ids")
            conn.commit()
            after = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        finally:
            conn.close()
    return after - before


def _load_devices():
    with _DB_LOCK:
        conn = _db()
        try:
            rows = conn.execute("SELECT id, name, maker, aliases, image FROM devices").fetchall()
        finally:
            conn.close()
    devices = []
    for r in rows:
        if not isinstance(r[0], str) or not r[0] or not isinstance(r[1], str) or not r[1]:
            continue
        maker = r[2][:80] if isinstance(r[2], str) else ''
        aliases = r[3][:700] if isinstance(r[3], str) else ''
        image = r[4][:1000] if isinstance(r[4], str) else ''
        devices.append(dict(id=r[0][:200], name=r[1][:200], maker=maker, desc=aliases, image=image,
                            words=_words(r[1][:200] + ' ' + aliases), name_words=_words(r[1][:200])))
    return devices


def _dedupe(results):
    seen_ids, seen_names, out = set(), set(), []
    for d in results:
        name = d['name'].lower()
        if (d['id'] and d['id'] in seen_ids) or name in seen_names:
            continue
        if d['id']:
            seen_ids.add(d['id'])
        seen_names.add(name)
        out.append(d)
    return out


async def _fetch_catalog():
    global _devices, _makers, _seed_at, _seed_retry_at
    home = await _get('')
    match = re.search(r'''AUTOCOMPLETE_LIST_URL\s*=\s*["'](/quicksearch-\d+\.jpg)["']''', home)
    if not match:
        raise GSMArenaUnavailable('⏳ Não consegui consultar o catálogo do GSMArena. Tente novamente mais tarde.')
    raw = await _get(match.group(1).lstrip('/'))
    devices, makers = await asyncio.to_thread(_catalog_devices, raw)
    await asyncio.to_thread(_merge_devices, devices, True)
    await asyncio.to_thread(_state_set, 'makers', {k: list(v) for k, v in makers.items()})
    now = time.time()
    await asyncio.to_thread(_state_set, 'seed_at', now)
    await asyncio.to_thread(_state_set, 'seed_retry_at', 0)
    def _carregar_e_publicar():
        global _devices
        with _DEVICES_LOCK:
            _devices = _load_devices()
    await asyncio.to_thread(_carregar_e_publicar)
    _makers = makers
    _seed_at = now
    _seed_retry_at = 0


async def _refresh_catalog():
    global _seed_retry_at
    async with _catalog_lock:
        if _devices and time.time() - _seed_at < 3600:
            return
        if time.time() < _seed_retry_at:
            return
        try:
            await _fetch_catalog()
        except Exception:
            logger.warning('Catálogo do GSMArena não atualizado; usando o salvo.')
            _seed_retry_at = time.time() + _CATALOG_RETRY_DELAY
            try:
                await asyncio.to_thread(_state_set, 'seed_retry_at', _seed_retry_at)
            except Exception:
                logger.warning('Não consegui salvar o retry do catálogo do GSMArena.')


def _start_catalog_refresh():
    global _catalog_task
    if _catalog_task is not None and not _catalog_task.done():
        return
    if time.time() < _seed_retry_at:
        return
    _catalog_task = asyncio.create_task(_refresh_catalog())
    _catalog_task.add_done_callback(
        lambda done: None if done.cancelled() else done.exception())


def _ensure_done(done):
    global _ensure_task
    if _ensure_task is done:
        _ensure_task = None
    if not done.cancelled():
        done.exception()


async def _ensure_catalog(deadline=None):
    global _ensure_task
    if _devices:
        if time.time() - _seed_at >= 3600:
            _start_catalog_refresh()
        return
    loop = asyncio.get_running_loop()
    task = _ensure_task
    if task is None or task.done() or task.get_loop() is not loop:
        task = asyncio.create_task(_ensure_catalog_once())
        _ensure_task = task
        task.add_done_callback(_ensure_done)
    if deadline is None:
        await asyncio.shield(task)
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GSMArenaUnavailable('⏳ A busca demorou demais. Tente novamente.')
    try:
        await asyncio.wait_for(asyncio.shield(task), remaining)
    except (TimeoutError, asyncio.TimeoutError):
        raise GSMArenaUnavailable(
            '⏳ A busca demorou demais. Tente novamente.') from None


async def _ensure_catalog_once():
    global _devices, _makers, _backfill_done, _seed_at, _seed_retry_at
    if _devices:
        if time.time() - _seed_at >= 3600:
            _start_catalog_refresh()
        return
    async with _catalog_lock:
        if _devices:
            return
        if _devices is None:
            loaded = await asyncio.to_thread(_load_devices)
            makers = _valid_makers(await asyncio.to_thread(_state_get, 'makers'))
            backfill_done = await asyncio.to_thread(_state_get, 'backfill_done')
            seed_at = await asyncio.to_thread(_state_get, 'seed_at')
            seed_retry_at = await asyncio.to_thread(_state_get, 'seed_retry_at')
            _makers = makers
            _devices = loaded
            _backfill_done = backfill_done is True
            _seed_at = _sane_timestamp(seed_at)
            _seed_retry_at = _sane_timestamp(seed_retry_at)
            if loaded and not makers:
                _seed_at = 0
        if _devices:
            if time.time() - _seed_at >= 3600:
                _start_catalog_refresh()
            return
        if time.time() < _seed_retry_at:
            raise GSMArenaUnavailable(
                '⏳ O catálogo do GSMArena está indisponível. Tente novamente mais tarde.')
        try:
            await _fetch_catalog()
        except Exception:
            _seed_retry_at = time.time() + _CATALOG_RETRY_DELAY
            try:
                await asyncio.to_thread(_state_set, 'seed_retry_at', _seed_retry_at)
            except Exception:
                logger.warning('Não consegui salvar o retry do catálogo do GSMArena.')
            raise


def _sem_tabs(results, terms):
    if terms & {'tab', 'tablet'}:
        return results
    phones = [d for d in results if not _terms(d['name']) & {'tab', 'tablet'}]
    return phones or results


async def _brand_siblings(phones, terms, deadline=None):
    if len(phones) > 3:
        return []
    tried = set()
    for device in phones:
        years = {w for w in device['name_words'] - terms
                 if re.fullmatch(r'(?:19|20)\d\d', w)}
        maker = device.get('maker')
        if not years or not maker:
            continue
        entry = _makers.get(maker.lower())
        if not entry:
            continue
        mid, slug, display = entry
        maker_words = set()
        for phone in phones:
            if phone.get('maker'):
                maker_words |= _terms(phone['maker'])
        rest = terms - maker_words
        if not rest or (display.lower(), frozenset(rest)) in tried:
            continue
        tried.add((display.lower(), frozenset(rest)))
        try:
            found = await _search_brand(display, mid, slug, rest, deadline)
        except GSMArenaUnavailable:
            continue
        if found:
            return found
    return []


async def search_device(query, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + _SEARCH_DEADLINE_SECONDS
    return _rank(await _search_device(query, deadline), query)


async def _search_device(query, deadline):
    """Pesquisa no catálogo local, semeado pelo autocompletar e completado pelas marcas."""
    terms = _terms(query)
    if not terms:
        return []
    await _ensure_catalog(deadline=deadline)
    devices = _devices or []
    strong = [d for d in devices if terms <= d['name_words']]
    if strong:
        phones = _sem_tabs(strong, terms)
        if not _backfill_done:
            found = await _brand_siblings(phones, terms, deadline)
            if found:
                seen = {d['id'] for d in found}
                extra = [_public(d) for d in phones if d['id'] not in seen]
                return _dedupe(_sem_tabs(found + extra, terms))
        return _dedupe([_public(d) for d in phones])
    weak = [d for d in devices if terms <= d['words']]
    if _backfill_done:
        return _dedupe(_sem_tabs([_public(d) for d in weak], terms))
    blocked = None
    tried = set()
    best = None
    for key, (_mid, _slug, display) in _makers.items():
        mwords = _terms(key)
        if mwords and mwords <= terms and (best is None or len(mwords) > len(_terms(best))):
            best = display
    if best is not None:
        tried.add(best.lower())
    try:
        found = await _search_brand_pages(terms, deadline)
        if found:
            return _dedupe(_sem_tabs(found, terms))
    except GSMArenaUnavailable as error:
        blocked = error
    relevancia = {}
    for device in weak:
        maker = device.get('maker')
        overlap = len(terms & device['name_words'])
        if maker and overlap:
            atual = relevancia.get(maker, (0, 0))
            relevancia[maker] = (max(atual[0], overlap), atual[1] + 1)
    makers = [maker for maker, _rel in sorted(
        relevancia.items(), key=lambda item: (-item[1][0], -item[1][1]))]
    if not makers:
        base = terms - {w for w in terms if re.fullmatch(r'(?:19|20)\d\d', w)}
        if base and base != terms:
            for device in devices:
                maker = device.get('maker')
                if maker and maker not in makers and base <= device['name_words']:
                    makers.append(maker)
    attempts = 0
    for maker in makers:
        if attempts >= 3 or maker.lower() in tried:
            continue
        entry = _makers.get(maker.lower())
        if not entry:
            continue
        mid, slug, display = entry
        rest = terms - _terms(display) - (_terms(best) if best else set())
        if not rest:
            continue
        tried.add(display.lower())
        attempts += 1
        try:
            found = await _search_brand(display, mid, slug, rest, deadline)
        except GSMArenaUnavailable as error:
            blocked = blocked or error
            continue
        if found:
            return _dedupe(_sem_tabs(found, terms))
    results = _dedupe(_sem_tabs([_public(d) for d in weak], terms))
    if results:
        overlap = any(terms & d['name_words'] for d in weak)
        if blocked is not None or overlap:
            return _RankedResults(
                results, total=len(results),
                warning='⚠️ Resultado pelo apelido no catálogo; '
                        'pode não ser o aparelho exato.')
        return results
    if blocked is not None:
        raise blocked
    return results


async def _aguardar_restore():
    esperado = 0
    while restore_ativo() and esperado < _RESTORE_ESPERA_MAX_SEGUNDOS:
        pausa = min(_RESTORE_POLL_SEGUNDOS,
                    _RESTORE_ESPERA_MAX_SEGUNDOS - esperado)
        await asyncio.sleep(pausa)
        esperado += pausa
    if restore_ativo():
        logger.warning('Restore ainda ativo após %ss; catálogo retoma mesmo assim',
                       _RESTORE_ESPERA_MAX_SEGUNDOS)


async def catalog_loop():
    while True:
        try:
            await _aguardar_restore()
            delay = await _catalog_batch()
        except Exception:
            logger.exception('Falha no catálogo do GSMArena')
            delay = _CATALOG_BATCH_DELAY
        await asyncio.sleep(delay)


async def _catalog_batch():
    global _devices, _backfill_done
    if restore_ativo():
        return _RESTORE_POLL_SEGUNDOS
    await _ensure_catalog()
    if not _makers:
        return _CATALOG_BATCH_DELAY
    state = await asyncio.to_thread(_state_get, 'progress')
    if not isinstance(state, dict):
        state = {}
    now = time.time()
    retry_at = _sane_timestamp(state.get('retry_at'))
    if retry_at > now:
        return min(3600, retry_at - now)
    mode = state.get('mode') if state.get('mode') in ('backfill', 'refresh') else 'backfill'
    next_refresh_at = _sane_timestamp(state.get('next_refresh_at'))
    if mode == 'refresh' and next_refresh_at > now:
        return min(3600, next_refresh_at - now)
    brands = sorted(_makers.values(), key=lambda entry: entry[2].lower())
    brand_idx = state.get('brand_idx')
    if isinstance(brand_idx, bool) or not isinstance(brand_idx, int):
        brand_idx = 0
    brand_idx = min(max(brand_idx, 0), len(brands))
    slug_saved = state.get('brand_slug')
    mid_saved = state.get('brand_mid')
    page = state.get('page')
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        page = 1
    if isinstance(slug_saved, str) and slug_saved:
        matched = None
        for idx, (mid, slug, _display) in enumerate(brands):
            if slug == slug_saved and mid == mid_saved:
                matched = idx
                break
            if matched is None and isinstance(mid_saved, int) and not isinstance(mid_saved, bool) \
                    and mid == mid_saved:
                matched = idx
            if matched is None and slug == slug_saved:
                matched = idx
        if matched is None:
            page = 1
        else:
            brand_idx = matched
    attempts = state.get('attempts')
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
        attempts = 0
    fetched = 0
    progressed = False
    while fetched < _CATALOG_BATCH_PAGES and brand_idx < len(brands):
        mid, slug, display = brands[brand_idx]
        if page > _CATALOG_BRAND_PAGE_CAP:
            brand_idx += 1
            page = 1
            progressed = True
            continue
        count = min(_BRAND_BATCH, _CATALOG_BATCH_PAGES - fetched)
        pages = list(range(page, page + count))
        paths = [f"{slug}-phones-{mid}.php" if p == 1 else f"{slug}-phones-f-{mid}-0-p{p}.php"
                 for p in pages]
        htmls = await asyncio.gather(*[_get(path) for path in paths], return_exceptions=True)
        fetched += len(paths)
        stop_brand = False
        failure = None
        failure_page = page
        failure_blocked = False
        for p, page_html in zip(pages, htmls, strict=True):
            if isinstance(page_html, Exception):
                failure = page_html
                failure_page = p
                failure_blocked = isinstance(page_html, GSMArenaUnavailable)
                break
            if p > _CATALOG_BRAND_PAGE_CAP:
                stop_brand = True
                progressed = True
                break
            found, total = await asyncio.to_thread(_brand_page_devices, page_html, display, set())
            if total == 0:
                if not _has_listing_marker(page_html):
                    failure = GSMArenaUnavailable(
                        '⏳ O GSMArena não retornou a lista de aparelhos. Tente novamente mais tarde.')
                    failure_page = p
                else:
                    stop_brand = True
                    progressed = True
                break
            if restore_ativo():
                return _RESTORE_POLL_SEGUNDOS
            for device in found:
                device['maker'] = display
            new = await asyncio.to_thread(_merge_devices, found)
            page = p + 1
            progressed = True
            if mode == 'refresh' and new == 0:
                stop_brand = True
                break
        if failure is not None:
            effective_attempts = 0 if progressed else attempts
            if failure_blocked:
                delay = 6 * 3600
            else:
                delay = min(6 * 3600, 900 * 2 ** min(effective_attempts, 4))
            if restore_ativo():
                return _RESTORE_POLL_SEGUNDOS
            state.update(mode=mode, brand_idx=brand_idx, brand_slug=slug, brand_mid=mid,
                         page=failure_page,
                         attempts=0 if progressed else attempts + 1,
                         retry_at=time.time() + delay)
            await asyncio.to_thread(_state_set, 'progress', state)
            logger.warning('Catálogo do GSMArena pausado: %s', failure)
            return min(3600, delay)
        if stop_brand:
            brand_idx += 1
            page = 1
    if restore_ativo():
        return _RESTORE_POLL_SEGUNDOS
    if brand_idx >= len(brands):
        if mode == 'backfill':
            _backfill_done = True
            await asyncio.to_thread(_state_set, 'backfill_done', True)
            logger.info('Catálogo do GSMArena completo.')
        mode = 'refresh'
        brand_idx = 0
        page = 1
        state['next_refresh_at'] = time.time() + 5 * 86400
    mid, slug, _display = brands[brand_idx] if brands else (0, '', '')
    state.update(mode=mode, brand_idx=brand_idx, brand_slug=slug, brand_mid=mid,
                 page=page, attempts=0, retry_at=0)
    await asyncio.to_thread(_state_set, 'progress', state)

    def _recarregar():
        global _devices
        with _DEVICES_LOCK:
            _devices = _load_devices()
    await asyncio.to_thread(_recarregar)
    return _CATALOG_BATCH_DELAY

def _specs_get(device_id):
    with _DB_LOCK:
        conn = _db()
        try:
            row = conn.execute("SELECT payload, updated_at, retry_at FROM specs WHERE id=?",
                               (device_id,)).fetchone()
        finally:
            conn.close()
    if not row:
        return None
    try:
        payload = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    if not all(isinstance(payload.get(key), str) and len(payload[key]) <= 1000
               for key in ('name', 'url', 'image')):
        return None
    details = payload.get('details')
    if not isinstance(details, dict) or len(details) > 50:
        return None
    for category, specs in details.items():
        if not isinstance(category, str) or len(category) > 100 \
                or not isinstance(specs, list) or len(specs) > 100:
            return None
        for spec in specs:
            if not isinstance(spec, (list, tuple)) or len(spec) != 2:
                return None
            if not all(isinstance(value, str) and len(value) <= 5000 for value in spec):
                return None
    updated_at = _sane_timestamp(row[1])
    retry_at = _sane_timestamp(row[2])
    return payload, updated_at, retry_at


def _specs_put(device_id, payload):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info('Cache de ficha não gravado durante o restore')
            return
        _specs_put_locked(device_id, payload)


def _specs_put_locked(device_id, payload):
    now = time.time()
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute("INSERT INTO specs (id, payload, updated_at, retry_at) VALUES (?, ?, ?, 0) "
                         "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, "
                         "updated_at=excluded.updated_at, retry_at=0",
                         (device_id, json.dumps(payload), now))
            kept = ("payload LIKE '%Discontinued%' OR payload LIKE '%Cancelled%' "
                    "OR payload LIKE '%Canceled%'")
            conn.execute("DELETE FROM specs WHERE (typeof(updated_at) NOT IN ('integer', 'real') "
                         "OR updated_at<? OR updated_at>?) AND NOT (" + kept + ")",
                         (now - _SPECS_MAX_AGE, now + 7 * 86400))
            conn.execute("DELETE FROM specs WHERE NOT (" + kept + ") AND id IN "
                         "(SELECT id FROM specs WHERE NOT (" + kept + ") "
                         "ORDER BY updated_at DESC LIMIT -1 OFFSET ?)",
                         (_SPECS_CAP,))
            conn.execute("DELETE FROM specs WHERE id IN "
                         "(SELECT id FROM specs ORDER BY updated_at DESC LIMIT -1 OFFSET ?)",
                         (_SPECS_CAP * 2,))
            conn.commit()
        finally:
            conn.close()


def _specs_retry(device_id):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info('Retry de ficha não gravado durante o restore')
            return
        _specs_retry_locked(device_id)


def _specs_retry_locked(device_id):
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute("UPDATE specs SET retry_at=? WHERE id=? AND retry_at<?",
                         (time.time() + 3 * 86400, device_id, time.time()))
            conn.commit()
        finally:
            conn.close()


def _specs_stale(cached):
    payload, updated_at, retry_at = cached
    updated_at = _sane_timestamp(updated_at)
    retry_at = _sane_timestamp(retry_at)
    now = time.time()
    if retry_at > now:
        return False
    status = _spec(payload.get('details') or {}, 'Launch', ('Status',)).lower()
    if status.startswith(('discontinued', 'cancelled', 'canceled')):
        return False
    if status.startswith('available'):
        return now - updated_at > 365 * 86400
    return now - updated_at > 86400


def _specs_done(done, device_id):
    if _specs_inflight.get(device_id) is done:
        _specs_inflight.pop(device_id, None)
    if not done.cancelled():
        done.exception()


async def fetch_device(device_id, deadline=None):
    """Retorna {'name','url','image','details': {categoria: [(attr, valor)]}}."""
    task = _specs_inflight.get(device_id)
    if task is not None and (task.done()
                              or task.get_loop() is not asyncio.get_running_loop()):
        _specs_inflight.pop(device_id, None)
        task = None
    if task is None:
        task = asyncio.create_task(_fetch_device_once(device_id))
        _specs_inflight[device_id] = task
        task.add_done_callback(lambda done, did=device_id: _specs_done(done, did))
    try:
        if deadline is None:
            return await asyncio.shield(task)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return await asyncio.wait_for(asyncio.shield(task), remaining)
    except (TimeoutError, asyncio.TimeoutError):
        raise GSMArenaUnavailable(
            '⏳ A ficha demorou demais. Tente novamente.') from None
    finally:
        if task.done() and _specs_inflight.get(device_id) is task:
            _specs_inflight.pop(device_id, None)


async def _fetch_device_once(device_id):
    try:
        cached = await asyncio.to_thread(_specs_get, device_id)
    except Exception:
        logger.warning('Não consegui ler o cache da ficha do GSMArena.')
        cached = None
    if cached and not _specs_stale(cached):
        return cached[0]
    try:
        result = await _fetch_device_page(device_id)
    except Exception:
        if cached:
            status = _spec(cached[0].get('details') or {}, 'Launch', ('Status',)).lower()
            if not status.startswith(('discontinued', 'cancelled', 'canceled')) \
                    and time.time() - _sane_timestamp(cached[1]) > _SPECS_MAX_AGE:
                raise
            try:
                await asyncio.to_thread(_specs_retry, device_id)
            except Exception:
                logger.warning('Não consegui salvar o retry da ficha do GSMArena.')
            return cached[0]
        raise
    try:
        await asyncio.to_thread(_specs_put, device_id, result)
    except Exception:
        logger.warning('Não consegui salvar a ficha do GSMArena no cache.')
    return result


async def _fetch_device_page(device_id):
    page_html = await _get(DEVICE_URL % device_id)
    return await asyncio.to_thread(_parse_device_page, page_html, device_id)


def _parse_device_page(page_html, device_id):
    doc = BeautifulSoup(page_html, "html.parser")
    h1 = doc.find("h1")
    if not h1 or not doc.select_one('#specs-list table'):
        raise GSMArenaUnavailable('⏳ O GSMArena não disponibilizou a ficha técnica. Tente novamente mais tarde.')
    img = doc.select_one(".specs-cp-pic-rating a img")
    details = {}
    for table in doc.select("#specs-list table"):
        th = table.find("th")
        cat = th.get_text(strip=True)[:100] if th else ""
        if not cat:
            continue
        specs = []
        for tr in table.find_all("tr"):
            ttl = tr.find("td", class_="ttl")
            nfo = tr.find("td", class_="nfo")
            if ttl and nfo:
                t = ttl.get_text(" ", strip=True)[:100]
                n = nfo.get_text(" ", strip=True)[:2000]
                if t and n:
                    specs.append((t, n))
        if specs:
            existentes = details.setdefault(cat, [])
            for spec in specs:
                if spec not in existentes:
                    existentes.append(spec)
    return {
        "name": (h1.get_text(strip=True)[:300] if h1 else device_id),
        "url": BASE % (DEVICE_URL % device_id),
        "image": (img.get("src", "")[:1000] if img and img.get("src") else ""),
        "details": details,
    }


def _spec(details, category, attrs=()):
    if not isinstance(details, dict):
        return ""
    specs = details.get(category)
    if not isinstance(specs, (list, tuple)):
        return ""
    values = []
    for spec in specs:
        if not isinstance(spec, (list, tuple)) or len(spec) != 2:
            continue
        key, value = spec
        if attrs and key not in attrs:
            continue
        if isinstance(value, str) and value:
            values.append(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            values.append(str(value))
    return "\n".join(values)


LABELS = (
    ("Status", ("Launch", ("Status",))),
    ("Tela", ("Display", ("Type", "Size", "Resolution"))),
    ("Chipset", ("Platform", ("Chipset", "CPU", "GPU"))),
    ("Câmera traseira", ("Main Camera", ())),
    ("Câmera frontal", ("Selfie camera", ())),
    ("Memória", ("Memory", ("Internal",))),
    ("Bateria", ("Battery", ("Type",))),
    ("Carregamento", ("Battery", ("Charging",))),
    ("Rede", ("Network", ("Technology",))),
    ("Dimensões", ("Body", ("Dimensions",))),
    ("Peso", ("Body", ("Weight",))),
    ("P2", ("Sound", ("3.5mm jack",))),
    ("USB", ("Comms", ("USB",))),
    ("Sensores", ("Features", ("Sensors",))),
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


def _valid_url(value):
    return isinstance(value, str) and len(value) <= 1000 \
        and re.match(r'https?://[^\s"\'<>]+$', value) is not None


def format_specs(dev):
    if not isinstance(dev, dict):
        dev = {}
    parts = []
    if _valid_url(dev.get("image")):
        imagem = f'<a href="{html.escape(dev["image"], quote=True)}">\u2000</a>'
        if len(imagem) <= 1000:
            parts.append(imagem)
    raw_name = dev.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() \
        else "Aparelho"
    if _valid_url(dev.get("url")) and len(html.escape(dev["url"], quote=True)) <= 1000:
        parts.append(f'<a href="{html.escape(dev["url"], quote=True)}"><b>'
                     f'{_escape_limited(name, 300)}</b></a>\n')
    else:
        parts.append(f'<b>{_escape_limited(name, 300)}</b>\n')
    fields = []
    for label, (cat, attrs) in LABELS:
        value = _spec(dev.get("details"), cat, attrs).strip()
        if value and value != "-":
            fields.append((label, value))
    for index, (label, value) in enumerate(fields):
        prefix, suffix = f"<b>{label}:</b> <i>", "</i>\n"
        remaining = 4000 - len("\n".join(parts)) - 1 - len(prefix) - len(suffix)
        reserve = sum(min(len(html.escape(later)) + len(later_label) + 24, 180)
                      for later_label, later in fields[index + 1:])
        allowed = min(600, remaining - reserve)
        if allowed < 3:
            continue
        if len(html.escape(value)) > allowed and allowed < 80:
            continue
        parts.append(prefix + _escape_limited(value, allowed) + suffix)
    return "\n".join(parts).strip()


def _labels(results):
    words = [d["name"].split() for d in results]
    if not words:
        return []
    counts = {}
    for word_list in words:
        if word_list:
            counts[word_list[0]] = counts.get(word_list[0], 0) + 1
    majority = max(counts, key=counts.get) if counts else None
    group = [word_list for word_list in words
             if word_list and word_list[0] == majority]
    if len(group) <= len(words) / 2:
        group = words
    common = 0
    for parts in zip(*group, strict=False):
        if len(set(parts)) > 1:
            break
        common += 1
    strip = max(0, min(common, min(len(w) for w in group) - 2))
    while strip > 0 and max(len(" ".join(w[strip - 1:])) for w in group) <= 18:
        strip -= 1
    labels = []
    seen = {}
    for word_list in words:
        item_strip = strip if word_list in group else 0
        label = " ".join(word_list[item_strip:])[:30] or "Aparelho"
        if label in seen:
            seen[label] += 1
            suffix = f" ({seen[label]})"
            label = label[:30 - len(suffix)].rstrip() + suffix
            while label in seen:
                seen[label] = seen.get(label, 1) + 1
                suffix = f" ({seen[label]})"
                label = label[:30 - len(suffix)].rstrip() + suffix
        seen[label] = seen.get(label, 1)
        labels.append(label)
    return labels


def _keyboard(results, owner, sid, page):
    total = len(results)
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = min(max(1, page), pages)
    labels = _labels(results[(page - 1) * PER_PAGE:page * PER_PAGE])
    rows, row = [], []

    for i, label in enumerate(labels):
        idx = (page - 1) * PER_PAGE + i
        row.append(InlineKeyboardButton(label,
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


def _prune_cooldown(now):
    for uid in [uid for uid, ts in _ultima_busca.items()
                if not _is_number(ts) or ts > now + 60 or now - ts >= 5]:
        _ultima_busca.pop(uid, None)
    while len(_ultima_busca) >= 500:
        oldest = min(_ultima_busca, key=lambda uid: _ultima_busca[uid])
        _ultima_busca.pop(oldest, None)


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
    agora = time.time()
    if agora - _ultima_busca.get(uid, 0) < 5:
        await update.message.reply_text("⏳ Aguarde alguns segundos entre buscas.")
        return
    if len(_inflight) >= 4:
        await update.message.reply_text("⏳ Estou consultando outros aparelhos. Tente novamente em instantes.")
        return
    _inflight.add(uid)
    _prune_cooldown(agora)
    _ultima_busca[uid] = agora
    try:
        await _show_search(update, query)
    finally:
        _inflight.discard(uid)


def _gpu_keyboard(item):
    if not item.get("url"):
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Ver ficha no TechPowerUp", url=item["url"])]])


async def _show_search(update, query):
    status = await update.message.reply_text("🔍 Buscando no GSMArena...")
    gsm_error = None
    deadline = time.monotonic() + _SEARCH_DEADLINE_SECONDS
    try:
        results = await search_device(query, deadline=deadline)
    except GSMArenaUnavailable as error:
        logger.warning('GSMArena indisponível: %s', error)
        results = []
        gsm_error = str(error)
    except Exception as e:
        logger.exception("Falha na busca de celular")
        results = []
        gsm_error = "⏳ GSMArena limitou as buscas (429). Tente novamente em alguns minutos." \
            if "ratelimit" in str(e) else f"❌ Erro ao buscar: {str(e)[:150]}"
        if not is_gpu_query(query):
            await status.edit_text(gsm_error)
            return
    if not results:
        if is_gpu_query(query):
            await status.edit_text("🔍 Buscando no TechPowerUp...")
        try:
            results = await search_gpu(query, deadline=deadline)
        except GPUUnavailable as error:
            logger.warning('TechPowerUp indisponível: %s', error)
            if gsm_error:
                await status.edit_text(f'{gsm_error}\n{error}')
            else:
                await status.edit_text(str(error))
            return
        except Exception:
            logger.exception("Falha na busca de placa de vídeo")
            results = []
    if not results:
        if gsm_error:
            await status.edit_text(gsm_error)
            return
        await status.edit_text(f"❌ Nada encontrado para \"{query}\".")
        return
    if len(results) == 1:
        item = results[0]
        if item.get('gpu'):
            try:
                details = await asyncio.wait_for(
                    fetch_gpu_details(item.get("url")),
                    max(0.01, deadline - time.monotonic()))
            except (TimeoutError, asyncio.TimeoutError):
                logger.warning('Detalhes da placa demoraram demais.')
                details = {}
            await status.edit_text(format_gpu(item, details), parse_mode='HTML',
                                   disable_web_page_preview=False,
                                   reply_markup=_gpu_keyboard(item))
            return
        try:
            dev = await asyncio.wait_for(
                fetch_device(results[0]["id"]),
                max(0.01, deadline - time.monotonic()))
            text = format_specs(dev)
            warning = getattr(results, 'warning', None)
            if warning:
                text = f'{warning}\n{text}'
            await status.edit_text(text, parse_mode='HTML',
                                   disable_web_page_preview=False)
        except (TimeoutError, asyncio.TimeoutError):
            await status.edit_text('⏳ A ficha demorou demais. Tente novamente.')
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

    kind = 'placas' if results[0].get('gpu') else 'aparelhos'
    icon = '🎮' if results[0].get('gpu') else '📱'
    if getattr(results, 'truncated', False):
        header = f'{icon} {_MAX_RESULTS}+ {kind} para "{query}" — refine a busca:'
    else:
        header = f'{icon} {len(results)} {kind} para "{query}":'
    warning = getattr(results, 'warning', None)
    if warning:
        header = f'{header}\n{warning}'
    await status.edit_text(header, reply_markup=kb)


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
            item = entry["results"][idx]
            if item.get('gpu'):
                if _searches.get(sid) is not entry:
                    return  # Fechar durante a consulta não pode recriar o painel.
                try:
                    details = await asyncio.wait_for(
                        fetch_gpu_details(item.get("url")),
                        _SEARCH_DEADLINE_SECONDS)
                except (TimeoutError, asyncio.TimeoutError):
                    logger.warning('Detalhes da placa demoraram demais.')
                    details = {}
                if _searches.get(sid) is not entry:
                    return  # Fechar durante a consulta não pode recriar o painel.
                await query.edit_message_text(format_gpu(item, details), parse_mode='HTML',
                                              reply_markup=_gpu_keyboard(item))
            else:
                dev = await asyncio.wait_for(fetch_device(dev_id),
                                             _SEARCH_DEADLINE_SECONDS)
                if _searches.get(sid) is not entry:
                    return  # Fechar durante a consulta não pode recriar o painel.
                text = format_specs(dev)
                warning = getattr(entry["results"], 'warning', None)
                if warning:
                    text = f'{warning}\n{text}'
                await query.edit_message_text(text, parse_mode='HTML')
        except Exception as e:
            if isinstance(e, (TimeoutError, asyncio.TimeoutError)):
                text = '⏳ A ficha demorou demais. Tente novamente.'
            elif isinstance(e, GSMArenaUnavailable):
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
