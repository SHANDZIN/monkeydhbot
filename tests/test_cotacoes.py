"""Datas, fontes e cache das cotações, sem chamadas de rede ou Telegram."""
import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import httpx
from misc import cotacoes as cot
import rotina


def horario(day=28, hour=8, minute=0):
    return datetime(2026, 9, day, hour, minute, tzinfo=cot.BRASILIA)


def quote(day=28, hour=8, price=5.2, source="AwesomeAPI"):
    return cot.Cotacao(price, 0.5, horario(day, hour), source)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_fiat_uses_actual_usd_and_exchange_timestamp(self):
        timestamp = int(horario(28, 3).timestamp())
        payload = {
            "USDBRL": {"code": "USD", "codein": "BRL", "ask": "5.2000", "bid": "5.1900",
                       "pctChange": "1.2", "timestamp": str(timestamp),
                       "create_date": "1999-01-01 00:00:00"},
            "EURBRL": {"code": "EUR", "codein": "BRL", "ask": "6.1000",
                       "pctChange": "-0.2", "timestamp": str(timestamp - 600)},
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=payload))) as client:
            values = await cot._cambio(client)
        self.assertEqual(values["USD"].valor, 5.2)
        self.assertEqual(values["USD"].horario, horario(28, 3))
        self.assertEqual(values["EUR"].horario, horario(28, 2, 50))
        self.assertEqual(values["USD"].fonte, "AwesomeAPI")

    async def test_invalid_fiat_data_does_not_gain_current_timestamp(self):
        payload = {
            "USDBRL": {"code": "USD", "codein": "BRL", "ask": "5.2", "timestamp": "invalid"},
            "EURBRL": {"code": "EUR", "codein": "BRL", "ask": "NaN",
                       "timestamp": str(horario().timestamp())},
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=payload))) as client:
            self.assertEqual(await cot._cambio(client), {})

    async def test_binance_never_labels_usdt_as_usd(self):
        def respond(request):
            self.assertNotIn("USDTBRL", request.url.params["symbols"])
            return httpx.Response(200, json=[
                {"symbol": "USDTBRL", "lastPrice": "5.4", "priceChangePercent": "0.3",
                 "closeTime": int(horario().timestamp() * 1000)},
                {"symbol": "BTCBRL", "lastPrice": "400000", "priceChangePercent": "-1",
                 "closeTime": int(horario().timestamp() * 1000)},
            ])
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            values = await cot._cripto(client)
        self.assertEqual(set(values), {"BTC"})
        self.assertEqual(values["BTC"].horario, horario())

    async def test_ptax_selects_latest_day_and_previous_closing_without_order_dependency(self):
        data = [
            {"cotacaoVenda": 5.0, "tipoBoletim": "Fechamento", "dataHoraCotacao": "2026-09-25 13:05:00"},
            {"cotacaoVenda": 5.3, "tipoBoletim": "Intermediário", "dataHoraCotacao": "2026-09-28 13:04:00"},
            {"cotacaoVenda": 4.9, "tipoBoletim": "Intermediário", "dataHoraCotacao": "2026-09-25 12:00:00"},
            {"cotacaoVenda": 5.2, "tipoBoletim": "Fechamento", "dataHoraCotacao": "2026-09-28 13:05:00"},
        ]
        def respond(request):
            self.assertIn("CotacaoMoedaPeriodo", request.url.path)
            self.assertEqual(request.url.params["@moeda"], "'USD'")
            return httpx.Response(200, json={"value": data})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            current = (await cot._ptax(client, "USD", horario(28, 14)))["USD"]
        self.assertEqual(current.valor, 5.2)
        self.assertAlmostEqual(current.variacao, 4.0)
        self.assertIn("fechamento", current.fonte)
        self.assertEqual(current.horario, horario(28, 13, 5))

    async def test_monday_before_first_bulletin_keeps_friday_date(self):
        payload = {"value": [
            {"cotacaoVenda": 5.1, "tipoBoletim": "Fechamento", "dataHoraCotacao": "2026-09-25 13:05:00"},
            {"cotacaoVenda": 5.0, "tipoBoletim": "Fechamento", "dataHoraCotacao": "2026-09-24 13:05:00"},
        ]}
        for hour in (3, 8):
            with self.subTest(hour=hour):
                async with httpx.AsyncClient(transport=httpx.MockTransport(
                        lambda request: httpx.Response(200, json=payload))) as client:
                    current = (await cot._ptax(client, "EUR", horario(28, hour)))["EUR"]
                text = cot._texto({"EUR": current}, horario(28, hour), horario(28, hour), set())
                self.assertEqual(current.horario.date(), horario(25).date())
                self.assertIn("25/09/2026 13:05 · sem atualização de hoje", text)
                self.assertIn(f"Consulta: 28/09/2026 {hour:02}:00", text)


class FormattingTests(unittest.TestCase):
    def test_previous_day_euro_does_not_date_whole_report(self):
        values = {"USD": quote(), "EUR": quote(27, 18), "BTC": quote(price=400000, source="Binance")}
        text = cot._texto(values, horario(), horario(), set())
        self.assertEqual(text.splitlines()[0], "💵 *Cotações*")
        self.assertIn("Consulta: 28/09/2026 08:00", text)
        self.assertEqual(text.count("sem atualização de hoje"), 1)
        self.assertIn("27/09/2026 18:00", text)
        self.assertIn("R$ 400.000,00", text)

    def test_saved_ptax_keeps_source_spelling_and_full_date(self):
        text = cot._texto({"USD": quote(25, 13, source="BCB/PTAX · fechamento")},
                         horario(), horario(), {"USD"})
        self.assertIn("BCB/PTAX", text)
        self.assertIn("25/09/2026 13:00", text)
        self.assertIn("valor salvo", text)
        self.assertIn("Euro: indisponível", text)

    def test_missing_variation_is_not_invented_as_zero(self):
        data = cot.Cotacao(5.2, None, horario(), "AwesomeAPI")
        self.assertNotIn("0,00%", cot._texto({"USD": data}, horario(), horario(), set()))


class CacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patches = (
            patch.object(cot, "_CACHE", {"ts": 0, "consulta": None, "valores": {}, "salvos": set()}),
            patch.object(cot, "_LOCK", asyncio.Lock()),
            patch.object(cot, "_agora", return_value=horario()),
            patch.object(cot.time, "monotonic", return_value=100),
            patch.object(cot, "_cambio", AsyncMock(return_value={"USD": quote(), "EUR": quote()})),
            patch.object(cot, "_cripto", AsyncMock(return_value={})),
            patch.object(cot, "_ptax", AsyncMock(return_value={})),
        )
        for setting in patches:
            setting.start()
            self.addCleanup(setting.stop)

    async def test_manual_call_reuses_recent_cache_but_schedule_forces_query(self):
        await cot.moedas_texto()
        await cot.moedas_texto()
        self.assertEqual(cot._cambio.await_count, 1)
        await cot.moedas_texto(force=True)
        self.assertEqual(cot._cambio.await_count, 2)

    async def test_midnight_invalidates_even_recent_cache(self):
        with patch.object(cot, "_agora", return_value=horario(27, 23, 59)):
            await cot.moedas_texto()
        with patch.object(cot, "_agora", return_value=horario(28, 0)):
            await cot.moedas_texto()
        self.assertEqual(cot._cambio.await_count, 2)

    async def test_partial_failure_fetches_only_missing_fiat_from_bcb(self):
        cot._cambio.return_value = {"USD": quote()}
        cot._ptax.return_value = {"EUR": quote(25, 13, source="BCB/PTAX")}
        text = await cot.moedas_texto()
        cot._ptax.assert_awaited_once()
        self.assertEqual(cot._ptax.call_args.args[1], "EUR")
        self.assertIn("BCB/PTAX", text)
        self.assertIn("sem atualização de hoje", text)

    async def test_api_outage_explicitly_marks_saved_values(self):
        await cot.moedas_texto()
        cot._cambio.side_effect = httpx.ReadTimeout("offline")
        with self.assertLogs(cot.logger, level="WARNING"):
            text = await cot.moedas_texto(force=True)
        self.assertIn("valor salvo", text)
        self.assertIn("data original", text)
        self.assertEqual(cot._CACHE["salvos"], {"USD", "EUR"})

    async def test_provider_does_not_replace_cached_newer_quote_with_older_one(self):
        await cot.moedas_texto()
        cot._cambio.return_value = {"USD": quote(25, 13, price=4.9), "EUR": quote(25, 13, price=4.9)}
        text = await cot.moedas_texto(force=True)
        self.assertIn("Dólar (USD): R$ 5,20", text)
        self.assertNotIn("R$ 4,90", text)
        self.assertIn("valor salvo", text)

    async def test_no_sources_and_no_cache_returns_unavailable(self):
        cot._cambio.return_value = {}
        self.assertIsNone(await cot.moedas_texto())


class ScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def test_03_and_08_brasilia_each_request_new_quotes(self):
        for hour in (3, 8):
            with self.subTest(hour=hour):
                bot = NS(send_message=AsyncMock())
                with patch.object(rotina.time, "time", return_value=horario(28, hour).timestamp()), \
                        patch.object(rotina, "moedas_texto", AsyncMock(return_value="Cotações")) as fetch, \
                        patch.object(rotina, "_chats_grupo", return_value=[123]), \
                        patch.object(rotina.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)):
                    with self.assertRaises(asyncio.CancelledError):
                        await rotina.rotina_loop(NS(bot=bot))
                fetch.assert_awaited_once_with(force=True)
                bot.send_message.assert_awaited_once_with(chat_id=123, text="Cotações", parse_mode="Markdown")
