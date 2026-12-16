"""Logs locais com rotação e relatórios privados para o dono do bot."""
import asyncio
import io
import json
import logging
import os
import platform
import re
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

from telegram.error import Forbidden, RetryAfter, TelegramError

logger = logging.getLogger(__name__)
MAX_RECORD = 16_000
MAX_REPORT = 512_000
LOG_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 2


_SECRET_KEY_RE = re.compile(r"(TOKEN|PASSWORD|PASSWD|SECRET|API_KEY|API_HASH|PRIVATE_KEY)$", re.I)
_REDACT_RES = (
    (re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{20,}"), "[TOKEN REMOVIDO]"),
    (re.compile(r"""(?im)^.*(?:authorization|proxy-authorization|set-cookie|cookie|password|secret|(?:access_|refresh_|bot_)?token|api[_-]?(?:key|hash))['"]?\s*[:=].*$"""),
     "[CREDENCIAL REMOVIDA]"),
    (re.compile(r"(?m)^[^\n]*(?:\t|\\t)(?:TRUE|FALSE)(?:\t|\\t)[^\n]*$"), "[COOKIE REMOVIDO]"),
    (re.compile(r"(?i)((?:[?&]|\b)(?:key|api_key|api_hash|token|access_token|refresh_token|password|"
                r"secret|signature|sig|credential|auth|x-amz-[\w-]+)=)[^&\s'\"<>]+"), r"\1[REMOVIDO]"),
    (re.compile(r"(https?://)[^/\s@]+:[^/\s@]+@"), r"\1[REMOVIDO]@"),
)
_secrets_cache = (None, ())


def _env_secrets():
    global _secrets_cache
    fingerprint = tuple(sorted(
        (key, value) for key, value in os.environ.items() if _SECRET_KEY_RE.search(key)))
    if _secrets_cache[0] != fingerprint:
        secrets = {value.strip().strip("'\"") for _key, value in fingerprint
                   if len(value.strip().strip("'\"")) >= 6}
        _secrets_cache = (fingerprint, tuple(sorted(secrets, key=len, reverse=True)))
    return _secrets_cache[1]


def redact(text):
    text = str(text)
    for secret in _env_secrets():
        text = text.replace(secret, "[REMOVIDO]").replace(quote(secret, safe=""), "[REMOVIDO]")
    for pattern, replacement in _REDACT_RES:
        text = pattern.sub(replacement, text)
    return text


class SafeFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record):
        text = redact(super().format(record))
        if len(text) > MAX_RECORD:
            text = text[:MAX_RECORD] + "\n[registro truncado]"
        return text


class ConsoleCapture(io.TextIOBase):
    """Converte prints completos em logs; buffers isolados por thread."""
    def __init__(self, name, level, original):
        self.logger = logging.getLogger(name)
        self.level = level
        self.original = original
        self.local = threading.local()

    @property
    def encoding(self):
        return getattr(self.original, "encoding", "utf-8")

    def writable(self):
        return True

    def isatty(self):
        return False

    def write(self, text):
        if not text:
            return 0
        pending = getattr(self.local, "pending", "") + text
        parts = pending.replace("\r", "\n").split("\n")
        self.local.pending = parts.pop()[:MAX_RECORD * 4]
        for line in parts:
            if line.strip():
                self.logger.log(self.level, "%s", line)
        return len(text)

    def flush(self):
        pending = getattr(self.local, "pending", "")
        self.local.pending = ""
        if pending.strip():
            self.logger.log(self.level, "%s", pending)


class ErrorCollector(logging.Handler):
    def __init__(self, service):
        super().__init__(logging.INFO)
        self.service = service

    def handleError(self, record):
        try:
            self.service.record_error(
                "Falha ao coletar o log: " + redact(sys.exc_info()[1]))
        except Exception:
            pass

    def emit(self, record):
        try:
            text = self.format(record)
        except Exception:
            self.handleError(record)
            return
        with self.service.lock:
            self.service.recent.append(text)
        # Uma falha no envio do relatório nunca deve produzir outro relatório.
        if record.levelno < logging.ERROR or record.name == __name__ or getattr(record, "no_alert", False):
            return
        self.service.record_error(text)


class SafeRotatingFileHandler(RotatingFileHandler):
    def __init__(self, *args, service, **kwargs):
        self.service = service
        self.warned = False
        super().__init__(*args, **kwargs)

    def handleError(self, record):
        # O handler padrão escreve no stderr, que capturamos: isso causaria recursão.
        if not self.warned:
            self.warned = True
            self.service.record_error(
                "Falha ao gravar o log local. Verifique espaço e permissões: "
                + redact(sys.exc_info()[1]))


class SafeStreamHandler(logging.StreamHandler):
    def handleError(self, record):
        # Terminal fechado não deve recursar pelo stderr capturado; arquivo e memória continuam.
        pass


def _categoria_erro(text):
    low = str(text or "").lower()
    if "instagram" in low and any(t in low for t in (
            "empty", "login", "rate-limit", "seguidores", "private", "restrito", "restricted")):
        return "instagram sem acesso"
    if "private video" in low or "video unavailable" in low:
        return "vídeo privado/indisponível"
    if re.search(r"\b(age[- ]restricted|confirm your age|age verification|"
                 r"restrição de idade|idade mínima)\b", low):
        return "restrição de idade"
    if any(t in low for t in ("sign in", "not a bot", "cookies", "login", "no video found",
                              "authentication", "autenticação")):
        return "falta de cookies/login"
    if "private" in low or "restrito" in low or "restricted" in low or "não liberou" in low or "não acessível" in low:
        return "post privado/restrito"
    if "timeout" in low or "timed out" in low or "connection" in low or "network" in low or "falha de conexão" in low:
        return "falha de rede"
    return "outro erro"


def _legenda_erros(errors, count):
    contagem = {}
    for texto in errors:
        categoria = _categoria_erro(texto)
        contagem[categoria] = contagem.get(categoria, 0) + 1
    partes = [categoria if qtd == 1 else f"{categoria} ({qtd})"
              for categoria, qtd in sorted(contagem.items(), key=lambda item: -item[1])]
    legenda = "⚠️ erro"
    if partes:
        legenda += ": " + ", ".join(partes)
    return legenda + "\nDiagnóstico em anexo."


_servico_ativo = None


def _registrar_servico(service):
    global _servico_ativo
    _servico_ativo = service


def flush_pendentes():
    if _servico_ativo is not None:
        _servico_ativo.flush_estado()


class Diagnostics:
    def __init__(self, directory, owner=0, alerts=True, interval=300, revision="desconhecida"):
        self.directory = Path(directory)
        self.owner = owner if owner > 0 else 0
        self.alerts = alerts
        self.interval = max(30, interval)
        self.revision = revision
        self.started = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.pending = deque(maxlen=20)
        self.recent = deque(maxlen=400)
        self.pending_count = 0
        self.daily_counts = {}
        self.lock = threading.RLock()
        self.loop = None
        self.event = None
        self.task = None
        self.send_lock = asyncio.Lock()
        self.next_alert = 0.0
        self.next_manual = 0.0
        self.handlers = []
        self.original_streams = None
        self.original_root_level = None
        self.original_levels = {}
        self.bot = None
        self._state_path = self.directory / "pendentes.json"
        self._state_dirty = False
        self._state_saved_at = 0.0
        self._carregar_estado()
        _registrar_servico(self)

    def _carregar_estado(self):
        try:
            dados = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(dados, dict):
            return
        pendentes = dados.get("pending")
        if isinstance(pendentes, list):
            textos = [str(t) for t in pendentes if isinstance(t, str)]
            self.pending.extend(textos[-20:])
            self.pending_count = max(len(textos), int(dados.get("pending_count") or 0))
        contadores = dados.get("daily_counts")
        if isinstance(contadores, dict):
            self.daily_counts = {str(k): int(v) for k, v in contadores.items()
                                 if isinstance(v, int) and v > 0}

    def _salvar_estado(self, forcar=False):
        agora = time.monotonic()
        if not forcar and agora - self._state_saved_at < 1.0:
            self._state_dirty = True
            return
        with self.lock:
            dados = {
                "pending": [str(t)[:4000] for t in self.pending],
                "pending_count": self.pending_count,
                "daily_counts": dict(self.daily_counts),
            }
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporario = self._state_path.with_suffix(".tmp")
            temporario.write_text(json.dumps(dados, ensure_ascii=False), encoding="utf-8")
            os.replace(temporario, self._state_path)
        except OSError:
            self._state_dirty = True
            return
        self._state_dirty = False
        self._state_saved_at = agora

    def flush_estado(self):
        self._salvar_estado(forcar=True)

    def install(self, capture=True, console=None):
        formatter = SafeFormatter(
            "%(asctime)s UTC | %(levelname)s | %(name)s:%(lineno)d | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S")
        file_handler = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                self.directory.chmod(0o700)
            except OSError:
                pass
            file_handler = SafeRotatingFileHandler(
                self.directory / "bot.log", maxBytes=LOG_BYTES, backupCount=LOG_BACKUPS,
                encoding="utf-8", errors="replace", service=self)
        except OSError as error:
            self.record_error("Log em disco indisponível; usando memória: " + redact(error))
        console_handler = SafeStreamHandler(console if console is not None else sys.stderr)
        collector = ErrorCollector(self)
        root = logging.getLogger()
        self.original_root_level = root.level
        root.setLevel(logging.INFO)
        for handler in (file_handler, console_handler, collector):
            if handler is None:
                continue
            handler.setFormatter(formatter)
            root.addHandler(handler)
            self.handlers.append(handler)
        for name in ("httpx", "httpcore"):
            target = logging.getLogger(name)
            self.original_levels[name] = target.level
            target.setLevel(logging.WARNING)
        if capture:
            self.original_streams = (sys.stdout, sys.stderr)
            sys.stdout = ConsoleCapture("console.stdout", logging.INFO, sys.stdout)
            sys.stderr = ConsoleCapture("console.stderr", logging.WARNING, sys.stderr)
        return self

    def record_error(self, text):
        if not self.alerts or not self.owner:
            return
        with self.lock:
            self.pending.append(text)
            self.pending_count += 1
            categoria = _categoria_erro(text)
            self.daily_counts[categoria] = self.daily_counts.get(categoria, 0) + 1
        self._salvar_estado()
        if self.loop is not None and self.event is not None:
            try:
                self.loop.call_soon_threadsafe(self.event.set)
            except RuntimeError:
                pass  # Loop já encerrado; o erro permanece no arquivo local.

    def daily_summary(self, clear=True):
        with self.lock:
            counts = dict(self.daily_counts)
            if clear:
                self.daily_counts.clear()
        if clear:
            self._salvar_estado(forcar=True)
        total = sum(counts.values())
        if total == 0:
            return "📊 Resumo diário de erros\n\n✅ Nenhum erro registrado desde o último resumo."
        linhas = ["📊 Resumo diário de erros", ""]
        for categoria, qtd in sorted(counts.items(), key=lambda item: -item[1]):
            linhas.append(f"• {categoria}: {qtd}")
        linhas.append("")
        linhas.append(f"Total: {total} erro(s). Relatórios detalhados já foram enviados no privado em tempo real.")
        return "\n".join(linhas)

    def reset_daily_counts(self):
        with self.lock:
            self.daily_counts.clear()
        self._salvar_estado(forcar=True)

    def start(self, bot):
        if self.task is not None:
            return
        self.bot = bot
        if not self.alerts or not self.owner:
            return
        self.loop = asyncio.get_running_loop()
        self.event = asyncio.Event()
        with self.lock:
            if self.pending_count:
                self.event.set()
        # Não usar Application.create_task: post_stop precisa conseguir cancelar esta tarefa.
        self.task = asyncio.create_task(self._report_loop(), name="private-error-reports")

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.bot is not None and self.alerts and self.owner:
            with self.lock:
                count = self.pending_count
                errors = tuple(self.pending)
            if count:
                try:
                    await asyncio.wait_for(
                        self.send_report(self.bot, errors=errors, count=count), timeout=15)
                except Exception:
                    pass
                else:
                    with self.lock:
                        enviados_ids = {id(e) for e in errors}
                        restantes = [e for e in self.pending if id(e) not in enviados_ids]
                        self.pending.clear()
                        self.pending.extend(restantes)
                        self.pending_count = max(0, self.pending_count - count)
                    self._salvar_estado(forcar=True)
        self.loop = None
        self.event = None

    def close(self):
        if self.original_streams:
            sys.stdout.flush()
            sys.stderr.flush()
            sys.stdout, sys.stderr = self.original_streams
            self.original_streams = None
        root = logging.getLogger()
        for handler in self.handlers:
            root.removeHandler(handler)
            handler.close()
        self.handlers.clear()
        for name, level in self.original_levels.items():
            logging.getLogger(name).setLevel(level)
        if self.original_root_level is not None:
            root.setLevel(self.original_root_level)

    def report(self, lines=300, errors=(), count=0):
        tail = deque(maxlen=lines)
        for suffix in (".2", ".1", ""):
            try:
                with (self.directory / f"bot.log{suffix}").open(encoding="utf-8", errors="replace") as source:
                    for line in source:
                        tail.append(line.rstrip("\n"))
            except OSError:
                continue
        disk_failed = any(isinstance(h, SafeRotatingFileHandler) and h.warned for h in self.handlers)
        if not tail or disk_failed:
            existentes = set(tail)
            with self.lock:
                for entry in self.recent:
                    for linha in entry.splitlines():
                        if linha not in existentes:
                            tail.append(linha)
                            existentes.add(linha)
        heading = (
            "MonkeyDhBot — diagnóstico\n"
            f"Gerado: {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n"
            f"Início do processo: {self.started}\n"
            f"Revisão do código: {self.revision}\n"
            f"Python: {platform.python_version()} | Sistema: {platform.system()} {platform.machine()}\n"
        )
        if count:
            heading += f"Erros agrupados: {count} (até 20 registros completos abaixo)\n\n"
            heading += "\n\n".join(errors) + "\n"
        body = heading + f"\n--- Últimas {lines} linhas ---\n" + "\n".join(tail)
        raw = redact(body).encode("utf-8")
        if len(raw) > MAX_REPORT:
            # Preserva metadados/erros e o fim do contexto mais recente.
            head = redact(heading).encode("utf-8")[:MAX_REPORT // 2]
            end = raw[-(MAX_REPORT - len(head) - 100):]
            raw = head + b"\n[contexto intermediario truncado]\n" + end
        return raw.decode("utf-8", errors="replace").encode("utf-8")

    async def send_report(self, bot, lines=300, errors=(), count=0):
        if not self.owner:
            raise ValueError("OWNER_ID não configurado")
        async with self.send_lock:
            content = await asyncio.to_thread(self.report, lines, errors, count)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            await bot.send_document(
                chat_id=self.owner, document=io.BytesIO(content),
                filename=f"monkeydhbot-{'erro' if count else 'logs'}-{stamp}.txt",
                caption=(_legenda_erros(errors, count)
                         if count else "📋 Logs recentes do bot."),
                read_timeout=30, write_timeout=30, connect_timeout=10)

    async def _report_loop(self):
        while True:
            await self.event.wait()
            await asyncio.sleep(max(2.0, self.next_alert - time.monotonic()))
            self.event.clear()
            with self.lock:
                count = self.pending_count
                errors = tuple(self.pending)
                self.pending.clear()
                self.pending_count = 0
            if not count:
                continue
            try:
                await self.send_report(self.bot, errors=errors, count=count)
            except BaseException as error:
                with self.lock:
                    current = tuple(self.pending)
                    self.pending.clear()
                    self.pending.extend((*errors, *current))
                    self.pending_count += count
                self._salvar_estado(forcar=True)
                if isinstance(error, asyncio.CancelledError):
                    raise
                delay = self.interval
                if isinstance(error, RetryAfter):
                    value = error.retry_after
                    delay = max(delay, value.total_seconds() if hasattr(value, "total_seconds") else value)
                self.next_alert = time.monotonic() + delay + 1
                logger.warning("Não foi possível entregar o relatório privado: %s", error)
                self.event.set()
            else:
                self._salvar_estado(forcar=True)
                self.next_alert = time.monotonic() + self.interval
            with self.lock:
                if self.pending_count:
                    self.event.set()


def configure_logging(base_dir):
    owner = 0
    for nome in ("OWNER_ID", "ADMIN_ID"):
        bruto = (os.getenv(nome) or "").strip().strip("'\"")
        if not bruto:
            continue
        try:
            owner = int(bruto)
        except ValueError:
            logging.getLogger(__name__).warning(
                "%s inválido no .env (não é número); ignorando essa variável.", nome)
            continue
        if owner > 0:
            break
        logging.getLogger(__name__).warning(
            "%s inválido no .env (não é positivo); ignorando essa variável.", nome)
        owner = 0
    try:
        interval = int(os.getenv("LOG_ERROR_INTERVAL", "300"))
    except ValueError:
        interval = 300
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=base_dir,
            capture_output=True, text=True, timeout=2, check=True)
        revision = result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        revision = "desconhecida"
    return Diagnostics(
        Path(base_dir) / "logs", owner=owner,
        alerts=os.getenv("LOG_ERROR_ALERTS", "true").strip().lower()
        in ("true", "1", "yes", "on", "sim", "s"),
        interval=interval, revision=revision).install()


def update_context(update):
    """Apenas identificadores: não inclui mensagens, documentos ou dados de cookies."""
    if update is None:
        return "sem update"
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    kind = "callback" if getattr(update, "callback_query", None) else "mensagem"
    return (f"tipo={kind} update={getattr(update, 'update_id', None)} "
            f"chat={getattr(chat, 'id', None)} user={getattr(user, 'id', None)}")


async def cmd_logs(update, context):
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return
    service = context.application.bot_data.get("_diagnostics")
    if service is None or not service.owner or user.id != service.owner:
        await message.reply_text("🔒 Somente o dono pode consultar os logs.")
        return
    try:
        lines = int(context.args[0]) if context.args else 300
        if len(context.args) > 1 or not 1 <= lines <= 2000:
            raise ValueError
    except ValueError:
        await message.reply_text("Use /logs ou /logs 500 (de 1 a 2000 linhas).")
        return
    now = time.monotonic()
    if now < service.next_manual:
        await message.reply_text("⏳ Aguarde alguns segundos antes de pedir outro arquivo.")
        return
    service.next_manual = now + 30
    try:
        await service.send_report(context.bot, lines=lines)
    except Forbidden as error:
        service.next_manual = 0
        logger.warning("Falha ao enviar /logs ao dono: %s", error)
        await message.reply_text(
            "Não consegui enviar o arquivo no privado. Abra o privado do bot, envie /start e tente novamente.")
    except RetryAfter as error:
        delay = error.retry_after
        seconds = delay.total_seconds() if hasattr(delay, "total_seconds") else delay
        service.next_manual = time.monotonic() + float(seconds) + 1
        logger.warning("Telegram solicitou pausa no envio de /logs: %s", error)
        await message.reply_text("⏳ Telegram pediu uma pausa. Tente /logs novamente mais tarde.")
    except TelegramError as error:
        service.next_manual = 0
        logger.warning("Falha ao enviar /logs ao dono: %s", error)
        await message.reply_text(
            "Não consegui enviar os logs agora. Confira se já enviou /start no privado e tente novamente.")
    else:
        if update.effective_chat.id != service.owner:
            await message.reply_text("📋 Enviei os logs no seu privado.")
