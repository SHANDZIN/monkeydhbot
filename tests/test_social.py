"""Regressões de links e fotos com HTML/HTTP locais, sem Telegram real."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import httpx
from PIL import Image
from media import autodl, downloader as dl, fastpath, social

Client = httpx.AsyncClient
IG = "https://scontent.cdninstagram.com/"
FB = "https://scontent.fbcdn.net/"
X = "https://pbs.twimg.com/media/"


class SocialURLTests(unittest.IsolatedAsyncioTestCase):
    def test_profiles_search_and_spoofed_hosts_are_ignored(self):
        for url in (
            "https://instagram.com/usuario/", "https://instagram.com/explore/",
            "https://x.com/usuario", "https://x.com/search?q=teste",
            "https://facebook.com/usuario", "https://facebook.com/profile.php?id=1",
            "https://facebook.com/groups/grupo", "https://facebook.com/events/123",
            "https://olx.com/a", "https://instagram.com.evil.org/p/123",
            "https://instagram.com@evil.org/p/123", "https://instagram.com:9000/p/123",
            "https://x.com/home", "https://tiktok.com/@user",
        ):
            with self.subTest(url=url):
                self.assertIsNone(social.post_kind(url))

    def test_publication_links_are_supported(self):
        for url in (
            "https://instagram.com/p/ABC_1/?igsh=abc",
            "https://www.instagram.com/reel/ABC/", "https://x.com/user/status/123/photo/1",
            "https://twitter.com/i/web/status/123", "https://facebook.com/photo.php?fbid=123",
            "https://www.facebook.com/photo/?fbid=123&set=a.2",
            "https://facebook.com/user/photos/a.12/123", "https://facebook.com/user/posts/123",
            "https://facebook.com/groups/123/posts/456", "https://facebook.com/reel/123",
            "https://facebook.com/watch/?v=123", "https://fb.watch/ABC/",
            "https://facebook.com/share/p/ABC/", "https://vm.tiktok.com/ABC/",
            "https://tiktok.com/@user/video/123", "https://kwai.com/s/ABC",
        ):
            with self.subTest(url=url):
                self.assertTrue(social.post_kind(url))

    async def test_shortlink_to_profile_is_ignored_and_external_redirect_is_not_followed(self):
        for location in ("https://facebook.com/profile.php?id=1", "https://example.com/file"):
            seen = []
            def respond(request):
                seen.append(str(request.url))
                if request.url.host == "fb.watch":
                    return httpx.Response(302, headers={"location": location})
                return httpx.Response(200)
            with patch.object(social.httpx, "AsyncClient",
                              side_effect=lambda **kw: Client(transport=httpx.MockTransport(respond), **kw)):
                self.assertIsNone(await social.resolve_post_url("https://fb.watch/abc/"))
            self.assertFalse(any("example.com" in url for url in seen))

    async def test_autodownload_skips_profile_before_valid_post(self):
        msg = NS(text="https://instagram.com/user https://instagram.com/p/ABC/.",
                 reply_text=AsyncMock())
        with patch.object(autodl, "cooldown", {}), patch.object(autodl, "fast_inflight", set()), \
                patch.object(dl, "active_downloads", set()), \
                patch.object(fastpath, "try_fast_send", AsyncMock(return_value=True)) as send:
            await autodl.auto_dl(NS(message=msg, effective_user=NS(id=12)), NS())
        self.assertEqual(send.call_args.args[1], "https://instagram.com/p/ABC/")
        msg.reply_text.assert_not_awaited()

    async def test_profile_does_not_create_download_status(self):
        msg = NS(text="https://www.facebook.com/profile.php?id=123", reply_text=AsyncMock())
        with patch.object(fastpath, "try_fast_send", AsyncMock()) as send:
            await autodl.auto_dl(NS(message=msg, effective_user=NS(id=12)), NS())
        send.assert_not_awaited()
        msg.reply_text.assert_not_awaited()


class PhotoParserTests(unittest.TestCase):
    def test_instagram_carousel_excludes_video_cover_and_unrelated_posts(self):
        data = {"shortcode_media": {"shortcode": "ABC", "edge_sidecar_to_children": {"edges": [
            {"node": {"is_video": False, "display_url": IG + "1.jpg"}},
            {"node": {"is_video": True, "display_url": IG + "cover.jpg"}},
            {"node": {"is_video": False, "display_url": IG + "2.jpg"}},
        ]}}, "recommendation": {"shortcode": "OTHER", "display_url": IG + "other.jpg"}}
        page = '<meta property="og:image" content="' + IG + 'avatar.jpg"><script>' + json.dumps(data) + '</script>'
        self.assertEqual(social.parse_post_images(page, "https://instagram.com/p/ABC"),
                         [IG + "1.jpg", IG + "2.jpg"])

    def test_instagram_new_image_schema(self):
        data = {"items": [{"code": "ABC", "media_type": 1, "image_versions2": {"candidates": [
            {"url": IG + "small.jpg", "width": 150, "height": 150},
            {"url": IG + "large.jpg", "width": 1080, "height": 1080},
        ]}}]}
        self.assertEqual(social.parse_post_images("<script>" + json.dumps(data) + "</script>",
                                                "https://instagram.com/p/ABC"), [IG + "large.jpg"])

    def test_instagram_embed_image_supported_but_avatar_is_not(self):
        page = f'<img class="Avatar" src="{IG}avatar.jpg"><img class="EmbeddedMediaImage" src="{IG}1.jpg">'
        self.assertEqual(social.parse_post_images(page, "https://instagram.com/p/ABC"), [IG + "1.jpg"])

    def test_generic_og_preview_is_not_a_photo_post(self):
        page = f'<meta property="og:image" content="{FB}preview.jpg">'
        for url in ("https://instagram.com/p/ABC", "https://instagram.com/reel/ABC",
                    "https://facebook.com/user/posts/123", "https://facebook.com/reel/123",
                    "https://facebook.com/user"):
            self.assertEqual(social.parse_post_images(page, url), [])

    def test_facebook_explicit_photo_and_attachment_album(self):
        page = f'<meta content="{FB}1.jpg" property="og:image">'
        self.assertEqual(social.parse_post_images(page, "https://facebook.com/photo.php?fbid=1"),
                         [FB + "1.jpg"])
        data = {"attachments": [{"media": {"__typename": "Photo", "image": {"uri": FB + "1.jpg"}}},
                                {"media": {"__typename": "Photo", "image": {"uri": FB + "2.jpg"}}}]}
        page = "<script>" + json.dumps(data) + "</script>"
        self.assertEqual(social.parse_post_images(page, "https://facebook.com/user/posts/123"),
                         [FB + "1.jpg", FB + "2.jpg"])

    def test_x_ignores_avatar_and_card_preview(self):
        page = (f'<meta property="og:image" content="{X}photo.jpg">'
                '<meta property="og:image" content="https://pbs.twimg.com/profile_images/1.jpg">'
                '<meta name="twitter:image" content="https://pbs.twimg.com/card_img/1.jpg">')
        self.assertEqual(social.parse_post_images(page, "https://x.com/u/status/1"), [X + "photo.jpg"])

    def test_thumbnail_alone_is_not_photo_metadata(self):
        self.assertEqual(dl._collect_photo_urls({"thumbnail": IG + "avatar.jpg"}), [])
        self.assertEqual(dl._collect_photo_urls({"entries": [{"url": IG + "1.jpg", "ext": "jpg"},
                                                           {"url": IG + "2.jpg", "ext": "jpg"}]}),
                         [IG + "1.jpg", IG + "2.jpg"])
        self.assertTrue(dl._entry_has_video({"ext": "mp4", "url": "https://example.com/video"}))


class PhotoDownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        native = patch.object(dl, 'fetch_post_media', AsyncMock(return_value=[]))
        native.start()
        self.addCleanup(native.stop)

    async def test_x_text_post_does_not_fall_back_to_preview(self):
        calls = []
        def respond(request):
            calls.append(request)
            return httpx.Response(200, json={"tweet": {"id": "123", "media": {}}})
        with patch.object(social.httpx, "AsyncClient",
                          side_effect=lambda **kw: Client(transport=httpx.MockTransport(respond), **kw)):
            self.assertEqual(await social.fetch_post_images("https://x.com/u/status/123"), [])
        self.assertEqual(len(calls), 1)

    async def test_x_photo_api_supports_album_and_filters_untrusted_urls(self):
        def respond(request):
            return httpx.Response(200, json={"tweet": {"id": "123", "media": {"photos": [
                {"url": X + "1.jpg"}, {"url": "http://localhost/private"}, {"url": X + "2.jpg"}]}}})
        with patch.object(social.httpx, "AsyncClient",
                          side_effect=lambda **kw: Client(transport=httpx.MockTransport(respond), **kw)):
            self.assertEqual(await social.fetch_post_images("https://x.com/u/status/123"),
                             [X + "1.jpg", X + "2.jpg"])

    async def test_any_extraction_failure_tries_public_photos(self):
        with patch.object(dl, "_extract_info_async", AsyncMock(side_effect=RuntimeError("Unsupported URL"))), \
                patch.object(dl, "base_ydl_opts", return_value={}), \
                patch.object(dl, "pode_usar_cookies", return_value=False), \
                patch.object(dl.asyncio, "sleep", AsyncMock()), \
                patch.object(dl, "_send_post_photos", AsyncMock()) as photos, \
                self.assertLogs(dl.logger, level="WARNING"):
            await dl._process_download(NS(effective_chat=NS(id=1)), NS(),
                                       "https://facebook.com/photo.php?fbid=123", NS(),
                                       "video", "720", "Post", Mock())
        photos.assert_awaited_once()

    async def test_metadata_without_video_never_starts_video_download(self):
        extract = AsyncMock(return_value={"title": "Text", "thumbnail": IG + "preview.jpg"})
        with patch.object(dl, "_extract_info_async", extract), \
                patch.object(dl, "base_ydl_opts", return_value={}), \
                patch.object(dl, "_send_post_photos", AsyncMock()) as photos:
            await dl._process_download(NS(effective_chat=NS(id=1)), NS(),
                                       "https://instagram.com/p/ABC", NS(),
                                       "video", "720", "Post", Mock())
        extract.assert_awaited_once()
        self.assertFalse(extract.call_args.kwargs["download"])
        photos.assert_awaited_once()

    async def test_photo_album_converts_images_and_sends_files(self):
        blob = io.BytesIO()
        Image.new("RGBA", (20, 20), (255, 0, 0, 200)).save(blob, "WEBP")
        sent = [NS(photo=[NS(file_id="one")]), NS(photo=[NS(file_id="two")])]
        bot = NS(send_media_group=AsyncMock(return_value=sent), send_photo=AsyncMock())
        status, stop = NS(delete=AsyncMock()), Mock()
        async def send(factory, *args):
            return await factory()
        def respond(request):
            return httpx.Response(200, content=blob.getvalue(), headers={"content-type": "image/webp"})
        with patch.object(dl.httpx, "AsyncClient",
                          side_effect=lambda **kw: Client(transport=httpx.MockTransport(respond), **kw)), \
                patch.object(dl, "send_with_retry", side_effect=send), \
                patch.object(fastpath, "set_cached") as cache:
            await dl._send_post_photos(NS(bot=bot), 1, status, "Fotos",
                                      "https://instagram.com/p/ABC", [IG + "1.webp", IG + "2.webp"], stop)
        bot.send_media_group.assert_awaited_once()
        media = bot.send_media_group.call_args.kwargs["media"]
        self.assertEqual(len(media), 2)
        self.assertTrue(all(item.media.filename.endswith(".jpg") for item in media))
        cache.assert_called_once_with("https://instagram.com/p/ABC", ["one", "two"], "photo_album", title='Fotos')
        status.delete.assert_awaited_once()
        stop.assert_called_once()

    def test_image_conversion_rejects_html_and_writes_jpeg(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, "photo.jpg")
            with self.assertRaises(Exception):
                dl._save_telegram_photo(b"<html>login</html>", path)
            blob = io.BytesIO()
            Image.new("RGBA", (30, 30)).save(blob, "PNG")
            dl._save_telegram_photo(blob.getvalue(), path)
            with Image.open(path) as image:
                self.assertEqual(image.format, "JPEG")
                self.assertEqual(image.mode, "RGB")
