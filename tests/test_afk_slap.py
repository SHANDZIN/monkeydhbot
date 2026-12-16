import asyncio
import os
import random
import tempfile
import unittest

from unittest.mock import patch

from misc import afk as afk_mod
from misc import slap as slap_mod
from misc.slap import _slap_text, cmd_slap


class FakeUser:
    def __init__(self, uid, name, username=None):
        self.id = uid
        self.first_name = name
        self.username = username
        self.is_bot = False


class FakeChat:
    def __init__(self, cid, tipo="supergroup"):
        self.id = cid
        self.type = tipo


class FakeEntity:
    def __init__(self, tipo, offset=0, length=0, user=None):
        self.type = tipo
        self.offset = offset
        self.length = length
        self.user = user


class FakeMessage:
    def __init__(self, chat, user, text="", reply_to=None, entities=None):
        self.chat = chat
        self.from_user = user
        self.text = text
        self.reply_to_message = reply_to
        self.entities = entities or []
        self.caption_entities = []
        self.caption = None
        self.replies = []
        self.last_parse_mode = None

    async def reply_text(self, text, parse_mode=None):
        self.replies.append(text)
        self.last_parse_mode = parse_mode
        return None


class FakeUpdate:
    def __init__(self, message, user):
        self.message = message
        self.effective_user = user
        self.effective_chat = message.chat


class FakeContext:
    def __init__(self, args=None):
        self.args = args or []


class TestAfkDb(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = afk_mod.AFK_DB
        afk_mod.AFK_DB = os.path.join(tmp.name, "afk.db")
        afk_mod._AFK_SCHEMA.clear()
        afk_mod._aviso_cooldown.clear()
        self.addCleanup(setattr, afk_mod, "AFK_DB", self._old)
        self.addCleanup(afk_mod._AFK_SCHEMA.clear)

    def test_set_get_and_username_lookup(self):
        afk_mod.afk_set(7, "Ana", "ana_x", "almoço")
        row = afk_mod.afk_get(7)
        self.assertEqual(row["motivo"], "almoço")
        self.assertEqual(row["mencoes"], [])
        self.assertEqual(afk_mod.afk_get_by_username("ANA_X")["user_id"], 7)
        self.assertIsNone(afk_mod.afk_get_by_username("ninguem"))

    def test_mentions_dedupe_and_cap(self):
        afk_mod.afk_set(7, "Ana", None, "")
        for uid in range(10):
            afk_mod.afk_add_mention(7, uid, f"U{uid}")
        afk_mod.afk_add_mention(7, 9, "U9")
        row = afk_mod.afk_get(7)
        self.assertEqual(len(row["mencoes"]), 5)
        self.assertEqual([m["uid"] for m in row["mencoes"]], [5, 6, 7, 8, 9])

    def test_clear_returns_row_and_removes(self):
        afk_mod.afk_set(7, "Ana", None, "")
        row = afk_mod.afk_clear(7)
        self.assertEqual(row["nome"], "Ana")
        self.assertIsNone(afk_mod.afk_get(7))
        self.assertIsNone(afk_mod.afk_clear(7))

    def test_desde_fmt(self):
        self.assertEqual(afk_mod._desde_fmt(1000, 1030), "menos de 1 min")
        self.assertEqual(afk_mod._desde_fmt(1000, 1090), "1 min")
        self.assertEqual(afk_mod._desde_fmt(1000, 1000 + 3720), "1h 2min")
        self.assertEqual(afk_mod._desde_fmt(1000, 1000 + 90000), "1d 1h")


class TestAfkFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = afk_mod.AFK_DB
        afk_mod.AFK_DB = os.path.join(tmp.name, "afk.db")
        afk_mod._AFK_SCHEMA.clear()
        afk_mod._aviso_cooldown.clear()
        self.addCleanup(setattr, afk_mod, "AFK_DB", self._old)
        self.addCleanup(afk_mod._AFK_SCHEMA.clear)

    async def test_mention_notifies_and_return_lists_mentioner(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat, ana, "/afk almoço"), ana),
                              FakeContext(["almoço"]))
        msg_ana = FakeMessage(chat, ana, "oi")
        msg_bob = FakeMessage(chat, bob, "alguém viu a Ana?", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg_bob, bob), FakeContext())
        self.assertEqual(len(msg_bob.replies), 1)
        self.assertIn("ausente", msg_bob.replies[0])
        self.assertIn("Ana", msg_bob.replies[0])
        msg_bob2 = FakeMessage(chat, bob, "Ana?", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg_bob2, bob), FakeContext())
        self.assertEqual(len(msg_bob2.replies), 0)
        msg_volta = FakeMessage(chat, ana, "voltei")
        await afk_mod.afk_watch(FakeUpdate(msg_volta, ana), FakeContext())
        self.assertEqual(len(msg_volta.replies), 1)
        self.assertIn("voltou", msg_volta.replies[0])
        self.assertIn("esteve ausente por", msg_volta.replies[0])
        self.assertIn("\n\nEnquanto", msg_volta.replies[0])
        self.assertIn("Bob", msg_volta.replies[0])
        self.assertIsNone(afk_mod.afk_get(7))

    async def test_mention_notifies_once_no_cooldown_e_return_uses_username(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob", "bob_x")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat, ana, "/afk"), ana), FakeContext())
        msg_ana = FakeMessage(chat, ana, "oi")
        msg_bob = FakeMessage(chat, bob, "oi Ana", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg_bob, bob), FakeContext())
        self.assertEqual(len(msg_bob.replies), 1)
        self.assertIn("está ausente há", msg_bob.replies[0])
        self.assertIn("irei avisá-lo quando voltar", msg_bob.replies[0])
        msg_bob2 = FakeMessage(chat, bob, "oi Ana de novo", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg_bob2, bob), FakeContext())
        self.assertEqual(len(msg_bob2.replies), 0)
        msg_volta = FakeMessage(chat, ana, "voltei")
        await afk_mod.afk_watch(FakeUpdate(msg_volta, ana), FakeContext())
        self.assertIn("@bob_x", msg_volta.replies[0])
        self.assertIn("esteve ausente por", msg_volta.replies[0])

    async def test_afk_without_reason_shows_no_reason_line(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        msg = FakeMessage(chat, ana, "/afk")
        await afk_mod.cmd_afk(FakeUpdate(msg, ana), FakeContext())
        self.assertEqual(len(msg.replies), 1)
        self.assertNotIn("Motivo:", msg.replies[0])
        self.assertIsNotNone(afk_mod.afk_get(7))
        self.assertEqual(afk_mod.afk_get(7)["motivo"], "")

    async def test_afk_with_reason_shows_reason(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        msg = FakeMessage(chat, ana, "/afk dormindo")
        await afk_mod.cmd_afk(FakeUpdate(msg, ana), FakeContext(["dormindo"]))
        self.assertIn("Motivo: dormindo", msg.replies[0])

    async def test_afk_clears_when_user_speaks_in_another_chat(self):
        chat_a = FakeChat(-100)
        chat_b = FakeChat(-200)
        ana = FakeUser(7, "Ana", "ana_x")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat_a, ana, "/afk"), ana), FakeContext())
        self.assertIsNotNone(afk_mod.afk_get(7))
        msg = FakeMessage(chat_b, ana, "fala galera")
        await afk_mod.afk_watch(FakeUpdate(msg, ana), FakeContext())
        self.assertIn("voltou", msg.replies[0])
        self.assertIsNone(afk_mod.afk_get(7))

    async def test_mention_in_another_chat_notifies(self):
        chat_a = FakeChat(-100)
        chat_b = FakeChat(-200)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat_a, ana, "/afk"), ana), FakeContext())
        msg_ana = FakeMessage(chat_b, ana, "oi")
        msg_bob = FakeMessage(chat_b, bob, "cadê a Ana?", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg_bob, bob), FakeContext())
        self.assertEqual(len(msg_bob.replies), 1)
        self.assertIn("ausente", msg_bob.replies[0])

    async def test_at_username_mention(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat, ana, "/afk"), ana), FakeContext())
        texto = "oi @ana_x tudo bem?"
        ent = FakeEntity("mention", offset=3, length=7)
        msg = FakeMessage(chat, bob, texto, entities=[ent])
        await afk_mod.afk_watch(FakeUpdate(msg, bob), FakeContext())
        self.assertEqual(len(msg.replies), 1)
        self.assertIn("ausente", msg.replies[0])


class TestSlap(unittest.TestCase):
    def test_text_contains_both_names_and_a_variation(self):
        texto = _slap_text("Ana", "Bob", rng=random.Random(42))
        self.assertIn("Ana", texto)
        self.assertIn("Bob", texto)
        variacoes = ["peixe", "frigideira", "taco", "pá", "baguete", "martelo", "chinelo",
                     "penhasco", "janela", "lama", "água", "poça", "lava", "escada", "rua"]
        self.assertTrue(any(v in texto for v in variacoes))

    def test_all_actions_reachable(self):
        class SeqRng:
            def __init__(self, idx):
                self.idx = idx

            def choice(self, seq):
                return seq[self.idx % len(seq)]

        hits = [_slap_text("A", "B", rng=SeqRng(0)) for _ in range(1)]
        self.assertIn("tapa", hits[0])
        self.assertIn("jogou", _slap_text("A", "B", rng=SeqRng(1)))
        self.assertIn("empurrou", _slap_text("A", "B", rng=SeqRng(2)))


class TestSlapCommand(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        slap_mod._slap_cooldown.clear()

    async def test_cooldown_bloqueia_segundo_slap(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana")
        bob = FakeUser(8, "Bob")
        msg = FakeMessage(chat, ana, "/slap", reply_to=FakeMessage(chat, bob, "oi"))
        await cmd_slap(FakeUpdate(msg, ana), FakeContext())
        self.assertEqual(len(msg.replies), 1)
        msg2 = FakeMessage(chat, ana, "/slap", reply_to=FakeMessage(chat, bob, "oi"))
        await cmd_slap(FakeUpdate(msg2, ana), FakeContext())
        self.assertEqual(len(msg2.replies), 0)
        msg3 = FakeMessage(chat, bob, "/slap", reply_to=FakeMessage(chat, ana, "oi"))
        await cmd_slap(FakeUpdate(msg3, bob), FakeContext())
        self.assertEqual(len(msg3.replies), 1)

    async def test_reply_target_and_usage_and_self(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana")
        bob = FakeUser(8, "Bob")
        msg_bob = FakeMessage(chat, bob, "oi")
        msg = FakeMessage(chat, ana, "/slap", reply_to=msg_bob)
        await cmd_slap(FakeUpdate(msg, ana), FakeContext())
        self.assertEqual(len(msg.replies), 1)
        self.assertIn("Bob", msg.replies[0])
        msg2 = FakeMessage(chat, ana, "/slap")
        await cmd_slap(FakeUpdate(msg2, ana), FakeContext())
        self.assertIn("Responda", msg2.replies[0])
        msg3 = FakeMessage(chat, ana, "/slap", reply_to=FakeMessage(chat, ana, "eu"))
        await cmd_slap(FakeUpdate(msg3, ana), FakeContext())
        self.assertIn("si mesmo", msg3.replies[0])


class TestHandlerGroups(unittest.TestCase):
    def test_afk_watch_runs_after_contar_msg(self):
        import ast
        try:
            src = open("main.py").read()
        except OSError:
            self.skipTest("main.py não está no diretório atual")
        tree = ast.parse(src)
        groups = {}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "add_handler"):
                continue
            handler = node.args[0] if node.args else None
            if not (isinstance(handler, ast.Call) and len(handler.args) >= 2
                    and isinstance(handler.args[1], ast.Name)):
                continue
            name = handler.args[1].id
            if name not in ("contar_msg", "afk_watch"):
                continue
            for kw in node.keywords:
                if kw.arg == "group" and isinstance(kw.value, ast.Constant):
                    groups[name] = kw.value.value
        self.assertIn("contar_msg", groups)
        self.assertIn("afk_watch", groups)
        self.assertNotEqual(groups["contar_msg"], groups["afk_watch"])
        self.assertGreater(groups["afk_watch"], groups["contar_msg"])


class TestAfkVoltaHtml(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = afk_mod.AFK_DB
        afk_mod.AFK_DB = os.path.join(tmp.name, "afk.db")
        afk_mod._AFK_SCHEMA.clear()
        afk_mod._aviso_cooldown.clear()
        self.addCleanup(setattr, afk_mod, "AFK_DB", self._old)
        self.addCleanup(afk_mod._AFK_SCHEMA.clear)

    async def test_volta_with_underscore_username_uses_html(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob", "bob_x")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat, ana, "/afk"), ana), FakeContext())
        msg_ana = FakeMessage(chat, ana, "oi")
        msg_bob = FakeMessage(chat, bob, "oi Ana", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg_bob, bob), FakeContext())
        msg_volta = FakeMessage(chat, ana, "voltei")
        await afk_mod.afk_watch(FakeUpdate(msg_volta, ana), FakeContext())
        self.assertIn("@bob_x", msg_volta.replies[0])
        self.assertEqual(msg_volta.last_parse_mode, "HTML")


class TestAfkCorrecoes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = afk_mod.AFK_DB
        afk_mod.AFK_DB = os.path.join(tmp.name, "afk.db")
        afk_mod._AFK_SCHEMA.clear()
        afk_mod._aviso_cooldown.clear()
        self.addCleanup(setattr, afk_mod, "AFK_DB", self._old)
        self.addCleanup(afk_mod._AFK_SCHEMA.clear)

    async def test_mencao_com_emoji_antes_usa_offset_utf16(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat, ana, "/afk"), ana), FakeContext())
        texto = "\U0001f389\U0001f389 oi @ana_x tudo bem?"
        ent = FakeEntity("mention", offset=8, length=7)
        msg = FakeMessage(chat, bob, texto, entities=[ent])
        await afk_mod.afk_watch(FakeUpdate(msg, bob), FakeContext())
        self.assertEqual(len(msg.replies), 1)
        self.assertIn("ausente", msg.replies[0])

    async def test_falha_ao_gravar_nao_anuncia_ausente(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        msg = FakeMessage(chat, ana, "/afk")
        with patch.object(afk_mod, "_db", return_value=None):
            self.assertFalse(afk_mod.afk_set(7, "Ana", "ana_x", ""))
            await afk_mod.cmd_afk(FakeUpdate(msg, ana), FakeContext())
        self.assertEqual(len(msg.replies), 1)
        self.assertIn("Não consegui registrar", msg.replies[0])
        self.assertNotIn("está ausente", msg.replies[0])

    def test_cache_nao_marca_carregado_se_banco_falhar(self):
        old_ids = set(afk_mod._afk_ids)
        old_db = afk_mod._afk_ids_db
        try:
            afk_mod._afk_ids.clear()
            afk_mod._afk_ids.add(999)
            afk_mod._afk_ids_db = None
            with patch.object(afk_mod, "_db", return_value=None):
                self.assertEqual(afk_mod._ids_afk(), {999})
            self.assertIsNone(afk_mod._afk_ids_db)
        finally:
            afk_mod._afk_ids.clear()
            afk_mod._afk_ids.update(old_ids)
            afk_mod._afk_ids_db = old_db

    def test_clear_com_falha_mantem_cache_e_linha(self):
        afk_mod.afk_set(7, "Ana", "ana_x", "")
        self.assertIn(7, afk_mod._ids_afk())
        with patch.object(afk_mod, "_db", return_value=None):
            self.assertIsNone(afk_mod.afk_clear(7))
        self.assertIn(7, afk_mod._ids_afk())
        self.assertIsNotNone(afk_mod.afk_get(7))


class TestAfkSlapCorrecoes2(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = afk_mod.AFK_DB
        afk_mod.AFK_DB = os.path.join(tmp.name, "afk.db")
        afk_mod._AFK_SCHEMA.clear()
        afk_mod._aviso_cooldown.clear()
        slap_mod._slap_cooldown.clear()
        self.addCleanup(setattr, afk_mod, "AFK_DB", self._old)
        self.addCleanup(afk_mod._AFK_SCHEMA.clear)

    def test_repetir_afk_preserva_desde_e_mencoes_e_limita_motivo(self):
        import sqlite3
        afk_mod.afk_set(7, "Ana", "ana_x", "almoço")
        afk_mod.afk_add_mention(7, 8, "Bob", "bob_x")
        conn = sqlite3.connect(afk_mod.AFK_DB)
        conn.execute("UPDATE afk SET desde=1000 WHERE user_id=7")
        conn.commit()
        conn.close()
        afk_mod.afk_set(7, "Ana", "ana_x", "x" * 150)
        row = afk_mod.afk_get(7)
        self.assertEqual(row["desde"], 1000)
        self.assertEqual([m["uid"] for m in row["mencoes"]], [8])
        self.assertEqual(len(row["motivo"]), 100)

    def test_dado_corrompido_nao_quebra(self):
        import sqlite3
        afk_mod.afk_set(7, "Ana", "ana_x", "")
        conn = sqlite3.connect(afk_mod.AFK_DB)
        conn.execute("UPDATE afk SET nome=NULL, motivo=NULL, desde=NULL, "
                     "mencoes=? WHERE user_id=7", ('{"uid": 8}',))
        conn.commit()
        conn.close()
        row = afk_mod.afk_get(7)
        self.assertEqual(row["nome"], "")
        self.assertEqual(row["motivo"], "")
        self.assertEqual(row["mencoes"], [])
        self.assertIsInstance(row["desde"], float)
        self.assertEqual(afk_mod._desde_fmt(None), "menos de 1 min")
        conn = sqlite3.connect(afk_mod.AFK_DB)
        conn.execute("UPDATE afk SET mencoes=? WHERE user_id=7",
                     ('["x", {"uid": 8, "nome": "Bob"}]',))
        conn.commit()
        conn.close()
        self.assertEqual([m["uid"] for m in afk_mod.afk_get(7)["mencoes"]], [8])

    def test_mencao_depois_que_voltou_nao_avisa(self):
        afk_mod.afk_set(7, "Ana", "ana_x", "")
        afk_mod.afk_clear(7)
        self.assertIsNone(afk_mod.afk_add_mention(7, 8, "Bob"))

    async def test_cooldown_afk_so_apos_envio_com_sucesso(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat, ana, "/afk"), ana), FakeContext())
        msg_ana = FakeMessage(chat, ana, "oi")

        class FlakyMessage(FakeMessage):
            async def reply_text(self, text, parse_mode=None):
                raise RuntimeError("rede")

        msg1 = FlakyMessage(chat, bob, "Ana?", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg1, bob), FakeContext())
        msg2 = FakeMessage(chat, bob, "Ana?", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg2, bob), FakeContext())
        self.assertEqual(len(msg2.replies), 1)
        msg3 = FakeMessage(chat, bob, "Ana?", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg3, bob), FakeContext())
        self.assertEqual(len(msg3.replies), 0)

    async def test_slap_uso_invalido_mostra_uso(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        for args in (["@@@"], ["***"], ["@"]):
            msg = FakeMessage(chat, ana, "/slap")
            await cmd_slap(FakeUpdate(msg, ana), FakeContext(args))
            self.assertIn("Responda", msg.replies[0])

    async def test_slap_autotapa_case_insensitive(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        for args in (["ANA"], ["@ANA_X"], ["ana"]):
            msg = FakeMessage(chat, ana, "/slap")
            await cmd_slap(FakeUpdate(msg, ana), FakeContext(args))
            self.assertIn("si mesmo", msg.replies[0])

    async def test_slap_cooldown_so_apos_envio_com_sucesso(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana")
        bob = FakeUser(8, "Bob")

        class FlakyMessage(FakeMessage):
            async def reply_text(self, text, parse_mode=None):
                raise RuntimeError("rede")

        msg1 = FlakyMessage(chat, ana, "/slap", reply_to=FakeMessage(chat, bob, "oi"))
        with self.assertRaises(RuntimeError):
            await cmd_slap(FakeUpdate(msg1, ana), FakeContext())
        msg2 = FakeMessage(chat, ana, "/slap", reply_to=FakeMessage(chat, bob, "oi"))
        await cmd_slap(FakeUpdate(msg2, ana), FakeContext())
        self.assertEqual(len(msg2.replies), 1)


class TestAfkSlapCorrecoes3(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = afk_mod.AFK_DB
        afk_mod.AFK_DB = os.path.join(tmp.name, "afk.db")
        afk_mod._AFK_SCHEMA.clear()
        afk_mod._aviso_cooldown.clear()
        slap_mod._slap_cooldown.clear()
        self.addCleanup(setattr, afk_mod, "AFK_DB", self._old)
        self.addCleanup(afk_mod._AFK_SCHEMA.clear)

    async def test_slap_reserva_cooldown_antes_do_envio(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana")
        bob = FakeUser(8, "Bob")
        comecou = asyncio.Event()
        liberar = asyncio.Event()

        class LentaMessage(FakeMessage):
            async def reply_text(self, text, parse_mode=None):
                comecou.set()
                await liberar.wait()
                self.replies.append(text)

        msg1 = LentaMessage(chat, ana, "/slap", reply_to=FakeMessage(chat, bob, "oi"))
        tarefa = asyncio.create_task(cmd_slap(FakeUpdate(msg1, ana), FakeContext()))
        await asyncio.wait_for(comecou.wait(), timeout=5)
        msg2 = FakeMessage(chat, ana, "/slap", reply_to=FakeMessage(chat, bob, "oi"))
        await cmd_slap(FakeUpdate(msg2, ana), FakeContext())
        self.assertEqual(msg2.replies, [])
        liberar.set()
        await asyncio.wait_for(tarefa, timeout=5)
        self.assertEqual(len(msg1.replies), 1)

    async def test_aviso_afk_reserva_cooldown_antes_do_envio(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat, ana, "/afk"), ana), FakeContext())
        msg_ana = FakeMessage(chat, ana, "oi")
        comecou = asyncio.Event()
        liberar = asyncio.Event()

        class LentaMessage(FakeMessage):
            async def reply_text(self, text, parse_mode=None):
                comecou.set()
                await liberar.wait()
                self.replies.append(text)

        msg1 = LentaMessage(chat, bob, "Ana?", reply_to=msg_ana)
        tarefa = asyncio.create_task(
            afk_mod.afk_watch(FakeUpdate(msg1, bob), FakeContext()))
        await asyncio.wait_for(comecou.wait(), timeout=5)
        msg2 = FakeMessage(chat, bob, "Ana?", reply_to=msg_ana)
        await afk_mod.afk_watch(FakeUpdate(msg2, bob), FakeContext())
        self.assertEqual(msg2.replies, [])
        liberar.set()
        await asyncio.wait_for(tarefa, timeout=5)
        self.assertEqual(len(msg1.replies), 1)

    async def test_repetir_afk_sem_motivo_preserva_motivo_anterior(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        await afk_mod.cmd_afk(
            FakeUpdate(FakeMessage(chat, ana, "/afk almoço"), ana),
            FakeContext(["almoço"]))
        msg = FakeMessage(chat, ana, "/afk")
        await afk_mod.cmd_afk(FakeUpdate(msg, ana), FakeContext())
        self.assertIn("continua ausente", msg.replies[0])
        self.assertIn("Motivo: almoço", msg.replies[0])
        self.assertEqual(afk_mod.afk_get(7)["motivo"], "almoço")
        afk_mod.afk_set(7, "Ana", "ana_x", "")
        self.assertEqual(afk_mod.afk_get(7)["motivo"], "almoço")
        msg2 = FakeMessage(chat, ana, "/afk dormindo")
        await afk_mod.cmd_afk(FakeUpdate(msg2, ana), FakeContext(["dormindo"]))
        self.assertEqual(afk_mod.afk_get(7)["motivo"], "dormindo")

    async def test_comando_limpa_afk_exceto_o_proprio_afk(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob")
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat, ana, "/afk"), ana), FakeContext())
        msg_bob = FakeMessage(chat, bob, "/slap @ana_x",
                              reply_to=FakeMessage(chat, ana, "oi"))
        await afk_mod.afk_watch(FakeUpdate(msg_bob, bob), FakeContext())
        self.assertEqual(msg_bob.replies, [])
        self.assertIsNotNone(afk_mod.afk_get(7))
        for texto in ("/afk dormindo", "/afk@monkeydhyegobot", "/AFK"):
            msg = FakeMessage(chat, ana, texto)
            await afk_mod.afk_watch(FakeUpdate(msg, ana), FakeContext())
            self.assertEqual(msg.replies, [])
            self.assertIsNotNone(afk_mod.afk_get(7))
        msg = FakeMessage(chat, ana, "/help")
        await afk_mod.afk_watch(FakeUpdate(msg, ana), FakeContext())
        self.assertIn("voltou", msg.replies[0])
        self.assertIsNone(afk_mod.afk_get(7))
        await afk_mod.cmd_afk(FakeUpdate(FakeMessage(chat, ana, "/afk"), ana), FakeContext())
        msg2 = FakeMessage(chat, ana, "/slap @bob")
        await afk_mod.afk_watch(FakeUpdate(msg2, ana), FakeContext())
        self.assertIn("voltou", msg2.replies[0])
        self.assertIsNone(afk_mod.afk_get(7))

    def test_ids_cache_negativo_de_30s(self):
        import time
        antigos = (set(afk_mod._afk_ids), afk_mod._afk_ids_db,
                   afk_mod._afk_ids_falha_db, afk_mod._afk_ids_falha_ate)
        try:
            afk_mod._afk_ids.clear()
            afk_mod._afk_ids.add(999)
            afk_mod._afk_ids_db = None
            afk_mod._afk_ids_falha_db = None
            afk_mod._afk_ids_falha_ate = 0.0
            with patch.object(afk_mod, "_db", return_value=None) as mock_db:
                self.assertEqual(afk_mod._ids_afk(), {999})
                self.assertEqual(afk_mod._ids_afk(), {999})
            self.assertEqual(mock_db.call_count, 1)
            self.assertIsNone(afk_mod._afk_ids_db)
            self.assertGreater(afk_mod._afk_ids_falha_ate, time.monotonic())
            self.assertLessEqual(
                afk_mod._afk_ids_falha_ate - time.monotonic(),
                afk_mod.IDS_FALHA_TTL_SEGUNDOS)
            afk_mod._afk_ids_falha_ate = 0.0
            self.assertEqual(afk_mod._ids_afk(), set())
            self.assertEqual(afk_mod._afk_ids_db, afk_mod.AFK_DB)
        finally:
            afk_mod._afk_ids.clear()
            afk_mod._afk_ids.update(antigos[0])
            afk_mod._afk_ids_db = antigos[1]
            afk_mod._afk_ids_falha_db = antigos[2]
            afk_mod._afk_ids_falha_ate = antigos[3]

    async def test_ids_carregam_via_to_thread_na_primeira_vez(self):
        chat = FakeChat(-100)
        ana = FakeUser(7, "Ana", "ana_x")
        bob = FakeUser(8, "Bob")
        afk_mod.afk_set(7, "Ana", "ana_x", "")
        afk_mod._afk_ids.clear()
        afk_mod._afk_ids_db = None
        afk_mod._afk_ids_falha_db = None
        afk_mod._afk_ids_falha_ate = 0.0
        chamadas = []
        original = asyncio.to_thread

        async def contar(func, *args, **kwargs):
            chamadas.append(func)
            return await original(func, *args, **kwargs)

        msg = FakeMessage(chat, bob, "Ana?", reply_to=FakeMessage(chat, ana, "oi"))
        with patch.object(afk_mod.asyncio, "to_thread", side_effect=contar):
            await afk_mod.afk_watch(FakeUpdate(msg, bob), FakeContext())
        self.assertEqual(chamadas, [afk_mod._ids_afk, afk_mod.afk_add_mention])
        self.assertEqual(len(msg.replies), 1)

    def test_db_fecha_conexao_em_erro_de_pragma(self):
        class FakeConn:
            def __init__(self):
                self.fechada = False

            def execute(self, sql):
                raise RuntimeError("pragma")

            def close(self):
                self.fechada = True

        conn = FakeConn()
        with patch.object(afk_mod.sqlite3, "connect", return_value=conn):
            self.assertIsNone(afk_mod._db())
        self.assertTrue(conn.fechada)


class AfkDuranteRestoreTests(unittest.TestCase):
    def setUp(self):
        import utils
        self.utils = utils
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = afk_mod.AFK_DB
        afk_mod.AFK_DB = os.path.join(tmp.name, "afk.db")
        afk_mod._AFK_SCHEMA.clear()
        afk_mod._afk_ids = set()
        afk_mod._afk_ids_db = None
        self.addCleanup(setattr, afk_mod, "AFK_DB", self._old)
        self.addCleanup(afk_mod._AFK_SCHEMA.clear)
        self.addCleanup(utils.marcar_restore, False)

    def test_escritas_puladas_com_restore_ativo(self):
        self.assertTrue(afk_mod.afk_set(1, "Ana", "ana", ""))
        self.utils.marcar_restore(True)
        self.assertFalse(afk_mod.afk_set(2, "Bob", "bob", ""))
        self.assertIsNone(afk_mod.afk_clear(1))
        row = afk_mod.afk_add_mention(1, 3, "Cid")
        self.assertIsNotNone(row)
        self.assertEqual(row["mencoes"], [])
        self.utils.marcar_restore(False)
        self.assertIsNone(afk_mod.afk_get(2))
        self.assertIsNotNone(afk_mod.afk_clear(1))
