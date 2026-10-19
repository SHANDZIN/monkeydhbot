"""Catálogos, arquivos e painéis de livros sem serviços externos."""
import asyncio
import csv
import io
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

import httpx
from telegram.error import BadRequest, NetworkError

from misc import books as bk
from media import fastpath

Client = httpx.AsyncClient
PDF = 'https://books.google.com/books/download/example.pdf'
EPUB = 'https://www.gutenberg.org/cache/epub/55752/pg55752-images-3.epub'


def book(title='Dom Casmurro', formats=None):
    return dict(title=title, author='Machado de Assis', language='pt', source='Project Gutenberg',
                page='https://www.gutenberg.org/ebooks/55752', formats=formats if formats is not None else {'epub': EPUB})


def epub():
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as archive:
        archive.writestr('mimetype', b'application/epub+zip')
    return data.getvalue()


class ParserTests(unittest.TestCase):
    def test_catalog_matches_portuguese_title_and_author(self):
        stream = io.StringIO()
        writer = csv.DictWriter(stream, fieldnames=['Text#', 'Type', 'Title', 'Language', 'Authors'])
        writer.writeheader()
        for ident, language, kind in (('55752', 'pt', 'Text'), ('2', 'en; pt', 'Text'),
                                       ('3', 'en', 'Text'), ('4', 'pt', 'Sound'), ('bad', 'pt', 'Text')):
            writer.writerow(dict(zip(writer.fieldnames, [ident, kind, 'Dom Casmurro', language, 'Machado de Assis'])))
        books = bk._parse_catalog(stream.getvalue().encode())
        self.assertEqual(len(books), 2)
        self.assertEqual(books[0]['formats'], {'epub': EPUB})
        self.assertEqual(bk._score('machado de assis', books[0]), 1)
        self.assertEqual(bk._score('dom casmurro', books[0]), 1)
        self.assertEqual(bk._score('48 leis do poder', books[0]), 0)

    def test_urls_cannot_point_to_private_or_unrelated_sites(self):
        for value in ('http://127.0.0.1/file.pdf', 'https://[::1]/file', 'https://gutenberg.org.evil.org/book.pdf',
                      'https://evil.org/file.pdf', 'https://user:pass@books.google.com/file',
                      'https://books.google.com:8081/file', 'file:///etc/passwd', 'javascript:alert(1)'):
            self.assertEqual(bk._allowed_url(value, download=True), '')
        self.assertTrue(bk._allowed_url(EPUB, download=True))
        self.assertFalse(bk._allowed_url('https://openlibrary.org/works/OL1W', download=True))

    def test_pdf_and_epub_validation_reject_html_login_and_wrong_zip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, 'file')
            for fmt, raw in (('pdf', b'%PDF-1.7\n'), ('epub', epub())):
                path.write_bytes(raw)
                bk._validate_file(path, fmt)
            for fmt in ('pdf', 'epub'):
                path.write_text('<html>Login</html>')
                with self.assertRaises(ValueError):
                    bk._validate_file(path, fmt)
            raw = io.BytesIO()
            with zipfile.ZipFile(raw, 'w') as archive:
                archive.writestr('mimetype', b'a' * 101)
            path.write_bytes(raw.getvalue())
            with self.assertRaises(ValueError):
                bk._validate_file(path, 'epub')

    def test_display_escapes_titles_and_never_offers_paid_download(self):
        s = {'books': [book('<script>& livro', {})], 'failed': False}
        text, keyboard = bk._detail('id', s, 0)
        self.assertIn('&lt;script&gt;', text)
        self.assertNotIn('<script>', text)
        self.assertNotIn('⬇️', ' '.join(b.text for row in keyboard.inline_keyboard for b in row))
        self.assertIn('Download gratuito indisponível', text)

    def test_expired_sessions_and_cooldowns_are_bounded(self):
        now = time.monotonic()
        sessions = {'old': {'ts': now - 901}}
        sessions.update({str(i): {'ts': now} for i in range(220)})
        with patch.object(bk, '_sessions', sessions), patch.object(bk, '_recent', {1: now - 601}):
            bk._sweep()
            self.assertLessEqual(len(bk._sessions), 200)
            self.assertNotIn('old', bk._sessions)
            self.assertEqual(bk._recent, {})


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patches = [patch.object(bk, '_google_until', 0), patch.object(bk, '_queries', {}),
                        patch.object(bk, '_catalog', ([], 0)), patch.object(bk, '_catalog_lock', asyncio.Lock())]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    async def test_stream_limits_size_and_never_follows_external_redirect(self):
        seen = []
        def redirect(request):
            seen.append(request.url.host)
            return httpx.Response(302, headers={'location': 'http://127.0.0.1/private'})
        async with Client(transport=httpx.MockTransport(redirect)) as client:
            with self.assertRaises(ValueError):
                await bk._read(client, PDF, 100)
        self.assertEqual(seen, ['books.google.com'])
        for headers in ({'content-length': '1000'}, {}):
            async with Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b'a' * 101,
                                                                                   headers=headers))) as client:
                with self.assertRaises(ValueError):
                    await bk._read(client, PDF, 100)

    async def test_google_requires_public_access_and_direct_file_not_drm_token(self):
        data = {'items': []}
        for access in ({'publicDomain': True, 'pdf': {'isAvailable': True, 'downloadLink': PDF}},
                       {'accessViewStatus': 'FULL_PUBLIC_DOMAIN', 'epub': {'isAvailable': True, 'downloadLink': EPUB}},
                       {'viewability': 'PARTIAL', 'pdf': {'isAvailable': True, 'downloadLink': PDF}},
                       {'publicDomain': True, 'pdf': {'isAvailable': True, 'acsTokenLink': PDF}},
                       {'publicDomain': True, 'downloadAccess': {'restricted': True},
                        'pdf': {'isAvailable': True, 'downloadLink': PDF}}):
            data['items'].append({'volumeInfo': {'title': 'Livro', 'previewLink': 'https://books.google.com/books?id=ABC'},
                                  'accessInfo': access})
        for visibility in ('ALL_PAGES', 'PARTIAL'):
            data['items'].append({'volumeInfo': {'title': 'Livro gratuito da editora',
                                                 'previewLink': 'https://books.google.com/books?id=ABC'},
                                  'saleInfo': {'saleability': 'FREE'},
                                  'accessInfo': {'viewability': visibility,
                                                 'pdf': {'isAvailable': True, 'downloadLink': PDF}}})
        def respond(request):
            self.assertEqual(request.url.params['filter'], 'free-ebooks')
            return httpx.Response(200, json=data)
        async with Client(transport=httpx.MockTransport(respond)) as client:
            books = await bk._google(client, 'livro')
        self.assertEqual([b['formats'] for b in books], [{'pdf': PDF}, {'epub': EPUB}, {'pdf': PDF}])

    async def test_google_quota_failure_backs_off_without_logging_key(self):
        with patch.dict('os.environ', {'GOOGLE_BOOKS_API_KEY': 'secret-test'}), \
                patch.object(bk, '_read', AsyncMock(side_effect=httpx.HTTPStatusError(
                    'quota', request=httpx.Request('GET', 'https://www.googleapis.com/books/v1/volumes'),
                    response=httpx.Response(429)))) as read:
            with self.assertRaises(httpx.HTTPStatusError):
                await bk._google(NS(), 'livro')
            self.assertEqual(await bk._google(NS(), 'livro'), [])
        read.assert_awaited_once()

    async def test_sources_fail_independently_and_queries_are_cached(self):
        with patch.object(bk, '_gutenberg', AsyncMock(return_value=[book()])) as gutenberg, \
                patch.object(bk, '_google', AsyncMock(side_effect=httpx.ConnectError('offline'))):
            books, failed = await bk.search_books('dom casmurro')
            self.assertTrue(failed)
            self.assertEqual([b['title'] for b in books], ['Dom Casmurro'])
            self.assertEqual(await bk.search_books('DOM CASMURRO'), (books, failed))
            gutenberg.assert_awaited_once()

    async def test_catalog_is_reused_from_database_instead_of_downloading_again(self):
        with patch.object(bk, 'get_cached_kind', return_value=json.dumps([book()])), \
                patch.object(bk, '_read', AsyncMock()) as read:
            self.assertEqual(await bk._gutenberg(NS(), 'Machado de Assis'), [book()])
            self.assertEqual(await bk._gutenberg(NS(), 'Dom Casmurro'), [book()])
            read.assert_not_awaited()

    async def test_original_title_is_ranked_before_extended_summaries(self):
        original = book('As 48 leis do poder')
        summary = book('Resumo estendido de As 48 leis do poder baseado no livro de Robert Greene')
        with patch.object(bk, '_gutenberg', AsyncMock(return_value=[])), \
                patch.object(bk, '_google', AsyncMock(return_value=[summary, original])):
            results, _ = await bk.search_books('48 leis do poder')
        self.assertEqual(results[0], original)

    async def test_search_never_lists_metadata_or_samples_without_free_file(self):
        with patch.object(bk, '_gutenberg', AsyncMock(return_value=[book()])), \
                patch.object(bk, '_google', AsyncMock(return_value=[book('Dom Casmurro: amostra', {})])):
            books, failed = await bk.search_books('dom casmurro')
        self.assertFalse(failed)
        self.assertEqual(books, [book()])


class PanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patches = [patch.object(bk, '_sessions', {}), patch.object(bk, '_busy', set()), patch.object(bk, '_recent', {})]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def query(self, action='view:0', uid=1, chat=10, mid=20):
        message = NS(chat_id=chat, message_id=mid, delete=AsyncMock())
        query = NS(data='bk:session:' + action, from_user=NS(id=uid), message=message,
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        return NS(callback_query=query), query

    def session(self, books=None):
        s = dict(uid=1, chat=10, message=20, ts=time.monotonic(), books=books or [book()], failed=False)
        bk._sessions['session'] = s
        return s

    async def test_other_users_and_other_messages_cannot_use_panel(self):
        self.session()
        for params in ({'uid': 2}, {'chat': 99}, {'mid': 99}):
            update, query = self.query('epub:0', **params)
            with patch.object(bk, '_send_book', AsyncMock()) as send:
                await bk.books_callback(update, NS())
                send.assert_not_awaited()
                query.answer.assert_awaited_once()

    async def test_bad_indices_and_unavailable_formats_do_not_download(self):
        self.session()
        for action in ('epub:-1', 'epub:99', 'epub:bad', 'pdf:0', 'view', 'exe:0'):
            update, query = self.query(action)
            with patch.object(bk, '_send_book', AsyncMock()) as send:
                await bk.books_callback(update, NS())
                send.assert_not_awaited()
                query.answer.assert_awaited_once()

    async def test_fast_double_click_cannot_start_duplicate_downloads(self):
        self.session()
        entered, release = asyncio.Event(), asyncio.Event()
        async def download(*args):
            entered.set()
            await release.wait()
        update, query = self.query('epub:0')
        with patch.object(bk, '_send_book', side_effect=download) as send:
            first = asyncio.create_task(bk.books_callback(update, NS(bot=NS())))
            await asyncio.wait_for(entered.wait(), 1)
            await bk.books_callback(update, NS(bot=NS()))
            self.assertEqual(send.await_count, 1)
            release.set()
            await first
        self.assertEqual(bk._busy, set())

    async def test_failed_or_cancelled_download_releases_user(self):
        self.session()
        for error in (ValueError('invalid'), asyncio.CancelledError()):
            update, query = self.query('epub:0')
            bot = NS(send_message=AsyncMock())
            with patch.object(bk, '_send_book', AsyncMock(side_effect=error)):
                if isinstance(error, asyncio.CancelledError):
                    with self.assertRaises(asyncio.CancelledError):
                        await bk.books_callback(update, NS(bot=bot))
                else:
                    await bk.books_callback(update, NS(bot=bot))
                    bot.send_message.assert_awaited_once()
            self.assertEqual(bk._busy, set())

    async def test_search_command_flow_and_close(self):
        message = NS(chat_id=10, message_id=20, edit_text=AsyncMock())
        update = NS(effective_user=NS(id=1), message=NS(reply_text=AsyncMock(return_value=message)))
        with patch.object(bk, 'search_books', AsyncMock(return_value=([book()], False))):
            await bk.cmd_livro(update, NS(args=['Dom', 'Casmurro']))
        sid = next(iter(bk._sessions))
        self.assertIn('Livros gratuitos', message.edit_text.call_args.args[0])
        cb_update, query = self.query()
        query.data = f'bk:{sid}:view:0'
        await bk.books_callback(cb_update, NS())
        self.assertIn('Dom Casmurro', query.edit_message_text.call_args.args[0])
        query.data = f'bk:{sid}:close'
        await bk.books_callback(cb_update, NS())
        query.message.delete.assert_awaited_once()
        self.assertEqual(bk._sessions, {})

    async def test_empty_or_oversized_query_and_busy_users_do_not_search(self):
        update = NS(effective_user=NS(id=1), message=NS(reply_text=AsyncMock()))
        with patch.object(bk, 'search_books', AsyncMock()) as search:
            for args in ([], ['x' * 161]):
                await bk.cmd_livro(update, NS(args=args))
            bk._busy.add(1)
            await bk.cmd_livro(update, NS(args=['livro']))
            search.assert_not_awaited()

    async def test_search_failure_does_not_leave_user_busy(self):
        update = NS(effective_user=NS(id=1), message=NS(reply_text=AsyncMock(side_effect=NetworkError('offline'))))
        with self.assertRaises(NetworkError):
            await bk.cmd_livro(update, NS(args=['dom casmurro']))
        self.assertEqual(bk._busy, set())

    async def test_no_free_file_is_reported_without_a_catalog_panel(self):
        for failed in (False, True):
            message = NS(edit_text=AsyncMock())
            update = NS(effective_user=NS(id=1), message=NS(reply_text=AsyncMock(return_value=message)))
            with self.subTest(failed=failed), patch.object(bk, '_recent', {}), \
                    patch.object(bk, 'search_books', AsyncMock(return_value=([], failed))):
                await bk.cmd_livro(update, NS(args=['48', 'leis', 'do', 'poder']))
            self.assertIn('download gratuito', message.edit_text.call_args.args[0])
            self.assertNotIn('reply_markup', message.edit_text.call_args.kwargs)
            self.assertEqual(bk._sessions, {})


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def send(self, factory, *args):
        return await factory()

    async def test_original_pdf_and_epub_sent_then_removed_and_cached(self):
        for fmt, raw, url in (('pdf', b'%PDF-1.7\nOriginal', PDF), ('epub', epub(), EPUB)):
            uploads = []
            async def send_document(**kw):
                f = kw['document'].input_file_content
                self.assertEqual(f.read(), raw)
                uploads.append(f)
                return NS(document=NS(file_id='saved-file'))
            bot = NS(send_document=AsyncMock(side_effect=send_document))
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as td, \
                    patch.object(bk, '_TMP_BASE', td), patch.object(bk, 'get_cached_kind', return_value=None), \
                    patch.object(bk, '_read', AsyncMock(return_value=raw)), \
                    patch.object(bk, 'send_with_retry', side_effect=self.send), patch.object(bk, 'set_cached') as cache:
                await bk._send_book(bot, {'chat': 10}, book(formats={fmt: url}), fmt)
                self.assertEqual(list(Path(td).iterdir()), [])
            self.assertTrue(uploads[0].closed)
            cache.assert_called_once_with(url, 'saved-file', 'book_' + fmt)

    async def test_html_response_is_never_sent_and_temp_is_removed(self):
        bot = NS(send_document=AsyncMock())
        with tempfile.TemporaryDirectory() as td, patch.object(bk, '_TMP_BASE', td), \
                patch.object(bk, 'get_cached_kind', return_value=None), \
                patch.object(bk, '_read', AsyncMock(return_value=b'<html>Login required</html>')):
            with self.assertRaises(ValueError):
                await bk._send_book(bot, {'chat': 10}, book(formats={'pdf': PDF}), 'pdf')
            self.assertEqual(list(Path(td).iterdir()), [])
        bot.send_document.assert_not_awaited()

    async def test_cancellation_during_upload_removes_temporary_file(self):
        entered = asyncio.Event()
        async def upload(**kw):
            entered.set()
            await asyncio.Event().wait()
        with tempfile.TemporaryDirectory() as td, patch.object(bk, '_TMP_BASE', td), \
                patch.object(bk, 'get_cached_kind', return_value=None), \
                patch.object(bk, '_read', AsyncMock(return_value=epub())), \
                patch.object(bk, 'send_with_retry', side_effect=self.send):
            task = asyncio.create_task(bk._send_book(NS(send_document=upload), {'chat': 10}, book(), 'epub'))
            await asyncio.wait_for(entered.wait(), 1)
            self.assertTrue(list(Path(td).iterdir()))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(list(Path(td).iterdir()), [])

    async def test_cached_file_is_reused_without_download_and_invalid_cache_recovers(self):
        for rejected in (False, True):
            bot = NS(send_document=AsyncMock(side_effect=[BadRequest('file invalid'), NS(document=NS(file_id='new'))]
                                            if rejected else None))
            with self.subTest(rejected=rejected), patch.object(bk, 'get_cached_kind', return_value='cached'), \
                    patch.object(bk, 'send_with_retry', side_effect=self.send), \
                    patch.object(bk, '_read', AsyncMock(return_value=epub())) as read, patch.object(bk, 'set_cached'):
                await bk._send_book(bot, {'chat': 10}, book(), 'epub')
                self.assertEqual(read.await_count, int(rejected))

    def test_book_cache_is_namespaced_and_keeps_pdf_and_epub_separate(self):
        with tempfile.TemporaryDirectory() as td, patch.object(fastpath, 'DB_PATH', str(Path(td, 'cache.db'))):
            fastpath.set_cached(PDF, 'pdf-file', 'book_pdf')
            fastpath.set_cached(PDF, 'epub-file', 'book_epub')
            self.assertEqual(fastpath.get_cached_kind(PDF, 'book_pdf'), 'pdf-file')
            self.assertEqual(fastpath.get_cached_kind(PDF, 'book_epub'), 'epub-file')
            self.assertIsNone(fastpath.get_cached(PDF))
