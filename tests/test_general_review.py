"""Regressões da revisão completa: isolamento, sessões, banco, rotinas e legendas."""
import asyncio
import inspect
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from dispatch import MessageUpdateProcessor
from games import safe_name, memoria, minas, velha, damas, forca
from media import downloader as dl, fastpath, kang, social, youtube
from misc import gsmarena as gsm
import rotina
import utils
import lobby


def update(mid=1, chat=-1):
    return NS(effective_message=NS(chat_id=chat, message_id=mid))


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_game_does_not_block_other_message_in_same_chat(self):
        processor = MessageUpdateProcessor(4)
        started, release = asyncio.Event(), asyncio.Event()
        order = []
        async def first():
            started.set()
            await release.wait()
            order.append('first')
        async def second():
            order.append('second')
        slow = asyncio.create_task(processor.process_update(update(), first()))
        await asyncio.wait_for(started.wait(), 10)
        await asyncio.wait_for(processor.process_update(update(2), second()), 10)
        self.assertEqual(order, ['second'])
        release.set()
        await slow
        self.assertEqual(processor._messages, {})

    async def test_clicks_on_same_board_are_ordered(self):
        processor = MessageUpdateProcessor(4)
        started, release = asyncio.Event(), asyncio.Event()
        order = []
        async def first():
            started.set()
            await release.wait()
            order.append(1)
        async def next_click(number):
            order.append(number)
        first_task = asyncio.create_task(processor.process_update(update(), first()))
        await started.wait()
        others = [asyncio.create_task(processor.process_update(update(), next_click(n))) for n in (2, 3)]
        await asyncio.sleep(0)
        self.assertEqual(order, [])
        release.set()
        await asyncio.gather(first_task, *others)
        self.assertEqual(order, [1, 2, 3])
        self.assertEqual(processor._messages, {})

    async def test_cancelled_waiter_closes_unused_coroutine_and_releases_lock(self):
        processor = MessageUpdateProcessor(3)
        started, release = asyncio.Event(), asyncio.Event()
        async def first():
            started.set()
            await release.wait()
        async def second():
            self.fail('Um clique cancelado não deve ser executado')
        task = asyncio.create_task(processor.process_update(update(), first()))
        await started.wait()
        pending = second()
        waiter = asyncio.create_task(processor.process_update(update(), pending))
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        self.assertEqual(inspect.getcoroutinestate(pending), inspect.CORO_CLOSED)
        release.set()
        await task
        self.assertEqual(processor._messages, {})

    async def test_failure_does_not_keep_message_locked(self):
        processor = MessageUpdateProcessor(2)
        async def fail():
            raise ValueError('test')
        with self.assertRaises(ValueError):
            await processor.process_update(update(), fail())
        completed = AsyncMock()
        await processor.process_update(update(), completed())
        completed.assert_awaited_once()
        self.assertEqual(processor._messages, {})

    async def test_global_concurrency_is_bounded_and_non_message_updates_work(self):
        processor = MessageUpdateProcessor(2)
        active, peak = 0, 0
        async def work():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
        await asyncio.gather(*(processor.process_update(update(n), work()) for n in range(6)))
        self.assertEqual(peak, 2)
        await processor.process_update(NS(effective_message=None), work())


class CaptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_caption_matches_media_and_real_title_is_preserved(self):
        for kinds, title, expected in ((['photo'], 'video', 'Foto'),
                                       (['photo', 'photo'], 'Mídia', 'Fotos'),
                                       (['video'], 'video', 'Vídeo'),
                                       (['photo', 'video'], 'video', 'Álbum de fotos e vídeos'),
                                       (['photo'], 'Minha viagem', 'Minha viagem')):
            sent = [NS(photo=[NS(file_id='photo')]) if kind == 'photo' else NS(video=NS(file_id='video'))
                    for kind in kinds]
            bot = NS(send_photo=AsyncMock(return_value=sent[0]), send_video=AsyncMock(return_value=sent[0]),
                     send_media_group=AsyncMock(return_value=sent))
            async def download(client, item, url, path):
                Path(path).write_bytes(b'media')
            async def send(factory, *args):
                return await factory()
            with self.subTest(kinds=kinds, title=title), \
                    patch.object(dl, '_download_post_item', side_effect=download), \
                    patch.object(dl, 'send_with_retry', side_effect=send), patch.object(fastpath, 'set_cached'):
                await dl._send_post_media(NS(bot=bot), 1, NS(delete=AsyncMock()), title,
                                         'https://instagram.com/p/ABC/',
                                         [social.PostMedia(kind, 'https://scontent.cdninstagram.com/file') for kind in kinds], Mock())
            if len(kinds) == 1:
                method = bot.send_photo if kinds[0] == 'photo' else bot.send_video
                caption = method.call_args.kwargs['caption']
            else:
                caption = bot.send_media_group.call_args.kwargs['media'][0].caption
            self.assertRegex(caption, rf'^✅ \*\*{expected}\*\*\n⏱️ ⬇️ \d+s$')


class ScoreAndRoutineTests(unittest.IsolatedAsyncioTestCase):
    def test_legacy_score_names_are_sanitized_when_rendered(self):
        cases = ((memoria, '_top5', [('Nome\\', 8, 20)], memoria._texto_placar),
                 (minas, '_top5', [('Nome\\', 20)], minas._texto_placar),
                 (velha, 'leaderboard', [('Nome\\', 1, 0, 0)], velha._texto_placar),
                 (damas, 'leaderboard', [('Nome\\', 1, 0, 0)], damas._texto_placar),
                 (forca, 'leaderboard', [('Nome\\', 1, 0, 0)], forca._texto_placar_f))
        for module, name, result, render in cases:
            with self.subTest(module=module.__name__), patch.object(module, name, return_value=result):
                self.assertNotIn('\\', render())
        self.assertNotIn('\\', rotina._fmt_top('Ranking', [('Nome\\', 3)]))

    def test_names_cannot_escape_markdown_or_inject_lines(self):
        for sanitizer in (safe_name, memoria._safe, minas._safe, velha._safe,
                          damas._safe, forca._safe_nome, rotina._safe):
            with self.subTest(sanitizer=sanitizer):
                name = sanitizer('Ana\\\n*_[`teste]')
                self.assertNotIn('\\', name)
                self.assertNotIn('\n', name)
                self.assertNotIn('*', name)
                self.assertNotIn('[', name)
                self.assertTrue(sanitizer('\\*'))

    async def test_concurrent_records_keep_best_result(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.object(memoria, 'DB_MEM', str(Path(td, 'memory.db'))), \
                patch.object(minas, 'DB_MINAS', str(Path(td, 'mines.db'))):
            await asyncio.gather(*(asyncio.to_thread(memoria._salva_recorde, 1, 'Jogador', moves, seconds)
                                   for moves, seconds in ((9, 40), (8, 60), (9, 20), (8, 35))))
            self.assertEqual(memoria._top5(), [('Jogador', 8, 35)])
            await asyncio.gather(*(asyncio.to_thread(minas._salva_recorde, 1, 'Jogador', seconds)
                                   for seconds in (20, 10, 30, 15)))
            self.assertEqual(minas._top5(), [('Jogador', 10)])

    def test_unavailable_scoreboard_has_a_recoverable_message(self):
        for module in (memoria, minas):
            with patch.object(module, '_top5', side_effect=sqlite3.OperationalError('locked')):
                self.assertIn('Tente novamente', module._texto_placar())

    def test_ranking_uses_latest_name_and_correct_sum(self):
        with tempfile.TemporaryDirectory() as td, patch.object(rotina, 'DB_ROT', str(Path(td, 'routine.db'))):
            rotina._registrar_msg(-1, 'group', 'Grupo', 1, 'Antigo', '2026-10-18')
            rotina._registrar_msg(-1, 'group', 'Grupo', 1, 'Novo', '2026-10-19')
            rotina._registrar_msg(-1, 'group', 'Grupo', 1, 'Novo', '2026-10-19')
            with patch.object(rotina.time, 'time', return_value=1792422000):
                self.assertEqual(rotina._top(-1, 7), [('Novo', 3)])

    async def test_counting_runs_database_work_in_another_thread(self):
        loop_thread = threading.get_ident()
        threads = []
        msg = NS(from_user=NS(id=1, is_bot=False, first_name='Nome'))
        upd = NS(message=msg, effective_chat=NS(id=-1, type='group', title='Grupo'))
        with patch.object(rotina, '_registrar_msg', side_effect=lambda *args: threads.append(threading.get_ident())):
            await rotina.contar_msg(upd, NS())
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], loop_thread)

    def test_schedule_tolerates_small_delays_without_matching_past_days(self):
        self.assertEqual(rotina._horario_pendente('12:00', ('12:00', '20:00')), '12:00')
        self.assertEqual(rotina._horario_pendente('12:04', ('12:00', '20:00')), '12:00')
        self.assertEqual(rotina._horario_pendente('13:59', ('12:00', '20:00')), '12:00')
        self.assertIsNone(rotina._horario_pendente('14:00', ('12:00', '20:00')))
        self.assertEqual(
            rotina._horario_pendente('23:30', ('09:00',), rotina._JANELA_DIA_MIN), '09:00')
        self.assertIsNone(rotina._horario_pendente('11:59', ('12:00',)))
        self.assertIsNone(rotina._horario_pendente('00:02', ('23:59',)))

    async def test_delayed_scheduler_sends_once_for_the_original_slot(self):
        clock = [time.struct_time((2026, 10, 19, 12, minute, 0, 0, 292, 0)) for minute in (2, 3)]
        calls = 0
        real_sleep = asyncio.sleep
        async def pause(*args):
            nonlocal calls
            calls += 1
            await real_sleep(0.05)
            if calls == 2:
                raise asyncio.CancelledError
        bot = NS(send_message=AsyncMock())
        with tempfile.TemporaryDirectory() as td, \
                patch.object(rotina, 'DB_ROT', str(Path(td) / 'rotina.db')), \
                patch.object(rotina, '_DB_SCHEMA_PATHS', set()), \
                patch.object(rotina.time, 'gmtime', side_effect=lambda *args: clock[min(calls, 1)]), \
                patch.object(rotina.asyncio, 'sleep', side_effect=pause), \
                patch.object(rotina, '_chats_grupo', return_value=[-1]), \
                patch.object(rotina, '_top', return_value=[('Nome', 3)]):
            with self.assertRaises(asyncio.CancelledError):
                await rotina.rotina_loop(NS(bot=bot))
        bot.send_message.assert_awaited_once()

    async def test_ranking_falha_transitoria_libera_slot_e_nao_duplica(self):
        clock = time.struct_time((2026, 10, 19, 12, 2, 0, 0, 292, 0))
        calls = 0
        real_sleep = asyncio.sleep
        async def pause(*args):
            nonlocal calls
            calls += 1
            await real_sleep(0.05)
            if calls == 4:
                raise asyncio.CancelledError
        enviados = []
        falhas = {-1: 1}
        async def send(chat_id, text, parse_mode=None):
            if falhas.get(chat_id):
                falhas[chat_id] -= 1
                raise RuntimeError("rede caiu")
            enviados.append(chat_id)
        bot = NS(send_message=AsyncMock(side_effect=send))
        relogio = [1000000.0]
        def avancar():
            relogio[0] += 61
            return relogio[0]
        with tempfile.TemporaryDirectory() as td, \
                patch.object(rotina, 'DB_ROT', str(Path(td) / 'rotina.db')), \
                patch.object(rotina.time, 'time', side_effect=avancar), \
                patch.object(rotina.time, 'gmtime', return_value=clock), \
                patch.object(rotina.asyncio, 'sleep', side_effect=pause), \
                patch.object(rotina, '_chats_grupo', return_value=[-1, -2]), \
                patch.object(rotina, '_top', return_value=[('Nome', 3)]):
            with self.assertRaises(asyncio.CancelledError):
                await rotina.rotina_loop(NS(bot=bot))
        self.assertEqual(sorted(enviados), [-2, -1])


class SearchSessionTests(unittest.IsolatedAsyncioTestCase):

    def gsm_query(self, action):
        return NS(data=action, from_user=NS(id=1), answer=AsyncMock(),
                  message=NS(delete=AsyncMock()), edit_message_text=AsyncMock())

    async def test_double_click_fetches_specs_only_once(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def fetch(device):
            started.set()
            await release.wait()
            return {'name': 'Phone', 'image': '', 'url': 'https://m.gsmarena.com/phone.php', 'details': {}}
        entry = {'owner': 1, 'ts': time.time(), 'results': [{'id': 'phone', 'name': 'Phone'}]}
        first, second = self.gsm_query('gsm_d|0|1|s'), self.gsm_query('gsm_d|0|1|s')
        with patch.object(gsm, '_searches', {'s': entry}), patch.object(gsm, '_inflight', set()), \
                patch.object(gsm, 'fetch_device', side_effect=fetch) as fetcher:
            running = asyncio.create_task(gsm.gsm_callback(NS(callback_query=first), NS()))
            await started.wait()
            await gsm.gsm_callback(NS(callback_query=second), NS())
            self.assertIn('carregada', second.answer.call_args.args[0])
            release.set()
            await running
            self.assertEqual(gsm._inflight, set())
        fetcher.assert_awaited_once()
        second.edit_message_text.assert_not_awaited()

    async def test_closing_during_fetch_does_not_recreate_panel(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def fetch(device):
            started.set()
            await release.wait()
            return {}
        entry = {'owner': 1, 'ts': time.time(), 'results': [{'id': 'phone', 'name': 'Phone'}]}
        first, close = self.gsm_query('gsm_d|0|1|s'), self.gsm_query('gsm_x|0|1|s')
        with patch.object(gsm, '_searches', {'s': entry}), patch.object(gsm, '_inflight', set()), \
                patch.object(gsm, 'fetch_device', side_effect=fetch):
            running = asyncio.create_task(gsm.gsm_callback(NS(callback_query=first), NS()))
            await started.wait()
            await gsm.gsm_callback(NS(callback_query=close), NS())
            release.set()
            await running
        first.edit_message_text.assert_not_awaited()
        close.message.delete.assert_awaited_once()

    async def test_youtube_search_deduplicates_user_and_releases_on_failure(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def search(*args):
            started.set()
            await release.wait()
            raise ValueError('test')
        message = NS(reply_text=AsyncMock())
        upd = NS(message=message, effective_user=NS(id=1))
        with patch.object(youtube, '_searching', set()), patch.object(youtube, '_cmd_yt', side_effect=search) as searcher:
            first = asyncio.create_task(youtube.cmd_yt(upd, NS(args=['musica'])))
            await started.wait()
            await youtube.cmd_yt(upd, NS(args=['musica']))
            self.assertIn('andamento', message.reply_text.call_args.args[0])
            release.set()
            with self.assertRaises(ValueError):
                await first
            self.assertEqual(youtube._searching, set())
        searcher.assert_awaited_once()

    async def test_youtube_members_only_link_has_specific_message(self):
        status = NS(edit_text=AsyncMock(), delete=AsyncMock())
        message = NS(reply_text=AsyncMock(return_value=status))
        upd = NS(message=message, effective_user=NS(id=7))
        erro = "ERROR: [youtube] SWJ_kwoKXao: Join this channel to get access to members-only content like this video, and other exclusive perks."
        with patch.object(youtube, "yt_buscar", AsyncMock(side_effect=Exception(erro))):
            await youtube._cmd_yt(upd, NS(args=["https://www.youtube.com/watch?v=SWJ_kwoKXao"]))
        texto = status.edit_text.call_args.args[0]
        self.assertIn("membros", texto)
        self.assertNotIn("Join this channel", texto)

    async def test_youtube_long_queries_do_not_launch_a_search(self):
        upd = NS(message=NS(reply_text=AsyncMock()), effective_user=NS(id=1))
        with patch.object(youtube, '_cmd_yt', AsyncMock()) as search:
            await youtube.cmd_yt(upd, NS(args=['x' * 201]))
        search.assert_not_awaited()

    async def test_youtube_empty_search_does_not_try_every_word(self):
        with patch.object(youtube, 'YOUTUBE_API_KEY', ''), \
                patch.object(youtube, 'yt_search_ydl', AsyncMock(return_value={'entries': []})) as search:
            results, _ = await youtube.yt_buscar('uma busca muito grande com muitas palavras sem qualquer resultado')
        self.assertEqual(results, [])
        self.assertEqual(search.await_count, 3)


class AdminAndKangTests(unittest.IsolatedAsyncioTestCase):
    async def test_refused_forca_does_not_expire_the_entire_games_lobby(self):
        query = NS(data='lb_forca', from_user=NS(id=1, first_name='Nome'),
                   message=NS(chat=NS(id=-1), message_id=20),
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        active = NS(created_at=time.time(), finished_at=None, jogo_encerrado=False)
        with patch.object(lobby, 'donos_lobby', {(-1, 20): 1}), \
                patch.object(lobby, '_donos_lobby_ts', {(-1, 20): time.time()}), \
                patch.object(forca, 'jogos_ativos', {1: active}):
            await lobby.callback_lobby(NS(callback_query=query), NS())
            self.assertEqual(lobby.donos_lobby[(-1, 20)], 1)
        query.edit_message_text.assert_not_awaited()
        self.assertIn('andamento', query.answer.call_args.args[0])

    async def test_stickers_start_link_opens_pack_panel_only_in_private(self):
        import main
        upd = NS(message=NS(reply_text=AsyncMock()), effective_chat=NS(type='private'))
        with patch.object(main, 'cmd_kang', AsyncMock()) as open_panel:
            await main.cmd_start(upd, NS(args=['stickers']))
            open_panel.assert_awaited_once()
            upd.effective_chat.type = 'group'
            await main.cmd_start(upd, NS(args=['stickers']))
            self.assertEqual(open_panel.await_count, 1)
        upd.message.reply_text.assert_awaited_once()

    async def test_sticker_conversion_limit_releases_slots_after_cancellation(self):
        started, release = asyncio.Event(), asyncio.Event()
        count = 0
        async def prepare(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 4:
                started.set()
            await release.wait()
        def request(uid):
            return NS(message=NS(from_user=NS(id=uid), reply_text=AsyncMock()))
        fifth = request(5)
        with patch.object(kang, '_preparing', 0), patch.object(kang, '_cmd_kang', side_effect=prepare) as process:
            tasks = [asyncio.create_task(kang.cmd_kang(request(uid), NS())) for uid in range(1, 5)]
            await started.wait()
            await kang.cmd_kang(fifth, NS())
            self.assertIn('preparando', fifth.message.reply_text.call_args.args[0])
            self.assertEqual(process.await_count, 4)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.assertEqual(kang._preparing, 0)

    async def test_hardware_collection_runs_off_loop_and_keeps_owner_check(self):
        threads = []
        upd = NS(message=NS(reply_text=AsyncMock()), effective_user=NS(id=1))
        def collect():
            threads.append(threading.get_ident())
            return 'hardware'
        with patch.object(utils, '_dono', return_value=True), patch.object(utils, '_specs_text', side_effect=collect):
            await utils.cmd_specs(upd, NS())
        self.assertNotEqual(threads[0], threading.get_ident())
        upd.message.reply_text.assert_awaited_once_with('hardware')
        with patch.object(utils, '_dono', return_value=False), patch.object(utils, '_specs_text') as collect:
            await utils.cmd_specs(upd, NS())
        collect.assert_not_called()

    async def test_pack_owner_check_remains_before_remote_operations(self):
        threads = []
        bot = NS(get_sticker_set=AsyncMock(), add_sticker_to_set=AsyncMock())
        def denied(*args):
            threads.append(threading.get_ident())
            return False
        with patch.object(kang, '_owns_pack', side_effect=denied):
            with self.assertRaises(PermissionError):
                await kang._save_prepared(bot, NS(id=1), 'other_pack', {})
        self.assertNotEqual(threads[0], threading.get_ident())
        bot.get_sticker_set.assert_not_awaited()
        bot.add_sticker_to_set.assert_not_awaited()

    def test_sticker_image_bomb_rejected_before_decoding_pixels(self):
        with patch.object(kang.Image, 'open') as open_image:
            open_image.return_value.__enter__.return_value = NS(width=10000, height=10000)
            with self.assertRaisesRegex(ValueError, 'grande demais'):
                kang.resize_static(b'image')

    async def test_speed_fallback_cancels_old_streams_before_starting_new_ones(self):
        active = 0
        old_started = 0
        old_closed = 0
        testcase = self
        class Stream:
            def __init__(self, old, index):
                self.old, self.index = old, index
            async def __aenter__(self):
                nonlocal active
                if self.old:
                    active += 1
                return self
            async def __aexit__(self, *args):
                nonlocal active, old_closed
                if self.old:
                    active -= 1
                    old_closed += 1
            def raise_for_status(self):
                pass
            async def aiter_bytes(self, *args):
                if self.old:
                    if self.index == 0:
                        await asyncio.sleep(0)
                        raise RuntimeError('offline')
                    await asyncio.Event().wait()
                yield b'data'
        class Client:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass
            async def get(self, *args, **kwargs):
                return NS()
            def stream(self, method, url):
                nonlocal old_started
                old = 'cachefly' in url
                index = old_started
                if old:
                    old_started += 1
                else:
                    testcase.assertEqual(active, 0)
                    testcase.assertEqual(old_closed, 6)
                return Stream(old, index)
        status = NS(edit_text=AsyncMock())
        upd = NS(effective_user=NS(id=1), message=NS(reply_text=AsyncMock(return_value=status)))
        with patch.object(utils, '_dono', return_value=True), patch.object(utils.httpx, 'AsyncClient', return_value=Client()):
            await utils.cmd_speed(upd, NS())
        self.assertEqual(active, 0)
        self.assertIn('Mbps', status.edit_text.call_args.args[0])
