import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import rotina


class TestReivindicarSlot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rotina = rotina
        db_patch = patch.object(
            rotina, "DB_ROT", os.path.join(tmp.name, "rotina.db"))
        db_patch.start()
        self.addCleanup(db_patch.stop)
        schema_patch = patch.object(rotina, "_DB_SCHEMA_PATHS", set())
        schema_patch.start()
        self.addCleanup(schema_patch.stop)

    def test_first_claim_wins(self):
        claim = self.rotina._reivindicar_slot
        self.assertTrue(claim("dia", "2026-11-02", "12:00"))
        self.assertFalse(claim("dia", "2026-11-02", "12:00"))
        self.assertTrue(claim("dia", "2026-11-02", "20:00"))
        self.assertTrue(claim("resumo", "2026-11-02", ""))

    def test_liberar_slot_permite_nova_claim(self):
        self.assertTrue(self.rotina._reivindicar_slot("bak", "2026-11-08", ""))
        self.rotina._liberar_slot("bak", "2026-11-08", "")
        self.assertTrue(self.rotina._reivindicar_slot("bak", "2026-11-08", ""))

    def test_old_rows_are_pruned(self):
        conn = sqlite3.connect(self.rotina.DB_ROT)
        conn.execute("CREATE TABLE IF NOT EXISTS envios "
                     "(tipo TEXT, dia TEXT, slot TEXT, PRIMARY KEY (tipo, dia, slot))")
        conn.execute("INSERT INTO envios VALUES ('dia', '2026-10-01', '12:00')")
        conn.commit()
        conn.close()
        self.assertTrue(self.rotina._reivindicar_slot("dia", "2026-11-02", "12:00"))
        conn = sqlite3.connect(self.rotina.DB_ROT)
        rows = conn.execute("SELECT dia FROM envios").fetchall()
        conn.close()
        self.assertEqual(rows, [("2026-11-02",)])


class TestRetryRotina(unittest.TestCase):
    def test_janela_de_recuperacao(self):
        self.assertEqual(rotina._horario_pendente("12:30", ("12:00", "20:00")), "12:00")
        self.assertEqual(rotina._horario_pendente("21:30", ("21:00",)), "21:00")
        self.assertIsNone(rotina._horario_pendente("23:30", ("21:00",)))
        self.assertEqual(
            rotina._horario_pendente("23:30", ("09:00",), rotina._JANELA_DIA_MIN), "09:00")

    def test_backoff_crescente_e_teto(self):
        retry = rotina._RetryRotina()
        chave = ("casal", "2026-12-16", "")
        self.assertTrue(retry.pode(chave, 1000))
        self.assertFalse(retry.falhou(chave, 1000))
        self.assertFalse(retry.pode(chave, 1030))
        self.assertTrue(retry.pode(chave, 1060))
        self.assertFalse(retry.falhou(chave, 1060))
        self.assertFalse(retry.pode(chave, 1179))
        self.assertTrue(retry.pode(chave, 1180))

    def test_desiste_apos_maximo_e_sucesso_limpa(self):
        retry = rotina._RetryRotina()
        chave = ("dia", "2026-12-16", "12:00")
        agora = 0
        for _ in range(rotina._MAX_TENTATIVAS_PADRAO - 1):
            self.assertFalse(retry.falhou(chave, agora))
            agora = retry.proxima[chave]
        self.assertTrue(retry.falhou(chave, agora))
        self.assertFalse(retry.pode(chave, agora + 99999))
        retry.sucesso(chave)
        self.assertTrue(retry.pode(chave, agora))


class TestAtualizarSnapshotDeps(unittest.IsolatedAsyncioTestCase):
    async def test_pip_falhando_restaura_snapshot_e_reverte_codigo(self):
        status = NS(edit_text=AsyncMock(), chat_id=1, message_id=2)
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)),
                    effective_user=NS(id=1), effective_message=NS())
        comandos = []
        conteudo_snapshot = []

        async def run(args, timeout, env_extra=None):
            comandos.append(args)
            if args[:2] == ["git", "pull"]:
                return 0, "Updating abc1234..def5678\n 1 file changed"
            if args[:2] == ["git", "log"]:
                return 0, "titulo\x00- item\x1e"
            if "freeze" in args:
                return 0, "pacote==1.0\noutro==2.0"
            if "pip" in args and "requirements.txt" in args[-1]:
                return 1, "erro de rede"
            if "pip" in args:
                conteudo_snapshot.append(Path(args[-1]).read_text())
                return 0, ""
            return 0, ""

        with patch.object(rotina, "_maintenance_busy", False), \
                patch.object(rotina, "owner_id", return_value=1), \
                patch.object(rotina, "_run_command", side_effect=run), \
                patch.object(rotina, "versao_bot", return_value="1.0.0"):
            await rotina.cmd_atualizar(update, NS())
        self.assertIn(["git", "pull", "--ff-only", "origin", "master"], comandos)
        self.assertIn(["git", "reset", "--hard", "abc1234"], comandos)
        self.assertEqual(conteudo_snapshot, ["pacote==1.0\noutro==2.0\n"])
        final = status.edit_text.call_args_list[-1].args[0]
        self.assertIn("Código revertido", final)
        self.assertIn("Dependências restauradas do snapshot anterior", final)

    async def test_snapshot_indisponivel_nao_bloqueia_atualizacao(self):
        status = NS(edit_text=AsyncMock(), chat_id=1, message_id=2)
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)),
                    effective_user=NS(id=1), effective_message=NS())
        comandos = []

        async def run(args, timeout, env_extra=None):
            comandos.append(args)
            if args[:2] == ["git", "pull"]:
                return 0, "Already up to date."
            if "freeze" in args:
                return 1, "pip quebrado"
            return 0, ""

        with patch.object(rotina, "_maintenance_busy", False), \
                patch.object(rotina, "owner_id", return_value=1), \
                patch.object(rotina, "_run_command", side_effect=run), \
                patch.object(rotina, "_restart_process", AsyncMock()) as restart, \
                patch.object(rotina, "versao_bot", return_value="1.0.0"):
            await rotina.cmd_atualizar(update, NS())
        restart.assert_awaited_once()
        instalacoes = [c for c in comandos if "pip" in c and "install" in c]
        self.assertEqual(len(instalacoes), 2)


class TestDesistenciaAlertaDono(unittest.IsolatedAsyncioTestCase):
    async def test_ranking_desiste_e_alerta_dono(self):
        import time as _time
        clock = _time.struct_time((2026, 12, 16, 12, 2, 0, 0, 350, 2))
        calls = 0
        real_sleep = asyncio.sleep

        async def pause(*args):
            nonlocal calls
            calls += 1
            await real_sleep(0.05)
            if calls == 14:
                raise asyncio.CancelledError

        alertas = []

        async def send(chat_id, text, parse_mode=None):
            if chat_id == 999:
                alertas.append(text)
                return
            raise RuntimeError("rede caiu")

        bot = NS(send_message=AsyncMock(side_effect=send))
        relogio = [1000000.0]

        def avancar():
            relogio[0] += 10000
            return relogio[0]

        with tempfile.TemporaryDirectory() as td, \
                patch.object(rotina, "DB_ROT", os.path.join(td, "rotina.db")), \
                patch.object(rotina, "_DB_SCHEMA_PATHS", set()), \
                patch.object(rotina, "owner_id", return_value=999), \
                patch.object(rotina.time, "time", side_effect=avancar), \
                patch.object(rotina.time, "gmtime", return_value=clock), \
                patch.object(rotina.asyncio, "sleep", side_effect=pause), \
                patch.object(rotina, "_chats_grupo", return_value=[-1]), \
                patch.object(rotina, "_top", return_value=[("Nome", 3)]):
            with self.assertRaises(asyncio.CancelledError):
                await rotina.rotina_loop(NS(bot=bot))
        self.assertEqual(len(alertas), 1)
        self.assertIn("desisti por hoje", alertas[0])


if __name__ == "__main__":
    unittest.main()
