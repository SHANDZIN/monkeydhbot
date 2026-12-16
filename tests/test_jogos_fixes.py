import asyncio
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import TelegramError

import lobby
from games import damas, forca, memoria, minas, persistencia, scores, velha
from misc import help as helpmod


def query_update(data, uid=1):
    query = NS(data=data, from_user=NS(id=uid, first_name="Teste"),
               message=NS(chat=NS(id=10), chat_id=10, message_id=20, delete=AsyncMock()),
               answer=AsyncMock(), edit_message_text=AsyncMock())
    return NS(callback_query=query), query


def jogo_forca(palavra="BANANA", criado=None):
    jogo = forca.JogoDaForca.__new__(forca.JogoDaForca)
    jogo.arquivo = None
    jogo.tema_nome = None
    jogo.palavras = []
    jogo.palavra_secreta = palavra
    jogo.letras_corretas = set()
    jogo.letras_erradas = set()
    jogo.tentativas_maximas = 6
    jogo.dicas_restantes = 2
    jogo.jogo_encerrado = False
    jogo.letras_disponiveis = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    jogo.owner_id = 1
    jogo.owner_nome = "Teste"
    jogo.msg_id = 20
    jogo.chat_id = 10
    jogo.created_at = time.time() if criado is None else criado
    jogo.finished_at = None
    jogo.modo = "solo"
    jogo.pontos = {}
    jogo.vencedor_id = 0
    jogo.vencedor_nome = ""
    jogo.participantes = {}
    jogo.placar_pendente = []
    jogo.placar_registrado = False
    return jogo


class DamasCadeiaTests(unittest.IsolatedAsyncioTestCase):
    async def test_clicar_na_peca_travada_so_responde(self):
        board = [" "] * 64
        board[24] = "w"
        board[33] = "b"
        board[1] = "b"
        game = {"owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": 2, "b_nome": "B",
                "board": board, "turn": "w", "sel": 24, "travada": 24, "sem_cap": 0,
                "status": "playing", "resultado": "", "bot": False, "diff": "normal",
                "criado_em": time.time()}
        update, query = query_update("dm_tok_s24")
        with patch.object(damas, "jogos_damas", {"tok": game}), \
                patch.object(damas, "_salvar_jogo", Mock()):
            await damas.callback_damas(update, NS())
        query.edit_message_text.assert_not_awaited()
        self.assertIn("captura", query.answer.call_args.args[0])
        self.assertEqual(game["sel"], 24)


class PersistenciaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "jogos.db")
        persistencia._SCHEMA.discard(self.path)

    def tearDown(self):
        persistencia._SCHEMA.discard(self.path)
        self.tmp.cleanup()

    def _inserir(self, tok, estado):
        conn = sqlite3.connect(self.path)
        conn.execute("INSERT OR REPLACE INTO jogos (tok, estado, ts) VALUES (?,?,?)",
                     (tok, estado, time.time()))
        conn.commit()
        conn.close()

    def test_linha_invalida_e_expirada_nao_derrubam_restauracao(self):
        agora = time.time()
        for tok, criado in (("v1", agora - 100), ("v2", agora - 10), ("v3", agora - 1)):
            persistencia.salvar(self.path, tok, {"status": "playing", "criado_em": criado})
        self._inserir("tipo", '{"status": "playing", "criado_em": "ontem"}')
        self._inserir("status", '{"status": "x", "criado_em": %r}' % agora)
        self._inserir("quebrado", "{")
        persistencia.salvar(self.path, "velho",
                            {"status": "menu", "criado_em": agora - 10000})
        jogos = persistencia.carregar(self.path, 3600)
        self.assertEqual(list(jogos), ["v1", "v2", "v3"])
        conn = sqlite3.connect(self.path)
        restantes = {row[0] for row in conn.execute("SELECT tok FROM jogos")}
        conn.close()
        self.assertEqual(restantes, {"v1", "v2", "v3"})
        destino = {}
        persistencia.restaurar(self.path, 3600, destino, limite=2)
        self.assertEqual(list(destino), ["v2", "v3"])
        conn = sqlite3.connect(self.path)
        restantes = {row[0] for row in conn.execute("SELECT tok FROM jogos")}
        conn.close()
        self.assertEqual(restantes, {"v2", "v3"})


class ForcaPersistenciaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = forca.FORCA_JOGOS_DB
        forca.FORCA_JOGOS_DB = os.path.join(self.tmp.name, "forca_jogos.db")
        forca._FORCA_JOGOS_SCHEMA.clear()
        self.old_ativos = forca.jogos_ativos
        forca.jogos_ativos = {}

    def tearDown(self):
        forca.FORCA_JOGOS_DB = self.old_db
        forca._FORCA_JOGOS_SCHEMA.clear()
        forca.jogos_ativos = self.old_ativos
        self.tmp.cleanup()

    def _salvar(self, owner, criado):
        jogo = jogo_forca(criado=criado)
        jogo.owner_id = owner
        forca._salvar_jogo_forca(jogo)

    def test_invalida_expirada_e_cap_na_restauracao(self):
        agora = time.time()
        self._salvar(42, agora - 10)
        self._salvar(44, agora - 10000)
        conn = sqlite3.connect(forca.FORCA_JOGOS_DB)
        conn.execute(
            "INSERT INTO jogos (owner_id, chat_id, msg_id, palavra, created) VALUES (?,?,?,?,?)",
            (43, 10, 20, "BANANA", "ontem"))
        conn.commit()
        conn.close()
        forca.restaurar_jogos_forca()
        self.assertEqual(list(forca.jogos_ativos), [42])
        conn = sqlite3.connect(forca.FORCA_JOGOS_DB)
        restantes = {row[0] for row in conn.execute("SELECT owner_id FROM jogos")}
        conn.close()
        self.assertEqual(restantes, {42})
        self._salvar(45, agora - 1)
        forca.jogos_ativos = {}
        with patch.object(forca, "MAX_JOGOS_FORCA", 1):
            forca.restaurar_jogos_forca()
        self.assertEqual(list(forca.jogos_ativos), [45])
        conn = sqlite3.connect(forca.FORCA_JOGOS_DB)
        restantes = {row[0] for row in conn.execute("SELECT owner_id FROM jogos")}
        conn.close()
        self.assertEqual(restantes, {45})


class CapTests(unittest.TestCase):
    def test_aparar_nao_evicta_playing_e_passa_do_cap_se_todos_playing(self):
        agora = time.time()
        jogos = {"p1": {"status": "playing", "criado_em": agora},
                 "menu": {"status": "menu", "criado_em": agora},
                 "p2": {"status": "playing", "criado_em": agora}}
        apagados = []
        persistencia.aparar(jogos, 2, 3600, apagados.append)
        self.assertEqual(list(jogos), ["p1", "p2"])
        self.assertEqual(apagados, ["menu"])
        persistencia.aparar(jogos, 1, 3600, apagados.append)
        self.assertEqual(list(jogos), ["p1", "p2"])

    def test_cap_lobby_mantem_o_mais_novo(self):
        donos = {(10, i): i for i in range(201)}
        ts = {(10, i): time.time() for i in range(201)}
        with patch.object(lobby, "donos_lobby", donos), \
                patch.object(lobby, "_donos_lobby_ts", ts):
            lobby._aparar_lobby((10, 200))
        self.assertEqual(len(donos), 200)
        self.assertIn((10, 200), donos)
        self.assertNotIn((10, 0), donos)

    def test_aparar_forca_so_evicta_encerrado(self):
        agora = time.time()
        ativos = {1: NS(jogo_encerrado=False, created_at=agora, finished_at=None),
                  2: NS(jogo_encerrado=True, created_at=agora, finished_at=agora)}
        with patch.object(forca, "jogos_ativos", ativos), \
                patch.object(forca, "MAX_JOGOS_FORCA", 1), \
                patch.object(forca, "_apagar_jogo_forca", Mock()) as apagar:
            forca.aparar_forca()
        self.assertEqual(list(ativos), [1])
        apagar.assert_called_once_with(2)
        ativos[2] = NS(jogo_encerrado=False, created_at=agora, finished_at=None)
        with patch.object(forca, "jogos_ativos", ativos), \
                patch.object(forca, "MAX_JOGOS_FORCA", 1):
            forca.aparar_forca()
        self.assertEqual(sorted(ativos), [1, 2])


class MenuSemDonoTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_forca_sem_dono_expira(self):
        update, query = query_update("f_solo")
        with patch.object(forca, "menus_forca", {}) as menus, \
                patch.object(forca, "jogos_ativos", {}):
            await forca.callback_forca(update, NS())
        self.assertEqual(menus, {})
        query.edit_message_text.assert_not_awaited()
        self.assertIn("expirado", query.answer.call_args.args[0])

    async def test_novo_jogo_sem_jogo_expira(self):
        update, query = query_update("novo_jogo")
        with patch.object(forca, "menus_forca", {}) as menus, \
                patch.object(forca, "jogos_ativos", {}):
            await forca.callback_forca(update, NS())
        self.assertEqual(menus, {})
        query.edit_message_text.assert_not_awaited()
        self.assertIn("expirou", query.answer.call_args.args[0])

    async def test_help_sem_dono_expira(self):
        update, query = query_update("help_yt")
        with patch.object(helpmod, "_owners", {}) as owners:
            await helpmod.help_callback(update, NS())
        self.assertEqual(owners, {})
        query.edit_message_text.assert_not_awaited()
        self.assertIn("expirado", query.answer.call_args.args[0])


class ForcaOrdemTests(unittest.IsolatedAsyncioTestCase):
    async def _rodar(self, data, jogo):
        update, query = query_update(data)
        ordem = []

        async def edit(*args, **kwargs):
            ordem.append("edit")

        query.edit_message_text = AsyncMock(side_effect=edit)
        with patch.object(forca, "jogos_ativos", {1: jogo}), \
                patch.object(forca, "menus_forca", {}), \
                patch.object(forca, "_salvar_jogo_forca",
                             side_effect=lambda j: ordem.append("salvar")):
            await forca.callback_forca(update, NS())
        return query, ordem

    async def test_letra_salva_antes_do_edit_e_renova_ttl(self):
        antigo = time.time() - forca.TTL_FORCA + 100
        jogo = jogo_forca(criado=antigo)
        _, ordem = await self._rodar("letra_B", jogo)
        self.assertEqual(ordem, ["salvar", "edit"])
        self.assertGreater(jogo.created_at, antigo + 1000)

    async def test_dica_salva_antes_do_edit_e_renova_ttl(self):
        antigo = time.time() - forca.TTL_FORCA + 100
        jogo = jogo_forca(criado=antigo)
        _, ordem = await self._rodar("dica", jogo)
        self.assertEqual(ordem, ["salvar", "edit"])
        self.assertGreater(jogo.created_at, antigo + 1000)

    async def test_edit_final_falha_responde_resultado(self):
        jogo = jogo_forca(palavra="B")
        update, query = query_update("letra_B")
        query.edit_message_text = AsyncMock(side_effect=TelegramError("offline"))
        with patch.object(forca, "jogos_ativos", {1: jogo}), \
                patch.object(forca, "menus_forca", {}), \
                patch.object(forca, "_salvar_jogo_forca", Mock()) as salvar:
            await forca.callback_forca(update, NS())
        salvar.assert_called_once()
        self.assertIn("Parabéns", query.answer.call_args.args[0])
        self.assertTrue(query.answer.call_args.kwargs["show_alert"])


class EditFinalTests(unittest.IsolatedAsyncioTestCase):
    async def test_velha_vitoria_com_edit_falho_responde_resultado(self):
        antigo = time.time() - velha.TTL_SEGUNDOS + 100
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": 2, "o_nome": "B",
                "board": ["X", "X", " ", "O", "O", " ", " ", " ", " "], "turn": "X",
                "status": "playing", "resultado": "", "bot": False, "diff": "normal",
                "criado_em": antigo}
        update, query = query_update("vh_tok_c2")
        query.edit_message_text = AsyncMock(side_effect=TelegramError("offline"))
        with patch.object(velha, "jogos_velha", {"tok": game}), \
                patch.object(velha, "_salvar_jogo", Mock()), \
                patch.object(velha, "_reg", Mock(return_value=True)):
            await velha.callback_velha(update, NS())
        self.assertEqual(game["status"], "over")
        self.assertGreater(game["criado_em"], antigo + 1000)
        self.assertIn("venceu", query.answer.call_args.args[0])

    async def test_damas_desistencia_com_edit_falho_responde_resultado(self):
        game = {"owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": 2, "b_nome": "B",
                "board": damas._tabuleiro_novo(), "turn": "w", "sel": None, "travada": None,
                "sem_cap": 0, "status": "playing", "resultado": "", "bot": False,
                "diff": "normal", "criado_em": time.time()}
        update, query = query_update("dm_tok_resign")
        query.edit_message_text = AsyncMock(side_effect=TelegramError("offline"))
        with patch.object(damas, "jogos_damas", {"tok": game}), \
                patch.object(damas, "_salvar_jogo", Mock()), \
                patch.object(damas, "_reg", Mock(return_value=True)):
            await damas.callback_damas(update, NS())
        self.assertEqual(game["status"], "over")
        self.assertIn("venceu", query.answer.call_args.args[0])

    async def test_minas_explosao_com_edit_falho_responde_resultado(self):
        game = {"uid": 1, "nome": "A", "minas": {0, 20, 21, 22, 23}, "abertas": set(),
                "flags": set(), "flag": False, "inicio": time.time(), "status": "playing",
                "resultado": "", "criado_em": time.time()}
        update, query = query_update("mi_tok_s0")
        query.edit_message_text = AsyncMock(side_effect=TelegramError("offline"))
        with patch.object(minas, "jogos_minas", {"tok": game}), \
                patch.object(minas, "_salvar_jogo", Mock()):
            await minas.callback_minas(update, NS())
        self.assertEqual(game["status"], "over")
        self.assertIn("BOOM", query.answer.call_args.args[0])


class TtlAtividadeTests(unittest.IsolatedAsyncioTestCase):
    async def test_join_renova_velha_e_damas(self):
        antigo = time.time() - 7000
        game_v = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": None, "o_nome": None,
                  "board": [" "] * 9, "turn": "X", "status": "lobby", "resultado": "",
                  "bot": False, "diff": "normal", "criado_em": antigo}
        update, _ = query_update("vh_tok_join", uid=2)
        with patch.object(velha, "jogos_velha", {"tok": game_v}), \
                patch.object(velha, "_salvar_jogo", Mock()):
            await velha.callback_velha(update, NS())
        self.assertGreater(game_v["criado_em"], antigo + 1000)
        game_d = {"owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": None, "b_nome": None,
                  "board": damas._tabuleiro_novo(), "turn": "w", "sel": None, "travada": None,
                  "sem_cap": 0, "status": "lobby", "resultado": "", "bot": False,
                  "diff": "normal", "criado_em": antigo}
        update, _ = query_update("dm_tok_join", uid=2)
        with patch.object(damas, "jogos_damas", {"tok": game_d}), \
                patch.object(damas, "_salvar_jogo", Mock()):
            await damas.callback_damas(update, NS())
        self.assertGreater(game_d["criado_em"], antigo + 1000)

    async def test_jogada_renova_memoria_e_minas(self):
        antigo = time.time() - 7000
        game_m = {"uid": 1, "nome": "A", "baralho": ["🍎", "🍎"] + ["❓"] * 14,
                  "ok": set(), "abertas": [], "fechar": (), "jogadas": 0,
                  "inicio": antigo, "status": "playing", "resultado": "",
                  "criado_em": antigo, "_turn": 0}
        update, _ = query_update("mm_tok_c0:0")
        with patch.object(memoria, "jogos_mem", {"tok": game_m}), \
                patch.object(memoria, "_salvar_jogo", Mock()), \
                patch.object(memoria, "_agendar_view", Mock()):
            await memoria.callback_memoria(update, NS())
        self.assertGreater(game_m["criado_em"], antigo + 1000)
        game_i = {"uid": 1, "nome": "A", "minas": {20, 21, 22, 23, 24},
                  "abertas": set(range(1, 19)), "flags": set(), "flag": False,
                  "inicio": antigo, "status": "playing", "resultado": "",
                  "criado_em": antigo}
        update, _ = query_update("mi_tok_s0")
        with patch.object(minas, "jogos_minas", {"tok": game_i}), \
                patch.object(minas, "_salvar_jogo", Mock()):
            await minas.callback_minas(update, NS())
        self.assertGreater(game_i["criado_em"], antigo + 1000)



class PersistenciaHashTests(unittest.TestCase):
    def test_salvar_igual_pula_e_mudanca_grava(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "j.db")
            persistencia._SCHEMA.discard(path)
            estado = {"status": "menu", "criado_em": time.time()}
            self.assertTrue(persistencia.salvar(path, "tok", estado))
            conn = sqlite3.connect(path)
            conn.execute("DELETE FROM jogos WHERE tok='tok'")
            conn.commit()
            conn.close()
            self.assertTrue(persistencia.salvar(path, "tok", estado))
            conn = sqlite3.connect(path)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jogos").fetchone()[0], 0)
            conn.close()
            estado["status"] = "playing"
            self.assertTrue(persistencia.salvar(path, "tok", estado))
            conn = sqlite3.connect(path)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jogos").fetchone()[0], 1)
            conn.close()
            persistencia._SCHEMA.discard(path)


class SchemaRestauracaoTests(unittest.TestCase):
    def _restaurar(self, module, destino_nome, jogos):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "j.db")
            persistencia._SCHEMA.discard(path)
            for tok, g in jogos.items():
                persistencia.salvar(path, tok, g)
            destino = {}
            with patch.object(module, "JOGOS_DB", path), \
                    patch.object(module, destino_nome, destino):
                getattr(module, [n for n in dir(module)
                                 if n.startswith("restaurar_jogos_")][0])()
            persistencia._SCHEMA.discard(path)
            return destino

    def test_schema_invalido_descarta_por_jogo(self):
        agora = time.time()
        base_v = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": None, "o_nome": None,
                  "board": [" "] * 9, "turn": "X", "status": "menu", "resultado": "",
                  "bot": False, "diff": "normal", "criado_em": agora}
        destino = self._restaurar(velha, "jogos_velha", {
            "ok": base_v, "board": {**base_v, "board": [" "] * 8},
            "peca": {**base_v, "board": ["Z"] * 9},
            "turno": {**base_v, "turn": "Z"}})
        self.assertEqual(list(destino), ["ok"])
        base_m = {"uid": 1, "nome": "A", "minas": {1, 2, 3, 4, 5}, "abertas": {0}, "flags": set(),
                  "flag": False, "inicio": agora, "status": "playing", "resultado": "",
                  "criado_em": agora}
        destino = self._restaurar(minas, "jogos_minas", {
            "ok": base_m, "sobrepoe": {**base_m, "flags": {0}},
            "fora": {**base_m, "abertas": {25}}, "tipo": {**base_m, "abertas": [0]}})
        self.assertEqual(list(destino), ["ok"])
        base_mm = {"uid": 1, "nome": "A", "baralho": memoria.PARES * 2, "ok": set(),
                   "abertas": [], "fechar": [], "jogadas": 0, "inicio": agora,
                   "status": "playing", "resultado": "", "criado_em": agora, "_turn": 0}
        destino = self._restaurar(memoria, "jogos_mem", {
            "ok": base_mm, "curto": {**base_mm, "baralho": ["🍎"]},
            "ok_tipo": {**base_mm, "ok": [0, 1]},
            "abertas": {**base_mm, "abertas": [0, 0]}})
        self.assertEqual(list(destino), ["ok"])
        base_d = {"owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": None, "b_nome": None,
                  "board": damas._tabuleiro_novo(), "turn": "w", "sel": None,
                  "travada": None, "sem_cap": 0, "status": "menu", "resultado": "",
                  "bot": False, "diff": "normal", "criado_em": agora}
        destino = self._restaurar(damas, "jogos_damas", {
            "ok": base_d, "sel": {**base_d, "sel": 64},
            "board": {**base_d, "board": [" "] * 63}})
        self.assertEqual(list(destino), ["ok"])


class TokenTests(unittest.TestCase):
    def test_token_8_hex_sem_colisao(self):
        valores = iter([NS(hex="aaaaaaaa" + "0" * 24), NS(hex="bbbbbbbb" + "0" * 24)])
        with patch.object(velha, "jogos_velha", {"aaaaaaaa": {}}), \
                patch.object(velha.uuid, "uuid4", side_effect=lambda: next(valores)):
            self.assertEqual(velha._novo_token(), "bbbbbbbb")
        self.assertEqual(len(minas._novo_token()), 8)


class ScoresTests(unittest.TestCase):
    def test_nome_none_nao_apaga_e_desempate_por_derrotas(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "s.db")
            scores._SCORES_SCHEMA_PATHS.discard(path)
            self.assertTrue(scores.register(path, [(1, "Ana", "v"), (2, "Bia", "v")]))
            self.assertTrue(scores.register(path, [(1, None, "d")]))
            self.assertTrue(scores.register(path, [(2, None, "e"), (1, None, "e")]))
            rows = scores.leaderboard(path)
            self.assertEqual(rows[0][0], "Bia")
            self.assertEqual(rows[1], ("Ana", 1, 1, 1))
            scores._SCORES_SCHEMA_PATHS.discard(path)


class MinasBandeiraTests(unittest.IsolatedAsyncioTestCase):
    async def test_bandeira_em_casa_aberta_so_responde(self):
        criado = time.time() - 100
        game = {"uid": 1, "nome": "A", "minas": {20, 21, 22, 23, 24}, "abertas": {0},
                "flags": set(), "flag": True, "inicio": criado, "status": "playing",
                "resultado": "", "criado_em": criado}
        update, query = query_update("mi_tok_s0")
        with patch.object(minas, "jogos_minas", {"tok": game}), \
                patch.object(minas, "_salvar_jogo", Mock()):
            await minas.callback_minas(update, NS())
        query.edit_message_text.assert_not_awaited()
        self.assertIn("aberta", query.answer.call_args.args[0])
        self.assertEqual(game["criado_em"], criado)


class PlacarOrdemTests(unittest.IsolatedAsyncioTestCase):
    async def test_velha_persiste_fim_antes_do_placar(self):
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": 2, "o_nome": "B",
                "board": ["X", "X", " ", "O", "O", " ", " ", " ", " "], "turn": "X",
                "status": "playing", "resultado": "", "bot": False, "diff": "normal",
                "criado_em": time.time()}
        update, query = query_update("vh_tok_c2")
        ordem = []
        with patch.object(velha, "jogos_velha", {"tok": game}), \
                patch.object(velha, "_salvar_jogo",
                             side_effect=lambda t, g: ordem.append(
                                 ("salvar", g.get("placar_registrado"))) or True), \
                patch.object(velha, "_reg",
                             side_effect=lambda *r: ordem.append(("reg", r)) or True):
            await velha.callback_velha(update, NS())
        self.assertEqual(ordem[0], ("salvar", True))
        self.assertEqual(ordem[1][0], "reg")
        self.assertTrue(game["placar_registrado"])
        self.assertEqual(game["placar_pendente"], [])


class ForcaVersusTests(unittest.TestCase):
    def test_derrota_coletiva_registra_participantes(self):
        jogo = jogo_forca(palavra="BANANA")
        jogo.modo = "versus"
        jogo.letras_erradas = set("CDEFG")
        jogo.participantes = {2: "Bia"}
        jogo.tentar_letra("H", uid=3, nome="Cid")
        self.assertTrue(jogo.jogo_encerrado)
        self.assertEqual({tuple(r) for r in jogo.placar_pendente},
                         {(2, "Bia", "d"), (3, "Cid", "d")})

    def test_dica_versus_vence_quem_tem_pontos(self):
        jogo = jogo_forca(palavra="AB")
        jogo.modo = "versus"
        jogo.letras_corretas = {"A"}
        jogo.pontos = {2: ["Bia", 1]}
        jogo.participantes = {2: "Bia"}
        msg, _ = jogo.usar_dica(uid=3, nome="Cid")
        self.assertIn("Bia", msg)
        self.assertIn([2, "Bia", "v"], jogo.placar_pendente)
        self.assertIn([3, "Cid", "d"], jogo.placar_pendente)

    def test_palavras_cache_e_dedupe(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "palavras.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write("banana\nBANANA\n uva \n")
            self.assertEqual(forca._carregar_palavras(path), ("BANANA", "UVA"))
            os.remove(path)
            with self.assertRaises(OSError):
                forca._carregar_palavras(path)


class ForcaNovoJogoErroTests(unittest.IsolatedAsyncioTestCase):
    async def test_erro_arquivo_mantem_jogo_antigo(self):
        jogo = jogo_forca()
        jogo.jogo_encerrado = True
        jogo.arquivo = "/nonexistent/palavras.txt"
        update, query = query_update("novo_jogo")
        with patch.object(forca, "jogos_ativos", {1: jogo}), \
                patch.object(forca, "menus_forca", {}):
            await forca.callback_forca(update, NS())
            self.assertIs(forca.jogos_ativos[1], jogo)
        self.assertIn("Erro ao carregar palavras", query.answer.call_args.args[0])


class LobbyTtlTests(unittest.IsolatedAsyncioTestCase):
    async def test_lobby_expirado_e_voltar_so_registra_apos_edit(self):
        update, query = query_update("lb_velha")
        with patch.object(lobby, "donos_lobby", {(10, 20): 1}), \
                patch.object(lobby, "_donos_lobby_ts", {(10, 20): time.time() - 99999}):
            await lobby.callback_lobby(update, NS())
            self.assertNotIn((10, 20), lobby.donos_lobby)
        update, query = query_update("lb_velha")
        query.edit_message_text = AsyncMock(side_effect=TelegramError("offline"))
        with patch.object(lobby, "donos_lobby", {}), \
                patch.object(lobby, "_donos_lobby_ts", {}):
            with self.assertRaises(TelegramError):
                await lobby.voltar_lobby(query, 1)
            self.assertEqual(lobby.donos_lobby, {})

    async def test_menu_forca_expirado(self):
        update, query = query_update("f_solo")
        menus = {(10, 20): {"owner": 1, "criado_em": time.time() - 99999}}
        with patch.object(forca, "menus_forca", menus), \
                patch.object(forca, "jogos_ativos", {}):
            await forca.callback_forca(update, NS())
        self.assertEqual(menus, {})
        self.assertIn("expirado", query.answer.call_args.args[0])


class RevancheLobbyTests(unittest.IsolatedAsyncioTestCase):
    async def test_qualquer_jogador_volta_ao_lobby_no_fim(self):
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": 2, "o_nome": "B",
                "board": ["X"] * 9, "turn": "X", "status": "over", "resultado": "fim",
                "bot": False, "diff": "normal", "criado_em": time.time()}
        update, query = query_update("vh_tok_lobby", uid=2)
        with patch.object(velha, "jogos_velha", {"tok": game}), \
                patch.object(velha, "_apagar_jogo", Mock(return_value=True)), \
                patch.object(lobby, "voltar_lobby", AsyncMock()) as voltar:
            await velha.callback_velha(update, NS())
        voltar.assert_awaited_once()
        self.assertEqual(voltar.call_args.args[1], 2)


class MemoriaRitmoTests(unittest.IsolatedAsyncioTestCase):
    async def test_bloqueio_e_por_chat_e_intervalo_decai(self):
        with patch.object(memoria, "_ritmo_chat", {}), \
                patch.object(memoria, "_bloqueado_chat",
                             {10: time.monotonic() + 60}):
            await asyncio.wait_for(memoria._esperar_edicao(20), 1)
        game = {"uid": 1, "nome": "A", "baralho": memoria.PARES * 2, "ok": set(),
                "abertas": [0], "fechar": [], "jogadas": 0, "inicio": time.time(),
                "status": "playing", "resultado": "", "criado_em": time.time(),
                "_turn": 0, "_revision": 1, "_rendered": 0}
        update, query = query_update("mm_tok_c0:0")
        game["_query"] = query
        with patch.object(memoria, "jogos_mem", {"tok": game}), \
                patch.object(memoria, "_ritmo_chat", {10: (0.0, 3.3)}), \
                patch.object(memoria, "_bloqueado_chat", {}), \
                patch.object(memoria, "AGRUPAR_CLIQUES", 0):
            await memoria._renderizar(game, "tok")
            self.assertLess(memoria._ritmo_chat[10][1], 3.3)
            self.assertGreaterEqual(memoria._ritmo_chat[10][1],
                                    memoria.INTERVALO_EDICAO)

    async def test_esconder_par_persiste(self):
        token = object()
        game = {"uid": 1, "nome": "A", "baralho": memoria.PARES * 2, "ok": set(),
                "abertas": [0, 1], "fechar": (0, 1), "jogadas": 1,
                "inicio": time.time(), "status": "playing", "resultado": "",
                "criado_em": time.time(), "_turn": 0, "_pair_token": token,
                "_visible_pair": token}
        update, query = query_update("mm_tok_c0:0")
        game["_query"] = query
        with patch.object(memoria, "jogos_mem", {"tok": game}), \
                patch.object(memoria, "TEMPO_PAR", 0), \
                patch.object(memoria, "_salvar_jogo", Mock(return_value=True)) as salvar, \
                patch.object(memoria, "_agendar_view", Mock()):
            await memoria._esconder_par(game, "tok", token)
        salvar.assert_called_once()
        self.assertEqual(game["abertas"], [])
        self.assertEqual(game["fechar"], ())


class DamasCacheTests(unittest.TestCase):
    def test_gen_passos_cacheia_render(self):
        board = damas._tabuleiro_novo()
        damas._PASSOS_CACHE.clear()
        original = damas._passos_brutos
        chamadas = []
        def contando(b, lado, travada=None):
            chamadas.append(1)
            return original(b, lado, travada)
        with patch.object(damas, "_passos_brutos", contando):
            damas._gen_passos(board, "w")
            damas._gen_passos(board, "w")
        self.assertEqual(len(chamadas), 1)
        damas._PASSOS_CACHE.clear()


class PlacarPendenteBloqueioTests(unittest.IsolatedAsyncioTestCase):
    async def test_velha_revanche_e_lobby_nao_descartam_pendente(self):
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": 2, "o_nome": "B",
                "board": ["X"] * 9, "turn": "X", "status": "over", "resultado": "fim",
                "bot": False, "diff": "normal", "criado_em": time.time(),
                "placar_pendente": [[1, "A", "v"], [2, "B", "d"]],
                "placar_registrado": False}
        for act in ("rematch", "lobby"):
            update, query = query_update(f"vh_tok_{act}")
            with patch.object(velha, "jogos_velha", {"tok": game}), \
                    patch.object(velha, "_salvar_jogo", Mock(return_value=True)), \
                    patch.object(velha, "_reg", Mock(return_value=False)):
                await velha.callback_velha(update, NS())
            self.assertEqual(game["status"], "over")
            self.assertEqual(len(game["placar_pendente"]), 2)
            self.assertIn("Não consegui salvar", query.answer.call_args.args[0])

    async def test_minas_novo_jogo_nao_descarta_pendente(self):
        game = {"uid": 1, "nome": "A", "minas": {20, 21, 22, 23, 24},
                "abertas": set(range(20)), "flags": set(), "flag": False,
                "inicio": time.time(), "status": "over", "resultado": "fim",
                "criado_em": time.time(), "placar_pendente": [1, "A", 10],
                "placar_registrado": False}
        update, query = query_update("mi_tok_go")
        with patch.object(minas, "jogos_minas", {"tok": game}), \
                patch.object(minas, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(minas, "_salva_recorde",
                             side_effect=sqlite3.OperationalError("locked")):
            await minas.callback_minas(update, NS())
        self.assertEqual(game["status"], "over")
        self.assertEqual(game["placar_pendente"], [1, "A", 10])
        self.assertIn("Não consegui salvar", query.answer.call_args.args[0])

    async def test_memoria_cancelar_nao_descarta_pendente(self):
        game = {"uid": 1, "nome": "A", "baralho": memoria.PARES * 2,
                "ok": set(range(16)), "abertas": [], "fechar": (), "jogadas": 8,
                "inicio": time.time(), "status": "over", "resultado": "fim",
                "criado_em": time.time(), "placar_pendente": [1, "A", 8, 10],
                "placar_registrado": False, "_revision": 0, "_saved_revision": 0}
        update, query = query_update("mm_tok_cancel")
        with patch.object(memoria, "jogos_mem", {"tok": game}), \
                patch.object(memoria, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(memoria, "_salva_recorde",
                             side_effect=sqlite3.OperationalError("locked")):
            await memoria.callback_memoria(update, NS())
            self.assertIn("tok", memoria.jogos_mem)
        query.message.delete.assert_not_awaited()
        self.assertEqual(game["placar_pendente"], [1, "A", 8, 10])

    async def test_forca_novo_jogo_nao_descarta_pendente(self):
        jogo = jogo_forca()
        jogo.jogo_encerrado = True
        jogo.modo = "versus"
        jogo.placar_pendente = [[1, "Teste", "d"]]
        update, query = query_update("novo_jogo")
        with patch.object(forca, "jogos_ativos", {1: jogo}), \
                patch.object(forca, "menus_forca", {}), \
                patch.object(forca, "_salvar_jogo_forca", Mock(return_value=True)), \
                patch.object(forca, "register", Mock(return_value=False)):
            await forca.callback_forca(update, NS())
            self.assertIs(forca.jogos_ativos[1], jogo)
        self.assertEqual(jogo.placar_pendente, [[1, "Teste", "d"]])
        self.assertIn("Não consegui salvar", query.answer.call_args.args[0])


class PersistenciaGeracaoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "jogos.db")
        persistencia._SCHEMA.discard(self.path)
        persistencia._APAGAR_PENDENTES.clear()

    def tearDown(self):
        persistencia._SCHEMA.discard(self.path)
        persistencia._APAGAR_PENDENTES.clear()
        self.tmp.cleanup()

    def test_save_velho_nao_ressuscita_apagado(self):
        estado = {"status": "menu", "criado_em": time.time()}
        self.assertTrue(persistencia.salvar(self.path, "tok", estado))
        geracao = persistencia.geracao(self.path, "tok")
        self.assertTrue(persistencia.apagar(self.path, "tok"))
        self.assertTrue(persistencia.salvar(self.path, "tok", estado, geracao))
        self.assertEqual(persistencia.carregar(self.path, 3600), {})

    def test_token_colide_com_banco(self):
        persistencia.salvar(self.path, "aaaaaaaa",
                            {"status": "menu", "criado_em": time.time()})
        valores = iter([NS(hex="aaaaaaaa" + "0" * 24),
                        NS(hex="bbbbbbbb" + "0" * 24)])
        with patch.object(velha, "JOGOS_DB", self.path), \
                patch.object(velha, "jogos_velha", {}), \
                patch.object(velha.uuid, "uuid4", side_effect=lambda: next(valores)):
            self.assertEqual(velha._novo_token(), "bbbbbbbb")

    def test_aparar_mantem_pendente_e_falha_de_apagar(self):
        agora = time.time()
        jogos = {"pend": {"status": "over", "criado_em": agora - 9999,
                          "placar_pendente": [[1, "A", "v"]],
                          "placar_registrado": False},
                 "velho": {"status": "menu", "criado_em": agora - 9999}}
        persistencia.aparar(jogos, 200, 3600, lambda tok: False)
        self.assertEqual(set(jogos), {"pend", "velho"})

    def test_apagar_tenta_de_novo(self):
        persistencia.salvar(self.path, "tok",
                            {"status": "menu", "criado_em": time.time()})
        original = persistencia._db
        chamadas = []
        def falhar_uma(path):
            chamadas.append(path)
            if len(chamadas) == 1:
                raise RuntimeError("locked")
            return original(path)
        with patch.object(persistencia, "_db", side_effect=falhar_uma):
            self.assertTrue(persistencia.apagar(self.path, "tok"))
        self.assertEqual(persistencia.carregar(self.path, 3600), {})


class ValidacaoRestauradosTests(unittest.TestCase):
    def test_memoria_baralho_e_pares(self):
        agora = time.time()
        base = {"uid": 1, "nome": "A", "baralho": memoria.PARES * 2, "ok": set(),
                "abertas": [], "fechar": [], "jogadas": 0, "inicio": agora,
                "status": "playing", "resultado": "", "criado_em": agora}
        self.assertTrue(memoria._valido(base))
        self.assertFalse(memoria._valido({**base, "baralho": ["🍎"] * 16}))
        self.assertFalse(memoria._valido({**base, "baralho": []}))
        self.assertFalse(memoria._valido({**base, "ok": {0}}))
        self.assertFalse(memoria._valido({**base, "ok": {0, 1}, "jogadas": 1}))
        self.assertTrue(memoria._valido({**base, "ok": {0, 8}, "jogadas": 1}))
        self.assertFalse(memoria._valido(
            {**base, "abertas": [0, 8], "fechar": [0, 8], "jogadas": 1}))
        self.assertTrue(memoria._valido(
            {**base, "abertas": [0, 1], "fechar": [0, 1], "jogadas": 1}))
        menu = {**base, "status": "menu", "baralho": []}
        self.assertTrue(memoria._valido(menu))
        self.assertFalse(memoria._valido({**menu, "baralho": memoria.PARES * 2,
                                          "ok": {0, 8}, "jogadas": 1}))

    def test_minas_quantidade_e_flags(self):
        agora = time.time()
        base = {"uid": 1, "nome": "A", "minas": {20, 21, 22, 23, 24},
                "abertas": {0}, "flags": set(), "flag": False, "inicio": agora,
                "status": "playing", "resultado": "", "criado_em": agora}
        self.assertTrue(minas._valido(base))
        self.assertFalse(minas._valido({**base, "minas": {20, 21}}))
        self.assertFalse(minas._valido({**base, "flags": {1, 2, 3, 4, 5, 6}}))
        self.assertTrue(minas._valido({**base, "flags": {1, 2, 3, 4, 5}}))


class RegistrarAntesEditTests(unittest.IsolatedAsyncioTestCase):
    async def test_cmd_velha_registra_antes_e_desfaz_em_falha(self):
        update, query = query_update("lb_velha")
        vistos = []
        async def edit(*args, **kwargs):
            vistos.append(dict(velha.jogos_velha))
        query.edit_message_text = AsyncMock(side_effect=edit)
        with patch.object(velha, "jogos_velha", {}), \
                patch.object(velha, "_salvar_jogo", Mock(return_value=True)):
            await velha.cmd_velha(update, NS(), query=query)
            self.assertEqual(len(velha.jogos_velha), 1)
        self.assertEqual(len(vistos[0]), 1)
        update, query = query_update("lb_velha")
        query.edit_message_text = AsyncMock(side_effect=TelegramError("offline"))
        with patch.object(velha, "jogos_velha", {}), \
                patch.object(velha, "_salvar_jogo", Mock(return_value=True)):
            with self.assertRaises(TelegramError):
                await velha.cmd_velha(update, NS(), query=query)
            self.assertEqual(velha.jogos_velha, {})

    async def test_voltar_lobby_registra_antes_e_restaura_anterior(self):
        update, query = query_update("vh_tok_back")
        vistos = []
        async def edit(*args, **kwargs):
            vistos.append(dict(lobby.donos_lobby))
            raise TelegramError("offline")
        query.edit_message_text = AsyncMock(side_effect=edit)
        with patch.object(lobby, "donos_lobby", {(10, 20): 9}), \
                patch.object(lobby, "_donos_lobby_ts", {(10, 20): 123.0}):
            with self.assertRaises(TelegramError):
                await lobby.voltar_lobby(query, 1)
            self.assertEqual(lobby.donos_lobby, {(10, 20): 9})
            self.assertEqual(lobby._donos_lobby_ts, {(10, 20): 123.0})
        self.assertEqual(vistos[0], {(10, 20): 1})

    async def test_menu_forca_registra_antes_e_desfaz_em_falha(self):
        update, query = query_update("lb_forca")
        vistos = []
        async def edit(*args, **kwargs):
            vistos.append(dict(forca.menus_forca))
            raise TelegramError("offline")
        query.edit_message_text = AsyncMock(side_effect=edit)
        with patch.object(forca, "jogos_ativos", {}), \
                patch.object(forca, "menus_forca", {}):
            with self.assertRaises(TelegramError):
                await forca.cmd_forca(update, NS(), query=query)
            self.assertEqual(forca.menus_forca, {})
        self.assertEqual(vistos[0][(10, 20)]["owner"], 1)

    async def test_back_com_falha_mantem_jogo(self):
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": None,
                "o_nome": None, "board": [" "] * 9, "turn": "X", "status": "menu",
                "resultado": "", "bot": False, "diff": "normal",
                "criado_em": time.time()}
        update, query = query_update("vh_tok_back")
        with patch.object(velha, "jogos_velha", {"tok": game}), \
                patch.object(velha, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(lobby, "voltar_lobby",
                             AsyncMock(side_effect=TelegramError("offline"))):
            await velha.callback_velha(update, NS())
            self.assertIn("tok", velha.jogos_velha)
        self.assertIn("Não consegui voltar", query.answer.call_args.args[0])

    async def test_cancelar_com_delete_falho_mantem_jogo_e_tenta_de_novo(self):
        game = {"uid": 1, "nome": "A", "minas": None, "abertas": set(),
                "flags": set(), "flag": False, "inicio": time.time(),
                "status": "playing", "resultado": "", "criado_em": time.time()}
        update, query = query_update("mi_tok_cancel")
        query.message.delete = AsyncMock(side_effect=TelegramError("offline"))
        with patch.object(minas, "jogos_minas", {"tok": game}), \
                patch.object(minas, "_salvar_jogo", Mock(return_value=True)):
            await minas.callback_minas(update, NS())
            self.assertIn("tok", minas.jogos_minas)
        self.assertEqual(query.message.delete.await_count, 2)
        self.assertIn("Não consegui encerrar", query.answer.call_args.args[0])


class MemoriaSaveRevisionTests(unittest.IsolatedAsyncioTestCase):
    def _game(self):
        return {"uid": 1, "nome": "A", "baralho": memoria.PARES * 2, "ok": set(),
                "abertas": [], "fechar": (), "jogadas": 0, "inicio": time.time(),
                "status": "playing", "resultado": "", "criado_em": time.time(),
                "_turn": 0, "_revision": 0, "_rendered": 0, "_saved_revision": 0}

    async def test_clique_rejeitado_nao_salva_e_aceito_salva(self):
        game = self._game()
        update, query = query_update("mm_tok_c0:0", uid=2)
        with patch.object(memoria, "jogos_mem", {"tok": game}), \
                patch.object(memoria, "_salvar_jogo", Mock(return_value=True)) as salvar:
            await memoria.callback_memoria(update, NS())
        salvar.assert_not_called()
        def agendar(query_, g, tok, mudou=True):
            if mudou:
                g["_revision"] = g.get("_revision", 0) + 1
        update, query = query_update("mm_tok_c0:0")
        with patch.object(memoria, "jogos_mem", {"tok": game}), \
                patch.object(memoria, "_salvar_jogo", Mock(return_value=True)) as salvar, \
                patch.object(memoria, "_agendar_view", side_effect=agendar):
            await memoria.callback_memoria(update, NS())
        salvar.assert_called_once()
        self.assertEqual(game["_saved_revision"], 1)


class ForcaPlacarCacheTests(unittest.TestCase):
    def test_desistencia_versus_derrota_coletiva(self):
        jogo = jogo_forca()
        jogo.modo = "versus"
        jogo.participantes = {2: "Bia", 3: "Cid"}
        jogo.desistir(1, "Teste")
        self.assertEqual({tuple(r) for r in jogo.placar_pendente},
                         {(1, "Teste", "d"), (2, "Bia", "d"), (3, "Cid", "d")})

    def test_dica_sem_pontos_derrota_coletiva(self):
        jogo = jogo_forca(palavra="AB")
        jogo.modo = "versus"
        jogo.letras_corretas = {"A"}
        jogo.participantes = {2: "Bia"}
        msg, _ = jogo.usar_dica(uid=3, nome="Cid")
        self.assertIn("Ninguém venceu", msg)
        self.assertEqual({tuple(r) for r in jogo.placar_pendente},
                         {(2, "Bia", "d"), (3, "Cid", "d")})

    def test_cache_todos_arquivos_e_morto_removido(self):
        self.assertFalse(hasattr(forca, "_criar_jogo_forca"))
        with tempfile.TemporaryDirectory() as td:
            caminhos = []
            for nome, palavra in (("a.txt", "BANANA"), ("b.txt", "UVA")):
                caminho = os.path.join(td, nome)
                with open(caminho, "w", encoding="utf-8") as f:
                    f.write(palavra + "\n")
                caminhos.append(caminho)
            abertos = []
            real_open = open
            def contando(caminho, *args, **kwargs):
                abertos.append(caminho)
                return real_open(caminho, *args, **kwargs)
            forca._PALAVRAS_CACHE.clear()
            try:
                with patch("builtins.open", side_effect=contando):
                    for _ in range(2):
                        for caminho in caminhos:
                            forca._carregar_palavras(caminho)
            finally:
                forca._PALAVRAS_CACHE.clear()
            self.assertEqual(abertos, caminhos)

    def test_sync_salva_marcador_antes_do_registro(self):
        game = {"resultado": "fim", "_tok": "tok",
                "placar_pendente": [[1, "A", "v"]], "placar_registrado": False}
        ordem = []
        with patch.object(velha, "_salvar_jogo",
                          side_effect=lambda t, g: ordem.append("salvar") or True), \
                patch.object(velha, "_reg",
                             side_effect=lambda *r: ordem.append("reg") or True):
            self.assertTrue(velha._registrar_placar_sync(game))
        self.assertEqual(ordem, ["salvar", "reg"])
        self.assertEqual(game["placar_pendente"], [])

    def test_scores_dedupe_uid(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "s.db")
            scores._SCORES_SCHEMA_PATHS.discard(path)
            self.assertTrue(scores.register(
                path, [(1, "Ana", "v"), (1, "Ana", "v"),
                       (2, "Bia", "d"), (2, "Bia", "v")]))
            self.assertEqual(scores.leaderboard(path),
                             [("Ana", 1, 0, 0), ("Bia", 0, 0, 1)])
            scores._SCORES_SCHEMA_PATHS.discard(path)


class LobbyMenuTtlTests(unittest.IsolatedAsyncioTestCase):
    async def test_dono_legado_sem_ts_expira(self):
        update, query = query_update("lb_velha")
        with patch.object(lobby, "donos_lobby", {(10, 20): 1}), \
                patch.object(lobby, "_donos_lobby_ts", {}):
            await lobby.callback_lobby(update, NS())
            self.assertEqual(lobby.donos_lobby, {})
        self.assertIn("expirado", query.answer.call_args.args[0])

    async def test_menu_forca_legado_expira_e_placar_renova(self):
        update, query = query_update("f_solo")
        with patch.object(forca, "menus_forca", {(10, 20): 1}), \
                patch.object(forca, "jogos_ativos", {}):
            await forca.callback_forca(update, NS())
            self.assertEqual(forca.menus_forca, {})
        antigo = time.time() - 1000
        menus = {(10, 20): {"owner": 1, "criado_em": antigo}}
        update, query = query_update("f_placar")
        with patch.object(forca, "menus_forca", menus), \
                patch.object(forca, "jogos_ativos", {}), \
                patch.object(forca, "_texto_placar_f", Mock(return_value="placar")):
            await forca.callback_forca(update, NS())
        self.assertGreater(menus[(10, 20)]["criado_em"], antigo + 500)

    async def test_menu_velha_renova_e_lobby_renova_em_falha(self):
        antigo = time.time() - 1000
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": None,
                "o_nome": None, "board": [" "] * 9, "turn": "X", "status": "menu",
                "resultado": "", "bot": False, "diff": "normal",
                "criado_em": antigo}
        update, query = query_update("vh_tok_placar")
        with patch.object(velha, "jogos_velha", {"tok": game}), \
                patch.object(velha, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(velha, "_texto_placar", Mock(return_value="placar")):
            await velha.callback_velha(update, NS())
        self.assertGreater(game["criado_em"], antigo + 500)
        update, query = query_update("lb_memoria")
        with patch.object(lobby, "donos_lobby", {(10, 20): 1}), \
                patch.object(lobby, "_donos_lobby_ts", {(10, 20): antigo}), \
                patch.object(memoria, "cmd_memoria",
                             AsyncMock(side_effect=RuntimeError("offline"))):
            await lobby.callback_lobby(update, NS())
            self.assertEqual(lobby.donos_lobby[(10, 20)], 1)
            self.assertGreater(lobby._donos_lobby_ts[(10, 20)], antigo + 500)


class DamasCacheThreadTests(unittest.TestCase):
    def test_cache_copia_e_threads(self):
        board = damas._tabuleiro_novo()
        damas._PASSOS_CACHE.clear()
        passos = damas._gen_passos(board, "w")
        esperado = list(passos)
        passos.clear()
        self.assertEqual(damas._gen_passos(board, "w"), esperado)
        resultados = []
        threads = [threading.Thread(
            target=lambda: resultados.append(damas._gen_passos(board, "w")))
            for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(resultados, [esperado] * 8)
        damas._PASSOS_CACHE.clear()


if __name__ == "__main__":
    unittest.main()
