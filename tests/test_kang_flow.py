"""Fluxo do /kang com Telegram simulado e banco isolado."""
import asyncio
import io
import json
import os
import random
import sqlite3
import subprocess
import threading
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image
from telegram.error import BadRequest, NetworkError, RetryAfter
from tests.test_kang_access import kang


def fake_file(raw, file_size=None):
    async def download(out):
        for start in range(0, len(raw), 8192):
            out.write(raw[start:start + 8192])
    return NS(file_size=file_size, download_to_memory=AsyncMock(side_effect=download),
              download_as_bytearray=AsyncMock(side_effect=AssertionError("bytes")),
              download_to_drive=AsyncMock(side_effect=AssertionError("drive")))


class KangFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for attr, value in (("DB_PATH", str(Path(self.tmp.name, "kang.db"))),
                            ("pending_kang", {}), ("pending_creation", {}),
                            ("_KANG_COOLDOWN_SECONDS", 0), ("_user_preparing", {}),
                            ("_user_last_prep", {}), ("_pending_retry", {}), ("_sync_vazio", {}),
                            ("_ultimo_painel", {}), ("_packs_orfaos", {}),
                            ("_pack_locks", {})):
            p = patch.object(kang, attr, value)
            p.start()
            self.addCleanup(p.stop)
        kang.init_db()
        self.user = NS(id=10, username=None, first_name="Meu nome")
        self.other = NS(id=20, username="visitante", first_name="Visitante")
        self.me = NS(username="testbot")
        self.remote = {}
        self.messages = []
        self.sequence = 100

        async def get(name):
            if name not in self.remote:
                raise BadRequest("STICKERSET_INVALID")
            return self.remote[name]

        async def create(**kw):
            if kw["name"] in self.remote:
                raise BadRequest("STICKERSET_NAME_OCCUPIED")
            sticker = kw["stickers"][0]
            fid = sticker.sticker if isinstance(sticker.sticker, str) else "uploaded"
            self.remote[kw["name"]] = NS(title=kw["title"], sticker_type="regular", stickers=[
                NS(is_animated=sticker.format == "animated", is_video=sticker.format == "video",
                   file_unique_id=fid + "-unique")])

        async def add(**kw):
            sticker = kw["sticker"]
            fid = sticker.sticker if isinstance(sticker.sticker, str) else "uploaded"
            if any(s.file_unique_id == fid + "-unique" for s in self.remote[kw["name"]].stickers):
                return True
            self.remote[kw["name"]].stickers.append(NS(
                is_animated=sticker.format == "animated", is_video=sticker.format == "video",
                file_unique_id=fid + "-unique"))

        self.bot = NS(get_me=AsyncMock(return_value=self.me),
                      get_sticker_set=AsyncMock(side_effect=get),
                      create_new_sticker_set=AsyncMock(side_effect=create),
                      add_sticker_to_set=AsyncMock(side_effect=add), get_file=AsyncMock())

    def message(self, user=None, reply=None, text="", chat_type="private"):
        self.sequence += 1
        msg = NS(chat=NS(id=1, type=chat_type), chat_id=1, message_id=self.sequence,
                 from_user=user or self.user, sender_chat=None, reply_to_message=reply, text=text,
                 edit_text=AsyncMock(), delete=AsyncMock())
        async def send(*args, **kw):
            sent = self.message()
            sent.text = args[0] if args else kw.get("text", "")
            self.messages.append(sent)
            return sent
        msg.reply_text = AsyncMock(side_effect=send)
        return msg

    def source(self, kind="static", fid="source"):
        return NS(sticker=NS(file_id=fid, file_unique_id=fid + "-unique", emoji="🔥",
                             set_name="a_foreign_by_testbot", is_animated=kind == "animated",
                             is_video=kind == "video"))

    def seed(self, name="a_10_by_testbot", count=1, user=None, title="Meu pack"):
        user = user or self.user
        self.remote[name] = NS(title=title, sticker_type="regular", stickers=[
            NS(is_animated=False, is_video=False, file_unique_id=f"old-{i}") for i in range(count)])
        kang._register_owned_pack(user.id, "static", name, count)
        kang._remember_title(name, title)
        return name

    async def command(self, reply=None, args=(), user=None, chat_type="private"):
        msg = self.message(user=user, reply=reply, chat_type=chat_type)
        before = len(self.messages)
        await kang.cmd_kang(NS(message=msg), NS(bot=self.bot, args=list(args)))
        return self.messages[before]

    async def click(self, message, action, user=None):
        query = NS(message=message, data="kg_" + action, from_user=user or self.user,
                   answer=AsyncMock(), edit_message_text=message.edit_text)
        await kang.callback_kang(NS(callback_query=query), NS(bot=self.bot))
        return query

    async def answer(self, prompt, text, user=None):
        user = user or self.user
        msg = self.message(user=user, reply=prompt, text=text)
        await kang.kang_creation_reply(NS(effective_message=msg, effective_user=user), NS(bot=self.bot))
        return msg

    async def creation(self):
        self.seed()
        self.seed("a_0_10_by_testbot")
        panel = await self.command(self.source())
        await self.click(panel, "new")
        return self.messages[-1]

    async def test_first_kang_creates_pack_without_username_and_preserves_tgs(self):
        status = await self.command(self.source("animated"))
        self.bot.create_new_sticker_set.assert_awaited_once()
        kw = self.bot.create_new_sticker_set.call_args.kwargs
        self.assertEqual(kw["user_id"], 10)
        self.assertEqual(kw["name"], "a_10_by_testbot")
        self.assertEqual(kw["stickers"][0].format, "animated")
        self.assertEqual(kw["stickers"][0].sticker, "source")
        self.bot.get_file.assert_not_awaited()
        self.assertTrue(kang._owns_pack(10, kw["name"]))
        self.assertIn("sucesso", status.edit_text.call_args.args[0])

    async def test_single_pack_saves_directly_and_accepts_all_formats(self):
        name = self.seed()
        for kind in ("static", "video", "animated"):
            status = await self.command(self.source(kind, kind))
            self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["name"], name)
            self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["sticker"].format, kind)
            self.assertIn("sucesso", status.edit_text.call_args.args[0])
        self.assertEqual(len(self.remote[name].stickers), 4)
        self.assertEqual(len(kang.list_packs(10)), 1)
        self.assertEqual(kang.pending_kang, {})

    async def test_multiple_packs_show_choice_and_selected_pack_is_used(self):
        self.seed()
        second = self.seed("a_0_10_by_testbot", title="Segundo")
        panel = await self.command(self.source())
        payload = kang.pending_kang[(1, panel.message_id)]
        self.assertEqual(len(payload["packs"]), 2)
        self.bot.add_sticker_to_set.assert_not_awaited()
        index = next(i for i, (n, _c) in enumerate(payload["packs"]) if n == second)
        await self.click(panel, str(index))
        self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["name"], second)
        self.assertNotIn((1, panel.message_id), kang.pending_kang)

    async def test_default_survives_sync_and_counter_updates_and_saves_directly(self):
        self.seed()
        second = self.seed("a_0_10_by_testbot")
        kang.set_default_pack(10, second)
        kang.save_pack(10, "static", second, 2)
        kang._register_owned_pack(10, "static", second, 2)
        await self.command(self.source())
        self.assertEqual(kang.get_default_pack(10), second)
        self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["name"], second)
        self.assertEqual(kang.pending_kang, {})

    async def test_duplicate_is_not_added_or_counted_again(self):
        name = self.seed()
        self.remote[name].stickers[0].file_unique_id = "source-unique"
        status = await self.command(self.source())
        self.bot.add_sticker_to_set.assert_not_awaited()
        self.assertEqual(kang.list_packs(10)[0][2], 1)
        self.assertIn("já está", status.edit_text.call_args.args[0])

    async def test_full_pack_offers_creation_without_creating_it_automatically(self):
        self.seed(count=120)
        panel = await self.command(self.source())
        payload = kang.pending_kang[(1, panel.message_id)]
        self.assertTrue(payload["full"])
        self.assertIn("cheio", panel.edit_text.call_args.args[0])
        self.bot.create_new_sticker_set.assert_not_awaited()
        self.bot.add_sticker_to_set.assert_not_awaited()
        self.assertIn("kg_new", [b.callback_data for row in panel.edit_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row])

    async def test_full_default_can_save_in_another_selected_pack(self):
        full = self.seed(count=120)
        second = self.seed("a_0_10_by_testbot")
        kang.set_default_pack(10, full)
        panel = await self.command(self.source())
        packs = kang.pending_kang[(1, panel.message_id)]["packs"]
        index = next(i for i, (n, _c) in enumerate(packs) if n == second)
        await self.click(panel, str(index))
        self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["name"], second)
        self.assertEqual(kang.get_default_pack(10), full)

    async def test_title_and_emojis_are_collected_without_new_commands(self):
        title_prompt = await self.creation()
        await self.answer(title_prompt, "<Meu & Pack>")
        emoji_prompt = self.messages[-1]
        await self.answer(emoji_prompt, "🔥 👨‍👩‍👧‍👦")
        kw = self.bot.create_new_sticker_set.call_args.kwargs
        self.assertEqual(kw["title"], "<Meu & Pack>")
        self.assertEqual(list(kw["stickers"][0].emoji_list), ["🔥", "👨‍👩‍👧‍👦"])
        self.assertTrue(kang._owns_pack(10, kw["name"]))
        self.assertEqual(kang.pending_creation, {})
        await self.command()
        self.assertIn("&lt;Meu &amp; Pack&gt;", self.messages[-1].edit_text.call_args.args[0])

    async def test_emoji_skip_and_repeated_click_create_only_one_pack(self):
        title_prompt = await self.creation()
        await self.answer(title_prompt, "Novo")
        emoji_prompt = self.messages[-1]
        await asyncio.gather(self.click(emoji_prompt, "skip"), self.click(emoji_prompt, "skip"))
        self.bot.create_new_sticker_set.assert_awaited_once()
        self.assertEqual(list(self.bot.create_new_sticker_set.call_args.kwargs["stickers"][0].emoji_list), ["😄"])
        self.assertEqual(kang.pending_creation, {})

    async def test_cancel_creation_has_no_remote_or_database_effect(self):
        prompt = await self.creation()
        await self.answer(prompt, "cancelar")
        self.assertEqual(kang.pending_creation, {})
        self.bot.create_new_sticker_set.assert_not_awaited()
        self.assertEqual(len(kang.list_packs(10)), 2)

    async def test_invalid_title_and_non_emoji_answer_do_not_consume_creation(self):
        prompt = await self.creation()
        await self.answer(prompt, "x" * 65)
        self.assertEqual(kang.pending_creation[(1, 10)]["step"], "title")
        await self.answer(prompt, "Válido")
        emoji_prompt = self.messages[-1]
        await self.answer(emoji_prompt, "não é emoji")
        self.assertEqual(kang.pending_creation[(1, 10)]["step"], "emoji")
        self.bot.create_new_sticker_set.assert_not_awaited()

    async def test_other_users_replies_and_buttons_cannot_finish_creation(self):
        title_prompt = await self.creation()
        foreign = self.message(user=self.other, reply=title_prompt, text="Roubar")
        self.assertFalse(kang.KANG_CREATION_REPLIES.filter(foreign))
        await kang.kang_creation_reply(NS(effective_message=foreign, effective_user=self.other), NS(bot=self.bot))
        self.assertEqual(kang.pending_creation[(1, 10)]["step"], "title")
        await self.answer(title_prompt, "Meu")
        prompt = self.messages[-1]
        await self.click(prompt, "skip", self.other)
        self.bot.create_new_sticker_set.assert_not_awaited()
        self.assertIn((1, 10), kang.pending_creation)

    async def test_unrelated_reply_is_not_intercepted_and_expired_reply_cannot_create(self):
        title_prompt = await self.creation()
        msg = self.message(reply=self.message(), text="normal")
        self.assertFalse(kang.KANG_CREATION_REPLIES.filter(msg))
        kang.pending_creation[(1, 10)]["ts"] = time.time() - kang.MENU_TTL - 1
        await self.answer(title_prompt, "Tarde")
        self.assertEqual(kang.pending_creation, {})
        self.bot.create_new_sticker_set.assert_not_awaited()

    async def test_private_kang_lists_only_owned_packs_and_sets_and_clears_default(self):
        own = self.seed()
        foreign = self.seed("a_20_by_testbot", user=self.other, title="Secreto")
        with closing(sqlite3.connect(kang.DB_PATH)) as conn, conn:
            conn.execute("INSERT INTO packs VALUES (?, 'static', ?, 1, 0)", (10, foreign))
        panel = await self.command()
        self.assertNotIn("Secreto", panel.edit_text.call_args.args[0])
        await self.click(panel, "0")
        self.assertEqual(kang.get_default_pack(10), own)
        kang._ultimo_painel.clear()
        panel = await self.command()
        await self.click(panel, "none")
        self.assertIsNone(kang.get_default_pack(10))

    async def test_foreign_click_cannot_change_default_or_edit_panel(self):
        self.seed()
        panel = await self.command()
        before = panel.edit_text.await_count
        await self.click(panel, "0", self.other)
        self.assertIsNone(kang.get_default_pack(10))
        self.assertEqual(panel.edit_text.await_count, before)
        self.assertIn((1, panel.message_id), kang.pending_kang)

    def test_default_registration_cannot_target_other_users_pack(self):
        foreign = self.seed("a_20_by_testbot", user=self.other)
        with self.assertRaises(PermissionError):
            kang.set_default_pack(10, foreign)
        self.assertIsNone(kang.get_default_pack(10))

    async def test_full_pack_cannot_become_default(self):
        self.seed(count=120)
        panel = await self.command()
        buttons = [b.callback_data for row in
                   panel.edit_text.call_args.kwargs["reply_markup"].inline_keyboard
                   for b in row]
        self.assertIn("kg_0", buttons)
        await self.click(panel, "0")
        self.assertIsNone(kang.get_default_pack(10))
        self.assertIn("cheio", panel.edit_text.call_args.args[0])

    async def test_group_kang_without_media_points_to_private_without_listing_packs(self):
        self.seed(title="Meu pack privado")
        response = await self.command(chat_type="supergroup")
        self.assertNotIn("Meu pack privado", response.text)
        self.assertIn("privado", response.text)
        self.bot.get_sticker_set.assert_not_awaited()

    async def test_fast_repeated_selection_saves_only_once(self):
        self.seed()
        self.seed("a_0_10_by_testbot")
        panel = await self.command(self.source())
        await asyncio.gather(self.click(panel, "0"), self.click(panel, "0"))
        self.bot.add_sticker_to_set.assert_awaited_once()

    async def test_network_error_after_selection_preserves_pack_and_does_not_create_new(self):
        own = self.seed()
        self.seed("a_0_10_by_testbot")
        panel = await self.command(self.source())
        self.bot.get_sticker_set.side_effect = NetworkError("httpx.ReadError:")
        with patch.object(kang.asyncio, "sleep", AsyncMock()):
            await self.click(panel, "0")
        self.assertTrue(kang._owns_pack(10, own))
        self.bot.create_new_sticker_set.assert_not_awaited()
        self.bot.add_sticker_to_set.assert_not_awaited()
        self.assertIn("Telegram", panel.edit_text.call_args.args[0])

    async def test_tgs_document_uses_animated_format_and_oversized_tgs_is_rejected(self):
        self.seed()
        for raw, valid in ((b"tgs", True), (b"x" * (64 * 1024 + 1), False)):
            self.bot.get_file.return_value = fake_file(raw)
            reply = NS(document=NS(file_id="doc", file_name="a.tgs", mime_type="application/x-tgsticker"))
            before = self.bot.add_sticker_to_set.await_count
            status = await self.command(reply)
            if valid:
                self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["sticker"].format, "animated")
            else:
                self.assertEqual(self.bot.add_sticker_to_set.await_count, before)
                self.assertIn("64KB", status.edit_text.call_args.args[0])

    async def test_multiple_command_emojis_are_preserved(self):
        self.seed()
        await self.command(self.source(), args=["🔥", "👍🏽"])
        self.assertEqual(list(self.bot.add_sticker_to_set.call_args.kwargs["sticker"].emoji_list), ["🔥", "👍🏽"])

    async def test_pack_limit_prevents_creation_and_keeps_existing_packs(self):
        for index in range(kang.MAX_PACKS):
            self.seed(f"a_{index}_10_by_testbot")
        panel = await self.command(self.source())
        await self.click(panel, "new")
        self.assertEqual(kang.pending_creation, {})
        self.bot.create_new_sticker_set.assert_not_awaited()
        self.assertEqual(len(kang.list_packs(10)), kang.MAX_PACKS)

    async def test_legacy_packs_beyond_first_page_are_still_selectable(self):
        for index in range(kang.MAX_PACKS + 1):
            self.seed(f"a_{index}_10_by_testbot")
        panel = await self.command(self.source())
        packs = kang.pending_kang[(1, panel.message_id)]["packs"]
        await self.click(panel, "page_1")
        self.assertIn("kg_10", [b.callback_data for row in panel.edit_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row])
        await self.click(panel, "10")
        self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["name"], packs[10][0])

    async def test_emoji_rejection_uses_fallback_without_changing_ownership(self):
        own = self.seed()
        original = self.bot.add_sticker_to_set.side_effect
        async def add(**kw):
            if kw["sticker"].emoji_list[0] == "🔥":
                raise BadRequest("invalid sticker emojis")
            return await original(**kw)
        self.bot.add_sticker_to_set.side_effect = add
        await self.command(self.source())
        self.assertEqual(self.bot.add_sticker_to_set.await_count, 2)
        self.assertEqual(list(self.bot.add_sticker_to_set.call_args.kwargs["sticker"].emoji_list), ["😄"])
        self.assertTrue(kang._owns_pack(10, own))

    async def test_creation_failure_does_not_leave_registered_pack(self):
        self.bot.create_new_sticker_set.side_effect = BadRequest("forbidden")
        status = await self.command(self.source())
        self.assertEqual(kang.list_packs(10), [])
        self.assertIn("Não consegui", status.edit_text.call_args.args[0])

    async def test_name_reserved_for_other_owner_is_not_created_or_reassigned(self):
        kang._register_owned_pack(20, "static", "a_10_by_testbot", 1)
        with patch.object(kang, "_sync_user_packs", AsyncMock(return_value=[])):
            await self.command(self.source())
        kw = self.bot.create_new_sticker_set.call_args.kwargs
        self.assertNotEqual(kw["name"], "a_10_by_testbot")
        self.assertTrue(kang._owns_pack(20, "a_10_by_testbot"))
        self.assertTrue(kang._owns_pack(10, kw["name"]))

    async def test_creation_prompt_mentions_requester_for_selective_reply_in_group(self):
        prompt = await self.creation()
        self.assertIn('tg://user?id=10', prompt.text)
        self.assertNotIn('tg://user?id=20', prompt.text)

    async def test_pack_becoming_full_after_menu_refreshes_choice_without_moving_sticker(self):
        first = self.seed()
        self.seed("a_0_10_by_testbot")
        panel = await self.command(self.source())
        payload = kang.pending_kang[(1, panel.message_id)]
        index = next(i for i, (n, _c) in enumerate(payload["packs"]) if n == first)
        self.remote[first].stickers *= 120
        await self.click(panel, str(index))
        self.assertTrue(kang.pending_kang[(1, panel.message_id)]["full"])
        self.bot.add_sticker_to_set.assert_not_awaited()
        self.bot.create_new_sticker_set.assert_not_awaited()

    async def test_simultaneous_first_commands_create_one_pack_and_save_both_stickers(self):
        await asyncio.gather(self.command(self.source(fid="first")), self.command(self.source(fid="second")))
        self.bot.create_new_sticker_set.assert_awaited_once()
        self.bot.add_sticker_to_set.assert_awaited_once()
        self.assertEqual(len(kang.list_packs(10)), 1)
        self.assertEqual(kang.list_packs(10)[0][2], 2)
        self.assertEqual(kang._user_operations, {})

    async def test_concurrent_creation_cannot_exceed_pack_limit(self):
        for index in range(kang.MAX_PACKS - 1):
            self.seed(f"a_{index}_10_by_testbot")
        payload = {"file_id": "file", "pack_type": "static", "emojis": ["🔥"]}
        results = await asyncio.gather(*[
            kang._create_new(self.bot, self.user, self.me, "static", ["🔥"],
                             lambda emojis: kang._prepared_input(payload, emojis), title=title)
            for title in ("Primeiro", "Segundo")], return_exceptions=True)
        self.assertEqual(sum(isinstance(r, ValueError) and str(r) == "max_packs" for r in results), 1)
        self.assertEqual(len(kang.list_packs(10)), kang.MAX_PACKS)
        self.assertEqual(kang._user_operations, {})

    async def test_telegram_flood_wait_is_respected_without_retrying_long_pauses(self):
        action = AsyncMock(side_effect=[RetryAfter(2), "ok"])
        with patch.object(kang.asyncio, "sleep", AsyncMock()) as sleep:
            self.assertEqual(await kang._com_retry(action), "ok")
            sleep.assert_awaited_once_with(2.5)
        action = AsyncMock(side_effect=RetryAfter(61))
        with patch.object(kang.asyncio, "sleep", AsyncMock()) as sleep:
            with self.assertRaises(RetryAfter):
                await kang._com_retry(action)
            sleep.assert_not_awaited()
        action.assert_awaited_once()

    async def test_failed_counter_refresh_preserves_default_and_correct_estimate(self):
        own = self.seed()
        kang.set_default_pack(10, own)
        original = self.bot.get_sticker_set.side_effect
        calls = [0]
        async def get(name):
            calls[0] += 1
            if calls[0] == 3:
                raise NetworkError("httpx.ReadError:")
            return await original(name)
        self.bot.get_sticker_set.side_effect = get
        await self.command(self.source())
        self.assertEqual(kang.get_default_pack(10), own)
        self.assertEqual(kang.list_packs(10)[0][2], 2)

    async def test_photo_and_gif_are_converted_before_being_added(self):
        self.seed()
        self.bot.get_file.return_value = fake_file(b"image")
        seen = []
        def resize(path):
            seen.append(Path(path).read_bytes())
            return b"webp"
        with patch.object(kang, "resize_static", side_effect=resize):
            await self.command(NS(photo=[NS(file_id="photo")]))
        self.assertEqual(seen, [b"image"])
        self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["sticker"].format, "static")
        def convert(_input, output):
            Path(output).write_bytes(b"webm")
        with patch.object(kang, "video_to_webm", side_effect=convert) as conversion:
            await self.command(NS(animation=NS(file_id="gif")))
        conversion.assert_called_once()
        self.assertEqual(self.bot.add_sticker_to_set.call_args.kwargs["sticker"].format, "video")

    async def test_private_panel_can_create_another_pack_even_when_single_pack_is_not_full(self):
        self.seed()
        panel = await self.command()
        await self.click(panel, "new")
        media_prompt = self.messages[-1]
        self.assertEqual(kang.pending_creation[(1, 10)]["step"], "media")
        msg = self.message(reply=media_prompt)
        msg.sticker = self.source("animated").sticker
        self.assertTrue(kang.KANG_CREATION_REPLIES.filter(msg))
        await kang.kang_creation_reply(NS(message=msg, effective_message=msg, effective_user=self.user), NS(bot=self.bot))
        self.assertEqual(kang.pending_creation[(1, 10)]["step"], "title")
        await self.answer(self.messages[-1], "Meu segundo pack")
        await self.click(self.messages[-1], "skip")
        self.assertEqual(len(kang.list_packs(10)), 2)
        self.assertEqual(self.bot.create_new_sticker_set.call_args.kwargs["stickers"][0].format, "animated")
        self.assertEqual(self.bot.create_new_sticker_set.call_args.kwargs["title"], "Meu segundo pack")
        self.bot.add_sticker_to_set.assert_not_awaited()

    async def test_invalid_creation_media_keeps_prompt_available(self):
        panel = await self.command()
        await self.click(panel, "new")
        prompt = self.messages[-1]
        msg = self.message(reply=prompt, text="sem mídia")
        await kang.kang_creation_reply(NS(message=msg, effective_message=msg, effective_user=self.user), NS(bot=self.bot))
        self.assertEqual(kang.pending_creation[(1, 10)]["step"], "media")
        self.assertEqual(kang.pending_creation[(1, 10)]["prompt"], prompt.message_id)
        self.bot.create_new_sticker_set.assert_not_awaited()

    async def test_lost_creation_response_does_not_create_extra_pack(self):
        original = self.bot.create_new_sticker_set.side_effect
        failed = [False]
        async def create(**kw):
            result = await original(**kw)
            if not failed[0]:
                failed[0] = True
                raise NetworkError("httpx.ReadError:")
            return result
        self.bot.create_new_sticker_set.side_effect = create
        with patch.object(kang.asyncio, "sleep", AsyncMock()):
            status = await self.command(self.source())
        self.assertEqual(len(self.remote), 1)
        self.assertEqual(len(kang.list_packs(10)), 1)
        self.assertEqual(kang.list_packs(10)[0][2], 1)
        self.assertTrue(kang._owns_pack(10, "a_10_by_testbot"))
        self.assertIn("sucesso", status.edit_text.call_args.args[0])


    def test_resize_static_noise_fits_512kb(self):
        raw = io.BytesIO()
        Image.frombytes("RGBA", (512, 512),
                        random.Random(1).randbytes(512 * 512 * 4)).save(raw, "PNG")
        output = kang.resize_static(raw.getvalue())
        self.assertLessEqual(len(output), 512 * 1024)
        with Image.open(io.BytesIO(output)) as image:
            self.assertLessEqual(max(image.size), 512)

    def test_video_probe_rejects_resolution_and_duration_before_ffmpeg(self):
        for stream in ({"width": 3840, "height": 2160, "duration": "5"},
                       {"width": 1280, "height": 720, "duration": "300"}):
            calls = []
            def run(cmd, **kw):
                calls.append(cmd[0])
                return NS(stdout=json.dumps({"streams": [stream]}).encode())
            with self.subTest(stream=stream), patch.object(kang.subprocess, "run", side_effect=run):
                with self.assertRaises(ValueError):
                    kang.video_to_webm("in.mp4", "out.webm")
            self.assertEqual(calls, ["ffprobe"])

    def test_video_conversion_uses_probe_and_total_deadline(self):
        calls = []
        def run(cmd, **kw):
            calls.append((cmd[0], kw.get("timeout")))
            if cmd[0] == "ffprobe":
                return NS(stdout=json.dumps({"streams": [
                    {"width": 1280, "height": 720, "duration": "5"}]}).encode())
            Path(cmd[-1]).write_bytes(b"x" * 100)
            return NS(stdout=b"")
        with tempfile.TemporaryDirectory() as td, patch.object(
                kang.subprocess, "run", side_effect=run):
            kang.video_to_webm(str(Path(td, "in.mp4")), str(Path(td, "out.webm")))
        self.assertEqual([name for name, _timeout in calls], ["ffprobe", "ffmpeg"])
        self.assertTrue(all(timeout <= kang._VIDEO_CONVERSION_TIMEOUT
                            for _name, timeout in calls))

    def test_video_conversion_semaphore_is_global(self):
        with patch.object(kang, "_CONVERSION_SEMAPHORE", threading.BoundedSemaphore(0)), \
                patch.object(kang, "_VIDEO_CONVERSION_TIMEOUT", 0.05), \
                patch.object(kang.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "ocupada"):
                kang.video_to_webm("in.mp4", "out.webm")
        run.assert_not_called()

    def test_pending_retry_cap_evicts_oldest(self):
        with patch.object(kang, "_PENDING_RETRY_MAX", 3):
            for uid in range(1, 5):
                kang._remember_retry(uid, {"user_id": uid})
                kang._pending_retry[uid] = (time.time() + uid, {"user_id": uid})
        self.assertEqual(set(kang._pending_retry), {2, 3, 4})

    async def test_photo_file_size_is_checked_before_download(self):
        self.seed()
        status = await self.command(NS(photo=[
            NS(file_id="photo", file_size=kang.MAX_INPUT_BYTES + 1)]))
        self.assertIn("64 MB", status.edit_text.call_args.args[0])
        self.bot.get_file.assert_not_awaited()
        self.bot.add_sticker_to_set.assert_not_awaited()

    async def test_large_image_downloads_to_temp_file(self):
        self.seed()
        self.bot.get_file.return_value = fake_file(b"image", file_size=100)
        seen = []
        def resize(path):
            seen.append(path)
            self.assertTrue(Path(path).exists())
            return b"webp"
        with patch.object(kang, "resize_static", side_effect=resize):
            await self.command(NS(photo=[NS(file_id="photo", file_size=100)]))
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], str)
        self.bot.add_sticker_to_set.assert_awaited_once()

    async def test_video_metadata_is_checked_before_download(self):
        self.seed()
        status = await self.command(NS(animation=NS(
            file_id="gif", file_size=10, width=3840, height=2160, duration=5)))
        self.assertIn("1080p", status.edit_text.call_args.args[0])
        self.bot.get_file.assert_not_awaited()

    async def test_user_preparation_limit_and_cooldown(self):
        self.seed()
        kang._user_preparing[10] = kang._MAX_USER_PREPARATIONS
        status = await self.command(self.source())
        self.assertIn("já tem figurinhas", status.text)
        self.bot.add_sticker_to_set.assert_not_awaited()
        kang._user_preparing.clear()
        with patch.object(kang, "_KANG_COOLDOWN_SECONDS", 2.0):
            kang._user_last_prep[10] = time.monotonic()
            status = await self.command(self.source())
            self.assertIn("já tem figurinhas", status.text)
            self.bot.add_sticker_to_set.assert_not_awaited()
            kang._user_last_prep.clear()
            await self.command(self.source())
        self.bot.add_sticker_to_set.assert_awaited_once()

    async def test_menu_and_creation_callbacks_count_toward_user_limit(self):
        self.seed()
        self.seed("a_0_10_by_testbot")
        panel = await self.command(self.source())
        kang._user_preparing[10] = kang._MAX_USER_PREPARATIONS
        query = await self.click(panel, "0")
        self.assertTrue(query.answer.call_args.kwargs["show_alert"])
        self.assertIn((1, panel.message_id), kang.pending_kang)
        self.bot.add_sticker_to_set.assert_not_awaited()
        kang._user_preparing.clear()
        await self.click(panel, "0")
        self.bot.add_sticker_to_set.assert_awaited_once()

    async def test_creation_skip_callback_counts_toward_user_limit(self):
        title_prompt = await self.creation()
        await self.answer(title_prompt, "Novo")
        emoji_prompt = self.messages[-1]
        kang._user_preparing[10] = kang._MAX_USER_PREPARATIONS
        query = await self.click(emoji_prompt, "skip")
        self.assertTrue(query.answer.call_args.kwargs["show_alert"])
        self.assertIn((1, 10), kang.pending_creation)
        self.bot.create_new_sticker_set.assert_not_awaited()
        kang._user_preparing.clear()
        await self.click(emoji_prompt, "skip")
        self.bot.create_new_sticker_set.assert_awaited_once()

    async def test_closing_other_menu_preserves_pending_retry(self):
        self.seed()
        kang._remember_retry(10, {"user_id": 10, "mode": "save",
                                  "pack_type": "static", "file_id": "file",
                                  "emojis": ["😄"]})
        panel = await self.command()
        retry_message = self.messages[-1]
        await self.click(panel, "x")
        self.assertIn(10, kang._pending_retry)
        await self.click(retry_message, "x")
        self.assertNotIn(10, kang._pending_retry)

    async def test_lost_creation_response_without_fid_does_not_duplicate(self):
        original = self.bot.create_new_sticker_set.side_effect
        failed = [False]
        async def create(**kw):
            result = await original(**kw)
            if not failed[0]:
                failed[0] = True
                raise NetworkError("httpx.ReadError:")
            return result
        self.bot.create_new_sticker_set.side_effect = create
        payload = {"pack_type": "static", "data": b"sticker",
                   "filename": "sticker.webp", "emojis": ["😄"]}
        with patch.object(kang.asyncio, "sleep", AsyncMock()):
            name = await kang._create_new(
                self.bot, self.user, self.me, "static", ["😄"],
                lambda emojis: kang._prepared_input(payload, emojis), fid=None)
        self.assertEqual(name, "a_10_by_testbot")
        self.bot.add_sticker_to_set.assert_not_awaited()
        self.assertEqual(len(self.remote[name].stickers), 1)
        self.assertTrue(kang._owns_pack(10, name))

    async def test_unknown_size_downloads_are_capped_while_writing(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td, "file"))
            with self.assertRaisesRegex(ValueError, "64 MB"):
                await kang._download_capped(
                    fake_file(b"x" * 100), path, 10,
                    "A mídia para criar figurinha precisa ter até 64 MB.")
            self.assertLessEqual(Path(path).stat().st_size, 10)
            source = Path(td, "local")
            source.write_bytes(b"y" * 100)
            with self.assertRaises(ValueError):
                await kang._download_capped(
                    NS(file_path=str(source)), path, 10, "grande demais")
            self.assertLessEqual(Path(path).stat().st_size, 10)
            real_client = httpx.AsyncClient
            def respond(request):
                return httpx.Response(200, content=b"z" * 100)
            remote = NS(file_path="https://api.telegram.org/file/botTOKEN/photos/x.jpg")
            with patch.object(kang.httpx, "AsyncClient",
                              side_effect=lambda **kw: real_client(
                                  transport=httpx.MockTransport(respond), **kw)):
                with self.assertRaises(ValueError):
                    await kang._download_capped(remote, path, 10, "grande demais")
                self.assertLessEqual(Path(path).stat().st_size, 10)
                await kang._download_capped(remote, path, 200, "grande demais")
            self.assertEqual(Path(path).read_bytes(), b"z" * 100)
        self.seed()
        self.bot.get_file.return_value = fake_file(b"x" * 100)
        with patch.object(kang, "MAX_INPUT_BYTES", 10):
            status = await self.command(NS(photo=[NS(file_id="photo")]))
        self.assertIn("64 MB", status.edit_text.call_args.args[0])
        self.bot.add_sticker_to_set.assert_not_awaited()
        self.bot.get_file.return_value = fake_file(b"x" * 100)
        with patch.object(kang, "MAX_INPUT_BYTES", 10), \
                patch.object(kang, "video_to_webm") as conversion:
            status = await self.command(NS(animation=NS(file_id="gif")))
        self.assertIn("64 MB", status.edit_text.call_args.args[0])
        conversion.assert_not_called()

    def test_ffmpeg_failure_becomes_conversion_value_error(self):
        def run(cmd, **kw):
            if cmd[0] == "ffprobe":
                return NS(stdout=json.dumps({"streams": [
                    {"width": 640, "height": 640, "duration": "2"}]}).encode())
            raise subprocess.CalledProcessError(1, cmd)
        with patch.object(kang.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(ValueError, "Conversão do vídeo falhou"):
                kang.video_to_webm("in.mp4", "out.webm")

    def test_swapped_database_reinitializes_schema(self):
        self.seed()
        self.assertEqual(len(kang.list_packs(10)), 1)
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(kang.DB_PATH + suffix)
            except FileNotFoundError:
                pass
        with closing(sqlite3.connect(kang.DB_PATH)) as conn, conn:
            conn.execute("CREATE TABLE unrelated (x)")
        self.assertEqual(kang.list_packs(10), [])
        kang._register_owned_pack(10, "static", "a_10_by_testbot", 1)
        self.assertEqual(kang.list_packs(10), [("static", "a_10_by_testbot", 1)])
        with closing(sqlite3.connect(kang.DB_PATH)) as conn:
            conn.execute("DROP TABLE pack_titles")
            conn.commit()
        self.assertEqual(kang._pack_title("a_10_by_testbot"), "a_10")

    def test_pending_registries_evict_by_total_bytes(self):
        with patch.object(kang, "_PENDING_BYTES_MAX", 100):
            for uid in range(1, 6):
                kang._remember_retry(uid, {"data": b"x" * 40})
            self.assertLessEqual(
                sum(kang._payload_bytes(v) for v in kang._pending_retry.values()), 100)
            self.assertIn(5, kang._pending_retry)
            for msg_id in range(1, 6):
                kang._remember_pending(1, msg_id, {"user_id": 10, "data": b"x" * 40})
            self.assertLessEqual(
                sum(kang._payload_bytes(v) for v in kang.pending_kang.values()), 100)
            self.assertIn((1, 5), kang.pending_kang)
            for uid in range(1, 6):
                kang._remember_creation(
                    NS(chat_id=1, message_id=uid), NS(id=uid), {"data": b"x" * 40}, "title")
            self.assertLessEqual(
                sum(kang._payload_bytes(v) for v in kang.pending_creation.values()), 100)
            self.assertIn((1, 5), kang.pending_creation)

    async def test_pack_lock_is_keyed_only_by_pack_name(self):
        order = []
        async def hold(label, delay):
            async with kang._pack_operation("A_10_by_TestBot"):
                order.append(label)
                await asyncio.sleep(delay)
        first = asyncio.create_task(hold("first", 0.05))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(hold("second", 0))
        await asyncio.gather(first, second)
        self.assertEqual(order, ["first", "second"])
        self.assertEqual(kang._pack_locks, {})

    async def test_new_pack_from_default_panel_becomes_default(self):
        self.seed()
        self.seed("a_0_10_by_testbot")
        panel = await self.command()
        await self.click(panel, "new")
        media_prompt = self.messages[-1]
        msg = self.message(reply=media_prompt)
        msg.sticker = self.source("animated").sticker
        await kang.kang_creation_reply(
            NS(message=msg, effective_message=msg, effective_user=self.user),
            NS(bot=self.bot))
        await self.answer(self.messages[-1], "Novo padrão")
        await self.click(self.messages[-1], "skip")
        created = self.bot.create_new_sticker_set.call_args.kwargs["name"]
        self.assertEqual(kang.get_default_pack(10), created)

    def test_resize_static_large_photo_starts_with_quality_not_lossless(self):
        raw = io.BytesIO()
        Image.frombytes("RGBA", (512, 512),
                        random.Random(2).randbytes(512 * 512 * 4)).save(raw, "PNG")
        saves = []
        original_save = Image.Image.save
        def save(image, fp, format=None, **params):
            saves.append(params.get("lossless", False))
            return original_save(image, fp, format, **params)
        with patch.object(Image.Image, "save", save):
            output = kang.resize_static(raw.getvalue())
        self.assertLessEqual(len(output), 512 * 1024)
        self.assertTrue(saves)
        self.assertFalse(any(saves))
