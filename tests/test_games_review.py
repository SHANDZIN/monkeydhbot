import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import BadRequest, TelegramError

import lobby
import utils
from games import damas, editar_final, forca, memoria, minas, persistencia, scores, velha


def query_update(data, uid=1):
    query = NS(data=data, from_user=NS(id=uid, first_name="Teste"),
               message=NS(chat=NS(id=10), chat_id=10, message_id=20,
                          delete=AsyncMock()),
               answer=AsyncMock(), edit_message_text=AsyncMock())
    return NS(callback_query=query), query


class ScoresChaveTests(unittest.TestCase):
    def test_chave_nao_duplica_e_retry_aplica(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "s.db")
            scores._SCORES_SCHEMA_PATHS.discard(path)
            self.assertTrue(scores.register(path, [(1, "Ana", "v")], "abc"))
            self.assertTrue(scores.register(path, [(1, "Ana", "v")], "abc"))
            self.assertTrue(scores.register(path, [(1, "Ana", "v")], "def"))
            self.assertEqual(scores.leaderboard(path), [("Ana", 2, 0, 0)])
            scores._SCORES_SCHEMA_PATHS.discard(path)

    def test_registrar_retry_registrado_com_chave(self):
        with tempfile.TemporaryDirectory() as td:
            jogos_db = os.path.join(td, "jogos.db")
            placar_db = os.path.join(td, "placar.db")
            persistencia._SCHEMA.discard(jogos_db)
            scores._SCORES_SCHEMA_PATHS.discard(placar_db)
            game = {"resultado": "fim", "_tok": "tok",
                    "placar_pendente": [[1, "Ana", "v"], [2, "Bia", "d"]],
                    "placar_registrado": True, "placar_chave": "chave1"}
            with patch.object(velha, "JOGOS_DB", jogos_db), \
                    patch.object(velha, "DB_VELHA", placar_db):
                self.assertTrue(velha._registrar_placar_sync(game))
                game["placar_pendente"] = [[1, "Ana", "v"], [2, "Bia", "d"]]
                game["placar_registrado"] = True
                game["placar_chave"] = "chave1"
                self.assertTrue(velha._registrar_placar_sync(game))
            self.assertEqual(scores.leaderboard(placar_db),
                             [("Ana", 1, 0, 0), ("Bia", 0, 0, 1)])
            persistencia._SCHEMA.discard(jogos_db)
            scores._SCORES_SCHEMA_PATHS.discard(placar_db)


class DamasEmpateTests(unittest.TestCase):
    def _game(self, board, sem_cap=39):
        return {"owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": 2, "b_nome": "B",
                "board": board, "turn": "w", "sel": None, "travada": None,
                "sem_cap": sem_cap, "status": "playing", "resultado": "",
                "bot": False, "diff": "normal", "criado_em": time.time(),
                "placar_pendente": [], "placar_registrado": False}

    def test_sem_cap_com_pedra_no_tabuleiro_nao_empata(self):
        board = [" "] * 64
        board[42] = "W"
        board[1] = "b"
        game = self._game(board)
        with patch.object(damas, "_registrar_placar_sync", Mock(return_value=True)):
            damas._fazer_passo(game, (42, 35, None), registrar=False)
        self.assertEqual(game["status"], "playing")
        self.assertEqual(game["sem_cap"], 0)

    def test_sem_cap_so_com_damas_empata(self):
        board = [" "] * 64
        board[42] = "W"
        board[1] = "B"
        game = self._game(board)
        damas._fazer_passo(game, (42, 35, None), registrar=False)
        self.assertEqual(game["status"], "over")
        self.assertIn("Empate", game["resultado"])
        self.assertTrue(game["placar_chave"])


class SqliteForaDoLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_damas_passo_final_nao_registra_sincrono_e_async_usa_thread(self):
        board = [" "] * 64
        board[42], board[35] = "w", "b"
        game = {"owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": 0,
                "b_nome": "MonkeyBot 🤖", "board": board, "turn": "w",
                "sel": None, "travada": None, "sem_cap": 0,
                "status": "playing", "resultado": "", "bot": True,
                "diff": "normal", "criado_em": time.time(),
                "placar_pendente": [], "placar_registrado": False,
                "placar_chave": None, "_tok": "tok"}
        with patch.object(damas, "_registrar_placar_sync") as sync:
            damas._fazer_passo(game, (42, 28, 35))
        sync.assert_not_called()
        self.assertEqual(game["status"], "over")
        self.assertTrue(game["placar_pendente"])
        threads = []
        def registrar(pend, chave):
            threads.append(threading.get_ident())
            return True
        with patch.object(damas, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(damas, "_chamar_reg", registrar):
            self.assertTrue(await damas._registrar_placar("tok", game))
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())
        self.assertEqual(game["placar_pendente"], [])

    async def test_velha_jogada_final_nao_registra_sincrono_e_async_usa_thread(self):
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": 0,
                "o_nome": "MonkeyBot 🤖",
                "board": ["X", "X", " ", "O", "O", " ", " ", " ", " "],
                "turn": "X", "status": "playing", "resultado": "",
                "bot": True, "diff": "normal", "criado_em": time.time(),
                "placar_pendente": [], "placar_registrado": False,
                "placar_chave": None, "_tok": "tok"}
        game["board"][2] = "X"
        with patch.object(velha, "_registrar_placar_sync") as sync:
            velha._apos_jogada(game)
        sync.assert_not_called()
        self.assertEqual(game["status"], "over")
        self.assertTrue(game["placar_pendente"])
        threads = []
        def registrar(pend, chave):
            threads.append(threading.get_ident())
            return True
        with patch.object(velha, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(velha, "_chamar_reg", registrar):
            self.assertTrue(await velha._registrar_placar("tok", game))
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())
        self.assertEqual(game["placar_pendente"], [])

    async def test_placar_callback_consulta_fora_do_loop(self):
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": None,
                "o_nome": None, "board": [" "] * 9, "turn": "X",
                "status": "menu", "resultado": "", "bot": False,
                "diff": "normal", "criado_em": time.time()}
        update, query = query_update("vh_tok_placar")
        threads = []
        def texto_placar():
            threads.append(threading.get_ident())
            return "placar"
        with patch.object(velha, "jogos_velha", {"tok": game}), \
                patch.object(velha, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(velha, "_texto_placar", texto_placar):
            await velha.callback_velha(update, NS())
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())
        query.answer.assert_awaited_once()


class RevancheRollbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_velha_revanche_edit_falho_restaura(self):
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": 2, "o_nome": "B",
                "board": ["X", "X", "X", "O", "O", " ", " ", " ", " "], "turn": "X",
                "status": "over", "resultado": "fim", "bot": False, "diff": "normal",
                "criado_em": time.time(), "placar_pendente": [],
                "placar_registrado": False}
        update, query = query_update("vh_tok_rematch")
        query.edit_message_text = AsyncMock(side_effect=TelegramError("offline"))
        with patch.object(velha, "jogos_velha", {"tok": game}), \
                patch.object(velha, "_salvar_jogo", Mock(return_value=True)):
            with self.assertRaises(TelegramError):
                await velha.callback_velha(update, NS())
        self.assertEqual(game["status"], "over")
        self.assertEqual(game["x_id"], 1)
        self.assertEqual(game["board"][0], "X")

    async def test_damas_revanche_edit_falho_restaura(self):
        game = {"owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": 2, "b_nome": "B",
                "board": damas._tabuleiro_novo(), "turn": "w", "sel": None,
                "travada": None, "sem_cap": 0, "status": "over",
                "resultado": "fim", "bot": False, "diff": "normal",
                "criado_em": time.time(), "placar_pendente": [],
                "placar_registrado": False}
        update, query = query_update("dm_tok_rematch")
        query.edit_message_text = AsyncMock(side_effect=TelegramError("offline"))
        with patch.object(damas, "jogos_damas", {"tok": game}), \
                patch.object(damas, "_salvar_jogo", Mock(return_value=True)):
            with self.assertRaises(TelegramError):
                await damas.callback_damas(update, NS())
        self.assertEqual(game["status"], "over")
        self.assertEqual(game["w_id"], 1)


class ToqueDuploTests(unittest.IsolatedAsyncioTestCase):
    async def test_placar_nao_modificado_responde(self):
        game = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": None,
                "o_nome": None, "board": [" "] * 9, "turn": "X", "status": "menu",
                "resultado": "", "bot": False, "diff": "normal",
                "criado_em": time.time()}
        update, query = query_update("vh_tok_placar")
        query.edit_message_text = AsyncMock(
            side_effect=BadRequest("Message is not modified"))
        with patch.object(velha, "jogos_velha", {"tok": game}), \
                patch.object(velha, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(velha, "_texto_placar", Mock(return_value="placar")):
            await velha.callback_velha(update, NS())
        query.answer.assert_awaited_once()

    async def test_editar_final_tenta_de_novo(self):
        update, query = query_update("x")
        query.edit_message_text = AsyncMock(
            side_effect=[TelegramError("offline"), None])
        with patch("games.asyncio.sleep", AsyncMock()):
            respondido = await editar_final(query, "fim", None, "fim")
        self.assertFalse(respondido)
        self.assertEqual(query.edit_message_text.await_count, 2)
        query.answer.assert_not_awaited()


class LimitesTests(unittest.IsolatedAsyncioTestCase):
    async def test_cmd_damas_limite_por_usuario_e_evicta_menu(self):
        agora = time.time()
        def menu(tok):
            return {"owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": None,
                    "b_nome": None, "board": damas._tabuleiro_novo(), "turn": "w",
                    "sel": None, "travada": None, "sem_cap": 0, "status": "menu",
                    "resultado": "", "bot": False, "diff": "normal",
                    "criado_em": agora, "_tok": tok}
        jogos = {f"t{i}": menu(f"t{i}") for i in range(5)}
        update, query = query_update("lb_damas")
        with patch.object(damas, "jogos_damas", jogos), \
                patch.object(damas, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(damas, "_apagar_jogo", Mock(return_value=True)), \
                patch.object(persistencia, "tokens", Mock(return_value=set())):
            await damas.cmd_damas(update, NS(), query=query)
            self.assertEqual(len(jogos), 5)
            self.assertNotIn("t0", jogos)
        query.edit_message_text.assert_awaited_once()
        for g in jogos.values():
            g["status"] = "playing"
            g["b_id"] = 2
            g["b_nome"] = "B"
        update, query = query_update("lb_damas")
        with patch.object(damas, "jogos_damas", jogos), \
                patch.object(damas, "_salvar_jogo", Mock(return_value=True)), \
                patch.object(damas, "_apagar_jogo", Mock(return_value=True)), \
                patch.object(persistencia, "tokens", Mock(return_value=set())):
            await damas.cmd_damas(update, NS(), query=query)
            self.assertEqual(len(jogos), 5)
        query.edit_message_text.assert_not_awaited()
        self.assertIn("Muitos jogos", query.answer.call_args.args[0])

    async def test_aparar_nao_remove_ocupado(self):
        agora = time.time()
        jogos = {"tok": {"status": "playing", "criado_em": agora - 99999}}
        apagados = []
        async with persistencia.travar("db-teste", "tok"):
            await persistencia.aparar_async(
                jogos, 200, 3600, lambda tok: apagados.append(tok) or True,
                ocupado=lambda tok: persistencia.ocupado("db-teste", tok))
            self.assertIn("tok", jogos)
        await persistencia.aparar_async(
            jogos, 200, 3600, lambda tok: apagados.append(tok) or True,
            ocupado=lambda tok: persistencia.ocupado("db-teste", tok))
        self.assertNotIn("tok", jogos)
        self.assertEqual(apagados, ["tok"])


class PendenteZumbiTests(unittest.TestCase):
    def test_aparar_cap_remove_pendente_vencido(self):
        agora = time.time()
        jogos = {f"p{i}": {"status": "over", "criado_em": agora - 99999,
                           "placar_pendente": [[1, "A", "v"]],
                           "placar_registrado": False} for i in range(5)}
        persistencia.aparar(jogos, 2, 3600, lambda tok: True)
        self.assertEqual(len(jogos), 2)

    def test_carregar_pendente_alem_da_graca_remove(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "j.db")
            persistencia._SCHEMA.discard(path)
            agora = time.time()
            persistencia.salvar(path, "novo", {
                "status": "over", "criado_em": agora - 10000,
                "placar_pendente": [[1, "A", "v"]], "placar_registrado": False})
            persistencia.salvar(path, "zumbi", {
                "status": "over",
                "criado_em": agora - 3600 - persistencia.PENDENTE_GRACA - 10,
                "placar_pendente": [[1, "A", "v"]], "placar_registrado": False})
            jogos = persistencia.carregar(path, 3600)
            self.assertEqual(list(jogos), ["novo"])
            persistencia._SCHEMA.discard(path)


class ValidacaoCoerenciaTests(unittest.TestCase):
    def test_velha_playing_sem_oponente_ou_vencido(self):
        base = {"owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": 2, "o_nome": "B",
                "board": ["X", " ", " ", " ", "O", " ", " ", " ", " "],
                "turn": "X", "status": "playing", "resultado": "", "bot": False,
                "diff": "normal", "criado_em": time.time()}
        self.assertTrue(velha._valido(base))
        self.assertFalse(velha._valido({**base, "o_id": None, "o_nome": None}))
        vencido = {**base, "board": ["X", "X", "X", "O", "O", " ", " ", " ", " "],
                   "turn": "O"}
        self.assertFalse(velha._valido(vencido))
        self.assertTrue(velha._valido({**vencido, "status": "over"}))

    def test_minas_vitoria_playing_e_damas_sem_oponente(self):
        base_m = {"uid": 1, "nome": "A", "minas": {20, 21, 22, 23, 24},
                  "abertas": set(range(20)), "flags": set(), "flag": False,
                  "inicio": time.time(), "status": "playing", "resultado": "",
                  "criado_em": time.time()}
        self.assertFalse(minas._valido(base_m))
        self.assertTrue(minas._valido({**base_m, "status": "over"}))
        base_d = {"owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": None,
                  "b_nome": None, "board": damas._tabuleiro_novo(), "turn": "w",
                  "sel": None, "travada": None, "sem_cap": 0, "status": "playing",
                  "resultado": "", "bot": False, "diff": "normal",
                  "criado_em": time.time()}
        self.assertFalse(damas._valido(base_d))
        self.assertTrue(damas._valido({**base_d, "status": "lobby"}))


class ForcaRestoreTests(unittest.TestCase):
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

    def _jogo(self, owner, criado, encerrado=True, corretas="BA"):
        jogo = forca.JogoDaForca.__new__(forca.JogoDaForca)
        jogo.arquivo = None
        jogo.tema_nome = None
        jogo.palavras = []
        jogo.palavra_secreta = "BANANA"
        jogo.letras_corretas = set(corretas)
        jogo.letras_erradas = set()
        jogo.tentativas_maximas = 6
        jogo.dicas_restantes = 2
        jogo.jogo_encerrado = encerrado
        jogo.letras_disponiveis = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        jogo.owner_id = owner
        jogo.owner_nome = "Teste"
        jogo.msg_id = 20
        jogo.chat_id = 10
        jogo.created_at = criado
        jogo.finished_at = criado if encerrado else None
        jogo.modo = "versus"
        jogo.pontos = {}
        jogo.vencedor_id = 0
        jogo.vencedor_nome = ""
        jogo.participantes = {owner: "Teste"}
        jogo.placar_pendente = [[owner, "Teste", "d"]] if encerrado else []
        jogo.placar_registrado = True
        jogo.placar_chave = "chave-forca"
        return jogo

    def test_pendente_vencido_restaura_e_registra(self):
        antigo = time.time() - forca.TTL_FORCA - 100
        forca._salvar_jogo_forca(self._jogo(42, antigo))
        with patch.object(forca, "register", Mock(return_value=True)) as reg:
            forca.restaurar_jogos_forca()
        self.assertIn(42, forca.jogos_ativos)
        reg.assert_called_once()
        self.assertEqual(reg.call_args.args[2], "chave-forca")
        self.assertEqual(forca.jogos_ativos[42].placar_pendente, [])

    def test_palavra_completa_sem_encerrar_descarta(self):
        agora = time.time()
        forca._salvar_jogo_forca(self._jogo(43, agora, encerrado=False, corretas="BAN"))
        forca.restaurar_jogos_forca()
        self.assertNotIn(43, forca.jogos_ativos)


class ForcaLobbyRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_lobby_nao_apaga_jogo_novo(self):
        jogo = forca.JogoDaForca.__new__(forca.JogoDaForca)
        jogo.owner_id = 1
        jogo.owner_nome = "Teste"
        jogo.msg_id = 20
        jogo.chat_id = 10
        jogo.jogo_encerrado = True
        jogo.participantes = {}
        jogo.placar_pendente = []
        jogo.placar_registrado = False
        jogo.created_at = time.time()
        jogo.finished_at = time.time()
        novo = NS(owner_id=1, jogo_encerrado=False)
        ativos = {1: jogo}
        async def voltar(query, uid):
            ativos[1] = novo
        update, query = query_update("lobby")
        with patch.object(forca, "jogos_ativos", ativos), \
                patch.object(forca, "menus_forca", {}), \
                patch.object(forca, "_apagar_jogo_forca",
                             Mock(return_value=True)) as apagar, \
                patch.object(lobby, "voltar_lobby", side_effect=voltar):
            await forca.callback_forca(update, NS())
        self.assertIs(ativos[1], novo)
        apagar.assert_not_called()


class MemoriaRecordeRestartTests(unittest.TestCase):
    def test_recorde_registrado_pendente_retenta_no_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "j.db")
            persistencia._SCHEMA.discard(path)
            agora = time.time()
            game = {"uid": 1, "nome": "A", "baralho": memoria.PARES * 2,
                    "ok": set(range(16)), "abertas": [], "fechar": [],
                    "jogadas": 8, "inicio": agora, "status": "over",
                    "resultado": "fim", "criado_em": agora,
                    "placar_pendente": [1, "A", 8, 10],
                    "placar_registrado": True}
            persistencia.salvar(path, "tok", game)
            destino = {}
            with patch.object(memoria, "JOGOS_DB", path), \
                    patch.object(memoria, "jogos_mem", destino), \
                    patch.object(memoria, "_salva_recorde",
                                 Mock(return_value=True)) as salva:
                memoria.restaurar_jogos_memoria()
            salva.assert_called_once_with(1, "A", 8, 10)
            self.assertEqual(destino["tok"]["placar_pendente"], [])
            persistencia._SCHEMA.discard(path)


class JogosRestoreGateTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(utils.marcar_restore, False)

    def test_persistencia_e_placar_pulam_durante_restore(self):
        with tempfile.TemporaryDirectory() as td:
            jogos_db = os.path.join(td, "jogos.db")
            placar_db = os.path.join(td, "placar.db")
            persistencia._SCHEMA.discard(jogos_db)
            scores._SCORES_SCHEMA_PATHS.discard(placar_db)
            game = {"status": "playing", "criado_em": time.time()}
            self.assertTrue(persistencia.salvar(jogos_db, "tok", game))
            utils.marcar_restore(True)
            self.assertFalse(persistencia.salvar(
                jogos_db, "tok2", game))
            self.assertFalse(persistencia.apagar(jogos_db, "tok"))
            self.assertFalse(scores.register(placar_db, [(1, "Ana", "v")], "k1"))
            utils.marcar_restore(False)
            self.assertEqual(set(persistencia.carregar(jogos_db, 7200)), set())
            self.assertTrue(scores.register(placar_db, [(1, "Ana", "v")], "k1"))
            self.assertEqual(scores.leaderboard(placar_db), [("Ana", 1, 0, 0)])
            persistencia._SCHEMA.discard(jogos_db)
            scores._SCORES_SCHEMA_PATHS.discard(placar_db)

    def test_recordes_pulam_durante_restore(self):
        with tempfile.TemporaryDirectory() as td:
            mem_db = os.path.join(td, "memoria.db")
            minas_db = os.path.join(td, "minas.db")
            with patch.object(memoria, "DB_MEM", mem_db), \
                    patch.object(memoria, "_DB_MEM_SCHEMA_READY", False), \
                    patch.object(minas, "DB_MINAS", minas_db), \
                    patch.object(minas, "_DB_MINAS_SCHEMA_READY", False):
                utils.marcar_restore(True)
                self.assertFalse(memoria._salva_recorde(1, "Ana", 8, 10))
                self.assertFalse(minas._salva_recorde(1, "Ana", 10))
                utils.marcar_restore(False)
                self.assertTrue(memoria._salva_recorde(1, "Ana", 8, 10))
                self.assertTrue(minas._salva_recorde(1, "Ana", 10))
                self.assertEqual(memoria._top5(), [("Ana", 8, 10)])
                self.assertEqual(minas._top5(), [("Ana", 10)])


class FloodJogosTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_after_nao_propaga_e_avisa(self):
        from telegram.error import RetryAfter
        update, query = query_update("f_solo")
        with patch.object(forca, "_callback_forca_impl",
                          AsyncMock(side_effect=RetryAfter(9))):
            await forca.callback_forca(update, NS())
        query.answer.assert_awaited_once()
        texto = query.answer.await_args.args[0]
        self.assertIn("pausa de 9s", texto)


if __name__ == "__main__":
    unittest.main()
