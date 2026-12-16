import asyncio
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

with patch("dotenv.load_dotenv", return_value=False):
    import main

import games.scores as scores
import games.velha as velha


async def _espera(*args, **kwargs):
    await asyncio.Event().wait()


class FakeApp:
    def __init__(self):
        self.bot_data = {}
        self.bot = NS(edit_message_text=AsyncMock())

    def create_task(self, coro):
        return asyncio.create_task(coro)


class TokenAusenteTests(unittest.TestCase):
    def test_sem_bot_token_loga_erro_claro_e_nao_constroi_aplicacao(self):
        with patch.object(main, "BOT_TOKEN", ""), \
                patch.object(main, "ApplicationBuilder") as builder, \
                self.assertLogs(level="ERROR") as logs:
            self.assertIsNone(main.main())
        builder.assert_not_called()
        self.assertTrue(any("BOT_TOKEN não encontrado" in linha
                            for linha in logs.output))


class ConstrucaoAplicacaoTests(unittest.TestCase):
    def test_handlers_grupos_e_hooks_registrados_sem_rede(self):
        from telegram.ext import Application
        captured = []
        with patch.object(main, "BOT_TOKEN", "123:test"), \
                patch.object(main, "cookies_status", return_value="test"), \
                patch.object(main, "find_cookies", return_value="test"), \
                patch.object(main, "_has_impersonate", return_value=False), \
                patch.object(Application, "run_polling",
                             lambda app, **kw: captured.append((app, kw))):
            main.main()
        app, kwargs = captured[0]
        self.assertEqual(kwargs, {"drop_pending_updates": False})
        self.assertIs(app.post_init, main.on_startup)
        self.assertIs(app.post_shutdown, main.on_shutdown)
        self.assertIn(main.on_error, app.error_handlers)
        self.assertEqual({grupo: len(handlers)
                          for grupo, handlers in app.handlers.items()},
                         {0: 33, 1: 1, 2: 1, 3: 1, 4: 1})
        comandos = {comando for handler in app.handlers[0]
                    for comando in getattr(handler, "commands", ())}
        self.assertEqual(comandos, {
            "afk", "atualizar", "backup", "chatbot", "help", "jogar", "kang",
            "logs", "perf", "reiniciar", "restaurar", "slap", "specs", "speed",
            "start", "yt",
        })


class StartupShutdownTests(unittest.IsolatedAsyncioTestCase):
    def _patches_startup(self, td, restauradores):
        return (
            patch.object(main, "DIAGNOSTICS", None),
            patch.object(main, "BASE_DIR", td),
            patch.object(main, "N_DL_WORKERS", 2),
            patch.object(main, "download_worker", _espera),
            patch.object(main, "system_maintenance", _espera),
            patch.object(main, "rotina_loop", _espera),
            patch.object(main, "catalog_loop", _espera),
            patch.object(main, "YOUTUBE_API_KEY", "chave-teste"),
            patch.object(main, "api_selftest", _espera),
            *(patch.object(main, nome, mock)
              for nome, mock in restauradores.items()),
        )

    async def test_startup_cria_tarefas_restaura_tudo_e_confirma_restart(self):
        restauradores = {
            "restaurar_jogos_forca": Mock(),
            "restaurar_jogos_velha": Mock(side_effect=RuntimeError("banco ruim")),
            "restaurar_jogos_damas": Mock(),
            "restaurar_jogos_minas": Mock(),
            "restaurar_jogos_memoria": Mock(),
        }
        app = FakeApp()
        with tempfile.TemporaryDirectory() as td:
            restart = os.path.join(td, ".restart.json")
            with open(restart, "w", encoding="utf-8") as f:
                json.dump({"text": "voltou", "chat": 1, "msg": 2}, f)
            patches = self._patches_startup(td, restauradores)
            for p in patches:
                p.start()
            try:
                with self.assertLogs(level="WARNING"):
                    await main.on_startup(app)
                tasks = app.bot_data["_background_tasks"]
                self.assertEqual(len(tasks), 7)
                self.assertTrue(all(not task.done() for task in tasks))
                for mock in restauradores.values():
                    mock.assert_called_once_with()
                app.bot.edit_message_text.assert_awaited_once_with(
                    "voltou", chat_id=1, message_id=2, parse_mode="HTML")
                self.assertFalse(os.path.exists(restart))
                with patch.object(main, "shutdown_memoria", AsyncMock()):
                    await main.on_shutdown(app)
                self.assertTrue(all(task.cancelled() for task in tasks))
                self.assertNotIn("_background_tasks", app.bot_data)
            finally:
                for p in reversed(patches):
                    p.stop()
                pendentes = app.bot_data.pop("_background_tasks", [])
                for task in pendentes:
                    task.cancel()
                await asyncio.gather(*pendentes, return_exceptions=True)

    async def test_shutdown_com_excecao_nao_impede_outras_etapas(self):
        app = FakeApp()
        task = asyncio.create_task(_espera())
        service = NS(stop=AsyncMock())
        app.bot_data["_background_tasks"] = [task]
        app.bot_data["_diagnostics"] = service
        with patch.object(main, "shutdown_memoria",
                          AsyncMock(side_effect=RuntimeError("memoria"))), \
                self.assertLogs(level="ERROR"):
            await main.on_shutdown(app)
        self.assertTrue(task.cancelled())
        service.stop.assert_awaited_once_with()
        self.assertNotIn("_background_tasks", app.bot_data)

    async def test_shutdown_diagnosticos_falhando_nao_propaga(self):
        app = FakeApp()
        task = asyncio.create_task(_espera())
        app.bot_data["_background_tasks"] = [task]
        app.bot_data["_diagnostics"] = NS(
            stop=AsyncMock(side_effect=RuntimeError("diag")))
        with patch.object(main, "shutdown_memoria", AsyncMock()) as memoria, \
                self.assertLogs(level="ERROR"):
            await main.on_shutdown(app)
        memoria.assert_awaited_once_with()
        self.assertTrue(task.cancelled())


class RestartPartidaTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_restaura_partida_e_registra_placar_pendente(self):
        app = FakeApp()
        with tempfile.TemporaryDirectory() as td:
            jogos_db = os.path.join(td, "velha_jogos.db")
            placar_db = os.path.join(td, "velha.db")
            agora = time.time()
            base = {"owner_id": 1, "x_id": 1, "x_nome": "Ana", "o_id": 2,
                    "o_nome": "Bia", "resultado": "", "bot": False,
                    "diff": "normal", "criado_em": agora}
            patches = (
                patch.object(velha, "JOGOS_DB", jogos_db),
                patch.object(velha, "DB_VELHA", placar_db),
                patch.object(main, "DIAGNOSTICS", None),
                patch.object(main, "BASE_DIR", td),
                patch.object(main, "N_DL_WORKERS", 0),
                patch.object(main, "system_maintenance", _espera),
                patch.object(main, "rotina_loop", _espera),
                patch.object(main, "catalog_loop", _espera),
                patch.object(main, "YOUTUBE_API_KEY", ""),
                patch.object(main, "restaurar_jogos_forca", Mock()),
                patch.object(main, "restaurar_jogos_damas", Mock()),
                patch.object(main, "restaurar_jogos_minas", Mock()),
                patch.object(main, "restaurar_jogos_memoria", Mock()),
            )
            velha.persistencia._SCHEMA.clear()
            scores._SCORES_SCHEMA_PATHS.discard(placar_db)
            velha.jogos_velha.clear()
            for p in patches:
                p.start()
            try:
                velha._salvar_jogo("jogando", {
                    **base, "board": ["X", " ", "O"] + [" "] * 6,
                    "turn": "X", "status": "playing",
                    "placar_pendente": [], "placar_registrado": False})
                velha._salvar_jogo("encerrada", {
                    **base, "board": ["X", "X", "X", "O", "O"] + [" "] * 4,
                    "turn": "O", "status": "over", "resultado": "fim",
                    "placar_pendente": [[1, "Ana", "v"], [2, "Bia", "d"]],
                    "placar_registrado": False,
                    "placar_chave": "chave-restart"})
                velha.jogos_velha.clear()
                await main.on_startup(app)
                self.assertEqual(velha.jogos_velha["jogando"]["status"],
                                 "playing")
                self.assertEqual(
                    velha.jogos_velha["encerrada"]["placar_pendente"], [])
                self.assertIn(("Ana", 1, 0, 0), scores.leaderboard(placar_db))
                self.assertIn(("Bia", 0, 0, 1), scores.leaderboard(placar_db))
                with patch.object(main, "shutdown_memoria", AsyncMock()):
                    await main.on_shutdown(app)
            finally:
                for task in app.bot_data.pop("_background_tasks", []):
                    task.cancel()
                for p in reversed(patches):
                    p.stop()
                velha.jogos_velha.clear()
                velha.persistencia._SCHEMA.clear()
                scores._SCORES_SCHEMA_PATHS.discard(placar_db)


if __name__ == "__main__":
    unittest.main()
