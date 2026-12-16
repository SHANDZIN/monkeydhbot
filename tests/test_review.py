"""Regressões da revisão geral: qualidade, concorrência, placares e configuração."""
import asyncio
import json
import io
import os
from pathlib import Path
import sqlite3
import shutil
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
import httpx

from diagnostics import redact
from games import scores, velha, damas, forca
from media import downloader as dl, fastpath, youtube, kang
import rotina
import settings
import utils


class ApiSettingsTests(unittest.TestCase):
    def test_local_mode_and_url_are_normalized_together(self):
        for flag in ('true', ' TRUE ', '1', 'yes'):
            with patch.dict(os.environ, {'USE_LOCAL_API': flag, 'LOCAL_API_URL': ' http://127.0.0.1:8081/ '}):
                self.assertEqual(settings.telegram_api_config(), (True, 'http://127.0.0.1:8081', 1900))
        with patch.dict(os.environ, {'USE_LOCAL_API': 'false', 'LOCAL_API_URL': 'invalid'}):
            self.assertEqual(settings.telegram_api_config(), (False, 'https://api.telegram.org', 48))

    def test_invalid_local_urls_are_rejected_before_starting_bot(self):
        for url in ('file:///etc/passwd', 'localhost:8081', 'http://user:pass@localhost:8081',
                    'http://localhost:invalid', 'http://localhost:0', 'http://localhost/?token=x', 'http://localhost/#fragment'):
            with patch.dict(os.environ, {'USE_LOCAL_API': 'true', 'LOCAL_API_URL': url}):
                with self.assertRaises(ValueError, msg=url):
                    settings.telegram_api_config()

    def test_local_api_hash_is_redacted_in_logs_and_urls(self):
        secret = 'a' * 32
        with patch.dict(os.environ, {'TELEGRAM_API_HASH': secret}):
            self.assertNotIn(secret, redact(f'failed with {secret}'))
        self.assertNotIn(secret, redact(f'TELEGRAM_API_HASH={secret}'))
        self.assertNotIn(secret, redact(f'https://example.com/?api_hash={secret}&ok=1'))


class QualityCacheTests(unittest.TestCase):
    def test_old_m4a_and_low_bitrate_audio_are_not_reused_as_new_mp3(self):
        with tempfile.TemporaryDirectory() as td, patch.object(fastpath, 'DB_PATH', str(Path(td, 'cache.db'))):
            connection = fastpath._db()
            try:
                for key in ('https://example.com/a', json.dumps(['https://example.com/a', 'audio', None])):
                    connection.execute('INSERT INTO cache VALUES (?, ?, ?, ?)', (key, 'old-m4a', 'audio', time.time()))
                connection.commit()
            finally:
                connection.close()
            self.assertIsNone(fastpath.get_cached_kind('https://example.com/a', 'audio'))
            fastpath.set_cached('https://example.com/a', 'new-mp3', 'audio')
            self.assertEqual(fastpath.get_cached_kind('https://example.com/a', 'audio'), 'new-mp3')

    def test_local_video_does_not_reuse_compressed_cloud_video(self):
        with tempfile.TemporaryDirectory() as td, patch.object(fastpath, 'DB_PATH', str(Path(td, 'cache.db'))):
            for resolution in (None, '720', '1080'):
                with patch.object(fastpath, 'USE_LOCAL_API', False):
                    fastpath.set_cached('https://example.com/a', 'cloud', 'video', resolution)
                with patch.object(fastpath, 'USE_LOCAL_API', True):
                    self.assertIsNone(fastpath.get_cached_kind('https://example.com/a', 'video', resolution))
                    fastpath.set_cached('https://example.com/a', 'original', 'video', resolution)
                    self.assertEqual(fastpath.get_cached_kind('https://example.com/a', 'video', resolution), 'original')


class LocalVideoTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_mode_never_tries_to_compress_oversized_video(self):
        async def extract(url, opts, download, **kwargs):
            if download:
                with Path(opts['outtmpl'].replace('%(ext)s', 'mp4')).open('wb') as source:
                    source.truncate(49 * 1024 * 1024)
            return {'ext': 'mp4', 'title': 'sample', 'duration': 60}
        bot = NS(send_video=AsyncMock(), send_document=AsyncMock())
        with patch.object(dl, 'USE_LOCAL_API', True), patch.object(dl, 'MAX_UPLOAD_MB', 48), \
                patch.object(dl, 'base_ydl_opts', side_effect=lambda extra=None, url=None: dict(extra or {})), \
                patch.object(dl, 'has_ffmpeg', return_value=True), patch.object(dl, 'has_aria2c', return_value=False), \
                patch.object(dl, 'pode_usar_cookies', return_value=False), \
                patch.object(dl, '_extract_info_async', side_effect=extract), \
                patch.object(dl, '_comprimir', AsyncMock()) as compress, patch.object(dl, 'edit_status', AsyncMock()) as status:
            self.assertFalse(dl._fits_budget(49, 60, 'video'))
            await dl._process_download(NS(effective_chat=NS(id=1)), NS(bot=bot),
                                       'https://youtube.com/watch?v=abcdefghijk', NS(), 'video', '720', 'sample', Mock())
        compress.assert_not_awaited()
        bot.send_video.assert_not_awaited()
        bot.send_document.assert_not_awaited()
        self.assertIn('Arquivo muito grande', status.call_args.args[1])

    async def test_compression_helper_also_refuses_local_mode(self):
        with patch.object(dl, 'USE_LOCAL_API', True), patch.object(dl, '_run_ffmpeg', AsyncMock()) as ffmpeg:
            self.assertIsNone(await dl._comprimir('/fake/input.mp4', '/fake', 60))
        ffmpeg.assert_not_awaited()

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg/ffprobe indisponível')
    async def test_real_mp3_has_audio_codec_stereo_and_music_tags(self):
        with tempfile.TemporaryDirectory() as td:
            source = str(Path(td, 'source.m4a'))
            await dl._run_ffmpeg(['ffmpeg', '-nostdin', '-y', '-loglevel', 'error', '-f', 'lavfi',
                                  '-i', 'sine=frequency=440:duration=1', '-ac', '2', '-ar', '44100', source], timeout=15)
            output = await dl._prepare_mp3(source, td, 'Música de teste', {'artist': 'Artista'})
            probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                                    'stream=codec_name,channels,sample_rate:format_tags=title,artist',
                                    '-of', 'json', output], capture_output=True, text=True, check=True)
            data = json.loads(probe.stdout)
            self.assertEqual(data['streams'][0], {'codec_name': 'mp3', 'sample_rate': '44100', 'channels': 2})
            self.assertEqual(data['format']['tags']['title'], 'Música de teste')
            self.assertEqual(data['format']['tags']['artist'], 'Artista')

    async def test_invalid_thumbnail_is_discarded_instead_of_breaking_music_upload(self):
        response = httpx.Response(200, content=b'<html>not an image</html>')
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response))
        with tempfile.TemporaryDirectory() as td, patch.object(dl, '_dns_publico', AsyncMock(return_value=True)), patch.object(dl.httpx, 'AsyncClient', return_value=client):
            self.assertIsNone(await dl._audio_thumbnail({'thumbnail': 'https://example.com/image.jpg'}, td))

    async def test_valid_cover_is_converted_to_telegram_jpeg(self):
        from PIL import Image
        content = io.BytesIO()
        Image.new('RGBA', (1000, 500), (255, 0, 0, 120)).save(content, 'PNG')
        response = httpx.Response(200, content=content.getvalue())
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response))
        with tempfile.TemporaryDirectory() as td, patch.object(dl, '_dns_publico', AsyncMock(return_value=True)), patch.object(dl.httpx, 'AsyncClient', return_value=client):
            output = await dl._audio_thumbnail({'thumbnail': 'https://example.com/image.png'}, td)
            with Image.open(output) as image:
                self.assertEqual(image.format, 'JPEG')
                self.assertEqual(image.size, (320, 160))

    async def test_oversized_conversion_is_stopped_without_sending_truncated_audio(self):
        stopped = asyncio.Event()
        async def encode(cmd, timeout):
            with Path(cmd[-1]).open('wb') as output:
                output.truncate(2 * 1024 * 1024)
            try:
                await asyncio.Future()
            finally:
                stopped.set()
        with tempfile.TemporaryDirectory() as td, patch.object(dl, 'has_ffmpeg', return_value=True), \
                patch.object(dl, 'MAX_UPLOAD_MB', 1), patch.object(dl, '_run_ffmpeg', side_effect=encode):
            with self.assertRaises(dl.AudioTooLargeError):
                await dl._prepare_mp3(str(Path(td, 'input.m4a')), td, 'sample', {})
            self.assertTrue(stopped.is_set())


class ScoreTests(unittest.TestCase):
    def test_all_players_are_written_together_and_bot_has_no_score(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td, 'scores.db'))
            self.assertTrue(scores.register(path, [(1, 'Winner', 'v'), (2, 'Loser', 'd'), (0, 'Bot', 'v')]))
            self.assertEqual(scores.leaderboard(path), [('Winner', 1, 0, 0), ('Loser', 0, 0, 1)])
            self.assertTrue(scores.register(path, [(1, 'Renamed', 'e')]))
            self.assertEqual(scores.leaderboard(path)[0], ('Renamed', 1, 1, 0))

    def test_failure_on_second_player_rolls_back_the_first_player(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td, 'scores.db'))
            connection = scores._connect(path)
            try:
                connection.execute("CREATE TRIGGER reject_loser BEFORE INSERT ON placar WHEN NEW.user_id=2 "
                                   "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END")
                connection.commit()
            finally:
                connection.close()
            self.assertFalse(scores.register(path, [(1, 'Winner', 'v'), (2, 'Loser', 'd')]))
            self.assertEqual(scores.leaderboard(path), [])

    def test_database_failure_does_not_prevent_finished_games(self):
        with patch.object(scores, '_connect', side_effect=sqlite3.OperationalError('locked')):
            game = {'board': ['X', 'X', 'X', 'O', 'O', ' ', ' ', ' ', ' '], 'turn': 'X',
                    'x_id': 1, 'o_id': 2, 'x_nome': 'A', 'o_nome': 'B', 'status': 'playing'}
            velha._apos_jogada(game, registrar=True)
            self.assertEqual(game['status'], 'over')
            self.assertIn('Não consegui salvar', game['resultado'])
            board = [' '] * 64
            board[42], board[35] = 'w', 'b'
            game = {'board': board, 'turn': 'w', 'w_id': 1, 'b_id': 2, 'w_nome': 'A', 'b_nome': 'B',
                    'status': 'playing', 'travada': None, 'sem_cap': 0}
            damas._fazer_passo(game, (42, 28, 35), registrar=True)
            self.assertEqual(game['status'], 'over')
            self.assertIn('Não consegui salvar', game['resultado'])
            self.assertFalse(forca._reg_f(1, 'A', 'v'))
            self.assertIn('Não consegui consultar', forca._texto_placar_f())


class MaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_cannot_interrupt_an_update(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def command(*args, **kwargs):
            entered.set()
            await release.wait()
            return 1, 'simulated failure'
        message = NS(reply_text=AsyncMock(return_value=NS(edit_text=AsyncMock())))
        update = NS(effective_user=NS(id=1), message=message)
        with patch.object(rotina, 'owner_id', return_value=1), patch.object(rotina, '_maintenance_busy', False), \
                patch.object(rotina, '_run_command', side_effect=command), patch.object(rotina, '_restart_process', AsyncMock()) as restart:
            task = asyncio.create_task(rotina.cmd_atualizar(update, NS()))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                await rotina.cmd_restart(update, NS())
                self.assertIn('em andamento', message.reply_text.call_args.args[0])
                restart.assert_not_awaited()
            finally:
                release.set()
                await task
            self.assertFalse(rotina._maintenance_busy)

    async def test_cancellation_kills_update_subprocess_before_returning(self):
        entered = asyncio.Event()
        calls = 0
        async def communicate():
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await asyncio.Future()
            return b'', None
        process = NS(communicate=AsyncMock(side_effect=communicate), kill=Mock(), returncode=0)
        with patch.object(rotina.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)):
            task = asyncio.create_task(rotina._run_command(['fake'], timeout=60))
            await asyncio.wait_for(entered.wait(), 10)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        process.kill.assert_called_once()
        self.assertEqual(process.communicate.await_count, 2)


class FloodAndInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_download_button_does_not_start_a_second_format(self):
        entered, release = asyncio.Event(), asyncio.Event()
        tasks = []
        async def selection(*args):
            entered.set()
            await release.wait()
        def create_task(coro, **kwargs):
            tasks.append(asyncio.create_task(coro))
        session = {'owner': 1, 'results': [{'id': 'abcdefghijk'}], 'ts': time.time()}
        query = NS(data='dl_a:0:s', from_user=NS(id=1), message=NS(), answer=AsyncMock())
        update = NS(callback_query=query, effective_chat=NS(id=1))
        context = NS(user_data={'search_s': session}, application=NS(create_task=Mock(side_effect=create_task)))
        with patch.object(youtube, '_download_selection', side_effect=selection), patch.object(youtube, 'active_downloads', set()):
            try:
                await youtube.youtube_button_handler(update, context)
                await asyncio.wait_for(entered.wait(), 10)
                query.data = 'dl_v:0:s:720'
                await youtube.youtube_button_handler(update, context)
                self.assertEqual(context.application.create_task.call_count, 1)
                self.assertIn('já foi recebido', query.answer.call_args.args[0])
            finally:
                release.set()
                await asyncio.gather(*tasks)

    async def test_full_queue_keeps_panel_and_releases_download_reservation(self):
        queue = asyncio.Queue(maxsize=1)
        queue.put_nowait('other request')
        url = 'https://youtube.com/watch?v=abcdefghijk'
        status = NS(chat_id=1)
        message = NS(reply_text=AsyncMock(return_value=status), delete=AsyncMock())
        query = NS(message=message, from_user=NS(id=1))
        session = {'_submitted': True}
        active = {(url, 'audio')}
        with patch.object(youtube, 'download_queue', queue), patch.object(youtube, 'active_downloads', active), \
                patch.object(youtube, 'cancel_tokens', {}), patch.object(youtube, 'get_cached_kind', return_value=None), \
                patch.object(youtube, 'url_publica_com_dns', AsyncMock(return_value=True)), \
                patch.object(youtube, 'edit_status', AsyncMock()) as edit, \
                patch.object(dl, 'wait_for_send_slot', AsyncMock()):
            await youtube._download_selection(NS(effective_chat=NS(id=1)), NS(), query, url, 'audio', None, 'sample', session)
            self.assertEqual(youtube.cancel_tokens, {})
        self.assertEqual(active, set())
        self.assertNotIn('_submitted', session)
        message.delete.assert_not_awaited()
        self.assertIn('cheia', edit.call_args.args[1])

    async def test_large_sticker_input_is_rejected_before_download(self):
        status = NS(edit_text=AsyncMock())
        reply = NS(video=NS(file_id='x', file_size=65 * 1024 * 1024))
        message = NS(from_user=NS(id=1), reply_to_message=reply, reply_text=AsyncMock(return_value=status))
        bot = NS(get_me=AsyncMock(), get_file=AsyncMock())
        await kang.cmd_kang(NS(message=message), NS(bot=bot, args=[]))
        bot.get_file.assert_not_awaited()
        self.assertIn('64 MB', status.edit_text.call_args.args[0])

    async def test_large_cookies_are_rejected_before_download(self):
        message = NS(document=NS(file_name='cookies.txt', file_size=3 * 1024 * 1024), reply_text=AsyncMock())
        bot = NS(get_file=AsyncMock())
        with patch.dict(os.environ, {'OWNER_ID': '1'}):
            await dl.cookies_doc_handler(NS(message=message, effective_user=NS(id=1)), NS(bot=bot))
        bot.get_file.assert_not_awaited()


class CoreReviewFixTests(unittest.IsolatedAsyncioTestCase):
    def test_owner_invalido_nao_mascara_admin(self):
        with patch.dict(os.environ, {'OWNER_ID': 'abc', 'ADMIN_ID': '42'}):
            with patch.object(utils, '_owner_invalid_warned', set()):
                self.assertEqual(utils.owner_id(), 42)

    def test_local_api_remota_recusada(self):
        with patch.dict(os.environ, {'USE_LOCAL_API': 'true', 'LOCAL_API_URL': 'http://192.168.0.10:8081'}):
            with self.assertRaises(ValueError):
                settings.telegram_api_config()
        with patch.dict(os.environ, {'USE_LOCAL_API': 'true', 'LOCAL_API_URL': 'http://localhost:8081'}):
            self.assertEqual(settings.telegram_api_config(), (True, 'http://localhost:8081', 1900))


    async def test_speed_com_trava(self):
        message = NS(reply_text=AsyncMock())
        update = NS(effective_user=NS(id=1), message=message)
        with patch.object(utils, 'owner_id', return_value=1), patch.object(utils, '_speed_busy', True):
            await utils.cmd_speed(update, NS())
        self.assertIn('andamento', message.reply_text.call_args.args[0])
