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
            results = await ask._ddg_links("pesquisa", client)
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

    def test_search_relevance_handles_accents_plurals_and_repeated_words(self):
        question = "o que é linha de fase e linha de tensão?"
        self.assertEqual(ask._search_terms(question), ["linha", "fase", "tensao"])
        self.assertEqual(ask._search_relevance(
            question, "Linha 4-Amarela do Metrô de São Paulo"), 0)
        self.assertGreater(ask._search_relevance(
            question, "Tensões de linha e de fase em circuitos elétricos"), 0)
        self.assertGreater(ask._search_relevance("o que são cromossomos?", "Cromossomo"), 0)

    async def test_wikipedia_skips_metro_and_keeps_complementary_electrical_sources(self):
        fetched = []
        def respond(request):
            if request.url.path == "/w/api.php":
                self.assertEqual(request.url.params["srlimit"], "10")
                return httpx.Response(200, json={"query": {"search": [
                    {"title": "Linha 4 do Metropolitano de São Paulo",
                     "snippet": "Linha 4-Amarela do Metrô de São Paulo."},
                    {"title": "Linha de Sintra",
                     "snippet": "Nos anos 90 iniciou-se outra fase de modernização da linha, "
                                "com a instalação de novos equipamentos."},
                    {"title": "Sistema trifásico",
                     "snippet": "Tensão de fase e tensão de linha na ligação delta."},
                    {"title": "Partida estrela-triângulo",
                     "snippet": "Tensão de fase e de linha na ligação estrela."},
                ]}})
            fetched.append(request.url.path)
            return httpx.Response(200, json={
                "extract": "Os sistemas elétricos podem utilizar diferentes ligações para alimentar as cargas."})
        async with Client(transport=httpx.MockTransport(respond)) as client:
            result = await ask._wiki_resumo("o que é linha de fase e linha de tensão?", client)
        self.assertEqual(result["titulo"], "Sistema trifásico")
        self.assertEqual(result["relacionadas"][0]["titulo"], "Partida estrela-triângulo")
        self.assertIn("Tensão de fase", result["resumo"])
        self.assertEqual(len(fetched), 2)
        self.assertFalse(any("Metropolitano" in path for path in fetched))
        self.assertFalse(any("Sintra" in path for path in fetched))

    def test_railway_modernization_is_not_an_electrical_definition(self):
        query = "o que é linha de fase e linha de tensão?"
        self.assertEqual(ask._search_relevance(query,
            "Linha de Sintra. Nos anos 90 iniciou-se outra fase de modernização da linha, "
            "com a instalação de novos equipamentos."), 0)
        # Nem mesmo as três palavras bastam se aparecem soltas, com outros sentidos.
        self.assertEqual(ask._search_relevance(query,
            "Linha de Sintra. A primeira fase da modernização terminou. "
            "A tensão nominal foi alterada."), 0)
        # A mesma página continua válida para uma pergunta sobre a ferrovia.
        self.assertGreater(ask._search_relevance("o que é a linha de Sintra?",
            "A Linha de Sintra é uma ligação ferroviária entre Lisboa e Sintra."), 0)
        self.assertGreater(ask._search_relevance(query,
            "Em delta, a tensão de fase é igual à tensão de linha."), 0)

    async def test_all_search_sources_reject_sintra_for_electrical_question(self):
        question = "o que é linha de fase e linha de tensão?"
        title = "Linha de Sintra"
        text = ("A Linha de Sintra é uma ligação ferroviária. "
                "Nos anos 90 iniciou-se outra fase de modernização da linha.")
        async def run(instant=False):
            def respond(request):
                if instant:
                    return httpx.Response(200, json={
                        "Heading": title, "AbstractText": text,
                        "AbstractURL": "https://pt.wikipedia.org/wiki/Linha_de_Sintra"})
                return httpx.Response(200, text=f'<div class="result">'
                    f'<a class="result__a" href="https://pt.wikipedia.org/wiki/Linha_de_Sintra">'
                    f'{title}</a><span class="result__snippet">{text}</span></div>')
            async with Client(transport=httpx.MockTransport(respond)) as client:
                return await (ask._ddg_instant(question, client) if instant
                              else ask._ddg_links(question, client))
        self.assertEqual(await run(), [])
        self.assertIsNone(await run(instant=True))

    async def test_wikipedia_retries_with_keywords_when_first_results_are_unrelated(self):
        searches = []
        def respond(request):
            if request.url.path == "/w/api.php":
                searches.append(request.url.params["srsearch"])
                hit = {"title": "Linha 4", "snippet": "Metrô de São Paulo"}
                if len(searches) == 2:
                    hit = {"title": "Sistema trifásico", "snippet": "Tensão de fase e de linha."}
                return httpx.Response(200, json={"query": {"search": [hit]}})
            return httpx.Response(200, json={
                "extract": "Tensão de fase e tensão de linha são grandezas usadas nos sistemas trifásicos."})
        async with Client(transport=httpx.MockTransport(respond)) as client:
            result = await ask._wiki_resumo("o que é linha de fase e linha de tensão?", client)
        self.assertEqual(searches, ["linha de fase e linha de tensão", "linha fase tensao"])
        self.assertEqual(result["titulo"], "Sistema trifásico")

    async def test_unrelated_wikipedia_results_do_not_reach_ai_or_sources(self):
        requests = []
        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={"query": {"search": [{
                "title": "Linha 4 do Metropolitano de São Paulo", "snippet": "Linha do metrô."}]}})
        with patch.object(ask.httpx, "AsyncClient", side_effect=lambda **kwargs:
                          Client(transport=httpx.MockTransport(respond), **kwargs)), \
                patch.object(ask, "_ddg_instant", AsyncMock(return_value=None)), \
                patch.object(ask, "_ddg_links", AsyncMock(return_value=[])), \
                patch.object(ask, "_ia_resumir", AsyncMock()) as ai:
            result = await ask.pesquisar("o que é linha de fase e linha de tensão?")
        ai.assert_not_awaited()
        self.assertEqual(len(requests), 2)
        self.assertIn("Não encontrei fontes", result)
        self.assertNotIn("Metropolitano", result)

    async def test_ddg_discards_unrelated_results_and_detects_challenge(self):
        markup = """<div class="result"><a class="result__a" href="https://example.com/metro">
        Linha 4 do metrô</a><span class="result__snippet">Linha do metrô de São Paulo.</span></div>
        <div class="result"><a class="result__a" href="https://example.com/eletrica">
        Tensão de fase e de linha</a><span class="result__snippet">Explicação de circuitos.</span></div>"""
        async with Client(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, text=markup))) as client:
            result = await ask._ddg_links("linha de fase e linha de tensão", client)
        self.assertEqual([item["url"] for item in result], ["https://example.com/eletrica"])
        async with Client(transport=httpx.MockTransport(
                lambda r: httpx.Response(202, text=markup))) as client:
            with self.assertLogs(ask.logger, level="WARNING"):
                result = await ask._ddg_links("linha de fase e linha de tensão", client)
        self.assertEqual(result, [])

    async def test_ddg_instant_discards_unrelated_abstract(self):
        async with Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={
                "Heading": "Linha 4", "AbstractText":
                "Linha 4-Amarela do Metrô de São Paulo liga as estações Luz e Vila Sônia."}))) as client:
            self.assertIsNone(await ask._ddg_instant("linha de fase e linha de tensão", client))

    async def test_complementary_wikipedia_articles_reach_ai_and_source_links(self):
        with patch.object(ask, "_wiki_resumo", AsyncMock(return_value={
                "titulo": "Sistema trifásico", "url": "https://example.com/trifasico",
                "resumo": "Trecho sobre tensão", "relacionadas": [{
                    "titulo": "Ligação estrela", "url": "https://example.com/estrela",
                    "resumo": "Trecho complementar sobre fases"}]})), \
                patch.object(ask, "_ddg_instant", AsyncMock(return_value=None)), \
                patch.object(ask, "_ddg_links", AsyncMock(return_value=[])), \
                patch.object(ask, "_ia_resumir", AsyncMock(return_value="Resposta")) as ai:
            result = await ask.pesquisar("tensão de fase e de linha")
        self.assertIn("Trecho complementar", ai.call_args.args[1])
        self.assertIn("https://example.com/estrela", result)
        self.assertIn("https://example.com/trifasico", result)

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
                            {"text": "interno", "thought": True}, {"text": "Resposta\n\nSegundo parágrafo"}]}}]})
                    self.assertEqual(request.headers["Authorization"], "Bearer test-secret")
                    self.assertIn("max_completion_tokens", body)
                    if provider == "groq":
                        self.assertEqual(body["model"], "openai/gpt-oss-20b")
                        self.assertEqual(body["reasoning_effort"], "low")
                    return httpx.Response(200, json={"choices": [{
                        "message": {"content": "Resposta\n\nSegundo parágrafo"}}]})
                with patch.dict(os.environ, {key: "test-secret"}, clear=True):
                    async with Client(transport=httpx.MockTransport(respond)) as client:
                        result = await ask._ia_resumir("Pergunta", "Contexto", client)
                self.assertEqual(result, "Resposta\n\nSegundo parágrafo")

    def test_opencode_priority_default_model_and_blank_key(self):
        env = {"OPENCODE_API_KEY": " test-secret ", "OPENAI_API_KEY": "other-secret",
               "GROQ_API_KEY": "groq-secret", "AI_MODEL": "old-model"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(ask._ia_config(),
                             ("opencode", "test-secret", "muse-spark-1.3-contributor-free"))
            with patch.dict(os.environ, {"OPENCODE_MODEL": " muse-spark-1.3 "}):
                self.assertEqual(ask._ia_config()[2], "muse-spark-1.3")
            with self.assertLogs(ask.logger, level="INFO") as logs:
                ask.log_ia_config()
            self.assertIn("provedor=opencode", " ".join(logs.output))
            self.assertNotIn("test-secret", " ".join(logs.output))
            with patch.dict(os.environ, {"OPENCODE_API_KEY": " "}):
                self.assertEqual(ask._ia_config()[0], "groq")

    async def test_opencode_uses_responses_api_and_only_returns_assistant_text(self):
        def respond(request):
            self.assertEqual(str(request.url), "https://opencode.ai/zen/v1/responses")
            self.assertEqual(request.headers["Authorization"], "Bearer test-secret")
            body = json.loads(request.content)
            self.assertEqual(body["model"], "muse-spark-1.3-contributor-free")
            self.assertIn("Pergunta", body["input"])
            self.assertIn("Contexto", body["input"])
            self.assertIn("português", body["instructions"])
            self.assertEqual(body["max_output_tokens"], 2048)
            self.assertEqual(body["reasoning"], {"effort": "minimal"})
            self.assertFalse(body["stream"])
            self.assertFalse(body["store"])
            return httpx.Response(200, json={"status": "completed", "output": [
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "interno"}]},
                {"type": "message", "role": "user", "content": [
                    {"type": "output_text", "text": "entrada"}]},
                {"type": "message", "role": "assistant", "status": "completed", "content": [
                    {"type": "output_text", "text": "Resposta\n\nTexto"},
                    {"type": "output_text", "text": "pesquisada"}]},
            ]})
        with patch.dict(os.environ, {"OPENCODE_API_KEY": "test-secret"}, clear=True):
            async with Client(transport=httpx.MockTransport(respond)) as client:
                result = await ask._ia_resumir("Pergunta", "Contexto", client)
        self.assertEqual(result, "Resposta\n\nTexto pesquisada")

    async def test_opencode_rejects_empty_incomplete_refused_and_invalid_responses(self):
        cases = (
            ({"status": "completed", "output": []}, "empty"),
            ({"status": "completed", "output": [{"type": "reasoning"}]}, "empty"),
            ({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
             "tokens"),
            ({"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
             "blocked"),
            ({"status": "failed", "error": {"message": "test-secret"}}, "response"),
            ({"status": "in_progress"}, "response"),
            ([], "response"),
            ({"status": "completed", "output": [{"type": "message", "role": "assistant",
                "content": [{"type": "refusal", "refusal": "test-secret"}]}]}, "blocked"),
        )
        for payload, expected in cases:
            with self.subTest(payload=payload), \
                    patch.dict(os.environ, {"OPENCODE_API_KEY": "test-secret"}, clear=True):
                async with Client(transport=httpx.MockTransport(
                        lambda r: httpx.Response(200, json=payload))) as client:
                    with self.assertRaises(ask.IAIndisponivel) as result:
                        await ask._ia_resumir("Pergunta", "Contexto", client)
                self.assertEqual(result.exception.motivo, expected)
                self.assertNotIn("test-secret", str(result.exception))

    async def test_opencode_http_failures_preserve_search_without_switching_provider(self):
        for status, expected in ((401, "authentication"), (402, "billing"),
                                 (429, "quota"), (503, "service")):
            requests = []
            def respond(request):
                requests.append(request)
                return httpx.Response(status, json={"error": {"message": "test-secret"}})
            with self.subTest(status=status), \
                    patch.dict(os.environ, {"OPENCODE_API_KEY": "test-secret",
                                            "OPENAI_API_KEY": "other-secret"}, clear=True), \
                    patch.object(ask.httpx, "AsyncClient", side_effect=lambda **kwargs:
                                 Client(transport=httpx.MockTransport(respond), **kwargs)), \
                    patch.object(ask, "_wiki_resumo", AsyncMock(return_value={
                        "titulo": "Fonte", "url": "https://example.com",
                        "resumo": "Texto pesquisado"})), \
                    patch.object(ask, "_ddg_instant", AsyncMock(return_value=None)), \
                    patch.object(ask, "_ddg_links", AsyncMock(return_value=[])), \
                    self.assertLogs(ask.logger, level="ERROR") as logs:
                result = await ask.pesquisar("Pergunta")
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0].url.host, "opencode.ai")
            self.assertIn("Texto pesquisado", result)
            self.assertIn("https://example.com", result)
            self.assertIn("OpenCode", result)
            self.assertIn(f"motivo={expected}", " ".join(logs.output))
            self.assertNotIn("test-secret", " ".join(logs.output) + result)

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

    async def test_openai_429_distinguishes_account_limits_and_temporary_rate_limits(self):
        cases = (
            ("credit_balance_exhausted", "insufficient_quota", "credits", "adicione saldo"),
            ("project_spend_limit_exceeded", "insufficient_quota", "project_limit", "projeto"),
            ("organization_spend_limit_exceeded", "insufficient_quota", "organization_limit", "gastos"),
            ("organization_usage_limit_exceeded", "insufficient_quota", "usage_limit", "cota de uso"),
            ("insufficient_quota", "insufficient_quota", "api_quota", "créditos e limites"),
            ("rate_limit_exceeded", "requests", "rate_limit", "aguarde"),
            ("slow_down", "rate_limit_error", "rate_limit", "aguarde"),
            (None, "insufficient_quota", "api_quota", "créditos e limites"),
            (None, "rate_limit_error", "rate_limit", "aguarde"),
        )
        for code, error_type, reason, expected_notice in cases:
            with self.subTest(code=code, error_type=error_type), \
                    patch.dict(os.environ, {"OPENAI_API_KEY": "test-secret"}, clear=True):
                async with Client(transport=httpx.MockTransport(lambda r: httpx.Response(
                        429, json={"error": {"code": code, "type": error_type,
                                             "message": "test-secret Pergunta Contexto"}}))) as client:
                    with self.assertRaises(ask.IAIndisponivel) as result:
                        await ask._ia_resumir("Pergunta", "Contexto", client)
                error = result.exception
                self.assertEqual(error.motivo, reason)
                self.assertEqual(error.http_status, 429)
                with self.assertLogs(ask.logger, level="ERROR") as logs:
                    notice = ask._registrar_falha_ia(error)
                self.assertIn(expected_notice, notice)
                self.assertIn(f"codigo={code or error_type}", " ".join(logs.output))
                self.assertNotIn("test-secret", " ".join(logs.output))
                self.assertNotIn("Pergunta Contexto", " ".join(logs.output))
                self.assertLessEqual(len(notice), 250)

    def test_unknown_or_malformed_error_metadata_is_not_logged(self):
        for payload in (
            {"code": "test-secret", "type": "Pergunta Contexto"},
            {"code": ["test-secret"], "type": {"secret": "test-secret"}},
            {"code": None, "type": None},
            ["test-secret"],
        ):
            with self.subTest(payload=payload):
                error = ask._ia_http_error(httpx.Response(429, json={"error": payload}))
                self.assertEqual(error.motivo, "quota")
                self.assertIsNone(error.api_code)
                with self.assertLogs(ask.logger, level="ERROR") as logs:
                    ask._registrar_falha_ia(error)
                self.assertNotIn("test-secret", " ".join(logs.output))
                self.assertNotIn("Pergunta Contexto", " ".join(logs.output))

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

    def test_ai_response_keeps_paragraphs_and_formats_bold_list_items(self):
        answer = ("Introdução.\n\n- **Primeiro termo**: primeira explicação.\n"
                  "- **Segundo termo**: segunda explicação.\n\nConclusão.")
        result = ask.montar_resposta("Pergunta?", None, None, [], answer)
        self.assertIn("Introdução.\n\n• <b>Primeiro termo</b>: primeira explicação.\n"
                      "• <b>Segundo termo</b>: segunda explicação.\n\nConclusão.", result)
        self.assertNotIn("**", result)
        # Também cobre o formato compacto mostrado na captura do usuário.
        compact = ask._formatar_ia(
            "Introdução. - **Primeiro termo**: explicação. - **Segundo termo**: explicação.")
        self.assertIn("Introdução.\n\n• <b>Primeiro termo</b>", compact)
        self.assertIn("explicação.\n\n• <b>Segundo termo</b>", compact)

    def test_ai_formatting_escapes_html_and_keeps_tags_balanced_when_truncated(self):
        answer = '**<script>alert("x")</script> & exemplo**\n\n' + "**" + "<&" * 1500 + "**"
        result = ask.montar_resposta("Pergunta?", None, None, [], answer)
        self.assertIn("&lt;script&gt;", result)
        self.assertNotIn("<script>", result)
        self.assertNotIn("**", result)
        self.assertEqual(result.count("<b>"), result.count("</b>"))
        self.assertLessEqual(len(result), 3900)
        parsed = BeautifulSoup(result, "html.parser")
        self.assertTrue(all(tag.name in ("b", "i") for tag in parsed.find_all()))
        self.assertIn('<script>alert("x")</script> & exemplo', parsed.get_text())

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
