"""Busca de placas de vídeo no TechPowerUp (banco de dados de GPUs)."""
import asyncio
import html
import json
import logging
import re
import time
import unicodedata

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

AJAX_URL = "https://www.techpowerup.com/gpu-specs/?ajax=1&mfgr=%s"
TPU_URL = "https://www.techpowerup.com%s"
HF_DATASET_URL = "https://huggingface.co/datasets/Jr23xd23/gpu-database/resolve/main/data/all-gpus.json"

HEADERS = {
    "accept-language": "en-US,en;q=0.9",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "referer": "https://www.techpowerup.com/gpu-specs/",
}

_MAKERS = {
    "nvidia": "NVIDIA",
    "amd": "AMD",
    "intel": "Intel",
    "rtx": "NVIDIA",
    "gtx": "NVIDIA",
    "geforce": "NVIDIA",
    "quadro": "NVIDIA",
    "tesla": "NVIDIA",
    "titan": "NVIDIA",
    "rx": "AMD",
    "radeon": "AMD",
    "arc": "Intel",
}

_GPU_MAX_PAGES = 30
_GPU_BATCH = 4
_SEARCH_DEADLINE_SECONDS = 30
_MAX_RESULTS = 90
_MAX_BODY_BYTES = 5_000_000
_DATASET_MAX_BODY_BYTES = 20_000_000
_DATASET = None
_DATASET_AT = 0
_DATASET_RETRY_AT = 0
_DATASET_TTL = 7 * 86400
_DATASET_RETRY_DELAY = 300
_DATASET_LOCK = asyncio.Lock()
_DATASET_TASK = None
_DETAIL_CACHE = {}
_DETAIL_INFLIGHT = {}
_DETAIL_TTL = 7 * 86400
_DETAIL_EMPTY_TTL = 60
_DETAIL_PARTIAL_TTL = 86400


class GPUUnavailable(RuntimeError):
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
    query_words = [word for word in _word_list(query)
                   if word not in ('nvidia', 'amd', 'intel')]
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


def _detect_makers(terms):
    makers = []
    for word, maker in _MAKERS.items():
        if word in terms and maker not in makers:
            makers.append(maker)
    return makers


def _detect_maker(terms):
    makers = _detect_makers(terms)
    return makers[0] if len(makers) == 1 else None


def is_gpu_query(query):
    return bool(_detect_makers(_terms(query)))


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
                logger.warning('Não consegui fechar o cliente HTTP anterior do TechPowerUp.')
        return _client


async def _read_limited(client, url, cap):
    async with client.stream('GET', url) as r:
        if r.status_code in (403, 429):
            raise GPUUnavailable('⏳ O TechPowerUp bloqueou a consulta. Tente novamente mais tarde.')
        r.raise_for_status()
        body = bytearray()
        async for chunk in r.aiter_bytes():
            body.extend(chunk)
            if len(body) > cap:
                raise GPUUnavailable('⏳ O TechPowerUp retornou uma resposta grande demais. Tente novamente mais tarde.')
        return bytes(body).decode(r.encoding or 'utf-8', errors='replace')


async def _gpu_get(maker, page):
    url = AJAX_URL % maker
    if page > 1:
        url += "&p=%d" % page
    client = await _shared_client()
    text = await _read_limited(client, url, _MAX_BODY_BYTES)
    try:
        data = json.loads(text)
    except ValueError:
        raise GPUUnavailable('⏳ O TechPowerUp não retornou a lista de placas. Tente novamente mais tarde.') from None
    if not isinstance(data, dict) or not isinstance(data.get('list'), str):
        raise GPUUnavailable('⏳ O TechPowerUp não retornou a lista de placas. Tente novamente mais tarde.')
    return data['list']


async def _gpu_page_html(maker, page):
    try:
        return await _gpu_get(maker, page)
    except GPUUnavailable:
        raise
    except Exception as e:
        logger.warning('Página de placas indisponível: %s', e)
        return None


def _parse_gpu_rows(html_text, terms):
    terms = set().union(*(set(_word_list(term)) for term in terms)) if terms else set()
    doc = BeautifulSoup(html_text, "html.parser")
    found = []
    total = 0
    for tr in doc.find_all("tr"):
        name_cell = tr.find("div", class_="item-name")
        if not name_cell:
            continue
        link = name_cell.find("a", href=True)
        if not link:
            continue
        name = link.get_text(" ", strip=True)[:160]
        if not name:
            continue
        total += 1
        if terms <= _words(name):
            img = tr.find("img")
            title = name_cell.find_parent("td")
            released = title.find("div", class_="item-released") if title else None
            chip = title.find("div", class_="item-chip") if title else None
            values = [td.get_text(" ", strip=True)[:200]
                      for td in tr.find_all("td")
                      if not td.find("div", class_="item-name")]
            values = (values + [""] * 5)[:5]
            href = link["href"].split('?', 1)[0].split('#', 1)[0]
            found.append({
                "id": href.rsplit("/", 1)[-1],
                "name": name,
                "image": (img["src"][:1000] if img and img.get("src") else ""),
                "url": (TPU_URL % href)[:1000],
                "released": released.get_text(" ", strip=True)[:100] if released else "",
                "chip": chip.get_text(" ", strip=True)[:100] if chip else "",
                "bus": values[0],
                "memory": values[1],
                "gpu_clock": values[2],
                "memory_clock": values[3],
                "shaders": values[4],
                "gpu": True,
            })
    return found, total


def _dedupe_key(gpu):
    if gpu.get('id'):
        return gpu['id']
    return '|'.join(str(gpu.get(key) or '') for key in
                    ('url', 'name', 'released', 'chip'))


async def search_gpu(query, deadline=None):
    terms = _terms(query)
    if not terms:
        return []
    makers = _detect_makers(terms)
    if not makers:
        return []
    if deadline is None:
        deadline = time.monotonic() + _SEARCH_DEADLINE_SECONDS
    out = []
    seen = set()
    first_error = None
    for maker in makers:
        maker_terms = terms - {'nvidia', 'amd', 'intel'} - {
            word for word, other in _MAKERS.items() if other != maker}
        try:
            found = await _search_gpu_maker(maker, maker_terms, deadline)
        except GPUUnavailable as error:
            if first_error is None:
                first_error = error
            continue
        for gpu in found:
            key = _dedupe_key(gpu)
            if key not in seen:
                seen.add(key)
                out.append(gpu)
        if out:
            break
    if not out and first_error is not None:
        raise first_error
    return _rank(out, query)


async def _search_gpu_maker(maker, terms, deadline):
    out = []
    seen = set()
    page = 1
    failures_all = []
    saw_rows = False
    while page <= _GPU_MAX_PAGES:
        if deadline is not None and time.monotonic() >= deadline:
            if out:
                return out
            raise GPUUnavailable('⏳ A busca demorou demais. Tente novamente.')
        last = min(page + _GPU_BATCH, _GPU_MAX_PAGES + 1)
        try:
            htmls = await asyncio.wait_for(
                asyncio.gather(*[_gpu_page_html(maker, p) for p in range(page, last)],
                               return_exceptions=True),
                max(0.01, deadline - time.monotonic()) if deadline else None)
        except (TimeoutError, asyncio.TimeoutError):
            if out:
                return out
            raise GPUUnavailable('⏳ A busca demorou demais. Tente novamente.') from None
        stop = False
        successes = 0
        failures = []
        for html_text in htmls:
            if html_text is None or isinstance(html_text, Exception):
                failures.append(html_text)
                continue
            found, total = await asyncio.to_thread(_parse_gpu_rows, html_text, terms)
            successes += 1
            if total:
                saw_rows = True
            for gpu in found:
                key = _dedupe_key(gpu)
                if key not in seen:
                    seen.add(key)
                    out.append(gpu)
            if total == 0:
                stop = True
                break
        failures_all.extend(failures)
        blocked = next((f for f in failures if isinstance(f, GPUUnavailable)), None)
        if successes == 0:
            raise blocked or GPUUnavailable(
                '⏳ O TechPowerUp não retornou a lista de placas. Tente novamente mais tarde.')
        if blocked is not None:
            if not out:
                raise blocked
            break
        if stop:
            break
        page = last
    if not saw_rows and not out:
        raise GPUUnavailable(
            '⏳ O TechPowerUp não retornou a lista de placas. Tente novamente mais tarde.')
    if not out and failures_all:
        raise GPUUnavailable(
            '⏳ O TechPowerUp não retornou a lista de placas. Tente novamente mais tarde.')
    return out


def _parse_gpu_details(html_text):
    doc = BeautifulSoup(html_text, "html.parser")
    details = {}
    for dl in doc.find_all("dl"):
        for dt in dl.find_all("dt"):
            label = dt.get_text(" ", strip=True).rstrip(":").strip().lower()
            if label not in ("tdp", "suggested psu"):
                continue
            dd = dt.find_next("dd")
            if not dd:
                continue
            value = dd.get_text(" ", strip=True)
            if not value or value == "-":
                continue
            match = re.fullmatch(r'([0-9]+(?:[.,][0-9]+)?)\s*W', value, re.I)
            if match:
                watts = round(float(match.group(1).replace(',', '.')))
                if watts <= 0:
                    continue
                value = f'{watts} W'
            details["tdp" if label == "tdp" else "psu"] = value[:100]
    return details


def _build_dataset_index(rows):
    index = {}
    for row in rows:
        url = row.get("url") if isinstance(row, dict) else None
        if not isinstance(url, str) or not url:
            continue
        details = {}
        for key, field in (("tdp", "tdp"), ("psu", "suggestedPSU")):
            value = row.get(field)
            if value is None or isinstance(value, bool):
                continue
            try:
                watts = round(float(value))
            except (TypeError, ValueError, OverflowError):
                continue
            if watts <= 0 or watts > 100000:
                continue
            details[key] = f"{watts} W"
        if details:
            index[url] = details
    return index


async def _load_dataset(deadline=None):
    global _DATASET_TASK
    now = time.time()
    if _DATASET is not None and (now - _sane_timestamp(_DATASET_AT) < _DATASET_TTL
                                  and _sane_timestamp(_DATASET_AT)
                                  or now < _sane_timestamp(_DATASET_RETRY_AT)):
        return _DATASET
    loop = asyncio.get_running_loop()
    task = _DATASET_TASK
    if task is None or task.done() or task.get_loop() is not loop:
        task = asyncio.create_task(_load_dataset_once())
        _DATASET_TASK = task
        task.add_done_callback(_dataset_done)
    try:
        if deadline is None:
            return await asyncio.shield(task)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return await asyncio.wait_for(asyncio.shield(task), remaining)
    except (TimeoutError, asyncio.TimeoutError):
        logger.warning('Base de placas demorou demais; seguindo sem TDP/fonte.')
        return _DATASET if _DATASET is not None else {}
    except Exception as error:
        logger.warning('Base de placas indisponível: %s', error)
        return _DATASET if _DATASET is not None else {}


def _dataset_done(done):
    global _DATASET_TASK
    if _DATASET_TASK is done:
        _DATASET_TASK = None
    if not done.cancelled():
        done.exception()


async def _load_dataset_once():
    global _DATASET, _DATASET_AT, _DATASET_RETRY_AT
    now = time.time()
    if _DATASET is not None and (_sane_timestamp(_DATASET_AT)
                                  and now - _sane_timestamp(_DATASET_AT) < _DATASET_TTL
                                  or now < _sane_timestamp(_DATASET_RETRY_AT)):
        return _DATASET
    async with _DATASET_LOCK:
        now = time.time()
        if _DATASET is not None and (_sane_timestamp(_DATASET_AT)
                                      and now - _sane_timestamp(_DATASET_AT) < _DATASET_TTL
                                      or now < _sane_timestamp(_DATASET_RETRY_AT)):
            return _DATASET
        try:
            async with httpx.AsyncClient(timeout=30, headers=HEADERS,
                                         follow_redirects=True) as client:
                text = await _read_limited(client, HF_DATASET_URL, _DATASET_MAX_BODY_BYTES)
                rows = await asyncio.to_thread(json.loads, text)
            if not isinstance(rows, list) or not rows:
                raise ValueError("dataset inesperado")
            index = await asyncio.to_thread(_build_dataset_index, rows)
            if not index:
                raise ValueError("dataset vazio")
        except Exception as e:
            logger.warning('Base de placas indisponível: %s', e)
            _DATASET_RETRY_AT = time.time() + _DATASET_RETRY_DELAY
            if _DATASET is None:
                _DATASET = {}
            return _DATASET
        _DATASET = index
        _DATASET_AT = time.time()
        _DATASET_RETRY_AT = 0
        return _DATASET


def _detail_client():
    from curl_cffi.requests import AsyncSession
    return AsyncSession(impersonate="chrome", timeout=10)


def _detail_cache_put(url, details):
    now = time.time()
    if len(_DETAIL_CACHE) >= 500:
        for key in [k for k, (_value, expires) in _DETAIL_CACHE.items() if expires <= now]:
            _DETAIL_CACHE.pop(key, None)
        while len(_DETAIL_CACHE) >= 500:
            _DETAIL_CACHE.pop(next(iter(_DETAIL_CACHE)))
    ttl = _DETAIL_TTL if len(details) >= 2 else _DETAIL_PARTIAL_TTL if details else _DETAIL_EMPTY_TTL
    _DETAIL_CACHE[url] = (dict(details), now + ttl)


def _detail_done(done, key):
    if _DETAIL_INFLIGHT.get(key) is done:
        _DETAIL_INFLIGHT.pop(key, None)
    if not done.cancelled():
        done.exception()


async def fetch_gpu_details(url, deadline=None):
    if not url:
        return {}
    task = _DETAIL_INFLIGHT.get(url)
    if task is not None and (task.done()
                              or task.get_loop() is not asyncio.get_running_loop()):
        _DETAIL_INFLIGHT.pop(url, None)
        task = None
    if task is None:
        task = asyncio.create_task(_fetch_gpu_details_once(url, deadline))
        _DETAIL_INFLIGHT[url] = task
        task.add_done_callback(lambda done, key=url: _detail_done(done, key))
    try:
        if deadline is None:
            return await asyncio.shield(task)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return await asyncio.wait_for(asyncio.shield(task), remaining)
    except (TimeoutError, asyncio.TimeoutError):
        logger.warning('Detalhes da placa demoraram demais; seguindo sem TDP/fonte.')
        return {}
    finally:
        if task.done() and _DETAIL_INFLIGHT.get(url) is task:
            _DETAIL_INFLIGHT.pop(url, None)


async def _fetch_gpu_details_once(url, deadline=None):
    dataset = await _load_dataset(deadline=deadline)
    details = dataset.get(url)
    if details:
        return details
    cached = _DETAIL_CACHE.get(url)
    if cached and time.time() < cached[1] <= time.time() + _DETAIL_TTL + 86400:
        return dict(cached[0])
    details = {}
    try:
        client = _detail_client()
    except Exception as e:
        logger.warning('Detalhes da placa indisponíveis: %s', e)
        _detail_cache_put(url, details)
        return details
    try:
        async with client as session:
            r = await session.get(url, headers=HEADERS, stream=True)
            try:
                if r.status_code in (403, 429):
                    logger.warning('Detalhes da placa bloqueados: HTTP %s', r.status_code)
                else:
                    r.raise_for_status()
                    body = bytearray()
                    async for chunk in r.aiter_content():
                        body.extend(chunk)
                        if len(body) > _MAX_BODY_BYTES:
                            break
                    if len(body) > _MAX_BODY_BYTES:
                        logger.warning('Detalhes da placa grandes demais: mais de %s bytes',
                                       _MAX_BODY_BYTES)
                    else:
                        text = bytes(body).decode(r.encoding or 'utf-8', errors='replace')
                        details = await asyncio.to_thread(_parse_gpu_details, text)
                        if not details:
                            logger.warning('Detalhes da placa vazios: HTTP %s, %s bytes, %s dl',
                                           r.status_code, len(text), text.lower().count('<dl'))
            finally:
                await r.aclose()
    except Exception as e:
        logger.warning('Detalhes da placa indisponíveis: %s', e)
        details = {}
    _detail_cache_put(url, details)
    return details


def _escape_limited(value, limit):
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


def format_gpu(gpu, details=None):
    if not isinstance(gpu, dict):
        gpu = {}
    if not isinstance(details, dict):
        details = {}
    parts = []
    if _valid_url(gpu.get("image")):
        image = f'<a href="{html.escape(gpu["image"], quote=True)}">\u2000</a>'
        if len(image) <= 1000:
            parts.append(image)
    raw_name = gpu.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() \
        else "Placa de vídeo"
    base = len("\n".join(parts)) + (1 if parts else 0)
    bold_limit = min(300, 4096 - base - len('<b></b>') - 1)
    if _valid_url(gpu.get("url")):
        url = html.escape(gpu["url"], quote=True)
        overhead = len(url) + len('<a href=""><b></b></a>\n')
        if base + overhead + 3 <= 4096:
            parts.append(f'<a href="{url}"><b>'
                         f'{_escape_limited(name, min(300, 4096 - base - overhead))}</b></a>\n')
        else:
            parts.append(f'<b>{_escape_limited(name, bold_limit)}</b>\n')
    else:
        parts.append(f'<b>{_escape_limited(name, bold_limit)}</b>\n')
    raw_fields = [(label, gpu.get(key)) for label, key in
                  (("Lançamento", "released"), ("Chip", "chip"), ("Barramento", "bus"),
                   ("Memória", "memory"), ("Clock GPU", "gpu_clock"),
                   ("Clock memória", "memory_clock"), ("Núcleos", "shaders"))]
    raw_fields += [(label, details.get(key)) for label, key in
                   (("Consumo (TDP)", "tdp"), ("Fonte recomendada", "psu"))]
    fields = []
    for label, raw in raw_fields:
        if isinstance(raw, bool) or raw is None:
            continue
        value = raw.strip() if isinstance(raw, str) else str(raw).strip()
        if value and value != "-":
            fields.append((label, value))
    for index, (label, value) in enumerate(fields):
        prefix, suffix = f"<b>{label}:</b> <i>", "</i>\n"
        remaining = 4096 - len("\n".join(parts)) - 1 - len(prefix) - len(suffix)
        reserve = sum(min(len(html.escape(later)) + len(later_label) + 24, 160)
                      for later_label, later in fields[index + 1:])
        allowed = min(500, remaining - reserve)
        if allowed < 3:
            continue
        if len(html.escape(value)) > allowed and allowed < 80:
            continue
        parts.append(prefix + _escape_limited(value, allowed) + suffix)
    return "\n".join(parts).strip()
