import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import utils
from misc import chatbot


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "rotina.db")

    def test_padrao_e_desligado(self):
        self.assertFalse(chatbot.chatbot_ativo(-100, self.db))

    def test_durante_restore_nao_grava_e_fora_dele_grava(self):
        self.addCleanup(utils.marcar_restore, False)
        utils.marcar_restore(True)
        chatbot._definir_ativo(-100, True, self.db)
        utils.marcar_restore(False)
        self.assertFalse(chatbot.chatbot_ativo(-100, self.db))
        chatbot._definir_ativo(-100, True, self.db)
        self.assertTrue(chatbot.chatbot_ativo(-100, self.db))

    def test_liga_e_desliga(self):
        chatbot._definir_ativo(-100, True, self.db)
        self.assertTrue(chatbot.chatbot_ativo(-100, self.db))
        chatbot._definir_ativo(-100, False, self.db)
        self.assertFalse(chatbot.chatbot_ativo(-100, self.db))


class CooldownTests(unittest.TestCase):
    def setUp(self):
        chatbot._ultima_resposta = {}

    def test_sem_cooldown(self):
        chatbot._ultima_resposta[-100] = 100
        self.assertFalse(chatbot._sem_cooldown(-100, 103))
        self.assertTrue(chatbot._sem_cooldown(-100, 200))


class HistoricoTests(unittest.TestCase):
    def setUp(self):
        chatbot._historico = {}

    def test_mantem_so_as_ultimas_20(self):
        for i in range(25):
            chatbot._registrar_historico(-100, "user", f"msg {i}")
        historico = chatbot._historico[-100]
        self.assertEqual(len(historico), 20)
        self.assertEqual(historico[0]["content"], "msg 5")
        self.assertEqual(historico[-1]["content"], "msg 24")


class RespostaIaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        chatbot._ultima_ia = 0.0
        chatbot._ia_retry_ate = 0.0
        chatbot._ia_falhas = 0
        self._patch_env = patch.dict(os.environ, {"GROQ_API_KEY": "teste"})
        self._patch_env.start()
        self.addCleanup(self._patch_env.stop)

    def _ok(self, texto="Fala!"):
        corpo = json.dumps({"choices": [{"message": {"content": texto}}]})
        return AsyncMock(return_value=(200, corpo))

    async def test_sucesso_devolve_texto(self):
        with patch.object(chatbot, "_chamar_ia", self._ok()):
            self.assertEqual(await chatbot.resposta_ia("oi"), "Fala!")

    async def test_historico_vai_para_ia(self):
        mock = AsyncMock(return_value=(200, json.dumps({"choices": [{"message": {"content": "Fala!"}}]})))
        with patch.object(chatbot, "_chamar_ia", mock):
            historico = [{"role": "user", "content": "SHAND: oi"}, {"role": "assistant", "content": "eai"}, {"role": "user", "content": "SHAND: tudo bem?"}]
            self.assertEqual(await chatbot.resposta_ia("tudo bem?", historico), "Fala!")
        mensagens = mock.call_args.args[0]["messages"]
        self.assertEqual(mensagens[0]["role"], "system")
        self.assertEqual(mensagens[1:], historico)

    async def test_autor_vira_foco_no_sistema(self):
        mock = AsyncMock(return_value=(200, json.dumps({"choices": [{"message": {"content": "Fala!"}}]})))
        with patch.object(chatbot, "_chamar_ia", mock):
            historico = [{"role": "user", "content": "Ana: qual o preco?"},
                         {"role": "user", "content": "Beto: e o jogo ontem?"}]
            await chatbot.resposta_ia("e o jogo ontem?", historico, "Beto")
        sistema = mock.call_args.args[0]["messages"][0]["content"]
        self.assertIn("responda para Beto", sistema)
        self.assertIn("sem misturar", sistema)

    async def test_status_diferente_fica_em_silencio(self):
        with patch.object(chatbot, "_chamar_ia", AsyncMock(return_value=(429, ""))):
            self.assertIsNone(await chatbot.resposta_ia("oi"))

    async def test_erro_de_rede_fica_em_silencio(self):
        with patch.object(chatbot, "_chamar_ia", AsyncMock(side_effect=Exception("boom"))):
            self.assertIsNone(await chatbot.resposta_ia("oi"))

    async def test_limite_bloqueia_segunda_chamada(self):
        mock = self._ok()
        with patch.object(chatbot, "_chamar_ia", mock):
            self.assertEqual(await chatbot.resposta_ia("oi"), "Fala!")
            self.assertIsNone(await chatbot.resposta_ia("oi"))
        self.assertEqual(mock.call_count, 1)

    async def test_usa_groq_com_chave(self):
        corpo = json.dumps({"choices": [{"message": {"content": "Fala!"}}]})
        mock = AsyncMock(return_value=(200, corpo))
        with patch.object(chatbot, "_chamar_ia", mock):
            self.assertEqual(await chatbot.resposta_ia("oi"), "Fala!")
        self.assertEqual(mock.call_count, 1)
        args = mock.call_args.args
        self.assertEqual(args[0]["model"], "openai/gpt-oss-120b")
        self.assertEqual(args[1], chatbot.IA_URL_GROQ)
        self.assertEqual(args[2], {"Authorization": "Bearer teste"})
        self.assertEqual(args[0]["max_tokens"], chatbot.MAX_TOKENS_IA)
        self.assertEqual(args[0]["reasoning_effort"], "low")
        self.assertEqual(args[0]["tools"], [{"type": "browser_search"}])
        mensagens = args[0]["messages"]
        self.assertEqual(len(mensagens), 2)
        self.assertEqual(mensagens[0]["role"], "system")
        self.assertIn("MonkeyBOT", mensagens[0]["content"])
        self.assertEqual(mensagens[1], {"role": "user", "content": "oi"})

    async def test_sem_chave_fica_em_silencio(self):
        mock = self._ok()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GROQ_API_KEY", None)
            with patch.object(chatbot, "_chamar_ia", mock):
                self.assertIsNone(await chatbot.resposta_ia("oi"))
        mock.assert_not_awaited()


def _mensagem(texto, user_id=1, is_bot=False, reply_to=None):
    return NS(text=texto, from_user=NS(id=user_id, is_bot=is_bot), reply_text=AsyncMock(), reply_to_message=reply_to)


def _update(mensagem, chat_id=-100, tipo="supergroup", user_id=2):
    return NS(message=mensagem, effective_chat=NS(id=chat_id, type=tipo),
              effective_user=NS(id=user_id))


class CmdChatbotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "rotina.db")
        self._patch_db = patch.object(chatbot, "DB", self.db)
        self._patch_db.start()
        self.addCleanup(self._patch_db.stop)

    def _bot(self, status="member"):
        return NS(get_chat_member=AsyncMock(return_value=NS(status=status)))

    async def test_privado_recusa(self):
        msg = _mensagem("/chatbot on")
        await chatbot.cmd_chatbot(_update(msg, tipo="private"), NS(bot=self._bot(), args=["on"]))
        self.assertIn("só funciona em grupos", msg.reply_text.call_args.args[0])

    async def test_sem_argumento_mostra_estado(self):
        msg = _mensagem("/chatbot")
        await chatbot.cmd_chatbot(_update(msg), NS(bot=self._bot(), args=[]))
        self.assertIn("desligado", msg.reply_text.call_args.args[0])
        chatbot._definir_ativo(-100, True, self.db)
        msg2 = _mensagem("/chatbot")
        await chatbot.cmd_chatbot(_update(msg2), NS(bot=self._bot(), args=[]))
        self.assertIn("ligado", msg2.reply_text.call_args.args[0])

    async def test_admin_do_grupo_nao_pode_ligar(self):
        bot = self._bot("administrator")
        msg = _mensagem("/chatbot on")
        with patch.dict(os.environ, {"OWNER_ID": "1"}):
            await chatbot.cmd_chatbot(_update(msg, user_id=2), NS(bot=bot, args=["on"]))
        bot.get_chat_member.assert_not_awaited()
        self.assertIn("Só o administrador do bot", msg.reply_text.call_args.args[0])
        self.assertFalse(chatbot.chatbot_ativo(-100, self.db))

    async def test_dono_liga_e_desliga(self):
        msg = _mensagem("/chatbot on")
        with patch.dict(os.environ, {"OWNER_ID": "1"}):
            await chatbot.cmd_chatbot(_update(msg, user_id=1), NS(bot=self._bot("member"), args=["on"]))
        self.assertIn("ligado", msg.reply_text.call_args.args[0])
        self.assertTrue(chatbot.chatbot_ativo(-100, self.db))
        msg2 = _mensagem("/chatbot off")
        with patch.dict(os.environ, {"OWNER_ID": "1"}):
            await chatbot.cmd_chatbot(_update(msg2, user_id=1), NS(bot=self._bot("member"), args=["off"]))
        self.assertIn("desligado", msg2.reply_text.call_args.args[0])
        self.assertFalse(chatbot.chatbot_ativo(-100, self.db))


class ChatbotWatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "rotina.db")
        self._patch_db = patch.object(chatbot, "DB", self.db)
        self._patch_db.start()
        self.addCleanup(self._patch_db.stop)
        chatbot._ultima_resposta = {}
        chatbot._ultima_ia = 0.0
        chatbot._ia_retry_ate = 0.0
        chatbot._ia_falhas = 0
        chatbot._historico = {}
        self._patch_env = patch.dict(os.environ, {"GROQ_API_KEY": "teste"})
        self._patch_env.start()
        self.addCleanup(self._patch_env.stop)

    def _contexto(self):
        return NS(bot=NS(username="monkeydhyegobot", send_chat_action=AsyncMock()))

    async def test_desligado_nao_responde(self):
        msg1 = _mensagem("oi", user_id=1)
        await chatbot.chatbot_watch(_update(msg1), self._contexto())
        self.assertEqual(chatbot._historico, {})
        msg1.reply_text.assert_not_awaited()

    async def test_sem_chamar_nao_responde(self):
        chatbot._definir_ativo(-100, True, self.db)
        msg = _mensagem("qual é a boa?", user_id=2)
        mock = AsyncMock(return_value=(200, json.dumps({"choices": [{"message": {"content": "Fala!"}}]})))
        with patch.object(chatbot, "_chamar_ia", mock):
            await chatbot.chatbot_watch(_update(msg), self._contexto())
        msg.reply_text.assert_not_awaited()
        mock.assert_not_awaited()

    async def test_gpt_chama_a_ia(self):
        chatbot._definir_ativo(-100, True, self.db)
        msg = _mensagem("!gpt qual a capital do Brasil?", user_id=2)
        corpo = json.dumps({"choices": [{"message": {"content": "Brasília."}}]})
        with patch.object(chatbot, "_chamar_ia", AsyncMock(return_value=(200, corpo))):
            await chatbot.chatbot_watch(_update(msg), self._contexto())
        msg.reply_text.assert_awaited_once_with("Brasília.", parse_mode="HTML")

    async def test_mostra_digitando_antes_de_responder(self):
        chatbot._definir_ativo(-100, True, self.db)
        msg = _mensagem("@monkeydhyegobot qual é a boa?", user_id=2)
        contexto = NS(bot=NS(username="monkeydhyegobot", send_chat_action=AsyncMock()))
        corpo = json.dumps({"choices": [{"message": {"content": "Fala!"}}]})
        with patch.object(chatbot, "_chamar_ia", AsyncMock(return_value=(200, corpo))):
            await chatbot.chatbot_watch(_update(msg), contexto)
        self.assertEqual(contexto.bot.send_chat_action.await_count, 2)
        contexto.bot.send_chat_action.assert_awaited_with(chat_id=-100, action="typing")
        msg.reply_text.assert_awaited_once_with("Fala!", parse_mode="HTML")

    async def test_cooldown_bloqueia_resposta(self):
        chatbot._definir_ativo(-100, True, self.db)
        chatbot._ultima_resposta[-100] = time.monotonic()
        msg = _mensagem("@monkeydhyegobot qual é a boa?", user_id=2)
        mock = AsyncMock(return_value=(200, json.dumps({"choices": [{"message": {"content": "Fala!"}}]})))
        with patch.object(chatbot, "_chamar_ia", mock):
            await chatbot.chatbot_watch(_update(msg), self._contexto())
        msg.reply_text.assert_not_awaited()
        mock.assert_not_awaited()

    async def test_usa_ia(self):
        chatbot._definir_ativo(-100, True, self.db)
        msg = _mensagem("@monkeydhyegobot qual é a boa?", user_id=2)
        corpo = json.dumps({"choices": [{"message": {"content": "Fala!"}}]})
        with patch.object(chatbot, "_chamar_ia", AsyncMock(return_value=(200, corpo))):
            await chatbot.chatbot_watch(_update(msg), self._contexto())
        msg.reply_text.assert_awaited_once_with("Fala!", parse_mode="HTML")

    async def test_ia_falha_fica_em_silencio(self):
        chatbot._definir_ativo(-100, True, self.db)
        msg = _mensagem("@monkeydhyegobot qual é a boa?", user_id=2)
        with patch.object(chatbot, "_chamar_ia", AsyncMock(return_value=(429, ""))):
            await chatbot.chatbot_watch(_update(msg), self._contexto())
        msg.reply_text.assert_not_awaited()

    async def test_mensagem_de_bot_ignorada(self):
        chatbot._definir_ativo(-100, True, self.db)
        msg = _mensagem("oi", user_id=99, is_bot=True)
        with patch.object(chatbot, "_chamar_ia", AsyncMock(return_value=(429, ""))):
            await chatbot.chatbot_watch(_update(msg), self._contexto())
        msg.reply_text.assert_not_awaited()
        self.assertEqual(chatbot._historico, {})

    async def test_responde_a_reply_ao_bot_com_ia(self):
        chatbot._definir_ativo(-100, True, self.db)
        msg_bot = _mensagem("oi", user_id=99, is_bot=True)
        msg = _mensagem("e aí?", user_id=2, reply_to=msg_bot)
        contexto = NS(bot=NS(id=99, username="monkeydhyegobot", send_chat_action=AsyncMock()))
        corpo = json.dumps({"choices": [{"message": {"content": "Fala!"}}]})
        with patch.object(chatbot, "_chamar_ia", AsyncMock(return_value=(200, corpo))):
            await chatbot.chatbot_watch(_update(msg), contexto)
        msg.reply_text.assert_awaited_once_with("Fala!", parse_mode="HTML")

    async def test_reply_a_outro_bot_nao_forca_ia(self):
        chatbot._definir_ativo(-100, True, self.db)
        msg_outro_bot = _mensagem("oi", user_id=77, is_bot=True)
        msg = _mensagem("e aí?", user_id=2, reply_to=msg_outro_bot)
        contexto = NS(bot=NS(id=99, username="monkeydhyegobot", send_chat_action=AsyncMock()))
        with patch.object(chatbot, "_chamar_ia", AsyncMock(return_value=(429, ""))):
            await chatbot.chatbot_watch(_update(msg), contexto)
        msg.reply_text.assert_not_awaited()

    async def test_ia_recebe_historico_da_conversa(self):
        chatbot._definir_ativo(-100, True, self.db)
        mock = AsyncMock(return_value=(200, json.dumps({"choices": [{"message": {"content": "Fala!"}}]})))
        with patch.object(chatbot, "_chamar_ia", mock):
            await chatbot.chatbot_watch(_update(_mensagem("oi", user_id=1)), self._contexto())
            await chatbot.chatbot_watch(_update(_mensagem("tudo bem?", user_id=2)), self._contexto())
            msg3 = _mensagem("@monkeydhyegobot e aí?", user_id=1)
            await chatbot.chatbot_watch(_update(msg3), self._contexto())
        mensagens = mock.call_args.args[0]["messages"]
        conteudos = [m["content"] for m in mensagens[1:]]
        self.assertEqual(conteudos, ["alguém: oi", "alguém: tudo bem?", "alguém: @monkeydhyegobot e aí?"])
        msg3.reply_text.assert_awaited_once_with("Fala!", parse_mode="HTML")


class ChatbotCorrecoesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "rotina.db")
        self._patch_db = patch.object(chatbot, "DB", self.db)
        self._patch_db.start()
        self.addCleanup(self._patch_db.stop)
        chatbot._ultima_resposta = {}
        chatbot._ultima_ia = 0.0
        chatbot._ia_retry_ate = 0.0
        chatbot._ia_falhas = 0
        chatbot._historico = {}
        self._patch_env = patch.dict(os.environ, {"GROQ_API_KEY": "teste"})
        self._patch_env.start()
        self.addCleanup(self._patch_env.stop)

    async def test_cooldown_marcado_antes_da_chamada_ia(self):
        chatbot._definir_ativo(-100, True, self.db)
        visto = {}
        corpo = json.dumps({"choices": [{"message": {"content": "Fala!"}}]})

        async def chamar(corpo_ia, url, headers=None):
            visto["cooldown"] = -100 in chatbot._ultima_resposta
            return 200, corpo

        msg = _mensagem("@monkeydhyegobot qual é a boa?", user_id=2)
        contexto = NS(bot=NS(username="monkeydhyegobot", send_chat_action=AsyncMock()))
        with patch.object(chatbot, "_chamar_ia", AsyncMock(side_effect=chamar)):
            await chatbot.chatbot_watch(_update(msg), contexto)
        self.assertTrue(visto["cooldown"])
        msg.reply_text.assert_awaited_once_with("Fala!", parse_mode="HTML")

    async def test_cliente_http_compartilhado_no_mesmo_loop(self):
        instancias = []

        class FakeClient:
            def __init__(self, timeout=None):
                self.is_closed = False
                instancias.append(self)

            async def post(self, url, json=None, headers=None):
                return NS(status_code=200, text="{}")

        chatbot._cliente_ia = None
        chatbot._cliente_ia_loop = None
        try:
            with patch.object(chatbot.httpx, "AsyncClient", FakeClient):
                self.assertEqual(await chatbot._chamar_ia({}, "https://x"), (200, "{}"))
                self.assertEqual(await chatbot._chamar_ia({}, "https://x"), (200, "{}"))
            self.assertEqual(len(instancias), 1)
        finally:
            chatbot._cliente_ia = None
            chatbot._cliente_ia_loop = None


class ChatbotCorrecoes2Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        chatbot._ultima_ia = 0.0
        chatbot._ia_retry_ate = 0.0
        chatbot._ia_falhas = 0
        chatbot._historico = {}
        self._patch_env = patch.dict(os.environ, {"GROQ_API_KEY": "teste"})
        self._patch_env.start()
        self.addCleanup(self._patch_env.stop)

    def test_historico_trunca_cada_mensagem(self):
        chatbot._registrar_historico(-100, "user", "x" * 900)
        self.assertEqual(len(chatbot._historico[-100][0]["content"]), 500)

    async def test_ia_trunca_historico_e_nao_pinga_arroba(self):
        corpo = json.dumps({"choices": [{"message": {"content": "oi @bob"}}]})
        mock = AsyncMock(return_value=(200, corpo))
        historico = [{"role": "user", "content": "x" * 900}]
        with patch.object(chatbot, "_chamar_ia", mock):
            resposta = await chatbot.resposta_ia("oi", historico)
        mensagens = mock.call_args.args[0]["messages"]
        self.assertEqual(len(mensagens[1]["content"]), 500)
        self.assertEqual(resposta, "oi @\u200bbob")

    async def test_erro_groq_loga_status_sem_chave(self):
        with patch.object(chatbot, "_chamar_ia", AsyncMock(return_value=(429, ""))):
            with self.assertLogs(chatbot.logger, level="WARNING") as logs:
                self.assertIsNone(await chatbot.resposta_ia("oi"))
        texto = "\n".join(logs.output)
        self.assertIn("429", texto)
        self.assertNotIn("teste", texto)

    def test_cache_ativo_tem_teto(self):
        antigo = chatbot._ativo_cache
        chatbot._ativo_cache = {}
        try:
            for i in range(600):
                chatbot._guardar_ativo((str(chatbot.DB), i), True)
            self.assertLessEqual(len(chatbot._ativo_cache), 500)
        finally:
            chatbot._ativo_cache = antigo

    async def test_cliente_fecha_ao_trocar_de_loop(self):
        fechados = []

        class FakeClient:
            def __init__(self, timeout=None):
                self.is_closed = False

            async def post(self, url, json=None, headers=None):
                return NS(status_code=200, text="{}")

            async def aclose(self):
                fechados.append(self)
                self.is_closed = True

        antigo = FakeClient()
        chatbot._cliente_ia = antigo
        chatbot._cliente_ia_loop = object()
        try:
            with patch.object(chatbot.httpx, "AsyncClient", FakeClient):
                self.assertEqual(await chatbot._chamar_ia({}, "https://x"), (200, "{}"))
            self.assertEqual(fechados, [antigo])
        finally:
            chatbot._cliente_ia = None
            chatbot._cliente_ia_loop = None


class ChatbotCorrecoes3Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        chatbot._ultima_ia = 0.0
        chatbot._ia_retry_ate = 0.0
        chatbot._ia_falhas = 0
        chatbot._ia_em_andamento = False
        self._patch_env = patch.dict(os.environ, {"GROQ_API_KEY": "teste"})
        self._patch_env.start()
        self.addCleanup(self._patch_env.stop)
        self.addCleanup(setattr, chatbot, "_ia_em_andamento", False)

    def _ok(self, texto="Fala!"):
        corpo = json.dumps({"choices": [{"message": {"content": texto}}]})
        return AsyncMock(return_value=(200, corpo))

    async def test_falha_nao_grava_intervalo_e_permite_retry(self):
        chatbot._ia_retry_ate = 0.0
        chatbot._ia_falhas = 0
        corpo = json.dumps({"choices": [{"message": {"content": "Fala!"}}]})
        for primeira in ((429, ""), Exception("boom"),
                         (200, json.dumps({"choices": [{"message": {"content": "  "}}]}))):
            chatbot._ultima_ia = 0.0
            chatbot._ia_retry_ate = 0.0
            chatbot._ia_falhas = 0
            mock = AsyncMock(side_effect=[primeira, (200, corpo)])
            with patch.object(chatbot, "_chamar_ia", mock):
                self.assertIsNone(await chatbot.resposta_ia("oi"))
                self.assertEqual(chatbot._ultima_ia, 0.0)
                chatbot._ia_retry_ate = 0.0
                self.assertEqual(await chatbot.resposta_ia("oi"), "Fala!")
            self.assertEqual(mock.call_count, 2)
            self.assertGreater(chatbot._ultima_ia, 0.0)

    async def test_sem_chave_nao_grava_intervalo(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GROQ_API_KEY", None)
            self.assertIsNone(await chatbot.resposta_ia("oi"))
        self.assertEqual(chatbot._ultima_ia, 0.0)
        with patch.object(chatbot, "_chamar_ia", self._ok()):
            self.assertEqual(await chatbot.resposta_ia("oi"), "Fala!")

    async def test_chamada_concorrente_nao_duplica_ia(self):
        import asyncio
        comecou = asyncio.Event()
        liberar = asyncio.Event()
        corpo = json.dumps({"choices": [{"message": {"content": "Fala!"}}]})

        async def chamar(corpo_ia, url, headers=None):
            comecou.set()
            await liberar.wait()
            return 200, corpo

        mock = AsyncMock(side_effect=chamar)
        with patch.object(chatbot, "_chamar_ia", mock):
            tarefa = asyncio.create_task(chatbot.resposta_ia("oi"))
            await asyncio.wait_for(comecou.wait(), timeout=5)
            self.assertIsNone(await chatbot.resposta_ia("oi de novo"))
            self.assertEqual(mock.call_count, 1)
            liberar.set()
            self.assertEqual(await asyncio.wait_for(tarefa, timeout=5), "Fala!")
            self.assertIsNone(await chatbot.resposta_ia("oi"))
        self.assertEqual(mock.call_count, 1)
        self.assertFalse(chatbot._ia_em_andamento)

    def test_db_fecha_conexao_em_erro_de_pragma(self):
        class FakeConn:
            def __init__(self):
                self.fechada = False

            def execute(self, sql):
                raise RuntimeError("pragma")

            def close(self):
                self.fechada = True

        conn = FakeConn()
        with patch.object(chatbot.sqlite3, "connect", return_value=conn):
            with self.assertRaises(RuntimeError):
                chatbot._db()
        self.assertTrue(conn.fechada)


class FormatacaoTests(unittest.TestCase):
    def test_negrito_e_italico(self):
        self.assertEqual(chatbot._formatar_resposta("**forte** e *leve*"),
                         "<b>forte</b> e <i>leve</i>")

    def test_underscore_em_nome_nao_quebra(self):
        self.assertEqual(chatbot._formatar_resposta("usa config_final_v2.py e !gpt_teste"),
                         "usa config_final_v2.py e !gpt_teste")

    def test_asterisco_solto_nao_quebra(self):
        self.assertEqual(chatbot._formatar_resposta("sao 2 * 3 = 6"), "sao 2 * 3 = 6")

    def test_html_da_ia_e_escapado(self):
        self.assertEqual(chatbot._formatar_resposta("a <b>tag</b> & cia"),
                         "a &lt;b&gt;tag&lt;/b&gt; &amp; cia")

    def test_codigo_e_link(self):
        self.assertEqual(chatbot._formatar_resposta("roda `ls -la` e veja [aqui](https://exemplo.com/a_b)"),
                         'roda <code>ls -la</code> e veja <a href="https://exemplo.com/a_b">aqui</a>')

    def test_texto_puro_sem_marcacao(self):
        self.assertEqual(chatbot._texto_puro("**forte** e *leve* com `codigo`"),
                         "forte e leve com codigo")
