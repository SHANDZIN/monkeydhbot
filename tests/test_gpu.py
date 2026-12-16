"""Busca de placas de vídeo no TechPowerUp via !d."""
import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from misc import gpu

ROW_4090 = (
    '<tr class="vendor-NVIDIA">'
    '<td><div class="item-title-wrapper"><div class="item-title">'
    '<div class="item-name"><a href="/gpu-specs/geforce-rtx-4090.c3889">GeForce RTX 4090</a></div>'
    '<div class="item-released">Oct 12th, 2022</div>'
    '<div class="item-chip"><a href="/gpu-specs/nvidia-ad102.g1000">AD102</a></div>'
    '</div>'
    '<div class="item-image-link"><a href="/gpu-specs/geforce-rtx-4090.c3889">'
    '<img src="https://tpucdn.com/gpu-specs/images-new/c/3889-front-list.jpg" class="item-image"></a></div>'
    '</div></td>'
    '<td>PCIe 4.0 x16</td>'
    '<td>24 GB GDDR6X 384 bit</td><td>2520 MHz</td><td>1313 MHz</td>'
    '<td>16384 / 512 / 176</td></tr>'
)
ROW_4080 = (
    '<tr class="vendor-NVIDIA">'
    '<td><div class="item-title-wrapper"><div class="item-title">'
    '<div class="item-name"><a href="/gpu-specs/geforce-rtx-4080.c3890">GeForce RTX 4080</a></div>'
    '<div class="item-released">Nov 16th, 2022</div>'
    '<div class="item-chip"><a href="/gpu-specs/nvidia-ad103.g1001">AD103</a></div>'
    '</div></div></td>'
    '<td>PCIe 4.0 x16</td>'
    '<td>16 GB GDDR6X 256 bit</td><td>2505 MHz</td><td>1400 MHz</td>'
    '<td>9728 / 304 / 112</td></tr>'
)
HEADER = '<thead><tr><th>Name</th><th>Bus</th><th>Memory</th><th>GPU Clock</th><th>Memory Clock</th><th>Cores</th></tr></thead>'
ROW_5700XT = (
    '<tr class="vendor-AMD">'
    '<td><div class="item-title-wrapper"><div class="item-title">'
    '<div class="item-name"><a href="/gpu-specs/radeon-rx-5700-xt.c3449">Radeon RX 5700 XT</a></div>'
    '<div class="item-released">Jul 7th, 2019</div>'
    '<div class="item-chip"><a href="/gpu-specs/amd-navi-10.g957">Navi 10</a></div>'
    '</div>'
    '<div class="item-image-link"><a href="/gpu-specs/radeon-rx-5700-xt.c3449">'
    '<img src="https://tpucdn.com/gpu-specs/images-new/c/3449-front-list.jpg" class="item-image"></a></div>'
    '</div></td>'
    '<td>PCIe 4.0 x16</td>'
    '<td>8 GB GDDR6 256 bit</td><td>1905 MHz</td><td>1750 MHz</td>'
    '<td>2560 / 160 / 64</td></tr>'
)
EMPTY = '<div class="gpu-list"><p>No GPUs found</p></div>'
DETAIL_4090 = (
    '<h2>Board Design</h2><dl>'
    '<dt>Slot Width:</dt><dd>Triple-slot</dd>'
    '<dt>TDP:</dt><dd>450 W</dd>'
    '<dt>Suggested PSU:</dt><dd>850 W</dd>'
    '<dt>Power Connectors:</dt><dd>1x 16-pin</dd>'
    '</dl>'
)
DETAIL_WRAPPED = (
    '<h2>Board Design</h2><dl>'
    '<div><dt>TDP:</dt><dd>180 W</dd></div>'
    '<div><dt>Suggested PSU:</dt><dd>450 W</dd></div>'
    '</dl>'
)
CHALLENGE_HTML = '<html><head><title>Just a moment...</title></head><body>challenge</body></html>'
DATASET_ROWS = [
    {'id': 'geforce-rtx-5060-ti-16-gb', 'name': 'GeForce RTX 5060 Ti 16 GB',
     'url': 'https://www.techpowerup.com/gpu-specs/geforce-rtx-5060-ti-16-gb.c4292',
     'tdp': 180, 'suggestedPSU': 450},
    {'id': 'geforce-rtx-5050-mobile', 'name': 'GeForce RTX 5050 Mobile',
     'url': 'https://www.techpowerup.com/gpu-specs/geforce-rtx-5050-mobile.c4239',
     'tdp': 50, 'suggestedPSU': None},
    {'id': 'amd-color-emulation-card', 'name': 'Color Emulation Card',
     'url': 'https://www.techpowerup.com/gpu-specs/color-emulation-card.c3760',
     'tdp': None, 'suggestedPSU': None},
    {'id': 'no-url', 'name': 'Sem URL', 'tdp': 100, 'suggestedPSU': 300},
]


class _StreamResp:
    status_code = 200
    encoding = 'utf-8'

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aiter_bytes(self):
        yield self.text.encode()


class MakerTests(unittest.TestCase):
    def test_maker_from_query_word(self):
        self.assertEqual(gpu._detect_maker(gpu._words('rtx 4090')), 'NVIDIA')
        self.assertEqual(gpu._detect_maker(gpu._words('gtx 1660')), 'NVIDIA')
        self.assertEqual(gpu._detect_maker(gpu._words('geforce rtx 3060')), 'NVIDIA')
        self.assertEqual(gpu._detect_maker(gpu._words('rx 580')), 'AMD')
        self.assertEqual(gpu._detect_maker(gpu._words('radeon rx 7900 xtx')), 'AMD')
        self.assertEqual(gpu._detect_maker(gpu._words('arc a750')), 'Intel')
        self.assertIsNone(gpu._detect_maker(gpu._words('galaxy s23')))
        self.assertIsNone(gpu._detect_maker(gpu._words('4090')))

    def test_is_gpu_query(self):
        self.assertTrue(gpu.is_gpu_query('rtx 4090'))
        self.assertFalse(gpu.is_gpu_query('s23 ultra'))


class ParseTests(unittest.TestCase):
    def test_row_fields_are_extracted(self):
        found, total = gpu._parse_gpu_rows(ROW_4090 + ROW_4080, {'rtx', '4090'})
        self.assertEqual(total, 2)
        self.assertEqual(len(found), 1)
        item = found[0]
        self.assertEqual(item['name'], 'GeForce RTX 4090')
        self.assertEqual(item['id'], 'geforce-rtx-4090.c3889')
        self.assertEqual(item['url'], 'https://www.techpowerup.com/gpu-specs/geforce-rtx-4090.c3889')
        self.assertEqual(item['released'], 'Oct 12th, 2022')
        self.assertEqual(item['chip'], 'AD102')
        self.assertEqual(item['bus'], 'PCIe 4.0 x16')
        self.assertEqual(item['memory'], '24 GB GDDR6X 384 bit')
        self.assertEqual(item['gpu_clock'], '2520 MHz')
        self.assertEqual(item['memory_clock'], '1313 MHz')
        self.assertEqual(item['shaders'], '16384 / 512 / 176')
        self.assertTrue(item['image'].endswith('3889-front-list.jpg'))
        self.assertTrue(item['gpu'])

    def test_matching_is_by_name_words(self):
        found, total = gpu._parse_gpu_rows(ROW_4090 + ROW_4080, {'rtx', '4090', 'ti'})
        self.assertEqual(found, [])
        self.assertEqual(total, 2)

    def test_header_row_is_ignored(self):
        found, total = gpu._parse_gpu_rows(HEADER + ROW_4090, {'rtx', '4090'})
        self.assertEqual(total, 1)
        self.assertEqual(len(found), 1)

    def test_row_without_image_has_empty_image(self):
        found, _ = gpu._parse_gpu_rows(ROW_4080, {'rtx', '4080'})
        self.assertEqual(found[0]['image'], '')
        self.assertEqual(found[0]['released'], 'Nov 16th, 2022')
        self.assertEqual(found[0]['chip'], 'AD103')

    def test_live_5700xt_row_maps_each_field_to_its_own_label(self):
        found, _ = gpu._parse_gpu_rows(ROW_5700XT, {'rx', '5700', 'xt'})
        item = found[0]
        self.assertEqual(item['released'], 'Jul 7th, 2019')
        self.assertEqual(item['chip'], 'Navi 10')
        self.assertEqual(item['bus'], 'PCIe 4.0 x16')
        self.assertEqual(item['memory'], '8 GB GDDR6 256 bit')
        self.assertEqual(item['gpu_clock'], '1905 MHz')
        self.assertEqual(item['memory_clock'], '1750 MHz')
        self.assertEqual(item['shaders'], '2560 / 160 / 64')

    def test_details_parse_tdp_and_psu(self):
        self.assertEqual(gpu._parse_gpu_details(DETAIL_4090),
                         {'tdp': '450 W', 'psu': '850 W'})

    def test_details_parse_wrapped_dt_dd_pairs(self):
        self.assertEqual(gpu._parse_gpu_details(DETAIL_WRAPPED),
                         {'tdp': '180 W', 'psu': '450 W'})

    def test_details_without_board_design_is_empty(self):
        self.assertEqual(gpu._parse_gpu_details('<p>nada aqui</p>'), {})
        self.assertEqual(gpu._parse_gpu_details(CHALLENGE_HTML), {})

    def test_dataset_index_keeps_only_rows_with_power_data(self):
        index = gpu._build_dataset_index(DATASET_ROWS)
        self.assertEqual(index, {
            'https://www.techpowerup.com/gpu-specs/geforce-rtx-5060-ti-16-gb.c4292':
                {'tdp': '180 W', 'psu': '450 W'},
            'https://www.techpowerup.com/gpu-specs/geforce-rtx-5050-mobile.c4239':
                {'tdp': '50 W'},
        })


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_finds_gpu_on_later_page(self):
        pages = [ROW_4080, ROW_4090, EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)) as get:
            results = await gpu.search_gpu('rtx 4090')
        self.assertEqual([d['name'] for d in results], ['GeForce RTX 4090'])
        self.assertEqual([call.args for call in get.call_args_list],
                         [('NVIDIA', 1), ('NVIDIA', 2), ('NVIDIA', 3), ('NVIDIA', 4)])

    async def test_no_maker_word_fetches_nothing(self):
        with patch.object(gpu, '_gpu_get', AsyncMock()) as get:
            self.assertEqual(await gpu.search_gpu('galaxy s23'), [])
            self.assertEqual(await gpu.search_gpu('4090'), [])
            get.assert_not_awaited()

    async def test_blocked_listing_raises(self):
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=gpu.GPUUnavailable('⏳ Bloqueado.'))):
            with self.assertRaises(gpu.GPUUnavailable):
                await gpu.search_gpu('rtx 4090')

    async def test_failed_page_does_not_stop_the_scan(self):
        pages = [Exception('boom'), ROW_4090, EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)):
            results = await gpu.search_gpu('rtx 4090')
        self.assertEqual([d['name'] for d in results], ['GeForce RTX 4090'])

    async def test_page_one_omits_p_param(self):
        seen = []

        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            def stream(self, method, url):
                seen.append(url)
                return _StreamResp(json.dumps({"list": ""}))

        with patch.object(gpu.httpx, 'AsyncClient', _Client):
            await gpu._gpu_get('NVIDIA', 1)
            await gpu._gpu_get('NVIDIA', 2)
        self.assertEqual(seen, ['https://www.techpowerup.com/gpu-specs/?ajax=1&mfgr=NVIDIA',
                                'https://www.techpowerup.com/gpu-specs/?ajax=1&mfgr=NVIDIA&p=2'])


class DetailsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for p in (patch.object(gpu, '_DATASET', None), patch.object(gpu, '_DATASET_AT', 0),
                  patch.object(gpu, '_DATASET_RETRY_AT', 0),
                  patch.object(gpu, '_DATASET_LOCK', asyncio.Lock()),
                  patch.object(gpu, '_DETAIL_CACHE', {}),
                  patch.object(gpu, '_DETAIL_INFLIGHT', {}),
                  patch.object(gpu, '_DATASET_TASK', None),
                  patch.object(gpu, '_client', None),
                  patch.object(gpu, '_client_loop', None),
                  patch.object(gpu, '_client_lock', None),
                  patch.object(gpu, '_client_lock_loop', None)):
            p.start()
            self.addCleanup(p.stop)

    class _Resp:
        status_code = 200
        text = DETAIL_4090
        encoding = 'utf-8'

        def raise_for_status(self):
            pass

        async def aiter_content(self):
            yield self.text.encode()

        async def aclose(self):
            pass

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            return DetailsTests._Resp()

    async def test_fetch_returns_tdp_and_psu(self):
        with patch.object(gpu, '_load_dataset', AsyncMock(return_value={})), \
                patch.object(gpu, '_detail_client', lambda: DetailsTests._Client()):
            details = await gpu.fetch_gpu_details('https://www.techpowerup.com/gpu-specs/geforce-rtx-4090.c3889')
        self.assertEqual(details, {'tdp': '450 W', 'psu': '850 W'})

    async def test_fetch_challenge_page_returns_empty(self):
        class _ChallengeResp(DetailsTests._Resp):
            text = CHALLENGE_HTML

        class _ChallengeClient(DetailsTests._Client):
            async def get(self, url, **kwargs):
                return _ChallengeResp()

        with patch.object(gpu, '_load_dataset', AsyncMock(return_value={})), \
                patch.object(gpu, '_detail_client', lambda: _ChallengeClient()):
            self.assertEqual(await gpu.fetch_gpu_details('https://example.com/x'), {})

    async def test_fetch_failure_returns_empty(self):
        class _Broken(DetailsTests._Client):
            async def get(self, url, **kwargs):
                raise RuntimeError('boom')

        with patch.object(gpu, '_load_dataset', AsyncMock(return_value={})), \
                patch.object(gpu, '_detail_client', lambda: _Broken()):
            self.assertEqual(await gpu.fetch_gpu_details('https://example.com/x'), {})

    async def test_fetch_without_curl_cffi_returns_empty(self):
        def _missing():
            raise ImportError('sem curl-cffi')

        with patch.object(gpu, '_load_dataset', AsyncMock(return_value={})), \
                patch.object(gpu, '_detail_client', _missing):
            self.assertEqual(await gpu.fetch_gpu_details('https://example.com/x'), {})

    async def test_fetch_returns_dataset_values_without_detail_page(self):
        index = gpu._build_dataset_index(DATASET_ROWS)

        def _never_called():
            raise AssertionError('a página de detalhes não deveria ser consultada')

        with patch.object(gpu, '_load_dataset', AsyncMock(return_value=index)), \
                patch.object(gpu, '_detail_client', _never_called):
            details = await gpu.fetch_gpu_details(
                'https://www.techpowerup.com/gpu-specs/geforce-rtx-5060-ti-16-gb.c4292')
        self.assertEqual(details, {'tdp': '180 W', 'psu': '450 W'})

    async def test_fetch_falls_back_to_detail_page_when_dataset_misses(self):
        with patch.object(gpu, '_load_dataset', AsyncMock(return_value={})), \
                patch.object(gpu, '_detail_client', lambda: DetailsTests._Client()):
            details = await gpu.fetch_gpu_details('https://www.techpowerup.com/gpu-specs/geforce-rtx-4090.c3889')
        self.assertEqual(details, {'tdp': '450 W', 'psu': '850 W'})

    async def test_load_dataset_builds_index(self):
        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url):
                return _StreamResp(json.dumps(DATASET_ROWS))

        gpu._DATASET = None
        try:
            with patch.object(gpu.httpx, 'AsyncClient', _Client):
                index = await gpu._load_dataset()
            self.assertEqual(index['https://www.techpowerup.com/gpu-specs/geforce-rtx-5060-ti-16-gb.c4292'],
                             {'tdp': '180 W', 'psu': '450 W'})
        finally:
            gpu._DATASET = None

    async def test_load_dataset_failure_schedules_retry(self):
        class _Broken:
            def __init__(self, *args, **kwargs):
                raise RuntimeError('boom')

        gpu._DATASET = None
        try:
            with patch.object(gpu.httpx, 'AsyncClient', _Broken):
                self.assertEqual(await gpu._load_dataset(), {})
            self.assertEqual(gpu._DATASET, {})
            self.assertGreater(gpu._DATASET_RETRY_AT, time.time())
        finally:
            gpu._DATASET = None

    async def test_fetch_without_url_returns_empty(self):
        self.assertEqual(await gpu.fetch_gpu_details(''), {})


class FormatTests(unittest.TestCase):
    def test_gpu_card_shows_listing_fields(self):
        found, _ = gpu._parse_gpu_rows(ROW_4090, {'rtx', '4090'})
        text = gpu.format_gpu(found[0])
        self.assertIn('GeForce RTX 4090', text)
        self.assertIn('Lançamento:', text)
        self.assertIn('AD102', text)
        self.assertIn('24 GB GDDR6X 384 bit', text)
        self.assertIn('2520 MHz', text)
        self.assertIn('16384 / 512 / 176', text)
        self.assertNotIn('TDP', text)

    def test_gpu_card_shows_tdp_and_psu_when_details_present(self):
        found, _ = gpu._parse_gpu_rows(ROW_4090, {'rtx', '4090'})
        text = gpu.format_gpu(found[0], {'tdp': '450 W', 'psu': '850 W'})
        self.assertIn('Consumo (TDP):', text)
        self.assertIn('450 W', text)
        self.assertIn('Fonte recomendada:', text)
        self.assertIn('850 W', text)


class ReviewFixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for p in (patch.object(gpu, '_DATASET', None), patch.object(gpu, '_DATASET_AT', 0),
                  patch.object(gpu, '_DATASET_RETRY_AT', 0),
                  patch.object(gpu, '_DATASET_LOCK', asyncio.Lock()),
                  patch.object(gpu, '_DETAIL_CACHE', {}),
                  patch.object(gpu, '_DETAIL_INFLIGHT', {}),
                  patch.object(gpu, '_DATASET_TASK', None),
                  patch.object(gpu, '_client', None),
                  patch.object(gpu, '_client_loop', None),
                  patch.object(gpu, '_client_lock', None),
                  patch.object(gpu, '_client_lock_loop', None)):
            p.start()
            self.addCleanup(p.stop)

    async def test_manufacturer_word_is_not_a_search_term(self):
        pages = [ROW_4090, EMPTY, EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)):
            results = await gpu.search_gpu('nvidia rtx 4090')
        self.assertEqual([d['name'] for d in results], ['GeForce RTX 4090'])
        pages = [ROW_5700XT, EMPTY, EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)):
            results = await gpu.search_gpu('amd rx 5700 xt')
        self.assertEqual([d['name'] for d in results], ['Radeon RX 5700 XT'])
        pages = [ROW_4090, EMPTY, EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)):
            results = await gpu.search_gpu('intel rtx 4090')
        self.assertEqual([d['name'] for d in results], ['GeForce RTX 4090'])

    async def test_search_returns_partial_results_when_a_page_is_blocked(self):
        pages = [ROW_4090, gpu.GPUUnavailable('⏳ Bloqueado.'), EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)):
            results = await gpu.search_gpu('rtx 4090')
        self.assertEqual([d['name'] for d in results], ['GeForce RTX 4090'])

    async def test_search_blocked_with_no_results_raises(self):
        pages = [ROW_4080, gpu.GPUUnavailable('⏳ Bloqueado.'), EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)):
            with self.assertRaises(gpu.GPUUnavailable):
                await gpu.search_gpu('rtx 4090')

    async def test_search_aborts_when_whole_batch_fails(self):
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=Exception('boom'))):
            with self.assertLogs(gpu.logger, level='WARNING'):
                with self.assertRaises(gpu.GPUUnavailable):
                    await gpu.search_gpu('rtx 4090')

    async def test_dataset_failure_retries_after_short_backoff(self):
        attempts = 0

        class _Broken:
            def __init__(self, *args, **kwargs):
                nonlocal attempts
                attempts += 1
                raise RuntimeError('boom')

        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url):
                return _StreamResp(json.dumps(DATASET_ROWS))

        with patch.object(gpu.httpx, 'AsyncClient', _Broken):
            self.assertEqual(await gpu._load_dataset(), {})
            self.assertEqual(await gpu._load_dataset(), {})
            self.assertEqual(attempts, 1)
            self.assertGreater(gpu._DATASET_RETRY_AT, time.time())
            self.assertLess(gpu._DATASET_RETRY_AT, time.time() + 3600)
        gpu._DATASET_RETRY_AT = 0
        with patch.object(gpu.httpx, 'AsyncClient', _Client):
            index = await gpu._load_dataset()
        self.assertIn('https://www.techpowerup.com/gpu-specs/geforce-rtx-5060-ti-16-gb.c4292', index)

    async def test_dataset_success_expires_after_ttl(self):
        calls = 0

        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url):
                nonlocal calls
                calls += 1
                return _StreamResp(json.dumps(DATASET_ROWS))

        with patch.object(gpu.httpx, 'AsyncClient', _Client):
            await gpu._load_dataset()
            await gpu._load_dataset()
            self.assertEqual(calls, 1)
            gpu._DATASET_AT = time.time() - gpu._DATASET_TTL - 1
            await gpu._load_dataset()
            self.assertEqual(calls, 2)

    async def test_detail_page_is_cached(self):
        calls = 0

        class _Client(DetailsTests._Client):
            async def get(self, url, **kwargs):
                nonlocal calls
                calls += 1
                return DetailsTests._Resp()

        url = 'https://www.techpowerup.com/gpu-specs/geforce-rtx-4090.c3889'
        with patch.object(gpu, '_load_dataset', AsyncMock(return_value={})), \
                patch.object(gpu, '_detail_client', lambda: _Client()):
            first = await gpu.fetch_gpu_details(url)
            second = await gpu.fetch_gpu_details(url)
        self.assertEqual(first, {'tdp': '450 W', 'psu': '850 W'})
        self.assertEqual(second, first)
        self.assertEqual(calls, 1)

    def test_format_gpu_respects_telegram_limit(self):
        card = {'name': 'GeForce ' + '&' * 5000, 'image': 'https://example.com/' + 'x' * 5000,
                'url': 'https://example.com/' + 'y' * 5000, 'released': '&' * 5000,
                'chip': 'AD102', 'bus': '', 'memory': '', 'gpu_clock': '',
                'memory_clock': '', 'shaders': ''}
        text = gpu.format_gpu(card, {'tdp': '450 W', 'psu': '850 W'})
        self.assertLessEqual(len(text), 4096)
        card = {'name': 'GeForce RTX 4090', 'image': '', 'url': '',
                'released': '&' * 5000, 'chip': '', 'bus': '', 'memory': '',
                'gpu_clock': '', 'memory_clock': '', 'shaders': ''}
        text = gpu.format_gpu(card)
        self.assertLessEqual(len(text), 4096)
        self.assertTrue(text.endswith('</i>'))
        self.assertNotIn('&am</i>', text)


class HardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for p in (patch.object(gpu, '_DATASET', None), patch.object(gpu, '_DATASET_AT', 0),
                  patch.object(gpu, '_DATASET_RETRY_AT', 0),
                  patch.object(gpu, '_DATASET_LOCK', asyncio.Lock()),
                  patch.object(gpu, '_DETAIL_CACHE', {}),
                  patch.object(gpu, '_DETAIL_INFLIGHT', {}),
                  patch.object(gpu, '_DATASET_TASK', None),
                  patch.object(gpu, '_client', None),
                  patch.object(gpu, '_client_loop', None),
                  patch.object(gpu, '_client_lock', None),
                  patch.object(gpu, '_client_lock_loop', None)):
            p.start()
            self.addCleanup(p.stop)

    async def test_generic_page_failure_with_empty_result_is_unavailable(self):
        pages = [ROW_4080, Exception('boom'), EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)):
            with self.assertLogs(gpu.logger, level='WARNING'):
                with self.assertRaises(gpu.GPUUnavailable):
                    await gpu.search_gpu('rtx 4090')

    async def test_deadline_stops_search_between_batches(self):
        with patch.object(gpu, '_gpu_get', AsyncMock()) as get:
            with self.assertRaises(gpu.GPUUnavailable):
                await gpu.search_gpu('rtx 4090', deadline=time.monotonic() - 1)
            get.assert_not_awaited()
        pages = iter([ROW_4090, ROW_4080, ROW_4080, ROW_4080])
        calls = 0

        async def slow_get(maker, page):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.1)
            return next(pages)

        with patch.object(gpu, '_gpu_get', side_effect=slow_get):
            with self.assertRaises(gpu.GPUUnavailable):
                await gpu.search_gpu(
                    'rtx 4090', deadline=time.monotonic() + 0.05)
        self.assertEqual(calls, 4)

    def test_results_are_ranked_and_capped(self):
        results = [{'name': f'Outro 4090 RTX {i}'} for i in range(120)]
        results += [{'name': 'GeForce RTX 4090 Ti'}, {'name': 'GeForce RTX 4090'}]
        ranked = gpu._rank(results, 'rtx 4090')
        self.assertEqual(len(ranked), 90)
        self.assertEqual([d['name'] for d in ranked[:2]],
                         ['GeForce RTX 4090', 'GeForce RTX 4090 Ti'])

    async def test_empty_dataset_is_a_failure_with_short_retry(self):
        calls = 0

        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url):
                nonlocal calls
                calls += 1
                return _StreamResp('[]')

        with patch.object(gpu.httpx, 'AsyncClient', _Client):
            with self.assertLogs(gpu.logger, level='WARNING'):
                self.assertEqual(await gpu._load_dataset(), {})
                self.assertEqual(await gpu._load_dataset(), {})
        self.assertEqual(calls, 1)
        self.assertGreater(gpu._DATASET_RETRY_AT, time.time())
        self.assertLess(gpu._DATASET_RETRY_AT, time.time() + 3600)
        self.assertEqual(gpu._DATASET_AT, 0)

    async def test_dataset_without_power_data_is_a_failure(self):
        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url):
                return _StreamResp(json.dumps(
                    [{'url': 'https://example.com/x', 'tdp': None}]))

        with patch.object(gpu.httpx, 'AsyncClient', _Client):
            with self.assertLogs(gpu.logger, level='WARNING'):
                self.assertEqual(await gpu._load_dataset(), {})
        self.assertGreater(gpu._DATASET_RETRY_AT, time.time())

    async def test_search_reaches_beyond_fifteen_pages(self):
        self.assertEqual(gpu._GPU_MAX_PAGES, 30)
        pages = [ROW_4080] * 16 + [ROW_4090, EMPTY, EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)) as get:
            results = await gpu.search_gpu('rtx 4090')
        self.assertEqual([d['name'] for d in results], ['GeForce RTX 4090'])
        self.assertEqual(get.await_count, 20)

    def test_glued_tokens_are_split(self):
        self.assertEqual(gpu._words('5060ti'), {'5060ti', '5060', 'ti'})
        self.assertIn('rtx5060', gpu._words('rtx5060'))
        self.assertEqual(gpu._terms('5060ti'), gpu._terms('5060 ti'))
        self.assertEqual(gpu._terms('rtx5060'), gpu._terms('rtx 5060'))
        self.assertTrue(gpu.is_gpu_query('rtx5060'))

    async def test_glued_query_finds_gpu(self):
        row = ROW_4090.replace('GeForce RTX 4090', 'GeForce RTX 4090 Ti')
        pages = [row, EMPTY, EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)):
            results = await gpu.search_gpu('rtx4090ti')
        self.assertEqual([d['name'] for d in results], ['GeForce RTX 4090 Ti'])

    async def test_ambiguous_maker_stops_at_first_with_results(self):
        self.assertIsNone(gpu._detect_maker(gpu._words('rx rtx 5060')))
        self.assertEqual(gpu._detect_makers(gpu._words('rx rtx 5060')),
                         ['NVIDIA', 'AMD'])
        nvidia_row = ROW_4090.replace('4090', '5060')
        amd_row = ROW_5700XT.replace('Radeon RX 5700 XT', 'Radeon RX 5060')
        called = []

        async def get(maker, page):
            called.append(maker)
            if page > 1:
                return EMPTY
            return nvidia_row if maker == 'NVIDIA' else amd_row

        with patch.object(gpu, '_gpu_get', side_effect=get):
            results = await gpu.search_gpu('rx rtx 5060')
        self.assertEqual([d['name'] for d in results], ['GeForce RTX 5060'])
        self.assertNotIn('AMD', called)

        called.clear()

        async def get_empty_first(maker, page):
            called.append(maker)
            if maker == 'NVIDIA' or page > 1:
                return EMPTY
            return amd_row

        with patch.object(gpu, '_gpu_get', side_effect=get_empty_first):
            results = await gpu.search_gpu('rx rtx 5060')
        self.assertEqual([d['name'] for d in results], ['Radeon RX 5060'])
        self.assertIn('AMD', called)

    def test_bool_tdp_is_rejected(self):
        rows = [{'url': 'https://example.com/a', 'tdp': True, 'suggestedPSU': False},
                {'url': 'https://example.com/b', 'tdp': 180, 'suggestedPSU': True}]
        self.assertEqual(gpu._build_dataset_index(rows),
                         {'https://example.com/b': {'tdp': '180 W'}})

    async def test_detail_fetch_is_singleflight(self):
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0

        class _Client(DetailsTests._Client):
            async def get(self, url, **kwargs):
                nonlocal calls
                calls += 1
                started.set()
                await release.wait()
                return DetailsTests._Resp()

        url = 'https://www.techpowerup.com/gpu-specs/geforce-rtx-4090.c3889'
        with patch.object(gpu, '_load_dataset', AsyncMock(return_value={})), \
                patch.object(gpu, '_detail_client', lambda: _Client()):
            first = asyncio.create_task(gpu.fetch_gpu_details(url))
            await asyncio.wait_for(started.wait(), 10)
            second = asyncio.create_task(gpu.fetch_gpu_details(url))
            release.set()
            results = await asyncio.gather(first, second)
        self.assertEqual(calls, 1)
        self.assertEqual(results, [{'tdp': '450 W', 'psu': '850 W'}] * 2)
        self.assertEqual(gpu._DETAIL_INFLIGHT, {})

    async def test_http_body_is_limited(self):
        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            def stream(self, method, url):
                return _StreamResp(json.dumps({'list': 'x' * 100}))

        with patch.object(gpu, '_MAX_BODY_BYTES', 10), \
                patch.object(gpu, '_client', None), \
                patch.object(gpu, '_client_loop', None), \
                patch.object(gpu.httpx, 'AsyncClient', _Client):
            with self.assertRaises(gpu.GPUUnavailable):
                await gpu._gpu_get('NVIDIA', 1)

    async def test_detail_body_is_limited(self):
        with patch.object(gpu, '_MAX_BODY_BYTES', 10), \
                patch.object(gpu, '_load_dataset', AsyncMock(return_value={})), \
                patch.object(gpu, '_detail_client', lambda: DetailsTests._Client()):
            with self.assertLogs(gpu.logger, level='WARNING'):
                self.assertEqual(
                    await gpu.fetch_gpu_details('https://example.com/x'), {})

    async def test_shared_client_is_closed_when_loop_changes(self):
        old = AsyncMock()
        old.is_closed = False
        new = AsyncMock()
        new.is_closed = False
        with patch.object(gpu, '_client', old), \
                patch.object(gpu, '_client_loop', object()), \
                patch.object(gpu.httpx, 'AsyncClient', return_value=new):
            client = await gpu._shared_client()
        self.assertIs(client, new)
        old.aclose.assert_awaited_once()

    def test_format_gpu_validates_image_and_reserves_later_fields(self):
        card = {'name': 'GeForce RTX 4090', 'image': 'javascript:alert(1)',
                'url': 'https://example.com/gpu', 'released': 'x' * 3950,
                'chip': 'y' * 200, 'bus': '', 'memory': '16 GB',
                'gpu_clock': '', 'memory_clock': '', 'shaders': ''}
        text = gpu.format_gpu(card)
        self.assertNotIn('javascript:', text)
        self.assertLessEqual(len(text), 4096)
        self.assertLessEqual(text.count('x'), 503)
        self.assertIn('yyyy', text)
        self.assertIn('16 GB', text)
        card['image'] = 'https://example.com/' + 'z' * 2000
        self.assertNotIn('z' * 100, gpu.format_gpu(card))


class Review2Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for p in (patch.object(gpu, '_DATASET', None), patch.object(gpu, '_DATASET_AT', 0),
                  patch.object(gpu, '_DATASET_RETRY_AT', 0),
                  patch.object(gpu, '_DATASET_LOCK', asyncio.Lock()),
                  patch.object(gpu, '_DETAIL_CACHE', {}),
                  patch.object(gpu, '_DETAIL_INFLIGHT', {}),
                  patch.object(gpu, '_DATASET_TASK', None),
                  patch.object(gpu, '_client', None),
                  patch.object(gpu, '_client_loop', None),
                  patch.object(gpu, '_client_lock', None),
                  patch.object(gpu, '_client_lock_loop', None)):
            p.start()
            self.addCleanup(p.stop)

    def test_rank_categories_tiebreak_and_cap_total(self):
        results = [{'name': name} for name in (
            '4090 RTX Outro', 'GeForce Outro RTX 4090 Pro',
            'GeForce Outro RTX 4090', 'Outro RTX 4090 Pro',
            'RTX 4090 Outro', 'GeForce RTX 4090 (2016)',
            'GeForce RTX 4090 (2018)', 'GeForce RTX 4090')]
        ranked = gpu._rank(results, 'rtx 4090')
        self.assertEqual([d['name'] for d in ranked], [
            'GeForce RTX 4090', 'GeForce RTX 4090 (2018)',
            'GeForce RTX 4090 (2016)', 'Outro RTX 4090 Pro',
            'RTX 4090 Outro', 'GeForce Outro RTX 4090',
            'GeForce Outro RTX 4090 Pro', '4090 RTX Outro'])
        many = [{'name': f'GeForce RTX 4090 Variante {i}'} for i in range(120)]
        ranked = gpu._rank(many, 'rtx 4090')
        self.assertEqual((len(ranked), ranked.total, ranked.truncated), (90, 120, True))

    async def test_deadline_covers_dataset_and_detail_fetch(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def load():
            started.set()
            await release.wait()
            return {}

        with patch.object(gpu, '_load_dataset_once', side_effect=load), \
                self.assertLogs(gpu.logger, level='WARNING'):
            self.assertEqual(
                await gpu._load_dataset(deadline=time.monotonic() + 0.05), {})
            task = gpu._DATASET_TASK
            release.set()
            await asyncio.wait_for(task, 10)

        started.clear()
        release.clear()

        async def slow_dataset(deadline=None):
            started.set()
            await release.wait()
            return {}

        with patch.object(gpu, '_load_dataset', side_effect=slow_dataset), \
                self.assertLogs(gpu.logger, level='WARNING'):
            details = await gpu.fetch_gpu_details(
                'https://example.com/x', deadline=time.monotonic() + 0.05)
            self.assertEqual(details, {})
            task = gpu._DETAIL_INFLIGHT['https://example.com/x']
            release.set()
            await asyncio.wait_for(task, 10)

    async def test_shared_client_creation_is_singleflight(self):
        created = []

        def factory(**kwargs):
            client = AsyncMock()
            client.is_closed = False
            created.append(client)
            return client

        with patch.object(gpu.httpx, 'AsyncClient', side_effect=factory):
            clients = await asyncio.gather(
                *[gpu._shared_client() for _ in range(10)])
        self.assertEqual(len(created), 1)
        self.assertTrue(all(client is created[0] for client in clients))

    async def test_singleflight_done_callback_retrieves_exception(self):
        started, release = asyncio.Event(), asyncio.Event()
        contexts = []
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, context: contexts.append(context))

        async def load(deadline=None):
            started.set()
            await release.wait()
            raise RuntimeError('boom')

        url = 'https://example.com/x'
        with patch.object(gpu, '_load_dataset', side_effect=load):
            caller = asyncio.create_task(gpu.fetch_gpu_details(url))
            await asyncio.wait_for(started.wait(), 10)
            task = gpu._DETAIL_INFLIGHT[url]
            caller.cancel()
            await asyncio.gather(caller, return_exceptions=True)
            release.set()
            for _ in range(100):
                if not gpu._DETAIL_INFLIGHT:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
        self.assertEqual(gpu._DETAIL_INFLIGHT, {})
        self.assertIsInstance(task.exception(), RuntimeError)
        self.assertEqual(contexts, [])

    def test_tdp_float_is_rounded_and_nonpositive_rejected(self):
        rows = [
            {'url': 'https://example.com/a', 'tdp': 180.6, 'suggestedPSU': 449.4},
            {'url': 'https://example.com/b', 'tdp': 0, 'suggestedPSU': -5},
            {'url': 'https://example.com/c', 'tdp': '75.5', 'suggestedPSU': 0.4},
        ]
        self.assertEqual(gpu._build_dataset_index(rows), {
            'https://example.com/a': {'tdp': '181 W', 'psu': '449 W'},
            'https://example.com/c': {'tdp': '76 W'},
        })
        detail = ('<dl><dt>TDP:</dt><dd>180.6 W</dd>'
                  '<dt>Suggested PSU:</dt><dd>0 W</dd></dl>')
        self.assertEqual(gpu._parse_gpu_details(detail), {'tdp': '181 W'})

    async def test_empty_cell_does_not_shift_columns_and_empty_id_dedupes(self):
        row = ('<tr><td><div class="item-name">'
               '<a href="/">GeForce RTX 4090</a></div></td>'
               '<td></td><td>24 GB</td><td>2520 MHz</td>'
               '<td>1313 MHz</td><td>16384</td></tr>')
        found, _total = gpu._parse_gpu_rows(row, {'rtx', '4090'})
        self.assertEqual(found[0]['id'], '')
        self.assertEqual(found[0]['bus'], '')
        self.assertEqual(found[0]['memory'], '24 GB')
        self.assertEqual(found[0]['gpu_clock'], '2520 MHz')
        other = row.replace('GeForce RTX 4090', 'GeForce RTX 4090 Ti')
        pages = [row + other, EMPTY, EMPTY, EMPTY]
        with patch.object(gpu, '_gpu_get', AsyncMock(side_effect=pages)):
            results = await gpu.search_gpu('rtx 4090')
        self.assertEqual({d['name'] for d in results},
                         {'GeForce RTX 4090', 'GeForce RTX 4090 Ti'})

    async def test_empty_and_blocked_detail_cache_is_short(self):
        self.assertLessEqual(gpu._DETAIL_EMPTY_TTL, 600)
        gpu._detail_cache_put('https://example.com/empty', {})
        expires = gpu._DETAIL_CACHE['https://example.com/empty'][1]
        self.assertLessEqual(expires, time.time() + 600)

        class _BlockedResp(DetailsTests._Resp):
            status_code = 403

        class _BlockedClient(DetailsTests._Client):
            async def get(self, url, **kwargs):
                return _BlockedResp()

        url = 'https://example.com/blocked'
        with patch.object(gpu, '_load_dataset', AsyncMock(return_value={})), \
                patch.object(gpu, '_detail_client', lambda: _BlockedClient()), \
                self.assertLogs(gpu.logger, level='WARNING'):
            self.assertEqual(await gpu.fetch_gpu_details(url), {})
        self.assertLessEqual(gpu._DETAIL_CACHE[url][1], time.time() + 600)

    def test_format_gpu_robust_and_reserves_tdp(self):
        self.assertIn('Placa de vídeo', gpu.format_gpu(None))
        self.assertIn('Placa de vídeo', gpu.format_gpu({}))
        self.assertIn('Placa de vídeo', gpu.format_gpu(
            {'name': None}, details='quebrado'))
        card = {'name': 'GeForce RTX 4090', 'released': 'x' * 5000,
                'chip': 'AD102', 'memory': '24 GB'}
        text = gpu.format_gpu(card, {'tdp': '450 W', 'psu': 850})
        self.assertLessEqual(len(text), 4096)
        self.assertLessEqual(text.count('x'), 503)
        self.assertIn('AD102', text)
        self.assertIn('450 W', text)
        self.assertIn('850', text)

    async def test_dataset_future_timestamps_are_ignored(self):
        gpu._DATASET = {'https://example.com/old': {'tdp': '1 W'}}
        gpu._DATASET_AT = time.time() + 30 * 86400
        gpu._DATASET_RETRY_AT = time.time() + 30 * 86400
        self.assertEqual(gpu._sane_timestamp(gpu._DATASET_AT), 0)

        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url):
                return _StreamResp(json.dumps(DATASET_ROWS))

        with patch.object(gpu.httpx, 'AsyncClient', _Client):
            index = await gpu._load_dataset()
        self.assertIn(
            'https://www.techpowerup.com/gpu-specs/geforce-rtx-5060-ti-16-gb.c4292',
            index)


class FabricanteTests(unittest.TestCase):
    def test_fabricante_sozinho_dispara_gpu(self):
        self.assertTrue(gpu.is_gpu_query('nvidia 5060 ti'))
        self.assertTrue(gpu.is_gpu_query('amd 7800 xt'))
