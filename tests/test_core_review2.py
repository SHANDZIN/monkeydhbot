import asyncio
import logging
import os
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import diagnostics as diag
import rotina
import settings
import utils
from dispatch import MessageUpdateProcessor


def _criar_db(path, tabela, colunas, linhas=()):
    conn = sqlite3.connect(path)
    try:
        conn.execute(f"CREATE TABLE {tabela} ({colunas})")
        for linha in linhas:
            conn.execute(f"INSERT INTO {tabela} VALUES ({','.join('?' * len(linha))})", linha)
        conn.commit()
    finally:
        conn.close()


def _criar_rotina(path, titulo):
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER)")
        conn.execute("CREATE TABLE chats (chat_id INTEGER, tipo TEXT, titulo TEXT)")
        conn.execute("INSERT INTO chats VALUES (1, 'group', ?)", (titulo,))
        conn.commit()
    finally:
        conn.close()


class SettingsTests(unittest.TestCase):
    def test_on_e_sim_ativam_e_path_e_recusado(self):
        for flag in ("on", "sim", "s"):
            with patch.dict(os.environ, {"USE_LOCAL_API": flag,
                                         "LOCAL_API_URL": "http://127.0.0.1:8081"}):
                self.assertTrue(settings.telegram_api_config()[0])
        with patch.dict(os.environ, {"USE_LOCAL_API": "on",
                                     "LOCAL_API_URL": "http://127.0.0.1:8081/foo"}):
            with self.assertRaises(ValueError):
                settings.telegram_api_config()
        with patch.dict(os.environ, {"USE_LOCAL_API": "talvez"}):
            self.assertFalse(settings.telegram_api_config()[0])


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_mantem_lock_em_uso(self):
        processor = MessageUpdateProcessor(2)
        processor._messages[(1, 2)] = {"lock": asyncio.Lock(), "users": 1}
        processor._messages[(1, 3)] = {"lock": asyncio.Lock(), "users": 0}
        await processor.shutdown()
        self.assertIn((1, 2), processor._messages)
        self.assertNotIn((1, 3), processor._messages)


class UtilsTests(unittest.IsolatedAsyncioTestCase):
    async def test_speed_libera_trava_se_reply_falhar(self):
        update = NS(effective_user=NS(id=1),
                    message=NS(reply_text=AsyncMock(side_effect=RuntimeError("flood"))))
        with patch.object(utils, "_dono", return_value=True), \
                patch.object(utils, "_speed_busy", False):
            await utils.cmd_speed(update, NS())
            self.assertFalse(utils._speed_busy)


class RotinaTests(unittest.TestCase):
    def test_db_apagado_recria_schema(self):
        with tempfile.TemporaryDirectory() as td:
            caminho = os.path.join(td, "rotina.db")
            with patch.object(rotina, "DB_ROT", caminho), \
                    patch.object(rotina, "_DB_SCHEMA_PATHS", {caminho}):
                conn = rotina._db()
                conn.close()
                os.unlink(caminho)
                conn = rotina._db()
                try:
                    tabelas = {r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                finally:
                    conn.close()
            self.assertTrue({"msgs", "chats", "envios"} <= tabelas)

    def test_rollback_cobre_banco_que_falhou_no_meio(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _criar_rotina(base / "rotina.db", "antigo")
            (base / "misc").mkdir()
            _criar_db(base / "misc" / "afk.db", "afk",
                      "user_id INTEGER, nome TEXT, username TEXT, motivo TEXT, desde REAL, mencoes TEXT",
                      [(1, "velha", None, None, 0, None)])
            novo_rotina = base / "novo-rotina.db"
            _criar_rotina(novo_rotina, "novo")
            novo_afk = base / "novo-afk.db"
            _criar_db(novo_afk, "afk",
                      "user_id INTEGER, nome TEXT, username TEXT, motivo TEXT, desde REAL, mencoes TEXT",
                      [(1, "nova", None, None, 0, None)])
            real = rotina._copiar_db
            chamadas = {"aplicar": 0}

            def copiar(origem, destino, validar=False):
                if validar:
                    chamadas["aplicar"] += 1
                    if chamadas["aplicar"] == 2:
                        Path(destino).write_bytes(b"parcial")
                        raise OSError("disco cheio")
                return real(origem, destino, validar)

            with patch.object(rotina, "BASE_ROT", td), \
                    patch.object(rotina, "_copiar_db", side_effect=copiar):
                with self.assertRaises(OSError):
                    rotina._aplicar_restore(
                        [("rotina.db", str(novo_rotina)), ("afk.db", str(novo_afk))], td)
            conn = sqlite3.connect(base / "rotina.db")
            try:
                self.assertEqual(conn.execute("SELECT titulo FROM chats").fetchone()[0], "antigo")
            finally:
                conn.close()
            conn = sqlite3.connect(base / "misc" / "afk.db")
            try:
                self.assertEqual(conn.execute("SELECT nome FROM afk").fetchone()[0], "velha")
            finally:
                conn.close()

    def test_zip_lista_ignorados(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            origem = base / "origem.db"
            _criar_rotina(origem, "novo")
            arquivo = base / "backup.zip"
            with zipfile.ZipFile(arquivo, "w") as zf:
                zf.write(origem, "ROTINA.DB")
                zf.writestr("notas.txt", "oi")
            extracao = base / "extracao"
            extracao.mkdir()
            with patch.object(rotina, "BASE_ROT", td):
                restaurados, falhas = rotina._restaurar_zip(str(arquivo), str(extracao))
            self.assertEqual(restaurados, ["rotina.db"])
            self.assertTrue(any("ignorados: notas.txt" in f for f in falhas))


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_envia_erros_pendentes(self):
        with tempfile.TemporaryDirectory() as td:
            service = diag.Diagnostics(Path(td), owner=1, alerts=True)
            service.bot = NS(send_document=AsyncMock())
            service.record_error("erro pendente")
            await service.stop()
            service.bot.send_document.assert_awaited_once()
            self.assertEqual(service.pending_count, 0)

    def test_coletor_com_format_quebrado_nao_recursa(self):
        service = Mock()
        collector = diag.ErrorCollector(service)
        collector.setFormatter(NS(format=Mock(side_effect=ValueError("boom"))))
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "msg", (), None)
        collector.emit(record)
        service.record_error.assert_called_once()


class MainTests(unittest.IsolatedAsyncioTestCase):
    async def test_on_error_sem_erro_e_auto_dl_protegido(self):
        with patch("dotenv.load_dotenv", return_value=False):
            import main
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(await main.on_error(None, NS(error=None)))
        update, context = NS(), NS()
        with patch.object(main, "_auto_dl_impl",
                          AsyncMock(side_effect=RuntimeError("boom"))) as impl, \
                self.assertLogs(level="ERROR"):
            self.assertIsNone(await main.auto_dl(update, context))
        impl.assert_awaited_once_with(update, context)


class Review3Tests(unittest.IsolatedAsyncioTestCase):
    def test_chat_morto_so_textos_especificos(self):
        from telegram.error import Forbidden
        self.assertFalse(rotina._chat_morto(Forbidden("not enough rights to send text messages")))
        self.assertFalse(rotina._chat_morto(Forbidden("bot was blocked by the user")))
        self.assertTrue(rotina._chat_morto(Forbidden("bot was kicked from the group chat")))
        self.assertTrue(rotina._chat_morto(Exception("Chat not found")))

    def test_localhost_com_ponto_final(self):
        with patch.dict(os.environ, {"USE_LOCAL_API": "on",
                                     "LOCAL_API_URL": "http://localhost.:8081"}):
            self.assertEqual(settings.telegram_api_config(),
                             (True, "http://localhost:8081", 1900))

    def test_owner_negativo_rejeitado(self):
        with patch.dict(os.environ, {"OWNER_ID": "-5", "ADMIN_ID": "42"}), \
                patch.object(utils, "_owner_invalid_warned", set()):
            self.assertEqual(utils.owner_id(), 42)

    def test_categoria_erro_sem_falso_positivo_age(self):
        self.assertEqual(diag._categoria_erro("Unable to download webpage"), "outro erro")
        self.assertEqual(diag._categoria_erro("age-restricted video"), "restrição de idade")
        self.assertEqual(diag._categoria_erro("Instagram private account"),
                         "instagram sem acesso")

    def test_restore_sobre_banco_atual_corrompido(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "rotina.db").write_bytes(b"lixo nao sqlite" * 100)
            novo = base / "novo.db"
            _criar_rotina(novo, "novo")
            with patch.object(rotina, "BASE_ROT", td):
                aplicados = rotina._aplicar_restore([("rotina.db", str(novo))], td)
            self.assertEqual(aplicados, ["rotina.db"])
            conn = sqlite3.connect(base / "rotina.db")
            try:
                self.assertEqual(conn.execute("SELECT titulo FROM chats").fetchone()[0], "novo")
            finally:
                conn.close()

    def test_zip_teto_real_acumulado(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            arquivo = base / "backup.zip"
            with zipfile.ZipFile(arquivo, "w") as zf:
                zf.writestr("rotina.db", b"x" * 300)
                zf.writestr("afk.db", b"y" * 300)
            extracao = base / "extracao"
            extracao.mkdir()
            with patch.object(rotina, "BASE_ROT", td), \
                    patch.object(rotina, "_ZIP_TOTAL_MAX", 500):
                restaurados, falhas = rotina._restaurar_zip(str(arquivo), str(extracao))
            self.assertEqual(restaurados, [])
            self.assertTrue(any("grande demais" in f for f in falhas))

    async def test_backup_e_limpeza_respeitam_restore(self):
        bot = NS(send_document=AsyncMock())
        with patch.object(rotina, "_restore_busy", True):
            self.assertEqual(await rotina._exec_backup(bot, 1), 0)
            self.assertEqual(await rotina.limpeza_diaria(), {})
        bot.send_document.assert_not_awaited()


    async def test_documento_com_caption_e_kang_com_link_vao_pro_autodl(self):
        with patch("dotenv.load_dotenv", return_value=False):
            import main
        doc = NS(file_name="foto.jpg", file_size=10)
        msg = NS(document=doc, caption="https://example.org/post")
        update = NS(message=msg, effective_user=NS(id=2), effective_message=msg)
        with patch.object(main, "auto_dl", AsyncMock()) as autodl, \
                patch.object(main, "cookies_doc_handler", AsyncMock()) as cookies:
            await main._documento_ou_link(update, NS())
        autodl.assert_awaited_once()
        cookies.assert_not_awaited()
        msg2 = NS(text="https://example.org/post", caption=None)
        update2 = NS(effective_message=msg2)
        with patch.object(main, "auto_dl", AsyncMock()) as autodl, \
                patch.object(main, "kang_creation_reply", AsyncMock()) as kang:
            await main._kang_reply_ou_link(update2, NS())
        autodl.assert_awaited_once()
        kang.assert_not_awaited()

    async def test_atualizar_sem_compilar_reverte(self):
        status = NS(edit_text=AsyncMock(), chat_id=1, message_id=2)
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)),
                    effective_user=NS(id=1), effective_message=NS())
        comandos = []

        async def run(args, timeout, env_extra=None):
            comandos.append(args)
            if args[:2] == ["git", "pull"]:
                return 0, "Updating abc1234..def5678\n 1 file changed"
            if args[:2] == ["git", "log"]:
                return 0, "titulo\x00- item\x1e"
            if "compileall" in args:
                return 1, "SyntaxError"
            return 0, ""

        with patch.object(rotina, "_maintenance_busy", False), \
                patch.object(rotina, "owner_id", return_value=1), \
                patch.object(rotina, "_run_command", side_effect=run), \
                patch.object(rotina, "versao_bot", return_value="1.0.0"):
            await rotina.cmd_atualizar(update, NS())
        self.assertIn(["git", "reset", "--hard", "abc1234"], comandos)
        self.assertIn("revertido", status.edit_text.call_args_list[-1].args[0])


class NucleoReviewTests(unittest.IsolatedAsyncioTestCase):
    def test_migracao_move_ranking_casal_e_chatbot(self):
        with tempfile.TemporaryDirectory() as td:
            caminho = os.path.join(td, "rotina.db")
            conn = sqlite3.connect(caminho)
            conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER, PRIMARY KEY (chat_id, user_id, dia))")
            conn.execute("CREATE TABLE chats (chat_id INTEGER PRIMARY KEY, tipo TEXT, titulo TEXT)")
            conn.execute("CREATE TABLE casal (chat_id INTEGER, dia TEXT, user_a INTEGER, nome_a TEXT, user_b INTEGER, nome_b TEXT, PRIMARY KEY (chat_id, dia))")
            conn.execute("CREATE TABLE chatbot_config (chat_id INTEGER PRIMARY KEY, ativo INTEGER NOT NULL)")
            conn.executemany("INSERT INTO msgs VALUES (?,?,?,?,?)",
                             [(-100, 1, "Ana", "2026-12-16", 3), (-200, 1, "Ana", "2026-12-16", 2),
                              (-100, 2, "Beto", "2026-12-16", 5)])
            conn.execute("INSERT INTO chats VALUES (-100, 'group', 'Grupo')")
            conn.execute("INSERT INTO casal VALUES (-100, '2026-12-16', 1, 'Ana', 2, 'Beto')")
            conn.execute("INSERT INTO chatbot_config VALUES (-100, 1)")
            conn.commit()
            conn.close()
            with patch.object(rotina, "DB_ROT", caminho), \
                    patch.object(rotina, "_DB_SCHEMA_PATHS", {caminho}):
                self.assertTrue(rotina._migrar_chat_id(-100, -200))
            conn = sqlite3.connect(caminho)
            self.assertEqual(conn.execute(
                "SELECT qtd FROM msgs WHERE chat_id=-200 AND user_id=1").fetchone(), (5,))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM msgs WHERE chat_id=-100").fetchone(), (0,))
            self.assertEqual(conn.execute(
                "SELECT tipo FROM chats WHERE chat_id=-200").fetchone(), ("supergroup",))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM casal WHERE chat_id=-200").fetchone(), (1,))
            self.assertEqual(conn.execute(
                "SELECT ativo FROM chatbot_config WHERE chat_id=-200").fetchone(), (1,))
            conn.close()

    async def test_dispatch_descarta_excesso_na_mesma_mensagem(self):
        processor = MessageUpdateProcessor(32)
        processor._messages[(1, 2)] = {"lock": asyncio.Lock(), "users": 5}
        executou = []

        async def trabalho():
            executou.append(1)

        update = NS(effective_message=NS(chat_id=1, message_id=2))
        await processor.do_process_update(update, trabalho())
        self.assertEqual(executou, [])

    async def test_dispatch_espera_restore_terminar(self):
        processor = MessageUpdateProcessor(32)
        executou = []

        async def trabalho():
            executou.append(1)

        update = NS(effective_message=NS(chat_id=1, message_id=3))
        utils.marcar_restore(True)
        try:
            tarefa = asyncio.create_task(processor.do_process_update(update, trabalho()))
            await asyncio.sleep(0.05)
            self.assertEqual(executou, [])
            utils.marcar_restore(False)
            await asyncio.wait_for(tarefa, 10)
        finally:
            utils.marcar_restore(False)
        self.assertEqual(executou, [1])

    def test_diagnostics_persiste_pendentes_e_contadores(self):
        with tempfile.TemporaryDirectory() as td:
            service = diag.Diagnostics(Path(td), owner=1, alerts=True)
            service.record_error("erro antes do restart")
            service.flush_estado()
            outro = diag.Diagnostics(Path(td), owner=1, alerts=True)
            self.assertEqual(outro.pending_count, 1)
            self.assertIn("erro antes do restart", outro.pending[0])
            self.assertEqual(sum(outro.daily_counts.values()), 1)
            outro.reset_daily_counts()
            terceiro = diag.Diagnostics(Path(td), owner=1, alerts=True)
            self.assertEqual(terceiro.daily_counts, {})

    async def test_atualizar_pip_falhando_reverte(self):
        status = NS(edit_text=AsyncMock(), chat_id=1, message_id=2)
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)),
                    effective_user=NS(id=1), effective_message=NS())
        comandos = []

        async def run(args, timeout, env_extra=None):
            comandos.append(args)
            if args[:2] == ["git", "pull"]:
                return 0, "Updating abc1234..def5678\n 1 file changed"
            if args[:2] == ["git", "log"]:
                return 0, "titulo\x00- item\x1e"
            if "pip" in args:
                return 1, "erro de rede"
            return 0, ""

        with patch.object(rotina, "_maintenance_busy", False), \
                patch.object(rotina, "owner_id", return_value=1), \
                patch.object(rotina, "_run_command", side_effect=run), \
                patch.object(rotina, "versao_bot", return_value="1.0.0"):
            await rotina.cmd_atualizar(update, NS())
        self.assertIn(["git", "reset", "--hard", "abc1234"], comandos)
        self.assertIn("revertido", status.edit_text.call_args_list[-1].args[0])


if __name__ == "__main__":
    unittest.main()
