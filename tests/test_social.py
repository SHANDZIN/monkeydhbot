"""Regressões de links e fotos com HTML/HTTP locais, sem Telegram real."""
import io
import json
import sys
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
            "https://youtube.com/watch?v=HVf1dDwY1ZY", "https://youtube.com/shorts/",
            "https://youtube.com/@canal", "https://youtube.com.evil.org/shorts/HVf1dDwY1ZY",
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
            "https://youtube.com/shorts/HVf1dDwY1ZY",
            "https://www.youtube.com/shorts/HVf1dDwY1ZY?feature=share",
            "https://m.youtube.com/shorts/HVf1dDwY1ZY/",
            "https://bsky.app/profile/aclu.org/post/3myzh3bqffs2c",
            "https://www.reddit.com/r/videos/comments/1abc123/test_video/",
            "https://old.reddit.com/comments/1abc123/",
            "https://v.redd.it/abc123def4567",
            "https://www.threads.com/@user/post/DfNxZe7GROo",
            "https://www.threads.com/t/DfNxZe7GROo",
            "https://www.threads.com/share/_iaDIJtxj/",
            "https://threads.net/@user/post/DfLzRvKoQNI",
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

    async def test_autodownload_picks_shorts_and_skips_watch_link(self):
        msg = NS(text="https://youtube.com/watch?v=HVf1dDwY1ZY https://youtube.com/shorts/HVf1dDwY1ZY",
                 reply_text=AsyncMock())
        with patch.object(autodl, "cooldown", {}), patch.object(autodl, "fast_inflight", set()), \
                patch.object(dl, "active_downloads", set()), \
                patch.object(fastpath, "try_fast_send", AsyncMock(return_value=True)) as send:
            await autodl.auto_dl(NS(message=msg, effective_user=NS(id=12)), NS())
        self.assertEqual(send.call_args.args[1], "https://youtube.com/shorts/HVf1dDwY1ZY")
        msg.reply_text.assert_not_awaited()

    async def test_profile_does_not_create_download_status(self):
        msg = NS(text="https://www.facebook.com/profile.php?id=123", reply_text=AsyncMock())
        with patch.object(fastpath, "try_fast_send", AsyncMock()) as send:
            await autodl.auto_dl(NS(message=msg, effective_user=NS(id=12)), NS())
        send.assert_not_awaited()
        msg.reply_text.assert_not_awaited()

    def test_threads_embed_video_and_photo_filter_avatar(self):
        video_page = (
            '<meta http-equiv="refresh" content="0; URL=/@queridavenus_/post/DfNxZe7GROo/embed">'
            '<img class="img" src="https://scontent.cdninstagram.com/v/t51.82787-19/1_2_3_n.jpg?stp=dst-jpg_s100x100_tt6">'
            '<video><source src="https://scontent.cdninstagram.com/o1/v/t16/f2/m84/ABC.mp4?_nc_cat=108"></video>'
        )
        media = social._threads_embed_media(video_page)
        self.assertEqual([(m.kind, m.url) for m in media],
                         [("video", "https://scontent.cdninstagram.com/o1/v/t16/f2/m84/ABC.mp4?_nc_cat=108")])
        self.assertEqual(media[0].author, "queridavenus_")
        carousel_page = video_page + (
            '<img class="img" src="https://scontent.cdninstagram.com/v/t51.82787-15/7_8_9_n.webp?stp=dst-jpg_e35_tt6">')
        media = social._threads_embed_media(carousel_page)
        self.assertEqual([m.kind for m in media], ["video", "photo"])
        photo_page = (
            '<img class="img" src="https://scontent.cdninstagram.com/v/t51.82787-19/1_2_3_n.jpg?stp=dst-jpg_s100x100_tt6">'
            '<img class="CommunityTagFavicon img" src="https://scontent.fbcdn.net/v/t1.6435-9/4_5_6_n.png">'
            '<img class="img" src="https://scontent.cdninstagram.com/v/t51.82787-15/7_8_9_n.webp?stp=dst-jpg_e35_tt6">'
        )
        media = social._threads_embed_media(photo_page)
        self.assertEqual([(m.kind, m.url) for m in media],
                         [("photo", "https://scontent.cdninstagram.com/v/t51.82787-15/7_8_9_n.webp?stp=dst-jpg_e35_tt6")])
        self.assertIsNone(social.post_kind("https://www.threads.com/@user"))
        self.assertIsNone(social.post_kind("https://www.threads.com/"))

    def test_threads_shortcode_id_and_graphql_items(self):
        self.assertEqual(social._threads_shortcode_id("DfNxZe7GROo"), "4021087297781437352")
        self.assertIsNone(social._threads_shortcode_id("abc!"))
        data = {"data": {"data": {"edges": [{"node": {"thread_items": [{"post": {
            "user": {"username": "fulano"},
            "carousel_media": [
                {"video_versions": [{"url": "https://scontent.cdninstagram.com/v.mp4"}], "image_versions2": {"candidates": []}},
                {"video_versions": [], "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/p.jpg"}]}},
            ]}}]}}]}}}
        media = social._threads_graphql_items(data)
        self.assertEqual([(m.kind, m.author) for m in media], [("video", "fulano"), ("photo", "fulano")])

    def test_x_graphql_items_photo_video_and_quoted(self):
        base = {"data": {"tweetResult": {"result": {
            "core": {"user_results": {"result": {"legacy": {"screen_name": "fulano"}}}},
            "legacy": {"extended_entities": {"media": [
                {"type": "photo", "media_url_https": X + "foto.jpg", "ext_media_availability": {"status": "Available"}},
                {"type": "video", "media_url_https": X + "capa.jpg", "video_info": {"variants": [
                    {"content_type": "video/mp4", "bitrate": 1000, "url": "https://video.twimg.com/v1.mp4"},
                    {"content_type": "video/mp4", "bitrate": 5000, "url": "https://video.twimg.com/v2.mp4"},
                ]}},
            ]}},
        }}}}
        media = social._x_graphql_items(base, "123")
        self.assertEqual([(m.kind, m.author, m.url) for m in media],
                         [("photo", "fulano", X + "foto.jpg"),
                          ("video", "fulano", "https://video.twimg.com/v2.mp4")])
        blocked = {"data": {"tweetResult": {"result": {"reason": "NsfwLoggedOut"}}}}
        self.assertEqual(social._x_graphql_items(blocked, "123"), [])
        quoted = {"data": {"tweetResult": {"result": {
            "core": {"user_results": {"result": {"legacy": {"screen_name": "fulano"}}}},
            "legacy": {"extended_entities": {"media": []}},
            "quoted_status_result": {"result": {
                "core": {"user_results": {"result": {"legacy": {"screen_name": "citado"}}}},
                "legacy": {"extended_entities": {"media": [
                    {"type": "photo", "media_url_https": X + "citada.jpg"},
                ]}}}},
        }}}}
        media = social._x_graphql_items(quoted, "123")
        self.assertEqual([(m.url, m.author) for m in media], [(X + "citada.jpg", "citado")])
        quoted["data"]["tweetResult"]["result"]["quoted_status_result"]["result"].pop("core")
        media = social._x_graphql_items(quoted, "123")
        self.assertEqual([(m.url, m.author) for m in media], [(X + "citada.jpg", "")])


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


class SocialHardeningTests(unittest.IsolatedAsyncioTestCase):
    def test_code_and_tid_lengths_are_limited(self):
        self.assertIsNone(social.post_kind("https://instagram.com/p/" + "A" * 65))
        self.assertIsNone(social.post_kind("https://x.com/user/status/" + "1" * 26))
        self.assertIsNone(social.post_kind("https://www.threads.com/t/" + "A" * 65))
        self.assertIsNone(social._threads_shortcode_id("A" * 65))
        self.assertEqual(social.post_kind("https://instagram.com/p/" + "A" * 64), "post")

    async def test_resolve_post_url_requires_https_and_location(self):
        cases = (
            ({"location": "http://facebook.com/user/posts/123"}, None),
            ({}, None),
            ({"location": "https://facebook.com/user/posts/123"},
             "https://facebook.com/user/posts/123"),
        )
        for headers, expected in cases:
            seen = []
            def respond(request, headers=headers, seen=seen):
                seen.append(str(request.url))
                if request.url.host == "fb.watch":
                    return httpx.Response(302, headers=headers)
                return httpx.Response(200)
            with self.subTest(headers=headers), patch.object(
                    social.httpx, "AsyncClient",
                    side_effect=lambda **kw: Client(transport=httpx.MockTransport(respond), **kw)):
                self.assertEqual(await social.resolve_post_url("https://fb.watch/abc/"), expected)
            self.assertEqual(len(seen), 1 if expected is None else 2)

    def test_json_roots_are_bounded_and_useful_root_is_found(self):
        from bs4 import BeautifulSoup
        roots = list(social._json_roots(BeautifulSoup(
            "<script>" + '{"a": 1} ' * 200 + "</script>", "html.parser")))
        self.assertLessEqual(len(roots), 32)
        roots = list(social._json_roots(BeautifulSoup(
            "<script>" + "{" * 100000 + "</script>", "html.parser")))
        self.assertEqual(roots, [])
        page = "<script>other({\"unused\": 1});media(" + json.dumps(
            {"viewer_image": {"uri": FB + "1.jpg"}}) + ")</script>"
        roots = list(social._json_roots(BeautifulSoup(page, "html.parser")))
        self.assertTrue(any("viewer_image" in root for root in roots if isinstance(root, dict)))

    def test_malformed_payload_levels_do_not_crash_and_empty_urls_are_filtered(self):
        media = social._instagram_media([{"shortcode_media": {
            "shortcode": "ABC",
            "edge_sidecar_to_children": {"edges": "x"},
            "carousel_media": [None, "x", {"display_url": IG + "1.jpg",
                                           "image_versions2": "x"}],
            "owner": "x"}}], "ABC")
        self.assertEqual([m.url for m in media], [IG + "1.jpg"])
        gated = {"xig_polaris_media": {"code": "ABC", "if_not_gated_logged_out": None,
                                       "gating_ruling": "age"}}
        self.assertEqual(social._instagram_media([gated], "ABC"), [])
        page = "<script>" + json.dumps({"attachments": "x", "image": "x",
                                        "viewer_image": "x"}) + "</script>"
        self.assertEqual(social.parse_post_images(page, "https://facebook.com/user/posts/123"), [])
        self.assertEqual(social._x_post_media([], "123"), [])
        self.assertEqual(social._x_post_media({"tweet": {"id": "123", "media": {"all": [
            None, {"type": "photo", "url": ""},
            {"type": "video", "url": "", "variants": "x"}]}}}, "123"), [])
        media = social._x_post_media({"tweet": {"id": "123", "author": "x", "media": {"all": [
            {"type": "video", "variants": [None, {"url": "https://video.twimg.com/1.mp4",
                                                  "bitrate": "x"}]}]}}}, "123")
        self.assertEqual([m.url for m in media], ["https://video.twimg.com/1.mp4"])
        self.assertEqual(social._threads_graphql_items({"data": {"data": {"edges": "x"}}}), [])
        self.assertEqual(social._threads_graphql_items({"data": {"data": {"edges": [
            {"node": {"thread_items": [{"post": {"user": "x", "carousel_media": [
                None, {"video_versions": "x", "image_versions2": []}]}}]}}]}}}), [])
        self.assertEqual(social._x_graphql_items({"data": {"tweetResult": {"result": {
            "core": "x", "legacy": {"extended_entities": {"media": [None, "x"]}}}}}}, "123"), [])

    def test_threads_embed_is_scoped_to_target_block(self):
        page = (
            '<article><a href="/@other/post/OTHER">x</a>'
            f'<img src="{IG}other.jpg"></article>'
            '<article><a href="/@me/post/TARGET">x</a>'
            f'<img src="{IG}target.jpg"><img src="{IG}target2.jpg"></article>')
        media = social._threads_embed_media(page, "TARGET")
        self.assertEqual([(m.url, m.author) for m in media],
                         [(IG + "target.jpg", "me"), (IG + "target2.jpg", "me")])
        fallback = (
            '<head><meta http-equiv="refresh" content="0; URL=/@me/post/TARGET/embed"></head>'
            f'<body><img src="{IG}1.jpg"><img src="{IG}2.jpg">'
            '<a href="/@other/post/OTHER">related</a></body>')
        media = social._threads_embed_media(fallback, "TARGET")
        self.assertEqual(media, [])
        single = fallback.replace(f'<img src="{IG}2.jpg">', "")
        media = social._threads_embed_media(single, "TARGET")
        self.assertEqual([(m.url, m.author) for m in media], [(IG + "1.jpg", "me")])
        self.assertEqual(social._threads_embed_media(page, "MISSING"), [])

    def test_threads_share_code_validates_redirect_before_yt_dlp(self):
        real_client = httpx.Client
        fake = NS(YoutubeDL=Mock(side_effect=AssertionError("yt-dlp não deveria rodar")))
        def respond(request):
            return httpx.Response(302, headers={
                "location": "https://www.threads.com/@user/post/ABC123/"})
        with patch.dict(sys.modules, {"yt_dlp": fake}), patch.object(
                social.httpx, "Client",
                side_effect=lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw)):
            self.assertEqual(
                social._threads_share_code("https://www.threads.com/share/xyz/"), "ABC123")
        def evil(request):
            return httpx.Response(302, headers={"location": "https://evil.example/post/ABC123"})
        with patch.dict(sys.modules, {"yt_dlp": fake}), patch.object(
                social.httpx, "Client",
                side_effect=lambda **kw: real_client(transport=httpx.MockTransport(evil), **kw)):
            self.assertIsNone(social._threads_share_code("https://www.threads.com/share/xyz/"))

    def test_threads_share_code_yt_dlp_validates_host_without_nocheckcertificate(self):
        real_client = httpx.Client
        options = []
        class FakeYDL:
            def __init__(self, opts):
                options.append(opts)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def extract_info(self, url, download=False):
                return {"webpage_url": "https://evil.example/post/BAD"}
        fake = NS(YoutubeDL=FakeYDL)
        with patch.dict(sys.modules, {"yt_dlp": fake}), patch.object(
                social.httpx, "Client",
                side_effect=lambda **kw: real_client(
                    transport=httpx.MockTransport(lambda request: httpx.Response(200)), **kw)):
            self.assertIsNone(social._threads_share_code("https://www.threads.com/share/xyz/"))
        self.assertNotIn("nocheckcertificate", options[0])

    def test_threads_fragment_single_quotes_and_escaped_urls(self):
        fragment = (
            "<img src='https://scontent.cdninstagram.com/v/t51.82787-15/foto.jpg'>"
            r'{"video":"https:\/\/scontent.cdninstagram.com\/o1\/v\/clip.mp4?x=1"}'
            r"""<img src='https:\/\/scontent.fbcdn.net\/v\/outra.jpg'>""")
        media = social._threads_fragment_media(fragment, "autor")
        self.assertEqual([(m.kind, m.url) for m in media], [
            ("photo", "https://scontent.cdninstagram.com/v/t51.82787-15/foto.jpg"),
            ("video", "https://scontent.cdninstagram.com/o1/v/clip.mp4?x=1"),
            ("photo", "https://scontent.fbcdn.net/v/outra.jpg")])

    def test_threads_share_code_only_calls_yt_dlp_with_validated_final_url(self):
        real_client = httpx.Client
        seen = []
        class FakeYDL:
            def __init__(self, opts):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def extract_info(self, url, download=False):
                seen.append(url)
                return {"webpage_url": "https://www.threads.com/@user/post/FINAL1/"}
        fake = NS(YoutubeDL=FakeYDL)
        def redirecting(request):
            if request.url.path == "/share/xyz/":
                return httpx.Response(302, headers={
                    "location": "https://www.threads.com/share/final/"})
            return httpx.Response(200)
        with patch.dict(sys.modules, {"yt_dlp": fake}), patch.object(
                social.httpx, "Client",
                side_effect=lambda **kw: real_client(
                    transport=httpx.MockTransport(redirecting), **kw)):
            self.assertEqual(
                social._threads_share_code("https://www.threads.com/share/xyz/"), "FINAL1")
        self.assertEqual(seen, ["https://www.threads.com/share/final/"])
        for start, respond in (
                ("https://www.threads.net/share/xyz/", lambda request: httpx.Response(200)),
                ("http://www.threads.com/share/xyz/", lambda request: httpx.Response(200)),
                ("https://www.threads.com/share/xyz/",
                 lambda request: httpx.Response(302, headers={
                     "location": "https://www.threads.net/share/final/"})
                 if request.url.host == "www.threads.com" else httpx.Response(200)),
                ("https://www.threads.com/share/xyz/",
                 lambda request: (_ for _ in ()).throw(
                     httpx.ConnectError("offline", request=request)))):
            seen.clear()
            with self.subTest(start=start), patch.dict(sys.modules, {"yt_dlp": fake}), \
                    patch.object(social.httpx, "Client",
                                 side_effect=lambda respond=respond, **kw: real_client(
                                     transport=httpx.MockTransport(respond), **kw)):
                self.assertIsNone(social._threads_share_code(start))
            self.assertEqual(seen, [])

    def test_json_roots_global_cap_across_scripts_and_walk_budget_stops_children(self):
        from bs4 import BeautifulSoup
        script = "<script>" + '{"a": 1} ' * 40 + "</script>"
        roots = list(social._json_roots(BeautifulSoup(script * 20, "html.parser")))
        self.assertLessEqual(len(roots), 128)
        visited = []
        class CountingList(list):
            def __iter__(self):
                for item in super().__iter__():
                    visited.append(item)
                    yield item
        node = {"items": CountingList(range(10_000))}
        list(social._walk(node, _budget=[5]))
        self.assertLess(len(visited), 20)

    def test_instagram_unidentified_candidate_only_in_first_root(self):
        candidate = {"display_url": IG + "1.jpg"}
        self.assertEqual(
            [m.url for m in social._instagram_media(
                [{"shortcode_media": candidate}], "ABC")], [IG + "1.jpg"])
        self.assertEqual(social._instagram_media(
            [{"config": 1}, {"shortcode_media": candidate}], "ABC"), [])
        self.assertEqual(social._instagram_media(
            [{"shortcode_media": {"display_url": ""},
              "other": {"shortcode_media": candidate}}], "ABC"), [])
        self.assertEqual(
            [m.url for m in social._instagram_media(
                [{"shortcode_media": {"shortcode": "OTHER", "display_url": IG + "x.jpg"}},
                 {"shortcode_media": {"shortcode": "ABC", "display_url": IG + "2.jpg"}}],
                "ABC")], [IG + "2.jpg"])

    async def test_threads_embed_parse_runs_off_event_loop(self):
        import threading
        loop_thread = threading.get_ident()
        seen = []
        def respond(request):
            return httpx.Response(200, text="<html>embed</html>")
        def parse(page, code):
            seen.append(threading.get_ident())
            return [social.PostMedia("photo", IG + "1.jpg", "autor")]
        with patch.object(social.httpx, "AsyncClient",
                          side_effect=lambda **kw: Client(
                              transport=httpx.MockTransport(respond), **kw)), \
                patch.object(social, "_threads_graphql_media",
                             AsyncMock(return_value=[])), \
                patch.object(social, "_threads_embed_media", side_effect=parse):
            media = await social.fetch_post_media("https://www.threads.com/t/ABC123/")
        self.assertEqual([m.url for m in media], [IG + "1.jpg"])
        self.assertTrue(seen)
        self.assertTrue(all(thread != loop_thread for thread in seen))
