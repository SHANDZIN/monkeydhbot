"""Extração e envio de fotos, vídeos e carrosséis sem contas ou serviços reais."""
import asyncio
import io
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import httpx
from PIL import Image
from telegram import InputFile
from telegram.error import BadRequest, NetworkError

from media import downloader as dl, fastpath, social

Client = httpx.AsyncClient
IG = 'https://scontent.cdninstagram.com/'
FB = 'https://scontent.fbcdn.net/'
URL = 'https://www.instagram.com/p/ABC/'


def page(node, escaped=False):
    data = {'gql_data': {'shortcode_media': node}}
    text = json.dumps(data)
    return '<script>load(' + (json.dumps(text) if escaped else text) + ');</script>'


def image_blob():
    output = io.BytesIO()
    Image.new('RGB', (32, 32), 'red').save(output, 'PNG')
    return output.getvalue()


class NativeParserTests(unittest.TestCase):
    def test_instagram_owner_survives_for_reel_photo_and_carousel(self):
        for node in ({'is_video': True, 'video_url': IG + '1.mp4'},
                     {'display_url': IG + '1.jpg'},
                     {'carousel_media': [{'display_url': IG + '1.jpg'}, {'is_video': True, 'video_url': IG + '2.mp4'}]}):
            node.update(shortcode='ABC', owner={'username': 'criissrubia_'})
            media = social.parse_post_media(page(node), URL)
            self.assertTrue(media)
            self.assertTrue(all(m.author == 'criissrubia_' for m in media))

    def test_embed_fallback_keeps_author_without_an_extra_request(self):
        content = (f'<a class="UsernameText">criissrubia_</a><div data-media-type="GraphImage">'
                   f'<img class="ContentPhoto" src="{IG}1.jpg"></div>')
        self.assertEqual(social.parse_post_media(content, URL),
                         [social.PostMedia('photo', IG + '1.jpg', 'criissrubia_')])

    def test_yt_dlp_album_fallback_preserves_items_and_avoids_silent_dash(self):
        info = {'entries': [{'ext': 'jpg', 'url': IG + '1.jpg'},
                            {'formats': [{'ext': 'mp4', 'url': IG + 'mute.mp4', 'height': 1080,
                                          'vcodec': 'h264', 'acodec': 'none'},
                                         {'ext': 'mp4', 'url': IG + 'video.mp4', 'height': 720,
                                          'vcodec': 'h264', 'acodec': 'aac'}]},
                            {'formats': [{'ext': 'mp4', 'url': IG + 'mute.mp4',
                                          'vcodec': 'h264', 'acodec': 'none'}]}]}
        self.assertEqual(dl._metadata_post_media(info, URL),
                         [social.PostMedia('photo', IG + '1.jpg'),
                          social.PostMedia('video', IG + 'video.mp4')])

    def test_escaped_embed_preserves_photo_video_order_and_signed_url(self):
        node = {'shortcode': 'ABC', 'edge_sidecar_to_children': {'edges': [
            {'node': {'is_video': False, 'display_url': IG + '1.jpg?a=1&b=2'}},
            {'node': {'is_video': True, 'display_url': IG + 'cover.jpg', 'video_url': IG + '2.mp4'}},
            {'node': {'is_video': False, 'display_url': IG + '3.jpg'}},
        ]}}
        media = social.parse_post_media(page(node, escaped=True), URL)
        self.assertEqual(media, [social.PostMedia('photo', IG + '1.jpg?a=1&b=2'),
                                 social.PostMedia('video', IG + '2.mp4'),
                                 social.PostMedia('photo', IG + '3.jpg')])

    def test_graphql_without_shortcode_is_scoped_to_media_field(self):
        data = {'data': {'xdt_shortcode_media': {'__typename': 'XDTGraphVideo',
                                                'video_url': IG + '1.mp4'}}}
        media = social._instagram_media([data], 'ABC')
        self.assertEqual(media, [social.PostMedia('video', IG + '1.mp4')])
        self.assertEqual(social._instagram_media([{'recommended': data['data']['xdt_shortcode_media']}], 'ABC'), [])

    def test_modern_logged_out_product_preserves_reel_photo_and_carousel(self):
        for product, kinds in (({'media_type': 2, 'video_versions': [{'url': IG + '1.mp4'}]}, ['video']),
                               ({'media_type': 1, 'image_versions2': {'candidates': [{'url': IG + '1.jpg'}]}}, ['photo']),
                               ({'carousel_media': [{'display_url': IG + '1.jpg'},
                                                     {'media_type': 2, 'video_versions': [{'url': IG + '2.mp4'}]}]},
                                ['photo', 'video'])):
            product['user'] = {'username': 'author_'}
            data = {'data': {'xig_polaris_media': {'code': 'ABC', 'if_not_gated_logged_out': product}}}
            media = social.parse_post_media('<script>' + json.dumps(data) + '</script>', URL)
            self.assertEqual([m.kind for m in media], kinds)
            self.assertTrue(all(m.url and m.author == 'author_' for m in media))

    def test_age_gate_is_explicit_and_never_downloads_cover(self):
        data = {'data': {'xig_polaris_media': {'code': 'ABC', 'if_not_gated_logged_out': None,
                 'gating_ruling': {'gating_type': 3, 'title': 'Age-restricted content',
                                  'description': 'This content is age-restricted based on your age or account settings.'}}}}
        content = '<script>' + json.dumps(data) + f'</script><meta property="og:image" content="{IG}cover.jpg">'
        with self.assertRaises(social.PostAccessError) as error:
            social.parse_post_media(content, URL)
        self.assertEqual(error.exception.reason, 'age_restricted')
        data['data']['xig_polaris_media']['code'] = 'OTHER'
        self.assertEqual(social._instagram_media([data], 'ABC'), [])

    def test_generic_gate_is_not_confused_with_age_and_unknown_gate_allows_fallback(self):
        node = {'code': 'ABC', 'if_not_gated_logged_out': None,
                'gating_ruling': {'title': 'Page unavailable'}}
        with self.assertRaises(social.PostAccessError) as error:
            social._instagram_media([{'xig_polaris_media': node}], 'ABC')
        self.assertEqual(error.exception.reason, 'restricted')
        node['gating_ruling'] = {'title': '', 'description': ''}
        self.assertEqual(social._instagram_media([{'xig_polaris_media': node}], 'ABC'), [])

    def test_modern_product_from_a_different_post_is_ignored(self):
        node = {'code': 'ABC', 'if_not_gated_logged_out': {'code': 'OTHER', 'display_url': IG + '1.jpg'}}
        self.assertEqual(social._instagram_media([{'xig_polaris_media': node}], 'ABC'), [])

    def test_mismatched_shortcode_and_avatars_are_ignored(self):
        self.assertEqual(social.parse_post_media(page({'shortcode': 'OTHER', 'display_url': IG + '1.jpg'}), URL), [])
        self.assertEqual(social.parse_post_media(f'<img class="Avatar" src="{IG}avatar.jpg">', URL), [])

    def test_image_only_embed_content_class(self):
        content = f'<div data-media-type="GraphImage"><img class="ContentPhoto" src="{IG}1.jpg"></div>'
        self.assertEqual(social.parse_post_media(content, URL), [social.PostMedia('photo', IG + '1.jpg')])
        self.assertEqual(social.parse_post_media(content.replace('GraphImage', 'GraphVideo'), URL), [])

    def test_missing_video_is_filtered_and_never_becomes_cover_photo(self):
        node = {'shortcode': 'ABC', 'carousel_media': [
            {'media_type': 1, 'display_url': IG + '1.jpg'},
            {'media_type': 2, 'display_url': IG + 'cover.jpg'},
        ]}
        self.assertEqual(social.parse_post_media(page(node), URL),
                         [social.PostMedia('photo', IG + '1.jpg')])

    def test_largest_resource_and_video_version(self):
        node = {'shortcode': 'ABC', 'carousel_media': [
            {'display_resources': [{'src': IG + 'small.jpg', 'config_width': 10, 'config_height': 10},
                                   {'src': IG + 'large.jpg', 'config_width': 1000, 'config_height': 1000}]},
            {'media_type': 2, 'video_versions': [{'url': IG + 'small.mp4', 'width': 360, 'height': 360},
                                               {'url': IG + 'large.mp4', 'width': 1080, 'height': 1080}]},
        ]}
        self.assertEqual([m.url for m in social.parse_post_media(page(node), URL)],
                         [IG + 'large.jpg', IG + 'large.mp4'])

    def test_facebook_share_viewer_image_and_hd_player(self):
        url = 'https://facebook.com/share/p/ABC/'
        data = '<script>other({"unused":1});media(' + json.dumps({'viewer_image': {'uri': FB + '1.jpg'}}) + ')</script>'
        self.assertEqual(social.parse_post_media(data, url), [social.PostMedia('photo', FB + '1.jpg')])
        data = '<script>' + json.dumps({'browser_native_sd_url': FB + 'sd.mp4',
                                        'browser_native_hd_url': FB + 'hd.mp4'}) + '</script>'
        self.assertEqual(social.parse_post_media(data, 'https://facebook.com/reel/123/'),
                         [social.PostMedia('video', FB + 'hd.mp4')])

    def test_fx_api_mixed_album_and_best_mp4_variant(self):
        data = {'tweet': {'id': '123', 'media': {'all': [
            {'type': 'photo', 'url': 'https://pbs.twimg.com/media/1.jpg'},
            {'type': 'video', 'url': 'https://video.twimg.com/1.mp4', 'variants': [
                {'url': 'https://video.twimg.com/master.m3u8', 'content_type': 'application/x-mpegURL', 'bitrate': 900},
                {'url': 'https://video.twimg.com/small.mp4', 'content_type': 'video/mp4', 'bitrate': 50},
                {'url': 'https://video.twimg.com/large.mp4', 'content_type': 'video/mp4', 'bitrate': 500}]}]}}}
        self.assertEqual([m.url for m in social._x_post_media(data, '123')],
                         ['https://pbs.twimg.com/media/1.jpg', 'https://video.twimg.com/large.mp4'])
        self.assertEqual(social._x_post_media(data, '456'), [])

    def test_media_urls_reject_external_hosts_credentials_ports_and_cleartext(self):
        for url in ('http://scontent.cdninstagram.com/1.jpg', 'https://localhost/1.jpg',
                    'https://cdninstagram.com.evil.org/1.jpg', 'https://u:p@cdninstagram.com/1.jpg',
                    'https://cdninstagram.com:8000/1.jpg'):
            self.assertEqual(social.media_url(url, 'instagram', 'photo'), '')


class NativeRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        browser = patch.object(social, 'BrowserSession', None)
        browser.start()
        self.addCleanup(browser.stop)

    def transport(self, respond):
        return patch.object(social.httpx, 'AsyncClient',
                            side_effect=lambda **kw: Client(transport=httpx.MockTransport(respond), **kw))

    async def test_restricted_page_stops_before_redundant_queries(self):
        requests = []
        def respond(request):
            requests.append(request)
            if '/embed/' in request.url.path:
                return httpx.Response(200, text='<html>embed</html>')
            data = {'data': {'xig_polaris_media': {'code': 'ABC', 'if_not_gated_logged_out': None,
                                                 'gating_ruling': {'title': 'Age-restricted content'}}}}
            return httpx.Response(200, text='<script>' + json.dumps(data) + '</script>')
        with self.transport(respond), self.assertRaises(social.PostAccessError):
            await social.fetch_post_media(URL)
        self.assertEqual([r.method for r in requests], ['GET', 'GET'])

    async def test_embed_succeeds_without_yt_dlp_or_personal_cookies(self):
        requests = []
        def respond(request):
            requests.append(request)
            return httpx.Response(200, text=page({'shortcode': 'ABC', 'display_url': IG + '1.jpg'}, escaped=True))
        with self.transport(respond):
            self.assertEqual(await social.fetch_post_media(URL), [social.PostMedia('photo', IG + '1.jpg')])
        self.assertEqual(len(requests), 1)
        self.assertTrue(requests[0].url.path.endswith('/embed/captioned/'))
        self.assertNotIn('cookie', requests[0].headers)

    async def test_blocked_embed_and_page_try_anonymous_graphql(self):
        requests = []
        def respond(request):
            requests.append(request)
            if request.method == 'POST':
                return httpx.Response(200, json={'data': {'xdt_shortcode_media': {
                    'shortcode': 'ABC', '__typename': 'XDTGraphVideo', 'video_url': IG + '1.mp4'}}})
            return httpx.Response(403)
        with self.transport(respond):
            self.assertEqual(await social.fetch_post_media(URL), [social.PostMedia('video', IG + '1.mp4')])
        self.assertEqual(len(requests), 3)
        self.assertIn(b'doc_id=', requests[-1].content)
        self.assertNotIn('cookie', requests[-1].headers)

    async def test_redirect_to_external_host_is_never_requested(self):
        seen = []
        def respond(request):
            seen.append(request.url.host)
            return httpx.Response(302, headers={'location': 'http://localhost/private'})
        with self.transport(respond):
            self.assertEqual(await social.fetch_post_media(URL), [])
        self.assertNotIn('localhost', seen)

    async def test_tiktok_photo_post_is_not_mistaken_for_video(self):
        def respond(request):
            return httpx.Response(200, json={'data': {'play': 'https://tikwm.com/audio.mp3',
                                                     'images': ['https://p16.tiktokcdn.com/1.jpg',
                                                                'https://p16.tiktokcdn.com/2.jpg']}})
        with self.transport(respond):
            media = await social.fetch_post_media('https://tiktok.com/@user/photo/123')
        self.assertEqual([m.kind for m in media], ['photo', 'photo'])

    async def test_native_failure_returns_control_to_existing_downloader(self):
        with self.transport(lambda request: httpx.Response(429)):
            self.assertEqual(await social.fetch_post_media(URL), [])

    async def test_native_cancellation_is_not_swallowed(self):
        with patch.object(social, '_fetch_post_media', AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await social.fetch_post_media(URL)

    async def test_browser_response_is_bounded_and_not_decompressed_twice(self):
        async def request(method, url, **kwargs):
            callback = kwargs['content_callback']
            self.assertEqual(callback(b'{"ok":true}'), 11)
            self.assertEqual(callback(b'x' * (4 * 1024 * 1024)), 0)
            return NS(status_code=200, headers={'content-encoding': 'gzip'})
        browser = NS(request=AsyncMock(side_effect=request))
        with self.assertRaises(ValueError):
            await social._bounded_response(None, 'GET', URL, browser)
        self.assertFalse(browser.request.call_args.kwargs['allow_redirects'])

    async def test_browser_network_error_permits_fallback_but_cancel_propagates(self):
        with self.assertRaises(httpx.RequestError):
            await social._bounded_response(None, 'GET', URL, NS(request=AsyncMock(side_effect=OSError('offline'))))
        with self.assertRaises(asyncio.CancelledError):
            await social._bounded_response(None, 'GET', URL,
                                           NS(request=AsyncMock(side_effect=asyncio.CancelledError)))


class NativeSendTests(unittest.IsolatedAsyncioTestCase):
    async def send(self, factory, *args):
        return await factory()

    def transport(self, respond):
        return patch.object(dl.httpx, 'AsyncClient',
                            side_effect=lambda **kw: Client(transport=httpx.MockTransport(respond), **kw))

    async def test_access_restriction_is_explained_without_yt_dlp_or_photo_retries(self):
        stop = Mock()
        with patch.object(dl, 'fetch_post_media', AsyncMock(side_effect=social.PostAccessError('age_restricted'))), \
                patch.object(dl, '_extract_info_async', AsyncMock()) as extract, \
                patch.object(dl, '_send_post_photos', AsyncMock()) as photos, \
                patch.object(dl, 'edit_status', AsyncMock()) as edit, \
                self.assertLogs(dl.logger, level='WARNING') as logs:
            await dl._process_download(NS(effective_chat=NS(id=1)), NS(), URL, NS(), 'video', '720', 'video', stop)
        extract.assert_not_awaited()
        photos.assert_not_awaited()
        stop.assert_called_once()
        self.assertIn('restrição de idade', edit.call_args.args[1])
        self.assertTrue(all('ERROR' not in line for line in logs.output))

    async def test_photo_and_video_restore_author_and_both_times(self):
        for kind, label in (('video', 'Video'), ('photo', 'Foto')):
            clock = [100.0]
            message = NS(caption=f'✅ {label} by criissrubia_\n⏱️ ⬇️ 3s', caption_entities=[], edit_caption=AsyncMock(),
                         photo=[NS(file_id='photo')], video=NS(file_id='video'))
            async def download(client, item, url, path):
                Path(path).write_bytes(b'media')
                clock[0] += 3
            async def upload(**kw):
                self.assertEqual(kw['caption'], f'✅ **{label} by criissrubia\\_**\n⏱️ ⬇️ 3s')
                self.assertNotIn('reply_markup', kw)
                clock[0] += 1
                return message
            bot = NS(send_photo=AsyncMock(side_effect=upload), send_video=AsyncMock(side_effect=upload))
            with self.subTest(kind=kind), patch.object(dl, 'time', NS(time=lambda: clock[0])), \
                    patch.object(dl, '_download_post_item', side_effect=download), \
                    patch.object(dl, 'send_with_retry', side_effect=self.send), \
                    patch.object(fastpath, 'set_cached') as cache:
                await dl._send_post_media(NS(bot=bot), 1, NS(delete=AsyncMock()), 'video', URL,
                                          [social.PostMedia(kind, IG + 'file', 'criissrubia_')], Mock())
            message.edit_caption.assert_awaited_once_with(
                f'✅ {label} by criissrubia_\n⏱️ ⬇️ 3s • ⬆️ 1s', caption_entities=[])
            self.assertEqual(cache.call_args.kwargs['title'], f'{label} by criissrubia_')

    async def test_local_server_reads_reel_file_without_multipart_upload(self):
        from urllib.parse import unquote, urlparse
        paths = []
        async def send_video(**kw):
            uri = kw['video']
            self.assertTrue(uri.startswith('file://'))
            path = Path(unquote(urlparse(uri).path))
            self.assertTrue(path.is_file())
            paths.append(path)
            self.assertNotIn('reply_markup', kw)
            self.assertRegex(kw['caption'], r'^✅ \*\*Vídeo\*\*\n⏱️ ⬇️ \d+s$')
            return NS(video=NS(file_id='video'))
        bot = NS(local_mode=True, base_url='http://127.0.0.1:8081/botTEST', send_video=AsyncMock(side_effect=send_video))
        with self.transport(lambda request: httpx.Response(200, content=b'mp4')), \
                patch.object(dl, 'USE_LOCAL_API', True), patch.object(dl, '_validate_post_video'), \
                patch.object(dl, 'send_with_retry', side_effect=self.send), patch.object(fastpath, 'set_cached'):
            await dl._send_post_media(NS(bot=bot), 1, NS(delete=AsyncMock()), 'video', URL,
                                      [social.PostMedia('video', IG + '1.mp4')], Mock())
        bot.send_video.assert_awaited_once()
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

    async def test_remote_server_uses_multipart_and_local_rejection_falls_back(self):
        for host, errors, expected in (('api.example.org', [], 1),
                                        ('localhost', [BadRequest('file unavailable')], 2),
                                        ('localhost', [NetworkError('offline')], 1)):
            uploads = []
            async def send_photo(**kw):
                uploads.append(kw['photo'])
                if errors:
                    raise errors.pop(0)
                return NS(photo=[NS(file_id='photo')])
            bot = NS(local_mode=True, base_url=f'http://{host}:8081/botTEST',
                     send_photo=AsyncMock(side_effect=send_photo))
            with self.subTest(host=host, expected=expected), \
                    self.transport(lambda request: httpx.Response(200, content=image_blob())), \
                    patch.object(dl, 'USE_LOCAL_API', True), \
                    patch.object(dl, 'send_with_retry', side_effect=self.send), \
                    patch.object(dl, 'edit_status', AsyncMock()), patch.object(fastpath, 'set_cached'):
                await dl._send_post_media(NS(bot=bot), 1, NS(delete=AsyncMock()), 'Post', URL,
                                          [social.PostMedia('photo', IG + '1.jpg')], Mock())
            self.assertEqual(len(uploads), expected)
            if host == 'api.example.org' or expected == 2:
                self.assertIsInstance(uploads[-1], InputFile)
                self.assertTrue(uploads[-1].input_file_content.closed)

    async def test_local_mixed_album_uses_file_uris_in_order(self):
        bot = NS(local_mode=True, base_url='http://[::1]:8081/botTEST',
                 send_media_group=AsyncMock(return_value=[NS(photo=[NS(file_id='photo')]), NS(video=NS(file_id='video'))]))
        with self.transport(lambda request: httpx.Response(200, content=image_blob())), \
                patch.object(dl, 'USE_LOCAL_API', True), patch.object(dl, '_validate_post_video'), \
                patch.object(dl, 'send_with_retry', side_effect=self.send), patch.object(fastpath, 'set_cached'):
            await dl._send_post_media(NS(bot=bot), 1, NS(delete=AsyncMock()), 'Post', URL,
                                      [social.PostMedia('photo', IG + '1.jpg'), social.PostMedia('video', IG + '2.mp4')], Mock())
        media = bot.send_media_group.call_args.kwargs['media']
        self.assertEqual([item.type for item in media], ['photo', 'video'])
        self.assertTrue(all(item.media.startswith('file://') for item in media))

    async def test_eleven_mixed_items_split_at_ten_and_preserve_order(self):
        items = [social.PostMedia('photo' if i % 2 == 0 else 'video', IG + str(i)) for i in range(11)]
        first = [NS(photo=[NS(file_id=str(i))]) if i % 2 == 0 else NS(video=NS(file_id=str(i))) for i in range(10)]
        bot = NS(send_media_group=AsyncMock(return_value=first),
                 send_photo=AsyncMock(return_value=NS(photo=[NS(file_id='10')])))
        status, stop = NS(delete=AsyncMock()), Mock()
        with self.transport(lambda request: httpx.Response(200, content=image_blob())), \
                patch.object(dl, '_validate_post_video'), \
                patch.object(dl, 'send_with_retry', side_effect=self.send), \
                patch.object(fastpath, 'set_cached') as cache:
            self.assertTrue(await dl._send_post_media(NS(bot=bot), 1, status, 'Post', URL, items, stop))
        media = bot.send_media_group.call_args.kwargs['media']
        self.assertEqual([m.type for m in media], [m.kind for m in items[:10]])
        self.assertTrue(all(m.media.input_file_content.closed for m in media))
        bot.send_photo.assert_awaited_once()
        cache.assert_called_once_with(URL, [[m.kind, str(i)] for i, m in enumerate(items)], 'media_album', title='Álbum de fotos e vídeos')
        stop.assert_called_once()
        status.delete.assert_awaited_once()

    async def test_partial_album_warns_and_is_never_cached(self):
        bot = NS(send_photo=AsyncMock(return_value=NS(photo=[NS(file_id='one')])))
        items = [social.PostMedia('photo', IG + '1.jpg'), social.PostMedia('video', '')]
        status = NS(delete=AsyncMock())
        with self.transport(lambda request: httpx.Response(200, content=image_blob())), \
                patch.object(dl, 'send_with_retry', side_effect=self.send), \
                patch.object(dl, 'edit_status', AsyncMock()) as edit, \
                patch.object(fastpath, 'set_cached') as cache:
            self.assertTrue(await dl._send_post_media(NS(bot=bot), 1, status, 'Post', URL, items, Mock()))
        self.assertIn('1 de 2', edit.call_args.args[1])
        cache.assert_not_called()
        status.delete.assert_not_awaited()

    async def test_media_redirect_cannot_read_local_network(self):
        seen = []
        def respond(request):
            seen.append(request.url.host)
            return httpx.Response(302, headers={'location': 'http://127.0.0.1/private'})
        with self.transport(respond), tempfile.TemporaryDirectory() as td:
            async with Client(transport=httpx.MockTransport(respond)) as client:
                with self.assertRaises(ValueError):
                    await dl._download_post_item(client, social.PostMedia('photo', IG + '1.jpg'), URL,
                                                 str(Path(td, 'photo.jpg')))
        self.assertEqual(seen, ['scontent.cdninstagram.com'])

    async def test_size_limit_rejects_video_without_upload_or_compression(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.object(dl, 'MAX_UPLOAD_MB', 1), \
                patch.object(dl, '_comprimir', AsyncMock()) as compress:
            async with Client(transport=httpx.MockTransport(lambda request: httpx.Response(
                    200, content=b'fake', headers={'content-length': str(2 * 1024 * 1024)}))) as client:
                with self.assertRaisesRegex(ValueError, 'limite'):
                    await dl._download_post_item(client, social.PostMedia('video', IG + '1.mp4'), URL,
                                                 str(Path(td, 'video.mp4')))
            compress.assert_not_awaited()

    async def test_all_downloads_fail_allows_fallback_without_stopping_action(self):
        stop = Mock()
        with self.transport(lambda request: httpx.Response(403)):
            self.assertFalse(await dl._send_post_media(NS(), 1, NS(), 'Post', URL,
                                                       [social.PostMedia('photo', IG + '1.jpg')], stop))
        stop.assert_not_called()

    async def test_native_success_bypasses_video_extraction(self):
        with patch.object(dl, 'fetch_post_media', AsyncMock(return_value=[social.PostMedia('photo', IG + '1.jpg')])), \
                patch.object(dl, '_send_post_media', AsyncMock(return_value=True)) as send, \
                patch.object(dl, '_extract_info_async', AsyncMock()) as extract:
            await dl._process_download(NS(effective_chat=NS(id=1)), NS(), URL, NS(), 'video', '720', 'Post', Mock())
        send.assert_awaited_once()
        extract.assert_not_awaited()

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg indisponível')
    async def test_real_mp4_keeps_original_bytes_and_rejects_html(self):
        with tempfile.TemporaryDirectory() as td:
            source = str(Path(td, 'source.mp4'))
            await dl._run_ffmpeg(['ffmpeg', '-nostdin', '-y', '-v', 'error', '-f', 'lavfi',
                                  '-i', 'color=c=red:s=32x32:d=0.1', '-c:v', 'libx264', source], timeout=15)
            original = Path(source).read_bytes()
            async with Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=original))) as client:
                output = str(Path(td, 'output.mp4'))
                await dl._download_post_item(client, social.PostMedia('video', IG + '1.mp4'), URL, output)
                self.assertEqual(Path(output).read_bytes(), original)
            Path(output).write_text('<html>login</html>')
            with self.assertRaises(ValueError):
                dl._validate_post_video(output)


class NativeCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_photo_video_and_album_keep_author_without_old_timings(self):
        for kind, ids in (('photo', 'photo'), ('media_album', [['video', 'video']]),
                          ('photo_album', ['one', 'two'])):
            message = NS(caption='✅ Foto by criissrubia_\n⏱️ ⬇️ 0s', caption_entities=[], edit_caption=AsyncMock())
            msg = NS(chat_id=1, reply_photo=AsyncMock(return_value=message), reply_video=AsyncMock(return_value=message),
                     reply_media_group=AsyncMock(return_value=[message, NS()]))
            async def send(factory, *args):
                return await factory()
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td, \
                    patch.object(fastpath, 'DB_PATH', str(Path(td, 'cache.db'))), \
                    patch.object(dl, 'send_with_retry', side_effect=send):
                fastpath.set_cached(URL, ids, kind, title='Foto by criissrubia_')
                self.assertEqual(fastpath.get_cached_kind(URL, 'social_title'), 'Foto by criissrubia_')
                self.assertTrue(await fastpath.try_fast_send(msg, URL))
            if kind == 'photo_album':
                caption = msg.reply_media_group.call_args.kwargs['media'][0].caption
            else:
                method = msg.reply_photo if kind == 'photo' else msg.reply_video
                caption = method.call_args.kwargs['caption']
            self.assertEqual(caption, '✅ **Foto by criissrubia\\_**\n⏱️ ⬇️ 0s')
            self.assertIn(' • ⬆️ ', message.edit_caption.call_args.args[0])

    async def test_cache_io_does_not_block_the_event_loop(self):
        loop_thread = threading.get_ident()
        threads = []
        def get_cache(*args):
            threads.append(threading.get_ident())
            return None
        msg = NS(chat_id=1)
        with patch.object(fastpath, '_get_cached_many', side_effect=lambda keys: get_cache() or {}):
            self.assertFalse(await fastpath.try_fast_send(msg, URL))
        self.assertTrue(threads)
        self.assertTrue(all(thread != loop_thread for thread in threads))

    async def test_locked_cache_fails_quickly_instead_of_waiting_fifteen_seconds(self):
        with tempfile.TemporaryDirectory() as td, patch.object(fastpath, 'DB_PATH', str(Path(td, 'cache.db'))):
            fastpath.set_cached(URL, 'photo', 'photo')
            blocker = sqlite3.connect(fastpath.DB_PATH)
            try:
                blocker.execute('BEGIN EXCLUSIVE')
                start = time.monotonic()
                result = await asyncio.to_thread(fastpath.get_cached, URL)
                self.assertIn(result, (None, ('photo', 'photo')))
                self.assertLess(time.monotonic() - start, 2)
            finally:
                blocker.rollback()
                blocker.close()

    async def test_typed_album_cache_roundtrip_and_resend_order(self):
        items = [['photo', 'one'], ['video', 'two']]
        msg = NS(chat_id=1, reply_media_group=AsyncMock())
        async def send(factory, *args):
            return await factory()
        with tempfile.TemporaryDirectory() as td, patch.object(fastpath, 'DB_PATH', str(Path(td, 'cache.db'))), \
                patch.object(dl, 'send_with_retry', side_effect=send):
            fastpath.set_cached(URL, items, 'media_album', title='Álbum de fotos e vídeos')
            self.assertEqual(fastpath.get_cached_kind(URL, 'media_album'), items)
            self.assertTrue(await fastpath.try_fast_send(msg, URL))
        self.assertEqual([m.type for m in msg.reply_media_group.call_args.kwargs['media']], ['photo', 'video'])

    async def test_legacy_cache_without_author_metadata_is_reused(self):
        msg = NS(chat_id=1, reply_photo=AsyncMock(return_value=NS(caption=None)))
        async def send(factory, *args):
            return await factory()
        with tempfile.TemporaryDirectory() as td, patch.object(fastpath, 'DB_PATH', str(Path(td, 'cache.db'))), \
                patch.object(dl, 'send_with_retry', side_effect=send):
            fastpath.set_cached(URL, 'legacy-photo', 'photo')
            self.assertTrue(await fastpath.try_fast_send(msg, URL))
        msg.reply_photo.assert_awaited_once()
        self.assertIn('Foto', msg.reply_photo.call_args.kwargs['caption'])

    async def test_local_album_and_legacy_partial_video_cache_are_not_reused(self):
        with tempfile.TemporaryDirectory() as td, patch.object(fastpath, 'DB_PATH', str(Path(td, 'cache.db'))):
            with patch.object(fastpath, 'USE_LOCAL_API', True):
                fastpath.set_cached(URL, [['video', 'large']], 'media_album')
            with patch.object(fastpath, 'USE_LOCAL_API', False):
                self.assertIsNone(fastpath.get_cached_kind(URL, 'media_album'))
            old_key = json.dumps([URL, 'video', None, 'cloud-v1'])
            connection = fastpath._db()
            try:
                connection.execute('INSERT INTO cache VALUES (?, ?, ?, ?)', (old_key, 'partial', 'video', time.time()))
                connection.commit()
            finally:
                connection.close()
            self.assertIsNone(fastpath.get_cached_kind(URL, 'video'))


class SocialDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_is_not_retried(self):
        fetch = AsyncMock(side_effect=asyncio.TimeoutError)
        with patch.object(social, '_fetch_post_media', fetch):
            self.assertEqual(await social.fetch_post_media(URL), [])
        fetch.assert_awaited_once()

    async def test_transport_retry_shares_one_deadline(self):
        timeouts = []
        real_wait_for = asyncio.wait_for
        async def wait_for(coro, timeout):
            timeouts.append(timeout)
            return await real_wait_for(coro, timeout)
        fetch = AsyncMock(side_effect=[
            httpx.ConnectError('falha', request=httpx.Request('GET', URL)),
            [social.PostMedia('photo', IG + '1.jpg')]])
        with patch.object(social, '_fetch_post_media', fetch), \
                patch.object(social.asyncio, 'wait_for', wait_for), \
                patch.object(social.asyncio, 'sleep', AsyncMock()):
            self.assertEqual(await social.fetch_post_media(URL),
                             [social.PostMedia('photo', IG + '1.jpg')])
        self.assertEqual(len(timeouts), 2)
        self.assertLessEqual(timeouts[0], 30)
        self.assertLess(timeouts[1], timeouts[0])

    async def test_tiktok_empty_and_untrusted_images_are_filtered(self):
        def respond(request):
            return httpx.Response(200, json={'data': {
                'author': 'x',
                'images': ['', 'https://evil.example/1.jpg',
                           'https://p16.tiktokcdn.com/1.jpg', None],
                'play': 'https://tikwm.com/video.mp4'}})
        with patch.object(social, 'BrowserSession', None), patch.object(
                social.httpx, 'AsyncClient',
                side_effect=lambda **kw: Client(transport=httpx.MockTransport(respond), **kw)):
            media = await social.fetch_post_media('https://tiktok.com/@user/photo/123')
        self.assertEqual([m.url for m in media], ['https://p16.tiktokcdn.com/1.jpg'])

    async def test_browser_overflow_raising_in_transport_is_an_error(self):
        async def request(method, url, **kwargs):
            kwargs['content_callback'](b'x' * (4 * 1024 * 1024 + 1))
            raise OSError('aborted')
        with self.assertRaises(ValueError):
            await social._bounded_response(None, 'GET', URL, NS(request=AsyncMock(side_effect=request)))

    async def test_http_502_503_retry_once_within_deadline(self):
        for status, expected_calls in ((502, 2), (503, 2), (500, 1), (429, 1)):
            request = httpx.Request('GET', URL)
            error = httpx.HTTPStatusError(
                'erro', request=request,
                response=httpx.Response(status, request=request))
            fetch = AsyncMock(side_effect=[error, [social.PostMedia('photo', IG + '1.jpg')]])
            with self.subTest(status=status), \
                    patch.object(social, '_fetch_post_media', fetch), \
                    patch.object(social.asyncio, 'sleep', AsyncMock()):
                media = await social.fetch_post_media(URL)
            self.assertEqual(fetch.await_count, expected_calls)
            self.assertEqual([m.url for m in media],
                             [IG + '1.jpg'] if expected_calls == 2 else [])
        request = httpx.Request('GET', URL)
        error = httpx.HTTPStatusError(
            'erro', request=request, response=httpx.Response(503, request=request))
        fetch = AsyncMock(side_effect=[error, error, [social.PostMedia('photo', IG + '1.jpg')]])
        with patch.object(social, '_fetch_post_media', fetch), \
                patch.object(social.asyncio, 'sleep', AsyncMock()):
            self.assertEqual(await social.fetch_post_media(URL), [])
        self.assertEqual(fetch.await_count, 2)
