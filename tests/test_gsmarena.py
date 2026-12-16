"""Busca no catálogo oficial e distinção entre bloqueio e resultado vazio."""
import asyncio
import json
import os
import tempfile
import time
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
    [9, 10314, 'Galaxy A01 Core', 'Galaxy A3 Core', 'a01core.jpg', ''],
]])
CATALOG_A3 = json.dumps([{'9': 'Samsung'}, [
    [9, 10314, 'Galaxy A01 Core', 'Galaxy A3 Core', 'a01core.jpg', ''],
    [9, 10247, 'Galaxy A3 Core', '', 'a3core.jpg', ''],
]])
BRAND_SAM_P1 = ('<a href="samsung_galaxy_a3_(2017)-8336.php"><img src="x.jpg"><strong>Galaxy A3 (2017)</strong></a>'
                '<a href="samsung_galaxy_s23_ultra-12024.php"><img src="x.jpg"><strong>Galaxy S23 Ultra</strong></a>')
BRAND_SAM_A7 = ('<a href="samsung_galaxy_a7_(2018)-9340.php"><strong>Galaxy A7 (2018)</strong></a>'
                '<a href="samsung_galaxy_a7_(2017)-8337.php"><strong>Galaxy A7 (2017)</strong></a>'
                '<a href="samsung_galaxy_a7_(2016)-7759.php"><strong>Galaxy A7 (2016)</strong></a>'
                '<a href="samsung_galaxy_tab_a7_lite-11044.php"><strong>Galaxy Tab A7 Lite</strong></a>')
BRAND_SAM_EMPTY = '<div class="makers"><p>No phones</p></div>'
HOME = '<script>AUTOCOMPLETE_LIST_URL = "/quicksearch-82985.jpg";</script>'
CATALOG_OLD = json.dumps([{'20': 'LG', '9': 'Samsung'}, [
    [9, 12024, 'Galaxy S23 Ultra', '5G sgs23u sgs23ultra galaxys23ultra', 's23-ultra.jpg', ''],
]])
BRAND_LG_P1 = ('<a href="lg_ultra_tab-11751.php"><img src="x.jpg"><strong>Ultra Tab</strong></a>'
               '<a href="lg_w41-10744.php"><img src="x.jpg"><strong>W41</strong></a>')
BRAND_LG_P2 = ('<a href="lg_nexus_5-5705.php"><img src="x.jpg"><strong>Nexus 5</strong></a>'
               '<a href="lg_v40_thinq-9300.php"><img src="x.jpg"><strong>V40 ThinQ</strong></a>')
BRAND_LG_P3 = '<a href="lg_nexus_4_e960-5048.php"><img src="x.jpg"><strong>Nexus 4 E960</strong></a>'
BRAND_LG_EMPTY = '<div class="makers"><p>No phones</p></div>'
CHALLENGE = '<html><title>GSMArena Turnstile check</title>One quick check before you continue...</html>'
SPECS = ('<h1>Samsung Galaxy S23 Ultra</h1><div class="specs-cp-pic-rating"><a><img src="https://fdn.gsmarena.com/s23.jpg"></a></div>'
         '<div id="specs-list"><table><tr><th>Display</th></tr><tr><td class="ttl">Size</td>'
         '<td class="nfo">6.8 inches</td></tr></table></div>')


SPECS_OK = ('<h1>Samsung Galaxy S23 Ultra</h1><div class="specs-cp-pic-rating"><a><img src="https://fdn.gsmarena.com/s23.jpg"></a></div>'
            '<div id="specs-list"><table><tr><th>Launch</th></tr><tr><td class="ttl">Status</td>'
            '<td class="nfo">Available. Released 2023, February 17</td></tr></table>'
            '<table><tr><th>Display</th></tr><tr><td class="ttl">Size</td>'
            '<td class="nfo">6.8 inches</td></tr></table></div>')


class GsmTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        os.unlink(path)

        def cleanup():
            for suffix in ('', '-wal', '-shm'):
                if os.path.exists(path + suffix):
                    os.unlink(path + suffix)
        self.addCleanup(cleanup)
        for p in (patch.object(gsm, 'GSM_DB', path), patch.object(gsm, '_devices', None),
                  patch.object(gsm, '_catalog_lock', asyncio.Lock()),
                  patch.object(gsm, '_catalog_task', None),
                  patch.object(gsm, '_seed_at', 0), patch.object(gsm, '_seed_retry_at', 0),
                  patch.object(gsm, '_specs_inflight', {}),
                  patch.object(gsm, '_ensure_task', None),
                  patch.object(gsm, '_client', None),
                  patch.object(gsm, '_client_loop', None),
                  patch.object(gsm, '_client_lock', None),
                  patch.object(gsm, '_client_lock_loop', None),
                  patch.object(gsm, '_ultima_busca', {}),
                  patch.object(gsm, '_makers', {}), patch.object(gsm, '_backfill_done', False)):
            p.start()
            self.addCleanup(p.stop)


class CatalogTests(GsmTestCase):

    async def test_reported_queries_and_model_aliases(self):
        self.assertEqual(gsm._words('S23+'), gsm._words('s23 plus'))
        pages = [HOME, CATALOG, BRAND_SAM_A7, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)) as get:
            a7 = await gsm.search_device('a7 2018')
            self.assertEqual([d['name'] for d in a7], ['Samsung Galaxy A7 (2018)'])
            self.assertEqual(a7[0]['id'], 'samsung_galaxy_a7_(2018)-9340')
            self.assertEqual(len(await gsm.search_device('galaxy a7')), 4)
            self.assertEqual([d['name'] for d in await gsm.search_device('s23 ultra')], ['Samsung Galaxy S23 Ultra'])
            self.assertEqual([d['name'] for d in await gsm.search_device('SM-A750F')], ['Samsung Galaxy A7 (2018)'])
            self.assertEqual([d['name'] for d in await gsm.search_device('sgs23u')], ['Samsung Galaxy S23 Ultra'])
            self.assertEqual(await gsm.search_device('modelo inexistente'), [])
            self.assertEqual(await gsm.search_device('!?'), [])
            self.assertEqual(get.await_count, 6)
            self.assertEqual([call.args[0] for call in get.call_args_list],
                             ['', 'quicksearch-82985.jpg', 'samsung-phones-9.php',
                              'samsung-phones-f-9-0-p2.php', 'samsung-phones-f-9-0-p3.php',
                              'samsung-phones-f-9-0-p4.php'])

    async def test_tabs_only_appear_when_asked_or_when_nothing_else_matches(self):
        pages = [HOME, CATALOG] + [BRAND_SAM_A7, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY] * 3
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            names = [d['name'] for d in await gsm.search_device('galaxy a7')]
            self.assertEqual(names, ['Samsung Galaxy A7', 'Samsung Galaxy A7 (2018)',
                                     'Samsung Galaxy A7 (2017)', 'Samsung Galaxy A7 (2016)'])
            names = [d['name'] for d in await gsm.search_device('tab a7')]
            self.assertEqual(names, ['Samsung Galaxy Tab A7 Lite',
                                     'Samsung Galaxy Tab A7 10.4 (2020)'])
            names = [d['name'] for d in await gsm.search_device('a7 10')]
            self.assertEqual(names, ['Samsung Galaxy Tab A7 10.4 (2020)'])

    async def test_year_missing_from_catalog_scans_brand_pages(self):
        pages = [HOME, CATALOG, BRAND_SAM_A7, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            names = [d['name'] for d in await gsm.search_device('galaxy a7 2017')]
        self.assertEqual(names, ['Samsung Galaxy A7 (2017)'])

    async def test_blocked_brand_pages_keep_catalog_results(self):
        pages = [HOME, CATALOG] + [gsm.GSMArenaUnavailable('⏳ Verificação necessária.')] * 4
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            names = [d['name'] for d in await gsm.search_device('galaxy a7')]
        self.assertEqual(names, ['Samsung Galaxy A7', 'Samsung Galaxy A7 (2018)'])

    async def test_alias_only_catalog_match_yields_to_brand_pages(self):
        pages = [HOME, CATALOG, BRAND_SAM_P1, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)) as get:
            results = await gsm.search_device('samsung galaxy a3')
        self.assertEqual([d['name'] for d in results], ['Samsung Galaxy A3 (2017)'])
        self.assertEqual([call.args[0] for call in get.call_args_list],
                         ['', 'quicksearch-82985.jpg', 'samsung-phones-9.php',
                          'samsung-phones-f-9-0-p2.php', 'samsung-phones-f-9-0-p3.php',
                          'samsung-phones-f-9-0-p4.php'])

    async def test_alias_only_match_without_maker_word_searches_that_maker_pages(self):
        pages = [HOME, CATALOG, BRAND_SAM_P1, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)) as get:
            results = await gsm.search_device('galaxy a3')
        self.assertEqual([d['name'] for d in results], ['Samsung Galaxy A3 (2017)'])
        self.assertEqual([call.args[0] for call in get.call_args_list],
                         ['', 'quicksearch-82985.jpg', 'samsung-phones-9.php',
                          'samsung-phones-f-9-0-p2.php', 'samsung-phones-f-9-0-p3.php',
                          'samsung-phones-f-9-0-p4.php'])

    async def test_alias_match_kept_when_maker_pages_find_nothing(self):
        pages = [HOME, CATALOG, BRAND_SAM_P1, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            results = await gsm.search_device('galaxy a3 core')
        self.assertEqual([d['name'] for d in results], ['Samsung Galaxy A01 Core'])

    async def test_alias_match_tries_next_maker_when_first_pages_are_empty(self):
        catalog = json.dumps([{'9': 'Samsung', '82': 'Oppo'}, [
            [9, 10314, 'Galaxy A01 Core', 'Galaxy A3 Core', 'a01core.jpg', ''],
            [82, 9999, 'Galaxy A3s', 'galaxy a3', 'a3s.jpg', ''],
        ]])
        oppo_page = '<a href="oppo_galaxy_a3-1111.php"><strong>Galaxy A3</strong></a>'
        pages = [HOME, catalog] + [BRAND_SAM_EMPTY] * 4 + [oppo_page] + [BRAND_SAM_EMPTY] * 3
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)) as get:
            results = await gsm.search_device('galaxy a3')
        self.assertEqual([d['name'] for d in results], ['Oppo Galaxy A3'])
        fetched = [call.args[0] for call in get.call_args_list]
        self.assertIn('samsung-phones-9.php', fetched)
        self.assertIn('oppo-phones-82.php', fetched)

    async def test_strong_name_match_beats_alias_match(self):
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG_A3])) as get:
            results = await gsm.search_device('galaxy a3 core')
        self.assertEqual([d['name'] for d in results], ['Samsung Galaxy A3 Core'])
        self.assertEqual(get.await_count, 2)

    def test_brand_page_links_with_parentheses_are_parsed(self):
        html = '<a href="samsung_galaxy_a3_(2017)-8336.php"><img src="x.jpg"><strong>Galaxy A3 (2017)</strong></a>'
        found, total = gsm._brand_page_devices(html, 'Samsung', {'galaxy', 'a3'})
        self.assertEqual(found, [{'id': 'samsung_galaxy_a3_(2017)-8336', 'name': 'Samsung Galaxy A3 (2017)', 'image': '', 'desc': ''}])
        self.assertEqual(total, 1)

    async def test_brand_fallback_finds_device_missing_from_catalog(self):
        pages = [HOME, CATALOG_OLD, BRAND_LG_P1, BRAND_LG_P2, BRAND_LG_EMPTY, BRAND_LG_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)) as get:
            results = await gsm.search_device('lg nexus 5')
        self.assertEqual(results, [{'id': 'lg_nexus_5-5705', 'name': 'LG Nexus 5', 'image': '', 'desc': ''}])
        self.assertEqual([call.args[0] for call in get.call_args_list],
                         ['', 'quicksearch-82985.jpg', 'lg-phones-20.php',
                          'lg-phones-f-20-0-p2.php', 'lg-phones-f-20-0-p3.php',
                          'lg-phones-f-20-0-p4.php'])

    async def test_brand_fallback_collects_matches_across_pages(self):
        pages = [HOME, CATALOG_OLD, BRAND_LG_P1, BRAND_LG_P2, BRAND_LG_P3, BRAND_LG_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            results = await gsm.search_device('lg nexus')
        self.assertEqual([d['name'] for d in results], ['LG Nexus 5', 'LG Nexus 4 E960'])

    async def test_failed_brand_page_does_not_stop_the_scan(self):
        pages = [HOME, CATALOG_OLD, BRAND_LG_P1, Exception('boom'), BRAND_LG_P2, BRAND_LG_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            results = await gsm.search_device('lg nexus 5')
        self.assertEqual([d['name'] for d in results], ['LG Nexus 5'])

    async def test_brand_fallback_needs_a_maker_word(self):
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG_OLD])) as get:
            self.assertEqual(await gsm.search_device('nexus 5'), [])
            self.assertEqual(get.await_count, 2)

    async def test_backfill_completes_catalog_and_search_goes_local(self):
        pages = [HOME, CATALOG_OLD, BRAND_LG_P1, BRAND_LG_P2, BRAND_LG_P3, BRAND_LG_EMPTY,
                 BRAND_SAM_P1, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)) as get:
            delay = await gsm._catalog_batch()
            self.assertEqual(delay, gsm._CATALOG_BATCH_DELAY)
            self.assertTrue(gsm._backfill_done)
            names = [d['name'] for d in await gsm.search_device('nexus 5')]
            self.assertEqual(names, ['LG Nexus 5'])
            names = [d['name'] for d in await gsm.search_device('galaxy a3')]
            self.assertEqual(names, ['Samsung Galaxy A3 (2017)'])
            self.assertEqual(get.await_count, len(pages))

    async def test_blocked_brand_page_is_not_reported_as_no_devices(self):
        pages = [HOME, CATALOG_OLD, BRAND_LG_P1, gsm.GSMArenaUnavailable('⏳ Verificação necessária.'),
                 BRAND_LG_EMPTY, BRAND_LG_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            with self.assertRaises(gsm.GSMArenaUnavailable):
                await gsm.search_device('lg nexus 5')

    def test_brand_slug_uses_hyphens(self):
        self.assertEqual(gsm._brand_slug('Black Shark'), 'black-shark')
        self.assertEqual(gsm._brand_slug('LG'), 'lg')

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
            gsm._devices = []
            gsm._seed_retry_at = 0
            with self.subTest(source=source), patch.object(gsm, '_get', AsyncMock(side_effect=source)):
                with self.assertRaises(gsm.GSMArenaUnavailable):
                    await gsm.search_device('s23 ultra')

    async def test_catalog_path_cannot_target_another_host_or_endpoint(self):
        for url in ('https://evil.org/catalog', '//evil.org/catalog', '/api/other', '/quicksearch-1.jpg?url=http://localhost'):
            gsm._devices = []
            gsm._seed_retry_at = 0
            with patch.object(gsm, '_get', AsyncMock(return_value=f'<script>AUTOCOMPLETE_LIST_URL="{url}";</script>')) as get:
                with self.assertRaises(gsm.GSMArenaUnavailable):
                    await gsm.search_device('phone')
                get.assert_awaited_once()


class LabelTests(unittest.TestCase):
    def test_repeated_prefix_is_stripped_from_button_labels(self):
        results = [{'name': name} for name in (
            'Samsung Galaxy A3', 'Samsung Galaxy A3 Duos',
            'Samsung Galaxy A3 (2016)', 'Samsung Galaxy A3 (2017)')]
        self.assertEqual(gsm._labels(results),
                         ['Galaxy A3', 'Galaxy A3 Duos', 'Galaxy A3 (2016)', 'Galaxy A3 (2017)'])

    def test_family_kept_only_when_labels_still_fit(self):
        results = [{'name': name} for name in (
            'Samsung Galaxy A7 (2018)', 'Samsung Galaxy Tab A7 Lite',
            'Samsung Galaxy Tab A7 10.4 (2020)', 'Samsung Galaxy Tab A7 10.4 (2022)')]
        self.assertEqual(gsm._labels(results),
                         ['A7 (2018)', 'Tab A7 Lite', 'Tab A7 10.4 (2020)', 'Tab A7 10.4 (2022)'])
        results = [{'name': 'LG Nexus 5'}, {'name': 'LG Nexus 4 E960'}]
        self.assertEqual(gsm._labels(results), ['LG Nexus 5', 'LG Nexus 4 E960'])

    def test_mixed_makers_keep_full_names(self):
        results = [{'name': 'Samsung Galaxy A71'}, {'name': 'Oppo A71 (2018)'}]
        self.assertEqual(gsm._labels(results), ['Samsung Galaxy A71', 'Oppo A71 (2018)'])

    def test_keyboard_uses_short_labels_two_per_row(self):
        results = [{'name': name} for name in (
            'Samsung Galaxy A3', 'Samsung Galaxy A3 Duos',
            'Samsung Galaxy A3 (2016)', 'Samsung Galaxy A3 (2017)')]
        markup, page = gsm._keyboard(results, 1, 'sid', 1)
        self.assertEqual(page, 1)
        self.assertEqual([[b.text for b in row] for row in markup.inline_keyboard],
                         [['Galaxy A3', 'Galaxy A3 Duos'],
                          ['Galaxy A3 (2016)', 'Galaxy A3 (2017)'], ['❌ Fechar']])


class ResponseTests(GsmTestCase):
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

    async def test_specs_are_cached_between_fetches(self):
        with patch.object(gsm, '_get', AsyncMock(return_value=SPECS_OK)) as get:
            first = await gsm.fetch_device('samsung_galaxy_s23_ultra-12024')
            second = await gsm.fetch_device('samsung_galaxy_s23_ultra-12024')
        self.assertEqual(get.await_count, 1)
        self.assertEqual(second['name'], first['name'])
        self.assertIn('6.8 inches', gsm.format_specs(second))

    async def test_stale_specs_are_served_when_refresh_fails(self):
        with patch.object(gsm, '_get', AsyncMock(return_value=SPECS_OK)):
            await gsm.fetch_device('samsung_galaxy_s23_ultra-12024')
        conn = gsm._db()
        conn.execute("UPDATE specs SET updated_at=?", (time.time() - 400 * 86400,))
        conn.commit()
        conn.close()
        with patch.object(gsm, '_get', AsyncMock(side_effect=gsm.GSMArenaUnavailable('⏳ Bloqueado.'))):
            device = await gsm.fetch_device('samsung_galaxy_s23_ultra-12024')
        self.assertEqual(device['name'], 'Samsung Galaxy S23 Ultra')
        self.assertGreater(gsm._specs_get('samsung_galaxy_s23_ultra-12024')[2], time.time())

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

    async def test_gpu_fallback_shows_card_when_gsmarena_finds_nothing(self):
        status = NS(edit_text=AsyncMock())
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)))
        card = {'id': 'geforce-rtx-4090.c3889', 'name': 'GeForce RTX 4090', 'gpu': True,
                'released': 'Oct 12th, 2022', 'chip': 'AD102', 'bus': 'PCIe 4.0 x16',
                'memory': '24 GB GDDR6X 384 bit', 'gpu_clock': '2520 MHz',
                'memory_clock': '1313 MHz', 'shaders': '16384 / 512 / 176',
                'image': '', 'url': 'https://www.techpowerup.com/gpu-specs/geforce-rtx-4090.c3889'}
        with patch.object(gsm, 'search_device', AsyncMock(return_value=[])), \
                patch.object(gsm, 'search_gpu', AsyncMock(return_value=[card])), \
                patch.object(gsm, 'fetch_gpu_details', AsyncMock(return_value={'tdp': '450 W', 'psu': '850 W'})):
            await gsm._show_search(update, 'rtx 4090')
        text = status.edit_text.call_args.args[0]
        kwargs = status.edit_text.call_args.kwargs
        self.assertIn('GeForce RTX 4090', text)
        self.assertIn('AD102', text)
        self.assertIn('Consumo (TDP):', text)
        self.assertIn('450 W', text)
        self.assertIn('Fonte recomendada:', text)
        self.assertNotIn('Nada encontrado', text)
        button = kwargs['reply_markup'].inline_keyboard[0][0]
        self.assertEqual(button.text, '🔗 Ver ficha no TechPowerUp')
        self.assertEqual(button.url, card['url'])

    async def test_gpu_fallback_lists_several_cards(self):
        status = NS(edit_text=AsyncMock())
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)), effective_user=NS(id=1))
        cards = [{'id': 'a', 'name': 'GeForce RTX 4090', 'gpu': True},
                 {'id': 'b', 'name': 'GeForce RTX 4090 Max-Q', 'gpu': True}]
        with patch.object(gsm, 'search_device', AsyncMock(return_value=[])), \
                patch.object(gsm, 'search_gpu', AsyncMock(return_value=cards)), \
                patch.object(gsm, '_searches', {}):
            await gsm._show_search(update, 'rtx 4090')
        text = status.edit_text.call_args.args[0]
        kwargs = status.edit_text.call_args.kwargs
        self.assertIn('🎮 2 placas', text)
        self.assertIn('reply_markup', kwargs)

    async def test_gpu_blocked_search_does_not_say_nothing_found(self):
        status = NS(edit_text=AsyncMock())
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)))
        with patch.object(gsm, 'search_device', AsyncMock(return_value=[])), \
                patch.object(gsm, 'search_gpu', AsyncMock(side_effect=gsm.GPUUnavailable('⏳ TechPowerUp bloqueou.'))), \
                self.assertLogs(gsm.logger, level='WARNING'):
            await gsm._show_search(update, 'rtx 4090')
        self.assertIn('TechPowerUp', status.edit_text.call_args.args[0])
        self.assertNotIn('Nada encontrado', status.edit_text.call_args.args[0])

    async def test_gpu_card_opens_from_list_button(self):
        entry = {'owner': 1, 'ts': time.time(), 'results': [
            {'id': 'geforce-rtx-4090.c3889', 'name': 'GeForce RTX 4090', 'gpu': True,
             'released': 'Oct 12th, 2022', 'chip': 'AD102', 'bus': '', 'memory': '24 GB',
             'gpu_clock': '', 'memory_clock': '', 'shaders': '', 'image': '', 'url': ''}]}
        query = NS(data='gsm_d|0|1|s', from_user=NS(id=1), answer=AsyncMock(),
                   message=NS(delete=AsyncMock()), edit_message_text=AsyncMock())
        with patch.object(gsm, '_searches', {'s': entry}), patch.object(gsm, '_inflight', set()), \
                patch.object(gsm, 'fetch_gpu_details', AsyncMock(return_value={})):
            await gsm.gsm_callback(NS(callback_query=query), NS())
        text = query.edit_message_text.call_args.args[0]
        self.assertIn('GeForce RTX 4090', text)
        self.assertIn('AD102', text)
        self.assertNotIn('TDP', text)
        self.assertIsNone(query.edit_message_text.call_args.kwargs.get('reply_markup'))


SPECS_ANNOUNCED = SPECS_OK.replace('Available. Released 2023, February 17',
                                   'Announced 2026, January 01')


class ReviewFixTests(GsmTestCase):
    async def test_backfill_transient_error_retries_same_page(self):
        pages = [HOME, CATALOG_OLD, BRAND_LG_P1, Exception('boom'), BRAND_LG_P2, BRAND_LG_P3,
                 BRAND_LG_P2, BRAND_LG_P3, BRAND_LG_EMPTY, BRAND_LG_EMPTY,
                 BRAND_SAM_P1, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)) as get:
            with self.assertLogs(gsm.logger, level='WARNING'):
                delay = await gsm._catalog_batch()
            self.assertEqual(delay, 900)
            progress = gsm._state_get('progress')
            self.assertEqual(progress['brand_slug'], 'lg')
            self.assertEqual(progress['brand_mid'], 20)
            self.assertEqual(progress['page'], 2)
            self.assertEqual(progress['attempts'], 0)
            self.assertGreater(progress['retry_at'], time.time())
            self.assertFalse(gsm._backfill_done)
            progress['retry_at'] = 0
            gsm._state_set('progress', progress)
            await gsm._catalog_batch()
        self.assertTrue(gsm._backfill_done)
        fetched = [call.args[0] for call in get.call_args_list]
        self.assertEqual(fetched[6], 'lg-phones-f-20-0-p2.php')
        names = [d['name'] for d in gsm._devices]
        self.assertIn('LG Nexus 5', names)
        self.assertIn('Samsung Galaxy A3 (2017)', names)

    async def test_backfill_progress_resumes_by_slug_not_index(self):
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG_OLD])):
            await gsm.search_device('s23 ultra')
        gsm._state_set('progress', {'mode': 'backfill', 'brand_idx': 0, 'brand_slug': 'samsung',
                                    'brand_mid': 9, 'page': 1, 'retry_at': 0})
        pages = [BRAND_SAM_P1, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY, BRAND_SAM_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)) as get:
            await gsm._catalog_batch()
        self.assertEqual(get.call_args_list[0].args[0], 'samsung-phones-9.php')
        self.assertTrue(gsm._backfill_done)

    async def test_backfill_counts_every_fetched_page_in_batch(self):
        catalog = json.dumps([{'20': 'LG', '82': 'Oppo', '9': 'Samsung'}, [
            [20, 1, 'Um', '', '', ''], [82, 2, 'Dois', '', '', ''], [9, 3, 'Tres', '', '', '']]])
        pages = [HOME, catalog] + [BRAND_LG_EMPTY] * 8
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)) as get:
            await gsm._catalog_batch()
        fetched = [call.args[0] for call in get.call_args_list[2:]]
        self.assertEqual(len(fetched), 8)
        self.assertFalse(any(path.startswith('samsung') for path in fetched))
        progress = gsm._state_get('progress')
        self.assertEqual(progress['brand_slug'], 'samsung')
        self.assertEqual(progress['page'], 1)
        self.assertFalse(gsm._backfill_done)

    def test_catalog_parse_does_not_mutate_makers(self):
        gsm._makers = {'old': (1, 'old', 'Old')}
        devices, makers = gsm._catalog_devices(CATALOG)
        self.assertTrue(devices)
        self.assertIn('samsung', makers)
        self.assertEqual(gsm._makers, {'old': (1, 'old', 'Old')})
        with self.assertRaises(gsm.GSMArenaUnavailable):
            gsm._catalog_devices('[{},[]]')
        self.assertEqual(gsm._makers, {'old': (1, 'old', 'Old')})

    async def test_brand_first_page_without_listing_marker_is_unavailable(self):
        pages = [HOME, CATALOG_OLD] + ['<html><body>blocked</body></html>'] * 4
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            with self.assertRaises(gsm.GSMArenaUnavailable):
                await gsm.search_device('lg nexus 5')

    async def test_brand_first_page_with_empty_marker_is_genuinely_empty(self):
        pages = [HOME, CATALOG_OLD] + [BRAND_LG_EMPTY] * 4
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            self.assertEqual(await gsm.search_device('lg nexus 5'), [])

    async def test_backfill_markerless_first_page_retries_instead_of_skipping(self):
        pages = [HOME, CATALOG_OLD] + ['<html><body>blocked</body></html>'] * 4
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            with self.assertLogs(gsm.logger, level='WARNING'):
                delay = await gsm._catalog_batch()
        self.assertEqual(delay, 900)
        progress = gsm._state_get('progress')
        self.assertEqual((progress['brand_slug'], progress['page']), ('lg', 1))
        self.assertGreater(progress['retry_at'], time.time())
        self.assertFalse(gsm._backfill_done)

    async def test_stale_catalog_is_served_while_refresh_runs_in_background(self):
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG])):
            await gsm.search_device('s23 ultra')
        old_devices = gsm._devices
        gsm._seed_at = time.time() - 7200
        started, release = asyncio.Event(), asyncio.Event()

        async def get(path):
            if not path:
                started.set()
                await release.wait()
                return HOME
            return CATALOG

        with patch.object(gsm, '_get', side_effect=get):
            results = await asyncio.wait_for(gsm.search_device('s23 ultra'), 1)
            self.assertEqual([d['name'] for d in results], ['Samsung Galaxy S23 Ultra'])
            await asyncio.wait_for(started.wait(), 10)
            release.set()
            await asyncio.wait_for(gsm._catalog_task, 10)
        self.assertGreater(gsm._seed_at, time.time() - 60)
        self.assertIsNot(gsm._devices, old_devices)

    async def test_missing_catalog_failure_backs_off_between_searches(self):
        with patch.object(gsm, '_get', AsyncMock(
                side_effect=gsm.GSMArenaUnavailable('⏳ Bloqueado.'))) as get:
            with self.assertRaises(gsm.GSMArenaUnavailable):
                await gsm.search_device('s23 ultra')
            with self.assertRaises(gsm.GSMArenaUnavailable):
                await gsm.search_device('s23 ultra')
            self.assertEqual(get.await_count, 1)
        gsm._seed_retry_at = 0
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG])):
            results = await gsm.search_device('s23 ultra')
        self.assertEqual([d['name'] for d in results], ['Samsung Galaxy S23 Ultra'])

    async def test_brand_scan_returns_partial_results_when_a_page_is_blocked(self):
        pages = [HOME, CATALOG_OLD, BRAND_LG_P2,
                 gsm.GSMArenaUnavailable('⏳ Bloqueado.'), BRAND_LG_EMPTY, BRAND_LG_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            results = await gsm.search_device('lg nexus')
        self.assertEqual([d['name'] for d in results], ['LG Nexus 5'])

    async def test_brand_scan_aborts_when_whole_batch_fails(self):
        pages = [HOME, CATALOG_OLD] + [Exception('boom')] * 4
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            with self.assertLogs(gsm.logger, level='WARNING'):
                with self.assertRaises(gsm.GSMArenaUnavailable):
                    await gsm.search_device('lg nexus 5')

    async def test_corrupt_persisted_state_is_treated_as_miss(self):
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG])):
            await gsm.search_device('s23 ultra')
        conn = gsm._db()
        conn.execute("UPDATE catalog_state SET value='not json' WHERE key='makers'")
        conn.execute("INSERT INTO catalog_state (key, value) VALUES ('progress', '[1, 2]') "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        conn.commit()
        conn.close()
        self.assertIsNone(gsm._state_get('makers'))
        gsm._devices = None
        gsm._makers = {}
        gsm._seed_at = 0
        gsm._seed_retry_at = 0
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG])):
            results = await gsm.search_device('s23 ultra')
            await asyncio.wait_for(gsm._catalog_task, 10)
        self.assertEqual([d['name'] for d in results], ['Samsung Galaxy S23 Ultra'])
        self.assertIn('samsung', gsm._makers)
        pages = [BRAND_LG_EMPTY] * 4 + [BRAND_SAM_EMPTY] * 4
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            await gsm._catalog_batch()
        self.assertTrue(gsm._backfill_done)

    async def test_corrupt_specs_are_treated_as_miss(self):
        conn = gsm._db()
        conn.execute("INSERT INTO specs (id, payload, updated_at, retry_at) VALUES (?, ?, ?, ?)",
                     ('phone-123', 'not json', 'x', 'y'))
        conn.commit()
        conn.close()
        self.assertIsNone(gsm._specs_get('phone-123'))
        with patch.object(gsm, '_get', AsyncMock(return_value=SPECS_OK)) as get:
            device = await gsm.fetch_device('phone-123')
            self.assertEqual(device['name'], 'Samsung Galaxy S23 Ultra')
            conn = gsm._db()
            conn.execute("UPDATE specs SET payload=?", ('{"name": 1, "details": []}',))
            conn.commit()
            conn.close()
            device = await gsm.fetch_device('phone-123')
            self.assertEqual(device['name'], 'Samsung Galaxy S23 Ultra')
            self.assertEqual(get.await_count, 2)

    async def test_announced_specs_have_minimum_cache_ttl(self):
        with patch.object(gsm, '_get', AsyncMock(return_value=SPECS_ANNOUNCED)) as get:
            await gsm.fetch_device('phone-123')
            await gsm.fetch_device('phone-123')
            self.assertEqual(get.await_count, 1)
            conn = gsm._db()
            conn.execute("UPDATE specs SET updated_at=?", (time.time() - 2 * 86400,))
            conn.commit()
            conn.close()
            await gsm.fetch_device('phone-123')
            self.assertEqual(get.await_count, 2)

    async def test_concurrent_specs_fetch_is_singleflight(self):
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def get(path):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return SPECS_OK

        with patch.object(gsm, '_get', side_effect=get):
            first = asyncio.create_task(gsm.fetch_device('phone-123'))
            await asyncio.wait_for(started.wait(), 10)
            second = asyncio.create_task(gsm.fetch_device('phone-123'))
            release.set()
            results = await asyncio.gather(first, second)
        self.assertEqual(calls, 1)
        self.assertEqual([d['name'] for d in results],
                         ['Samsung Galaxy S23 Ultra', 'Samsung Galaxy S23 Ultra'])


class HardeningTests(GsmTestCase):
    def test_seed_override_is_persisted_with_aliases(self):
        catalog = json.dumps([{'9': 'Samsung'}, [
            [9, 12024, 'Galaxy S23 Ultra', 'apelido', 's23.jpg', 'codinome']]])
        devices, _makers = gsm._catalog_devices(catalog)
        self.assertEqual(devices[0]['desc'], 'apelido codinome')
        gsm._merge_devices(devices)
        loaded = gsm._load_devices()
        self.assertIn('codinome', loaded[0]['words'])
        self.assertIn('apelido', loaded[0]['words'])

    def test_bool_ids_are_rejected_in_catalog(self):
        catalog = json.dumps([{'9': 'Samsung', 'True': 'Fake'}, [
            [9, True, 'Galaxy Fake', '', '', ''],
            [True, 123, 'Galaxy Fake', '', '', ''],
            [9, 12024, 'Galaxy S23 Ultra', '', '', '']]])
        devices, _makers = gsm._catalog_devices(catalog)
        self.assertEqual([d['name'] for d in devices], ['Samsung Galaxy S23 Ultra'])

    async def test_weak_match_is_kept_when_brand_pages_are_blocked(self):
        pages = [HOME, CATALOG] + [gsm.GSMArenaUnavailable('⏳ Bloqueado.')] * 4
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            results = await gsm.search_device('galaxy a3')
        self.assertEqual([d['name'] for d in results], ['Samsung Galaxy A01 Core'])

    async def test_generic_page_failure_with_empty_result_is_unavailable(self):
        pages = [HOME, CATALOG_OLD, BRAND_LG_P1, Exception('boom'),
                 BRAND_LG_EMPTY, BRAND_LG_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            with self.assertLogs(gsm.logger, level='WARNING'):
                with self.assertRaises(gsm.GSMArenaUnavailable):
                    await gsm.search_device('lg nexus 5')

    async def test_deadline_stops_brand_scan_between_batches(self):
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG_OLD])):
            await gsm.search_device('s23 ultra')
        pages = iter([BRAND_LG_P2, BRAND_LG_P1, BRAND_LG_P1, BRAND_LG_P1])
        calls = 0

        async def slow_get(path):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.1)
            return next(pages)

        with patch.object(gsm, '_get', side_effect=slow_get):
            with self.assertRaises(gsm.GSMArenaUnavailable):
                await gsm._search_brand('LG', 20, 'lg', {'nexus'},
                                        deadline=time.monotonic() + 0.05)
        self.assertEqual(calls, 4)
        with patch.object(gsm, '_get', AsyncMock()) as get:
            with self.assertRaises(gsm.GSMArenaUnavailable):
                await gsm._search_brand('LG', 20, 'lg', {'nexus'},
                                        deadline=time.monotonic() - 1)
            get.assert_not_awaited()

    def test_results_are_ranked_and_capped(self):
        results = [{'name': f'Outro A7 Galaxy {i}'} for i in range(120)]
        results += [{'name': 'Samsung Galaxy A7 (2018)'},
                    {'name': 'Samsung Galaxy A7'}]
        ranked = gsm._rank(results, 'galaxy a7')
        self.assertEqual(len(ranked), 90)
        self.assertEqual([d['name'] for d in ranked[:2]],
                         ['Samsung Galaxy A7', 'Samsung Galaxy A7 (2018)'])

    def test_old_specs_are_pruned_without_touching_catalog(self):
        conn = gsm._db()
        conn.execute("INSERT INTO devices (id, name, maker, aliases, image) "
                     "VALUES ('phone-1', 'Phone', 'Maker', '', '')")
        conn.execute("INSERT INTO specs (id, payload, updated_at, retry_at) "
                     "VALUES ('old-1', '{}', ?, 0)", (time.time() - 3 * 365 * 86400,))
        conn.commit()
        conn.close()
        gsm._specs_put('new-1', {'name': 'Phone', 'url': '', 'image': '', 'details': {}})
        conn = gsm._db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 1)
            ids = [row[0] for row in conn.execute("SELECT id FROM specs")]
        finally:
            conn.close()
        self.assertEqual(ids, ['new-1'])

    def test_specs_cap_keeps_newest(self):
        conn = gsm._db()
        for i in range(3):
            conn.execute("INSERT INTO specs (id, payload, updated_at, retry_at) "
                         "VALUES (?, '{}', ?, 0)", (f'phone-{i}', time.time() - 100 + i))
        conn.commit()
        conn.close()
        with patch.object(gsm, '_SPECS_CAP', 2):
            gsm._specs_put('phone-new', {'name': 'Phone', 'url': '', 'image': '', 'details': {}})
        conn = gsm._db()
        try:
            ids = {row[0] for row in conn.execute("SELECT id FROM specs")}
        finally:
            conn.close()
        self.assertEqual(ids, {'phone-2', 'phone-new'})

    def test_format_specs_validates_image_and_orders_important_fields(self):
        dev = {'name': 'Phone', 'url': 'https://example.com/phone',
               'image': 'javascript:alert(1)',
               'details': {'Display': [('Size', '6.8 inches')],
                           'Battery': [('Type', '5000 mAh')],
                           'Sound': [('3.5mm jack', 'Yes')],
                           'Features': [('Sensors', 'Fingerprint')]}}
        text = gsm.format_specs(dev)
        self.assertNotIn('javascript:', text)
        self.assertLess(text.index('Tela:'), text.index('Bateria:'))
        self.assertLess(text.index('Bateria:'), text.index('P2:'))
        self.assertLess(text.index('P2:'), text.index('Sensores:'))
        dev['image'] = 'https://example.com/' + 'x' * 2000
        self.assertNotIn('x' * 100, gsm.format_specs(dev))

    def test_format_specs_caps_long_field_and_reserves_later_fields(self):
        dev = {'name': 'Phone', 'url': 'https://example.com/phone', 'image': '',
               'details': {'Display': [('Size', 'x' * 3850)],
                           'Platform': [('Chipset', 'y' * 200)],
                           'Memory': [('Internal', '128 GB')],
                           'Battery': [('Type', '5000 mAh')]}}
        text = gsm.format_specs(dev)
        self.assertLessEqual(len(text), 4000)
        self.assertLessEqual(text.count('x'), 603)
        self.assertIn('yyyy', text)
        self.assertIn('128 GB', text)
        self.assertIn('5000 mAh', text)

    def test_glued_tokens_are_split(self):
        self.assertEqual(gsm._words('iphone15'), {'iphone15', 'iphone', '15'})
        self.assertEqual(gsm._words('s23ultra'), {'s23ultra', 's23', 'ultra'})
        self.assertEqual(gsm._terms('iphone15'), gsm._terms('iphone 15'))
        self.assertEqual(gsm._terms('s23ultra'), gsm._terms('s23 ultra'))
        self.assertEqual(gsm._words('a71'), {'a71'})
        self.assertEqual(gsm._words('SM-A750F'), {'sm', 'a750f'})

    async def test_glued_query_finds_device(self):
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG])):
            results = await gsm.search_device('s23ultra')
        self.assertEqual([d['name'] for d in results], ['Samsung Galaxy S23 Ultra'])

    async def test_specs_inflight_entry_is_removed_by_done_callback(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def get(path):
            started.set()
            await release.wait()
            return SPECS_OK

        with patch.object(gsm, '_get', side_effect=get):
            caller = asyncio.create_task(gsm.fetch_device('phone-123'))
            await asyncio.wait_for(started.wait(), 10)
            caller.cancel()
            await asyncio.gather(caller, return_exceptions=True)
            self.assertIn('phone-123', gsm._specs_inflight)
            release.set()
            for _ in range(1000):
                if not gsm._specs_inflight:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual(gsm._specs_inflight, {})

    async def test_http_body_is_limited(self):
        def respond(request):
            return httpx.Response(200, text='x' * 100)

        with patch.object(gsm, '_MAX_BODY_BYTES', 10), \
                patch.object(gsm, '_client', None), \
                patch.object(gsm, '_client_loop', None), \
                patch.object(gsm.httpx, 'AsyncClient',
                             side_effect=lambda **kw: Client(
                                 transport=httpx.MockTransport(respond), **kw)):
            with self.assertRaises(gsm.GSMArenaUnavailable):
                await gsm._get('')

    async def test_shared_client_is_closed_when_loop_changes(self):
        old = AsyncMock()
        old.is_closed = False
        new = AsyncMock()
        new.is_closed = False
        with patch.object(gsm, '_client', old), \
                patch.object(gsm, '_client_loop', object()), \
                patch.object(gsm.httpx, 'AsyncClient', return_value=new):
            client = await gsm._shared_client()
        self.assertIs(client, new)
        old.aclose.assert_awaited_once()

    def test_db_is_closed_on_schema_error(self):
        from unittest.mock import Mock
        conn = Mock()
        conn.execute.side_effect = RuntimeError('boom')
        with patch.object(gsm, 'GSM_DB', '/tmp/gsmarena-schema-error.db'), \
                patch.object(gsm.sqlite3, 'connect', return_value=conn):
            with self.assertRaises(RuntimeError):
                gsm._db()
        conn.close.assert_called_once()

    def test_button_labels_are_unique_when_truncated(self):
        results = [{'name': 'Samsung Galaxy Modelo Muito Longo Variante A'},
                   {'name': 'Samsung Galaxy Modelo Muito Longo Variante B'},
                   {'name': 'Samsung Galaxy Modelo Muito Longo Variante C'}]
        labels = gsm._labels(results)
        self.assertEqual(len(set(labels)), 3)
        self.assertTrue(all(len(label) <= 30 for label in labels))

    async def test_backfill_attempts_reset_after_partial_progress(self):
        with patch.object(gsm, '_get', AsyncMock(side_effect=[HOME, CATALOG_OLD])):
            await gsm.search_device('s23 ultra')
        gsm._state_set('progress', {'mode': 'backfill', 'brand_idx': 0,
                                    'brand_slug': 'lg', 'brand_mid': 20,
                                    'page': 1, 'attempts': 4, 'retry_at': 0})
        pages = [BRAND_LG_P1, Exception('boom'), BRAND_LG_P2, BRAND_LG_P3]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            with self.assertLogs(gsm.logger, level='WARNING'):
                delay = await gsm._catalog_batch()
        self.assertEqual(delay, 900)
        self.assertEqual(gsm._state_get('progress')['attempts'], 0)


class Review2Tests(GsmTestCase):
    def test_rank_categories_tiebreak_and_cap_total(self):
        results = [{'name': name} for name in (
            'A7 Galaxy Outro', 'Samsung Outro Galaxy A7 Pro',
            'Samsung Outro Galaxy A7', 'Outro Galaxy A7 Pro',
            'Galaxy A7 Outro', 'Samsung Galaxy A7 (2016)',
            'Samsung Galaxy A7 (2018)', 'Samsung Galaxy A7')]
        ranked = gsm._rank(results, 'galaxy a7')
        self.assertEqual([d['name'] for d in ranked], [
            'Samsung Galaxy A7', 'Samsung Galaxy A7 (2018)',
            'Samsung Galaxy A7 (2016)', 'Outro Galaxy A7 Pro',
            'Galaxy A7 Outro', 'Samsung Outro Galaxy A7',
            'Samsung Outro Galaxy A7 Pro', 'A7 Galaxy Outro'])
        many = [{'name': f'Samsung Galaxy A7 Variante {i}'} for i in range(120)]
        ranked = gsm._rank(many, 'galaxy a7')
        self.assertEqual((len(ranked), ranked.total, ranked.truncated), (90, 120, True))

    async def test_truncated_header_asks_to_refine(self):
        status = NS(edit_text=AsyncMock())
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)),
                    effective_user=NS(id=1))
        many = [{'id': str(i), 'name': f'Samsung Galaxy A7 Variante {i}'}
                for i in range(120)]
        with patch.object(gsm, 'search_device',
                          AsyncMock(return_value=gsm._rank(many, 'galaxy a7'))), \
                patch.object(gsm, '_searches', {}):
            await gsm._show_search(update, 'galaxy a7')
        self.assertIn('90+ aparelhos', status.edit_text.call_args.args[0])
        self.assertIn('refine a busca', status.edit_text.call_args.args[0])

    async def test_deadline_covers_catalog_seed(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def get(path):
            if not path:
                started.set()
                await release.wait()
                return HOME
            return CATALOG

        with patch.object(gsm, '_get', side_effect=get):
            with self.assertRaises(gsm.GSMArenaUnavailable):
                await gsm.search_device('s23 ultra',
                                        deadline=time.monotonic() + 0.05)
            task = gsm._ensure_task
            self.assertIsNotNone(task)
            release.set()
            await asyncio.wait_for(task, 10)
            results = await gsm.search_device('s23 ultra')
        self.assertEqual([d['name'] for d in results], ['Samsung Galaxy S23 Ultra'])

    async def test_deadline_covers_device_page(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def get(path):
            started.set()
            await release.wait()
            return SPECS_OK

        with patch.object(gsm, '_get', side_effect=get):
            with self.assertRaises(gsm.GSMArenaUnavailable):
                await gsm.fetch_device('phone-123',
                                       deadline=time.monotonic() + 0.05)
            task = gsm._specs_inflight['phone-123']
            release.set()
            await asyncio.wait_for(task, 10)
            device = await gsm.fetch_device('phone-123')
        self.assertEqual(device['name'], 'Samsung Galaxy S23 Ultra')

    async def test_specs_cache_write_failure_still_returns_payload(self):
        with patch.object(gsm, '_get', AsyncMock(return_value=SPECS_OK)), \
                patch.object(gsm, '_specs_put', side_effect=RuntimeError('boom')), \
                self.assertLogs(gsm.logger, level='WARNING'):
            device = await gsm.fetch_device('phone-123')
        self.assertEqual(device['name'], 'Samsung Galaxy S23 Ultra')

    async def test_specs_retry_failure_still_returns_cached_payload(self):
        with patch.object(gsm, '_get', AsyncMock(return_value=SPECS_OK)):
            await gsm.fetch_device('phone-123')
        conn = gsm._db()
        conn.execute("UPDATE specs SET updated_at=?", (time.time() - 400 * 86400,))
        conn.commit()
        conn.close()
        with patch.object(gsm, '_get',
                          AsyncMock(side_effect=gsm.GSMArenaUnavailable('bloqueado'))), \
                patch.object(gsm, '_specs_retry', side_effect=RuntimeError('boom')), \
                self.assertLogs(gsm.logger, level='WARNING'):
            device = await gsm.fetch_device('phone-123')
        self.assertEqual(device['name'], 'Samsung Galaxy S23 Ultra')

    async def test_weak_fallback_warns_and_pure_alias_does_not(self):
        pages = [HOME, CATALOG, BRAND_SAM_P1, BRAND_SAM_EMPTY,
                 BRAND_SAM_EMPTY, BRAND_SAM_EMPTY]
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            results = await gsm.search_device('galaxy a3 core')
            self.assertEqual([d['name'] for d in results],
                             ['Samsung Galaxy A01 Core'])
            self.assertIn('apelido', results.warning)
            results = await gsm.search_device('sgs23u')
            self.assertEqual([d['name'] for d in results],
                             ['Samsung Galaxy S23 Ultra'])
            self.assertIsNone(results.warning)

    async def test_weak_derived_maker_tried_after_query_maker_blocked(self):
        catalog = json.dumps([{'9': 'Samsung', '82': 'Oppo'}, [
            [9, 10314, 'Galaxy A01 Core', 'Galaxy A3 Core', 'a.jpg', ''],
            [82, 9999, 'Galaxy A3s', 'samsung galaxy a3', 'b.jpg', ''],
        ]])
        oppo_page = '<a href="oppo_galaxy_a3-1111.php"><strong>Galaxy A3</strong></a>'
        pages = [HOME, catalog] + [gsm.GSMArenaUnavailable('bloqueado')] * 4 \
            + [oppo_page] + [BRAND_SAM_EMPTY] * 3
        with patch.object(gsm, '_get', AsyncMock(side_effect=pages)):
            results = await gsm.search_device('samsung galaxy a3')
        self.assertEqual([d['name'] for d in results], ['Oppo Galaxy A3'])

    def test_seed_aliases_are_cleared_and_absent_seed_devices_pruned(self):
        def device(device_id, name, desc=''):
            return {'id': device_id, 'name': name, 'maker': 'Samsung',
                    'desc': desc, 'image': ''}

        gsm._merge_devices([device('a-1', 'Samsung A', 'apelido'),
                            device('b-2', 'Samsung B')], seed=True)
        gsm._merge_devices([device('a-1', 'Samsung A')])
        loaded = {d['id']: d for d in gsm._load_devices()}
        self.assertEqual(loaded['a-1']['desc'], 'apelido')
        gsm._merge_devices([device('c-3', 'Samsung C')])
        for _ in range(3):
            gsm._merge_devices([device('a-1', 'Samsung A')], seed=True)
        loaded = {d['id']: d for d in gsm._load_devices()}
        self.assertEqual(loaded['a-1']['desc'], '')
        self.assertNotIn('b-2', loaded)
        self.assertIn('c-3', loaded)

    def test_persisted_timestamps_are_clamped(self):
        future = time.time() + 30 * 86400
        self.assertEqual(gsm._sane_timestamp(future), 0)
        self.assertGreater(gsm._sane_timestamp(time.time() + 86400), time.time())
        gsm._specs_put('phone-1', {'name': 'Phone', 'url': '', 'image': '',
                                   'details': {}})
        conn = gsm._db()
        conn.execute("UPDATE specs SET updated_at=?, retry_at=?", (future, future))
        conn.commit()
        conn.close()
        cached = gsm._specs_get('phone-1')
        self.assertEqual(cached[1:], (0, 0))
        self.assertTrue(gsm._specs_stale(cached))

    async def test_shared_client_creation_is_singleflight(self):
        created = []

        def factory(**kwargs):
            client = NS(is_closed=False)
            created.append(client)
            return client

        with patch.object(gsm.httpx, 'AsyncClient', side_effect=factory):
            clients = await asyncio.gather(
                *[gsm._shared_client() for _ in range(10)])
        self.assertEqual(len(created), 1)
        self.assertTrue(all(client is created[0] for client in clients))

    async def test_singleflight_done_callback_retrieves_exception(self):
        started, release = asyncio.Event(), asyncio.Event()
        contexts = []
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, context: contexts.append(context))

        async def get(path):
            started.set()
            await release.wait()
            raise gsm.GSMArenaUnavailable('bloqueado')

        with patch.object(gsm, '_get', side_effect=get):
            caller = asyncio.create_task(gsm.fetch_device('phone-123'))
            await asyncio.wait_for(started.wait(), 10)
            task = gsm._specs_inflight['phone-123']
            caller.cancel()
            await asyncio.gather(caller, return_exceptions=True)
            release.set()
            for _ in range(100):
                if not gsm._specs_inflight:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
        self.assertEqual(gsm._specs_inflight, {})
        self.assertIsInstance(task.exception(), gsm.GSMArenaUnavailable)
        self.assertEqual(contexts, [])

    def test_labels_use_displayed_page_and_majority_prefix(self):
        results = [{'id': str(i), 'name': f'Samsung Galaxy A3 Variante {i}'}
                   for i in range(9)]
        results.append({'id': 'x', 'name': 'Oppo A71'})
        markup, _page = gsm._keyboard(results, 1, 'sid', 1)
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertTrue(all(label.startswith('A3 Variante') for label in labels[:9]))
        mixed = [{'name': 'Samsung Galaxy A3'}, {'name': 'Samsung Galaxy A3 Duos'},
                 {'name': 'Oppo A71 (2018)'}]
        self.assertEqual(gsm._labels(mixed),
                         ['Galaxy A3', 'Galaxy A3 Duos', 'Oppo A71 (2018)'])

    def test_brand_page_phones_slug_query_and_uppercase_href(self):
        page = ('<a href="samsung-phones-9.php">Samsung</a>'
                '<a href="/SAMSUNG_PHONES_X-123.PHP?ref=1#top">'
                '<strong>Phones X</strong></a>')
        found, total = gsm._brand_page_devices(page, 'Samsung', {'phones', 'x'})
        self.assertEqual(total, 1)
        self.assertEqual(found[0]['id'], 'samsung_phones_x-123')

    async def test_brand_siblings_try_other_maker_after_block(self):
        phones = [
            {'id': 'a', 'name': 'Samsung Galaxy A7 (2018)', 'maker': 'Samsung',
             'name_words': gsm._words('Samsung Galaxy A7 (2018)')},
            {'id': 'b', 'name': 'Oppo Galaxy A7 (2018)', 'maker': 'Oppo',
             'name_words': gsm._words('Oppo Galaxy A7 (2018)')},
        ]
        gsm._makers = {'samsung': (9, 'samsung', 'Samsung'),
                       'oppo': (82, 'oppo', 'Oppo')}
        found = [{'id': 'oppo_galaxy_a7-1', 'name': 'Oppo Galaxy A7',
                  'image': '', 'desc': ''}]
        with patch.object(gsm, '_search_brand', AsyncMock(
                side_effect=[gsm.GSMArenaUnavailable('bloqueado'), found])) as search:
            results = await gsm._brand_siblings(
                phones, {'galaxy', 'a7'}, time.monotonic() + 30)
        self.assertEqual(results, found)
        self.assertEqual(search.await_count, 2)

    def test_catalog_field_caps_duplicate_maker_case_and_empty_slug(self):
        catalog = json.dumps([{'9': 'Samsung', '10': 'SAMSUNG', '11': '!!!'}, [
            [9, 1, 'Galaxy ' + 'x' * 500, 'a' * 900, '', 'b' * 900],
            [11, 123, '???', '', '', ''],
        ]])
        devices, makers = gsm._catalog_devices(catalog)
        self.assertEqual(makers['samsung'][0], 9)
        self.assertLessEqual(len(devices[0]['name']), 200)
        self.assertLessEqual(len(devices[0]['desc']), 700)
        self.assertEqual(devices[1]['id'], 'device-123')

    def test_format_specs_robust_and_reserves_battery(self):
        self.assertIn('Aparelho', gsm.format_specs(None))
        self.assertIn('Aparelho', gsm.format_specs({}))
        self.assertIn('Aparelho', gsm.format_specs(
            {'name': None, 'details': 'quebrado'}))
        dev = {'name': 'Phone', 'url': '', 'image': '',
               'details': {'Main Camera': [('x', 'c' * 5000)],
                           'Memory': [('Internal', '128 GB')],
                           'Battery': [('Type', '5000 mAh')]}}
        text = gsm.format_specs(dev)
        self.assertLessEqual(len(text), 4000)
        self.assertLessEqual(text.count('c'), 603)
        self.assertIn('128 GB', text)
        self.assertIn('5000 mAh', text)

    def test_specs_prune_keeps_discontinued_and_uses_index(self):
        old = time.time() - 3 * 365 * 86400
        conn = gsm._db()
        conn.execute("INSERT INTO specs VALUES ('old-disc', ?, ?, 0)",
                     (json.dumps({'details': {'Launch': [['Status', 'Discontinued']]}}), old))
        conn.execute("INSERT INTO specs VALUES ('old-normal', '{}', ?, 0)", (old,))
        conn.commit()
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(specs)")}
        conn.close()
        self.assertIn('idx_specs_updated_at', indexes)
        gsm._specs_put('new-1', {'name': 'Phone', 'url': '', 'image': '',
                                 'details': {}})
        conn = gsm._db()
        try:
            ids = {row[0] for row in conn.execute("SELECT id FROM specs")}
        finally:
            conn.close()
        self.assertEqual(ids, {'old-disc', 'new-1'})

    async def test_gpu_error_does_not_mask_gsm_error(self):
        status = NS(edit_text=AsyncMock())
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)))
        with patch.object(gsm, 'search_device', AsyncMock(
                side_effect=gsm.GSMArenaUnavailable('GSM bloqueado'))), \
                patch.object(gsm, 'search_gpu', AsyncMock(
                    side_effect=gsm.GPUUnavailable('TPU bloqueado'))), \
                self.assertLogs(gsm.logger, level='WARNING'):
            await gsm._show_search(update, 'rtx 4090')
        text = status.edit_text.call_args.args[0]
        self.assertIn('GSM bloqueado', text)
        self.assertIn('TPU bloqueado', text)

    def test_cooldown_prune_is_partial(self):
        now = time.time()
        gsm._ultima_busca.update({i: now - 4 + i * 0.001 for i in range(600)})
        gsm._ultima_busca[9999] = now - 60
        gsm._prune_cooldown(now)
        self.assertLess(len(gsm._ultima_busca), 500)
        self.assertNotIn(0, gsm._ultima_busca)
        self.assertIn(599, gsm._ultima_busca)
        self.assertNotIn(9999, gsm._ultima_busca)

    def test_db_schema_recreated_after_file_deleted(self):
        conn = gsm._db()
        conn.execute("INSERT INTO devices (id, name) VALUES ('a-1', 'Phone')")
        conn.commit()
        conn.close()
        for suffix in ('', '-wal', '-shm'):
            if os.path.exists(gsm.GSM_DB + suffix):
                os.unlink(gsm.GSM_DB + suffix)
        conn = gsm._db()
        try:
            conn.execute("INSERT INTO devices (id, name) VALUES ('b-2', 'Phone')")
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 1)
        finally:
            conn.close()


class CatalogoRestoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_lote_nao_processa_durante_restore(self):
        with patch.object(gsm, "restore_ativo", return_value=True), \
                patch.object(gsm, "_ensure_catalog", AsyncMock()) as ensure:
            delay = await gsm._catalog_batch()
        self.assertEqual(delay, gsm._RESTORE_POLL_SEGUNDOS)
        ensure.assert_not_awaited()

    async def test_catalog_loop_espera_restore_antes_do_lote(self):
        estados = iter([True, True, False])
        ordem = []

        async def lote():
            ordem.append("lote")
            raise asyncio.CancelledError

        async def dormir(segundos):
            ordem.append(("sleep", segundos))

        with patch.object(gsm, "restore_ativo",
                          side_effect=lambda: next(estados, False)), \
                patch.object(gsm, "_RESTORE_POLL_SEGUNDOS", 0), \
                patch.object(gsm, "_catalog_batch", side_effect=lote), \
                patch.object(gsm.asyncio, "sleep", side_effect=dormir):
            with self.assertRaises(asyncio.CancelledError):
                await gsm.catalog_loop()
        self.assertEqual(ordem[-1], "lote")
        self.assertEqual(ordem.count("lote"), 1)

    async def test_aguardar_restore_tem_teto(self):
        dormidas = []

        async def dormir(segundos):
            dormidas.append(segundos)

        with patch.object(gsm, "restore_ativo", return_value=True), \
                patch.object(gsm, "_RESTORE_POLL_SEGUNDOS", 5), \
                patch.object(gsm, "_RESTORE_ESPERA_MAX_SEGUNDOS", 12), \
                patch.object(gsm.asyncio, "sleep", side_effect=dormir):
            await gsm._aguardar_restore()
        self.assertEqual(sum(dormidas), 12)


class EscritoresDuranteRestoreTests(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        os.unlink(path)

        def cleanup():
            for suffix in ('', '-wal', '-shm'):
                if os.path.exists(path + suffix):
                    os.unlink(path + suffix)
        self.addCleanup(cleanup)
        patcher = patch.object(gsm, 'GSM_DB', path)
        patcher.start()
        self.addCleanup(patcher.stop)
        from utils import marcar_restore
        self.addCleanup(marcar_restore, False)

    def test_escritores_pulados_com_restore_ativo_e_normais_fora_dele(self):
        from utils import marcar_restore
        device = {'id': 'a-1', 'name': 'Galaxy A', 'maker': 'Samsung'}
        marcar_restore(True)
        self.assertEqual(gsm._merge_devices([device]), 0)
        gsm._state_set('progress', {'mode': 'backfill'})
        gsm._specs_put('a-1', {'name': 'Galaxy A', 'url': '', 'image': '', 'details': {}})
        gsm._specs_retry('a-1')
        marcar_restore(False)
        self.assertEqual(gsm._load_devices(), [])
        self.assertIsNone(gsm._state_get('progress'))
        self.assertIsNone(gsm._specs_get('a-1'))
        self.assertEqual(gsm._merge_devices([device]), 1)
        gsm._state_set('progress', {'mode': 'backfill'})
        gsm._specs_put('a-1', {'name': 'Galaxy A', 'url': '', 'image': '', 'details': {}})
        self.assertEqual(len(gsm._load_devices()), 1)
        self.assertEqual(gsm._state_get('progress'), {'mode': 'backfill'})
        self.assertIsNotNone(gsm._specs_get('a-1'))

    def test_restore_aguarda_escritor_autorizado(self):
        import threading
        from utils import marcar_restore, restore_ativo
        dentro = threading.Event()
        liberar = threading.Event()
        ordem = []
        original = gsm._merge_devices_locked

        def merge_lento(devices, seed=False):
            dentro.set()
            liberar.wait(10)
            resultado = original(devices, seed)
            ordem.append('escritor')
            return resultado

        def ativar():
            marcar_restore(True)
            ordem.append('restore')

        with patch.object(gsm, '_merge_devices_locked', side_effect=merge_lento):
            escritor = threading.Thread(
                target=gsm._merge_devices,
                args=([{'id': 'a-1', 'name': 'Galaxy A', 'maker': 'Samsung'}],))
            escritor.start()
            self.assertTrue(dentro.wait(10))
            restaurador = threading.Thread(target=ativar)
            restaurador.start()
            restaurador.join(0.3)
            self.assertTrue(restaurador.is_alive())
            self.assertFalse(restore_ativo())
            liberar.set()
            escritor.join(10)
            restaurador.join(10)
        self.assertEqual(ordem, ['escritor', 'restore'])
        self.assertTrue(restore_ativo())
        marcar_restore(False)
        self.assertEqual(len(gsm._load_devices()), 1)


class GuardaSchemaTests(unittest.TestCase):
    def test_segunda_abertura_sem_ddl(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'gsm.db')
            with patch.object(gsm, 'GSM_DB', path):
                gsm._db().close()
                comandos = []
                real_connect = gsm.sqlite3.connect

                def connect(*args, **kwargs):
                    conn = real_connect(*args, **kwargs)
                    conn.set_trace_callback(comandos.append)
                    return conn

                with patch.object(gsm.sqlite3, 'connect', side_effect=connect):
                    gsm._db().close()
                ddl = [c for c in comandos
                       if c.lstrip().upper().startswith(('CREATE', 'ALTER'))]
                self.assertEqual(ddl, [])
