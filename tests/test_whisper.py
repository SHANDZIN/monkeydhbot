import os
import tempfile
import unittest

from misc import whisper as wh


class FakeUser:
    def __init__(self, uid, name, username=None):
        self.id = uid
        self.first_name = name
        self.username = username


class FakeInlineQuery:
    def __init__(self, text, user):
        self.query = text
        self.from_user = user
        self.results = None
        self.kwargs = None

    async def answer(self, results, **kwargs):
        self.results = results
        self.kwargs = kwargs


class FakeInlineUpdate:
    def __init__(self, query):
        self.inline_query = query


class FakeCallbackQuery:
    def __init__(self, data, user):
        self.data = data
        self.from_user = user
        self.answers = []
        self.edits = []

    async def answer(self, text=None, show_alert=None):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, parse_mode=None, reply_markup=None):
        self.edits.append((text, reply_markup, parse_mode))


class FakeCallbackUpdate:
    def __init__(self, query):
        self.callback_query = query


class FakeContext:
    pass


class TestWhisperParse(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(wh._candidatos("@fulano oi segredo"),
                         ("oi segredo", [("@fulano", "fulano", None, "")]))

    def test_missing_target_or_secret(self):
        self.assertIsNone(wh._candidatos("oi segredo"))
        self.assertIsNone(wh._candidatos("@fulano"))
        self.assertIsNone(wh._candidatos(""))
        self.assertIsNone(wh._candidatos("@ab segredo"))

    def test_placeholder(self):
        self.assertIn("fulano", wh._placeholder("Ana", "fulano"))


class TestWhisperFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)
        self._old_rot = wh.ROTINA_DB
        wh.ROTINA_DB = os.path.join(tmp.name, "rotina.db")
        wh._DIR_CACHE = None
        self.addCleanup(setattr, wh, "ROTINA_DB", self._old_rot)
        self.addCleanup(setattr, wh, "_DIR_CACHE", None)

    async def test_inline_valid_and_callback_target_only(self):
        ana = FakeUser(7, "Ana", "ana_x")
        query = FakeInlineQuery("@bob_x segredo legal", ana)
        await wh.whisper_inline(FakeInlineUpdate(query), FakeContext())
        self.assertEqual(len(query.results), 1)
        artigo = query.results[0]
        self.assertIn("bob_x", artigo.title)
        self.assertIn("bob_x", artigo.input_message_content.message_text)
        botao = artigo.reply_markup.inline_keyboard[0][0]
        self.assertTrue(botao.callback_data.startswith("wh_"))
        token = botao.callback_data[3:]
        self.assertIsNotNone(wh.whisper_get(token))
        bob = FakeUser(8, "Bob", "bob_x")
        cb = FakeCallbackQuery(botao.callback_data, bob)
        await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        self.assertEqual(cb.answers[0][0], "segredo legal")
        self.assertTrue(cb.answers[0][1])
        self.assertIsNone(wh.whisper_get(token))
        self.assertEqual(len(cb.edits), 1)

    async def test_inline_invalid_shows_help(self):
        ana = FakeUser(7, "Ana", "ana_x")
        query = FakeInlineQuery("sem arroba", ana)
        await wh.whisper_inline(FakeInlineUpdate(query), FakeContext())
        self.assertEqual(len(query.results), 1)
        self.assertEqual(query.results[0].id, "ajuda")
        texto = query.results[0].input_message_content.message_text
        self.assertIn("@monkeydhyegobot @usuario", texto)
        self.assertIn("toque no resultado", texto)

    async def test_non_target_cannot_read_and_row_stays(self):
        token = wh.whisper_save(7, "Ana", "bob_x", "segredo legal")
        eve = FakeUser(9, "Eve", "eve_x")
        cb = FakeCallbackQuery(f"wh_{token}", eve)
        await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        self.assertIn("não é para você", cb.answers[0][0])
        self.assertIsNotNone(wh.whisper_get(token))

    async def test_expired_or_missing_token(self):
        cb = FakeCallbackQuery("wh_nada", FakeUser(8, "Bob", "bob_x"))
        await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        self.assertIn("expirou", cb.answers[0][0])

    async def test_long_secret_truncated_to_alert_limit(self):
        token = wh.whisper_save(7, "Ana", "bob_x", "x" * 250)
        bob = FakeUser(8, "Bob", "bob_x")
        cb = FakeCallbackQuery(f"wh_{token}", bob)
        await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        self.assertLessEqual(len(cb.answers[0][0]), 200)


class TestWhisperByName(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old_db = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old_db)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)
        self._old_rot = wh.ROTINA_DB
        rot = os.path.join(tmp.name, "rotina.db")
        wh.ROTINA_DB = rot
        wh._DIR_CACHE = None
        self.addCleanup(setattr, wh, "ROTINA_DB", self._old_rot)
        self.addCleanup(setattr, wh, "_DIR_CACHE", None)
        import sqlite3
        conn = sqlite3.connect(rot)
        conn.execute("CREATE TABLE chats (chat_id INTEGER, tipo TEXT, titulo TEXT)")
        conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO chats VALUES (-100, 'supergroup', 'DroidNexus')")
        conn.execute("INSERT INTO chats VALUES (-200, 'supergroup', 'Budega')")
        conn.execute("INSERT INTO msgs VALUES (-100, 8, 'Dhyego', '2026-11-02', 5)")
        conn.execute("INSERT INTO msgs VALUES (-200, 9, 'Dhyego', '2026-11-01', 3)")
        conn.execute("INSERT INTO msgs VALUES (-100, 10, 'Man0Caju', '2026-11-02', 7)")
        conn.commit()
        conn.close()

    async def test_name_single_match_by_id(self):
        ana = FakeUser(7, "Ana", "ana_x")
        query = FakeInlineQuery("Man0Caju segredo legal", ana)
        await wh.whisper_inline(FakeInlineUpdate(query), FakeContext())
        self.assertEqual(len(query.results), 1)
        artigo = query.results[0]
        self.assertIn("Man0Caju", artigo.title)
        self.assertNotIn("@Man0Caju", artigo.input_message_content.message_text)
        token = artigo.reply_markup.inline_keyboard[0][0].callback_data[3:]
        row = wh.whisper_get(token)
        self.assertEqual(row["target_id"], 10)
        outro = FakeUser(11, "Outro")
        cb2 = FakeCallbackQuery(f"wh_{token}", outro)
        await wh.callback_whisper(FakeCallbackUpdate(cb2), FakeContext())
        self.assertIn("não é para você", cb2.answers[0][0])
        self.assertIsNotNone(wh.whisper_get(token))
        alvo = FakeUser(10, "Man0Caju")
        cb = FakeCallbackQuery(f"wh_{token}", alvo)
        await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        self.assertEqual(cb.answers[0][0], "segredo legal")

    async def test_name_collision_returns_one_article_per_person(self):
        ana = FakeUser(7, "Ana", "ana_x")
        query = FakeInlineQuery("Dhyego segredo", ana)
        await wh.whisper_inline(FakeInlineUpdate(query), FakeContext())
        self.assertEqual(len(query.results), 2)
        descs = " ".join(r.description for r in query.results)
        self.assertIn("DroidNexus", descs)
        self.assertIn("Budega", descs)

    async def test_name_unknown_or_without_secret_shows_help(self):
        ana = FakeUser(7, "Ana", "ana_x")
        q1 = FakeInlineQuery("ZéNinguém segredo", ana)
        await wh.whisper_inline(FakeInlineUpdate(q1), FakeContext())
        self.assertEqual(q1.results[0].id, "ajuda")
        q2 = FakeInlineQuery("Man0Caju", ana)
        await wh.whisper_inline(FakeInlineUpdate(q2), FakeContext())
        self.assertEqual(q2.results[0].id, "ajuda")

    def test_old_schema_migrates_to_target_id(self):
        import sqlite3
        conn = sqlite3.connect(wh.WHISPER_DB)
        conn.execute("CREATE TABLE segredos (token TEXT PRIMARY KEY, sender_id INTEGER, "
                     "sender_nome TEXT, target TEXT, segredo TEXT, criado REAL)")
        conn.commit()
        conn.close()
        token = wh.whisper_save(7, "Ana", "Man0Caju", "segredo", target_id=10,
                                sender_username="ana_x")
        row = wh.whisper_get(token)
        self.assertEqual(row["target_id"], 10)
        self.assertEqual(row["sender_username"], "ana_x")


class TestWhisperReplyButton(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)
        self._old_rot = wh.ROTINA_DB
        wh.ROTINA_DB = os.path.join(tmp.name, "rotina.db")
        wh._DIR_CACHE = None
        self.addCleanup(setattr, wh, "ROTINA_DB", self._old_rot)
        self.addCleanup(setattr, wh, "_DIR_CACHE", None)

    async def test_reply_prefills_sender_username(self):
        token = wh.whisper_save(7, "Ana", "bob_x", "segredo", sender_username="ana_x")
        bob = FakeUser(8, "Bob", "bob_x")
        cb = FakeCallbackQuery(f"wh_{token}", bob)
        await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        self.assertEqual(len(cb.edits), 1)
        botao = cb.edits[0][1].inline_keyboard[0][0]
        self.assertEqual(botao.text, "↩️ Responder")
        self.assertEqual(botao.switch_inline_query_current_chat, "@ana_x ")

    async def test_reply_prefills_sender_name_without_username(self):
        token = wh.whisper_save(7, "Ana", "Bob", "segredo", target_id=8)
        bob = FakeUser(8, "Bob")
        cb = FakeCallbackQuery(f"wh_{token}", bob)
        await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        botao = cb.edits[0][1].inline_keyboard[0][0]
        self.assertEqual(botao.switch_inline_query_current_chat, "Ana ")

    def test_sender_registered_in_directory(self):
        wh.whisper_save(77, "ZéNovo", "bob_x", "segredo", sender_username="zenovo")
        segredo, candidatos = wh._candidatos("ZéNovo oi")
        self.assertEqual(segredo, "oi")
        self.assertEqual(len(candidatos), 1)
        self.assertEqual(candidatos[0][2], 77)


class TestWhisperSenderPreview(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)
        self._old_rot = wh.ROTINA_DB
        wh.ROTINA_DB = os.path.join(tmp.name, "rotina.db")
        wh._DIR_CACHE = None
        self.addCleanup(setattr, wh, "ROTINA_DB", self._old_rot)
        self.addCleanup(setattr, wh, "_DIR_CACHE", None)

    async def test_sender_previews_without_consuming(self):
        token = wh.whisper_save(7, "Ana", "bob_x", "segredo", sender_username="ana_x")
        ana = FakeUser(7, "Ana", "ana_x")
        cb = FakeCallbackQuery(f"wh_{token}", ana)
        await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        self.assertEqual(cb.answers[0][0], "segredo")
        self.assertEqual(len(cb.edits), 0)
        self.assertIsNotNone(wh.whisper_get(token))
        bob = FakeUser(8, "Bob", "bob_x")
        cb2 = FakeCallbackQuery(f"wh_{token}", bob)
        await wh.callback_whisper(FakeCallbackUpdate(cb2), FakeContext())
        self.assertEqual(cb2.answers[0][0], "segredo")
        self.assertIsNone(wh.whisper_get(token))


class TestWhisperUnderscore(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)
        self._old_rot = wh.ROTINA_DB
        wh.ROTINA_DB = os.path.join(tmp.name, "rotina.db")
        wh._DIR_CACHE = None
        self.addCleanup(setattr, wh, "ROTINA_DB", self._old_rot)
        self.addCleanup(setattr, wh, "_DIR_CACHE", None)

    async def test_underscore_username_uses_html(self):
        ana = FakeUser(7, "Ana", "ana_x")
        query = FakeInlineQuery("@KIIRA_9 oi", ana)
        await wh.whisper_inline(FakeInlineUpdate(query), FakeContext())
        self.assertEqual(len(query.results), 1)
        artigo = query.results[0]
        self.assertEqual(artigo.input_message_content.parse_mode, "HTML")
        self.assertIn("@KIIRA_9", artigo.input_message_content.message_text)
        self.assertNotIn("**", artigo.input_message_content.message_text)
        token = artigo.reply_markup.inline_keyboard[0][0].callback_data[3:]
        alvo = FakeUser(9, "Kiira", "KIIRA_9")
        cb = FakeCallbackQuery(f"wh_{token}", alvo)
        await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        self.assertEqual(cb.answers[0][0], "oi")
        self.assertIn("KIIRA_9", cb.edits[0][0])
        self.assertEqual(cb.edits[0][2], "HTML")


class TestWhisperCorrecoes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)
        self._old_rot = wh.ROTINA_DB
        wh.ROTINA_DB = os.path.join(tmp.name, "rotina.db")
        wh._DIR_CACHE = None
        self.addCleanup(setattr, wh, "ROTINA_DB", self._old_rot)
        self.addCleanup(setattr, wh, "_DIR_CACHE", None)

    def test_token_tem_16_hex(self):
        token = wh.whisper_save(7, "Ana", "bob_x", "segredo")
        self.assertEqual(len(token), 16)
        int(token, 16)

    def test_expirados_sao_apagados_ao_salvar_e_ler(self):
        import sqlite3
        import time
        velho = wh.whisper_save(7, "Ana", "bob_x", "velho")
        conn = sqlite3.connect(wh.WHISPER_DB)
        conn.execute("UPDATE segredos SET criado=? WHERE token=?",
                     (time.time() - wh.SEGREDO_TTL - 1, velho))
        conn.commit()
        conn.close()
        novo = wh.whisper_save(7, "Ana", "bob_x", "novo")
        self.assertIsNone(wh.whisper_get(velho))
        self.assertIsNotNone(wh.whisper_get(novo))
        conn = sqlite3.connect(wh.WHISPER_DB)
        conn.execute("UPDATE segredos SET criado=? WHERE token=?",
                     (time.time() - wh.SEGREDO_TTL - 1, novo))
        conn.commit()
        conn.close()
        self.assertIsNone(wh.whisper_get(novo))

    def test_claim_atomico_so_entrega_uma_vez(self):
        token = wh.whisper_save(7, "Ana", "bob_x", "segredo")
        self.assertEqual(wh.whisper_claim(token)["segredo"], "segredo")
        self.assertIsNone(wh.whisper_claim(token))

    async def test_duplo_clique_nao_le_duas_vezes(self):
        token = wh.whisper_save(7, "Ana", "bob_x", "segredo")
        bob = FakeUser(8, "Bob", "bob_x")
        cb1 = FakeCallbackQuery(f"wh_{token}", bob)
        cb2 = FakeCallbackQuery(f"wh_{token}", bob)
        await wh.callback_whisper(FakeCallbackUpdate(cb1), FakeContext())
        await wh.callback_whisper(FakeCallbackUpdate(cb2), FakeContext())
        self.assertEqual(cb1.answers[0][0], "segredo")
        self.assertIn("já foi lida", cb2.answers[0][0])

    async def test_falha_ao_gravar_retorna_none_e_nao_anuncia(self):
        from unittest.mock import patch
        with patch.object(wh, "_db", return_value=None):
            self.assertIsNone(wh.whisper_save(7, "Ana", "bob_x", "segredo"))
            ana = FakeUser(7, "Ana", "ana_x")
            query = FakeInlineQuery("@bob_x segredo", ana)
            await wh.whisper_inline(FakeInlineUpdate(query), FakeContext())
        self.assertEqual(query.results[0].id, "erro")
        self.assertIn("Não consegui", query.results[0].title)

    def test_save_nao_invalida_cache_do_diretorio(self):
        wh._diretorio()
        cache = wh._DIR_CACHE
        wh.whisper_save(77, "ZéNovo", "bob_x", "segredo", sender_username="zenovo")
        self.assertIs(wh._DIR_CACHE, cache)
        segredo, candidatos = wh._candidatos("ZéNovo oi")
        self.assertEqual(candidatos[0][2], 77)


class TestWhisperCorrecoes2(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self._old_db = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        wh._previa_cooldown.clear()
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old_db)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)
        self.addCleanup(wh._previa_cooldown.clear)
        self._old_rot = wh.ROTINA_DB
        wh.ROTINA_DB = os.path.join(tmp.name, "rotina.db")
        wh._DIR_CACHE = None
        self.addCleanup(setattr, wh, "ROTINA_DB", self._old_rot)
        self.addCleanup(setattr, wh, "_DIR_CACHE", None)
        import sqlite3
        conn = sqlite3.connect(wh.ROTINA_DB)
        conn.execute("CREATE TABLE chats (chat_id INTEGER, tipo TEXT, titulo TEXT)")
        conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO chats VALUES (-100, 'supergroup', 'Grupo')")
        conn.commit()
        conn.close()

    def _inserir_msgs(self, linhas):
        import sqlite3
        conn = sqlite3.connect(wh.ROTINA_DB)
        conn.executemany("INSERT INTO msgs VALUES (-100, ?, ?, ?, 1)", linhas)
        conn.commit()
        conn.close()

    def test_homonimos_limitados_aos_10_mais_recentes(self):
        self._inserir_msgs([(i, "Dhyego", f"2026-11-{i:02d}") for i in range(1, 16)])
        _segredo, candidatos = wh._candidatos("Dhyego oi")
        self.assertEqual(len(candidatos), 10)
        self.assertEqual(candidatos[0][2], 15)
        self.assertEqual(candidatos[-1][2], 6)

    def test_diretorio_ultimo_dia_e_nome_null_filtrado(self):
        self._inserir_msgs([
            (8, "Ana", "2026-11-01"),
            (8, "Ana Nova", "2026-11-03"),
            (8, None, "2026-11-04"),
            (9, None, "2026-11-04"),
            (10, "", "2026-11-04"),
        ])
        diretorio = {u["user_id"]: u for u in wh._diretorio()}
        self.assertEqual(diretorio[8]["nome"], "Ana Nova")
        self.assertEqual(diretorio[8]["dia"], "2026-11-03")
        self.assertNotIn(9, diretorio)
        self.assertNotIn(10, diretorio)

    def test_falha_no_refresh_mantem_cache_anterior(self):
        self._inserir_msgs([(8, "Ana", "2026-11-01")])
        antes = wh._diretorio()
        wh._DIR_CACHE = (0, wh._DIR_CACHE[1], wh._DIR_CACHE[2])
        wh.ROTINA_DB = os.path.join(self.tmp, "nao-existe", "rotina.db")
        depois = wh._diretorio()
        self.assertIs(depois, antes)
        self.assertEqual([u["nome"] for u in depois], ["Ana"])

    def test_indice_em_criado(self):
        import sqlite3
        wh.whisper_save(7, "Ana", "bob_x", "segredo")
        conn = sqlite3.connect(wh.WHISPER_DB)
        indices = {r[1] for r in conn.execute("PRAGMA index_list(segredos)")}
        conn.close()
        self.assertIn("idx_segredos_criado", indices)

    def test_db_fecha_conexao_em_erro_de_schema(self):
        from unittest.mock import patch

        class FakeConn:
            def __init__(self):
                self.fechada = False

            def execute(self, sql):
                if sql.startswith("CREATE TABLE"):
                    raise RuntimeError("schema")
                return None

            def close(self):
                self.fechada = True

        conn = FakeConn()
        with patch.object(wh.sqlite3, "connect", return_value=conn):
            self.assertIsNone(wh._db())
        self.assertTrue(conn.fechada)

    async def test_previa_do_remetente_tem_cooldown(self):
        token = wh.whisper_save(7, "Ana", "bob_x", "segredo", sender_username="ana_x")
        ana = FakeUser(7, "Ana", "ana_x")
        cb1 = FakeCallbackQuery(f"wh_{token}", ana)
        await wh.callback_whisper(FakeCallbackUpdate(cb1), FakeContext())
        cb2 = FakeCallbackQuery(f"wh_{token}", ana)
        await wh.callback_whisper(FakeCallbackUpdate(cb2), FakeContext())
        self.assertEqual(cb1.answers[0][0], "segredo")
        self.assertIn("Aguarde", cb2.answers[0][0])
        self.assertIsNotNone(wh.whisper_get(token))

    async def test_handler_usa_to_thread(self):
        import asyncio
        from unittest.mock import patch
        chamadas = []
        original = asyncio.to_thread

        async def contar(func, *args, **kwargs):
            chamadas.append(func)
            return await original(func, *args, **kwargs)

        ana = FakeUser(7, "Ana", "ana_x")
        query = FakeInlineQuery("@bob_x segredo", ana)
        with patch.object(wh.asyncio, "to_thread", side_effect=contar):
            await wh.whisper_inline(FakeInlineUpdate(query), FakeContext())
        self.assertGreaterEqual(len(chamadas), 2)
        self.assertEqual(len(query.results), 1)


class TestWhisperCorrecoes3(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old_db = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        wh._previa_cooldown.clear()
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old_db)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)
        self.addCleanup(wh._previa_cooldown.clear)
        self._old_rot = wh.ROTINA_DB
        wh.ROTINA_DB = os.path.join(tmp.name, "rotina.db")
        wh._DIR_CACHE = None
        self.addCleanup(setattr, wh, "ROTINA_DB", self._old_rot)
        self.addCleanup(setattr, wh, "_DIR_CACHE", None)
        import sqlite3
        conn = sqlite3.connect(wh.ROTINA_DB)
        conn.execute("CREATE TABLE chats (chat_id INTEGER, tipo TEXT, titulo TEXT)")
        conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER DEFAULT 0)")
        conn.commit()
        conn.close()

    def _inserir(self, chats, msgs):
        import sqlite3
        conn = sqlite3.connect(wh.ROTINA_DB)
        conn.executemany("INSERT INTO chats VALUES (?, 'supergroup', ?)", chats)
        conn.executemany("INSERT INTO msgs VALUES (?, ?, ?, ?, 1)", msgs)
        conn.commit()
        conn.close()

    async def test_claim_recoloca_segredo_se_answer_falhar(self):
        token = wh.whisper_save(7, "Ana", "bob_x", "segredo", sender_username="ana_x")
        bob = FakeUser(8, "Bob", "bob_x")

        class FlakyCallbackQuery(FakeCallbackQuery):
            async def answer(self, text=None, show_alert=None):
                raise RuntimeError("rede")

        cb = FlakyCallbackQuery(f"wh_{token}", bob)
        with self.assertRaises(RuntimeError):
            await wh.callback_whisper(FakeCallbackUpdate(cb), FakeContext())
        row = wh.whisper_get(token)
        self.assertIsNotNone(row)
        self.assertEqual(row["segredo"], "segredo")
        self.assertEqual(row["sender_username"], "ana_x")
        cb2 = FakeCallbackQuery(f"wh_{token}", bob)
        await wh.callback_whisper(FakeCallbackUpdate(cb2), FakeContext())
        self.assertEqual(cb2.answers[0][0], "segredo")
        self.assertIsNone(wh.whisper_get(token))

    def test_remetente_novo_entra_com_dia_de_hoje_sem_furar_fila(self):
        hoje = wh._dia_hoje()
        self._inserir([(-100, "Grupo")], [(-100, 8, "Dhyego", hoje)])
        wh._diretorio()
        wh.whisper_save(77, "Dhyego", "bob_x", "segredo", sender_username="dhyego_novo")
        entrada = [u for u in wh._DIR_CACHE[1] if u["user_id"] == 77][0]
        self.assertIn(entrada["dia"], {hoje, wh._dia_hoje()})
        self.assertNotEqual(entrada["dia"], "9999-12-31")
        _segredo, candidatos = wh._candidatos("Dhyego oi")
        self.assertEqual([c[2] for c in candidatos], [8, 77])

    def test_diretorio_desempate_deterministico_e_prefere_usuarios(self):
        self._inserir(
            [(-100, "Grupo A"), (-200, "Grupo B")],
            [(-200, 8, "Ana", "2026-11-02"),
             (-100, 8, "Ana", "2026-11-02"),
             (-100, 9, "Dhyego", "2026-11-02"),
             (-100, 10, "Dhyego", "2026-11-02"),
             (-100, 11, "Nome Antigo", "2026-11-03")])
        wh.whisper_save(11, "Nome Novo", "bob_x", "segredo")
        wh._DIR_CACHE = None
        diretorio = {u["user_id"]: u for u in wh._diretorio()}
        self.assertEqual(diretorio[8]["titulo"], "Grupo B")
        self.assertEqual(diretorio[11]["nome"], "Nome Novo")
        self.assertEqual(diretorio[11]["dia"], "2026-11-03")
        self.assertEqual(diretorio[11]["titulo"], "Grupo A")
        _segredo, candidatos = wh._candidatos("Dhyego oi")
        self.assertEqual([c[2] for c in candidatos], [9, 10])
        _segredo, candidatos = wh._candidatos("Nome Novo oi")
        self.assertEqual([c[2] for c in candidatos], [11])
        self.assertIsNone(wh._candidatos("Nome Antigo oi"))


class TestWhisperTeto(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old_db = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old_db)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)

    def test_teto_por_remetente_e_claim_expirado(self):
        tokens = [wh.whisper_save(7, "Ana", "bob_x", f"s{i}")
                  for i in range(wh.MAX_SEGREDOS_POR_REMETENTE + 5)]
        vivos = [t for t in tokens if wh.whisper_get(t)]
        self.assertEqual(len(vivos), wh.MAX_SEGREDOS_POR_REMETENTE)
        import sqlite3
        import time
        conn = sqlite3.connect(wh.WHISPER_DB)
        conn.execute("UPDATE segredos SET criado=? WHERE token=?",
                     (time.time() - wh.SEGREDO_TTL - 1, vivos[-1]))
        conn.commit()
        conn.close()
        self.assertIsNone(wh.whisper_claim(vivos[-1]))


class WhisperDuranteRestoreTests(unittest.TestCase):
    def setUp(self):
        import utils
        self.utils = utils
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._old = wh.WHISPER_DB
        wh.WHISPER_DB = os.path.join(tmp.name, "whisper.db")
        wh._WHISPER_SCHEMA.clear()
        wh._DIR_CACHE = None
        self.addCleanup(setattr, wh, "WHISPER_DB", self._old)
        self.addCleanup(wh._WHISPER_SCHEMA.clear)
        self.addCleanup(setattr, wh, "_DIR_CACHE", None)
        self.addCleanup(utils.marcar_restore, False)

    def test_escritas_puladas_com_restore_ativo(self):
        token = wh.whisper_save(1, "Ana", "bob", "oi", target_id=2)
        self.assertIsNotNone(token)
        self.utils.marcar_restore(True)
        self.assertIsNone(wh.whisper_save(1, "Ana", "bob", "outro", target_id=2))
        self.assertIsNone(wh.whisper_claim(token))
        self.assertFalse(wh.whisper_delete(token))
        self.assertIsNotNone(wh.whisper_get(token))
        self.utils.marcar_restore(False)
        row = wh.whisper_claim(token)
        self.assertIsNotNone(row)
        self.assertEqual(row["segredo"], "oi")
