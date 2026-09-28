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
                        self.assertEqual(body["generationConfig"]["thinkingConfig"],
                                         {"thinkingLevel": "MINIMAL"})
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
            async with Client(transport=httpx.MockTransport(lambda r: httpx.Response(
                    429, json={"error": {"message": "test-secret Pergunta Contexto"}}))) as client:
                with self.assertRaises(ask.IAIndisponivel) as result:
                    await ask._ia_resumir("Pergunta", "Contexto", client)
                with self.assertLogs(ask.logger, level="ERROR") as logs:
                    notice = ask._registrar_falha_ia(result.exception)
        self.assertEqual(result.exception.motivo, "quota")
        self.assertIn("HTTP=429", " ".join(logs.output))
        self.assertNotIn("test-secret", " ".join(logs.output))
        self.assertNotIn("Pergunta Contexto", " ".join(logs.output))
        self.assertIn("cota", notice)

    async def test_gemini_missing_model_reports_404_instead_of_hiding_error(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-secret"}, clear=True):
            async with Client(transport=httpx.MockTransport(lambda r: httpx.Response(
                    404, json={"error": {"status": "NOT_FOUND", "message": "test-secret"}}))) as client:
                with self.assertRaises(ask.IAIndisponivel) as result:
                    await ask._ia_resumir("Pergunta", "Contexto", client)
        self.assertEqual(result.exception.motivo, "model")
        self.assertEqual(result.exception.http_status, 404)
        self.assertNotIn("test-secret", str(result.exception))

    async def test_gemini_read_timeout_has_specific_diagnostic(self):
        def respond(request):
            raise httpx.ReadTimeout("test-secret", request=request)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-secret"}, clear=True):
            async with Client(transport=httpx.MockTransport(respond)) as client:
                with self.assertRaises(ask.IAIndisponivel) as result:
                    await ask._ia_resumir("Pergunta", "Contexto", client)
        self.assertEqual(result.exception.motivo, "timeout")
        self.assertNotIn("test-secret", str(result.exception))

    async def test_gemini_empty_and_truncated_responses_are_diagnosed(self):
        for payload, expected in (
            ({}, "empty"),
            ({"promptFeedback": {"blockReason": "SAFETY"}}, "blocked"),
            ({"candidates": [{"finishReason": "MAX_TOKENS", "content": {
                "parts": [{"text": "Resposta cortada"}]}}]}, "tokens"),
            ({"candidates": [{"finishReason": "STOP", "content": {
                "parts": [{"text": "interno", "thought": True}]}}]}, "empty"),
        ):
            with self.subTest(expected=expected), \
                    patch.dict(os.environ, {"GEMINI_API_KEY": "test-secret"}, clear=True):
                async with Client(transport=httpx.MockTransport(
                        lambda r: httpx.Response(200, json=payload))) as client:
                    with self.assertRaises(ask.IAIndisponivel) as result:
                        await ask._ia_resumir("Pergunta", "Contexto", client)
                self.assertEqual(result.exception.motivo, expected)

    def test_http_error_categories(self):
        for status, payload, expected in (
            (400, {"details": [{"reason": "API_KEY_INVALID"}]}, "authentication"),
            (401, {}, "authentication"),
            (403, {}, "permission"),
            (400, {"status": "FAILED_PRECONDITION", "message": "Enable billing"}, "billing"),
            (400, {"status": "INVALID_ARGUMENT"}, "request"),
            (503, {}, "service"),
            (504, {}, "timeout"),
        ):
            with self.subTest(status=status, expected=expected):
                self.assertEqual(ask._ia_http_error(
                    httpx.Response(status, json={"error": payload})).motivo, expected)

    def test_gemini_config_accepts_model_resource_and_blank_primary_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": " ", "GOOGLE_API_KEY": "test-secret",
                                    "GEMINI_MODEL": " models/gemini-2.5-flash "}, clear=True):
            self.assertEqual(ask._ia_config(), ("gemini", "test-secret", "gemini-2.5-flash"))
        self.assertEqual(ask._gemini_generation_config("gemini-2.5-flash")["thinkingConfig"],
                         {"thinkingBudget": 0})
        self.assertNotIn("thinkingConfig", ask._gemini_generation_config("gemini-custom"))

    def test_startup_configuration_log_never_contains_credentials(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-secret"}, clear=True), \
                self.assertLogs(ask.logger, level="INFO") as logs:
            ask.log_ia_config()
        self.assertIn("provedor=gemini", " ".join(logs.output))
        self.assertNotIn("test-secret", " ".join(logs.output))

    async def test_ai_error_keeps_sources_and_explains_fallback(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-secret"}, clear=True), \
                patch.object(ask, "_wiki_resumo", AsyncMock(return_value={
                    "titulo": "Cromossomo", "url": "https://pt.wikipedia.org/wiki/Cromossomo",
                    "resumo": "Texto pesquisado"})), \
                patch.object(ask, "_ddg_instant", AsyncMock(return_value=None)), \
                patch.object(ask, "_ddg_links", AsyncMock(return_value=[])), \
                patch.object(ask, "_ia_resumir", AsyncMock(
                    side_effect=ask.IAIndisponivel("permission", 403))), \
                self.assertLogs(ask.logger, level="ERROR") as logs:
            result = await ask.pesquisar("pergunta")
        self.assertIn("Texto pesquisado", result)
        self.assertIn("https://pt.wikipedia.org/wiki/Cromossomo", result)
        self.assertIn("Gemini negou acesso", result)
        self.assertIn("HTTP=403", " ".join(logs.output))

    async def test_ai_deadline_cancels_pending_call_and_preserves_search(self):
        cancelled = asyncio.Event()
        async def slow_ai(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        with patch.object(ask, "_AI_TIMEOUT", 0.01), \
                patch.object(ask, "_wiki_resumo", AsyncMock(return_value={
                    "titulo": "Fonte", "url": "https://example.com", "resumo": "Texto pesquisado"})), \
                patch.object(ask, "_ddg_instant", AsyncMock(return_value=None)), \
                patch.object(ask, "_ddg_links", AsyncMock(return_value=[])), \
                patch.object(ask, "_ia_resumir", side_effect=slow_ai), \
                self.assertLogs(ask.logger, level="ERROR"):
            result = await asyncio.wait_for(ask.pesquisar("pergunta"), 1)
        self.assertTrue(cancelled.is_set())
        self.assertIn("Texto pesquisado", result)
        self.assertIn("prazo", result)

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
