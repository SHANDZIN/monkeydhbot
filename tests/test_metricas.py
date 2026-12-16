import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import metricas
from dispatch import MessageUpdateProcessor


class MetricasTests(unittest.TestCase):
    def setUp(self):
        metricas.reset()

    def tearDown(self):
        metricas.reset()

    def test_percentis_por_bucket_e_maximo_real(self):
        for _ in range(90):
            metricas.registrar("download", 0.04)
        for _ in range(9):
            metricas.registrar("download", 0.4)
        metricas.registrar("download", 700.0)
        stats = metricas.percentis("download")
        self.assertEqual(stats["n"], 100)
        self.assertEqual(stats["p50"], 0.05)
        self.assertEqual(stats["p95"], 0.5)
        self.assertEqual(stats["p99"], 0.5)
        self.assertEqual(stats["max"], 700.0)
        self.assertAlmostEqual(stats["media"], 7.072)

    def test_rotulo_invalido_e_valor_invalido_ignorados(self):
        metricas.registrar("https://exemplo.com/x", 1.0)
        metricas.registrar("com espaco", 1.0)
        metricas.registrar("download", -1.0)
        metricas.registrar("download", float("nan"))
        metricas.registrar("download", None)
        self.assertIsNone(metricas.percentis("download"))
        self.assertIn("Sem amostras", metricas.snapshot())

    def test_teto_de_rotulos(self):
        for i in range(metricas.MAX_ROTULOS + 10):
            metricas.registrar(f"rotulo_{i}", 0.1)
        self.assertIsNotNone(metricas.percentis("rotulo_0"))
        self.assertIsNone(
            metricas.percentis(f"rotulo_{metricas.MAX_ROTULOS + 5}"))

    def test_snapshot_secoes_e_reset(self):
        metricas.registrar("loop_atraso", 0.002)
        metricas.registrar("handler_exec:comando:start", 0.03)
        metricas.registrar("fila_espera", 2.0)
        metricas.contar("handler_descartado", 3)
        texto = metricas.snapshot()
        self.assertIn("Event loop:", texto)
        self.assertIn("handler_exec:comando:start n=1", texto)
        self.assertIn("Fila e mídia:", texto)
        self.assertIn("fila_espera n=1", texto)
        self.assertNotIn("upload", texto)
        self.assertIn("handler_descartado=3", texto)
        metricas.reset()
        self.assertIsNone(metricas.percentis("fila_espera"))
        self.assertIn("Sem amostras", metricas.snapshot())


class DispatchMetricasTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        metricas.reset()

    def tearDown(self):
        metricas.reset()

    async def test_registra_espera_e_execucao_por_comando(self):
        processor = MessageUpdateProcessor(32)

        async def trabalho():
            await asyncio.sleep(0.01)

        update = NS(effective_message=NS(chat_id=1, message_id=2,
                                          text="/start@monkeydhyegobot oi"),
                    callback_query=None, inline_query=None)
        await processor.do_process_update(update, trabalho())
        espera = metricas.percentis("handler_espera:comando:start")
        execucao = metricas.percentis("handler_exec:comando:start")
        self.assertEqual(espera["n"], 1)
        self.assertEqual(execucao["n"], 1)
        self.assertGreaterEqual(execucao["max"], 0.01)

    async def test_callback_rotulo_so_prefixo(self):
        processor = MessageUpdateProcessor(32)

        async def trabalho():
            pass

        update = NS(effective_message=NS(chat_id=1, message_id=3, text=None),
                    callback_query=NS(data="vh_123456_789"),
                    inline_query=None)
        await processor.do_process_update(update, trabalho())
        self.assertIsNotNone(metricas.percentis("handler_exec:callback:vh"))
        self.assertNotIn("123456", metricas.snapshot())


class CmdPerfTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        metricas.reset()

    def tearDown(self):
        metricas.reset()

    def _update(self, uid):
        return NS(effective_user=NS(id=uid),
                  effective_message=NS(reply_text=AsyncMock()))

    async def test_negado_para_nao_dono(self):
        update = self._update(2)
        with patch.object(metricas, "owner_id", return_value=1):
            await metricas.cmd_perf(update, NS(args=[]))
        texto = update.effective_message.reply_text.await_args.args[0]
        self.assertIn("Somente o dono", texto)

    async def test_dono_ve_snapshot_e_reset(self):
        metricas.registrar("download", 1.0)
        update = self._update(1)
        with patch.object(metricas, "owner_id", return_value=1):
            await metricas.cmd_perf(update, NS(args=[]))
            texto = update.effective_message.reply_text.await_args.args[0]
            self.assertIn("download n=1", texto)
            await metricas.cmd_perf(update, NS(args=["reset"]))
        self.assertIsNone(metricas.percentis("download"))
