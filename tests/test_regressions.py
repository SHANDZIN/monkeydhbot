"""Regressões offline: nenhuma chamada real ao Telegram ou a sites."""
import asyncio
import concurrent.futures
import io
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image
from telegram.error import BadRequest, NetworkError, RetryAfter
from games import damas, velha, forca, minas
from media import autodl, downloader as dl, fastpath, social
with patch("dotenv.load_dotenv", return_value=False):
    from media import youtube

# A inicialização legada de /kang cria tabelas durante o import.
# Desvia essa operação para um banco temporário também nos testes.
with tempfile.TemporaryDirectory() as _import_dir:
    _real_connect = sqlite3.connect
    with patch("sqlite3.connect", side_effect=lambda _path, *args, **kwargs:
               _real_connect(str(Path(_import_dir, "kang.db")), *args, **kwargs)):
        from media import kang
import rotina
import lobby


def query_update(data, uid=1):
    query = NS(data=data, from_user=NS(id=uid, first_name="Teste"),
               message=NS(chat=NS(id=10), chat_id=10, message_id=20, delete=AsyncMock()),
               answer=AsyncMock(), edit_message_text=AsyncMock())
    return NS(callback_query=query, effective_chat=NS(id=10)), query


async def _aguardar(condicao):
    limite = time.monotonic() + 10
    while not condicao():
        if time.monotonic() >= limite:
            raise AssertionError("condição não atingida em 10s")
        await asyncio.sleep(0.001)


def fmt(fid, height, *, audio=True, video=True, ext="mp4", url=None):
    return {"format_id": fid, "height": height,
            "vcodec": "h264" if video else "none",
            "acodec": "aac" if audio else "none", "ext": ext,
            "url": url or f"https://cdn.example/{fid}.{ext}"}


class RoutineSQLiteConcurrencyTests(unittest.TestCase):
    def test_concurrent_message_registration_does_not_drop_counts(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td, "rotina.db"))
            with patch.object(rotina, "DB_ROT", db_path), \
                    patch.object(rotina, "_DB_SCHEMA_PATHS", set()):
                with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
                    jobs = [pool.submit(rotina._registrar_msg, -100, "supergroup", "Teste",
                                        1000 + (i % 5), f"Pessoa {i % 5}", "2026-10-24")
                            for i in range(120)]
                    for job in jobs:
                        job.result(timeout=20)
                with sqlite3.connect(db_path, timeout=15) as conn:
                    total = conn.execute("SELECT SUM(qtd) FROM msgs").fetchone()[0]
                    self.assertEqual(total, 120)
                    self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")


class YouTubeClientConfigurationTests(unittest.TestCase):
    def test_authenticated_youtube_uses_web_client(self):
        opts = {"cookiefile": "/tmp/cookies.txt", "extractor_args": {
            "youtube": {"player_client": ["android", "web", "mweb"]}}}
        self.assertIs(dl._configure_youtube_client(opts, "https://www.youtube.com/watch?v=abc"), opts)
        self.assertEqual(opts["extractor_args"]["youtube"]["player_client"], ["web_embedded", "tv_samsung", "visionos", "android", "web"])

    def test_anonymous_youtube_leaves_client_selection_to_ytdlp(self):
        opts = {"extractor_args": {"youtube": {"player_client": ["android", "web"]}}}
        dl._configure_youtube_client(opts, "https://youtu.be/abc")
        self.assertNotIn("extractor_args", opts)

    def test_non_youtube_client_options_are_untouched(self):
        opts = {"cookiefile": "/tmp/cookies.txt", "extractor_args": {"instagram": {"foo": ["bar"]}}}
        dl._configure_youtube_client(opts, "https://instagram.com/p/abc")
        self.assertEqual(opts["extractor_args"]["instagram"]["foo"], ["bar"])


class FloodTests(unittest.TestCase):
    def test_telegram_retry_seconds(self):
        self.assertEqual(dl.parse_flood_wait(RetryAfter(37)), 37)

    def test_telegram_retry_timedelta(self):
        with patch.dict(os.environ, {"PTB_TIMEDELTA": "1"}):
            self.assertEqual(dl.parse_flood_wait(RetryAfter(timedelta(seconds=91))), 91)

    def test_plain_429(self):
        self.assertEqual(dl.parse_flood_wait(Exception("Too Many Requests: retry after 23")), 23)
        self.assertEqual(dl.parse_flood_wait(ValueError("bad file")), 0)

    def test_flood_wait_only_for_real_429(self):
        self.assertEqual(dl.parse_flood_wait(
            Exception("flood control: retry after 9")), 0)
        self.assertEqual(dl.parse_flood_wait(
            Exception("HTTP 429: retry after 9")), 9)
        fake = Exception("retry later")
        fake.retry_after = 9
        self.assertEqual(dl.parse_flood_wait(fake), 0)
        fake.status_code = 429
        self.assertEqual(dl.parse_flood_wait(fake), 9)


class FormatTests(unittest.TestCase):
    def test_requested_hd_beats_low_progressive(self):
        info = {"formats": [fmt("low", 360), fmt("hd", 1080, audio=False),
                            fmt("audio", None, video=False, ext="m4a")]}
        self.assertEqual(dl._pick_format(info, 1080, True)[0], "hd+audio")

    def test_height_beats_container_preference(self):
        info = {"formats": [fmt("low", 360), fmt("hd", 720, ext="webm")]}
        self.assertEqual(dl._pick_format(info, 720, True)[0], "hd")

    def test_progressive_wins_at_same_height(self):
        info = {"formats": [fmt("full", 720), fmt("video", 720, audio=False),
                            fmt("audio", None, video=False, ext="m4a")]}
        self.assertEqual(dl._pick_format(info, 720, True)[0], "full")

    def test_fallback_respects_height_everywhere(self):
        for merge in (False, True):
            for spec in (dl._generic_fallback("video", 720, merge),
                         dl._pick_format({"formats": []}, 720, merge)[0]):
                for branch in spec.split("/"):
                    self.assertIn("[height<=720]", branch)

    def test_incomplete_files_are_not_sent(self):
        with tempfile.TemporaryDirectory() as td:
            for name in ("media.mp4.part", "media.f137.mp4", "cover.jpg"):
                Path(td, name).write_bytes(b"partial")
            self.assertIsNone(dl._downloaded_file(td, {"ext": "mp4"}))
            Path(td, "media.mp4").write_bytes(b"complete")
            self.assertEqual(dl._downloaded_file(td, {"ext": "mp4"}), str(Path(td, "media.mp4")))

    def test_dir_size_counts_aria2_single_file(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "media.mp4").write_bytes(b"x" * 1000)
            Path(td, "media.mp4.aria2").write_bytes(b"y" * 10)
            self.assertEqual(dl._dir_size(td), 1010)
            Path(td, "media.mp4.aria2").unlink()
            Path(td, "media.mp4.part").write_bytes(b"y" * 10)
            self.assertEqual(dl._dir_size(td), 1010)
            Path(td, "media.mp4.part").unlink()
            Path(td, "media.f137.mp4").write_bytes(b"z" * 500)
            self.assertEqual(dl._dir_size(td), 500)

    def test_pick_format_estimates_size_from_tbr_and_duration(self):
        info = {"duration": 600, "formats": [
            {**fmt("big", 1080), "tbr": 8000},
            {**fmt("fits", 720), "tbr": 500},
        ]}
        with patch.object(dl, "MAX_UPLOAD_MB", 48):
            spec, _, est = dl._pick_format(info, 1080, True)
        self.assertEqual(spec, "fits")
        self.assertAlmostEqual(est, 500 * 1000 * 600 / 8 / (1024 * 1024),
                               places=3)

    def test_downloaded_file_video_mode_rejects_audio_only(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "media.m4a").write_bytes(b"audio")
            self.assertIsNone(dl._downloaded_file(td, {"ext": "m4a"}, "video"))
            self.assertEqual(dl._downloaded_file(td, {"ext": "m4a"}, "audio"),
                             str(Path(td, "media.m4a")))
            Path(td, "media.mp4").write_bytes(b"video")
            self.assertEqual(dl._downloaded_file(td, {"ext": "m4a"}, "video"),
                             str(Path(td, "media.mp4")))


class FastPathTests(unittest.IsolatedAsyncioTestCase):
    def test_carousel_is_not_reduced_to_first_image(self):
        info = {"entries": [{"url": "https://cdn.example/a.jpg"},
                            {"url": "https://cdn.example/b.jpg"}]}
        with patch.object(fastpath.yt_dlp, "YoutubeDL") as ydl:
            ydl.return_value.__enter__.return_value.extract_info.return_value = info
            self.assertIsNone(fastpath._extract_direct_sync("https://instagram.com/p/test"))

    def test_fastpath_cookies_use_safe_client_order(self):
        with tempfile.TemporaryDirectory() as td:
            cookiefile = str(Path(td, "cookies.txt"))
            Path(cookiefile).write_text("# Netscape HTTP Cookie File\n")
            with patch.object(fastpath.yt_dlp, "YoutubeDL") as ydl:
                ydl.return_value.__enter__.return_value.extract_info.return_value = None
                fastpath._extract_direct_sync("https://www.youtube.com/watch?v=abc", cookiefile)
            opts = ydl.call_args.args[0]
            self.assertEqual(opts["extractor_args"]["youtube"]["player_client"],
                             ["web_embedded", "tv_samsung", "visionos", "android", "web"])

    async def test_cooldown_also_applies_to_fast_path(self):
        msg = NS(text="https://www.tiktok.com/@user/video/1", reply_text=AsyncMock())
        update = NS(message=msg, effective_user=NS(id=77))
        with patch.object(autodl, "cooldown", {}), patch.object(autodl, "fast_inflight", set()), \
                patch.object(autodl, "_recent_sent", {}, create=True), \
                patch.object(dl, "active_downloads", set()), \
                patch.object(fastpath, "try_fast_send", AsyncMock(return_value=True)) as send:
            await autodl.auto_dl(update, NS())
            await autodl.auto_dl(update, NS())
            self.assertEqual(send.await_count, 1)
            msg.reply_text.assert_not_awaited()


class DownloadRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        native = patch.object(dl, 'fetch_post_media', AsyncMock(return_value=[]))
        native.start()
        self.addCleanup(native.stop)

    async def test_ip_block_stops_repeating_extraction_and_identifies_the_site(self):
        for mode in ("audio", "video"):
            extract = AsyncMock(side_effect=RuntimeError("[TikTok] Your IP address is blocked from accessing this post"))
            stop = Mock()
            with self.subTest(mode=mode), \
                    patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None, url=None: dict(extra or {})), \
                    patch.object(dl, "_extract_info_async", extract), \
                    patch.object(dl, "pode_usar_cookies", return_value=False), \
                    patch.object(dl, "has_aria2c", return_value=False), \
                    patch.object(dl.asyncio, "sleep", AsyncMock()), \
                    patch.object(dl, "edit_status", AsyncMock()) as status:
                await dl._process_download(NS(effective_chat=NS(id=1)), NS(),
                                           "https://www.tiktok.com/@user/video/123", NS(), mode, "720", "test", stop)
            extract.assert_awaited_once()
            self.assertIn("TikTok bloqueou o IP", status.call_args.args[1])
            self.assertNotIn("YouTube", status.call_args.args[1])
            stop.assert_called_once()

    async def test_failed_instagram_photo_fallback_preserves_the_access_error(self):
        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None, url=None: dict(extra or {})), \
                patch.object(dl, "_extract_info_async", AsyncMock(side_effect=RuntimeError("Instagram sent an empty media response"))), \
                patch.object(dl, "pode_usar_cookies", return_value=False), \
                patch.object(dl, "fetch_post_images", AsyncMock(return_value=[])), \
                patch.object(dl.asyncio, "sleep", AsyncMock()), \
                patch.object(dl, "edit_status", AsyncMock()) as status:
            await dl._process_download(NS(effective_chat=NS(id=1)), NS(),
                                       "https://instagram.com/p/ABC", NS(), "video", "720", "test", Mock())
        text = status.call_args.args[1]
        self.assertIn("Instagram não liberou", text)
        self.assertIn("pode ocorrer", text)
        self.assertNotIn("Esse post exige login", text)

    async def test_blank_read_error_is_retried_but_bad_request_is_not(self):
        for error, calls in ((NetworkError("httpx.ReadError:"), 2), (BadRequest("wrong file"), 1)):
            send = AsyncMock(side_effect=[error, "sent"])
            with self.subTest(error=type(error).__name__), \
                    patch.object(dl, "wait_for_send_slot", AsyncMock()), \
                    patch.object(dl.asyncio, "sleep", AsyncMock()):
                if calls == 2:
                    self.assertEqual(await dl.send_with_retry(send, 1, retries=1), "sent")
                else:
                    with self.assertRaises(BadRequest):
                        await dl.send_with_retry(send, 1, retries=1)
            self.assertEqual(send.await_count, calls)

    def test_authentication_messages_do_not_confuse_platforms(self):
        msg = dl._download_error_message("https://www.youtube.com/watch?v=abcdefghijk", "Sign in to confirm you're not a bot")
        self.assertIn("cookies.txt", msg)
        self.assertIn("YouTube", msg)
        msg = dl._download_error_message("https://x.com/user/status/123", "Login required; use cookies")
        self.assertNotIn("YouTube", msg)

    def test_formato_indisponivel_por_plataforma(self):
        erro = "ERROR: [TikTok] 123: Requested format is not available"
        msg = dl._download_error_message("https://www.tiktok.com/@a/video/123", erro)
        self.assertIn("TikTok", msg)
        self.assertNotIn("cookies", msg)
        msg = dl._download_error_message(
            "https://www.youtube.com/watch?v=abcdefghijk",
            "Requested format is not available")
        self.assertIn("cookies.txt", msg)

    async def test_instagram_never_receives_cookiefile_on_retry(self):
        extract = AsyncMock(side_effect=RuntimeError("extraction failed"))
        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None, url=None: {
                "cookiefile": "/fake/cookies.txt", **(extra or {})}), \
                patch.object(dl, "_extract_info_async", extract), \
                patch.object(dl, "pode_usar_cookies", return_value=False), \
                patch.object(dl, "fetch_post_images", AsyncMock(return_value=[])), \
                patch.object(dl.asyncio, "sleep", AsyncMock()), \
                patch.object(dl, "edit_status", AsyncMock()):
            await dl._process_download(NS(effective_chat=NS(id=1)), NS(),
                                       "https://instagram.com/p/test", NS(), "video", "720",
                                       "test", Mock())
        self.assertEqual(extract.await_count, 2)
        for call in extract.call_args_list:
            self.assertNotIn("cookiefile", call.args[1])

    async def test_unavailable_format_retry_changes_format_even_with_cookies(self):
        calls = []
        async def extract(url, opts, download, **kwargs):
            if not download:
                return {"title": "Test", "formats": [fmt("expired", 720)]}
            calls.append(dict(opts))
            if len(calls) == 1:
                raise RuntimeError("Requested format is not available")
            return {"title": "Test", "ext": "mp4"}
        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None, url=None: {
                "cookiefile": "/fake/cookies.txt", **(extra or {})}), \
                patch.object(dl, "_extract_info_async", side_effect=extract), \
                patch.object(dl, "pode_usar_cookies", return_value=True), \
                patch.object(dl, "has_aria2c", return_value=False), \
                patch.object(dl, "_downloaded_file", return_value=None), \
                patch.object(dl, "edit_status", AsyncMock()):
            await dl._process_download(NS(effective_chat=NS(id=1)), NS(),
                                       "https://youtube.com/watch?v=abcdefghijk", NS(),
                                       "video", "720", "test", Mock())
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0]["format"], calls[1]["format"])


    async def test_bot_check_skips_sleep_and_next_extraction_starts_with_cookies(self):
        calls = []
        async def extract(url, opts, download, **kwargs):
            calls.append('cookiefile' in opts)
            if len(calls) == 1:
                raise RuntimeError("Sign in to confirm you're not a bot")
            return {"title": "Test", "formats": [fmt("ok", 720)]}
        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None, url=None: {
                "cookiefile": "/fake/cookies.txt", **(extra or {})}), \
                patch.object(dl, "_extract_info_async", side_effect=extract), \
                patch.object(dl, "_anon_bloqueado_ate", 0.0), \
                patch.object(dl.asyncio, "sleep", AsyncMock()) as sleep:
            info, usar_cookies, _ = await dl._extract_with_retries(
                "https://youtube.com/watch?v=abcdefghijk", True)
            self.assertTrue(info)
            self.assertTrue(usar_cookies)
            sleep.assert_not_awaited()
            await dl._extract_with_retries("https://youtube.com/watch?v=abcdefghijk", True)
        self.assertEqual(calls, [False, True, True])

    async def test_download_reuses_extracted_info_only_on_first_attempt(self):
        seen = []
        async def extract(url, opts, download, **kwargs):
            seen.append(kwargs.get('info'))
            raise RuntimeError("Requested format is not available")
        with patch.object(dl, "_extract_info_async", side_effect=extract), \
                patch.object(dl.asyncio, "sleep", AsyncMock()):
            downloaded, _, _ = await dl._download_with_retries(
                "https://youtube.com/watch?v=abcdefghijk", {"format": "x"}, "/tmp",
                "video", 720, True, False, "/fake/cookies.txt", info={"title": "T"})
        self.assertFalse(downloaded)
        self.assertEqual(seen, [{"title": "T"}, None])


    def test_video_source_limit_respects_local_api_and_compression(self):
        with patch.object(dl, "USE_LOCAL_API", True), patch.object(dl, "MAX_UPLOAD_MB", 1900):
            self.assertEqual(dl._video_source_limit(60), 1900 * 1024 * 1024)
        with patch.object(dl, "USE_LOCAL_API", False), patch.object(dl, "MAX_UPLOAD_MB", 48):
            self.assertEqual(dl._video_source_limit(0), 256 * 1024 * 1024)
            self.assertGreater(dl._video_source_limit(120), 48 * 1024 * 1024)
        guard = dl._source_size_guard(10)
        with self.assertRaises(Exception):
            guard({"downloaded_bytes": 11})

    async def test_extract_deadline_aborts_slow_job(self):
        class SlowYdl:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def extract_info(self, url, download=False):
                time.sleep(0.3)
                return {"title": "x"}
        with patch.object(dl, "_JOB_DEADLINE_SECONDS", 0.05), \
                patch.object(dl.yt_dlp, "YoutubeDL", return_value=SlowYdl()):
            with self.assertRaisesRegex(Exception, "download-timeout"):
                await dl._extract_info_async("https://example.com/v", {}, download=True)

    async def test_thumb_failure_still_sends_audio(self):
        async def boom():
            raise RuntimeError("capa")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, "a.mp3")
            path.write_bytes(b"audio")
            sent = NS(caption="ok", caption_entities=[], edit_caption=AsyncMock(),
                      audio=NS(file_id="fid"), video=None)
            bot = NS(send_audio=AsyncMock(return_value=sent))
            async def fake_send(factory, chat, what):
                return await factory()
            with patch.object(dl, "send_with_retry", side_effect=fake_send), \
                    patch.object(fastpath, "set_cached", Mock()):
                await dl._send_downloaded(
                    NS(bot=bot), 1, NS(delete=AsyncMock()), str(path), "Titulo",
                    {}, "audio", td, time.time(), "https://youtu.be/x", "720", 0,
                    Mock(), thumb_task=asyncio.create_task(boom()))
            bot.send_audio.assert_awaited_once()
            self.assertIsNone(bot.send_audio.call_args.kwargs["thumbnail"])

    async def test_progress_bar_drops_intermediate_edits(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def edit(*args, **kwargs):
            started.set()
            await release.wait()
        message = NS(caption="x", edit_caption=AsyncMock(side_effect=edit),
                     edit_text=AsyncMock())
        bar = dl.DownloadProgressBar(asyncio.get_running_loop(), message)
        bar({"status": "downloading", "downloaded_bytes": 1, "total_bytes": 10})
        await asyncio.wait_for(started.wait(), 10)
        bar.last_update = 0
        bar({"status": "downloading", "downloaded_bytes": 2, "total_bytes": 10})
        for _ in range(10):
            await asyncio.sleep(0)
        self.assertEqual(message.edit_caption.await_count, 1)
        release.set()
        await _aguardar(lambda: not bar._edit_pending)

    async def test_carousel_caps_items_at_twenty(self):
        downloaded = []
        async def fetch(client, item, url, path):
            downloaded.append(item.url)
            Path(path).write_bytes(b"x")
        async def send_group(chat_id, media):
            return [NS(photo=[NS(file_id="f")], video=None, caption="",
                       caption_entities=[], edit_caption=AsyncMock()) for _ in media]
        bot = NS(send_media_group=AsyncMock(side_effect=send_group),
                 send_photo=AsyncMock(), send_video=AsyncMock(), local_mode=False)
        items = [social.PostMedia("photo", f"https://scontent.cdninstagram.com/{i}.jpg")
                 for i in range(25)]
        with patch.object(dl, "_download_post_item", side_effect=fetch), \
                patch.object(dl, "wait_for_send_slot", AsyncMock()), \
                patch.object(fastpath, "set_cached") as cache:
            ok = await dl._send_post_media(
                NS(bot=bot), 1, NS(delete=AsyncMock()), "Post",
                "https://instagram.com/p/ABC", items, Mock())
        self.assertTrue(ok)
        self.assertEqual(len(downloaded), 20)
        cache.assert_not_called()

    async def test_askdl_rechecks_active_after_search(self):
        url = "https://youtube.com/watch?v=abcdefghijk"
        async def buscar(_url):
            youtube.active_downloads.add((url, "audio"))
            return [{"title": "T"}], _url
        query = NS(from_user=NS(id=1), message=NS(delete=AsyncMock()),
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        context = NS(user_data={"ask_1": {"url": url, "owner": 1, "ts": time.time()}},
                     application=NS(create_task=Mock()))
        update = NS(callback_query=query, effective_chat=NS(id=1))
        with patch.object(youtube, "yt_buscar", side_effect=buscar), \
                patch.object(youtube, "active_downloads", set()):
            await youtube._askdl_callback(update, context, "askdl_a", ["askdl_a", "1"])
        context.application.create_task.assert_not_called()
        query.answer.assert_awaited()

    def test_social_walk_and_json_roots_survive_deep_nesting(self):
        node = {}
        cur = node
        for _ in range(300):
            cur["a"] = {}
            cur = cur["a"]
        self.assertLessEqual(len(list(social._walk(node))), 70)
        from bs4 import BeautifulSoup
        deep = "<script>" + '{"a":' * 300 + "1" + "}" * 300 + "</script>"
        list(social._json_roots(BeautifulSoup(deep, "html.parser")))

    def test_kang_resize_reduces_large_image(self):
        raw = io.BytesIO()
        Image.new("RGB", (5000, 4000), "red").save(raw, "PNG")
        out = Image.open(io.BytesIO(kang.resize_static(raw.getvalue())))
        self.assertLessEqual(max(out.size), 512)


class CookieTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_cookie_save_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td, "cookies.txt")
            old = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\told\n"
            new = old.replace(b"\told", b"\tnew")
            target.write_bytes(old)
            status = NS(edit_text=AsyncMock())
            msg = NS(document=NS(file_name="cookies.txt", file_id="test"),
                     reply_text=AsyncMock(return_value=status))
            update = NS(message=msg, effective_user=NS(id=1))
            bot = NS(get_file=AsyncMock(return_value=NS(download_as_bytearray=AsyncMock(return_value=new))))
            with patch.dict(os.environ, {"OWNER_ID": "1"}), \
                    patch.object(dl, "find_cookies", return_value=str(target)), \
                    patch.object(dl.http.cookiejar.MozillaCookieJar, "save", side_effect=OSError("disk full")):
                await dl.cookies_doc_handler(update, NS(bot=bot))
            self.assertTrue(target.exists())
            self.assertEqual(target.read_bytes(), old)

    async def test_cookie_upload_accepts_google_domain(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td, "cookies.txt")
            raw = (b"# Netscape HTTP Cookie File\n"
                   b".google.com\tTRUE\t/\tTRUE\t2147483647\tSID\tnovo\n"
                   b".example.com\tTRUE\t/\tTRUE\t2147483647\tSID\tfora\n")
            status = NS(edit_text=AsyncMock())
            msg = NS(document=NS(file_name="cookies.txt", file_id="test"),
                     reply_text=AsyncMock(return_value=status))
            update = NS(message=msg, effective_user=NS(id=1))
            bot = NS(get_file=AsyncMock(return_value=NS(
                download_as_bytearray=AsyncMock(return_value=raw))))
            with patch.dict(os.environ, {"OWNER_ID": "1"}), \
                    patch.object(dl, "find_cookies", return_value=str(target)):
                await dl.cookies_doc_handler(update, NS(bot=bot))
            saved = target.read_text()
            self.assertIn(".google.com", saved)
            self.assertNotIn("example.com", saved)
            self.assertIn("✅", status.edit_text.call_args.args[0])


class BackupTests(unittest.TestCase):
    def test_wrong_schema_cannot_replace_existing_database(self):
        with tempfile.TemporaryDirectory() as td:
            source, target = str(Path(td, "wrong.db")), str(Path(td, "rotina.db"))
            with closing(sqlite3.connect(source)) as conn, conn:
                conn.execute("CREATE TABLE unrelated (x)")
            with closing(sqlite3.connect(target)) as conn, conn:
                conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER)")
                conn.execute("CREATE TABLE chats (chat_id INTEGER, tipo TEXT, titulo TEXT)")
                conn.execute("INSERT INTO chats VALUES (1, 'group', 'Recife')")
            with self.assertRaises(ValueError):
                rotina._copiar_db(source, target, validar=True)
            with closing(sqlite3.connect(target)) as conn, conn:
                self.assertEqual(conn.execute("SELECT titulo FROM chats").fetchone()[0], "Recife")

    def test_wal_is_included_in_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            source, target = str(Path(td, "dados.db")), str(Path(td, "snapshot.db"))
            conn = sqlite3.connect(source)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE cfg (chat_id INTEGER PRIMARY KEY, cidade TEXT)")
                conn.execute("INSERT INTO cfg VALUES (1, 'Recife')")
                conn.commit()
                rotina._copiar_db(source, target)
                with closing(sqlite3.connect(target)) as backup:
                    self.assertEqual(backup.execute("SELECT cidade FROM cfg").fetchone()[0], "Recife")
            finally:
                conn.close()


class MaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_preserves_unrelated_files(self):
        with tempfile.TemporaryDirectory() as td:
            unrelated = Path(td, "important.txt")
            unrelated.write_text("preserve")
            stale = Path(td, "bot-download-stale")
            stale.mkdir()
            recent = Path(td, "bot-download-current")
            recent.mkdir()
            old = time.time() - 90000
            os.utime(unrelated, (old, old))
            os.utime(stale, (old, old))
            with patch.dict(os.environ, {"BOT_TMPDIR": td}), \
                    patch.object(rotina, "_db_files", return_value=[]), \
                    patch.object(fastpath, "DB_PATH", str(Path(td, "absent.db"))):
                await rotina.limpeza_diaria()
            self.assertTrue(unrelated.exists())
            self.assertFalse(stale.exists())
            self.assertTrue(recent.exists())


class TmpDirTests(unittest.TestCase):
    def test_downloader_recria_dir_apagado(self):
        with tempfile.TemporaryDirectory() as td:
            base = str(Path(td, "bot-tmp"))
            with patch.dict(os.environ, {"BOT_TMPDIR": base}), \
                    patch.object(dl, "_TMP_BASE", base):
                self.assertEqual(dl._tmp_dir(), base)
                shutil.rmtree(base)
                self.assertFalse(os.path.exists(base))
                self.assertEqual(dl._tmp_dir(), base)
                self.assertTrue(os.path.isdir(base))

    def test_kang_recria_dir_apagado(self):
        with tempfile.TemporaryDirectory() as td:
            base = str(Path(td, "bot-tmp"))
            with patch.dict(os.environ, {"BOT_TMPDIR": base}), \
                    patch.object(kang, "_KANG_TMP", base):
                self.assertEqual(kang._kang_tmp_dir(), base)
                shutil.rmtree(base)
                self.assertFalse(os.path.exists(base))
                self.assertEqual(kang._kang_tmp_dir(), base)
                self.assertTrue(os.path.isdir(base))


class KangTests(unittest.IsolatedAsyncioTestCase):
    def test_compound_emojis_stay_together(self):
        self.assertEqual(kang.extract_emojis("🔥 👨‍👩‍👧‍👦 🇧🇷 👍🏽 1️⃣"),
                         ["🔥", "👨‍👩‍👧‍👦", "🇧🇷", "👍🏽", "1️⃣"])

    def test_photo_orientation_is_preserved(self):
        im = Image.new("RGB", (40, 80))
        exif = im.getexif()
        exif[274] = 6
        raw = io.BytesIO()
        im.save(raw, format="JPEG", exif=exif)
        out = Image.open(io.BytesIO(kang.resize_static(raw.getvalue())))
        self.assertEqual(out.size, (512, 256))

    async def test_expired_menu_does_not_create_pack(self):
        update, query = query_update("kg_new")
        pending = {(10, 20): {"user_id": 1, "ts": time.time() - 1000, "packs": [],
                               "data": b"x", "filename": "a.webp", "pack_type": "static"}}
        bot = NS(get_me=AsyncMock(return_value=NS(username="testbot")))
        with patch.object(kang, "pending_kang", pending), \
                patch.object(kang, "_create_new", AsyncMock(return_value="pack")) as create:
            await kang.callback_kang(update, NS(bot=bot))
            create.assert_not_awaited()
        self.assertIn("expirado", query.answer.call_args.args[0].lower())


class DamasTests(unittest.TestCase):
    def board(self, **pieces):
        b = [" "] * 64
        for pos, piece in pieces.items():
            b[int(pos[1:])] = piece
        return b

    def game(self, board, **values):
        return {"board": board, "turn": "w", "sel": None, "travada": None, "sem_cap": 0,
                "status": "playing", "resultado": "", "w_id": 1, "w_nome": "A",
                "b_id": 2, "b_nome": "B", **values}

    def test_largest_capture_is_mandatory(self):
        board = self.board(p42="w", p33="b", p17="b", p37="w", p28="b")
        self.assertEqual(damas._gen_passos(board, "w"), [(42, 24, 33)])

    def test_promotion_waits_until_chain_finishes(self):
        board = self.board(p17="w", p10="b", p12="b")
        game = self.game(board)
        with patch.object(damas, "_reg"):
            self.assertFalse(damas._fazer_passo(game, (17, 3, 10)))
            self.assertEqual(game["board"][3], "w")
            self.assertEqual(game["turn"], "w")
            self.assertIn((3, 21, 12), damas._gen_passos(board, "w", 3))
            damas._fazer_passo(game, (3, 21, 12))
        self.assertEqual(board[21], "w")
        self.assertEqual(game["status"], "over")

    def test_captured_piece_blocks_reverse_jump(self):
        board = self.board(p42="W", p33="b", p51="b")
        game = self.game(board)
        with patch.object(damas, "_reg"):
            damas._fazer_passo(game, (42, 24, 33))
        self.assertEqual(game["turn"], "b")
        self.assertIsNone(game["travada"])
        self.assertEqual(board[33], " ")

    def test_pawn_move_resets_draw_counter(self):
        game = self.game(self.board(p42="w", p1="B"), sem_cap=39)
        with patch.object(damas, "_reg"):
            damas._fazer_passo(game, (42, 33, None))
        self.assertEqual(game["status"], "playing")
        self.assertEqual(game["sem_cap"], 0)

    def test_win_takes_precedence_over_draw(self):
        game = self.game(self.board(p17="W", p1="b", p8="w", p19="w"), sem_cap=39)
        with patch.object(damas, "_reg"):
            damas._fazer_passo(game, (17, 10, None))
        self.assertIn("venceu", game["resultado"])

    def test_initial_board_and_bot_move_are_legal(self):
        board = damas._tabuleiro_novo()
        original = board[:]
        self.assertEqual(damas._conta(board, "w"), 12)
        self.assertEqual(damas._conta(board, "b"), 12)
        game = self.game(board, b_id=0, diff="impossivel")
        self.assertIn(damas._jogada_bot(game), damas._gen_passos(board, "b"))
        self.assertEqual(board, original)


class ExistingGameTests(unittest.TestCase):
    def test_tic_tac_toe_bot_blocks_immediate_loss(self):
        game = {"board": ["X", "X", " ", " ", "O", " ", " ", " ", " "],
                "x_id": 1, "o_id": 0, "diff": "impossivel"}
        original = game["board"][:]
        self.assertEqual(velha._bot_move(game), 2)
        self.assertEqual(game["board"], original)

    def test_mines_first_click_is_safe(self):
        for cell in range(25):
            game = {}
            minas._plantar(game, cell)
            self.assertNotIn(cell, game["minas"])
            self.assertEqual(len(game["minas"]), 5)

    def test_hangman_accents_and_spaces(self):
        game = forca.JogoDaForca()
        game.palavra_secreta = "PÃO DE LÓ"
        for letter in "PAODEL":
            game.tentar_letra(letter)
        self.assertTrue(game.is_game_over())


class LobbyAndScoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_lobby_button_cannot_replace_an_active_game(self):
        update, query = query_update("lb_memoria")
        owners = {(10, 20): 1}
        with patch.object(lobby, "donos_lobby", owners), \
                patch.object(lobby, "_donos_lobby_ts", {(10, 20): time.time()}), \
                patch("games.memoria.cmd_memoria", new_callable=AsyncMock) as memory, \
                patch("games.minas.cmd_minas", new_callable=AsyncMock) as mines:
            await lobby.callback_lobby(update, NS())
            query.data = "lb_minas"
            await lobby.callback_lobby(update, NS())
        memory.assert_awaited_once()
        mines.assert_not_awaited()
        self.assertNotIn((10, 20), owners)

    async def test_failed_game_open_keeps_lobby_available(self):
        update, query = query_update("lb_memoria")
        owners = {(10, 20): 1}
        with patch.object(lobby, "donos_lobby", owners), \
                patch.object(lobby, "_donos_lobby_ts", {(10, 20): time.time()}), \
                patch("games.memoria.cmd_memoria", side_effect=RuntimeError("offline")):
            await lobby.callback_lobby(update, NS())
        self.assertEqual(owners[(10, 20)], 1)

    async def test_mines_score_failure_does_not_leave_finished_board_stuck(self):
        update, query = query_update("mi_game_s0")
        game = {"uid": 1, "nome": "Teste", "status": "playing", "minas": set(range(20, 25)),
                "abertas": set(range(1, 20)), "flags": set(), "flag": False,
                "inicio": time.time(), "criado_em": time.time(), "resultado": ""}
        with patch.object(minas, "jogos_minas", {"game": game}), \
                patch.object(minas, "_salva_recorde", side_effect=sqlite3.OperationalError("locked")):
            await minas.callback_minas(update, NS())
        self.assertEqual(game["status"], "over")
        self.assertIn("não consegui salvar", game["resultado"])
        query.edit_message_text.assert_awaited_once()

    async def test_old_mines_menu_does_not_edit_a_started_game(self):
        update, query = query_update("mi_game_pback")
        with patch.object(minas, "jogos_minas", {
                "game": {"uid": 1, "status": "playing", "criado_em": time.time()}}):
            await minas.callback_minas(update, NS())
        query.edit_message_text.assert_not_awaited()


class CacheTests(unittest.TestCase):
    def test_audio_does_not_evict_video_and_resolutions_are_separate(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.object(fastpath, "DB_PATH", str(Path(td, "cache.db"))):
            fastpath.set_cached("https://example.com/a", "video", "video")
            fastpath.set_cached("https://example.com/a", "audio", "audio")
            self.assertEqual(fastpath.get_cached_kind("https://example.com/a", "video"), "video")
            self.assertEqual(fastpath.get_cached_kind("https://example.com/a", "audio"), "audio")
            fastpath.set_cached("https://example.com/a", "720", "video", resolution="720")
            fastpath.set_cached("https://example.com/a", "1080", "video", resolution="1080")
            self.assertEqual(fastpath.get_cached_kind("https://example.com/a", "video", "720"), "720")
            self.assertEqual(fastpath.get_cached_kind("https://example.com/a", "video", "1080"), "1080")

    def test_legacy_cache_is_not_mistaken_for_requested_resolution(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.object(fastpath, "DB_PATH", str(Path(td, "cache.db"))):
            fastpath.set_cached("https://youtube.com/watch?v=abcdefghijk", "old-low", "video")
            self.assertIsNone(fastpath.get_cached_kind(
                "https://youtube.com/watch?v=abcdefghijk", "video", "1080"))


class YouTubeCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tasks = []
        for name, value in (("_next_allowed_by_chat", {}), ("_flood_wait_until", 0.0),
                            ("_SEND_INTERVAL", 0.0)):
            setting = patch.object(dl, name, value)
            setting.start()
            self.addCleanup(setting.stop)
        dns = patch.object(youtube, "url_publica_com_dns",
                           AsyncMock(return_value=True))
        dns.start()
        self.addCleanup(dns.stop)

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def spawn(self, coro, **kwargs):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    def context(self):
        return NS(application=NS(create_task=self.spawn), user_data={"search_test": {
            "owner": 1, "ts": time.time(), "results": [{"id": "abcdefghijk"}]}})

    async def test_successful_cache_send_is_not_repeated_if_answer_expires(self):
        update, query = query_update("dl_a:0:test")
        query.answer.side_effect = RuntimeError("Query is too old")
        query.message.reply_audio = AsyncMock()
        context = self.context()
        queue = asyncio.Queue()
        with patch.object(youtube, "get_cached_kind", return_value="cached"), \
                patch.object(youtube, "send_with_retry", AsyncMock(return_value=NS())) as send, \
                patch.object(youtube, "download_queue", queue), \
                patch.object(youtube, "active_downloads", set()), \
                patch.object(youtube, "cancel_tokens", {}):
            await youtube.youtube_button_handler(update, context)
            await asyncio.gather(*self.tasks)
            self.assertEqual(send.await_count, 2)
            self.assertEqual(send.call_args.args[2], "remover painel do YouTube")
            self.assertTrue(queue.empty())

    async def test_waiting_for_cache_send_releases_callbacks_and_rejects_duplicate(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def send(*args):
            entered.set()
            await release.wait()
        update, query = query_update("dl_v:0:test:720")
        context = self.context()
        active = set()
        with patch.object(youtube, "get_cached_kind", return_value="cached"), \
                patch.object(youtube, "send_with_retry", side_effect=send) as sending, \
                patch.object(youtube, "active_downloads", active):
            await asyncio.wait_for(youtube.youtube_button_handler(update, context), 10)
            await asyncio.wait_for(entered.wait(), 10)
            self.assertFalse(self.tasks[0].done())
            query.answer.assert_awaited_once()
            await youtube.youtube_button_handler(update, context)
            self.assertEqual(len(self.tasks), 1)
            self.assertEqual(sending.await_count, 1)
            release.set()
            await asyncio.gather(*self.tasks)
        self.assertFalse(active)

    async def test_invalid_cache_queues_job_with_its_own_status(self):
        update, query = query_update("dl_a:0:test")
        status = NS(edit_text=AsyncMock())
        query.message.reply_text = AsyncMock(return_value=status)
        queue, active, tokens = asyncio.Queue(), set(), {}
        async def send(factory, chat_id, what):
            if what == "reenvio áudio":
                raise RuntimeError("bad file id")
            return await factory()
        with patch.object(youtube, "get_cached_kind", return_value="expired"), \
                patch.object(youtube, "send_with_retry", side_effect=send), \
                patch.object(youtube, "download_queue", queue), \
                patch.object(youtube, "active_downloads", active), \
                patch.object(youtube, "cancel_tokens", tokens):
            await youtube.youtube_button_handler(update, self.context())
            await asyncio.gather(*self.tasks)
        self.assertEqual(queue.qsize(), 1)
        job = queue.get_nowait()
        queue.task_done()
        self.assertIs(job[3], status)
        self.assertIs(next(iter(tokens.values()))["job"], job)
        self.assertIn((job[2], "audio"), active)
        query.edit_message_text.assert_not_awaited()
        status.edit_text.assert_not_awaited()
        self.assertIn("reply_markup", query.message.reply_text.call_args.kwargs)
        query.message.delete.assert_awaited_once()

    async def test_failed_status_releases_download_reservation(self):
        update, query = query_update("dl_a:0:test")
        query.message.reply_text = AsyncMock(side_effect=RuntimeError("cannot send"))
        url = "https://youtube.com/watch?v=abcdefghijk"
        active = {(url, "audio")}
        with patch.object(youtube, "get_cached_kind", return_value=None), \
                patch.object(youtube, "active_downloads", active):
            with self.assertRaisesRegex(RuntimeError, "cannot send"):
                await youtube._download_selection(update, NS(), query, url, "audio", "720", "Test")
        self.assertFalse(active)
        query.message.delete.assert_not_awaited()

    async def test_cancelled_cache_send_releases_download_reservation(self):
        entered = asyncio.Event()
        async def send(*args):
            entered.set()
            await asyncio.Event().wait()
        update, query = query_update("dl_a:0:test")
        active = set()
        with patch.object(youtube, "get_cached_kind", return_value="cached"), \
                patch.object(youtube, "send_with_retry", side_effect=send), \
                patch.object(youtube, "active_downloads", active):
            await youtube.youtube_button_handler(update, self.context())
            await asyncio.wait_for(entered.wait(), 10)
            self.tasks[0].cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
        self.assertFalse(active)

    async def test_queue_failure_cleans_up_cancel_token_and_reservation(self):
        update, query = query_update("dl_a:0:test")
        query.message.reply_text = AsyncMock(return_value=NS(edit_text=AsyncMock()))
        queue = asyncio.Queue(maxsize=1)
        queue.put_nowait("existing")
        url = "https://youtube.com/watch?v=abcdefghijk"
        active, tokens = {(url, "audio")}, {}
        with patch.object(youtube, "get_cached_kind", return_value=None), \
                patch.object(youtube, "active_downloads", active), \
                patch.object(youtube, "cancel_tokens", tokens), \
                patch.object(youtube, "download_queue", queue):
            await youtube._download_selection(update, NS(), query, url, "audio", "720", "Test")
        self.assertFalse(active)
        self.assertFalse(tokens)
        query.message.delete.assert_not_awaited()

    async def test_panel_failure_does_not_repeat_cached_media(self):
        update, query = query_update("dl_a:0:test")
        query.message.reply_audio = AsyncMock()
        query.message.delete.side_effect = RuntimeError("already deleted")
        queue = asyncio.Queue()
        with patch.object(youtube, "get_cached_kind", return_value="cached"), \
                patch.object(youtube, "download_queue", queue), \
                patch.object(youtube, "active_downloads", set()), \
                self.assertLogs(youtube.logger, level="WARNING"):
            await youtube._download_selection(update, NS(), query, "https://youtu.be/test",
                                              "audio", "720", "Test")
        query.message.reply_audio.assert_awaited_once()
        self.assertTrue(queue.empty())


class SendPacingTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_flood_wait_is_rechecked_before_reserved_send(self):
        clock, waits = [100.0], []
        async def sleep(delay):
            waits.append(delay)
            clock[0] += delay
            if len(waits) == 1:
                dl.handle_flood_wait(30)
        with patch.object(dl, "time", NS(time=lambda: clock[0])), \
                patch.object(dl.asyncio, "sleep", side_effect=sleep), \
                patch.object(dl, "_next_allowed_by_chat", {10: 101.0}), \
                patch.object(dl, "_flood_wait_until", 0.0):
            await dl.wait_for_send_slot(10)
            self.assertGreaterEqual(clock[0], dl._flood_wait_until)
        self.assertEqual(waits, [1.0, 32.0])

    async def test_large_chat_map_keeps_pending_reservations(self):
        reservations = {cid: 150.0 for cid in range(2001)}
        with patch.object(dl, "time", NS(time=lambda: 100.0)), \
                patch.object(dl, "_next_allowed_by_chat", reservations), \
                patch.object(dl, "_flood_wait_until", 0.0):
            await dl.wait_for_send_slot(9999)
        self.assertEqual(reservations[10], 150.0)
        self.assertGreater(reservations[9999], 100.0)

    def test_send_interval_matches_telegram_limit(self):
        self.assertEqual(dl._SEND_INTERVAL, 1.0)


class JobCapTests(unittest.TestCase):
    def test_teto_por_usuario_e_liberacao(self):
        with patch.object(dl, "_jobs_por_usuario", {}):
            self.assertTrue(all(dl.reservar_job(1) for _ in range(5)))
            self.assertFalse(dl.reservar_job(1))
            self.assertTrue(dl.reservar_job(2))
            dl.liberar_job(1)
            self.assertTrue(dl.reservar_job(1))
            for _ in range(5):
                dl.liberar_job(1)
            self.assertNotIn(1, dl._jobs_por_usuario)


class ChangelogTests(unittest.TestCase):
    def test_formatar_changelog_mostra_titulo_e_bullets(self):
        bruto = ("1.11.2: download mais rapido\x00- Sem extracao dupla\n"
                 "- Capa em paralelo\x1e1.11.1: playlist\x00- Sem status por faixa\x1e")
        texto = rotina._formatar_changelog(bruto)
        self.assertIn("<b>1.11.2: download mais rapido</b>", texto)
        self.assertIn("• Sem extracao dupla", texto)
        self.assertIn("• Capa em paralelo", texto)
        self.assertIn("<b>1.11.1: playlist</b>", texto)
        self.assertIn("• Sem status por faixa", texto)

    def test_formatar_changelog_nao_corta_bloco_no_meio(self):
        bruto = "\x1e".join(
            f"{i}.0: titulo {i}\x00- " + "x" * 900 for i in range(6)) + "\x1e"
        texto = rotina._formatar_changelog(bruto)
        self.assertLessEqual(len(texto), 3500)
        self.assertEqual(texto.count("<b>"), texto.count("</b>"))
        self.assertTrue(texto.endswith("x" * 300))

    def test_formatar_changelog_sem_corpo_mostra_so_titulo(self):
        self.assertEqual(rotina._formatar_changelog("monkeydhbot: Correcao simples"),
                         "<b>Correcao simples</b>")


class UpdateCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_update_retries_dependencies_even_if_git_is_current(self):
        status = NS(edit_text=AsyncMock(), chat_id=1, message_id=2)
        msg = NS(reply_text=AsyncMock(return_value=status))
        update = NS(effective_user=NS(id=1), message=msg)
        pull = NS(returncode=0, communicate=AsyncMock(return_value=(b"Already up to date.", None)))
        freeze = NS(returncode=0, communicate=AsyncMock(return_value=(b"pacote==1.0", None)))
        pip = NS(returncode=0, communicate=AsyncMock(return_value=(b"", None)))
        ytdlp = NS(returncode=0, communicate=AsyncMock(return_value=(b"", None)))
        with tempfile.TemporaryDirectory() as td, \
                patch.object(rotina, "BASE_ROT", td), \
                patch.object(rotina, "owner_id", return_value=1), \
                patch.object(rotina.asyncio, "create_subprocess_exec", AsyncMock(side_effect=[pull, freeze, pip, ytdlp, NS(returncode=0, communicate=AsyncMock(return_value=(b"", None)))])) as spawn, \
                patch.object(rotina.asyncio, "sleep", AsyncMock()), \
                patch.object(rotina.os, "execv") as restart:
            await rotina.cmd_atualizar(update, NS())
            final = Path(td, ".restart.json").read_text()
        self.assertEqual(spawn.await_count, 5)
        self.assertIn("freeze", spawn.await_args_list[1].args)
        restart.assert_called_once()
        self.assertNotIn("Novidades", final)
        self.assertIn("<b>MonkeyBOT - v", final)
        self.assertIn(" - Python</b>", final)

    async def test_update_continues_when_ytdlp_upgrade_fails(self):
        status = NS(edit_text=AsyncMock(), chat_id=1, message_id=2)
        msg = NS(reply_text=AsyncMock(return_value=status))
        update = NS(effective_user=NS(id=1), message=msg)
        pull = NS(returncode=0, communicate=AsyncMock(return_value=(b"Already up to date.", None)))
        freeze = NS(returncode=0, communicate=AsyncMock(return_value=(b"pacote==1.0", None)))
        pip = NS(returncode=0, communicate=AsyncMock(return_value=(b"", None)))
        ytdlp = NS(returncode=1, communicate=AsyncMock(return_value=(b"ERROR: no matching distribution", None)))
        with tempfile.TemporaryDirectory() as td, \
                patch.object(rotina, "BASE_ROT", td), \
                patch.object(rotina, "owner_id", return_value=1), \
                patch.object(rotina.asyncio, "create_subprocess_exec", AsyncMock(side_effect=[pull, freeze, pip, ytdlp, NS(returncode=0, communicate=AsyncMock(return_value=(b"", None)))])) as spawn, \
                patch.object(rotina.asyncio, "sleep", AsyncMock()), \
                patch.object(rotina.os, "execv") as restart:
            await rotina.cmd_atualizar(update, NS())
            final = Path(td, ".restart.json").read_text()
        self.assertEqual(spawn.await_count, 5)
        restart.assert_called_once()
        self.assertIn("-U", spawn.await_args_list[3].args)
        self.assertIn("yt-dlp[default]", spawn.await_args_list[3].args)
        self.assertNotIn("Novidades", final)

    async def test_update_shows_changelog_when_git_pulls_new_commits(self):
        status = NS(edit_text=AsyncMock(), chat_id=1, message_id=2)
        msg = NS(reply_text=AsyncMock(return_value=status))
        update = NS(effective_user=NS(id=1), message=msg)
        pull = NS(returncode=0, communicate=AsyncMock(return_value=(b"Updating abc1234..def5678\n 1 file changed, 1 insertion(+)", None)))
        log = NS(returncode=0, communicate=AsyncMock(return_value=(b"monkeydhbot: Corrige teste do /atualizar (V1.1.1)", None)))
        freeze = NS(returncode=0, communicate=AsyncMock(return_value=(b"pacote==1.0", None)))
        pip = NS(returncode=0, communicate=AsyncMock(return_value=(b"", None)))
        ytdlp = NS(returncode=0, communicate=AsyncMock(return_value=(b"", None)))
        with tempfile.TemporaryDirectory() as td, \
                patch.object(rotina, "BASE_ROT", td), \
                patch.object(rotina, "owner_id", return_value=1), \
                patch.object(rotina.asyncio, "create_subprocess_exec", AsyncMock(side_effect=[pull, log, freeze, pip, ytdlp, NS(returncode=0, communicate=AsyncMock(return_value=(b"", None)))])) as spawn, \
                patch.object(rotina.asyncio, "sleep", AsyncMock()), \
                patch.object(rotina.os, "execv") as restart:
            await rotina.cmd_atualizar(update, NS())
            final = Path(td, ".restart.json").read_text()
        self.assertEqual(spawn.await_count, 6)
        restart.assert_called_once()
        self.assertIn("Novidades", final)
        self.assertIn("Corrige teste do /atualizar (V1.1.1)", final)
        self.assertNotIn("monkeydhbot:", final)
        self.assertIn("<b>MonkeyBOT - v", final)
        self.assertIn(" - Python</b>", final)
        self.assertIn("\\n\\n\\n", final)
        self.assertGreater(final.index("MonkeyBOT"), final.index("Novidades"))


class HandlerTests(unittest.TestCase):
    def test_slow_commands_do_not_block_games(self):
        # A aplicação é construída sem iniciar polling ou acessar o Telegram.
        with patch("dotenv.load_dotenv", return_value=False):
            import main
        from telegram.ext import Application
        captured = []
        with patch.object(main, "BOT_TOKEN", "123:test"), \
                patch.object(main, "cookies_status", return_value="test"), \
                patch.object(main, "find_cookies", return_value="test"), \
                patch.object(main, "_has_impersonate", return_value=False), \
                patch.object(Application, "run_polling", lambda app, **kw: captured.append(app)):
            main.main()
        handlers = {h.callback.__name__: h for h in captured[0].handlers[0]}
        for name in ("cmd_yt", "cmd_kang", "callback_kang", "_kang_reply_ou_link", "cmd_gsm", "cmd_speed", "auto_dl", "cmd_logs", "cmd_atualizar", "cmd_restart", "cmd_restaurar", "cmd_backup", "gsm_callback", "youtube_button_handler", "_documento_ou_link"):
            self.assertFalse(handlers[name].block, name)
        self.assertEqual(handlers["cmd_kang"].commands, frozenset(("kang",)))
        for extra in ("cmd_mypacks", "cmd_switch", "cmd_newpack"):
            self.assertNotIn(extra, handlers)
        self.assertTrue(handlers["callback_damas"].block)
        self.assertTrue(handlers["callback_velha"].block)


class ErrorHandlerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_polling_connection_failures_are_grouped_without_hiding_other_errors(self):
        from diagnostics import Diagnostics
        with patch("dotenv.load_dotenv", return_value=False):
            import main
        with tempfile.TemporaryDirectory() as td:
            service = Diagnostics(td, owner=1).install(capture=False, console=io.StringIO())
            try:
                data = {"_diagnostics": service}
                async def polling_action_cb(error):
                    raise error
                async def report(error, now, update=None):
                    try:
                        await polling_action_cb(error)
                    except Exception as caught:
                        with patch.object(main, "time", NS(monotonic=lambda: now)):
                            await main.on_error(update, NS(error=caught, application=NS(bot_data=data)))
                await report(NetworkError("httpx.ReadError:"), 100)
                await report(NetworkError("httpx.ReadError:"), 200)
                self.assertEqual(service.pending_count, 1)
                self.assertIn("reconexão automática", service.report().decode())
                await report(NetworkError("httpx.ReadError:"), 401)
                self.assertEqual(service.pending_count, 2)
                await report(BadRequest("invalid API parameters"), 402)
                await report(RuntimeError("processing failure"), 403)
                await report(NetworkError("httpx.ReadError:"), 404, NS(update_id=1))
                self.assertEqual(service.pending_count, 5)
                # Sem origem no polling, uma falha de tarefa continua sendo reportada.
                await main.on_error(None, NS(error=NetworkError("background task network error"),
                                             application=NS(bot_data=data)))
                self.assertEqual(service.pending_count, 6)
            finally:
                service.close()

    async def test_application_errors_feed_private_diagnostics_without_message_contents(self):
        from diagnostics import Diagnostics
        from telegram.error import BadRequest
        with patch("dotenv.load_dotenv", return_value=False):
            import main
        with tempfile.TemporaryDirectory() as td:
            service = Diagnostics(td, owner=1).install(capture=False, console=io.StringIO())
            try:
                update = NS(update_id=12, effective_chat=NS(id=-20), effective_user=NS(id=1),
                            callback_query=None, effective_message=NS(text="private message text"))
                try:
                    raise RuntimeError("unexpected processing failure")
                except RuntimeError as error:
                    await main.on_error(update, NS(error=error))
                report = service.report().decode()
                self.assertIn("RuntimeError", report)
                self.assertIn("chat=-20", report)
                self.assertNotIn("private message text", report)
                self.assertEqual(service.pending_count, 1)
                await main.on_error(update, NS(error=BadRequest("message is not modified")))
                self.assertEqual(service.pending_count, 1)
            finally:
                service.close()


class AdditionalDamasTests(unittest.TestCase):
    board = DamasTests.board
    game = DamasTests.game

    def test_promotion_on_last_capture(self):
        board = self.board(p17="w", p10="b", p60="b")
        game = self.game(board)
        with patch.object(damas, "_reg"):
            self.assertTrue(damas._fazer_passo(game, (17, 3, 10)))
        self.assertEqual(board[3], "W")
        self.assertEqual(board[10], " ")
        self.assertEqual(game["turn"], "b")

    def test_draw_after_twenty_moves_each_with_kings(self):
        game = self.game(self.board(p56="W", p7="B"), sem_cap=39)
        with patch.object(damas, "_reg"):
            damas._fazer_passo(game, (56, 49, None))
        self.assertEqual(game["status"], "over")
        self.assertIn("Empate", game["resultado"])


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_job_reports_error_and_next_job_runs(self):
        queue = asyncio.Queue()
        first = (NS(), NS(), "url1", NS(), "video", "720", "A")
        second = (NS(), NS(), "url2", NS(), "audio", None, "B")
        queue.put_nowait(first)
        queue.put_nowait(second)
        active = {("url1", "video"), ("url2", "audio")}
        tokens = {"one": {"job": first}, "two": {"job": second}}
        with patch.object(dl, "download_queue", queue), \
                patch.object(dl, "active_downloads", active), \
                patch.object(dl, "cancel_tokens", tokens), \
                patch.object(dl, "process_download", AsyncMock(side_effect=[OSError("disk full"), None])) as process, \
                patch.object(dl, "edit_status", AsyncMock()) as status:
            worker = asyncio.create_task(dl.download_worker())
            try:
                await asyncio.wait_for(queue.join(), 10)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            self.assertEqual(process.await_count, 2)
            status.assert_awaited_once()
        self.assertFalse(active)
        self.assertFalse(tokens)


class ConcurrentDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_link_is_reserved_until_it_enters_queue(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def reply(text, **kw):
            started.set()
            await release.wait()
            return NS(edit_text=AsyncMock())
        url = "https://www.tiktok.com/@user/video/1"
        first = NS(message=NS(text=url, reply_text=AsyncMock(side_effect=reply)),
                   effective_user=NS(id=1))
        second = NS(message=NS(text=url, reply_text=AsyncMock(return_value=NS(edit_text=AsyncMock()))),
                    effective_user=NS(id=2))
        queue = asyncio.Queue()
        with patch.object(autodl, "cooldown", {}), patch.object(autodl, "fast_inflight", set()), \
                patch.object(dl, "active_downloads", set()), \
                patch.object(dl, "cancel_tokens", {}), patch.object(dl, "download_queue", queue), \
                patch.object(fastpath, "try_fast_send", AsyncMock(return_value=False)) as fast:
            job = asyncio.create_task(autodl.auto_dl(first, NS()))
            try:
                await asyncio.wait_for(started.wait(), 10)
                await autodl.auto_dl(second, NS())
            finally:
                release.set()
                await job
            self.assertEqual(fast.await_count, 1)
            self.assertEqual(queue.qsize(), 1)


class CookieScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_instagram_search_does_not_load_youtube_cookies(self):
        with patch.object(youtube, "base_ydl_opts", return_value={"cookiefile": "/fake/cookies.txt"}), \
                patch.object(youtube.yt_dlp, "YoutubeDL") as ydl:
            ydl.return_value.__enter__.return_value.extract_info.return_value = {"id": "a"}
            await youtube.yt_search_ydl("https://instagram.com/p/a")
            self.assertNotIn("cookiefile", ydl.call_args.args[0])

    def test_cookie_domain_policy(self):
        with patch.object(dl.os.path, "exists", return_value=True):
            for url in ("https://youtube.com/watch?v=a", "https://m.youtube.com/watch?v=a",
                        "https://youtu.be/a"):
                self.assertTrue(dl.pode_usar_cookies(url), url)
            for url in ("https://instagram.com/p/a", "https://x.com/user/status/1",
                        "https://youtube.com.example.org/a", "https://example.org/youtube.com/a"):
                self.assertFalse(dl.pode_usar_cookies(url), url)


class DamasSimulationTests(unittest.TestCase):
    def test_complete_random_games_preserve_board_invariants(self):
        import random
        rng = random.Random(2026)
        with patch.object(damas, "_reg"):
            for _ in range(12):
                game = DamasTests.game(self, damas._tabuleiro_novo())
                for _ in range(250):
                    if game["status"] == "over":
                        break
                    before = game["board"][:]
                    legal = damas._gen_passos(game["board"], game["turn"], game["travada"])
                    self.assertEqual(before, game["board"])
                    self.assertTrue(legal)
                    step = rng.choice(legal)
                    previous_count = sum(damas._dono(p) is not None for p in before)
                    finished = damas._fazer_passo(game, step)
                    count = sum(damas._dono(p) is not None for p in game["board"])
                    self.assertEqual(count, previous_count - (step[2] is not None))
                    if finished:
                        self.assertNotIn(damas.CAPTURADA, game["board"])
                    else:
                        self.assertEqual(game["travada"], step[1])


class OriginalMediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_containers_are_sent_with_original_extension(self):
        for mode, ext in (("video", "webm"),):
            with self.subTest(mode=mode):
                async def extract(url, opts, download, **kwargs):
                    info = {"title": "sample", "ext": ext, "formats": [fmt("source", 720, ext=ext)]}
                    if download:
                        Path(opts["outtmpl"].replace("%(ext)s", ext)).write_bytes(b"media")
                    return info
                sent = NS(caption="ok", caption_entities=[], edit_caption=AsyncMock())
                bot = NS(send_document=AsyncMock(return_value=sent),
                         send_audio=AsyncMock(return_value=sent),
                         send_video=AsyncMock(return_value=sent))
                with patch.object(dl, "_extract_info_async", side_effect=extract), \
                        patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None, url=None: dict(extra or {})), \
                        patch.object(dl, "has_ffmpeg", return_value=False), \
                        patch.object(dl, "has_aria2c", return_value=False), \
                        patch.object(dl, "pode_usar_cookies", return_value=False), \
                        patch.object(dl, "wait_for_send_slot", AsyncMock()):
                    await dl._process_download(NS(effective_chat=NS(id=1)), NS(bot=bot),
                                               "https://example.com/media", NS(delete=AsyncMock()),
                                               mode, "720", "sample", Mock())
                bot.send_document.assert_awaited_once()
                self.assertTrue(bot.send_document.call_args.kwargs["document"].filename.endswith("." + ext))
                bot.send_audio.assert_not_awaited()
                bot.send_video.assert_not_awaited()



class DownloaderFixesTests(unittest.IsolatedAsyncioTestCase):
    def test_error_messages_avoid_age_private_substring_false_positives(self):
        url = "https://www.youtube.com/watch?v=abcdefghijk"
        self.assertIsNone(dl._download_error_message(
            url, "The message could not be delivered; storage unavailable"))
        self.assertIsNone(dl._download_error_message(
            url, "privately hosted page failed to load"))
        self.assertIn("restrição de idade", dl._download_error_message(
            url, "Sign in to confirm your age"))
        self.assertIn("privado", dl._download_error_message(
            url, "This is a private video"))
        msg = dl._download_error_message(
            "https://instagram.com/p/ABC",
            "This private content is only available for registered users "
            "who follow this account; login required")
        self.assertIn("seguidores", msg)

    async def test_cookies_handler_owner_id_invalid_does_not_mask_admin(self):
        doc = NS(file_name="cookies.txt", file_size=3 * 1024 * 1024, file_id="x")
        msg = NS(document=doc, reply_text=AsyncMock(return_value=NS()))
        with patch.dict(os.environ, {"OWNER_ID": "abc", "ADMIN_ID": "42"}):
            await dl.cookies_doc_handler(
                NS(message=msg, effective_user=NS(id=7)), NS())
            msg.reply_text.assert_not_awaited()
            await dl.cookies_doc_handler(
                NS(message=msg, effective_user=NS(id=42)), NS())
            msg.reply_text.assert_awaited_once()

    async def test_flood_wait_does_not_consume_send_retry_budget(self):
        send = AsyncMock(side_effect=[RetryAfter(1), NetworkError("reset"),
                                      "sent"])
        with patch.object(dl, "wait_for_send_slot", AsyncMock()), \
                patch.object(dl, "handle_flood_wait", Mock()), \
                patch.object(dl.asyncio, "sleep", AsyncMock()):
            self.assertEqual(await dl.send_with_retry(send, 1, retries=1),
                             "sent")
        self.assertEqual(send.await_count, 3)

    def test_source_guard_aggregates_merge_streams(self):
        shared = {}
        guard = dl._source_size_guard(100, shared)
        guard({"filename": "media.f1.mp4", "downloaded_bytes": 60})
        with self.assertRaises(Exception):
            guard({"filename": "media.f2.m4a", "downloaded_bytes": 50})
        guard.reset()
        guard({"filename": "media.f1.mp4", "downloaded_bytes": 60})

    def test_pick_format_respects_budget_and_validates_types(self):
        mb = 1024 * 1024
        info = {"formats": [
            None, "lixo",
            {**fmt("big", 1080), "filesize": 200 * mb, "tbr": "9000"},
            {**fmt("fits", 720), "filesize": 10 * mb, "tbr": "x"},
            {**fmt("zero", 0), "filesize": mb},
        ]}
        with patch.object(dl, "MAX_UPLOAD_MB", 48):
            spec, _, est = dl._pick_format(info, 1080, True)
        self.assertEqual(spec, "fits")
        self.assertLessEqual(est, 48)

    def test_metadata_post_media_robust_and_drops_empty_urls(self):
        ig = "https://scontent.cdninstagram.com/"
        entries = (e for e in [
            None, {"ext": "jpg", "url": ig + "1.jpg"},
            {"formats": None},
            {"formats": [None, {"ext": "mp4", "url": ig + "v.mp4",
                                "vcodec": "h264", "acodec": "aac",
                                "height": "720", "tbr": "x"}]},
        ])
        items = dl._metadata_post_media(
            {"entries": entries}, "https://instagram.com/p/ABC")
        self.assertEqual([(i.kind, i.url) for i in items],
                         [("photo", ig + "1.jpg"), ("video", ig + "v.mp4")])

    def test_cookies_count_and_expiry_domains_and_duplicates(self):
        agora = 1_700_000_000
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td, "cookies.txt"))
            Path(path).write_text(
                "# Netscape HTTP Cookie File\n"
                f".youtube.evil.com\tTRUE\t/\tTRUE\t{agora + 86400}\tSID\tx\n"
                f".youtube.com\tTRUE\t/\tTRUE\t{agora + 86400}\tSID\tvelho\n"
                f".youtube.com\tTRUE\t/\tTRUE\t{agora + 30 * 86400}\tSID\tnovo\n"
                f".google.com\tTRUE\t/\tTRUE\t{agora + 10 * 86400}\tSAPISID\tx\n"
                f".instagram.com\tTRUE\t/\tTRUE\t{agora + 86400}\tsessionid\tx\n")
            self.assertEqual(dl._count_cookies(path), (4, 2, 1))
            self.assertAlmostEqual(
                dl.cookies_dias_restantes(path, now=agora), 10.0)

    def test_resize_thumb_ladder_and_caption_helpers(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td, "cover.jpg"))
            noise = Image.frombytes(
                "RGB", (320, 320), os.urandom(320 * 320 * 3))
            noise.save(path, "JPEG", quality=100)
            self.assertEqual(dl.resize_thumb_file(path), path)
            self.assertLessEqual(os.path.getsize(path), 190 * 1024)
            Path(path).write_bytes(b"not an image")
            self.assertIsNone(dl.resize_thumb_file(path))
            self.assertEqual(Path(path).read_bytes(), b"not an image")
        cut = dl.truncate_caption("a" * 20 + "&amp; resto", limit=24)
        self.assertNotIn("&am...", cut)
        self.assertEqual(dl.md_esc("a]b)c"), "a\\]b\\)c")
        self.assertTrue(dl._id_youtube_ok(
            "https://music.youtube.com/watch?v=abcdefghijk"))
        self.assertTrue(dl._id_youtube_ok(
            "https://www.youtube.com/live/abcdefghijk"))
        self.assertFalse(dl._id_youtube_ok(
            "https://www.youtube.com/live/curto"))

    def test_public_https_url_rejects_private_hosts(self):
        self.assertTrue(dl._public_https_url("https://i.ytimg.com/x.jpg"))
        for url in ("http://i.ytimg.com/x.jpg", "https://127.0.0.1/x.jpg",
                    "https://192.168.0.1/x.jpg", "https://localhost/x.jpg",
                    "https://[::1]/x.jpg", "https://user@8.8.8.8/x.jpg"):
            self.assertFalse(dl._public_https_url(url), url)

    def test_progress_bar_clamps_at_100(self):
        captured = []
        bar = dl.DownloadProgressBar(None, NS())
        bar._schedule_edit = captured.append
        bar({"status": "downloading", "downloaded_bytes": 200,
             "total_bytes": 100})
        self.assertIn("100.0%", captured[0])
        self.assertIn("█" * 10, captured[0])

    async def test_worker_survives_malformed_job(self):
        queue = asyncio.Queue()
        queue.put_nowait("lixo")
        queue.put_nowait((NS(), NS(), "url", NS(), "video", "720", "T"))
        with patch.object(dl, "download_queue", queue), \
                patch.object(dl, "process_download", AsyncMock()) as process:
            worker = asyncio.create_task(dl.download_worker())
            try:
                await asyncio.wait_for(queue.join(), 10)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        process.assert_awaited_once()

    async def test_extract_empty_info_reports_cause(self):
        with patch.object(dl, "base_ydl_opts",
                          side_effect=lambda extra=None, url=None: dict(extra or {})), \
                patch.object(dl, "_extract_info_async",
                             AsyncMock(return_value=None)), \
                patch.object(dl.asyncio, "sleep", AsyncMock()):
            info, _, err = await dl._extract_with_retries(
                "https://example.com/v", False)
        self.assertIsNone(info)
        self.assertIn("vazia", err)

    async def test_extract_cookies_first_bot_check_tries_anonymous_next(self):
        calls = []

        async def extract(url, opts, download, **kwargs):
            calls.append("cookiefile" in opts)
            if len(calls) == 1:
                raise RuntimeError("Sign in to confirm you're not a bot")
            return {"title": "ok"}

        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None, url=None: {
                "cookiefile": "/fake/cookies.txt", **(extra or {})}), \
                patch.object(dl, "_extract_info_async", side_effect=extract), \
                patch.object(dl, "_anon_bloqueado_ate", time.time() + 600):
            info, usar_cookies, _ = await dl._extract_with_retries(
                "https://youtube.com/watch?v=abcdefghijk", True)
        self.assertEqual(calls, [True, False])
        self.assertTrue(info)
        self.assertFalse(usar_cookies)

    async def test_extract_impersonate_retries_same_cookie_mode(self):
        calls = []

        async def extract(url, opts, download, **kwargs):
            calls.append("cookiefile" in opts)
            if len(calls) == 1:
                raise RuntimeError("impersonate target unavailable")
            return {"title": "ok"}

        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None, url=None: {
                "cookiefile": "/fake/cookies.txt", **(extra or {})}), \
                patch.object(dl, "_extract_info_async", side_effect=extract), \
                patch.object(dl, "disable_impersonate", Mock()), \
                patch.object(dl, "_anon_bloqueado_ate", 0.0):
            info, usar_cookies, _ = await dl._extract_with_retries(
                "https://youtube.com/watch?v=abcdefghijk", True)
        self.assertTrue(info)
        self.assertEqual(calls, [False, False])
        self.assertFalse(usar_cookies)

    async def test_download_retry_cleans_partial_media(self):
        with tempfile.TemporaryDirectory() as td:
            calls = []

            async def extract(url, opts, download, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    Path(td, "media.mp4").write_bytes(b"velho")
                    raise RuntimeError("network reset")
                self.assertFalse(Path(td, "media.mp4").exists())
                Path(td, "media.mp4").write_bytes(b"novo")
                return {"ext": "mp4"}

            with patch.object(dl, "_extract_info_async", side_effect=extract):
                downloaded, _, _ = await dl._download_with_retries(
                    "https://example.com/v", {}, td, "video", 720, True,
                    False, "/fake/cookies.txt")
            self.assertTrue(downloaded)
            self.assertEqual(Path(td, "media.mp4").read_bytes(), b"novo")

    async def test_extract_deadline_is_absolute(self):
        with patch.object(dl.yt_dlp, "YoutubeDL") as ydl:
            with self.assertRaisesRegex(Exception, "download-timeout"):
                await dl._extract_info_async(
                    "https://example.com/v", {}, download=True,
                    deadline=time.monotonic() - 1)
        ydl.assert_not_called()

    async def test_external_downloader_size_is_monitored(self):
        class SlowYdl:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                Path(self.outtmpl.replace("%(ext)s", "mp4.part")).write_bytes(
                    b"x" * 200)
                time.sleep(1)
                return {"ext": "mp4"}

        with tempfile.TemporaryDirectory() as td:
            ydl = SlowYdl()
            ydl.outtmpl = str(Path(td, "media.%(ext)s"))
            opts = {"external_downloader": "aria2c", "outtmpl": ydl.outtmpl,
                    "progress_hooks": [dl._source_size_guard(100)]}
            with patch.object(dl.yt_dlp, "YoutubeDL", return_value=ydl):
                with self.assertRaisesRegex(Exception, "source-limit"):
                    await dl._extract_info_async(
                        "https://example.com/v", opts, download=True)

    async def test_prepare_mp3_accepts_none_title(self):
        async def encode(cmd, timeout):
            self.assertIn("title=audio", cmd)
            Path(cmd[-1]).write_bytes(b"mp3")

        with tempfile.TemporaryDirectory() as td, \
                patch.object(dl, "has_ffmpeg", return_value=True), \
                patch.object(dl, "_run_ffmpeg", side_effect=encode):
            output = await dl._prepare_mp3(
                str(Path(td, "in.m4a")), td, None, None)
        self.assertTrue(output.endswith("audio.mp3"))

    async def test_comprimir_maps_streams_and_cleans_partial(self):
        cmds = []

        async def encode(cmd, timeout):
            cmds.append(cmd)
            if len(cmds) == 2:
                self.assertFalse(Path(cmd[-1]).exists())
            Path(cmd[-1]).write_bytes(b"parcial")
            if len(cmds) == 1:
                raise RuntimeError("nvenc falhou")

        with tempfile.TemporaryDirectory() as td, \
                patch.object(dl, "USE_LOCAL_API", False), \
                patch.object(dl, "_tem_encoder", return_value=True), \
                patch.object(dl, "_run_ffmpeg", side_effect=encode):
            output = await dl._comprimir(str(Path(td, "in.mp4")), td, 60)
        self.assertIsNotNone(output)
        self.assertEqual(len(cmds), 2)
        for cmd in cmds:
            self.assertIn("-nostdin", cmd)
            self.assertIn("0:v:0", cmd)
            self.assertIn("0:a:0?", cmd)

    async def test_run_ffmpeg_keeps_only_stderr_tail(self):
        import subprocess as sp
        cmd = ["/bin/sh", "-c",
               "head -c 200000 /dev/zero | tr '\\0' x >&2; "
               "echo FIM >&2; exit 1"]
        with self.assertRaises(sp.CalledProcessError) as ctx:
            await dl._run_ffmpeg(cmd, timeout=15)
        self.assertLessEqual(len(ctx.exception.stderr), 65536)
        self.assertIn(b"FIM", ctx.exception.stderr)

    async def test_album_send_count_mismatch_does_not_explode(self):
        async def fetch(client, item, url, path):
            Path(path).write_bytes(b"x")

        message = NS(photo=[NS(file_id="f")], video=None, caption="",
                     caption_entities=[], edit_caption=AsyncMock())
        bot = NS(send_media_group=AsyncMock(return_value=[message]),
                 send_photo=AsyncMock(), send_video=AsyncMock(),
                 local_mode=False)
        items = [social.PostMedia("photo", f"https://scontent.cdninstagram.com/{i}.jpg")
                 for i in range(2)]
        with patch.object(dl, "_download_post_item", side_effect=fetch), \
                patch.object(dl, "wait_for_send_slot", AsyncMock()):
            ok = await dl._send_post_media(
                NS(bot=bot), 1, NS(delete=AsyncMock()), "Post",
                "https://instagram.com/p/ABC", items, Mock())
        self.assertTrue(ok)

    def test_base_opts_cookiefile_only_for_youtube_url(self):
        with tempfile.TemporaryDirectory() as td:
            cookiefile = str(Path(td, "cookies.txt"))
            Path(cookiefile).write_text("# Netscape HTTP Cookie File\n")
            with patch.object(dl, "find_cookies", return_value=cookiefile):
                self.assertNotIn("cookiefile", dl.base_ydl_opts(
                    url="https://instagram.com/p/ABC"))
                self.assertIn("cookiefile", dl.base_ydl_opts(
                    url="https://youtube.com/watch?v=abcdefghijk"))

    def test_has_cmd_revalidates_after_ttl(self):
        with patch.object(dl, "_has_cmd_cache", {}), \
                patch.object(dl.shutil, "which",
                             side_effect=[None, "/usr/bin/ffmpeg"]) as which, \
                patch.object(dl, "_HAS_CMD_TTL", 0.0):
            self.assertFalse(dl.has_ffmpeg())
            self.assertTrue(dl.has_ffmpeg())
        self.assertEqual(which.call_count, 2)

    def test_login_retry_criterion_excludes_age_private_members(self):
        for erro in ("sign in to confirm your age",
                     "private video, sign in if you have access",
                     "members-only content, sign in to continue",
                     "join this channel to get access"):
            self.assertFalse(dl._is_login_error(erro), erro)
        for erro in ("sign in to confirm you're not a bot",
                     "login_required", "authentication required",
                     "cookies are no longer valid"):
            self.assertTrue(dl._is_login_error(erro), erro)

    def test_truncate_caption_ignores_escaped_asterisks(self):
        cut = dl.truncate_caption("**Titulo** \\*\\* " + "x" * 60, limit=30)
        self.assertTrue(cut.startswith("**Titulo**"))
        self.assertIn("\\*\\*", cut)
        self.assertTrue(cut.endswith("..."))

    async def test_run_ffmpeg_times_out_waiting_process_exit(self):
        import sys
        cmd = [sys.executable, "-c",
               "import os, time; os.close(1); os.close(2); time.sleep(3)"]
        started = time.monotonic()
        with self.assertRaises(asyncio.TimeoutError):
            await dl._run_ffmpeg(cmd, timeout=0.3)
        self.assertLess(time.monotonic() - started, 2)

    async def test_progress_bar_final_edit_is_not_dropped(self):
        started, release = asyncio.Event(), asyncio.Event()
        texts = []

        async def edit(text, **kwargs):
            texts.append(text)
            started.set()
            await release.wait()

        message = NS(caption="x", edit_caption=AsyncMock(side_effect=edit),
                     edit_text=AsyncMock())
        bar = dl.DownloadProgressBar(asyncio.get_running_loop(), message)
        bar({"status": "downloading", "downloaded_bytes": 1,
             "total_bytes": 10})
        await asyncio.wait_for(started.wait(), 10)
        bar({"status": "finished"})
        release.set()
        await _aguardar(lambda: len(texts) == 2)
        self.assertEqual(len(texts), 2)
        self.assertIn("Finalizando", texts[-1])

    async def test_worker_keeps_active_until_identical_sibling_finishes(self):
        queue = asyncio.Queue()
        chave = ("https://example.com/v", "video")
        active = {chave}
        release = asyncio.Event()
        segundo = asyncio.Event()
        calls = []

        async def process(*args):
            calls.append(1)
            if len(calls) == 2:
                segundo.set()
                await release.wait()

        job = (NS(), NS(), chave[0], NS(), "video", "720", "T", None)
        queue.put_nowait(job)
        queue.put_nowait(job)
        with patch.object(dl, "download_queue", queue), \
                patch.object(dl, "active_downloads", active), \
                patch.object(dl, "process_download", side_effect=process):
            worker1 = asyncio.create_task(dl.download_worker())
            worker2 = asyncio.create_task(dl.download_worker())
            try:
                await asyncio.wait_for(segundo.wait(), 10)
                self.assertEqual(len(calls), 2)
                self.assertIn(chave, active)
                release.set()
                await asyncio.wait_for(queue.join(), 10)
                self.assertNotIn(chave, active)
            finally:
                release.set()
                worker1.cancel()
                worker2.cancel()
                await asyncio.gather(worker1, worker2,
                                     return_exceptions=True)

    def test_source_guard_checks_directory_size(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "media.f1.mp4.part").write_bytes(b"x" * 200)
            guard = dl._source_size_guard(100, {}, td)
            with self.assertRaises(Exception):
                guard({"filename": "media.f1.mp4.part",
                       "downloaded_bytes": 1})

    async def test_send_retry_flood_wait_total_is_capped(self):
        send = AsyncMock(side_effect=[RetryAfter(200), RetryAfter(200),
                                      "sent"])
        with patch.object(dl, "wait_for_send_slot", AsyncMock()), \
                patch.object(dl, "handle_flood_wait", Mock()):
            with self.assertRaises(RetryAfter):
                await dl.send_with_retry(send, 1, retries=3)
        self.assertEqual(send.await_count, 2)

    async def test_conversion_semaphore_queue_respects_deadline(self):
        sem = dl._conversao_sem()
        for _ in range(4):
            await sem.acquire()
        try:
            with self.assertRaisesRegex(RuntimeError, "download-timeout"):
                await dl._prepare_mp3(
                    "in.m4a", "/tmp", "T", {},
                    deadline=time.monotonic() + 0.05)
        finally:
            for _ in range(4):
                sem.release()

    async def test_kill_external_downloaders_escalates_to_sigkill(self):
        import signal
        with patch.object(dl, "_external_downloader_pids",
                          side_effect=[[123], [123]]), \
                patch.object(dl.os, "kill") as kill:
            dl._kill_external_downloaders("/tmp/x", grace=0.01)
            await _aguardar(lambda: len(kill.call_args_list) == 2)
        self.assertEqual([c.args for c in kill.call_args_list],
                         [(123, signal.SIGTERM), (123, signal.SIGKILL)])

    async def test_carousel_downloads_and_sends_in_batches_of_ten(self):
        events = []

        async def fetch(client, item, url, path):
            events.append(("fetch", item.url))
            Path(path).write_bytes(b"x")

        def message():
            return NS(photo=[NS(file_id="f")], video=None, caption="",
                      caption_entities=[], edit_caption=AsyncMock())

        async def send_group(chat_id, media):
            events.append(("send", len(media)))
            return [message() for _ in media]

        async def send_photo(**kwargs):
            events.append(("send", 1))
            return message()

        bot = NS(send_media_group=AsyncMock(side_effect=send_group),
                 send_photo=AsyncMock(side_effect=send_photo),
                 send_video=AsyncMock(), local_mode=False)
        items = [social.PostMedia(
            "photo", f"https://scontent.cdninstagram.com/{i}.jpg")
            for i in range(11)]
        with patch.object(dl, "_download_post_item", side_effect=fetch), \
                patch.object(dl, "wait_for_send_slot", AsyncMock()), \
                patch.object(fastpath, "set_cached", Mock()):
            ok = await dl._send_post_media(
                NS(bot=bot), 1, NS(delete=AsyncMock()), "Post",
                "https://instagram.com/p/ABC", items, Mock())
        self.assertTrue(ok)
        self.assertEqual(events[10], ("send", 10))
        self.assertEqual(events[11][0], "fetch")
        self.assertEqual(events[12], ("send", 1))

    async def test_post_media_deadline_stops_before_fetch(self):
        fetch = AsyncMock()
        stop = Mock()
        with patch.object(dl, "_download_post_item", fetch), \
                patch.object(dl, "edit_status", AsyncMock()) as edit:
            ok = await dl._send_post_media(
                NS(bot=NS()), 1, NS(delete=AsyncMock()), "Post",
                "https://instagram.com/p/ABC",
                [social.PostMedia(
                    "photo", "https://scontent.cdninstagram.com/1.jpg")],
                stop, deadline=time.monotonic() - 1)
        self.assertTrue(ok)
        fetch.assert_not_awaited()
        self.assertIn("demorou demais", edit.call_args.args[1])
        stop.assert_called_once()



if __name__ == "__main__":
    unittest.main()
