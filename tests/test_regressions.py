"""Regressões offline: nenhuma chamada real ao Telegram ou a sites."""
import asyncio
import concurrent.futures
import io
import os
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
from media import autodl, downloader as dl, fastpath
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
                    patch.object(rotina, "_DB_SCHEMA_READY", False):
                # Reset the process-wide initialization state for this isolated DB.
                rotina._DB_SCHEMA_READY = False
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
                rotina._DB_SCHEMA_READY = False


class YouTubeClientConfigurationTests(unittest.TestCase):
    def test_authenticated_youtube_uses_web_client(self):
        opts = {"cookiefile": "/tmp/cookies.txt", "extractor_args": {
            "youtube": {"player_client": ["android", "web", "mweb"]}}}
        self.assertIs(dl._configure_youtube_client(opts, "https://www.youtube.com/watch?v=abc"), opts)
        self.assertEqual(opts["extractor_args"]["youtube"]["player_client"], ["web"])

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


class FastPathTests(unittest.IsolatedAsyncioTestCase):
    def test_carousel_is_not_reduced_to_first_image(self):
        info = {"entries": [{"url": "https://cdn.example/a.jpg"},
                            {"url": "https://cdn.example/b.jpg"}]}
        with patch.object(fastpath.yt_dlp, "YoutubeDL") as ydl:
            ydl.return_value.__enter__.return_value.extract_info.return_value = info
            self.assertIsNone(fastpath._extract_direct_sync("https://instagram.com/p/test"))

    async def test_cooldown_also_applies_to_fast_path(self):
        msg = NS(text="https://www.tiktok.com/@user/video/1", reply_text=AsyncMock())
        update = NS(message=msg, effective_user=NS(id=77))
        with patch.object(autodl, "cooldown", {}), patch.object(autodl, "fast_inflight", set()), \
                patch.object(dl, "active_downloads", set()), \
                patch.object(fastpath, "try_fast_send", AsyncMock(return_value=True)) as send:
            await autodl.auto_dl(update, NS())
            await autodl.auto_dl(update, NS())
            self.assertEqual(send.await_count, 1)
            self.assertIn("Aguarde", msg.reply_text.call_args.args[0])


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
                    patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None: dict(extra or {})), \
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
        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None: dict(extra or {})), \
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

    async def test_instagram_never_receives_cookiefile_on_retry(self):
        extract = AsyncMock(side_effect=RuntimeError("extraction failed"))
        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None: {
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
        async def extract(url, opts, download):
            if not download:
                return {"title": "Test", "formats": [fmt("expired", 720)]}
            calls.append(dict(opts))
            if len(calls) == 1:
                raise RuntimeError("Requested format is not available")
            return {"title": "Test", "ext": "mp4"}
        with patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None: {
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


class BackupTests(unittest.TestCase):
    def test_wrong_schema_cannot_replace_existing_database(self):
        with tempfile.TemporaryDirectory() as td:
            source, target = str(Path(td, "wrong.db")), str(Path(td, "clima.db"))
            with closing(sqlite3.connect(source)) as conn, conn:
                conn.execute("CREATE TABLE unrelated (x)")
            with closing(sqlite3.connect(target)) as conn, conn:
                conn.execute("CREATE TABLE cfg (chat_id INTEGER PRIMARY KEY, cidade TEXT)")
                conn.execute("INSERT INTO cfg VALUES (1, 'Recife')")
            with self.assertRaises(ValueError):
                rotina._copiar_db(source, target, validar=True)
            with closing(sqlite3.connect(target)) as conn, conn:
                self.assertEqual(conn.execute("SELECT cidade FROM cfg").fetchone()[0], "Recife")

    def test_wal_is_included_in_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            source, target = str(Path(td, "clima.db")), str(Path(td, "snapshot.db"))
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
            await asyncio.wait_for(youtube.youtube_button_handler(update, context), 1)
            await asyncio.wait_for(entered.wait(), 1)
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
            await asyncio.wait_for(entered.wait(), 1)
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


class UpdateCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_update_retries_dependencies_even_if_git_is_current(self):
        status = NS(edit_text=AsyncMock(), chat_id=1, message_id=2)
        msg = NS(reply_text=AsyncMock(return_value=status))
        update = NS(effective_user=NS(id=1), message=msg)
        git = NS(returncode=0, communicate=AsyncMock(return_value=(b"Already up to date.", None)))
        pip = NS(returncode=0, communicate=AsyncMock(return_value=(b"", None)))
        with tempfile.TemporaryDirectory() as td, \
                patch.object(rotina, "BASE_ROT", td), \
                patch.object(rotina, "owner_id", return_value=1), \
                patch.object(rotina.asyncio, "create_subprocess_exec", AsyncMock(side_effect=[git, pip])) as spawn, \
                patch.object(rotina.asyncio, "sleep", AsyncMock()), \
                patch.object(rotina.os, "execv") as restart:
            await rotina.cmd_atualizar(update, NS())
        self.assertEqual(spawn.await_count, 2)
        restart.assert_called_once()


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
        for name in ("cmd_yt", "cmd_kang", "callback_kang", "kang_creation_reply", "cmd_gsm", "cmd_speed", "auto_dl", "cmd_clima", "cmd_logs", "cmd_pergunta", "cmd_atualizar", "cmd_restart", "cmd_restaurar", "cmd_backup", "gsm_callback", "youtube_button_handler", "cookies_doc_handler"):
            self.assertFalse(handlers[name].block, name)
        self.assertEqual(handlers["cmd_kang"].commands, frozenset(("kang",)))
        for extra in ("cmd_mypacks", "cmd_switch", "cmd_newpack"):
            self.assertNotIn(extra, handlers)
        self.assertEqual(handlers["cmd_pergunta"].commands, frozenset(("pergunta",)))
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
                await asyncio.wait_for(queue.join(), 2)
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
                await asyncio.wait_for(started.wait(), 2)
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
                async def extract(url, opts, download):
                    info = {"title": "sample", "ext": ext, "formats": [fmt("source", 720, ext=ext)]}
                    if download:
                        Path(opts["outtmpl"].replace("%(ext)s", ext)).write_bytes(b"media")
                    return info
                sent = NS(caption="ok", caption_entities=[], edit_caption=AsyncMock())
                bot = NS(send_document=AsyncMock(return_value=sent),
                         send_audio=AsyncMock(return_value=sent),
                         send_video=AsyncMock(return_value=sent))
                with patch.object(dl, "_extract_info_async", side_effect=extract), \
                        patch.object(dl, "base_ydl_opts", side_effect=lambda extra=None: dict(extra or {})), \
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


if __name__ == "__main__":
    unittest.main()
