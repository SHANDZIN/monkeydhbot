"""Busca no catálogo oficial e distinção entre bloqueio e resultado vazio."""
import asyncio
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from misc import gsmarena as gsm

Client = httpx.AsyncClient
CATALOG = json.dumps([{'9': 'Samsung', '82': 'Oppo'}, [
    [9, 12024, 'Galaxy S23 Ultra', '5G sgs23u sgs23ultra galaxys23ultra', 's23-ultra.jpg', ''],
    [9, 9340, 'Galaxy A7 (2018)', 'a7 2018 SM-A750F/DS SM-A750FN/DS', 'a7-2018.jpg', ''],
    [9, 6763, 'Galaxy A7', 'a7', 'a7.jpg', ''],
    [9, 10411, 'Galaxy Tab A7 10.4 (2020)', 'tab a7 2020', 'a7-tab.jpg', ''],
    [9, 10414, 'Galaxy A71', 'a71', 'a71.jpg', ''],
    [82, 9051, 'A71 (2018)', 'CPH1801 A71 2018', 'a71.jpg', ''],
]])
HOME = '<script>AUTOCOMPLETE_LIST_URL = "/quicksearch-82985.jpg";</script>'
CHALLENGE = '<html><title>GSMArena Turnstile check</title>One quick check before you continue...</html>'
SPECS = ('<h1>Samsung Galaxy S23 Ultra</h1><div class="specs-cp-pic-rating"><a><img src="https://fdn.gsmarena.com/s23.jpg"></a></div>'
         '<div id="specs-list"><table><tr><th>Display</th></tr><tr><td class="ttl">Size</td>'
         '<td class="nfo">6.8 inches</td></tr></table></div>')


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for p in (patch.object(gsm, '_catalog', ([], 0)), patch.object(gsm, '_catalog_lock', asyncio.Lock())):
            p.start()
            self.addCleanup(p.stop)

    async def test_reported_queries_and_model_aliases(self):
        self.assertEqual(gsm._words('S23+'), gsm._words('s23 plus'))
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG])) as get:
            a7 = await gsm.search_device('a7 2018')
            self.assertEqual([d['name'] for d in a7], ['Samsung Galaxy A7 (2018)'])
            self.assertEqual(a7[0]['id'], 'samsung_galaxy_a7_(2018)-9340')
            self.assertEqual(len(await gsm.search_device('galaxy a7')), 3)
            self.assertEqual([d['name'] for d in await gsm.search_device('s23 ultra')], ['Samsung Galaxy S23 Ultra'])
            self.assertEqual([d['name'] for d in await gsm.search_device('SM-A750F')], ['Samsung Galaxy A7 (2018)'])
            self.assertEqual([d['name'] for d in await gsm.search_device('sgs23u')], ['Samsung Galaxy S23 Ultra'])
            self.assertEqual(await gsm.search_device('modelo inexistente'), [])
            self.assertEqual(await gsm.search_device('!?'), [])
            self.assertEqual(get.await_count, 2)
            self.assertEqual([call.args[0] for call in get.call_args_list], ['', 'quicksearch-82985.jpg'])

    async def test_simultaneous_searches_share_one_catalog_fetch(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def get(path):
            if not path:
                started.set()
                await release.wait()
                return HOME
            return CATALOG
        with patch.object(gsm, '_get', side_effect=get) as fetch:
            first = asyncio.create_task(gsm.search_device('a7 2018'))
            await started.wait()
            second = asyncio.create_task(gsm.search_device('s23 ultra'))
            release.set()
            results = await asyncio.gather(first, second)
            self.assertEqual([len(result) for result in results], [1, 1])
            self.assertEqual(fetch.await_count, 2)

    async def test_changed_catalog_version_is_discovered_after_expiry(self):
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME.replace('82985', '99999'), CATALOG])) as get:
            await gsm.search_device('s23 ultra')
        self.assertEqual(get.call_args.args[0], 'quicksearch-99999.jpg')

    async def test_unexpected_homepage_or_catalog_is_not_reported_as_no_devices(self):
        for source in ([CHALLENGE], ['<html>Empty</html>'], [HOME, CHALLENGE],
                       [HOME, '[]'], [HOME, '[{},[]]'], [HOME, '[{},{}]']):
            with self.subTest(source=source), patch.object(gsm, '_get', AsyncMock(side_effect=source)):
                with self.assertRaises(gsm.GSMArenaUnavailable):
                    await gsm.search_device('s23 ultra')

    async def test_catalog_path_cannot_target_another_host_or_endpoint(self):
        for url in ('https://evil.org/catalog', '//evil.org/catalog', '/api/other', '/quicksearch-1.jpg?url=http://localhost'):
            with patch.object(gsm, '_get', AsyncMock(return_value=f'<script>AUTOCOMPLETE_LIST_URL="{url}";</script>')) as get:
                with self.assertRaises(gsm.GSMArenaUnavailable):
                    await gsm.search_device('phone')
                get.assert_awaited_once()


class ResponseTests(unittest.IsolatedAsyncioTestCase):
    def transport(self, response):
        return patch.object(gsm.httpx, 'AsyncClient',
                            side_effect=lambda **kw: Client(transport=httpx.MockTransport(response), **kw))

    async def test_http_200_challenge_is_detected_instead_of_becoming_empty_results(self):
        with self.transport(lambda r: httpx.Response(200, text=CHALLENGE)):
            with self.assertRaises(gsm.GSMArenaUnavailable) as error:
                await gsm._get('')
        self.assertIn('verificação', str(error.exception))

    async def test_blocking_status_codes_have_clear_messages(self):
        for code in (403, 429):
            with self.subTest(code=code), self.transport(lambda r: httpx.Response(code, text='blocked')):
                with self.assertRaises(gsm.GSMArenaUnavailable):
                    await gsm._get('')

    async def test_device_page_requires_real_specifications(self):
        for text in (CHALLENGE, '<h1>Device</h1>', '<h1>Login</h1><form></form>'):
            with patch.object(gsm, '_get', AsyncMock(return_value=text)):
                with self.assertRaises(gsm.GSMArenaUnavailable):
                    await gsm.fetch_device('phone-123')

    async def test_specification_table_and_image_are_preserved(self):
        with patch.object(gsm, '_get', AsyncMock(return_value=SPECS)):
            device = await gsm.fetch_device('samsung_galaxy_s23_ultra-12024')
        self.assertEqual(device['name'], 'Samsung Galaxy S23 Ultra')
        self.assertEqual(device['details'], {'Display': [('Size', '6.8 inches')]})
        self.assertTrue(device['image'].endswith('s23.jpg'))
        self.assertIn('6.8 inches', gsm.format_specs(device))

    async def test_blocked_search_does_not_say_nothing_found(self):
        status = NS(edit_text=AsyncMock())
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)))
        with patch.object(gsm, 'search_device', AsyncMock(side_effect=gsm.GSMArenaUnavailable('⏳ Verificação necessária.'))), \
                self.assertLogs(gsm.logger, level='WARNING'):
            await gsm._show_search(update, 's23 ultra')
        self.assertIn('Verificação', status.edit_text.call_args.args[0])
        self.assertNotIn('Nada encontrado', status.edit_text.call_args.args[0])

    async def test_genuinely_empty_search_still_says_no_results(self):
        status = NS(edit_text=AsyncMock())
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)))
        with patch.object(gsm, 'search_device', AsyncMock(return_value=[])):
            await gsm._show_search(update, 'modelo inexistente')
        self.assertIn('Nada encontrado', status.edit_text.call_args.args[0])

    async def test_single_result_fetch_error_is_explained(self):
        status = NS(edit_text=AsyncMock())
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)))
        with patch.object(gsm, 'search_device', AsyncMock(return_value=[{'id': 'phone-123'}])), \
                patch.object(gsm, 'fetch_device', AsyncMock(side_effect=gsm.GSMArenaUnavailable('⏳ Ficha indisponível.'))), \
                self.assertLogs(gsm.logger, level='WARNING'):
            await gsm._show_search(update, 'phone')
        self.assertEqual(status.edit_text.call_args.args[0], '⏳ Ficha indisponível.')
