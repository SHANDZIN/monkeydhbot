import httpx
import os
import re
import time
import logging
import asyncio
import threading
from contextlib import contextmanager
from telegram import Update
from telegram.ext import ContextTypes

BASE_UTILS = os.path.dirname(os.path.abspath(__file__))


def versao_bot():
    try:
        with open(os.path.join(BASE_UTILS, "VERSION"), encoding="utf-8") as f:
            v = f.read().strip().lstrip("Vv")
        if not re.fullmatch(r"\d+\.\d+\.\d+", v):
            return None
        return v
    except OSError:
        return None


logger = logging.getLogger(__name__)

RESTORE_MAX_SEGUNDOS = 1800
_restore_ativo = False
_restore_desde = 0.0
_restore_cond = threading.Condition()
_restore_leitores = 0
_restore_escritor_ativo = False
_restore_escritores_esperando = 0


def _restore_expirado():
    global _restore_ativo, _restore_desde
    if _restore_ativo and _restore_desde and \
            time.monotonic() - _restore_desde > RESTORE_MAX_SEGUNDOS:
        logger.warning("Restore passou de %ss; liberando o bloqueio de escritores",
                       RESTORE_MAX_SEGUNDOS)
        _restore_ativo = False
        _restore_desde = 0.0
    return _restore_ativo


def marcar_restore(ativo):
    global _restore_ativo, _restore_desde
    global _restore_escritor_ativo, _restore_escritores_esperando
    with _restore_cond:
        _restore_escritores_esperando += 1
        try:
            while _restore_leitores > 0 or _restore_escritor_ativo:
                _restore_cond.wait()
        finally:
            _restore_escritores_esperando -= 1
        _restore_escritor_ativo = True
        try:
            _restore_expirado()
            if ativo and not _restore_ativo:
                _restore_desde = time.monotonic()
            _restore_ativo = bool(ativo)
            if not ativo:
                _restore_desde = 0.0
        finally:
            _restore_escritor_ativo = False
            _restore_cond.notify_all()


@contextmanager
def escrita_autorizada():
    global _restore_leitores
    with _restore_cond:
        while _restore_escritor_ativo or _restore_escritores_esperando > 0:
            _restore_cond.wait()
        _restore_leitores += 1
        autorizado = not _restore_expirado()
    try:
        yield autorizado
    finally:
        with _restore_cond:
            _restore_leitores -= 1
            if _restore_leitores == 0:
                _restore_cond.notify_all()


def restore_ativo():
    with _restore_cond:
        return _restore_expirado()


_owner_invalid_warned = set()


def owner_id():
    for nome in ("OWNER_ID", "ADMIN_ID"):
        bruto = (os.getenv(nome) or "").strip().strip("'\"")
        if not bruto:
            continue
        try:
            valor = int(bruto)
        except ValueError:
            if nome not in _owner_invalid_warned:
                _owner_invalid_warned.add(nome)
                logger.warning("%s inválido no .env (não é número); ignorando essa variável.", nome)
            continue
        if valor > 0:
            return valor
        if nome not in _owner_invalid_warned:
            _owner_invalid_warned.add(nome)
            logger.warning("%s inválido no .env (não é positivo); ignorando essa variável.", nome)
    return 0


def _dono(uid):
    oid = owner_id()
    return bool(oid) and oid == uid


def _curto(cpu_model):
    nome = cpu_model or ""
    for p in ("AMD ", "Intel(R) Core(TM) ", "Intel(R) ", "Intel "):
        if nome.startswith(p):
            nome = nome[len(p):]
            break
    nome = re.sub(r"\s+\d+-Core Processor", "", nome)
    nome = re.sub(r"\s+Processor$", "", nome)
    nome = re.sub(r"\s+", " ", nome.split("@")[0]).strip()

    return nome or cpu_model


_speed_busy = False


async def cmd_speed(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _speed_busy
    if not update.effective_user or not _dono(update.effective_user.id):
        return
    if _speed_busy:
        await update.message.reply_text("⏳ Já há uma medição em andamento.")
        return
    _speed_busy = True
    status = None
    try:
        status = await update.message.reply_text("📏 Medindo (6 fluxos)...")
        import time as _t
        import asyncio as _aio

        async def _baixa(client, url):
            n = 0
            async with client.stream("GET", url) as r:
                r.raise_for_status()
                async for ch in r.aiter_bytes(262144):
                    n += len(ch)
            return n

        async def measure(client, url):
            tasks = [asyncio.create_task(_baixa(client, url)) for _ in range(6)]
            try:
                return await _aio.wait_for(_aio.gather(*tasks), timeout=60)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await _aio.gather(*tasks, return_exceptions=True)

        async with httpx.AsyncClient(timeout=180, limits=httpx.Limits(max_connections=10)) as client:
            await client.get("https://www.google.com/generate_204", timeout=10)
            p0 = _t.time()
            await client.get("https://www.google.com/generate_204", timeout=10)
            ping = (_t.time() - p0) * 1000
            t1 = _t.time()
            try:
                res = await measure(client, 'https://cachefly.cachefly.net/100mb.test')
            except Exception:
                t1 = _t.time()
                res = await measure(client, 'https://speed.cloudflare.com/__down?bytes=50000000')
            mbps = sum(res) * 8 / max(_t.time() - t1, 0.01) / 1e6
        await status.edit_text(f"🚀 Servidor\n\n⬇️ {mbps:.0f} Mbps\n📶 {ping:.0f} ms", parse_mode='Markdown')
    except Exception:
        if status is not None:
            try:
                await status.edit_text("❌ Não consegui medir agora.")
            except Exception:
                pass
    finally:
        _speed_busy = False


async def cmd_specs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or not _dono(update.effective_user.id):
        return
    try:
        text = await asyncio.to_thread(_specs_text)
    except Exception:
        await update.message.reply_text("❌ Não consegui ler o hardware.")
    else:
        await update.message.reply_text(text)


def _specs_text():
    import shutil
    import platform
    cpu_model = platform.machine()
    nucleos = threads = 0
    arm_model = ""
    try:
        with open('/proc/cpuinfo') as f:
            for line in f:
                if line.startswith(('model name', 'Hardware', 'Processor')) and cpu_model == platform.machine():
                    cpu_model = line.split(':', 1)[1].strip()
                elif line.startswith('Model') and not arm_model:

                    arm_model = line.split(':', 1)[1].strip()
                elif line.startswith('cpu cores') and not nucleos:
                    nucleos = int(line.split(':')[1])
                elif line.startswith('siblings') and not threads:
                    threads = int(line.split(':')[1])
    except Exception:
        pass


    if cpu_model in ("aarch64", "arm64", "ARM"):
        try:
            import subprocess as _sp
            r = _sp.run(['lscpu'], capture_output=True, text=True, timeout=5)
            for ln in (r.stdout or "").splitlines():
                if ln.strip().startswith(("Model name:", "Model:")):
                    cpu_model = ln.split(":", 1)[1].strip()
                    break
            else:
                if arm_model:
                    cpu_model = arm_model
                else:
                    cpu_model = "ARM"
        except Exception:
            cpu_model = arm_model or "ARM"
    n_log = os.cpu_count() or 0
    if nucleos and threads and threads != nucleos:
        cpu_linha = f"{_curto(cpu_model)} ({nucleos}/{threads})"
    elif nucleos:
        cpu_linha = f"{_curto(cpu_model)} ({nucleos})"
    else:
        cpu_linha = f"{_curto(cpu_model)} ({n_log})"
    mem_t = mem_f = 0
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith('MemTotal:'):
                    mem_t = int(line.split()[1]) // 1024
                elif line.startswith('MemAvailable:'):
                    mem_f = int(line.split()[1]) // 1024
    except Exception:
        pass
    up = ''
    try:
        with open('/proc/uptime') as f:
            s = int(float(f.read().split()[0]))
            up = f"{s // 86400}d {s % 86400 // 3600}h"
    except Exception:
        pass
    du = shutil.disk_usage(os.path.expanduser("~"))
    free_gb = du.free / (1024**3)
    disco_txt = f"{free_gb:.1f} GB livres" if free_gb < 10 else f"{free_gb:.0f} GB livres"
    return (
        "🖥️ Máquina\n\n"
        f"💻 CPU:  {cpu_linha}\n"
        + (f"🧠 RAM:  {(mem_t - mem_f) / 1024:.1f}/{mem_t / 1024:.1f} GB em uso\n" if mem_t else "")
        + f"💾 DISCO: {disco_txt}\n"
        + (f"⏱️ TEMPO ATIVO: {up}" if up else ""))
