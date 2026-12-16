import asyncio
import sys
import time
import types
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import media.autodl as autodl
from media.autodl import auto_dl, _youtube_prompt_target
from media import youtube


class FakeUser:
    def __init__(self, uid):
        self.id = uid


class FakeStatus:
    def __init__(self):
        self.texts = []

    async def edit_text(self, text, reply_markup=None):
        self.texts.append(text)


class FakeMessage:
    def __init__(self, text):
        self.text = text
        self.replies = []
        self.markups = []
        self.status = FakeStatus()

    async def reply_text(self, text, reply_markup=None):
        self.replies.append(text)
        self.markups.append(reply_markup)
        return self.status


class FakeUpdate:
    def __init__(self, message, user, chat_id=10):
        self.message = message
        self.effective_user = user
        self.effective_chat = NS(id=chat_id)


class FakeQueue:
    def __init__(self):
        self.jobs = []

    def put_nowait(self, job):
        self.jobs.append(job)


def _callback_data(markup, row=0, col=0):
    return markup.inline_keyboard[row][col].callback_data


class PromptTargetTests(unittest.TestCase):
    def test_watch_and_music_links_are_video(self):
        for url in ("https://www.youtube.com/watch?v=abcdefghijk",
                    "https://music.youtube.com/watch?v=abcdefghijk",
                    "https://youtu.be/abcdefghijk"):
            self.assertEqual(_youtube_prompt_target(url), "video", url)

    def test_playlist_link_is_playlist(self):
        self.assertEqual(_youtube_prompt_target(
            "https://www.youtube.com/playlist?list=PL123"), "playlist")

    def test_shorts_and_other_links_are_not_prompted(self):
        for url in ("https://www.youtube.com/shorts/abcdefghijk",
                    "https://www.youtube.com/watch",
                    "https://www.youtube.com/",
                    "https://www.instagram.com/p/abc123/",
                    "https://example.com/watch?v=abcdefghijk"):
            self.assertIsNone(_youtube_prompt_target(url), url)


class PromptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        autodl.cooldown.clear()
        autodl._recent_sent.clear()
        self.addCleanup(autodl.cooldown.clear)
        self.addCleanup(autodl._recent_sent.clear)

    async def test_watch_link_prompts_instead_of_downloading(self):
        msg = FakeMessage("ouve essa https://www.youtube.com/watch?v=abcdefghijk")
        context = NS(user_data={})
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        self.assertEqual(msg.replies, ["🎵 Baixar esse vídeo do YouTube?"])
        self.assertTrue(_callback_data(msg.markups[0], 0, 0).startswith("askdl_a:"))
        self.assertTrue(_callback_data(msg.markups[0], 0, 1).startswith("askdl_v:"))
        self.assertTrue(_callback_data(msg.markups[0], 1, 0).startswith("askdl_no:"))
        ask = [v for k, v in context.user_data.items() if k.startswith("ask_")]
        self.assertEqual(len(ask), 1)
        self.assertEqual(ask[0]["url"], "https://www.youtube.com/watch?v=abcdefghijk")
        self.assertEqual(ask[0]["owner"], 7)

    async def test_playlist_link_prompts_for_playlist(self):
        msg = FakeMessage("playlist https://www.youtube.com/playlist?list=PL123")
        context = NS(user_data={})
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        self.assertEqual(msg.replies, ["📃 Baixar essa playlist do YouTube?"])
        self.assertTrue(_callback_data(msg.markups[0], 0, 0).startswith("askdl_pl:"))

    async def test_same_link_is_not_asked_twice(self):
        msg = FakeMessage("ouve essa https://www.youtube.com/watch?v=abcdefghijk")
        context = NS(user_data={})
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        msg2 = FakeMessage("ouve essa https://www.youtube.com/watch?v=abcdefghijk")
        await auto_dl(FakeUpdate(msg2, FakeUser(7)), context)
        self.assertEqual(len(msg.replies), 1)
        self.assertEqual(msg2.replies, [])

    async def test_second_link_within_cooldown_is_not_asked(self):
        context = NS(user_data={})
        msg = FakeMessage("a https://www.youtube.com/watch?v=abcdefghijk")
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        msg2 = FakeMessage("b https://www.youtube.com/watch?v=bcdefghijkl")
        await auto_dl(FakeUpdate(msg2, FakeUser(7)), context)
        self.assertEqual(msg2.replies, ["⏳ Aguarde alguns segundos antes de enviar outro link."])


class ShortsStillAutoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        autodl.cooldown.clear()
        autodl.fast_inflight.clear()
        autodl._recent_sent.clear()
        self.addCleanup(autodl.cooldown.clear)
        self.addCleanup(autodl.fast_inflight.clear)
        self.addCleanup(autodl._recent_sent.clear)
        self._saved_modules = {name: sys.modules.get(name)
                               for name in ("media.downloader", "media.fastpath")}
        self.addCleanup(self._restore_modules)
        self.queue = FakeQueue()
        downloader = types.ModuleType("media.downloader")
        downloader.download_queue = self.queue
        downloader.active_downloads = set()
        downloader.cancel_tokens = {}
        downloader.reservar_job = lambda uid, limite=5: True
        downloader.liberar_job = lambda uid: None
        downloader.carimbar_job = lambda tup: tup + (123.0,)
        downloader.registrar_profundidade_fila = lambda: None
        sys.modules["media.downloader"] = downloader
        fastpath = types.ModuleType("media.fastpath")
        fastpath.try_fast_send = AsyncMock(return_value=False)
        sys.modules["media.fastpath"] = fastpath

    def _restore_modules(self):
        for name, mod in self._saved_modules.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod

    async def test_shorts_link_still_downloads_without_asking(self):
        msg = FakeMessage("olha https://www.youtube.com/shorts/abcdefghijk")
        await auto_dl(FakeUpdate(msg, FakeUser(7)), NS(user_data={}))
        self.assertIn("⬇️ Baixando mídia...", msg.replies)
        self.assertEqual(len(self.queue.jobs), 1)
        self.assertEqual(self.queue.jobs[0][2], "https://www.youtube.com/shorts/abcdefghijk")
        self.assertEqual(self.queue.jobs[0][4], "video")


def query_update(data, uid=1):
    query = NS(data=data, from_user=NS(id=uid, first_name="Teste"),
               message=NS(chat=NS(id=10), chat_id=10, message_id=20, delete=AsyncMock()),
               answer=AsyncMock(), edit_message_text=AsyncMock())
    return NS(callback_query=query, effective_chat=NS(id=10)), query


class AskCallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tasks = []
        self.addCleanup(self._cancel_tasks)
        youtube._searching.clear()
        youtube._ultima_busca.clear()
        self.addCleanup(youtube._searching.clear)
        self.addCleanup(youtube._ultima_busca.clear)

    def _cancel_tasks(self):
        for task in self.tasks:
            task.cancel()

    def spawn(self, coro, update=None):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    def context(self, ask=None):
        return NS(application=NS(create_task=self.spawn),
                  user_data={"ask_test": ask or {
                      "url": "https://www.youtube.com/watch?v=abcdefghijk",
                      "owner": 1, "kind": "video", "chat_id": 10,
                      "ts": time.time()}})

    async def test_no_button_deletes_prompt(self):
        update, query = query_update("askdl_no:test")
        context = self.context()
        await youtube.youtube_button_handler(update, context)
        query.message.delete.assert_awaited_once()
        self.assertNotIn("ask_test", context.user_data)

    async def test_only_sender_can_answer(self):
        update, query = query_update("askdl_a:test", uid=2)
        await youtube.youtube_button_handler(update, self.context())
        query.answer.assert_awaited_once()
        self.assertIn("Só quem mandou", query.answer.call_args.args[0])

    async def test_expired_question_is_refused(self):
        update, query = query_update("askdl_a:test")
        ask = {"url": "https://www.youtube.com/watch?v=abcdefghijk",
               "owner": 1, "kind": "video", "chat_id": 10,
               "ts": time.time() - 2000}
        await youtube.youtube_button_handler(update, self.context(ask))
        self.assertIn("expirou", query.answer.call_args.args[0])

    async def test_audio_answer_enqueues_download(self):
        update, query = query_update("askdl_a:test")
        context = self.context()
        with patch.object(youtube, "yt_buscar",
                          AsyncMock(return_value=([{"id": "abcdefghijk", "title": "Song A"}], "url"))), \
                patch.object(youtube, "_download_selection", AsyncMock()) as download, \
                patch.object(youtube, "active_downloads", set()) as active:
            await youtube.youtube_button_handler(update, context)
            await asyncio.gather(*self.tasks)
        download.assert_awaited_once()
        args = download.call_args.args
        self.assertEqual(args[4], "audio")
        self.assertEqual(args[6], "Song A")
        self.assertIn(("https://www.youtube.com/watch?v=abcdefghijk", "audio"), active)
        self.assertNotIn("ask_test", context.user_data)

    async def test_playlist_answer_enqueues_all_tracks(self):
        update, query = query_update("askdl_pl:test")
        context = self.context({"url": "https://www.youtube.com/playlist?list=PL123",
                                "owner": 1, "kind": "playlist", "chat_id": 10,
                                "ts": time.time()})
        results = [{"id": "abcdefghijk", "title": "Song A"},
                   {"id": "bcdefghijkl", "title": "Song B"}]
        queue, status = asyncio.Queue(), NS(edit_text=AsyncMock())
        query.message.reply_text = AsyncMock(return_value=status)
        with patch.object(youtube, "yt_buscar", AsyncMock(return_value=(results, "url"))), \
                patch.object(youtube, "get_cached_kind", return_value=None), \
                patch.object(youtube, "send_with_retry", AsyncMock(return_value=status)), \
                patch.object(youtube, "edit_status", AsyncMock()), \
                patch.object(youtube, "download_queue", queue), \
                patch.object(youtube, "active_downloads", set()):
            await youtube.youtube_button_handler(update, context)
        self.assertEqual(queue.qsize(), 2)
        job = queue.get_nowait()
        queue.task_done()
        self.assertEqual(job[2], "https://www.youtube.com/watch?v=abcdefghijk")
        self.assertEqual(job[4], "audio")
        self.assertNotIn("ask_test", context.user_data)

    async def test_playlist_button_still_works_after_refactor(self):
        update, query = query_update("dl_pl:0:test")
        context = NS(application=NS(create_task=self.spawn),
                     user_data={"search_test": {
                         "owner": 1, "ts": time.time(),
                         "results": [{"id": "abcdefghijk", "title": "Song A"},
                                     {"id": "bcdefghijkl", "title": "Song B"}]}})
        queue, status = asyncio.Queue(), NS(edit_text=AsyncMock())
        query.message.reply_text = AsyncMock(return_value=status)
        with patch.object(youtube, "get_cached_kind", return_value=None), \
                patch.object(youtube, "send_with_retry", AsyncMock(return_value=status)), \
                patch.object(youtube, "edit_status", AsyncMock()), \
                patch.object(youtube, "download_queue", queue), \
                patch.object(youtube, "active_downloads", set()):
            await youtube.youtube_button_handler(update, context)
        self.assertEqual(queue.qsize(), 2)


class StatusFaixaTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_errors_reach_the_chat(self):
        message = NS(reply_text=AsyncMock())
        status = youtube._StatusFaixa(message, 1)
        async def fake_send(factory, chat, what):
            return await factory()
        with patch.object(youtube, 'send_with_retry', side_effect=fake_send):
            await status.edit_text("🎧 Preparando música em MP3...")
            await status.delete()
            message.reply_text.assert_not_awaited()
            await status.edit_text("❌ Falha no download", parse_mode='Markdown')
        message.reply_text.assert_awaited_once_with("❌ Falha no download", parse_mode='Markdown')


if __name__ == "__main__":
    unittest.main()


class PromptTargetExtraTests(unittest.TestCase):
    def test_live_embed_and_nocookie_are_video(self):
        for url in ("https://www.youtube.com/live/abcdefghijk",
                    "https://www.youtube.com/embed/abcdefghijk",
                    "https://www.youtube-nocookie.com/embed/abcdefghijk",
                    "https://youtube-nocookie.com/embed/abcdefghijk"):
            self.assertEqual(_youtube_prompt_target(url), "video", url)

    def test_empty_or_invalid_params_are_not_prompted(self):
        for url in ("https://www.youtube.com/watch?v=",
                    "https://www.youtube.com/watch?v=curto",
                    "https://www.youtube.com/playlist?list=",
                    "https://www.youtube.com/live/curto",
                    "https://www.youtube.com/embed/"):
            self.assertIsNone(_youtube_prompt_target(url), url)
        self.assertEqual(_youtube_prompt_target(
            "https://www.youtube.com/watch?v=&list=PL123"), "playlist")


class SearchLimitAndCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        youtube._searching.clear()
        youtube._ultima_busca.clear()
        youtube._busca_cache.clear()
        self.addCleanup(youtube._searching.clear)
        self.addCleanup(youtube._ultima_busca.clear)
        self.addCleanup(youtube._busca_cache.clear)

    def test_sweep_leaves_room_for_exact_cap(self):
        user_data = {f'search_{i}': {'ts': time.time()} for i in range(25)}
        youtube._sweep_searches(user_data)
        self.assertEqual(len(user_data), 19)
        user_data['search_nova'] = {'ts': time.time()}
        self.assertEqual(len(user_data), 20)

    def test_search_gen_tem_teto_sem_travar_busca_ativa(self):
        youtube._search_gen.clear()
        self.addCleanup(youtube._search_gen.clear)
        youtube._search_gen.update({i: 1 for i in range(500)})
        youtube._searching.add(7)
        self.assertIsNone(youtube._reservar_busca(9999))
        self.assertLessEqual(len(youtube._search_gen), 500)
        self.assertEqual(youtube._search_gen[7], 1)
        self.assertEqual(youtube._search_gen[9999], 1)

    async def test_blocked_attempt_does_not_push_cooldown(self):
        youtube._ultima_busca[7] = time.time() - 4
        antes = youtube._ultima_busca[7]
        msg = FakeMessage('')
        with patch.object(youtube, '_cmd_yt', AsyncMock()) as search:
            await youtube.cmd_yt(FakeUpdate(msg, FakeUser(7)), NS(args=['musica']))
        search.assert_not_awaited()
        self.assertEqual(youtube._ultima_busca[7], antes)

    async def test_search_cache_returns_copies(self):
        info = {'entries': [{'id': 'abcdefghijk', 'title': 'Original'}]}
        with patch.object(youtube, 'YOUTUBE_API_KEY', ''), \
                patch.object(youtube, 'yt_search_ydl', AsyncMock(return_value=info)):
            first, _ = await youtube.yt_buscar('musica teste')
            first[0]['title'] = 'Mutado'
            second, _ = await youtube.yt_buscar('musica teste')
        self.assertEqual(second[0]['title'], 'Original')

    async def test_empty_data_api_falls_back_to_ytdlp_with_original_query(self):
        info = {'entries': [{'id': 'abcdefghijk', 'title': 'Achou'}]}
        with patch.object(youtube, 'YOUTUBE_API_KEY', 'chave'), \
                patch.object(youtube, 'yt_search_api', AsyncMock(return_value=[])) as api, \
                patch.object(youtube, 'yt_search_ydl', AsyncMock(return_value=info)) as ydl:
            results, used = await youtube.yt_buscar('uma musica rara')
        self.assertEqual(api.await_count, 3)
        ydl.assert_awaited_once_with('ytsearch20:uma musica rara')
        self.assertEqual(results[0]['title'], 'Achou')
        self.assertEqual(used, 'uma musica rara')

    async def test_cookie_retry_only_on_login_errors(self):
        opts_vistas = []
        def fake_ydl(opts):
            opts_vistas.append(dict(opts))
            ctx = MagicMock()
            ctx.__enter__.return_value = NS(
                extract_info=lambda *a, **k: (_ for _ in ()).throw(Exception('Video unavailable')))
            return ctx
        with patch.object(youtube, 'base_ydl_opts',
                          side_effect=lambda extra=None, url=None: {'cookiefile': '/tmp/c.txt', **(extra or {})}), \
                patch.object(youtube.yt_dlp, 'YoutubeDL', side_effect=fake_ydl):
            with self.assertRaises(Exception):
                await youtube.yt_search_ydl('https://www.youtube.com/watch?v=abcdefghijk')
        self.assertEqual(len(opts_vistas), 1)
        self.assertEqual(opts_vistas[0]['playlistend'], 21)

    async def test_login_error_retries_without_cookies(self):
        opts_vistas = []
        def fake_ydl(opts):
            opts_vistas.append(dict(opts))
            primeira = len(opts_vistas) == 1
            def extract(*a, **k):
                if primeira:
                    raise Exception("Sign in to confirm you're not a bot")
                return {'id': 'abcdefghijk'}
            ctx = MagicMock()
            ctx.__enter__.return_value = NS(extract_info=extract)
            return ctx
        with patch.object(youtube, 'base_ydl_opts',
                          side_effect=lambda extra=None, url=None: {'cookiefile': '/tmp/c.txt', **(extra or {})}), \
                patch.object(youtube.yt_dlp, 'YoutubeDL', side_effect=fake_ydl):
            info = await youtube.yt_search_ydl('https://www.youtube.com/watch?v=abcdefghijk')
        self.assertEqual(info['id'], 'abcdefghijk')
        self.assertEqual(len(opts_vistas), 2)
        self.assertNotIn('cookiefile', opts_vistas[1])

    async def test_non_youtube_search_never_retries_identical(self):
        chamadas = []
        def fake_ydl(opts):
            chamadas.append(dict(opts))
            ctx = MagicMock()
            ctx.__enter__.return_value = NS(
                extract_info=lambda *a, **k: (_ for _ in ()).throw(Exception('login required')))
            return ctx
        with patch.object(youtube, 'base_ydl_opts',
                          side_effect=lambda extra=None, url=None: {'cookiefile': '/tmp/c.txt', **(extra or {})}), \
                patch.object(youtube.yt_dlp, 'YoutubeDL', side_effect=fake_ydl):
            with self.assertRaises(Exception):
                await youtube.yt_search_ydl('https://instagram.com/p/abc')
        self.assertEqual(len(chamadas), 1)
        self.assertNotIn('cookiefile', chamadas[0])


class AskSessionKeptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        youtube._searching.clear()
        youtube._ultima_busca.clear()
        self.addCleanup(youtube._searching.clear)
        self.addCleanup(youtube._ultima_busca.clear)

    def context(self):
        return NS(application=NS(create_task=lambda coro, update=None: asyncio.ensure_future(coro)),
                  user_data={'ask_test': {
                      'url': 'https://www.youtube.com/watch?v=abcdefghijk',
                      'owner': 1, 'kind': 'video', 'chat_id': 10, 'ts': time.time()}})

    async def test_search_cap_keeps_session(self):
        youtube._searching.update({2, 3, 4, 5})
        update, query = query_update('askdl_a:test')
        context = self.context()
        with patch.object(youtube, 'yt_buscar', AsyncMock()) as buscar:
            await youtube.youtube_button_handler(update, context)
        buscar.assert_not_awaited()
        self.assertIn('ask_test', context.user_data)
        self.assertIn('outras buscas', query.answer.call_args.args[0])

    async def test_search_failure_keeps_session_and_keyboard(self):
        update, query = query_update('askdl_a:test')
        context = self.context()
        with patch.object(youtube, 'yt_buscar', AsyncMock(side_effect=Exception('boom'))):
            await youtube.youtube_button_handler(update, context)
        self.assertIn('ask_test', context.user_data)
        self.assertNotIn('_submitted', context.user_data['ask_test'])
        self.assertNotIn(1, youtube._ultima_busca)
        self.assertIsNotNone(query.edit_message_text.call_args.kwargs['reply_markup'])

    async def test_duplicate_keeps_session(self):
        update, query = query_update('askdl_a:test')
        context = self.context()
        active = {('https://www.youtube.com/watch?v=abcdefghijk', 'audio')}
        with patch.object(youtube, 'active_downloads', active), \
                patch.object(youtube, 'yt_buscar', AsyncMock()) as buscar:
            await youtube.youtube_button_handler(update, context)
        buscar.assert_not_awaited()
        self.assertIn('ask_test', context.user_data)

    async def test_unconfirmed_enqueue_keeps_session(self):
        update, query = query_update('askdl_a:test')
        context = self.context()
        with patch.object(youtube, 'yt_buscar',
                          AsyncMock(return_value=([{'id': 'abcdefghijk', 'title': 'Song'}], 'url'))), \
                patch.object(youtube, '_download_selection', AsyncMock(return_value=False)), \
                patch.object(youtube, 'active_downloads', set()):
            await youtube.youtube_button_handler(update, context)
        self.assertIn('ask_test', context.user_data)
        self.assertNotIn('_submitted', context.user_data['ask_test'])

    async def test_cancel_clears_search_and_ask_sessions(self):
        update, query = query_update('cancel:0:test')
        context = NS(user_data={
            'search_test': {'owner': 1, 'ts': time.time(), 'results': []},
            'ask_test': {'owner': 1, 'ts': time.time()}})
        await youtube.youtube_button_handler(update, context)
        self.assertEqual(context.user_data, {})
        query.message.delete.assert_awaited_once()

    async def test_playlist_over_twenty_says_more_than_twenty(self):
        results = [{'id': f'{i:011d}', 'title': f'Faixa {i}', 'uploader': 'Canal'}
                   for i in range(21)]
        status = NS(delete=AsyncMock(side_effect=Exception('apagada')), edit_text=AsyncMock())
        message = NS(reply_text=AsyncMock(return_value=status), reply_photo=AsyncMock())
        update = NS(message=message, effective_user=NS(id=1))
        context = NS(args=['https://www.youtube.com/playlist?list=PL123'], user_data={})
        with patch.object(youtube, 'yt_buscar', AsyncMock(return_value=(results, 'url'))):
            await youtube._cmd_yt(update, context)
        caption = message.reply_photo.call_args.kwargs['caption']
        self.assertIn('mais de 20 faixas', caption)
        self.assertNotIn('(21 faixas', caption)
        session = next(iter(context.user_data.values()))
        self.assertEqual(len(session['results']), 20)
        self.assertTrue(session['truncated'])

    async def test_playlist_job_cap_still_sends_cached_tracks(self):
        session = {'owner': 1, 'ts': time.time(), 'results': [
            {'id': 'abcdefghijk', 'title': 'A'},
            {'id': 'bcdefghijkl', 'title': 'B'},
            {'id': 'cdefghijklm', 'title': 'C'}]}
        status = NS(edit_text=AsyncMock())
        message = NS(chat_id=10, reply_text=AsyncMock(return_value=status),
                     reply_audio=AsyncMock(), delete=AsyncMock())
        query = NS(message=message, from_user=NS(id=1), answer=AsyncMock())
        update = NS(effective_chat=NS(id=10))
        async def send(factory, *args):
            return await factory()
        with patch.object(youtube, 'get_cached_kind',
                          side_effect=lambda url, *a: 'fid-b' if 'bcdefghijkl' in url else None), \
                patch.object(youtube, 'send_with_retry', side_effect=send), \
                patch.object(youtube, 'edit_status', AsyncMock()), \
                patch.object(youtube, 'reservar_job', return_value=False), \
                patch.object(youtube, 'active_downloads', set()), \
                patch.object(youtube, 'download_queue', asyncio.Queue()):
            confirmado = await youtube._enqueue_playlist(update, NS(), query, session)
        self.assertTrue(confirmado)
        message.reply_audio.assert_awaited_once_with(audio='fid-b')


class DeletedPanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        autodl.cooldown.clear()
        self.addCleanup(autodl.cooldown.clear)

    def context(self, bot, idade=0):
        return NS(bot=bot, user_data={'ask_old': {
            'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'owner': 7,
            'kind': 'video', 'chat_id': 10, 'message_id': 5,
            'ts': time.time() - idade}})

    async def test_deleted_panel_is_recreated(self):
        bot = NS(edit_message_text=AsyncMock(
            side_effect=Exception('Bad Request: message to edit not found')))
        context = self.context(bot, idade=121)
        msg = FakeMessage('ouve https://www.youtube.com/watch?v=abcdefghijk')
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        self.assertEqual(msg.replies, ['🎵 Baixar esse vídeo do YouTube?'])
        self.assertNotIn('ask_old', context.user_data)
        self.assertEqual(len(context.user_data), 1)

    async def test_existing_panel_is_not_duplicated(self):
        bot = NS(edit_message_text=AsyncMock(
            side_effect=Exception('Bad Request: message is not modified')))
        context = self.context(bot)
        msg = FakeMessage('ouve https://www.youtube.com/watch?v=abcdefghijk')
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        self.assertEqual(msg.replies, [])
        self.assertIn('ask_old', context.user_data)
        bot.edit_message_text.assert_not_awaited()

    async def test_panel_removed_during_probe_does_not_raise(self):
        context = self.context(NS(), idade=121)

        async def remove_e_falha(**kwargs):
            context.user_data.pop('ask_old', None)
            raise Exception('Bad Request: message to edit not found')

        context.bot = NS(edit_message_text=remove_e_falha)
        msg = FakeMessage('ouve https://www.youtube.com/watch?v=abcdefghijk')
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        self.assertEqual(msg.replies, ['🎵 Baixar esse vídeo do YouTube?'])
        self.assertEqual(len(context.user_data), 1)


class FastpathFixTests(unittest.IsolatedAsyncioTestCase):
    async def test_cache_without_title_and_album_network_error_do_not_duplicate(self):
        import os
        import tempfile
        from media import downloader as dl
        from media import fastpath
        async def send(factory, *args):
            return await factory()
        with tempfile.TemporaryDirectory() as td, \
                patch.object(fastpath, 'DB_PATH', os.path.join(td, 'cache.db')), \
                patch.object(dl, 'send_with_retry', side_effect=send):
            url = 'https://www.instagram.com/p/ABC/'
            fastpath.set_cached(url, [['photo', 'one'], ['video', 'two']], 'media_album')
            msg = NS(chat_id=1, reply_media_group=AsyncMock(
                side_effect=Exception('NetworkError: timed out')), reply_text=AsyncMock())
            self.assertTrue(await fastpath.try_fast_send(msg, url))
            msg.reply_media_group = AsyncMock(
                side_effect=Exception('Bad Request: invalid file_id'))
            self.assertFalse(await fastpath.try_fast_send(msg, url))

    def test_get_cached_rejects_empty_file_id_for_every_kind(self):
        import os
        import tempfile
        from media import fastpath
        with tempfile.TemporaryDirectory() as td, \
                patch.object(fastpath, 'DB_PATH', os.path.join(td, 'cache.db')):
            for kind in ('photo', 'video', 'audio'):
                fastpath.set_cached('https://example.com/a', '  ', kind)
                self.assertIsNone(fastpath.get_cached_kind('https://example.com/a', kind), kind)
            conn = fastpath._db()
            try:
                conn.execute('INSERT INTO cache VALUES (?, ?, ?, ?)',
                             ('https://example.com/b', 'fid', 'desconhecido', time.time()))
                conn.commit()
                index = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_cache_ts'"
                ).fetchone()
            finally:
                conn.close()
            self.assertIsNone(fastpath.get_cached('https://example.com/b'))
            self.assertIsNotNone(index)

    def test_direct_format_respects_fetch_cap(self):
        from media import fastpath
        info = {'duration': 60, 'formats': [
            {'url': 'https://cdn.example/1080.mp4', 'ext': 'mp4', 'height': 1080,
             'vcodec': 'avc', 'acodec': 'aac', 'filesize': 30 * 1024 * 1024},
            {'url': 'https://cdn.example/720.mp4', 'ext': 'mp4', 'height': 720,
             'vcodec': 'avc', 'acodec': 'aac', 'filesize': 10 * 1024 * 1024},
            {'url': 'https://cdn.example/480.mp4', 'ext': 'mp4', 'height': 480,
             'vcodec': 'avc', 'acodec': 'aac', 'tbr': 8000},
            {'url': 'https://cdn.example/360.mp4', 'ext': 'mp4', 'height': 360,
             'vcodec': 'avc', 'acodec': 'aac'}]}
        ctx = MagicMock()
        ctx.__enter__.return_value = NS(extract_info=lambda *a, **k: info)
        with patch.object(fastpath, 'USE_LOCAL_API', False), \
                patch.object(fastpath.yt_dlp, 'YoutubeDL', return_value=ctx):
            self.assertEqual(fastpath._extract_direct_sync('https://example.com/v'),
                             'https://cdn.example/720.mp4')

    async def test_social_cache_miss_goes_to_queue_without_direct(self):
        import os
        import tempfile
        from media import fastpath
        self.assertFalse(hasattr(fastpath, '_tikwm_play'))
        with tempfile.TemporaryDirectory() as td, \
                patch.object(fastpath, 'DB_PATH', os.path.join(td, 'cache.db')), \
                patch.object(fastpath, 'get_direct_url', AsyncMock()) as direct:
            msg = NS(chat_id=1, reply_text=AsyncMock())
            self.assertFalse(await fastpath.try_fast_send(
                msg, 'https://www.tiktok.com/@u/video/123'))
            direct.assert_not_awaited()


class Review3Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        youtube._searching.clear()
        youtube._ultima_busca.clear()
        youtube._busca_cache.clear()
        youtube._search_futures.clear()
        self.addCleanup(youtube._searching.clear)
        self.addCleanup(youtube._ultima_busca.clear)
        self.addCleanup(youtube._busca_cache.clear)
        self.addCleanup(youtube._search_futures.clear)

    async def test_cached_resend_definitive_error_falls_through(self):
        import os
        import tempfile
        from telegram.error import BadRequest, Forbidden, NetworkError
        from media import downloader as dl
        from media import fastpath

        async def send(factory, *args):
            return await factory()

        with tempfile.TemporaryDirectory() as td, \
                patch.object(fastpath, 'DB_PATH', os.path.join(td, 'cache.db')), \
                patch.object(dl, 'send_with_retry', side_effect=send):
            url = 'https://www.instagram.com/reel/ABC/'
            fastpath.set_cached(url, 'fid', 'video')
            for erro, esperado in (
                    (Forbidden('bot was blocked'), False),
                    (BadRequest("Can't parse entities"), False),
                    (NetworkError('timed out'), True),
                    (RuntimeError('boom'), False)):
                msg = NS(chat_id=1, reply_video=AsyncMock(side_effect=erro),
                         reply_text=AsyncMock())
                self.assertEqual(await fastpath.try_fast_send(msg, url), esperado, erro)

    def test_direct_format_smaller_tie_string_sizes_and_fetch_cap(self):
        from media import fastpath
        info = {'duration': '60', 'formats': [
            {'url': 'https://cdn.example/grande.mp4', 'ext': 'mp4', 'height': '720',
             'vcodec': 'avc', 'acodec': 'aac', 'filesize': str(15 * 1024 * 1024)},
            {'url': 'https://cdn.example/pequeno.mp4', 'ext': 'mp4', 'height': 720,
             'vcodec': 'avc', 'acodec': 'aac', 'filesize': str(8 * 1024 * 1024)},
            {'url': 'https://cdn.example/lixo.mp4', 'ext': 'mp4', 'height': 'alto',
             'vcodec': 'avc', 'acodec': 'aac', 'tbr': 'rapido'}]}
        ctx = MagicMock()
        ctx.__enter__.return_value = NS(extract_info=lambda *a, **k: info)
        with patch.object(fastpath, 'USE_LOCAL_API', False), \
                patch.object(fastpath.yt_dlp, 'YoutubeDL', return_value=ctx):
            self.assertEqual(fastpath._extract_direct_sync('https://example.com/v'),
                             'https://cdn.example/pequeno.mp4')
            info['formats'] = [{'url': 'https://cdn.example/quase.mp4', 'ext': 'mp4',
                                'height': 720, 'vcodec': 'avc', 'acodec': 'aac',
                                'filesize': int(19.5 * 1024 * 1024)}]
            self.assertIsNone(fastpath._extract_direct_sync('https://example.com/v'))

    async def test_saturated_fastpath_pool_gives_up_fast(self):
        from media import fastpath
        self.assertTrue(fastpath._pool_slots.acquire(blocking=False))
        self.assertTrue(fastpath._pool_slots.acquire(blocking=False))
        try:
            resultado = await asyncio.wait_for(
                fastpath.get_direct_url('https://example.com/v'), timeout=1)
            self.assertIsNone(resultado)
        finally:
            fastpath._pool_slots.release()
            fastpath._pool_slots.release()

    async def test_album_over_ten_caption_only_first_batch(self):
        import os
        import tempfile
        from media import downloader as dl
        from media import fastpath

        async def send(factory, *args):
            return await factory()

        grupos = []

        async def reply_group(media=None):
            grupos.append(media)
            return [NS(caption=None)]

        with tempfile.TemporaryDirectory() as td, \
                patch.object(fastpath, 'DB_PATH', os.path.join(td, 'cache.db')), \
                patch.object(dl, 'send_with_retry', side_effect=send):
            url = 'https://www.instagram.com/p/ABC/'
            fastpath.set_cached(url, [['photo', f'f{i}'] for i in range(12)],
                                'media_album')
            msg = NS(chat_id=1, reply_media_group=reply_group,
                     reply_text=AsyncMock())
            self.assertTrue(await fastpath.try_fast_send(msg, url))
        self.assertEqual([len(g) for g in grupos], [10, 2])
        self.assertIsNotNone(grupos[0][0].caption)
        self.assertTrue(all(m.caption is None for m in grupos[0][1:]))
        self.assertTrue(all(m.caption is None for m in grupos[1]))

    def test_set_cached_uses_one_connection(self):
        import os
        import tempfile
        from media import fastpath
        with tempfile.TemporaryDirectory() as td, \
                patch.object(fastpath, 'DB_PATH', os.path.join(td, 'cache.db')):
            real_db = fastpath._db
            with patch.object(fastpath, '_db', side_effect=real_db) as db:
                fastpath.set_cached('https://www.instagram.com/p/ABC/', 'fid',
                                    'video', title='Titulo')
            self.assertEqual(db.call_count, 1)
            self.assertEqual(
                fastpath.get_cached_kind('https://www.instagram.com/p/ABC/', 'video'),
                'fid')

    async def test_search_deadline_is_shared_between_attempts(self):
        chamadas = []

        def fake_ydl(opts):
            chamadas.append(dict(opts))

            def extract(*a, **k):
                time.sleep(0.45)
                if opts.get('cookiefile'):
                    raise Exception("Sign in to confirm you're not a bot")
                return {'id': 'abcdefghijk'}

            ctx = MagicMock()
            ctx.__enter__.return_value = NS(extract_info=extract)
            return ctx

        with patch.object(youtube, '_SEARCH_TIMEOUT', 0.6), \
                patch.object(youtube, 'base_ydl_opts',
                             side_effect=lambda extra=None, url=None: {'cookiefile': '/tmp/c.txt',
                                                             **(extra or {})}), \
                patch.object(youtube.yt_dlp, 'YoutubeDL', side_effect=fake_ydl):
            inicio = time.monotonic()
            with self.assertRaises(TimeoutError):
                await youtube.yt_search_ydl('https://www.youtube.com/watch?v=abcdefghijk')
            self.assertLess(time.monotonic() - inicio, 1.0)
        self.assertEqual(len(chamadas), 2)

    async def test_searching_released_only_when_thread_ends(self):
        def fake_ydl(opts):
            def extract(*a, **k):
                time.sleep(0.3)
                return {'id': 'abcdefghijk'}

            ctx = MagicMock()
            ctx.__enter__.return_value = NS(extract_info=extract)
            return ctx

        self.assertIsNone(youtube._reservar_busca(99))
        with patch.object(youtube, '_SEARCH_TIMEOUT', 0.05), \
                patch.object(youtube, 'base_ydl_opts',
                             side_effect=lambda extra=None, url=None: dict(extra or {})), \
                patch.object(youtube.yt_dlp, 'YoutubeDL', side_effect=fake_ydl):
            with self.assertRaises(TimeoutError):
                await youtube.yt_search_ydl('https://www.youtube.com/watch?v=abcdefghijk')
        youtube._liberar_busca(99)
        self.assertIn(99, youtube._searching)
        limite = time.monotonic() + 10
        while 99 in youtube._searching and time.monotonic() < limite:
            await asyncio.sleep(0.001)
        self.assertNotIn(99, youtube._searching)

    async def test_empty_data_api_and_failed_fallback_is_empty(self):
        with patch.object(youtube, 'YOUTUBE_API_KEY', 'chave'), \
                patch.object(youtube, 'yt_search_api', AsyncMock(return_value=[])), \
                patch.object(youtube, 'yt_search_ydl',
                             AsyncMock(side_effect=RuntimeError('boom'))) as ydl:
            results, used = await youtube.yt_buscar('uma musica rara')
        self.assertEqual(results, [])
        self.assertEqual(used, 'uma musica rara')
        ydl.assert_awaited_once_with('ytsearch20:uma musica rara')

    async def test_watch_with_list_puts_linked_video_first(self):
        info = {'entries': [{'id': 'bcdefghijkl', 'title': 'Outra'},
                            {'id': 'abcdefghijk', 'title': 'Certa'}]}
        with patch.object(youtube, 'yt_search_ydl', AsyncMock(return_value=info)):
            results, _ = await youtube.yt_buscar(
                'https://www.youtube.com/watch?v=abcdefghijk&list=PL123')
        self.assertEqual(results[0]['id'], 'abcdefghijk')
        self.assertEqual(results[0]['title'], 'Certa')

    def test_sweep_keeps_submitted_ask(self):
        user_data = {'ask_sub': {'ts': time.time() - 9999, '_submitted': True}}
        user_data.update({f'search_{i}': {'ts': time.time()} for i in range(25)})
        youtube._sweep_searches(user_data)
        self.assertIn('ask_sub', user_data)

    async def test_search_cache_deepcopies_nested_dicts(self):
        info = {'entries': [{'id': 'abcdefghijk', 'title': 'Original',
                             'thumbnails': [{'url': 'https://img/1.jpg'}]}]}
        with patch.object(youtube, 'YOUTUBE_API_KEY', ''), \
                patch.object(youtube, 'yt_search_ydl', AsyncMock(return_value=info)):
            first, _ = await youtube.yt_buscar('musica teste')
            first[0]['thumbnails'][0]['url'] = 'mutado'
            second, _ = await youtube.yt_buscar('musica teste')
        self.assertEqual(second[0]['thumbnails'][0]['url'], 'https://img/1.jpg')

    async def test_ytx_always_answers_even_if_status_edit_fails(self):
        update, query = query_update('ytx:tok123')
        queue = asyncio.Queue()
        tup = (update, NS(), 'https://youtube.com/watch?v=abcdefghijk', NS(),
               'audio', '720', 'Song', 1)
        queue.put_nowait(tup)
        tokens = {'tok123': {'job': tup, 'owner': 1}}
        with patch.object(youtube, 'download_queue', queue), \
                patch.object(youtube, 'cancel_tokens', tokens), \
                patch.object(youtube, 'active_downloads', {(tup[2], 'audio')}), \
                patch.object(youtube, 'liberar_job', MagicMock()), \
                patch.object(youtube, 'edit_status',
                             AsyncMock(side_effect=RuntimeError('edit boom'))):
            await youtube.youtube_button_handler(update, NS(user_data={}))
        query.answer.assert_awaited_once_with('Download cancelado.', show_alert=False)
        self.assertTrue(queue.empty())
        self.assertEqual(tokens, {})

    async def test_download_task_failure_gives_feedback(self):
        update, query = query_update('dl_a:0:test')
        query.message.reply_text = AsyncMock()
        with patch.object(youtube, '_download_selection',
                          AsyncMock(side_effect=RuntimeError('boom'))):
            resultado = await youtube._download_selection_task(
                update, NS(), query, 'https://youtube.com/watch?v=abcdefghijk',
                'audio', '720', 'Song', {})
        self.assertFalse(resultado)
        query.message.reply_text.assert_awaited_once()
        self.assertIn('Não consegui iniciar',
                      query.message.reply_text.call_args.args[0])
