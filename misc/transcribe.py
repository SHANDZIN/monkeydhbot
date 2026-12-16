import asyncio
import logging
import os
import shutil
import tempfile
import time

from telegram import Update
from telegram.error import BadRequest, Forbidden
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)
_MODELO = None
_LOCK = asyncio.Lock()
MAX_DURACAO_SEGUNDOS = 300
MAX_TAMANHO_BYTES = 10 * 1024 * 1024
MAX_EM_ANDAMENTO = 4
FFMPEG_TIMEOUT_SEGUNDOS = 60
FFMPEG_THREADS = 2
FFMPEG_CPU_SEGUNDOS = 120
FFMPEG_MEMORIA_BYTES = 2 * 1024 * 1024 * 1024
FFMPEG_ARQUIVOS_ABERTOS = 64
TRANSCRICAO_TIMEOUT_SEGUNDOS = 900
MAX_WAV_BYTES = 16000 * 2 * MAX_DURACAO_SEGUNDOS + 1024 * 1024
MODELO_BACKOFF_BASE_SEGUNDOS = 30
MODELO_BACKOFF_MAX_SEGUNDOS = 300
_em_andamento = 0
_ORFAS = set()
_MODELO_ERRO = None
_MODELO_FALHAS = 0
_MODELO_RETRY_EM = 0.0


def _carregar_modelo():
    global _MODELO, _MODELO_ERRO, _MODELO_FALHAS, _MODELO_RETRY_EM
    if _MODELO is not None:
        return _MODELO
    if _MODELO_ERRO is not None and time.monotonic() < _MODELO_RETRY_EM:
        raise _MODELO_ERRO
    try:
        from faster_whisper import WhisperModel
        _MODELO = WhisperModel("large-v3-turbo", device="cpu", compute_type="int8",
                               cpu_threads=min(4, os.cpu_count() or 4))
    except BaseException as exc:
        _MODELO = None
        _MODELO_ERRO = exc
        _MODELO_FALHAS += 1
        espera = min(MODELO_BACKOFF_MAX_SEGUNDOS,
                     MODELO_BACKOFF_BASE_SEGUNDOS * 2 ** (_MODELO_FALHAS - 1))
        _MODELO_RETRY_EM = time.monotonic() + espera
        raise
    _MODELO_ERRO = None
    _MODELO_FALHAS = 0
    _MODELO_RETRY_EM = 0.0
    return _MODELO


def _transcrever(caminho):
    modelo = _carregar_modelo()
    segmentos, _info = modelo.transcribe(caminho, language="pt")
    textos = []
    for seg in segmentos:
        if getattr(seg, "no_speech_prob", 0.0) > 0.6 and getattr(seg, "avg_logprob", 0.0) < -0.4:
            continue
        textos.append(seg.text)
    return "".join(textos).strip()


def _ogg_valido(origem):
    try:
        if os.path.getsize(origem) > MAX_TAMANHO_BYTES:
            return False
        with open(origem, "rb") as arquivo:
            cabecalho = arquivo.read(27)
    except OSError:
        return False
    return len(cabecalho) == 27 and cabecalho[:4] == b"OggS" and cabecalho[4] == 0


def _comando_ffmpeg(origem, destino):
    comando = []
    prlimit = shutil.which("prlimit")
    if prlimit:
        comando += [prlimit,
                    f"--cpu={FFMPEG_CPU_SEGUNDOS}",
                    f"--as={FFMPEG_MEMORIA_BYTES}",
                    f"--fsize={MAX_WAV_BYTES}",
                    f"--nofile={FFMPEG_ARQUIVOS_ABERTOS}",
                    "--core=0", "--"]
    comando += ["ffmpeg", "-nostdin", "-y", "-protocol_whitelist", "file",
                "-f", "ogg", "-i", origem,
                "-map", "0:a:0", "-vn", "-sn", "-dn",
                "-t", str(MAX_DURACAO_SEGUNDOS),
                "-threads", str(FFMPEG_THREADS),
                "-ar", "16000", "-ac", "1", "-f", "wav", destino]
    return comando


async def _converter(origem, destino):
    if shutil.which("ffmpeg") is None:
        return False
    if not await asyncio.to_thread(_ogg_valido, origem):
        logger.warning("Voz recusada: conteúdo não é OGG válido")
        return False
    processo = await asyncio.create_subprocess_exec(
        *_comando_ffmpeg(origem, destino),
        cwd=os.path.dirname(os.path.abspath(destino)),
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C"},
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(processo.communicate(), timeout=FFMPEG_TIMEOUT_SEGUNDOS)
    except asyncio.TimeoutError:
        if processo.returncode is None:
            try:
                processo.kill()
            except ProcessLookupError:
                pass
        await processo.wait()
        return False
    except BaseException:
        if processo.returncode is None:
            try:
                processo.kill()
            except ProcessLookupError:
                pass
            await processo.wait()
        raise
    if processo.returncode != 0:
        return False
    try:
        return os.path.getsize(destino) <= MAX_WAV_BYTES
    except OSError:
        return False


def _tmp_dir():
    base = (os.environ.get("TMPDIR") or "").strip()
    if base:
        try:
            os.makedirs(base, exist_ok=True)
            return base
        except Exception:
            pass
    return "/tmp"


class _TimeoutOrfao(TimeoutError):
    pass


async def _aguardar_orfa(tarefa, lock, ao_liberar):
    inicio = time.monotonic()
    logger.warning("Transcrição estourou o timeout; thread segue em background "
                   "segurando lock, fila e pasta temporária até terminar")
    try:
        await asyncio.shield(tarefa)
    except Exception:
        logger.warning("Thread de transcrição pós-timeout terminou com erro",
                       exc_info=True)
    finally:
        logger.warning("Thread de transcrição pós-timeout terminou após %.1fs; "
                       "liberando lock, fila e pasta temporária",
                       time.monotonic() - inicio)
        try:
            if ao_liberar is not None:
                ao_liberar()
        except Exception:
            logger.exception("Falha ao liberar recursos da transcrição pós-timeout")
        finally:
            lock.release()


async def _transcrever_com_lock(destino, ao_liberar=None):
    lock = _LOCK
    await lock.acquire()
    transferido = False
    try:
        tarefa = asyncio.ensure_future(asyncio.to_thread(_transcrever, destino))
        cancelado = False
        limite = time.monotonic() + TRANSCRICAO_TIMEOUT_SEGUNDOS
        while True:
            restante = limite - time.monotonic()
            if restante <= 0:
                if tarefa.done():
                    if cancelado:
                        if not tarefa.cancelled():
                            tarefa.exception()
                        raise asyncio.CancelledError
                    return tarefa.result()
                holder = asyncio.ensure_future(
                    _aguardar_orfa(tarefa, lock, ao_liberar))
                _ORFAS.add(holder)
                holder.add_done_callback(_ORFAS.discard)
                transferido = True
                raise _TimeoutOrfao("transcrição demorou demais")
            try:
                resultado = await asyncio.wait_for(asyncio.shield(tarefa), restante)
            except (TimeoutError, asyncio.TimeoutError):
                continue
            except asyncio.CancelledError:
                cancelado = True
                if tarefa.done():
                    if not tarefa.cancelled():
                        tarefa.exception()
                    raise
                continue
            except BaseException:
                if cancelado:
                    raise asyncio.CancelledError from None
                raise
            if cancelado:
                raise asyncio.CancelledError
            return resultado
    finally:
        if not transferido:
            lock.release()


async def _responder(msg, context, texto):
    try:
        await msg.reply_text(texto)
    except Forbidden:
        logger.warning("Sem permissão para responder a transcrição no chat %s",
                       getattr(msg, "chat_id", None))
        return False
    except BadRequest:
        try:
            await context.bot.send_message(chat_id=msg.chat_id, text=texto)
        except (Forbidden, BadRequest):
            logger.warning("Não consegui enviar a transcrição no chat %s",
                           getattr(msg, "chat_id", None))
            return False
    return True


def _partes(texto, limite=3900):
    partes = []
    atual = []
    usados = 0
    for char in texto:
        custo = 2 if ord(char) > 0xFFFF else 1
        if usados + custo > limite and atual:
            partes.append("".join(atual))
            atual = []
            usados = 0
        atual.append(char)
        usados += custo
    if atual:
        partes.append("".join(atual))
    return partes


async def _baixar_com_limite(arquivo, origem):
    tarefa = asyncio.ensure_future(arquivo.download_to_drive(origem))
    while True:
        try:
            await asyncio.wait_for(asyncio.shield(tarefa), 0.05)
            return os.path.getsize(origem) <= MAX_TAMANHO_BYTES
        except (TimeoutError, asyncio.TimeoutError):
            try:
                if os.path.getsize(origem) > MAX_TAMANHO_BYTES:
                    tarefa.cancel()
                    try:
                        await tarefa
                    except BaseException:
                        pass
                    return False
            except OSError:
                pass


async def voice_transcribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _em_andamento
    msg = update.message
    if not msg or not msg.voice:
        return
    duracao = getattr(msg.voice, "duration", None)
    if duracao is not None and duracao > MAX_DURACAO_SEGUNDOS:
        await _responder(msg, context,
                         f"❌ Áudio muito longo para transcrever (máximo de {MAX_DURACAO_SEGUNDOS // 60} minutos).")
        return
    tamanho = getattr(msg.voice, "file_size", None)
    if tamanho is not None and tamanho > MAX_TAMANHO_BYTES:
        await _responder(msg, context,
                         f"❌ Áudio muito grande para transcrever (máximo de {MAX_TAMANHO_BYTES // (1024 * 1024)} MB).")
        return
    if _em_andamento >= MAX_EM_ANDAMENTO:
        await _responder(msg, context, "⏳ Já tem muita transcrição na fila, tente de novo em instantes.")
        return
    _em_andamento += 1
    tmp = tempfile.mkdtemp(prefix="bot-voz-", dir=_tmp_dir())
    transferido = False
    liberado = False

    def finalizar():
        nonlocal liberado
        if liberado:
            return
        liberado = True
        global _em_andamento
        _em_andamento -= 1
        shutil.rmtree(tmp, ignore_errors=True)

    try:
        try:
            origem = os.path.join(tmp, "voz.oga")
            destino = os.path.join(tmp, "voz.wav")
            arquivo = await msg.voice.get_file()
            tamanho_arquivo = getattr(arquivo, "file_size", None)
            if tamanho_arquivo is not None and tamanho_arquivo > MAX_TAMANHO_BYTES:
                await _responder(msg, context,
                                 f"❌ Áudio muito grande para transcrever (máximo de {MAX_TAMANHO_BYTES // (1024 * 1024)} MB).")
                return
            if not await _baixar_com_limite(arquivo, origem):
                await _responder(msg, context,
                                 f"❌ Áudio muito grande para transcrever (máximo de {MAX_TAMANHO_BYTES // (1024 * 1024)} MB).")
                return
            if not await _converter(origem, destino):
                await _responder(msg, context, "❌ Não consegui converter o áudio para transcrever.")
                return
            texto = (await _transcrever_com_lock(destino, ao_liberar=finalizar)).strip()
        except _TimeoutOrfao:
            transferido = True
            logger.exception("Falha ao transcrever voz")
            try:
                await _responder(msg, context, "❌ Falha ao transcrever esse áudio.")
            except Exception:
                pass
            return
        except ImportError:
            logger.warning("faster-whisper não instalado; transcrição indisponível")
            await _responder(msg, context, "⚠️ Transcrição indisponível: faster-whisper não instalado. Atualize o bot.")
            return
        except Exception:
            logger.exception("Falha ao transcrever voz")
            try:
                await _responder(msg, context, "❌ Falha ao transcrever esse áudio.")
            except Exception:
                pass
            return
        if not texto:
            await _responder(msg, context, "❌ Não consegui identificar fala nesse áudio.")
            return
        primeiro = True
        for parte in _partes(texto):
            try:
                if primeiro:
                    enviado = await _responder(msg, context, f"📝 {parte}")
                    primeiro = False
                else:
                    await context.bot.send_message(chat_id=msg.chat_id, text=parte)
                    enviado = True
            except Exception:
                logger.exception("Falha ao enviar parte da transcrição")
                break
            if not enviado:
                break
    finally:
        if not transferido:
            finalizar()
