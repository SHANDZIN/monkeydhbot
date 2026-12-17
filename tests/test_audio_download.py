"""Downloads de áudio simulados e integração yt-dlp apenas com HTTP local."""
import asyncio
import copy
import functools
import re
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import yt_dlp
from media import downloader as dl

MB = 1024 * 1024


class DownloadErrorMessageTests(unittest.TestCase):
    def test_youtube_format_not_available_points_to_cookies(self):
        msg = dl._download_error_message(
            "https://www.youtube.com/watch?v=abc",
            "ERROR: [youtube] abc: Requested format is not available. Use --list-formats for a list of available formats")
        self.assertIsNotNone(msg)
        self.assertIn("cookies", msg)

    def test_youtube_sign_in_still_points_to_cookies(self):
        msg = dl._download_error_message(
            "https://www.youtube.com/watch?v=abc",
            "ERROR: [youtube] abc: Sign in to confirm you’re not a bot")
        self.assertIsNotNone(msg)
        self.assertIn("cookies", msg)

    def test_youtube_members_only_has_specific_message(self):
        msg = dl._download_error_message(
            "https://www.youtube.com/watch?v=SWJ_kwoKXao",
            "ERROR: [youtube] SWJ_kwoKXao: Join this channel to get access to members-only content like this video, and other exclusive perks.")
        self.assertIsNotNone(msg)
        self.assertIn("membros", msg)

    def test_instagram_follow_only_has_specific_message(self):
        msg = dl._download_error_message(
            "https://www.instagram.com/p/Df69_WwMPqnAs_YWb78o2xWDk5EqJl_6Fxo3GI0/",
            "ERROR: [Instagram] Df69_WwMPqnAs_YWb78o2xWDk5EqJl_6Fxo3GI0: This content is only available for registered users who follow this account. Use --cookies-from-browser or --cookies for the authentication.")
        self.assertIsNotNone(msg)
        self.assertIn("seguidores", msg)

    def test_other_site_format_error_stays_generic(self):
        msg = dl._download_error_message(
            "https://example.com/x", "Requested format is not available")
        self.assertIn("A plataforma não liberou", msg)
        self.assertNotIn("cookies", msg)

    def test_ytdlp_internal_crash_has_specific_message(self):
        msg = dl._download_error_message(
            "https://www.youtube.com/watch?v=TTB6eEHCAko",
            "cannot access local variable 'new_player_ytcfg' where it is not associated with a value")
        self.assertIsNotNone(msg)
        self.assertIn("bug interno do yt-dlp", msg)

    def test_tweet_without_video_has_specific_message(self):
        msg = dl._download_error_message(
            "https://x.com/user/status/2131981008975327581",
            "ERROR: [twitter] 2131981008975327581: No video could be found in this tweet")
        self.assertIsNotNone(msg)
        self.assertIn("não tem vídeo", msg)

    def test_tiktok_photo_unsupported_has_specific_message(self):
        msg = dl._download_error_message(
            "https://www.tiktok.com/@anonymoids/photo/7718248859444546834",
            "ERROR: Unsupported URL: https://www.tiktok.com/@anonymoids/photo/7718248859444546834")
        self.assertIsNotNone(msg)
        self.assertIn("TikTok", msg)


class YoutubeClientConfigTests(unittest.TestCase):
    def test_cookies_use_web_and_android_clients(self):
        opts = dl._configure_youtube_client({"cookiefile": "/fake/cookies.txt"}, "https://www.youtube.com/watch?v=abc")
        self.assertEqual(opts["extractor_args"]["youtube"]["player_client"], ["web_embedded", "tv_samsung", "visionos", "android", "web"])

    def test_no_cookies_removes_youtube_client_config(self):
        opts = dl._configure_youtube_client({"extractor_args": {"youtube": {"player_client": ["web_embedded", "tv_samsung", "visionos", "android", "web"]}}}, "https://www.youtube.com/watch?v=abc")
        self.assertNotIn("extractor_args", opts)

    def test_non_youtube_url_is_untouched(self):
        opts = {"cookiefile": "/fake/cookies.txt"}
        self.assertIs(dl._configure_youtube_client(opts, "https://example.com/x"), opts)
        self.assertNotIn("extractor_args", opts)


class AudioDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def run_download(self, extract, ffmpeg=False, encode=None, cookies=False):
        sent = NS(caption="ok", caption_entities=[], edit_caption=AsyncMock())
        bot = NS(send_audio=AsyncMock(return_value=sent), send_document=AsyncMock(return_value=sent),
                 send_video=AsyncMock(return_value=sent))
        stop = Mock()
        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None, url=None: dict(extra or {})), \
                patch.object(dl, "_extract_info_async", side_effect=extract) as extraction, \
                patch.object(dl, "has_ffmpeg", return_value=ffmpeg), \
                patch.object(dl, "has_aria2c", return_value=False), \
                patch.object(dl, "find_cookies", return_value="/fake/cookies.txt"), \
                patch.object(dl, "pode_usar_cookies", return_value=cookies), \
                patch.object(dl, "_tem_encoder", return_value=False), \
                patch.object(dl, "_run_ffmpeg", AsyncMock(side_effect=encode)) as conversion, \
                patch.object(dl, "wait_for_send_slot", AsyncMock()), \
                patch.object(dl.asyncio, "sleep", AsyncMock()), \
                patch.object(dl, "edit_status", AsyncMock()) as status:
            await dl._process_download(NS(effective_chat=NS(id=1)), NS(bot=bot),
                                       "https://www.youtube.com/watch?v=n_-wxIEAQ70", NS(delete=AsyncMock()),
                                       "audio", None, "sample", stop)
        return NS(bot=bot, status=status, stop=stop, extraction=extraction, conversion=conversion)

    async def test_source_over_43mb_can_finish_then_be_converted_and_sent(self):
        async def extract(_url, opts, download, **_kwargs):
            self.assertTrue(download)
            self.assertGreater(opts["max_filesize"], 50 * MB)
            with Path(opts["outtmpl"].replace("%(ext)s", "m4a")).open("wb") as source:
                source.truncate(50 * MB)
            return {"title": "sample", "duration": 3600, "ext": "m4a"}
        def encode(cmd, timeout):
            self.assertEqual(cmd[cmd.index('-q:a') + 1], '0')
            self.assertNotIn('-b:a', cmd)
            self.assertIn('libmp3lame', cmd)
            Path(cmd[-1]).write_bytes(b"finished mp3")
        result = await self.run_download(extract, ffmpeg=True, encode=encode)
        result.bot.send_audio.assert_awaited_once()
        self.assertTrue(result.bot.send_audio.call_args.kwargs["audio"].filename.endswith(".mp3"))
        result.extraction.assert_awaited_once()

    async def test_youtube_audio_starts_with_cookies_and_falls_back_anonymous(self):
        seen = []
        async def extract(_url, opts, download, **_kwargs):
            seen.append(copy.deepcopy(opts))
            if len(seen) == 1:
                raise yt_dlp.utils.DownloadError("Sign in to confirm you’re not a bot")
            Path(opts["outtmpl"].replace("%(ext)s", "mp3")).write_bytes(b"audio")
            return {"title": "sample", "ext": "mp3", "duration": 30}
        result = await self.run_download(extract, cookies=True)
        self.assertEqual(len(seen), 2)
        self.assertIn("cookiefile", seen[0])
        self.assertNotIn("cookiefile", seen[1])
        self.assertEqual(seen[0]["extractor_args"]["youtube"]["player_client"], ["web_embedded", "tv_samsung", "visionos", "android", "web"])
        result.bot.send_audio.assert_awaited_once()

    async def test_audio_download_has_no_progress_bar_hook(self):
        async def extract(_url, opts, download, **_kwargs):
            self.assertFalse(any(isinstance(h, dl.DownloadProgressBar) for h in opts.get("progress_hooks", [])))
            Path(opts["outtmpl"].replace("%(ext)s", "mp3")).write_bytes(b"audio")
            return {"title": "sample", "ext": "mp3", "duration": 60}
        result = await self.run_download(extract)
        result.bot.send_audio.assert_awaited_once()

    async def test_partial_truthy_result_is_retried_and_never_sent(self):
        calls = []
        async def extract(_url, opts, download, **_kwargs):
            calls.append(dict(opts))
            Path(opts["outtmpl"].replace("%(ext)s", "m4a.part")).write_bytes(b"partial")
            return {"title": "sample", "ext": "m4a"}
        result = await self.run_download(extract, cookies=True)
        self.assertEqual(len(calls), 2)
        self.assertIn("cookiefile", calls[0])
        self.assertIn("cookiefile", calls[1])
        result.bot.send_audio.assert_not_awaited()
        result.bot.send_document.assert_not_awaited()
        self.assertIn("interrompido", result.status.call_args.args[1])
        self.assertNotIn("vazio", result.status.call_args.args[1])

    async def test_partial_first_attempt_can_resume_to_a_complete_file(self):
        calls = [0]
        async def extract(_url, opts, download, **_kwargs):
            calls[0] += 1
            ext = "mp3.part" if calls[0] == 1 else "mp3"
            Path(opts["outtmpl"].replace("%(ext)s", ext)).write_bytes(b"audio")
            return {"title": "sample", "ext": "mp3", "duration": 60}
        result = await self.run_download(extract)
        self.assertEqual(calls[0], 2)
        result.bot.send_audio.assert_awaited_once()
        self.assertTrue(result.bot.send_audio.call_args.kwargs["audio"].filename.endswith(".mp3"))

    async def test_size_abort_is_not_retried_as_authentication_failure(self):
        async def extract(*_args, **_kwargs):
            raise yt_dlp.utils.DownloadError("File is larger than max-filesize (123 > 100). Aborting.")
        result = await self.run_download(extract, cookies=True)
        result.extraction.assert_awaited_once()
        result.bot.send_audio.assert_not_awaited()
        self.assertIn("original", result.status.call_args.args[1])
        self.assertNotIn("cookies", result.status.call_args.args[1])

    async def test_unknown_size_download_is_bounded_by_actual_bytes(self):
        async def extract(_url, opts, download, **_kwargs):
            opts["progress_hooks"][0]({"status": "downloading", "downloaded_bytes": opts["max_filesize"] + 1})
        result = await self.run_download(extract)
        result.extraction.assert_awaited_once()
        result.bot.send_audio.assert_not_awaited()
        self.assertIn("original", result.status.call_args.args[1])

    async def test_existing_mp3_is_sent_without_lossy_conversion(self):
        async def extract(_url, opts, download, **_kwargs):
            Path(opts["outtmpl"].replace("%(ext)s", "mp3")).write_bytes(b"original")
            return {"title": "sample", "ext": "mp3", "duration": 60}
        result = await self.run_download(extract, ffmpeg=True)
        result.conversion.assert_not_awaited()
        result.bot.send_audio.assert_awaited_once()
        self.assertTrue(result.bot.send_audio.call_args.kwargs["audio"].filename.endswith(".mp3"))

    async def test_local_api_retains_large_audio_upload_budget(self):
        async def extract(_url, opts, download, **_kwargs):
            with Path(opts["outtmpl"].replace("%(ext)s", "mp3")).open("wb") as source:
                source.truncate(50 * MB)
            return {"title": "sample", "ext": "mp3", "duration": 7200}
        with patch.object(dl, "MAX_UPLOAD_MB", 1900), patch.object(dl, "USE_LOCAL_API", True):
            self.assertGreaterEqual(dl._audio_source_limit(), 1900 * MB)
            result = await self.run_download(extract, ffmpeg=True)
        result.conversion.assert_not_awaited()
        result.bot.send_audio.assert_awaited_once()

    async def test_oversized_audio_is_rejected_without_lowering_bitrate(self):
        async def extract(_url, opts, download, **_kwargs):
            with Path(opts["outtmpl"].replace("%(ext)s", "m4a")).open("wb") as source:
                source.truncate(60 * MB)
            return {"title": "sample", "ext": "m4a", "duration": 7200}
        def encode(cmd, timeout):
            self.assertNotIn('-b:a', cmd)
            self.assertEqual(cmd[cmd.index('-q:a') + 1], '0')
            with Path(cmd[-1]).open("wb") as output:
                output.truncate(49 * MB)
        result = await self.run_download(extract, ffmpeg=True, encode=encode)
        result.conversion.assert_awaited_once()
        result.bot.send_audio.assert_not_awaited()
        result.bot.send_document.assert_not_awaited()
        self.assertIn("Arquivo muito grande", result.status.call_args.args[1])

    async def test_empty_result_also_reports_interrupted_download(self):
        result = await self.run_download(AsyncMock(return_value=None))
        self.assertEqual(result.extraction.await_count, 2)
        self.assertIn("interrompido", result.status.call_args.args[1])
        result.bot.send_audio.assert_not_awaited()

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg indisponível")
    async def test_real_audio_conversion_produces_a_completed_mp3(self):
        real_ffmpeg = dl._run_ffmpeg
        with tempfile.TemporaryDirectory() as td:
            source = Path(td, "source.wav")
            await real_ffmpeg(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                               "-i", "sine=frequency=440:duration=1", str(source)], timeout=15)
            async def extract(_url, opts, download, **_kwargs):
                shutil.copyfile(source, opts["outtmpl"].replace("%(ext)s", "wav"))
                return {"title": "synthetic audio", "ext": "wav", "duration": 1}
            result = await self.run_download(extract, ffmpeg=True, encode=real_ffmpeg)
        result.conversion.assert_awaited_once()
        self.assertEqual(result.conversion.call_args.args[0][result.conversion.call_args.args[0].index('-q:a') + 1], '0')
        result.bot.send_audio.assert_awaited_once()
        self.assertTrue(result.bot.send_audio.call_args.kwargs["audio"].filename.endswith(".mp3"))

    async def test_m4a_always_becomes_mp3_even_when_original_fits(self):
        async def extract(_url, opts, download, **_kwargs):
            Path(opts['outtmpl'].replace('%(ext)s', 'm4a')).write_bytes(b'original')
            return {'title': 'sample', 'ext': 'm4a', 'duration': 60}
        def encode(cmd, timeout):
            Path(cmd[-1]).write_bytes(b'converted mp3')
        with patch.object(dl, 'USE_LOCAL_API', True):
            result = await self.run_download(extract, ffmpeg=True, encode=encode)
        result.conversion.assert_awaited_once()
        self.assertTrue(result.bot.send_audio.call_args.kwargs['audio'].filename.endswith('.mp3'))

    async def test_failed_or_missing_encoder_never_sends_other_format(self):
        async def extract(_url, opts, download, **_kwargs):
            Path(opts['outtmpl'].replace('%(ext)s', 'm4a')).write_bytes(b'original')
            return {'title': 'sample', 'ext': 'm4a'}
        for available, encode in ((False, None), (True, RuntimeError('encoder failed')), (True, None)):
            with self.subTest(available=available, encode=encode):
                result = await self.run_download(extract, ffmpeg=available, encode=encode)
                result.bot.send_audio.assert_not_awaited()
                result.bot.send_document.assert_not_awaited()
                self.assertIn('MP3', result.status.call_args.args[1])


class RangeHandler(BaseHTTPRequestHandler):
    body = b"test audio" * 20000

    def do_GET(self):
        match = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        start = int(match[1]) if match else 0
        end = min(int(match[2]) if match and match[2] else len(self.body) - 1, len(self.body) - 1)
        self.send_response(206 if match else 200)
        self.send_header("Content-Type", "audio/mp4")
        self.send_header("Content-Length", str(end - start + 1))
        if match:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.body)}")
        self.end_headers()
        try:
            self.wfile.write(self.body[start:end + 1])
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_args):
        pass


class YtDlpSizeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """Usa o downloader HTTP real, sem acessar sites nem o Telegram."""
    async def test_real_chunked_size_abort_raises_instead_of_returning_truthy_metadata(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
        thread = threading.Thread(target=functools.partial(server.serve_forever, poll_interval=0.01), daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                url = f"http://127.0.0.1:{server.server_port}/audio.m4a"
                def extract(ydl, _url, download):
                    return ydl.process_ie_result({"id": "test", "title": "test", "url": url,
                                                  "ext": "m4a", "vcodec": "none", "acodec": "aac"}, download=download)
                with patch.object(yt_dlp.YoutubeDL, "extract_info", extract):
                    opts = {
                        "quiet": True, "no_warnings": True, "fixup": "never",
                        "outtmpl": str(Path(td, "media.%(ext)s")),
                        "max_filesize": 96 * 1024, "http_chunk_size": 64 * 1024,
                    }
                    with self.assertRaisesRegex(yt_dlp.utils.DownloadError, "larger than max-filesize"):
                        await dl._extract_info_async(url, opts, download=True)
                    self.assertIsNone(dl._downloaded_file(td, {"ext": "m4a"}))
                    self.assertTrue(Path(td, "media.m4a.part").is_file())
                    opts["max_filesize"] = dl._audio_source_limit()
                    info = await dl._extract_info_async(url, opts, download=True)
                completed = dl._downloaded_file(td, info)
                self.assertIsNotNone(completed)
                self.assertEqual(Path(completed).read_bytes(), RangeHandler.body)
                self.assertFalse(Path(td, "media.m4a.part").exists())
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            thread.join(timeout=1)
