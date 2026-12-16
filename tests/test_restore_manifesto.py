import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
import zipfile
from unittest import mock

import rotina
import utils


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
