"""Busca de livros e envio de arquivos disponibilizados pelos catálogos."""
import asyncio
import csv
import html
import io
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
import unicodedata
from urllib.parse import urljoin, urlparse, urlunparse
import uuid
import zipfile

import httpx
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup, InputFile
from telegram.error import BadRequest, TelegramError

from media.downloader import _TMP_BASE, send_with_retry
from media.fastpath import get_cached_kind, set_cached

logger = logging.getLogger(__name__)
CATALOG = 'https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv'
MAX_BYTES = 32 * 1024 * 1024
HEADERS = {'User-Agent': 'MonkeyDhBot/1.0 (https://github.com/SHANDZIN/monkeydhbot)'}
_sessions = {}
_busy = set()
_recent = {}
_catalog_lock = asyncio.Lock()
_library_lock = asyncio.Lock()
_library_next = 0.0
_google_until = 0.0
_catalog = ([], 0.0)
_queries = {}


def _clean(value, limit=180):
    return ' '.join(str(value or '').split())[:limit]


def _norm(value):
    return ''.join(c for c in unicodedata.normalize('NFKD', value.lower()) if not unicodedata.combining(c))


def _score(query, book):
    stop = {'a', 'o', 'as', 'os', 'de', 'do', 'da', 'dos', 'das', 'e', 'em', 'um', 'uma', 'livro', 'livros', 'pdf', 'epub'}
    terms = set(re.findall(r'\w+', _norm(query))) - stop
    words = set(re.findall(r'\w+', _norm(book['title'] + ' ' + book['author'])))
    if not terms or any(t.isdigit() and t not in words for t in terms):
        return 0
    return len(terms & words) / len(terms)


def _rank(query, book):
    words = set(re.findall(r'\w+', _norm(book['title'])))
    terms = set(re.findall(r'\w+', _norm(query)))
    precision = len(terms & words) / max(1, len(words))
    return _score(query, book), precision, bool(book['formats']), book['language'] == 'pt'


def _allowed_url(value, *, download=False):
    if not isinstance(value, str):
        return ''
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or '').lower()
        allowed = (host in ('www.gutenberg.org', 'gutenberg.org', 'books.google.com', 'books.google.com.br',
                            'books.googleusercontent.com') or host.endswith('.googleusercontent.com'))
        if not download:
            allowed = allowed or host in ('openlibrary.org', 'www.openlibrary.org')
        if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password or parsed.port not in (None, 443):
            return ''
        if not allowed:
            return ''
        return urlunparse(parsed._replace(scheme='https'))
    except ValueError:
        return ''


async def _read(client, url, limit, params=None):
    for _ in range(5):
        if not _allowed_url(url, download=True) and url not in (CATALOG, 'https://openlibrary.org/search.json',
                                                              'https://www.googleapis.com/books/v1/volumes'):
            raise ValueError('Endereço de livro inválido')
        async with client.stream('GET', url, params=params, follow_redirects=False) as response:
            if response.is_redirect:
                target = _allowed_url(urljoin(str(response.url), response.headers.get('location', '')), download=True)
                if not target:
                    raise ValueError('Redirecionamento de livro inválido')
                url, params = target, None
                continue
            response.raise_for_status()
            if int(response.headers.get('content-length') or 0) > limit:
                raise ValueError('Arquivo excede o limite de 32 MB')
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise ValueError('Arquivo excede o limite permitido')
                chunks.append(chunk)
            return b''.join(chunks)
    raise ValueError('Redirecionamentos demais')


def _parse_catalog(raw):
    books = []
    for row in csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))):
        ident = row.get('Text#', '')
        if row.get('Type') != 'Text' or 'pt' not in re.split(r'[;,]\s*', row.get('Language', '')) or not ident.isdigit():
            continue
        books.append(dict(title=_clean(row.get('Title')), author=_clean(row.get('Authors')), language='pt',
                          source='Project Gutenberg', page=f'https://www.gutenberg.org/ebooks/{ident}',
                          formats={'epub': f'https://www.gutenberg.org/cache/epub/{ident}/pg{ident}-images-3.epub'}))
    return books


async def _gutenberg(client, query):
    global _catalog
    async with _catalog_lock:
        if time.monotonic() >= _catalog[1]:
            stored = await asyncio.to_thread(get_cached_kind, CATALOG, 'book_catalog')
            try:
                books = json.loads(stored) if stored else None
            except (ValueError, TypeError):
                books = None
            if not isinstance(books, list) or not books:
                raw = await _read(client, CATALOG, MAX_BYTES)
                books = await asyncio.to_thread(_parse_catalog, raw)
                if not books:
                    raise ValueError('Catálogo vazio')
                await asyncio.to_thread(set_cached, CATALOG, json.dumps(books), 'book_catalog')
            _catalog = (books, time.monotonic() + 3600)
        return [book for book in _catalog[0] if _score(query, book) >= 0.65]


async def _openlibrary(client, query):
    global _library_next
    # Uma consulta por segundo, inclusive entre buscas de usuários diferentes.
    async with _library_lock:
        await asyncio.sleep(max(0, _library_next - time.monotonic()))
        _library_next = time.monotonic() + 1.1
        raw = await _read(client, 'https://openlibrary.org/search.json', 2 * 1024 * 1024,
                          {'q': query, 'limit': 12, 'lang': 'pt',
                           'fields': 'key,title,author_name,language,ebook_access'})
    books = []
    for row in json.loads(raw).get('docs', []):
        key = row.get('key', '')
        if not re.fullmatch(r'/works/OL\d+W', key):
            continue
        languages = row.get('language') or []
        books.append(dict(title=_clean(row.get('title')), author=_clean(', '.join(row.get('author_name') or [])),
                          language='pt' if 'por' in languages else _clean(', '.join(languages[:3]), 25),
                          source='Open Library', page='https://openlibrary.org' + key, formats={}))
    return books


async def _google(client, query):
    global _google_until
    if time.monotonic() < _google_until:
        return []
    params = {'q': query, 'maxResults': 10, 'langRestrict': 'pt', 'printType': 'books', 'country': 'BR'}
    if key := (os.getenv('GOOGLE_BOOKS_API_KEY') or '').strip():
        params['key'] = key
    try:
        raw = await _read(client, 'https://www.googleapis.com/books/v1/volumes', 2 * 1024 * 1024, params)
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (403, 429):
            _google_until = time.monotonic() + 600
        raise
    books = []
    for row in json.loads(raw).get('items', []):
        info, access = row.get('volumeInfo') or {}, row.get('accessInfo') or {}
        formats = {}
        # isAvailable também pode indicar uma edição paga; não basta para liberar o envio.
        if (access.get('publicDomain') is True or access.get('accessViewStatus') == 'FULL_PUBLIC_DOMAIN') and not (
                access.get('downloadAccess') or {}).get('restricted'):
            for fmt in ('pdf', 'epub'):
                entry = access.get(fmt) or {}
                direct = _allowed_url(entry.get('downloadLink'), download=True)
                if entry.get('isAvailable') and direct:
                    formats[fmt] = direct
        page = _allowed_url(info.get('previewLink') or info.get('infoLink'))
        if page:
            books.append(dict(title=_clean(info.get('title')), author=_clean(', '.join(info.get('authors') or [])),
                              language=_clean(info.get('language'), 25), source='Google Livros', page=page, formats=formats))
    return books


async def search_books(query):
    query = _clean(query, 160)
    cached = _queries.get(_norm(query))
    if cached and time.monotonic() < cached[0]:
        return cached[1], cached[2]
    async def fetch(source, client):
        try:
            return await asyncio.wait_for(source(client, query), 20), False
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, asyncio.TimeoutError):
            logger.warning('livro: fonte %s indisponível', source.__name__)
            return [], True
    async with httpx.AsyncClient(timeout=httpx.Timeout(12, connect=5), headers=HEADERS) as client:
        results = await asyncio.gather(*(fetch(source, client) for source in (_gutenberg, _openlibrary, _google)))
    merged = {}
    for books, _ in results:
        for book in books:
            if _score(query, book) < 0.65:
                continue
            key = (_norm(book['title']), _norm(book['author']))
            if key not in merged or len(book['formats']) > len(merged[key]['formats']):
                merged[key] = book
    books = sorted(merged.values(), key=lambda b: _rank(query, b), reverse=True)[:8]
    failed = any(failure for _, failure in results) or time.monotonic() < _google_until
    if books or not failed:
        _queries[_norm(query)] = (time.monotonic() + 600, books, failed)
        while len(_queries) > 100:
            _queries.pop(next(iter(_queries)))
    return books, failed


def _sweep():
    now = time.monotonic()
    for sid in [sid for sid, s in _sessions.items() if now - s['ts'] > 900]:
        _sessions.pop(sid, None)
    while len(_sessions) > 200:
        _sessions.pop(next(iter(_sessions)))
    for uid in [uid for uid, ts in _recent.items() if now - ts > 600]:
        _recent.pop(uid, None)


def _list(sid, session):
    rows, lines = [], ['📚 <b>Livros encontrados</b>\n']
    for i, book in enumerate(session['books']):
        availability = ' / '.join(fmt.upper() for fmt in book['formats']) or 'Consulta / amostra'
        lines.append(f"<b>{i + 1}. {html.escape(book['title'][:100])}</b>\n"
                     f"{html.escape(book['author'][:100] or 'Autor não informado')} • {html.escape(availability)}\n")
        rows.append([Button(f"{i + 1}. {book['title'][:45]}", callback_data=f'bk:{sid}:view:{i}')])
    if session['failed']:
        lines.append('Algumas fontes estão indisponíveis; estes são os resultados encontrados.')
    rows.append([Button('❌ Fechar', callback_data=f'bk:{sid}:close')])
    return '\n'.join(lines), InlineKeyboardMarkup(rows)


def _detail(sid, session, index):
    book = session['books'][index]
    rows = [[Button(f'⬇️ {fmt.upper()}', callback_data=f'bk:{sid}:{fmt}:{index}') for fmt in book['formats']]]
    rows = [row for row in rows if row]
    rows.append([Button('🔗 Ver na fonte', url=book['page'])])
    rows.append([Button('🔙 Voltar', callback_data=f'bk:{sid}:back'), Button('❌ Fechar', callback_data=f'bk:{sid}:close')])
    available = 'Escolha o formato para receber o arquivo.' if book['formats'] else 'Sem arquivo gratuito disponível nas fontes consultadas. Veja a edição e as opções de leitura na fonte.'
    text = (f"📖 <b>{html.escape(book['title'])}</b>\n👤 {html.escape(book['author'] or 'Autor não informado')}\n"
            f"🌐 {html.escape(book['language'] or 'Idioma não informado')} • {html.escape(book['source'])}\n\n{available}")
    return text, InlineKeyboardMarkup(rows)


async def cmd_livro(update, context):
    if not update.message or not update.effective_user:
        return
    query = ' '.join(context.args or []).strip()
    if not 2 <= len(query) <= 160:
        await update.message.reply_text('📚 Use /livro título ou autor (até 160 caracteres).\nEx.: /livro Dom Casmurro')
        return
    _sweep()
    uid = update.effective_user.id
    if uid in _busy or len(_busy) >= 4:
        await update.message.reply_text('⏳ Há buscas ou downloads em andamento. Aguarde um pouco.')
        return
    if time.monotonic() - _recent.get(uid, -100) < 10:
        await update.message.reply_text('⏳ Aguarde alguns segundos antes de outra busca.')
        return
    _busy.add(uid)
    _recent[uid] = time.monotonic()
    try:
        message = await update.message.reply_text('📚 Buscando livros…')
        books, failed = await search_books(query)
        if not books:
            await message.edit_text('📚 Não encontrei o título nas fontes disponíveis. Algumas fontes estão fora do ar; tente novamente mais tarde.' if failed else
                                    '📚 Não encontrei esse título ou autor. Tente outro nome.')
            return
        sid = uuid.uuid4().hex[:12]
        session = dict(uid=uid, chat=message.chat_id, message=message.message_id, ts=time.monotonic(), books=books, failed=failed)
        _sessions[sid] = session
        _sweep()
        try:
            text, keyboard = _list(sid, session)
            await message.edit_text(text, parse_mode='HTML', reply_markup=keyboard, disable_web_page_preview=True)
        except BaseException:
            _sessions.pop(sid, None)
            raise
    finally:
        _busy.discard(uid)


def _validate_file(path, fmt):
    with open(path, 'rb') as source:
        magic = source.read(1024)
    if fmt == 'pdf':
        if not magic.lstrip().startswith(b'%PDF-'):
            raise ValueError('A fonte não retornou um PDF válido')
    else:
        try:
            with zipfile.ZipFile(path) as archive:
                entry = archive.getinfo('mimetype')
                if entry.file_size > 100 or archive.read(entry) != b'application/epub+zip':
                    raise ValueError('EPUB inválido')
        except (zipfile.BadZipFile, KeyError) as error:
            raise ValueError('A fonte não retornou um EPUB válido') from error


async def _send_book(bot, session, book, fmt):
    url = _allowed_url(book['formats'].get(fmt), download=True)
    if not url:
        raise ValueError('Arquivo indisponível')
    cache_kind = f'book_{fmt}'
    caption = f"📖 <b>{html.escape(book['title'])}</b>\n👤 {html.escape(book['author'])}\n🔗 <a href=\"{html.escape(book['page'], quote=True)}\">{html.escape(book['source'])}</a>"
    cached = await asyncio.to_thread(get_cached_kind, url, cache_kind)
    if cached:
        try:
            await send_with_retry(lambda: bot.send_document(chat_id=session['chat'], document=cached, caption=caption,
                                                            parse_mode='HTML'), session['chat'], 'reenvio livro')
            return
        except BadRequest:
            pass
    with tempfile.TemporaryDirectory(prefix='bot-download-book-', dir=_TMP_BASE) as directory:
        path = Path(directory, 'book.' + fmt)
        async with httpx.AsyncClient(timeout=30, headers=HEADERS) as client:
            raw = await _read(client, url, MAX_BYTES)
        await asyncio.to_thread(path.write_bytes, raw)
        del raw
        await asyncio.to_thread(_validate_file, path, fmt)
        filename = re.sub(r'[^\w .-]', '', book['title'])[:100].strip(' .') or 'livro'
        async def send():
            with path.open('rb') as source:
                return await bot.send_document(chat_id=session['chat'], caption=caption, parse_mode='HTML',
                                               document=InputFile(source, filename=filename + '.' + fmt, read_file_handle=False),
                                               read_timeout=120, write_timeout=120)
        message = await send_with_retry(send, session['chat'], 'envio livro')
        if message.document:
            await asyncio.to_thread(set_cached, url, message.document.file_id, cache_kind)


async def books_callback(update, context):
    query = update.callback_query
    if not query or not query.message:
        return
    parts = (query.data or '').split(':')
    if len(parts) not in (3, 4):
        await query.answer('Botão inválido.')
        return
    _, sid, action = parts[:3]
    _sweep()
    session = _sessions.get(sid)
    if not session or (query.message.chat_id, query.message.message_id) != (session['chat'], session['message']):
        await query.answer('Busca expirada. Envie /livro novamente.', show_alert=True)
        return
    if query.from_user.id != session['uid']:
        await query.answer('Só quem fez a busca pode usar este painel.', show_alert=True)
        return
    uid = session['uid']
    if uid in _busy:
        await query.answer('⏳ Aguarde o download atual.')
        return
    if action == 'close':
        _sessions.pop(sid, None)
        await query.answer()
        await query.message.delete()
        return
    if action == 'back':
        text, keyboard = _list(sid, session)
    else:
        try:
            index = int(parts[3])
            if not 0 <= index < len(session['books']):
                raise ValueError
        except (ValueError, IndexError):
            await query.answer('Livro inválido.')
            return
        book = session['books'][index]
        if action in ('pdf', 'epub') and action in book['formats']:
            if len(_busy) >= 4:
                await query.answer('⏳ Downloads ocupados. Tente em instantes.')
                return
            _busy.add(uid)
            try:
                await query.answer('⬇️ Preparando o livro…')
                await asyncio.wait_for(_send_book(context.bot, session, book, action), 180)
            except (httpx.HTTPError, ValueError, OSError, TelegramError, asyncio.TimeoutError):
                logger.exception('livro: falha ao enviar arquivo | fonte=%s', book['source'])
                await context.bot.send_message(chat_id=session['chat'], text='❌ Não consegui enviar o arquivo. Tente novamente ou consulte o link da fonte.')
            finally:
                _busy.discard(uid)
            return
        if action != 'view':
            await query.answer('Formato indisponível.')
            return
        text, keyboard = _detail(sid, session, index)
    await query.answer()
    try:
        await query.edit_message_text(text, parse_mode='HTML', reply_markup=keyboard, disable_web_page_preview=True)
    except BadRequest as error:
        if 'message is not modified' not in str(error).lower():
            raise
