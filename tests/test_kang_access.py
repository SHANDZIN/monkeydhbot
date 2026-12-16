"""Autorização de packs em banco temporário e Telegram simulado."""
import asyncio
import importlib.util
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest, NetworkError

from media import kang


class KangAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db_patch = patch.object(kang, "DB_PATH", str(Path(self.tmp.name, "kang.db")))
        db_patch.start()
        self.addCleanup(db_patch.stop)
        pending_patch = patch.object(kang, "pending_kang", {})
        pending_patch.start()
        self.addCleanup(pending_patch.stop)
        for attr, value in (("_KANG_COOLDOWN_SECONDS", 0), ("_user_preparing", {}),
                            ("_user_last_prep", {}), ("_pending_retry", {}), ("_sync_vazio", {}),
                            ("_ultimo_painel", {}), ("_packs_orfaos", {}),
                            ("_pack_locks", {})):
            state_patch = patch.object(kang, attr, value)
            state_patch.start()
            self.addCleanup(state_patch.stop)
        kang.init_db()
        self.me = NS(username="testbot")
        self.owner = NS(id=10, username="dono", first_name="Dono")
        self.other = NS(id=20, username="visitante", first_name="Visitante")
        self.pack = "a_dono_by_testbot"
        self.sticker = NS(is_video=False, is_animated=False, file_unique_id="sticker")
        self.bot = NS(
            get_me=AsyncMock(return_value=self.me),
            get_sticker_set=AsyncMock(return_value=NS(stickers=[self.sticker])),
            add_sticker_to_set=AsyncMock(),
            create_new_sticker_set=AsyncMock())

    def seed_old(self, uid, name):
        with closing(sqlite3.connect(kang.DB_PATH)) as conn, conn:
            conn.execute("INSERT INTO packs VALUES (?, 'static', ?, 1, 0)", (uid, name))

    def menu(self, caller, pending_uid, name=None):
        query = NS(data="kg_0", from_user=caller,
                   message=NS(chat=NS(id=-100), message_id=5, delete=AsyncMock()),
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        kang._remember_pending(-100, 5, {
            "user_id": pending_uid, "packs": [(name or self.pack, 1)], "src": None,
            "data": b"sticker", "filename": "sticker.webp", "pack_type": "static",
            "emoji": "😄"})
        return NS(callback_query=query), query

    def test_migration_does_not_trust_old_username_or_foreign_associations(self):
        self.seed_old(10, self.pack)
        self.seed_old(20, self.pack)
        self.seed_old(10, "a_10_by_testbot")
        self.seed_old(20, "a_10_by_testbot")
        kang.init_db()
        kang.init_db()
        self.assertEqual(kang.list_packs(10), [("static", "a_10_by_testbot", 1)])
        self.assertEqual(kang.list_packs(20), [])
        self.assertFalse(kang._owns_pack(10, self.pack))
        self.assertTrue(kang._owns_pack(10, "a_10_by_testbot"))
        with closing(sqlite3.connect(kang.DB_PATH)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM packs").fetchone()[0], 4)

    def test_verified_owner_is_unique_and_old_poisoned_rows_are_hidden(self):
        self.seed_old(20, self.pack)
        kang._register_owned_pack(10, "static", self.pack, 2)
        self.assertEqual(kang.list_packs(20), [])
        self.assertIsNone(kang.get_active_pack(20, "static"))
        with self.assertRaises(PermissionError):
            kang._register_owned_pack(20, "static", self.pack.upper(), 3)
        with self.assertRaises(PermissionError):
            kang.save_pack(20, "static", self.pack, 3)
        self.assertEqual(kang.get_active_pack(10, "static"), (self.pack, 2))

    async def test_source_pack_is_never_offered_as_destination_to_another_user(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        self.seed_old(20, self.pack)
        async def get(name):
            if name == self.pack:
                return NS(stickers=[self.sticker])
            raise BadRequest("Stickerset_invalid")
        self.bot.get_sticker_set.side_effect = get
        result = await kang._sync_user_packs(self.bot, self.other, self.me, "static", self.pack)
        self.assertEqual(result, [])
        self.assertNotIn(self.pack, [c.args[0] for c in self.bot.get_sticker_set.call_args_list])
        self.bot.add_sticker_to_set.assert_not_awaited()

    async def test_other_user_receives_only_their_own_pack(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        mine = "a_visitante_by_testbot"
        kang._register_owned_pack(20, "static", mine, 1)
        result = await kang._sync_user_packs(self.bot, self.other, self.me, "static", self.pack)
        self.assertEqual(result, [(mine, 1)])
        self.bot.get_sticker_set.assert_awaited_once_with(mine)

    async def test_foreign_click_cannot_consume_or_modify_owners_panel(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        update, query = self.menu(self.other, 10)
        await kang.callback_kang(update, NS(bot=self.bot))
        self.assertIn((-100, 5), kang.pending_kang)
        self.assertTrue(query.answer.call_args.kwargs["show_alert"])
        query.edit_message_text.assert_not_awaited()
        self.bot.get_me.assert_not_awaited()
        self.bot.add_sticker_to_set.assert_not_awaited()

    async def test_old_panel_containing_foreign_pack_cannot_save_or_expose_pack_link(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        update, query = self.menu(self.other, 20)
        await kang.callback_kang(update, NS(bot=self.bot))
        self.assertNotIn((-100, 5), kang.pending_kang)
        self.bot.get_me.assert_not_awaited()
        self.bot.get_sticker_set.assert_not_awaited()
        self.bot.add_sticker_to_set.assert_not_awaited()
        self.assertNotIn(self.pack, str(query.edit_message_text.call_args))

    async def test_lower_level_add_refuses_foreign_pack_even_if_telegram_would_accept_it(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        with self.assertRaises(PermissionError):
            await kang._save_prepared(self.bot, self.other, self.pack,
                                      {"pack_type": "static", "file_id": "file", "emoji": "😄"})
        self.bot.get_sticker_set.assert_not_awaited()
        self.bot.add_sticker_to_set.assert_not_awaited()

    async def test_owner_can_still_add_to_verified_pack(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        update, query = self.menu(self.owner, 10)
        await kang.callback_kang(update, NS(bot=self.bot))
        self.bot.add_sticker_to_set.assert_awaited_once()
        self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["user_id"], 10)
        self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["name"], self.pack)
        self.assertIn("sucesso", query.edit_message_text.call_args.args[0])

    async def test_new_pack_is_bound_only_after_successful_creation(self):
        self.bot.get_sticker_set.side_effect = BadRequest("Stickerset_invalid")
        name = await kang._create_new(
            self.bot, self.other, self.me, "static", "😄", lambda emoji: self.sticker)
        self.assertTrue(kang._owns_pack(20, name))
        self.assertFalse(kang._owns_pack(10, name))
        self.bot.create_new_sticker_set.assert_awaited_once()

    async def test_failed_creation_does_not_grant_ownership(self):
        self.bot.get_sticker_set.side_effect = BadRequest("Stickerset_invalid")
        self.bot.create_new_sticker_set.side_effect = BadRequest("forbidden")
        with self.assertRaises(BadRequest):
            await kang._create_new(
                self.bot, self.other, self.me, "static", "😄", lambda emoji: self.sticker)
        self.assertEqual(kang.list_packs(20), [])

    async def test_reassigned_username_does_not_adopt_existing_pack(self):
        self.other.username = "dono"
        async def get(name):
            if name == self.pack:
                return NS(stickers=[self.sticker])
            raise BadRequest("Stickerset_invalid")
        self.bot.get_sticker_set.side_effect = get
        name = await kang._create_new(
            self.bot, self.other, self.me, "static", "😄", lambda emoji: self.sticker)
        self.assertNotEqual(name, self.pack)
        self.assertTrue(kang._owns_pack(20, name))
        self.bot.add_sticker_to_set.assert_not_awaited()

    async def test_only_admin_can_confirm_legacy_pack_ownership(self):
        for admin, caller, sender_chat in ((10, self.other, None), (0, self.owner, None),
                                           (10, self.owner, NS(id=-100))):
            with self.subTest(admin=admin, caller=caller.id, anonymous=bool(sender_chat)), \
                    patch.object(kang, "owner_id", return_value=admin):
                msg = NS(from_user=caller, sender_chat=sender_chat, reply_text=AsyncMock())
                await kang.cmd_kang(NS(message=msg), NS(
                    bot=self.bot, args=["vincular", self.pack, "20"]))
        self.bot.get_me.assert_not_awaited()
        self.assertFalse(kang._owns_pack(20, self.pack))

    async def test_admin_can_restore_own_pack_and_cannot_overwrite_owner(self):
        msg = NS(from_user=self.owner, sender_chat=None, reply_text=AsyncMock())
        with patch.object(kang, "owner_id", return_value=10):
            await kang.cmd_kang(NS(message=msg), NS(bot=self.bot, args=["vincular", self.pack]))
            self.assertTrue(kang._owns_pack(10, self.pack))
            await kang.cmd_kang(NS(message=msg), NS(bot=self.bot, args=["vincular", self.pack, "20"]))
            self.assertIn("outro usuário", msg.reply_text.call_args.args[0])
        self.assertFalse(kang._owns_pack(20, self.pack))

    async def test_numeric_legacy_pack_recovery_stays_with_original_user_id(self):
        name = "a_20_by_testbot"
        async def get(candidate):
            if candidate == name:
                return NS(stickers=[self.sticker])
            raise BadRequest("Stickerset_invalid")
        self.bot.get_sticker_set.side_effect = get
        result = await kang._sync_user_packs(self.bot, self.other, self.me, "static")
        self.assertEqual(result, [(name, 1)])
        self.assertTrue(kang._owns_pack(20, name))

    async def test_admin_can_restore_pack_by_reply_or_full_link(self):
        for kind, video in (("static", False), ("video", True)):
            name = ("v" if video else "a") + "_antigo_by_testbot"
            self.bot.get_sticker_set.return_value = NS(stickers=[
                NS(is_video=video, is_animated=False)])
            for args in (["vincular"], ["vincular", f"https://t.me/addstickers/{name}"]):
                with self.subTest(kind=kind, args=args), patch.object(kang, "owner_id", return_value=10):
                    msg = NS(from_user=self.owner, sender_chat=None, reply_text=AsyncMock(),
                             reply_to_message=NS(sticker=NS(set_name=name)))
                    await kang.cmd_kang(NS(message=msg), NS(bot=self.bot, args=args))
                    self.assertTrue(kang._owns_pack(10, name))
                    self.assertIn((kind, name, 1), kang.list_packs(10))
        self.assertEqual(kang.list_packs(20), [])

    async def test_non_admin_reply_cannot_adopt_source_pack(self):
        msg = NS(from_user=self.other, sender_chat=None, reply_text=AsyncMock(),
                 reply_to_message=NS(sticker=NS(set_name=self.pack)))
        with patch.object(kang, "owner_id", return_value=10):
            await kang.cmd_kang(NS(message=msg), NS(bot=self.bot, args=["vincular"]))
        self.bot.get_sticker_set.assert_not_awaited()
        self.assertFalse(kang._owns_pack(20, self.pack))

    async def test_binding_without_pack_gives_help_and_does_not_modify_registry(self):
        msg = NS(from_user=self.owner, sender_chat=None, reply_text=AsyncMock(), reply_to_message=None)
        with patch.object(kang, "owner_id", return_value=10):
            await kang.cmd_kang(NS(message=msg), NS(bot=self.bot, args=["vincular"]))
        self.assertIn("Responda", msg.reply_text.call_args.args[0])
        self.bot.get_me.assert_not_awaited()
        self.assertEqual(kang.list_packs(10), [])

    async def test_network_failure_does_not_hide_or_delete_verified_packs(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        self.bot.get_sticker_set.side_effect = NetworkError("httpx.ReadError:")
        with self.assertRaises(NetworkError), patch.object(kang.asyncio, "sleep", AsyncMock()):
            await kang._sync_user_packs(self.bot, self.owner, self.me, "static")
        self.assertEqual(self.bot.get_sticker_set.await_count, 3)
        self.assertTrue(all(c.args[0] == self.pack for c in self.bot.get_sticker_set.call_args_list))
        self.assertEqual(kang.list_packs(10), [("static", self.pack, 1)])

    async def test_network_failure_during_legacy_probes_is_not_an_empty_pack_list(self):
        self.bot.get_sticker_set.side_effect = NetworkError("httpx.ReadError:")
        with self.assertRaises(NetworkError), patch.object(kang.asyncio, "sleep", AsyncMock()):
            await kang._sync_user_packs(self.bot, self.owner, self.me, "video")

    async def test_empty_network_error_retries_but_invalid_pack_does_not(self):
        for error, expected in ((NetworkError("httpx.ReadError:"), 2), (BadRequest("STICKERSET_INVALID"), 1)):
            action = AsyncMock(side_effect=[error, "ok"])
            with self.subTest(error=type(error).__name__), patch.object(kang.asyncio, "sleep", AsyncMock()):
                if expected == 2:
                    self.assertEqual(await kang._com_retry(action), "ok")
                else:
                    with self.assertRaises(BadRequest):
                        await kang._com_retry(action)
            self.assertEqual(action.await_count, expected)

    async def test_failed_pack_lookup_does_not_offer_new_pack_or_claim_no_packs(self):
        for error in (NetworkError("httpx.ReadError:"), sqlite3.OperationalError("locked")):
            status = NS(edit_text=AsyncMock(), chat_id=1, message_id=2)
            sticker = NS(file_id="file", emoji="😄", set_name=self.pack,
                         file_unique_id="unique", is_animated=False, is_video=False)
            msg = NS(from_user=self.owner, reply_to_message=NS(sticker=sticker),
                     reply_text=AsyncMock(return_value=status))
            self.bot.get_file = AsyncMock(return_value=NS(download_to_memory=AsyncMock()))
            with self.subTest(error=type(error).__name__), \
                    patch.object(kang, "resize_static", return_value=b"sticker"), \
                    patch.object(kang, "_sync_user_packs", AsyncMock(side_effect=error)):
                await kang.cmd_kang(NS(message=msg), NS(bot=self.bot, args=[]))
            self.assertIn("Não consegui consultar", status.edit_text.call_args.args[0])
            self.assertNotIn("Não achei", status.edit_text.call_args.args[0])
            self.assertNotIn("reply_markup", status.edit_text.call_args.kwargs)
            self.assertEqual(kang.pending_kang, {})
            self.bot.create_new_sticker_set.assert_not_awaited()


class KangHardeningAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for attr, value in (("DB_PATH", str(Path(self.tmp.name, "kang.db"))),
                            ("pending_kang", {}), ("_KANG_COOLDOWN_SECONDS", 0),
                            ("_user_preparing", {}), ("_user_last_prep", {}),
                            ("_pending_retry", {}), ("_sync_vazio", {}),
                            ("_ultimo_painel", {}), ("_packs_orfaos", {}), ("_pack_locks", {})):
            state_patch = patch.object(kang, attr, value)
            state_patch.start()
            self.addCleanup(state_patch.stop)
        kang.init_db()
        self.user = NS(id=10, username="dono", first_name="Dono")
        self.me = NS(username="testbot")
        self.pack = "a_10_by_testbot"
        self.bot = NS(get_me=AsyncMock(return_value=self.me),
                      get_sticker_set=AsyncMock(), add_sticker_to_set=AsyncMock(),
                      create_new_sticker_set=AsyncMock())

    def test_import_does_not_open_database_and_first_use_initializes(self):
        spec = importlib.util.spec_from_file_location("kang_lazy_probe", kang.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch("sqlite3.connect", side_effect=AssertionError("banco aberto no import")):
            spec.loader.exec_module(module)
        module.DB_PATH = str(Path(self.tmp.name, "lazy.db"))
        self.assertEqual(module.list_packs(10), [])
        self.assertTrue(Path(module.DB_PATH).exists())

    async def test_sync_same_pack_two_types_updates_both(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        kang._register_owned_pack(10, "video", self.pack, 2)
        stickers = [NS(is_video=False, is_animated=False, file_unique_id=str(i))
                    for i in range(3)]
        self.bot.get_sticker_set.return_value = NS(
            title="Pack", sticker_type="regular", stickers=stickers)
        result = await kang._sync_user_packs(self.bot, self.user, self.me)
        self.assertEqual(result, [(self.pack, 3)])
        self.assertEqual(kang.list_packs(10),
                         [("static", self.pack, 3), ("video", self.pack, 3)])

    async def test_updated_title_is_not_overwritten_by_old_title(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        kang._remember_title(self.pack, "Antigo")
        old = NS(title="Antigo", sticker_type="regular",
                 stickers=[NS(file_unique_id="old")])
        new = NS(title="Novo", sticker_type="regular",
                 stickers=[NS(file_unique_id="old"), NS(file_unique_id="new")])
        self.bot.get_sticker_set.side_effect = [old, new]
        await kang._save_prepared(self.bot, self.user, self.pack,
                                  {"pack_type": "static", "file_id": "file",
                                   "fid": "new", "emoji": "😄"})
        self.assertEqual(kang._pack_title(self.pack), "Novo")

    async def test_ambiguous_add_rechecks_pack_before_retrying(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        for payload, unique in (
                ({"pack_type": "static", "file_id": "file", "fid": "unique",
                  "emoji": "😄"}, "unique"),
                ({"pack_type": "static", "data": b"sticker",
                  "filename": "sticker.webp", "emoji": "😄"}, "uploaded")):
            remote = [NS(file_unique_id="old")]
            async def get(name, remote=remote):
                return NS(title="Pack", sticker_type="regular", stickers=list(remote))
            async def add(remote=remote, unique=unique, **kw):
                remote.append(NS(file_unique_id=unique))
                raise NetworkError("httpx.ReadError:")
            self.bot.get_sticker_set.side_effect = get
            self.bot.add_sticker_to_set = AsyncMock(side_effect=add)
            with self.subTest(unique=unique):
                await kang._save_prepared(self.bot, self.user, self.pack, payload)
                self.bot.add_sticker_to_set.assert_awaited_once()
                self.assertEqual(len(remote), 2)

    async def test_ambiguous_add_retries_only_when_sticker_is_absent(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        remote = [NS(file_unique_id="old")]
        async def get(name):
            return NS(title="Pack", sticker_type="regular", stickers=list(remote))
        calls = [0]
        async def add(**kw):
            calls[0] += 1
            if calls[0] == 1:
                raise NetworkError("httpx.ReadError:")
            remote.append(NS(file_unique_id="unique"))
        self.bot.get_sticker_set.side_effect = get
        self.bot.add_sticker_to_set = AsyncMock(side_effect=add)
        with patch.object(kang.asyncio, "sleep", AsyncMock()):
            await kang._save_prepared(
                self.bot, self.user, self.pack,
                {"pack_type": "static", "file_id": "file", "fid": "unique",
                 "emoji": "😄"})
        self.assertEqual(self.bot.add_sticker_to_set.await_count, 2)
        self.assertEqual(len(remote), 2)

    async def test_parallel_saves_same_pack_do_not_duplicate(self):
        kang._register_owned_pack(10, "static", self.pack, 1)
        remote = [NS(file_unique_id="old")]
        entrou = asyncio.Event()
        liberar = asyncio.Event()
        async def get(name):
            return NS(title="Pack", sticker_type="regular", stickers=list(remote))
        async def add(**kw):
            entrou.set()
            await liberar.wait()
            remote.append(NS(file_unique_id="unique"))
        self.bot.get_sticker_set.side_effect = get
        self.bot.add_sticker_to_set = AsyncMock(side_effect=add)
        payload = {"pack_type": "static", "file_id": "file", "fid": "unique",
                   "emoji": "😄"}
        tarefas = [asyncio.create_task(
            kang._save_prepared(self.bot, self.user, self.pack, dict(payload)))
            for _ in range(2)]
        try:
            await asyncio.wait_for(entrou.wait(), 10)
            for _ in range(1000):
                entrada = kang._pack_locks.get(self.pack.lower())
                if entrada is not None and entrada["users"] == 2:
                    break
                await asyncio.sleep(0)
            self.assertEqual(kang._pack_locks[self.pack.lower()]["users"], 2)
            self.bot.add_sticker_to_set.assert_awaited_once()
        finally:
            liberar.set()
        results = await asyncio.wait_for(asyncio.gather(*tarefas), 10)
        self.bot.add_sticker_to_set.assert_awaited_once()
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(kang._pack_locks, {})


class KangDuranteRestoreTests(unittest.TestCase):
    def setUp(self):
        import utils
        self.utils = utils
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(kang, "DB_PATH", str(Path(self.tmp.name, "kang.db")))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(utils.marcar_restore, False)
        kang.init_db()
        kang._register_owned_pack(10, "static", "a_dono_by_testbot", 1)

    def test_escritas_puladas_com_restore_ativo(self):
        self.utils.marcar_restore(True)
        kang.save_pack(10, "static", "a_dono_by_testbot", 99)
        kang.set_default_pack(10, "a_dono_by_testbot")
        kang._remember_title("a_dono_by_testbot", "Titulo")
        kang.del_pack(10, "static", "a_dono_by_testbot")
        with self.assertRaises(RuntimeError):
            kang._register_owned_pack(10, "video", "v_dono_by_testbot", 1)
        self.utils.marcar_restore(False)
        self.assertEqual(kang.get_active_pack(10, "static"),
                         ("a_dono_by_testbot", 1))
        self.assertIsNone(kang.get_default_pack(10))
        kang.save_pack(10, "static", "a_dono_by_testbot", 5)
        self.assertEqual(kang.get_active_pack(10, "static"),
                         ("a_dono_by_testbot", 5))
