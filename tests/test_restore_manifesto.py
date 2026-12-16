import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

import rotina
import utils
from media import fastpath


def _criar_rotina(path, titulo):
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER)")
        conn.execute("CREATE TABLE chats (chat_id INTEGER, tipo TEXT, titulo TEXT)")
        conn.execute("INSERT INTO chats VALUES (1, 'group', ?)", (titulo,))
        conn.commit()
    finally:
        conn.close()


def _titulo(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT titulo FROM chats").fetchone()[0]
    finally:
        conn.close()


class ManifestoBackupTests(unittest.TestCase):
    def test_manifesto_presente_e_hashes_conferem(self):
        with tempfile.TemporaryDirectory() as origem, \
                tempfile.TemporaryDirectory() as tmp:
            _criar_rotina(os.path.join(origem, "rotina.db"), "G")
            with mock.patch.object(rotina, "BASE_ROT", origem):
                arquivo, incluidos, esperados = rotina._montar_backup_zip(tmp)
            self.assertEqual((incluidos, esperados), (1, 1))
            with zipfile.ZipFile(arquivo) as zf:
                self.assertEqual(sorted(zf.namelist()),
                                 ["manifesto.json", "rotina.db"])
                manifesto = json.loads(zf.read("manifesto.json"))
                conteudo = zf.read("rotina.db")
            self.assertTrue(manifesto["completo"])
            self.assertEqual(manifesto["esperados"], ["rotina.db"])
            self.assertEqual(manifesto["faltantes"], [])
            item = manifesto["arquivos"][0]
            self.assertEqual(item["nome"], "rotina.db")
            self.assertEqual(item["tamanho"], len(conteudo))
            self.assertEqual(item["sha256"], hashlib.sha256(conteudo).hexdigest())

    def test_hash_adulterado_recusa_sem_aplicar(self):
        with tempfile.TemporaryDirectory() as destino, \
                tempfile.TemporaryDirectory() as tmp:
            _criar_rotina(os.path.join(destino, "rotina.db"), "Atual")
            novo = os.path.join(tmp, "novo.db")
            _criar_rotina(novo, "Novo")
            with open(novo, "rb") as f:
                conteudo = f.read()
            manifesto = {
                "versao": 1, "completo": True,
                "esperados": ["rotina.db"], "faltantes": [],
                "arquivos": [{"nome": "rotina.db", "tamanho": len(conteudo),
                              "sha256": "0" * 64}],
            }
            arquivo = os.path.join(tmp, "backup.zip")
            with zipfile.ZipFile(arquivo, "w") as zf:
                zf.write(novo, "rotina.db")
                zf.writestr("manifesto.json", json.dumps(manifesto))
            with mock.patch.object(rotina, "BASE_ROT", destino):
                restaurados, falhas = rotina._restaurar_zip(arquivo, tmp)
            self.assertEqual(restaurados, [])
            self.assertTrue(any("SHA-256" in f for f in falhas))
            self.assertEqual(_titulo(os.path.join(destino, "rotina.db")), "Atual")

    def test_banco_fora_do_manifesto_recusa_sem_aplicar(self):
        with tempfile.TemporaryDirectory() as destino, \
                tempfile.TemporaryDirectory() as tmp:
            _criar_rotina(os.path.join(destino, "rotina.db"), "Atual")
            novo = os.path.join(tmp, "novo.db")
            _criar_rotina(novo, "Novo")
            manifesto = {
                "versao": 1, "completo": False,
                "esperados": ["rotina.db"], "faltantes": ["rotina.db"],
                "arquivos": [],
            }
            arquivo = os.path.join(tmp, "backup.zip")
            with zipfile.ZipFile(arquivo, "w") as zf:
                zf.write(novo, "rotina.db")
                zf.writestr("manifesto.json", json.dumps(manifesto))
            with mock.patch.object(rotina, "BASE_ROT", destino):
                restaurados, falhas = rotina._restaurar_zip(arquivo, tmp)
            self.assertEqual(restaurados, [])
            self.assertTrue(any("fora do manifesto" in f for f in falhas))
            self.assertEqual(_titulo(os.path.join(destino, "rotina.db")), "Atual")

    def test_zip_sem_manifesto_restaura(self):
        with tempfile.TemporaryDirectory() as destino, \
                tempfile.TemporaryDirectory() as tmp:
            _criar_rotina(os.path.join(destino, "rotina.db"), "Atual")
            novo = os.path.join(tmp, "novo.db")
            _criar_rotina(novo, "Novo")
            arquivo = os.path.join(tmp, "backup.zip")
            with zipfile.ZipFile(arquivo, "w") as zf:
                zf.write(novo, "rotina.db")
            with mock.patch.object(rotina, "BASE_ROT", destino):
                restaurados, falhas = rotina._restaurar_zip(arquivo, tmp)
            self.assertEqual(restaurados, ["rotina.db"])
            self.assertEqual(falhas, [])
            self.assertEqual(_titulo(os.path.join(destino, "rotina.db")), "Novo")

    def test_backup_parcial_marca_incompleto_no_manifesto(self):
        with tempfile.TemporaryDirectory() as origem, \
                tempfile.TemporaryDirectory() as destino, \
                tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(origem, "misc"))
            _criar_rotina(os.path.join(origem, "rotina.db"), "G")
            with open(os.path.join(origem, "misc", "afk.db"), "wb") as f:
                f.write(b"nao e sqlite" * 64)
            with mock.patch.object(rotina, "BASE_ROT", origem):
                arquivo, incluidos, esperados = rotina._montar_backup_zip(tmp)
            self.assertEqual((incluidos, esperados), (1, 2))
            with zipfile.ZipFile(arquivo) as zf:
                manifesto = json.loads(zf.read("manifesto.json"))
            self.assertFalse(manifesto["completo"])
            self.assertEqual(manifesto["faltantes"], ["afk.db"])
            self.assertEqual([a["nome"] for a in manifesto["arquivos"]],
                             ["rotina.db"])
            with mock.patch.object(rotina, "BASE_ROT", destino):
                restaurados, falhas = rotina._restaurar_zip(arquivo, tmp)
            self.assertEqual(restaurados, ["rotina.db"])
            self.assertTrue(any("backup parcial" in f and "afk.db" in f
                                for f in falhas))


class BloqueioRestoreTests(unittest.TestCase):
    def test_escritores_sincronos_nao_escrevem_durante_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "rotina.db")
            with mock.patch.object(rotina, "DB_ROT", db), \
                    mock.patch.object(rotina, "_restore_busy", True):
                self.assertIsNone(rotina._reivindicar_slot("dia", "2026-12-16", "12:00"))
                rotina._liberar_slot("dia", "2026-12-16", "12:00")
                rotina._registrar_msg(-1, "group", "G", 1, "Nome", "2026-12-16")
                rotina._esquecer_chat(-1)
                rotina._apagar_casal(-1, "2026-12-16")
                self.assertFalse(rotina._migrar_chat_id(-1, -2))
            self.assertFalse(os.path.exists(db))

    def test_restore_expira_se_travar(self):
        utils.marcar_restore(True)
        try:
            with mock.patch.object(utils, "RESTORE_MAX_SEGUNDOS", 10), \
                    mock.patch.object(utils, "_restore_desde",
                                      time.monotonic() - 11):
                self.assertFalse(utils.restore_ativo())
        finally:
            utils.marcar_restore(False)


class RotinaDuranteRestoreTests(unittest.TestCase):
    def test_restore_aguarda_escritores_e_nao_reusa_conexao_antiga(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "rotina.db")
            dentro = threading.Event()
            liberar = threading.Event()
            ordem = []
            self.addCleanup(liberar.set)
            self.addCleanup(utils.marcar_restore, False)
            self.addCleanup(rotina._fechar_write_conn)
            db_real = rotina._db
            chamadas = []

            def db_controlado(*args, **kwargs):
                chamadas.append(1)
                if len(chamadas) == 1:
                    dentro.set()
                    if not liberar.wait(timeout=10):
                        raise AssertionError("escritor não foi liberado")
                return db_real(*args, **kwargs)

            def escritor1():
                rotina._registrar_msg(-1, "group", "G", 1, "Nome",
                                      "2026-12-16")
                ordem.append(("registrar", utils.restore_ativo()))

            def escritor2():
                rotina._esquecer_chat(-1)
                ordem.append(("esquecer", utils.restore_ativo()))

            def ativar_restore():
                utils.marcar_restore(True)
                ordem.append(("restore_ativado", utils.restore_ativo()))

            with mock.patch.object(rotina, "DB_ROT", db), \
                    mock.patch.object(rotina, "_db",
                                      side_effect=db_controlado):
                t1 = threading.Thread(target=escritor1)
                t1.start()
                self.assertTrue(dentro.wait(timeout=10))
                t2 = threading.Thread(target=escritor2)
                t2.start()
                limite = time.monotonic() + 10
                while time.monotonic() < limite:
                    with utils._restore_cond:
                        if utils._restore_leitores >= 2:
                            break
                    time.sleep(0.005)
                else:
                    self.fail("segundo escritor não entrou no gate")
                t3 = threading.Thread(target=ativar_restore)
                t3.start()
                self.assertTrue(_esperar_ativacao_pendente())
                self.assertEqual(ordem, [])
                liberar.set()
                for t in (t1, t2, t3):
                    t.join(timeout=10)
                    self.assertFalse(t.is_alive())
                self.assertEqual(ordem, [("registrar", False),
                                         ("esquecer", False),
                                         ("restore_ativado", True)])
                conexao_antiga = rotina._write_conn
                self.assertIsNotNone(conexao_antiga)
                rotina._registrar_msg(-2, "group", "H", 2, "Outro",
                                      "2026-12-16")
                self.assertIsNone(rotina._reivindicar_slot(
                    "dia", "2026-12-16", "12:00"))
                rotina._fechar_write_conn()
                self.assertIsNone(rotina._write_conn)
                utils.marcar_restore(False)
                rotina._registrar_msg(-2, "group", "H", 2, "Outro",
                                      "2026-12-16")
                self.assertIsNotNone(rotina._write_conn)
                self.assertIsNot(rotina._write_conn, conexao_antiga)
            conn = sqlite3.connect(db)
            try:
                self.assertEqual(
                    conn.execute("PRAGMA integrity_check").fetchone()[0],
                    "ok")
                self.assertEqual(conn.execute(
                    "SELECT chat_id, qtd FROM msgs ORDER BY chat_id"
                ).fetchall(), [(-2, 1), (-1, 1)])
                self.assertEqual(conn.execute(
                    "SELECT chat_id FROM chats").fetchall(), [(-2,)])
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM envios").fetchone()[0], 0)
            finally:
                conn.close()

    def test_substituicao_real_do_arquivo_com_escritor_concorrente(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "rotina.db")
            novo = os.path.join(tmp, "novo.db")
            dentro = threading.Event()
            liberar = threading.Event()
            ordem = []
            self.addCleanup(liberar.set)
            self.addCleanup(utils.marcar_restore, False)
            self.addCleanup(rotina._fechar_write_conn)
            with mock.patch.object(rotina, "DB_ROT", db):
                rotina._registrar_msg(-1, "group", "A", 1, "Nome",
                                      "2026-12-16")
                rotina._fechar_write_conn()
            with mock.patch.object(rotina, "DB_ROT", novo):
                rotina._registrar_msg(-3, "group", "B", 3, "Nome",
                                      "2026-12-16")
                rotina._fechar_write_conn()
            db_real = rotina._db
            chamadas = []

            def db_controlado(*args, **kwargs):
                chamadas.append(1)
                if len(chamadas) == 1:
                    dentro.set()
                    if not liberar.wait(timeout=10):
                        raise AssertionError("escritor não foi liberado")
                return db_real(*args, **kwargs)

            def escritor():
                rotina._registrar_msg(-2, "group", "Antes", 2, "Nome",
                                      "2026-12-16")
                ordem.append(("escritor", utils.restore_ativo()))

            def ativar_restore():
                utils.marcar_restore(True)
                ordem.append(("restore_ativado", utils.restore_ativo()))

            with mock.patch.object(rotina, "DB_ROT", db), \
                    mock.patch.object(rotina, "_db",
                                      side_effect=db_controlado):
                t1 = threading.Thread(target=escritor)
                t1.start()
                self.assertTrue(dentro.wait(timeout=10))
                t2 = threading.Thread(target=ativar_restore)
                t2.start()
                self.assertTrue(_esperar_ativacao_pendente())
                self.assertFalse(utils.restore_ativo())
                liberar.set()
                for t in (t1, t2):
                    t.join(timeout=10)
                    self.assertFalse(t.is_alive())
                self.assertEqual(ordem, [("escritor", False),
                                         ("restore_ativado", True)])
                rotina._fechar_write_conn()
                for sufixo in ("", "-wal", "-shm"):
                    try:
                        os.unlink(db + sufixo)
                    except OSError:
                        pass
                os.replace(novo, db)
                rotina._registrar_msg(-4, "group", "Meio", 4, "Nome",
                                      "2026-12-16")
                utils.marcar_restore(False)
                rotina._registrar_msg(-5, "group", "Pos", 5, "Nome",
                                      "2026-12-16")
                rotina._fechar_write_conn()
            conn = sqlite3.connect(db)
            try:
                self.assertEqual(
                    conn.execute("PRAGMA integrity_check").fetchone()[0],
                    "ok")
                self.assertEqual(conn.execute(
                    "SELECT chat_id, titulo FROM chats ORDER BY chat_id"
                ).fetchall(), [(-5, "Pos"), (-3, "B")])
                self.assertEqual(conn.execute(
                    "SELECT chat_id, qtd FROM msgs ORDER BY chat_id"
                ).fetchall(), [(-5, 1), (-3, 1)])
            finally:
                conn.close()


def _esperar_ativacao_pendente():
    limite = time.monotonic() + 10
    while time.monotonic() < limite:
        with utils._restore_cond:
            if utils._restore_escritores_esperando > 0:
                return True
        time.sleep(0.005)
    return False


class LimpezaDuranteRestoreTests(unittest.IsolatedAsyncioTestCase):
    def _cache_com_expirado(self, td):
        path = os.path.join(td, "media_cache.db")
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "CREATE TABLE cache (url TEXT PRIMARY KEY, file_id TEXT, "
                "kind TEXT, ts REAL)")
            conn.execute(
                "INSERT INTO cache VALUES ('https://example.com/v', 'FID', "
                "'video', 0)")
            conn.commit()
        finally:
            conn.close()
        return path

    def _linhas_cache(self, path):
        conn = sqlite3.connect(path)
        try:
            return conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        finally:
            conn.close()

    async def test_delete_e_vacuum_nao_executam_com_restore_ativo(self):
        with tempfile.TemporaryDirectory() as td:
            cache = self._cache_com_expirado(td)
            utils.marcar_restore(True)
            self.addCleanup(utils.marcar_restore, False)
            with mock.patch.dict(os.environ, {"BOT_TMPDIR": td}), \
                    mock.patch.object(fastpath, "DB_PATH", cache), \
                    mock.patch.object(rotina, "_db_files",
                                      return_value=[cache]), \
                    mock.patch.object(rotina, "_vacuum") as vacuum:
                self.assertEqual(await rotina.limpeza_diaria(), {})
            vacuum.assert_not_called()
            self.assertEqual(self._linhas_cache(cache), 1)

    async def test_restore_aguarda_vacuum_e_pula_os_seguintes(self):
        with tempfile.TemporaryDirectory() as td:
            db1 = os.path.join(td, "um.db")
            db2 = os.path.join(td, "dois.db")
            chamadas = []
            dentro = threading.Event()
            liberar = threading.Event()
            restore_concluido = threading.Event()
            self.addCleanup(liberar.set)
            self.addCleanup(utils.marcar_restore, False)

            def vacuum_controlado(path):
                if path == db1:
                    dentro.set()
                    if not liberar.wait(timeout=10):
                        raise AssertionError("vacuum não foi liberado")
                chamadas.append((path, utils.restore_ativo()))
                return 10

            def ativar_restore():
                utils.marcar_restore(True)
                restore_concluido.set()

            with mock.patch.dict(os.environ, {"BOT_TMPDIR": td}), \
                    mock.patch.object(fastpath, "DB_PATH",
                                      os.path.join(td, "ausente.db")), \
                    mock.patch.object(rotina, "_db_files",
                                      return_value=[db1, db2]), \
                    mock.patch.object(rotina, "_vacuum",
                                      side_effect=vacuum_controlado):
                tarefa = asyncio.create_task(rotina.limpeza_diaria())
                self.assertTrue(await asyncio.to_thread(dentro.wait, 10))
                thread = threading.Thread(target=ativar_restore)
                thread.start()
                self.assertTrue(
                    await asyncio.to_thread(_esperar_ativacao_pendente))
                self.assertFalse(restore_concluido.is_set())
                liberar.set()
                res = await asyncio.wait_for(tarefa, 10)
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
            self.assertEqual(chamadas, [(db1, False)])
            self.assertEqual(res, {"um.db": 10})
            self.assertTrue(utils.restore_ativo())

    async def test_restore_aguarda_delete_e_vacuum_nao_executa(self):
        with tempfile.TemporaryDirectory() as td:
            cache = self._cache_com_expirado(td)
            dentro = threading.Event()
            liberar = threading.Event()
            restore_concluido = threading.Event()
            self.addCleanup(liberar.set)
            self.addCleanup(utils.marcar_restore, False)
            connect_real = sqlite3.connect
            ordem = []

            def connect_controlado(*args, **kwargs):
                dentro.set()
                if not liberar.wait(timeout=10):
                    raise AssertionError("delete não foi liberado")
                ordem.append(("delete", utils.restore_ativo()))
                return connect_real(*args, **kwargs)

            def ativar_restore():
                utils.marcar_restore(True)
                ordem.append(("restore_ativado", utils.restore_ativo()))
                restore_concluido.set()

            with mock.patch.dict(os.environ, {"BOT_TMPDIR": td}), \
                    mock.patch.object(fastpath, "DB_PATH", cache), \
                    mock.patch.object(rotina, "_db_files",
                                      return_value=[cache]), \
                    mock.patch.object(rotina, "_vacuum") as vacuum, \
                    mock.patch.object(sqlite3, "connect",
                                      side_effect=connect_controlado):
                tarefa = asyncio.create_task(rotina.limpeza_diaria())
                self.assertTrue(await asyncio.to_thread(dentro.wait, 10))
                thread = threading.Thread(target=ativar_restore)
                thread.start()
                self.assertTrue(
                    await asyncio.to_thread(_esperar_ativacao_pendente))
                self.assertFalse(restore_concluido.is_set())
                liberar.set()
                res = await asyncio.wait_for(tarefa, 10)
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
            vacuum.assert_not_called()
            self.assertEqual(res, {"cache_rows": 1})
            self.assertEqual(ordem, [("delete", False),
                                     ("restore_ativado", True)])
            self.assertEqual(self._linhas_cache(cache), 0)
            self.assertTrue(utils.restore_ativo())


class BloqueioRestoreAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_aguardar_fim_restore_libera_quando_termina(self):
        with mock.patch.object(rotina, "_restore_busy", True):
            tarefa = asyncio.create_task(rotina._aguardar_fim_restore())
            await asyncio.sleep(0.05)
            self.assertFalse(tarefa.done())
            rotina._restore_busy = False
            await asyncio.wait_for(tarefa, 10)


if __name__ == "__main__":
    unittest.main()


class VacuumCondicionalTests(unittest.TestCase):
    def _banco(self, tmp, linhas):
        import sqlite3
        path = os.path.join(tmp, 'banco.db')
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.executemany("INSERT INTO t VALUES (?)",
                         [('x' * 1000,) for _ in range(linhas)])
        conn.commit()
        conn.close()
        return path

    def test_vacuum_pulado_com_freelist_baixo(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._banco(tmp, 10)
            self.assertEqual(rotina._vacuum(path), -2)

    def test_vacuum_executado_com_freelist_alto(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = self._banco(tmp, 500)
            conn = sqlite3.connect(path)
            conn.execute("DELETE FROM t")
            conn.commit()
            livres = conn.execute("PRAGMA freelist_count").fetchone()[0]
            conn.close()
            self.assertGreaterEqual(livres, 64)
            tamanho = rotina._vacuum(path)
            self.assertGreaterEqual(tamanho, 0)
            conn = sqlite3.connect(path)
            self.assertEqual(
                conn.execute("PRAGMA freelist_count").fetchone()[0], 0)
            conn.close()
