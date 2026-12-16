import os
import tempfile
import unittest
from unittest import mock

import httpx

from media.fastpath import _post_key, get_cached_kind, set_cached
import media.fastpath as fastpath
import media.social as social
from media.social import PostMedia


class TestPostKey(unittest.TestCase):
    def test_same_post_different_urls_share_key(self):
        self.assertEqual(_post_key("https://x.com/alguem/status/123456"),
                         _post_key("https://twitter.com/alguem/status/123456?ref_src=twsrc"))
        self.assertEqual(_post_key("https://www.threads.com/@alguem/post/AbCdEf123"),
                         _post_key("https://www.threads.com/t/AbCdEf123"))
        self.assertEqual(_post_key("https://www.instagram.com/p/AbCdEf123/"),
                         _post_key("https://www.instagram.com/p/AbCdEf123/?utm_source=x"))
        self.assertEqual(_post_key("https://www.tiktok.com/@alguem/video/123456"),
                         _post_key("https://www.tiktok.com/@outro/video/123456"))

    def test_other_platforms_and_unknown(self):
        self.assertEqual(_post_key("https://www.youtube.com/shorts/AbCdEf123"), "post:youtube:AbCdEf123")
        self.assertEqual(_post_key("https://bsky.app/profile/alguem/post/abc123"), "post:bluesky:alguem:abc123")
        self.assertEqual(_post_key("https://www.reddit.com/r/test/comments/abc123/titulo/"), "post:reddit:abc123")
        self.assertEqual(_post_key("https://www.facebook.com/alguem/posts/123456"), "post:facebook:123456")
        self.assertIsNone(_post_key("https://www.threads.com/share/AbCdEf123/"))
        self.assertIsNone(_post_key("https://www.instagram.com/alguem/"))
        self.assertIsNone(_post_key("https://example.com/post/123"))


class TestPostCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = fastpath.DB_PATH
        fastpath.DB_PATH = os.path.join(self.tmp.name, "cache.db")

    def tearDown(self):
        fastpath.DB_PATH = self.old_db
        self.tmp.cleanup()

    def test_video_cached_by_post_key(self):
        set_cached("https://x.com/alguem/status/123456", "fid123", "video", title="Vídeo by alguem")
        self.assertEqual(get_cached_kind("https://twitter.com/alguem/status/123456", "video"), "fid123")
        self.assertEqual(get_cached_kind("https://twitter.com/alguem/status/123456", "social_title"), "Vídeo by alguem")
        self.assertIsNone(get_cached_kind("https://twitter.com/alguem/status/999999", "video"))

    def test_album_cached_by_post_key(self):
        set_cached("https://www.threads.com/@alguem/post/AbCdEf123", [["photo", "fid1"], ["video", "fid2"]],
                   "media_album", title="Álbum by alguem")
        self.assertEqual(get_cached_kind("https://www.threads.com/t/AbCdEf123", "media_album"),
                         [["photo", "fid1"], ["video", "fid2"]])


class TestForcaPersistence(unittest.TestCase):
    def setUp(self):
        import games.forca as forca
        self.forca = forca
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = forca.FORCA_JOGOS_DB
        forca.FORCA_JOGOS_DB = os.path.join(self.tmp.name, "forca_jogos.db")
        forca._FORCA_JOGOS_SCHEMA.clear()
        forca.jogos_ativos.clear()
        self.palavras = os.path.join(self.tmp.name, "palavras.txt")
        with open(self.palavras, "w", encoding="utf-8") as f:
            f.write("BANANA\n")

    def tearDown(self):
        self.forca.FORCA_JOGOS_DB = self.old_db
        self.forca._FORCA_JOGOS_SCHEMA.clear()
        self.forca.jogos_ativos.clear()
        self.tmp.cleanup()

    def test_save_and_restore_keeps_game(self):
        jogo = self.forca.JogoDaForca(self.palavras, owner_id=42, owner_nome="Teste", modo="versus")
        jogo.palavra_secreta = "BANANA"
        jogo.letras_corretas = {"B", "A"}
        jogo.letras_erradas = {"Z"}
        jogo.dicas_restantes = 1
        jogo.msg_id = 100
        jogo.chat_id = -200
        jogo.pontos = {42: ["Teste", 2]}
        self.forca._salvar_jogo_forca(jogo)
        self.forca.jogos_ativos.clear()
        self.forca.restaurar_jogos_forca()
        restaurado = self.forca.jogos_ativos.get(42)
        self.assertIsNotNone(restaurado)
        self.assertEqual(restaurado.palavra_secreta, "BANANA")
        self.assertEqual(restaurado.letras_corretas, {"B", "A"})
        self.assertEqual(restaurado.letras_erradas, {"Z"})
        self.assertEqual(restaurado.dicas_restantes, 1)
        self.assertEqual(restaurado.msg_id, 100)
        self.assertEqual(restaurado.chat_id, -200)
        self.assertEqual(restaurado.modo, "versus")
        self.assertEqual(restaurado.pontos, {42: ["Teste", 2]})
        self.assertIs(self.forca._jogo_da_mensagem(100, -200), restaurado)

    def test_delete_removes_game(self):
        jogo = self.forca.JogoDaForca(self.palavras, owner_id=7, owner_nome="Teste")
        jogo.msg_id = 101
        jogo.chat_id = -201
        self.forca._salvar_jogo_forca(jogo)
        self.forca._apagar_jogo_forca(7)
        self.forca.jogos_ativos.clear()
        self.forca.restaurar_jogos_forca()
        self.assertNotIn(7, self.forca.jogos_ativos)


class TestFetchRetry(unittest.IsolatedAsyncioTestCase):
    async def test_transport_error_retries_once(self):
        calls = []

        async def fake(url):
            calls.append(url)
            if len(calls) == 1:
                raise httpx.ConnectError("falha", request=httpx.Request("GET", "https://x.com"))
            return [PostMedia("photo", "https://example.com/foto.jpg", "alguem")]

        with mock.patch.object(social, "_fetch_post_media", new=fake):
            result = await social.fetch_post_media("https://x.com/alguem/status/123456")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(result), 1)

    async def test_http_status_error_does_not_retry(self):
        calls = []

        async def fake(url):
            calls.append(url)
            raise httpx.HTTPStatusError("erro", request=httpx.Request("GET", "https://x.com"),
                                        response=httpx.Response(404, request=httpx.Request("GET", "https://x.com")))

        with mock.patch.object(social, "_fetch_post_media", new=fake):
            result = await social.fetch_post_media("https://x.com/alguem/status/123456")
        self.assertEqual(len(calls), 1)
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()


class TestGamesPersistence(unittest.TestCase):
    def _patch(self, module, dictname):
        tmp = tempfile.TemporaryDirectory()
        old_db = module.JOGOS_DB
        module.JOGOS_DB = os.path.join(tmp.name, "jogos.db")
        module.persistencia._SCHEMA.clear()
        getattr(module, dictname).clear()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(setattr, module, "JOGOS_DB", old_db)
        self.addCleanup(module.persistencia._SCHEMA.clear)
        self.addCleanup(getattr(module, dictname).clear)
        return tmp

    def test_velha_save_and_restore(self):
        import games.velha as velha
        self._patch(velha, "jogos_velha")
        velha.jogos_velha["abc123"] = {
            "owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": 2, "o_nome": "B",
            "board": ["X", " ", "O", " ", "X", " ", " ", " ", " "], "turn": "O",
            "status": "playing", "resultado": "", "bot": False, "diff": "normal",
            "criado_em": 1700000000.0,
        }
        import time as _time
        with mock.patch.object(_time, "time", return_value=1700000100.0):
            velha._salvar_jogo("abc123", velha.jogos_velha["abc123"])
            velha.jogos_velha.clear()
            velha.restaurar_jogos_velha()
        g = velha.jogos_velha.get("abc123")
        self.assertIsNotNone(g)
        self.assertEqual(g["board"][0], "X")
        self.assertEqual(g["turn"], "O")
        self.assertEqual(g["status"], "playing")

    def test_minas_sets_survive_roundtrip(self):
        import games.minas as minas
        self._patch(minas, "jogos_minas")
        minas.jogos_minas["tok1"] = {
            "uid": 1, "nome": "A", "minas": {3, 7, 11, 15, 20}, "abertas": {0, 1}, "flags": {5},
            "flag": True, "inicio": 1700000000.0, "status": "playing", "resultado": "",
            "criado_em": 1700000000.0,
        }
        import time as _time
        with mock.patch.object(_time, "time", return_value=1700000100.0):
            minas._salvar_jogo("tok1", minas.jogos_minas["tok1"])
            minas.jogos_minas.clear()
            minas.restaurar_jogos_minas()
        g = minas.jogos_minas.get("tok1")
        self.assertIsNotNone(g)
        self.assertEqual(g["minas"], {3, 7, 11, 15, 20})
        self.assertEqual(g["abertas"], {0, 1})
        self.assertEqual(g["flags"], {5})
        self.assertIsInstance(g["minas"], set)

    def test_damas_save_and_restore(self):
        import games.damas as damas
        self._patch(damas, "jogos_damas")
        damas.jogos_damas["tok2"] = {
            "owner_id": 1, "w_id": 1, "w_nome": "A", "b_id": 2, "b_nome": "B",
            "board": [" "] * 64, "turn": "b", "sel": None, "travada": None, "sem_cap": 0,
            "status": "playing", "resultado": "", "bot": False, "diff": "normal",
            "criado_em": 1700000000.0,
        }
        import time as _time
        with mock.patch.object(_time, "time", return_value=1700000100.0):
            damas._salvar_jogo("tok2", damas.jogos_damas["tok2"])
            damas.jogos_damas.clear()
            damas.restaurar_jogos_damas()
        g = damas.jogos_damas.get("tok2")
        self.assertIsNotNone(g)
        self.assertEqual(g["turn"], "b")
        self.assertEqual(len(g["board"]), 64)

    def test_memoria_skips_runtime_objects(self):
        import games.memoria as memoria
        self._patch(memoria, "jogos_mem")
        memoria.jogos_mem["tok3"] = {
            "uid": 1, "nome": "A", "baralho": memoria.PARES * 2, "ok": {0, 8}, "abertas": [2, 3],
            "fechar": (2, 3), "jogadas": 3, "inicio": 1700000000.0,
            "status": "playing", "resultado": "", "criado_em": 1700000000.0,
            "_turn": 2, "_revision": 2, "_rendered": 2, "_chat_id": -100,
            "_query": object(), "_render_task": object(), "_pair_token": object(),
        }
        import time as _time
        with mock.patch.object(_time, "time", return_value=1700000100.0):
            memoria._salvar_jogo("tok3", memoria.jogos_mem["tok3"])
            memoria.jogos_mem.clear()
            memoria.restaurar_jogos_memoria()
        g = memoria.jogos_mem.get("tok3")
        self.assertIsNotNone(g)
        self.assertEqual(g["ok"], {0, 8})
        self.assertEqual(g["_turn"], 2)
        self.assertNotIn("_query", g)
        self.assertNotIn("_render_task", g)
        self.assertNotIn("_pair_token", g)

    def test_expired_game_is_not_restored(self):
        import games.velha as velha
        self._patch(velha, "jogos_velha")
        velha.jogos_velha["old1"] = {
            "owner_id": 1, "x_id": 1, "x_nome": "A", "o_id": None, "o_nome": None,
            "board": [" "] * 9, "turn": "X", "status": "menu", "resultado": "",
            "bot": False, "diff": "normal", "criado_em": 1700000000.0,
        }
        import time as _time
        with mock.patch.object(_time, "time", return_value=1700000000.0 + 3 * 3600):
            velha._salvar_jogo("old1", velha.jogos_velha["old1"])
            velha.jogos_velha.clear()
            velha.restaurar_jogos_velha()
        self.assertNotIn("old1", velha.jogos_velha)


class TestSupervisor(unittest.IsolatedAsyncioTestCase):
    async def test_reinicia_tarefa_que_cai(self):
        import asyncio

        import main
        chamadas = []
        reiniciou = asyncio.Event()

        async def fabrica():
            chamadas.append(1)
            if len(chamadas) == 1:
                raise RuntimeError("caiu")
            reiniciou.set()
            await asyncio.Event().wait()

        tarefa = asyncio.create_task(
            main._supervisionar("teste", fabrica, espera_inicial=0.01))
        try:
            await asyncio.wait_for(reiniciou.wait(), 10)
            self.assertGreaterEqual(len(chamadas), 2)
        finally:
            tarefa.cancel()
            await asyncio.gather(tarefa, return_exceptions=True)


class TestCookiesExpiry(unittest.TestCase):
    def _jar(self, linhas):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "cookies.txt")
        with open(path, "w") as f:
            f.write("# Netscape HTTP Cookie File\n")
            for nome, expira in linhas:
                f.write(f".youtube.com\tTRUE\t/\tTRUE\t{expira}\t{nome}\tvalor\n")
        return path

    def test_dias_ate_o_cookie_de_auth_mais_curto(self):
        from media.downloader import cookies_dias_restantes
        agora = 1_700_000_000
        path = self._jar([("SID", agora + 30 * 86400),
                          ("SAPISID", agora + 3 * 86400),
                          ("VISITOR_INFO1_LIVE", agora + 86400)])
        self.assertAlmostEqual(cookies_dias_restantes(path, now=agora), 3.0)

    def test_sem_cookie_de_auth_retorna_none(self):
        from media.downloader import cookies_dias_restantes
        path = self._jar([("VISITOR_INFO1_LIVE", 1_800_000_000)])
        self.assertIsNone(cookies_dias_restantes(path, now=1_700_000_000))
        self.assertIsNone(cookies_dias_restantes("/nao/existe.txt"))


class TestBackupZip(unittest.TestCase):
    def test_zip_unico_e_restore(self):
        import sqlite3
        import zipfile

        import rotina
        with tempfile.TemporaryDirectory() as origem, \
                tempfile.TemporaryDirectory() as destino, \
                tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(origem, "misc"))
            conn = sqlite3.connect(os.path.join(origem, "rotina.db"))
            conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER)")
            conn.execute("CREATE TABLE chats (chat_id INTEGER, tipo TEXT, titulo TEXT)")
            conn.execute("INSERT INTO chats VALUES (1, 'group', 'G')")
            conn.commit()
            conn.close()
            conn = sqlite3.connect(os.path.join(origem, "misc", "afk.db"))
            conn.execute("CREATE TABLE afk (user_id INTEGER, nome TEXT, username TEXT, motivo TEXT, desde REAL, mencoes TEXT)")
            conn.commit()
            conn.close()
            with mock.patch.object(rotina, "BASE_ROT", origem):
                arquivo, incluidos, esperados = rotina._montar_backup_zip(tmp)
            self.assertEqual(incluidos, 2)
            self.assertEqual(esperados, 2)
            with zipfile.ZipFile(arquivo) as zf:
                self.assertEqual(sorted(zf.namelist()),
                                 ["afk.db", "manifesto.json", "rotina.db"])
            os.makedirs(os.path.join(destino, "misc"))
            with mock.patch.object(rotina, "BASE_ROT", destino):
                restaurados, falhas = rotina._restaurar_zip(arquivo, tmp)
            self.assertEqual(sorted(restaurados), ["afk.db", "rotina.db"])
            self.assertEqual(falhas, [])
            conn = sqlite3.connect(os.path.join(destino, "rotina.db"))
            self.assertEqual(conn.execute("SELECT titulo FROM chats").fetchone(), ("G",))
            conn.close()


class TestRestoreSeguro(unittest.TestCase):
    def _db(self, path, titulo):
        import sqlite3
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER)")
        conn.execute("CREATE TABLE chats (chat_id INTEGER, tipo TEXT, titulo TEXT)")
        conn.execute("INSERT INTO chats VALUES (1, 'group', ?)", (titulo,))
        conn.commit()
        conn.close()

    def test_zip_duplicado_e_invalido_nao_aplica_nada(self):
        import sqlite3
        import zipfile

        import rotina
        with tempfile.TemporaryDirectory() as destino, tempfile.TemporaryDirectory() as tmp:
            self._db(os.path.join(destino, "rotina.db"), "Atual")
            novo = os.path.join(tmp, "novo.db")
            self._db(novo, "Novo")
            arquivo = os.path.join(tmp, "backup.zip")
            with zipfile.ZipFile(arquivo, "w") as zf:
                zf.write(novo, "rotina.db")
                zf.write(novo, "rotina.db")
            with mock.patch.object(rotina, "BASE_ROT", destino):
                restaurados, falhas = rotina._restaurar_zip(arquivo, tmp)
            self.assertEqual(restaurados, [])
            self.assertTrue(any("duplicado" in f for f in falhas))
            conn = sqlite3.connect(os.path.join(destino, "rotina.db"))
            self.assertEqual(conn.execute("SELECT titulo FROM chats").fetchone(), ("Atual",))
            conn.close()

    def test_zip_com_banco_invalido_nao_aplica_os_validos(self):
        import sqlite3
        import zipfile

        import rotina
        with tempfile.TemporaryDirectory() as destino, tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(destino, "misc"))
            self._db(os.path.join(destino, "rotina.db"), "Atual")
            novo = os.path.join(tmp, "novo.db")
            self._db(novo, "Novo")
            arquivo = os.path.join(tmp, "backup.zip")
            with zipfile.ZipFile(arquivo, "w") as zf:
                zf.write(novo, "rotina.db")
                zf.writestr("misc/afk.db", b"nao e sqlite")
            with mock.patch.object(rotina, "BASE_ROT", destino):
                restaurados, falhas = rotina._restaurar_zip(arquivo, tmp)
            self.assertEqual(restaurados, [])
            self.assertTrue(falhas)
            conn = sqlite3.connect(os.path.join(destino, "rotina.db"))
            self.assertEqual(conn.execute("SELECT titulo FROM chats").fetchone(), ("Atual",))
            conn.close()
