import asyncio
import socket
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import httpx

import utils
from media import autodl, downloader as dl, fastpath, kang, youtube


def _fake_socket(enderecos):
    def getaddrinfo(host, port, type=0, proto=0):
        if isinstance(enderecos, BaseException):
            raise enderecos
        return [(socket.AF_INET6 if ":" in e else socket.AF_INET,
                 socket.SOCK_STREAM, 6, "", (e, port)) for e in enderecos]
    return NS(getaddrinfo=Mock(side_effect=getaddrinfo),
              SOCK_STREAM=socket.SOCK_STREAM, inet_aton=socket.inet_aton,
              gaierror=socket.gaierror)


class SsrfTests(unittest.TestCase):
    def test_url_publica_bloqueia_ip_alternativo(self):
        for url in ("http://127.0.0.1/x", "http://2130706433/x",
                    "http://0x7f000001/x", "http://0177.0.0.1/x",
                    "http://[::1]/x", "https://localhost/x",
                    "https://10.0.0.5/x", "ftp://example.com/x"):
            self.assertFalse(dl.url_publica(url), url)
        self.assertTrue(dl.url_publica("https://www.youtube.com/watch?v=abcdefghijk"))
        self.assertFalse(dl._public_https_url("https://2130706433/x.jpg"))

    def test_sem_chave_redacta(self):
        with patch.object(youtube, "YOUTUBE_API_KEY", "SEGREDO123"):
            texto = youtube._sem_chave(
                "GET https://googleapis.com/x?key=SEGREDO123&q=a SEGREDO123")
        self.assertNotIn("SEGREDO123", texto)


class DownloaderReviewTests(unittest.TestCase):
    def test_truncate_caption_conta_utf16(self):
        cut = dl.truncate_caption("😀" * 600, limit=1024)
        self.assertLessEqual(len(cut.encode("utf-16-le")) // 2, 1024)

    def test_cookies_dias_ignora_login_info(self):
        agora = 1_700_000_000
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td, "cookies.txt"))
            Path(path).write_text(
                f".youtube.com\tTRUE\t/\tTRUE\t{agora + 86400}\tLOGIN_INFO\tx\n"
                f".youtube.com\tTRUE\t/\tTRUE\t{agora + 30 * 86400}\tSID\tx\n")
            self.assertAlmostEqual(dl.cookies_dias_restantes(path, now=agora), 30.0)

    def test_entries_gerador_materializa(self):
        info = {"entries": (e for e in [{"id": 1}, {"id": 2}])}
        self.assertEqual(len(dl._entries_of(info)), 2)
        self.assertEqual(len(dl._entries_of(info)), 2)

    def test_metadata_post_media_total(self):
        ig = "https://scontent.cdninstagram.com/"
        items = dl._metadata_post_media(
            {"entries": [{"ext": "jpg", "url": ig + "1.jpg"}, {"formats": None}]},
            "https://instagram.com/p/ABC")
        self.assertEqual(len(items), 1)
        self.assertEqual(items.total, 2)

    def test_base_opts_sem_url_sem_cookies(self):
        with tempfile.TemporaryDirectory() as td:
            cookiefile = str(Path(td, "cookies.txt"))
            Path(cookiefile).write_text("# Netscape\n")
            with patch.object(dl, "find_cookies", return_value=cookiefile):
                self.assertNotIn("cookiefile", dl.base_ydl_opts())
                self.assertIn("cookiefile", dl.base_ydl_opts(
                    url="https://youtube.com/watch?v=abcdefghijk"))


class SendAudioTitleTests(unittest.IsolatedAsyncioTestCase):
    async def test_titulo_e_performer_truncados_64(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, "a.mp3")
            path.write_bytes(b"audio")
            sent = NS(caption="ok", caption_entities=[], edit_caption=AsyncMock(),
                      audio=NS(file_id="fid"), video=None)
            bot = NS(send_audio=AsyncMock(return_value=sent))

            async def fake_send(factory, chat, what):
                return await factory()

            with patch.object(dl, "send_with_retry", side_effect=fake_send):
                await dl._send_downloaded(
                    NS(bot=bot), 1, NS(delete=AsyncMock(), caption=None), str(path),
                    "T" * 100, {"artist": 12345}, "audio", td, time.time(),
                    "https://youtu.be/x", "720", 0, Mock(),
                    thumb_task=asyncio.sleep(0, result=None))
            kwargs = bot.send_audio.call_args.kwargs
            self.assertEqual(len(kwargs["title"]), 64)
            self.assertEqual(kwargs["performer"], "12345")


class AutodlCooldownTests(unittest.IsolatedAsyncioTestCase):
    async def test_ja_baixando_respeita_cooldown(self):
        autodl.cooldown.clear()
        autodl.fast_inflight.clear()
        alvo = "https://instagram.com/p/ABC"
        autodl.fast_inflight.add(alvo)
        replies = []

        async def reply(text, **kwargs):
            replies.append(text)

        msg = NS(reply_text=reply, chat_id=1)
        update = NS(message=msg, effective_user=NS(id=7),
                    effective_chat=NS(id=1))
        try:
            await autodl._baixar_social(update, NS(), alvo)
            await autodl._baixar_social(update, NS(), alvo)
        finally:
            autodl.fast_inflight.discard(alvo)
            autodl.cooldown.clear()
        self.assertEqual(replies, ["Já estou baixando esse. 🔄"])


class KangReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_vazio_cacheado(self):
        kang._sync_vazio.clear()
        bot = NS(get_sticker_set=AsyncMock(side_effect=Exception("x")))
        from telegram.error import BadRequest
        bot.get_sticker_set = AsyncMock(side_effect=BadRequest("Stickerset_invalid"))
        user = NS(id=424242, first_name="X")
        me = NS(username="testbot")
        with patch.object(kang, "list_packs", return_value=[]):
            self.assertEqual(await kang._sync_user_packs(bot, user, me, "static"), [])
            chamadas = bot.get_sticker_set.await_count
            self.assertEqual(await kang._sync_user_packs(bot, user, me, "static"), [])
        self.assertEqual(bot.get_sticker_set.await_count, chamadas)
        kang._sync_vazio.clear()

    async def test_registrar_com_retry_orfao(self):
        kang._packs_orfaos.clear()
        with patch.object(kang, "_register_owned_pack",
                          side_effect=OSError("db")), \
                patch.object(kang.asyncio, "sleep", AsyncMock()):
            ok = await kang._registrar_com_retry(10, "static", "a_10_by_bot", 1)
        self.assertFalse(ok)
        self.assertIn("a_10_by_bot", kang._packs_orfaos)
        kang._packs_orfaos.clear()


class SsrfDnsTests(unittest.IsolatedAsyncioTestCase):
    async def test_literais_internos_bloqueados_sem_dns(self):
        fake = _fake_socket(["93.184.216.34"])
        urls = ("http://127.0.0.1/x", "http://10.0.0.5/x",
                "http://172.16.0.5/x", "http://192.168.1.1/x",
                "http://169.254.1.1/x", "http://224.0.0.1/x",
                "http://0.0.0.0/x", "http://[::1]/x",
                "http://[fe80::1]/x", "http://[fd00::1]/x",
                "http://[::ffff:127.0.0.1]/x", "https://localhost/x",
                "https://foo.localhost/x", "https://foo.local/x")
        with patch.object(dl, "socket", fake):
            for url in urls:
                self.assertFalse(await dl.url_publica_com_dns(url), url)
        fake.getaddrinfo.assert_not_called()

    async def test_dominio_resolvendo_para_privado_bloqueia(self):
        for enderecos in (["192.168.1.1"], ["10.1.2.3"],
                          ["93.184.216.34", "172.16.0.9"],
                          ["2606:4700:4700::1111", "fe80::1"],
                          ["::ffff:127.0.0.1"], ["100.64.0.1"]):
            with patch.object(dl, "socket", _fake_socket(enderecos)):
                self.assertFalse(
                    await dl.url_publica_com_dns("https://evil.example/x"),
                    enderecos)

    async def test_dominio_publico_e_fake_ip_passam(self):
        for enderecos in (["93.184.216.34"],
                          ["93.184.216.34", "2606:4700:4700::1111"],
                          ["198.18.0.5"]):
            with patch.object(dl, "socket", _fake_socket(enderecos)):
                self.assertTrue(
                    await dl.url_publica_com_dns("https://example.com/x"),
                    enderecos)

    async def test_dns_falhando_fecha(self):
        with patch.object(dl, "socket",
                          _fake_socket(socket.gaierror("sem dns"))):
            self.assertFalse(
                await dl.url_publica_com_dns("https://example.com/x"))
        with patch.object(dl, "socket", _fake_socket([])):
            self.assertFalse(
                await dl.url_publica_com_dns("https://example.com/x"))

        async def wait_for_timeout(coro, timeout):
            coro.close()
            raise asyncio.TimeoutError
        with patch.object(dl.asyncio, "wait_for",
                          side_effect=wait_for_timeout):
            self.assertFalse(
                await dl.url_publica_com_dns("https://example.com/x"))

    async def test_yt_buscar_dominio_privado_nao_extrai(self):
        buscar = AsyncMock(return_value={"id": "x"})
        with patch.object(dl, "socket", _fake_socket(["192.168.0.1"])), \
                patch.object(youtube, "yt_search_ydl", buscar):
            with self.assertRaises(ValueError):
                await youtube.yt_buscar("https://evil.example/video")
        buscar.assert_not_awaited()

    async def test_yt_buscar_url_final_interna_recusada(self):
        buscar = AsyncMock(return_value={
            "id": "x", "webpage_url": "http://127.0.0.1/admin"})
        with patch.object(dl, "socket", _fake_socket(["93.184.216.34"])), \
                patch.object(youtube, "yt_search_ydl", buscar):
            with self.assertRaises(ValueError):
                await youtube.yt_buscar("https://evil.example/video")

    async def test_download_selection_dns_privado_nao_enfileira(self):
        query = NS(from_user=NS(id=1), answer=AsyncMock(),
                   message=NS(reply_text=AsyncMock()))
        with patch.object(dl, "socket", _fake_socket(["10.0.0.1"])), \
                patch.object(youtube, "get_cached_kind", return_value=None), \
                patch.object(youtube, "active_downloads", set()):
            ok = await youtube._download_selection(
                NS(effective_chat=NS(id=1)), NS(), query,
                "https://evil.example/video", "audio", "720", "T")
        self.assertFalse(ok)
        query.answer.assert_awaited_once()
        query.message.reply_text.assert_not_awaited()

    async def test_thumbnail_redirect_nao_e_seguido(self):
        pedidos = []

        def handler(request):
            pedidos.append(str(request.url))
            return httpx.Response(
                302, headers={"Location": "http://127.0.0.1/admin"})
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as td, \
                patch.object(dl, "_dns_publico",
                             AsyncMock(return_value=True)), \
                patch.object(dl.httpx, "AsyncClient", return_value=client):
            self.assertIsNone(await dl._audio_thumbnail(
                {"thumbnail": "https://example.com/capa.jpg"}, td))
        self.assertEqual(pedidos, ["https://example.com/capa.jpg"])

    async def test_thumbnail_dns_falhando_nao_busca(self):
        handler = Mock(return_value=httpx.Response(200, content=b"x"))
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as td, \
                patch.object(dl, "socket",
                             _fake_socket(socket.gaierror("sem dns"))), \
                patch.object(dl.httpx, "AsyncClient", return_value=client):
            self.assertIsNone(await dl._audio_thumbnail(
                {"thumbnail": "https://example.com/capa.jpg"}, td))
        handler.assert_not_called()

    def test_pick_format_ignora_protocolo_e_ip_interno(self):
        def fmt(fid, url):
            return {"format_id": fid, "height": 720, "vcodec": "h264",
                    "acodec": "aac", "ext": "mp4", "url": url}
        info = {"duration": 60, "formats": [
            fmt("interno", "http://127.0.0.1/video.mp4"),
            fmt("arquivo", "file:///etc/passwd"),
            fmt("publico", "https://cdn.example/video.mp4")]}
        spec, _desc, _mb = dl._pick_format(info, 720, True)
        self.assertEqual(spec, "publico")


class RestoreWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_espera_restore_e_nao_perde_job(self):
        fila = asyncio.Queue()
        ordem = []
        estados = iter([True, True, False, False])

        def restore():
            ativo = next(estados)
            ordem.append(("restore", ativo))
            return ativo

        async def process(*args):
            ordem.append(("process", args[2]))
        job = (NS(), NS(), "https://example.com/v", NS(), "video", "720",
               "T", 999)
        fila.put_nowait(job)
        with patch.object(dl, "download_queue", fila), \
                patch.object(dl, "restore_ativo", side_effect=restore), \
                patch.object(dl, "process_download", side_effect=process), \
                patch.object(dl, "active_downloads", set()), \
                patch.object(dl, "cancel_tokens", {}), \
                patch.object(dl.asyncio, "sleep", AsyncMock()) as dormir:
            worker = asyncio.create_task(dl.download_worker())
            try:
                await asyncio.wait_for(fila.join(), 10)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(dormir.await_count, 2)
        self.assertEqual(ordem[-1], ("process", "https://example.com/v"))

    async def test_espera_restore_tem_teto(self):
        with patch.object(dl, "restore_ativo", return_value=True), \
                patch.object(dl, "_RESTORE_ESPERA_MAX_SEGUNDOS", 0), \
                patch.object(dl.asyncio, "sleep", AsyncMock()) as dormir, \
                self.assertLogs(dl.logger, level="WARNING"):
            liberado = await dl._aguardar_fim_restore()
        self.assertFalse(liberado)
        dormir.assert_not_awaited()

    async def test_worker_nao_executa_com_restore_ativo_no_teto(self):
        fila = asyncio.Queue()
        job = (NS(), NS(), "https://example.com/v", NS(), "video", "720",
               "T", 999)
        fila.put_nowait(job)
        with patch.object(dl, "download_queue", fila), \
                patch.object(dl, "restore_ativo", return_value=True), \
                patch.object(dl, "_RESTORE_ESPERA_MAX_SEGUNDOS", 0.05), \
                patch.object(dl, "process_download", AsyncMock()) as process, \
                patch.object(dl, "edit_status", AsyncMock()) as editar, \
                patch.object(dl, "liberar_job") as liberar, \
                patch.object(dl, "active_downloads", {(job[2], job[4])}), \
                patch.object(dl, "cancel_tokens", {}):
            worker = asyncio.create_task(dl.download_worker())
            try:
                await asyncio.wait_for(fila.join(), 10)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        process.assert_not_awaited()
        editar.assert_awaited_once()
        self.assertIn("Restore", editar.await_args.args[1])
        liberar.assert_called_once_with(999)


class OrcamentoTmpTests(unittest.IsolatedAsyncioTestCase):
    async def test_espaco_livre_real_bloqueia_alem_do_orcamento(self):
        orc = dl._OrcamentoTmp(teto_mb=8192, margem_mb=512, espera_max=0.05,
                               livre_mb=lambda: 3000, poll=0.01,
                               escrito_mb=lambda: 0)
        self.assertEqual(await orc.adquirir(2048), 2048)
        with self.assertLogs(dl.logger, level="WARNING"):
            self.assertIsNone(await orc.adquirir(2048))
        self.assertEqual(orc.usado, 2048)

    async def test_margem_respeitada(self):
        livre = [2559]
        orc = dl._OrcamentoTmp(teto_mb=8192, margem_mb=512, espera_max=0.05,
                               livre_mb=lambda: livre[0], poll=0.01)
        with self.assertLogs(dl.logger, level="WARNING"):
            self.assertIsNone(await orc.adquirir(2048))
        livre[0] = 2560
        self.assertEqual(await orc.adquirir(2048), 2048)

    async def test_escrito_nao_conta_duas_vezes(self):
        livre = [10000]
        medicoes = []
        orc = dl._OrcamentoTmp(
            teto_mb=8192, margem_mb=512, espera_max=0.05,
            livre_mb=lambda: livre[0], poll=0.01,
            escrito_mb=lambda: medicoes.append(1) or 1800)
        self.assertEqual(await orc.adquirir(2048), 2048)
        self.assertEqual(medicoes, [])
        livre[0] = 3000
        self.assertEqual(await orc.adquirir(2048), 2048)
        self.assertEqual(len(medicoes), 1)
        self.assertEqual(orc.usado, 4096)

    async def test_escrito_zero_mantem_conta_antiga(self):
        livre = [10000]
        orc = dl._OrcamentoTmp(teto_mb=8192, margem_mb=512, espera_max=0.05,
                               livre_mb=lambda: livre[0], poll=0.01,
                               escrito_mb=lambda: 0)
        self.assertEqual(await orc.adquirir(2048), 2048)
        livre[0] = 3000
        with self.assertLogs(dl.logger, level="WARNING"):
            self.assertIsNone(await orc.adquirir(2048))
        self.assertEqual(orc.usado, 2048)

    async def test_erro_ao_medir_escrito_e_conservador(self):
        def falhar():
            raise OSError("scan falhou")

        livre = [10000]
        orc = dl._OrcamentoTmp(teto_mb=8192, margem_mb=512, espera_max=0.05,
                               livre_mb=lambda: livre[0], poll=0.01,
                               escrito_mb=falhar)
        self.assertEqual(await orc.adquirir(2048), 2048)
        livre[0] = 3000
        with self.assertLogs(dl.logger, level="WARNING"):
            self.assertIsNone(await orc.adquirir(2048))
        self.assertEqual(orc.usado, 2048)

    async def test_teto_limita_quatro_reservas_mesmo_com_escrito(self):
        medicoes = []
        orc = dl._OrcamentoTmp(
            teto_mb=8192, margem_mb=512, espera_max=0.05,
            livre_mb=lambda: 100000, poll=0.01,
            escrito_mb=lambda: medicoes.append(1) or 8192)
        for _ in range(4):
            self.assertEqual(await orc.adquirir(2048), 2048)
        with self.assertLogs(dl.logger, level="WARNING"):
            self.assertIsNone(await orc.adquirir(2048))
        self.assertEqual(orc.usado, 8192)
        self.assertEqual(medicoes, [])

    async def test_livre_none_nao_libera_nem_mede_escrito(self):
        medicoes = []
        orc = dl._OrcamentoTmp(
            teto_mb=8192, margem_mb=512, espera_max=0.05,
            livre_mb=lambda: None, poll=0.01,
            escrito_mb=lambda: medicoes.append(1) or 8192)
        orc.usado = 2048
        with self.assertLogs(dl.logger, level="WARNING"):
            self.assertIsNone(await orc.adquirir(2048))
        self.assertEqual(orc.usado, 2048)
        self.assertEqual(medicoes, [])

    def test_escrito_bot_soma_so_downloads(self):
        with tempfile.TemporaryDirectory() as raiz:
            download = Path(raiz, "bot-download-abc")
            download.mkdir()
            (download / "parte").write_bytes(b"x" * (2 * 1024 * 1024))
            sub = download / "sub"
            sub.mkdir()
            (sub / "outra").write_bytes(b"x" * (1024 * 1024))
            with open(download / "esparso", "wb") as f:
                f.truncate(8 * 1024 * 1024)
            for nome in ("bot-kang-abc", "bot-backup-abc",
                         "bot-restore-abc", "bot-voz-abc", "outro"):
                pasta = Path(raiz, nome)
                pasta.mkdir()
                (pasta / "grande").write_bytes(b"x" * (8 * 1024 * 1024))
            (Path(raiz) / "bot-download-arquivo").write_bytes(
                b"x" * (8 * 1024 * 1024))
            with patch.object(dl, "_tmp_dir", return_value=raiz):
                self.assertEqual(dl._escrito_bot_mb(), 3)

    async def test_aguarda_espaco_liberar(self):
        livre = [1000]
        orc = dl._OrcamentoTmp(teto_mb=8192, margem_mb=512, espera_max=5,
                               livre_mb=lambda: livre[0], poll=0.01)
        tarefa = asyncio.create_task(orc.adquirir(2048))
        await asyncio.sleep(0.05)
        self.assertFalse(tarefa.done())
        livre[0] = 10000
        self.assertEqual(await asyncio.wait_for(tarefa, 5), 2048)

    async def test_liberar_acorda_quem_espera(self):
        orc = dl._OrcamentoTmp(teto_mb=2048, margem_mb=0, espera_max=5,
                               livre_mb=lambda: 100000, poll=5)
        self.assertEqual(await orc.adquirir(2048), 2048)
        tarefa = asyncio.create_task(orc.adquirir(2048))
        await asyncio.sleep(0.05)
        await orc.liberar(2048)
        self.assertEqual(await asyncio.wait_for(tarefa, 5), 2048)

    async def test_falha_ao_consultar_espaco_nao_reserva(self):
        orc = dl._OrcamentoTmp(teto_mb=8192, margem_mb=512, espera_max=0.05,
                               livre_mb=lambda: None, poll=0.01)
        with self.assertLogs(dl.logger, level="WARNING"):
            self.assertIsNone(await orc.adquirir(2048))
        self.assertEqual(orc.usado, 0)

    async def test_espaco_volta_a_ser_consultavel_e_reserva(self):
        livre = [None]
        orc = dl._OrcamentoTmp(teto_mb=8192, margem_mb=512, espera_max=5,
                               livre_mb=lambda: livre[0], poll=0.01)
        tarefa = asyncio.create_task(orc.adquirir(2048))
        await asyncio.sleep(0.05)
        self.assertFalse(tarefa.done())
        livre[0] = 10000
        self.assertEqual(await asyncio.wait_for(tarefa, 5), 2048)

    async def test_reserva_maior_que_teto_e_recusada(self):
        orc = dl._OrcamentoTmp(teto_mb=1024, margem_mb=0, espera_max=5,
                               livre_mb=lambda: 100000, poll=0.01)
        with self.assertLogs(dl.logger, level="WARNING"):
            self.assertIsNone(await orc.adquirir(2048))
        self.assertEqual(orc.usado, 0)

    def test_reserva_audio_reflete_teto_real(self):
        with patch.object(dl, "MAX_UPLOAD_MB", 1900):
            self.assertGreaterEqual(dl._reserva_mb("audio"), 1900)
            self.assertLessEqual(dl._reserva_mb("audio"), 2048)
        self.assertEqual(dl._reserva_mb("video"), 2048)

    def test_livre_tmp_consulta_disco(self):
        uso = NS(total=100, used=40, free=3000 * 1024 * 1024)
        with patch.object(dl, "_tmp_dir", return_value="/tmp"), \
                patch.object(dl.shutil, "disk_usage", return_value=uso):
            self.assertEqual(dl._livre_tmp_mb(), 3000)

    async def test_process_download_sem_espaco_falha_limpo(self):
        orc = NS(adquirir=AsyncMock(return_value=None),
                 liberar=AsyncMock())
        parar = Mock()
        update = NS(effective_chat=NS(id=1))
        with patch.object(dl, "_orcamento_tmp", return_value=orc), \
                patch.object(dl, "start_chat_action", return_value=parar), \
                patch.object(dl, "edit_status", AsyncMock()) as editar, \
                patch.object(dl, "_process_download", AsyncMock()) as process:
            await dl.process_download(update, NS(bot=NS()),
                                      "https://example.com/v", NS(),
                                      "audio", None, "T")
        process.assert_not_awaited()
        orc.liberar.assert_not_awaited()
        parar.assert_called_once()
        self.assertIn("espaço temporário", editar.await_args.args[1])


class CacheDuranteRestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(fastpath, "DB_PATH",
                               str(Path(self.tmp.name) / "media_cache.db"))
        patcher.start()
        self.addCleanup(patcher.stop)
        fastpath._schema_ready.clear()
        self.addCleanup(fastpath._schema_ready.clear)

    def test_set_cached_durante_restore_nao_grava(self):
        utils.marcar_restore(True)
        self.addCleanup(utils.marcar_restore, False)
        fastpath.set_cached("https://example.com/v", "FID", "video")
        self.assertIsNone(
            fastpath.get_cached_kind("https://example.com/v", "video"))

    def test_set_cached_fora_de_restore_grava(self):
        fastpath.set_cached("https://example.com/v", "FID", "video")
        self.assertEqual(
            fastpath.get_cached_kind("https://example.com/v", "video"), "FID")

    def test_restore_aguarda_escritor_que_aguardava_lock(self):
        ordem = []
        trava = threading.Lock()
        escritor1_dentro = threading.Event()
        liberar_escritor1 = threading.Event()
        escritor2_autorizado = threading.Event()
        restore_concluido = threading.Event()
        original_locked = fastpath._set_cached_locked
        original_gate = fastpath.escrita_autorizada
        chamadas_gate = []

        @contextmanager
        def gate_sinalizado():
            with original_gate() as autorizado:
                with trava:
                    chamadas_gate.append(autorizado)
                    if len(chamadas_gate) == 2:
                        escritor2_autorizado.set()
                yield autorizado

        def locked_controlado(entradas, file_id, kind, title):
            if file_id == "FID1":
                with trava:
                    ordem.append("escritor1_inicio")
                escritor1_dentro.set()
                if not liberar_escritor1.wait(timeout=10):
                    raise AssertionError("escritor1 não foi liberado")
                original_locked(entradas, file_id, kind, title)
                with trava:
                    ordem.append("escritor1_fim")
                return
            with trava:
                ordem.append(("escritor2_gravou", utils.restore_ativo()))
            original_locked(entradas, file_id, kind, title)

        def ativar_restore():
            utils.marcar_restore(True)
            with trava:
                ordem.append("restore_ativado")
            restore_concluido.set()

        threads = [
            threading.Thread(
                target=fastpath.set_cached,
                args=("https://example.com/1", "FID1", "video")),
            threading.Thread(
                target=fastpath.set_cached,
                args=("https://example.com/2", "FID2", "video")),
            threading.Thread(target=ativar_restore),
        ]
        self.addCleanup(utils.marcar_restore, False)
        with patch.object(fastpath, "escrita_autorizada", gate_sinalizado), \
                patch.object(fastpath, "_set_cached_locked", locked_controlado):
            threads[0].start()
            self.assertTrue(escritor1_dentro.wait(timeout=10))
            threads[1].start()
            self.assertTrue(escritor2_autorizado.wait(timeout=10))
            threads[2].start()
            self.assertFalse(restore_concluido.wait(timeout=0.3))
            liberar_escritor1.set()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
        self.assertTrue(utils.restore_ativo())
        self.assertEqual(ordem, [
            "escritor1_inicio",
            "escritor1_fim",
            ("escritor2_gravou", False),
            "restore_ativado",
        ])
        self.assertEqual(
            fastpath.get_cached_kind("https://example.com/1", "video"), "FID1")
        self.assertEqual(
            fastpath.get_cached_kind("https://example.com/2", "video"), "FID2")
        fastpath.set_cached("https://example.com/3", "FID3", "video")
        self.assertIsNone(
            fastpath.get_cached_kind("https://example.com/3", "video"))


class InstrumentacaoMidiaTests(unittest.IsolatedAsyncioTestCase):
    async def _rodar_worker(self, job):
        fila = asyncio.Queue()
        fila.put_nowait(job)
        registrar = Mock()
        with patch.object(dl, "download_queue", fila), \
                patch.object(dl, "registrar", registrar), \
                patch.object(dl, "restore_ativo", return_value=False), \
                patch.object(dl, "process_download", AsyncMock()), \
                patch.object(dl, "active_downloads", set()), \
                patch.object(dl, "cancel_tokens", {}):
            worker = asyncio.create_task(dl.download_worker())
            try:
                await asyncio.wait_for(fila.join(), 10)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        return registrar

    async def test_job_carimbado_registra_espera_da_fila(self):
        job = dl.carimbar_job((NS(), NS(), "https://example.com/v", NS(),
                               "video", "720", "T", 999))
        job = job[:8] + (job[8] - 2.0,)
        registrar = await self._rodar_worker(job)
        chamadas = dict(registrar.call_args_list)
        self.assertIn("fila_espera", [c.args[0] for c in
                                      registrar.call_args_list])
        espera = [c.args[1] for c in registrar.call_args_list
                  if c.args[0] == "fila_espera"][0]
        self.assertGreaterEqual(espera, 2.0)
        self.assertEqual(len(chamadas), len(registrar.call_args_list))

    async def test_job_sem_carimbo_nao_registra_espera(self):
        job = (NS(), NS(), "https://example.com/v", NS(), "video", "720",
               "T", 999)
        registrar = await self._rodar_worker(job)
        self.assertNotIn("fila_espera",
                         [c.args[0] for c in registrar.call_args_list])

    async def test_tmpfs_registra_espera(self):
        orc = dl._OrcamentoTmp(teto_mb=8192, margem_mb=0, espera_max=1,
                               livre_mb=lambda: 100000, poll=0.01)
        registrar = Mock()
        with patch.object(dl, "registrar", registrar):
            self.assertEqual(await orc.adquirir(2048), 2048)
        registrar.assert_called_once()
        self.assertEqual(registrar.call_args.args[0], "tmpfs_espera")

    async def test_linha_de_tempos_sem_url_e_conversao_real(self):
        registrar = Mock()

        async def baixar(url, opts, tmpdir, *args, **kwargs):
            Path(tmpdir, "media.m4a").write_bytes(b"audio")
            return True, {"title": "sample", "ext": "m4a"}, ""

        async def preparar(temp_file, tmpdir, title, info, deadline=None):
            await asyncio.sleep(0.06)
            destino = Path(tmpdir, "media.mp3")
            destino.write_bytes(b"mp3")
            return str(destino)

        url = "https://www.youtube.com/watch?v=abcdefghijk"
        with patch.object(dl, "registrar", registrar), \
                patch.object(dl, "base_ydl_opts",
                             side_effect=lambda extra=None, url=None:
                             dict(extra or {})), \
                patch.object(dl, "has_ffmpeg", return_value=True), \
                patch.object(dl, "has_aria2c", return_value=False), \
                patch.object(dl, "pode_usar_cookies", return_value=False), \
                patch.object(dl, "_download_with_retries",
                             side_effect=baixar), \
                patch.object(dl, "_prepare_mp3", side_effect=preparar), \
                patch.object(dl, "_audio_thumbnail",
                             AsyncMock(return_value=None)), \
                patch.object(dl, "_send_downloaded", AsyncMock()), \
                patch.object(dl, "edit_status", AsyncMock()), \
                self.assertLogs(dl.logger, level="INFO") as logs:
            await dl._process_download(
                NS(effective_chat=NS(id=1)), NS(bot=NS()), url,
                NS(delete=AsyncMock()), "audio", None, "sample", Mock())
        linha = [r.getMessage() for r in logs.records
                 if r.getMessage().startswith("⏱️")]
        self.assertEqual(len(linha), 1)
        self.assertNotIn(url, linha[0])
        self.assertNotIn("abcdefghijk", linha[0])
        self.assertIn("plataforma=youtube", linha[0])
        self.assertIn("conversão: 0.1s", linha[0])
        nomes = [c.args[0] for c in registrar.call_args_list]
        self.assertIn("download", nomes)
        self.assertIn("conversao", nomes)

    async def test_upload_fora_da_espera_da_capa(self):
        registrar = Mock()
        sent = NS(caption="ok", caption_entities=[], audio=None,
                  edit_caption=AsyncMock())
        bot = NS(send_audio=AsyncMock(return_value=sent))

        async def capa_lenta():
            await asyncio.sleep(0.05)
            return None

        with tempfile.TemporaryDirectory() as td:
            arquivo = Path(td, "media.mp3")
            arquivo.write_bytes(b"mp3")
            with patch.object(dl, "registrar", registrar), \
                    patch.object(dl, "wait_for_send_slot", AsyncMock()):
                await dl._send_downloaded(
                    NS(bot=bot), 1, NS(delete=AsyncMock()), str(arquivo),
                    "sample", {}, "audio", td, time.time() - 100,
                    "https://example.com/v", None, 0, Mock(),
                    thumb_task=asyncio.create_task(capa_lenta()))
        nomes = [c.args[0] for c in registrar.call_args_list]
        self.assertIn("capa_espera", nomes)
        self.assertIn("upload", nomes)
        capa = [c.args[1] for c in registrar.call_args_list
                if c.args[0] == "capa_espera"][0]
        self.assertGreaterEqual(capa, 0.05)
        legenda = sent.edit_caption.call_args.args[0]
        self.assertIn("⬆️ 0s", legenda)


class LogSemUrlCompletaTests(unittest.TestCase):
    def test_nenhum_logger_com_url_completa(self):
        raiz = Path(__file__).resolve().parent.parent / "media"
        ofensores = []
        for nome in ("downloader.py", "youtube.py", "social.py",
                     "autodl.py", "fastpath.py", "kang.py"):
            for i, linha in enumerate(
                    (raiz / nome).read_text(encoding="utf-8").splitlines(), 1):
                if "logger." in linha and ("url={" in linha or "url=%" in linha):
                    ofensores.append(f"{nome}:{i}")
        self.assertEqual(ofensores, [])
