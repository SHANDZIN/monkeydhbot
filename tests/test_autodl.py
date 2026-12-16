import sys
import types
import unittest
from unittest.mock import AsyncMock

import media.autodl as autodl
from media.autodl import auto_dl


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
        self.status = FakeStatus()

    async def reply_text(self, text, reply_markup=None):
        self.replies.append(text)
        return self.status


class FakeUpdate:
    def __init__(self, message, user):
        self.message = message
        self.effective_user = user


class FakeQueue:
    def __init__(self):
        self.jobs = []

    def put_nowait(self, job):
        self.jobs.append(job)


class TestAutoDlUnresolved(unittest.IsolatedAsyncioTestCase):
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
        downloader.carimbar_job = lambda tup: tuple(tup) + (123.0,)
        self.profundidades = []
        downloader.registrar_profundidade_fila = (
            lambda: self.profundidades.append(len(self.queue.jobs)))
        sys.modules["media.downloader"] = downloader
        fastpath = types.ModuleType("media.fastpath")
        fastpath.try_fast_send = AsyncMock(return_value=False)
        sys.modules["media.fastpath"] = fastpath
        self._orig_resolve = autodl.resolve_post_url
        self.addCleanup(setattr, autodl, "resolve_post_url", self._orig_resolve)

    def _restore_modules(self):
        for name, mod in self._saved_modules.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod

    async def test_unresolved_short_link_still_queues_original(self):
        autodl.resolve_post_url = AsyncMock(return_value=None)
        msg = FakeMessage("olha isso https://www.facebook.com/share/v/1CJo77TWWQ/")
        await auto_dl(FakeUpdate(msg, FakeUser(7)), object())
        self.assertIn("⬇️ Baixando mídia...", msg.replies)
        self.assertEqual(len(self.queue.jobs), 1)
        self.assertEqual(self.queue.jobs[0][2], "https://www.facebook.com/share/v/1CJo77TWWQ/")
        self.assertEqual(self.queue.jobs[0][-1], 123.0)
        self.assertEqual(self.profundidades, [1])

    async def test_resolved_link_queues_resolved(self):
        autodl.resolve_post_url = AsyncMock(
            return_value="https://www.facebook.com/reel/123/")
        msg = FakeMessage("olha isso https://www.facebook.com/share/v/1CJo77TWWQ/")
        await auto_dl(FakeUpdate(msg, FakeUser(7)), object())
        self.assertEqual(len(self.queue.jobs), 1)
        self.assertEqual(self.queue.jobs[0][2], "https://www.facebook.com/reel/123/")


if __name__ == "__main__":
    unittest.main()


class TestAutoDlMultiLink(unittest.IsolatedAsyncioTestCase):
    setUp = TestAutoDlUnresolved.setUp
    _restore_modules = TestAutoDlUnresolved._restore_modules

    async def test_social_and_youtube_links_both_handled(self):
        fastpath = sys.modules['media.fastpath']
        fastpath.try_fast_send = AsyncMock(return_value=True)
        autodl.resolve_post_url = AsyncMock(
            side_effect=lambda url: url)
        msg = FakeMessage(
            'olha https://www.instagram.com/p/ABC/ e '
            'https://www.youtube.com/watch?v=abcdefghijk')
        context = type('Ctx', (), {'user_data': {}})()
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        self.assertIn('🎵 Baixar esse vídeo do YouTube?', msg.replies)
        fastpath.try_fast_send.assert_awaited_once()
        self.assertEqual(fastpath.try_fast_send.call_args.args[1],
                         'https://www.instagram.com/p/ABC/')
        self.assertEqual(len(context.user_data), 1)

    async def test_caption_links_are_handled(self):
        fastpath = sys.modules['media.fastpath']
        fastpath.try_fast_send = AsyncMock(return_value=True)
        autodl.resolve_post_url = AsyncMock(side_effect=lambda url: url)
        msg = FakeMessage('')
        msg.caption = 'foto https://www.instagram.com/p/ABC/'
        await auto_dl(FakeUpdate(msg, FakeUser(7)), object())
        fastpath.try_fast_send.assert_awaited_once()

    async def test_caption_youtube_link_prompts(self):
        msg = FakeMessage('')
        msg.caption = 'video https://www.youtube.com/live/abcdefghijk'
        context = type('Ctx', (), {'user_data': {}})()
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        self.assertEqual(msg.replies, ['🎵 Baixar esse vídeo do YouTube?'])

    async def test_shortlink_recently_sent_is_not_resent(self):
        fastpath = sys.modules['media.fastpath']
        fastpath.try_fast_send = AsyncMock(return_value=True)
        autodl.resolve_post_url = AsyncMock(
            return_value='https://www.facebook.com/reel/123/')
        msg = FakeMessage('olha https://www.facebook.com/share/v/1CJo77TWWQ/')
        await auto_dl(FakeUpdate(msg, FakeUser(7)), object())
        msg2 = FakeMessage('olha https://www.facebook.com/share/v/1CJo77TWWQ/')
        await auto_dl(FakeUpdate(msg2, FakeUser(8)), object())
        self.assertEqual(fastpath.try_fast_send.await_count, 1)
        self.assertIn('Já enviei esse agora há pouco. 🔄', msg2.replies)

    async def test_shortlink_resolving_to_recent_post_is_not_resent(self):
        fastpath = sys.modules['media.fastpath']
        fastpath.try_fast_send = AsyncMock(return_value=True)
        autodl.resolve_post_url = AsyncMock(
            side_effect=lambda url: 'https://www.facebook.com/reel/123/')
        msg = FakeMessage('olha https://www.facebook.com/reel/123/')
        await auto_dl(FakeUpdate(msg, FakeUser(7)), object())
        msg2 = FakeMessage('olha https://www.facebook.com/share/v/1CJo77TWWQ/')
        await auto_dl(FakeUpdate(msg2, FakeUser(8)), object())
        self.assertEqual(fastpath.try_fast_send.await_count, 1)
        self.assertIn('Já enviei esse agora há pouco. 🔄', msg2.replies)


class TestAutoDlReview3(unittest.IsolatedAsyncioTestCase):
    setUp = TestAutoDlUnresolved.setUp
    _restore_modules = TestAutoDlUnresolved._restore_modules

    async def test_youtube_prompt_failure_does_not_kill_social(self):
        msg = FakeMessage(
            'olha https://www.instagram.com/p/ABC/ e '
            'https://www.youtube.com/watch?v=abcdefghijk')
        context = type('Ctx', (), {'user_data': {}})()
        with unittest.mock.patch.object(
                autodl, '_ask_youtube_download',
                AsyncMock(side_effect=RuntimeError('prompt boom'))), \
                unittest.mock.patch.object(
                    autodl, '_baixar_social', AsyncMock()) as social:
            await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        social.assert_awaited_once()

    async def test_social_failure_does_not_kill_youtube_prompt(self):
        msg = FakeMessage(
            'olha https://www.instagram.com/p/ABC/ e '
            'https://www.youtube.com/watch?v=abcdefghijk')
        context = type('Ctx', (), {'user_data': {}})()
        with unittest.mock.patch.object(
                autodl, '_ask_youtube_download', AsyncMock()) as ask, \
                unittest.mock.patch.object(
                    autodl, '_baixar_social',
                    AsyncMock(side_effect=RuntimeError('social boom'))):
            await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        ask.assert_awaited_once()

    def test_limpar_url_keeps_balanced_parentheses(self):
        self.assertEqual(
            autodl._limpar_url('https://example.com/wiki/X_(parte)'),
            'https://example.com/wiki/X_(parte)')
        self.assertEqual(
            autodl._limpar_url('https://www.instagram.com/p/ABC/)'),
            'https://www.instagram.com/p/ABC/')
        self.assertEqual(
            autodl._limpar_url('https://www.instagram.com/p/ABC/|'),
            'https://www.instagram.com/p/ABC/')
        self.assertEqual(
            autodl._limpar_url('https://www.instagram.com/p/ABC/}'),
            'https://www.instagram.com/p/ABC/')
        self.assertEqual(
            autodl._limpar_url('https://example.com/a_(b)).'),
            'https://example.com/a_(b)')

    async def test_queued_social_is_not_marked_recent_and_token_kept(self):
        autodl.resolve_post_url = AsyncMock(side_effect=lambda url: url)
        downloader = sys.modules['media.downloader']
        downloader.cancel_tokens = {f'old{i}': {'job': None, 'owner': 1}
                                    for i in range(201)}
        msg = FakeMessage('olha https://www.instagram.com/p/ABC/')
        await auto_dl(FakeUpdate(msg, FakeUser(7)), object())
        self.assertEqual(len(self.queue.jobs), 1)
        self.assertEqual(autodl._recent_sent, {})
        self.assertIn('old0', downloader.cancel_tokens)
        self.assertEqual(len(downloader.cancel_tokens), 202)

    async def test_sid_collision_is_regenerated(self):
        import time
        context = type('Ctx', (), {'user_data': {'ask_aaaaaaaa': {
            'url': 'https://www.youtube.com/watch?v=bcdefghijkl', 'owner': 7,
            'kind': 'video', 'chat_id': None, 'ts': time.time()}}})()
        msg = FakeMessage('ouve https://www.youtube.com/watch?v=abcdefghijk')
        fakes = [types.SimpleNamespace(hex='aaaaaaaa' + '0' * 24),
                 types.SimpleNamespace(hex='bbbbbbbb' + '0' * 24)]
        with unittest.mock.patch.object(autodl.uuid, 'uuid4',
                                        side_effect=fakes):
            await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        self.assertIn('ask_bbbbbbbb', context.user_data)
        self.assertEqual(
            context.user_data['ask_aaaaaaaa']['url'],
            'https://www.youtube.com/watch?v=bcdefghijkl')

    async def test_submitted_panel_is_not_recreated_or_probed(self):
        import time
        bot = types.SimpleNamespace(edit_message_text=AsyncMock())
        context = types.SimpleNamespace(bot=bot, user_data={'ask_old': {
            'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'owner': 7,
            'kind': 'video', 'chat_id': None, 'message_id': 5,
            'ts': time.time() - 121, '_submitted': True}})
        msg = FakeMessage('ouve https://www.youtube.com/watch?v=abcdefghijk')
        await auto_dl(FakeUpdate(msg, FakeUser(7)), context)
        self.assertEqual(msg.replies, [])
        self.assertIn('ask_old', context.user_data)
        bot.edit_message_text.assert_not_awaited()
