"""Pesquisa e provedores simulados, sem chaves ou chamadas externas."""
import asyncio
import json
import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import httpx
from bs4 import BeautifulSoup
from misc import ask

Client = httpx.AsyncClient


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_ddg_snippets_and_redirects(self):
        markup = """<div class="result"><a class="result__a"
        href="/l/?uddg=https%3A%2F%2Fexample.com%2Fa%253Fb">Fonte</a>
        <a class="result__snippet">Trecho <b>da pesquisa</b>.</a></div>"""
        async with Client(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, text=markup))) as client:
            results = await ask._ddg_links("pergunta", client)
        self.assertEqual(results, [{"titulo": "Fonte", "url": "https://example.com/a%3Fb",
                                    "resumo": "Trecho da pesquisa ."}])

    async def test_wikipedia_natural_question_and_escaped_title(self):
        def respond(request):
            if request.url.path == "/w/api.php":
                self.assertEqual(request.url.params["srsearch"], "cromossomos")
                return httpx.Response(200, json={"query": {"search": [{"title": "Cromossomo"}]}})
            return httpx.Response(200, json={
                "title": "Cromossomo", "extract": "Estrutura celular que contém o material genético de um organismo.",
                "content_urls": {"desktop": {"page": "https://pt.wikipedia.org/wiki/Cromossomo"}}})
        async with Client(transport=httpx.MockTransport(respond)) as client:
            result = await ask._wiki_resumo("o que é cromossomos?", client)
        self.assertIn("material genético", result["resumo"])

    async def test_search_does_not_ask_ai_to_guess_from_link_titles(self):
        with patch.object(ask, "_wiki_resumo", AsyncMock(return_value=None)), \
                patch.object(ask, "_ddg_instant", AsyncMock(return_value=None)), \
                patch.object(ask, "_ddg_links", AsyncMock(return_value=[
                    {"titulo": "Título", "url": "https://example.com"}])), \
                patch.object(ask, "_ia_resumir", AsyncMock()) as ai:
            result = await ask.pesquisar("pergunta")
        ai.assert_not_awaited()
        self.assertIn("https://example.com", result)

    async def test_search_ai_receives_snippets(self):
        with patch.object(ask, "_wiki_resumo", AsyncMock(return_value=None)), \
                patch.object(ask, "_ddg_instant", AsyncMock(return_value=None)), \
                patch.object(ask, "_ddg_links", AsyncMock(return_value=[
                    {"titulo": "Fonte", "url": "https://example.com", "resumo": "Informação publicada"}])), \
                patch.object(ask, "_ia_resumir", AsyncMock(return_value="Síntese")) as ai:
            result = await ask.pesquisar("pergunta")
        self.assertIn("Informação publicada", ai.call_args.args[1])
        self.assertIn("Síntese", result)
        self.assertIn("https://example.com", result)

    async def test_failed_source_does_not_discard_other_sources(self):
        with patch.object(ask, "_wiki_resumo", AsyncMock(side_effect=TimeoutError)), \
                patch.object(ask, "_ddg_instant", AsyncMock(return_value=None)), \
                patch.object(ask, "_ddg_links", AsyncMock(return_value=[
                    {"titulo": "Fonte", "url": "https://example.com", "resumo": "Trecho útil"}])), \
                patch.dict(os.environ, {}, clear=True):
            result = await ask.pesquisar("pergunta")
        self.assertIn("Trecho útil", result)

    async def test_optional_providers_use_expected_request_and_parse_response(self):
        for provider, key in (("groq", "GROQ_API_KEY"), ("openai", "OPENAI_API_KEY"),
                              ("gemini", "GEMINI_API_KEY")):
            with self.subTest(provider=provider):
                def respond(request):
                    body = json.loads(request.content)
                    self.assertNotIn("test-secret", str(request.url))
                    if provider == "gemini":
                        self.assertEqual(request.headers["x-goog-api-key"], "test-secret")
                        self.assertIn("system_instruction", body)
                        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
                            {"text": "interno", "thought": True}, {"text": "Resposta"}]}}]})
                    self.assertEqual(request.headers["Authorization"], "Bearer test-secret")
                    self.assertIn("max_completion_tokens", body)
                    if provider == "groq":
                        self.assertEqual(body["model"], "openai/gpt-oss-20b")
                        self.assertEqual(body["reasoning_effort"], "low")
                    return httpx.Response(200, json={"choices": [{"message": {"content": "Resposta"}}]})
                with patch.dict(os.environ, {key: "test-secret"}, clear=True):
                    async with Client(transport=httpx.MockTransport(respond)) as client:
                        result = await ask._ia_resumir("Pergunta", "Contexto", client)
                self.assertEqual(result, "Resposta")

    async def test_provider_failure_falls_back_without_exposing_credentials(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-secret"}, clear=True):
            async with Client(transport=httpx.MockTransport(lambda r: httpx.Response(429))) as client:
                with self.assertLogs(ask.logger, level="WARNING") as logs:
                    self.assertIsNone(await ask._ia_resumir("Pergunta", "Contexto", client))
        self.assertNotIn("test-secret", " ".join(logs.output))

    def test_html_limits_and_unsafe_links(self):
        result = ask.montar_resposta("<&" * 400, None, None, [
            {"titulo": "<&" * 100, "url": "https://example.com/" + "a" * 1100},
            {"titulo": "unsafe", "url": "javascript:alert(1)"}], "<&" * 1500)
        self.assertLessEqual(len(result), 3900)
        self.assertNotIn("javascript:", result)
        self.assertEqual(result.count("<a "), result.count("</a>"))
        self.assertNotIn("<&", result)
        self.assertTrue(BeautifulSoup(result, "html.parser").get_text())

    def test_no_results_does_not_claim_sources_exist(self):
        result = ask.montar_resposta("pergunta", None, None, [])
        self.assertIn("Não encontrei fontes", result)
        self.assertNotIn("Fontes:", result)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ask._inflight.clear()
        ask._last_by_user.clear()

    async def test_duplicate_question_waits_for_pending_search(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def search(question):
            entered.set()
            await release.wait()
            return "Resposta"
        status = NS(edit_text=AsyncMock())
        msg = NS(reply_text=AsyncMock(return_value=status))
        update = NS(message=msg, effective_user=NS(id=1))
        context = NS(args=["pergunta"])
        with patch.object(ask, "pesquisar", side_effect=search) as search_mock:
            job = asyncio.create_task(ask.cmd_pergunta(update, context))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                await ask.cmd_pergunta(update, context)
                self.assertIn("anterior", msg.reply_text.call_args.args[0])
            finally:
                release.set()
                await job
        search_mock.assert_awaited_once()
        self.assertFalse(ask._inflight)

    async def test_failed_status_releases_inflight_slot(self):
        update = NS(message=NS(reply_text=AsyncMock(side_effect=RuntimeError("secret"))),
                    effective_user=NS(id=1))
        with self.assertLogs(ask.logger, level="ERROR"):
            await ask.cmd_pergunta(update, NS(args=["pergunta"]))
        self.assertFalse(ask._inflight)

    async def test_failed_search_does_not_echo_exception(self):
        status = NS(edit_text=AsyncMock())
        update = NS(message=NS(reply_text=AsyncMock(return_value=status)), effective_user=NS(id=1))
        with patch.object(ask, "pesquisar", AsyncMock(side_effect=RuntimeError("test-secret"))), \
                self.assertLogs(ask.logger, level="ERROR"):
            await ask.cmd_pergunta(update, NS(args=["pergunta"]))
        self.assertNotIn("test-secret", status.edit_text.call_args.args[0])
        self.assertFalse(ask._inflight)
