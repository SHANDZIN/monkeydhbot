import asyncio
import os
import shutil
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import misc.transcribe as transcribe


def _ogg_tmp(td):
    origem = os.path.join(td, "voz.oga")
    with open(origem, "wb") as f:
        f.write(b"OggS" + b"\x00" * 100)
    return origem


class FakeFile:
    def __init__(self, file_size=None):
        self.file_size = file_size
        self.downloaded = False

    async def download_to_drive(self, path):
        self.downloaded = True
        with open(path, "wb") as f:
            f.write(b"fake-oga")


class FakeVoice:
    def __init__(self, duration=10, file_size=1000, get_file_size=None):
        self.duration = duration
        self.file_size = file_size
        self.arquivo = FakeFile(get_file_size)

    async def get_file(self):
        return self.arquivo


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id=None, text=None):
        self.sent.append(text)


class FakeMessage:
    def __init__(self, voice=True, duration=10, file_size=1000, get_file_size=None):
        self.voice = FakeVoice(duration, file_size, get_file_size) if voice else None
        self.chat_id = -100
        self.replies = []

    async def reply_text(self, text):
        self.replies.append(text)


class FakeUpdate:
    def __init__(self, message):
        self.message = message


class FakeContext:
    def __init__(self):
        self.bot = FakeBot()


class TestVoiceTranscribe(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        transcribe._LOCK = asyncio.Lock()
        transcribe._em_andamento = 0

    async def test_sends_transcription_and_cleans_audio(self):
        seen = {}

        async def converter(origem, destino):
            seen["destino"] = destino
            return True

        msg = FakeMessage()
        with patch.object(transcribe, "_converter", AsyncMock(side_effect=converter)), \
                patch.object(transcribe, "_transcrever", return_value="olá mundo"):
            await transcribe.voice_transcribe(FakeUpdate(msg), FakeContext())
        self.assertEqual(msg.replies, ["📝 olá mundo"])
        self.assertFalse(os.path.exists(seen["destino"]))
        self.assertFalse(os.path.exists(os.path.dirname(seen["destino"])))

    async def test_deleted_voice_message_still_gets_transcription(self):
        from telegram.error import BadRequest

        class DeletedMessage(FakeMessage):
            async def reply_text(self, text):
                raise BadRequest("Message to be replied not found")

        msg = DeletedMessage()
        context = FakeContext()
        with patch.object(transcribe, "_converter", AsyncMock(return_value=True)), \
                patch.object(transcribe, "_transcrever", return_value="olá mundo"):
            await transcribe.voice_transcribe(FakeUpdate(msg), context)
        self.assertEqual(context.bot.sent, ["📝 olá mundo"])

    async def test_empty_transcription_reports_no_speech(self):
        msg = FakeMessage()
        with patch.object(transcribe, "_converter", AsyncMock(return_value=True)), \
                patch.object(transcribe, "_transcrever", return_value="  "):
            await transcribe.voice_transcribe(FakeUpdate(msg), FakeContext())
        self.assertEqual(len(msg.replies), 1)
        self.assertIn("Não consegui identificar fala", msg.replies[0])

    async def test_missing_model_reports_unavailable(self):
        msg = FakeMessage()
        with patch.object(transcribe, "_converter", AsyncMock(return_value=True)), \
                patch.object(transcribe, "_transcrever", side_effect=ImportError("x")):
            await transcribe.voice_transcribe(FakeUpdate(msg), FakeContext())
        self.assertEqual(len(msg.replies), 1)
        self.assertIn("não instalado", msg.replies[0])

    def test_transcribe_forces_portuguese_without_vad(self):
        seen = {}

        class FakeModel:
            def transcribe(self, caminho, **kwargs):
                seen.update(kwargs)
                return ([], None)

        with patch.object(transcribe, "_carregar_modelo", return_value=FakeModel()):
            transcribe._transcrever("/tmp/fake.wav")
        self.assertEqual(seen.get("language"), "pt")
        self.assertNotIn("vad_filter", seen)

    def test_drops_hallucinated_silent_segment(self):
        from types import SimpleNamespace

        class FakeModel:
            def transcribe(self, caminho, **kwargs):
                return ([
                    SimpleNamespace(text=" Thanks for watching", avg_logprob=-0.9, no_speech_prob=0.9),
                    SimpleNamespace(text=" Hi", avg_logprob=-0.1, no_speech_prob=0.01),
                ], None)

        with patch.object(transcribe, "_carregar_modelo", return_value=FakeModel()):
            self.assertEqual(transcribe._transcrever("/tmp/fake.wav"), "Hi")

    async def test_only_hallucination_reports_no_speech(self):
        from types import SimpleNamespace

        class FakeModel:
            def transcribe(self, caminho, **kwargs):
                return ([
                    SimpleNamespace(text=" Thanks for watching", avg_logprob=-0.9, no_speech_prob=0.9),
                ], None)

        msg = FakeMessage()
        with patch.object(transcribe, "_converter", AsyncMock(return_value=True)),                 patch.object(transcribe, "_carregar_modelo", return_value=FakeModel()):
            await transcribe.voice_transcribe(FakeUpdate(msg), FakeContext())
        self.assertEqual(len(msg.replies), 1)
        self.assertIn("Não consegui identificar fala", msg.replies[0])

    async def test_non_voice_message_is_ignored(self):
        msg = FakeMessage(voice=False)
        await transcribe.voice_transcribe(FakeUpdate(msg), FakeContext())
        self.assertEqual(msg.replies, [])


class TmpDirTests(unittest.TestCase):
    def test_tmp_dir_recria_dir_apagado(self):
        with tempfile.TemporaryDirectory() as td:
            base = os.path.join(td, "bot-tmp")
            with patch.dict(os.environ, {"TMPDIR": base}):
                self.assertEqual(transcribe._tmp_dir(), base)
                shutil.rmtree(base)
                self.assertFalse(os.path.exists(base))
                self.assertEqual(transcribe._tmp_dir(), base)
                self.assertTrue(os.path.isdir(base))

    def test_tmp_dir_cai_para_tmp_quando_tmpdir_invalido(self):
        with patch.dict(os.environ, {"TMPDIR": "/proc/bot-tmp"}):
            self.assertEqual(transcribe._tmp_dir(), "/tmp")


if __name__ == "__main__":
    unittest.main()


class TestTranscribeLimites(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        transcribe._LOCK = asyncio.Lock()
        transcribe._em_andamento = 0

    async def test_voz_muito_longa_e_rejeitada(self):
        msg = FakeMessage(duration=transcribe.MAX_DURACAO_SEGUNDOS + 1)
        with patch.object(transcribe, "_converter", AsyncMock(return_value=True)) as conv:
            await transcribe.voice_transcribe(FakeUpdate(msg), FakeContext())
        conv.assert_not_awaited()
        self.assertIn("muito longo", msg.replies[0])

    async def test_voz_muito_grande_e_rejeitada(self):
        msg = FakeMessage(file_size=transcribe.MAX_TAMANHO_BYTES + 1)
        with patch.object(transcribe, "_converter", AsyncMock(return_value=True)) as conv:
            await transcribe.voice_transcribe(FakeUpdate(msg), FakeContext())
        conv.assert_not_awaited()
        self.assertIn("muito grande", msg.replies[0])

    async def test_fila_cheia_rejeita(self):
        transcribe._em_andamento = transcribe.MAX_EM_ANDAMENTO
        msg = FakeMessage()
        with patch.object(transcribe, "_converter", AsyncMock(return_value=True)) as conv:
            await transcribe.voice_transcribe(FakeUpdate(msg), FakeContext())
        conv.assert_not_awaited()
        self.assertIn("fila", msg.replies[0])
        self.assertEqual(transcribe._em_andamento, transcribe.MAX_EM_ANDAMENTO)

    async def test_download_e_conversao_fora_do_lock(self):
        converteu = asyncio.Event()

        async def converter(origem, destino):
            converteu.set()
            return True

        msg = FakeMessage()
        await transcribe._LOCK.acquire()
        try:
            with patch.object(transcribe, "_converter", AsyncMock(side_effect=converter)), \
                    patch.object(transcribe, "_transcrever", return_value="olá"):
                tarefa = asyncio.create_task(
                    transcribe.voice_transcribe(FakeUpdate(msg), FakeContext()))
                await asyncio.wait_for(converteu.wait(), timeout=5)
                self.assertFalse(tarefa.done())
                transcribe._LOCK.release()
                await asyncio.wait_for(tarefa, timeout=5)
        finally:
            if transcribe._LOCK.locked():
                transcribe._LOCK.release()
        self.assertEqual(msg.replies, ["📝 olá"])
        self.assertEqual(transcribe._em_andamento, 0)

    async def test_ffmpeg_com_timeout_mata_processo(self):
        class FakeProc:
            def __init__(self):
                self.returncode = None
                self.killed = False

            async def communicate(self):
                await asyncio.sleep(10)

            def kill(self):
                self.killed = True

            async def wait(self):
                self.returncode = -9

        proc = FakeProc()
        with tempfile.TemporaryDirectory() as td, \
                patch.object(transcribe.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                patch.object(transcribe, "FFMPEG_TIMEOUT_SEGUNDOS", 0.01), \
                patch.object(asyncio, "create_subprocess_exec",
                             AsyncMock(return_value=proc)):
            destino = os.path.join(td, "voz.wav")
            self.assertFalse(await transcribe._converter(_ogg_tmp(td), destino))
        self.assertTrue(proc.killed)


class TestTranscribeCorrecoes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        transcribe._LOCK = asyncio.Lock()
        transcribe._em_andamento = 0
        transcribe._MODELO = None
        transcribe._MODELO_ERRO = None
        transcribe._MODELO_FALHAS = 0
        transcribe._MODELO_RETRY_EM = 0.0
        self.addCleanup(setattr, transcribe, "_MODELO", None)
        self.addCleanup(setattr, transcribe, "_MODELO_ERRO", None)
        self.addCleanup(setattr, transcribe, "_MODELO_FALHAS", 0)
        self.addCleanup(setattr, transcribe, "_MODELO_RETRY_EM", 0.0)

    async def test_ffmpeg_limita_duracao_e_wav_grande_e_rejeitado(self):
        visto = {}

        class FakeProc:
            returncode = 0

            async def communicate(self):
                with open(visto["destino"], "wb") as f:
                    f.write(b"x" * 100)
                return b"", b""

        async def criar(*args, **kwargs):
            visto["args"] = args
            visto["destino"] = args[-1]
            return FakeProc()

        with tempfile.TemporaryDirectory() as td:
            destino = os.path.join(td, "voz.wav")
            with patch.object(transcribe.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                    patch.object(transcribe, "MAX_WAV_BYTES", 10), \
                    patch.object(asyncio, "create_subprocess_exec", side_effect=criar):
                self.assertFalse(await transcribe._converter(_ogg_tmp(td), destino))
        self.assertIn("-t", visto["args"])
        self.assertEqual(visto["args"][visto["args"].index("-t") + 1], "300")

    async def test_cancelamento_mata_ffmpeg(self):
        comecou = asyncio.Event()

        class FakeProc:
            def __init__(self):
                self.returncode = None
                self.killed = False

            async def communicate(self):
                comecou.set()
                await asyncio.Event().wait()

            def kill(self):
                self.killed = True
                self.returncode = -9

            async def wait(self):
                return self.returncode

        proc = FakeProc()
        with tempfile.TemporaryDirectory() as td, \
                patch.object(transcribe.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                patch.object(asyncio, "create_subprocess_exec",
                             AsyncMock(return_value=proc)):
            destino = os.path.join(td, "voz.wav")
            tarefa = asyncio.create_task(transcribe._converter(_ogg_tmp(td), destino))
            await asyncio.wait_for(comecou.wait(), 10)
            tarefa.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await tarefa
        self.assertTrue(proc.killed)

    async def test_lock_so_libera_apos_thread_terminar_no_cancelamento(self):
        import threading
        comecou = threading.Event()
        liberar = threading.Event()

        def transcrever(_caminho):
            comecou.set()
            liberar.wait(10)
            return "oi"

        with patch.object(transcribe, "_transcrever", side_effect=transcrever):
            tarefa = asyncio.create_task(transcribe._transcrever_com_lock("a.wav"))
            await asyncio.to_thread(comecou.wait, 10)
            tarefa.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertFalse(tarefa.done())
            self.assertTrue(transcribe._LOCK.locked())
            liberar.set()
            with self.assertRaises(asyncio.CancelledError):
                await tarefa
        self.assertFalse(transcribe._LOCK.locked())

    async def test_timeout_segura_lock_fila_e_pasta_ate_thread_terminar(self):
        import threading
        comecou = threading.Event()
        liberar = threading.Event()
        chamadas = []
        destinos = []

        def transcrever(_caminho):
            chamadas.append(1)
            if len(chamadas) == 1:
                comecou.set()
                liberar.wait(10)
                return "primeira"
            return "segunda"

        async def converter(origem, destino):
            destinos.append(destino)
            return True

        msg1 = FakeMessage()
        msg2 = FakeMessage()
        with patch.object(transcribe, "_converter", AsyncMock(side_effect=converter)), \
                patch.object(transcribe, "_transcrever", side_effect=transcrever), \
                patch.object(transcribe, "TRANSCRICAO_TIMEOUT_SEGUNDOS", 0.05):
            await transcribe.voice_transcribe(FakeUpdate(msg1), FakeContext())
            self.assertTrue(comecou.is_set())
            self.assertEqual(msg1.replies, ["❌ Falha ao transcrever esse áudio."])
            self.assertTrue(transcribe._LOCK.locked())
            self.assertEqual(transcribe._em_andamento, 1)
            pasta1 = os.path.dirname(destinos[0])
            self.assertTrue(os.path.isdir(pasta1))
            tarefa2 = asyncio.create_task(
                transcribe.voice_transcribe(FakeUpdate(msg2), FakeContext()))
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertFalse(tarefa2.done())
            self.assertEqual(msg2.replies, [])
            self.assertEqual(len(chamadas), 1)
            liberar.set()
            await asyncio.wait_for(tarefa2, timeout=10)
        self.assertEqual(msg2.replies, ["📝 segunda"])
        self.assertFalse(transcribe._LOCK.locked())
        self.assertEqual(transcribe._em_andamento, 0)
        self.assertFalse(os.path.exists(pasta1))

    def test_falha_do_modelo_tem_backoff(self):
        import sys
        import types
        chamadas = []
        modulo = types.ModuleType("faster_whisper")

        def modelo(*args, **kwargs):
            chamadas.append(1)
            raise RuntimeError("sem modelo")

        modulo.WhisperModel = modelo
        with patch.dict(sys.modules, {"faster_whisper": modulo}):
            with self.assertRaises(RuntimeError):
                transcribe._carregar_modelo()
            with self.assertRaises(RuntimeError):
                transcribe._carregar_modelo()
        self.assertEqual(len(chamadas), 1)
        self.assertGreater(transcribe._MODELO_RETRY_EM, 0)

    async def test_forbidden_no_limite_nao_levanta(self):
        from telegram.error import Forbidden

        class ForbiddenMessage(FakeMessage):
            async def reply_text(self, text):
                raise Forbidden("bot was kicked")

        msg = ForbiddenMessage(duration=transcribe.MAX_DURACAO_SEGUNDOS + 1)
        contexto = FakeContext()
        await transcribe.voice_transcribe(FakeUpdate(msg), contexto)
        self.assertEqual(contexto.bot.sent, [])

    async def test_falha_em_parte_da_transcricao_e_protegida(self):
        msg = FakeMessage()
        contexto = FakeContext()

        async def falhar(chat_id=None, text=None):
            raise RuntimeError("rede")

        contexto.bot.send_message = falhar
        with patch.object(transcribe, "_converter", AsyncMock(return_value=True)), \
                patch.object(transcribe, "_transcrever", return_value="x" * 4500):
            await transcribe.voice_transcribe(FakeUpdate(msg), contexto)
        self.assertEqual(len(msg.replies), 1)
        self.assertEqual(transcribe._em_andamento, 0)


class TestTranscribeCorrecoes2(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        transcribe._LOCK = asyncio.Lock()
        transcribe._em_andamento = 0

    async def test_file_size_do_get_file_rejeita_antes_de_baixar(self):
        msg = FakeMessage(file_size=1000,
                          get_file_size=transcribe.MAX_TAMANHO_BYTES + 1)
        with patch.object(transcribe, "_converter", AsyncMock(return_value=True)) as conv:
            await transcribe.voice_transcribe(FakeUpdate(msg), FakeContext())
        self.assertFalse(msg.voice.arquivo.downloaded)
        conv.assert_not_awaited()
        self.assertIn("muito grande", msg.replies[0])
        self.assertEqual(transcribe._em_andamento, 0)

    async def test_timeout_com_kill_ja_morto_nao_levanta(self):
        class FakeProc:
            def __init__(self):
                self.returncode = None
                self.waited = False

            async def communicate(self):
                await asyncio.sleep(10)

            def kill(self):
                raise ProcessLookupError

            async def wait(self):
                self.waited = True
                self.returncode = -9

        proc = FakeProc()
        with tempfile.TemporaryDirectory() as td, \
                patch.object(transcribe.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                patch.object(transcribe, "FFMPEG_TIMEOUT_SEGUNDOS", 0.01), \
                patch.object(asyncio, "create_subprocess_exec",
                             AsyncMock(return_value=proc)):
            destino = os.path.join(td, "voz.wav")
            self.assertFalse(await transcribe._converter(_ogg_tmp(td), destino))
        self.assertTrue(proc.waited)


class PartesTests(unittest.TestCase):
    def test_partes_respeitam_utf16(self):
        partes = transcribe._partes('😀' * 3000)
        self.assertEqual(''.join(partes), '😀' * 3000)
        for parte in partes:
            self.assertLessEqual(len(parte.encode('utf-16-le')) // 2, 3900)


class TestFfmpegSeguranca(unittest.IsolatedAsyncioTestCase):
    async def test_sem_magic_oggs_recusa_sem_chamar_ffmpeg(self):
        with tempfile.TemporaryDirectory() as td:
            origem = os.path.join(td, "voz.oga")
            with open(origem, "wb") as f:
                f.write(b"MZ" + b"\x00" * 200)
            destino = os.path.join(td, "voz.wav")
            with patch.object(transcribe.shutil, "which",
                              return_value="/usr/bin/ffmpeg"), \
                    patch.object(asyncio, "create_subprocess_exec",
                                 AsyncMock()) as criar:
                self.assertFalse(await transcribe._converter(origem, destino))
            criar.assert_not_awaited()

    async def test_ogg_truncado_e_inexistente_recusados(self):
        with tempfile.TemporaryDirectory() as td:
            origem = os.path.join(td, "voz.oga")
            with open(origem, "wb") as f:
                f.write(b"OggS")
            self.assertFalse(transcribe._ogg_valido(origem))
            self.assertFalse(transcribe._ogg_valido(os.path.join(td, "nada.oga")))
            self.assertTrue(transcribe._ogg_valido(_ogg_tmp(td)))

    def test_comando_ffmpeg_restrito_com_prlimit(self):
        def which(nome):
            return f"/usr/bin/{nome}"

        with patch.object(transcribe.shutil, "which", side_effect=which):
            comando = transcribe._comando_ffmpeg("/tmp/voz.oga", "/tmp/voz.wav")
        self.assertEqual(comando[0], "/usr/bin/prlimit")
        texto = " ".join(comando)
        self.assertIn("--cpu=", texto)
        self.assertIn("--as=", texto)
        self.assertIn("--fsize=", texto)
        self.assertIn("--nofile=", texto)
        self.assertIn("--core=0", texto)
        i = comando.index("ffmpeg")
        args = comando[i:]
        self.assertIn("-nostdin", args)
        self.assertEqual(args[args.index("-protocol_whitelist") + 1], "file")
        self.assertEqual(args[args.index("-f") + 1], "ogg")
        self.assertLess(args.index("-f"), args.index("-i"))
        self.assertEqual(args[args.index("-map") + 1], "0:a:0")
        self.assertIn("-vn", args)
        self.assertEqual(args[args.index("-threads") + 1],
                         str(transcribe.FFMPEG_THREADS))

    def test_comando_ffmpeg_sem_prlimit_cai_limpo(self):
        def which(nome):
            return None if nome == "prlimit" else "/usr/bin/ffmpeg"

        with patch.object(transcribe.shutil, "which", side_effect=which):
            comando = transcribe._comando_ffmpeg("/tmp/voz.oga", "/tmp/voz.wav")
        self.assertEqual(comando[0], "ffmpeg")
        self.assertNotIn("--cpu=", " ".join(comando))
