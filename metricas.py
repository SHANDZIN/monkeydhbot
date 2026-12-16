import asyncio
import math
import re
import threading
import time

from utils import owner_id

BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0,
           10.0, 30.0, 60.0, 120.0, 300.0)
MAX_ROTULOS = 128
_ROTULO_OK = re.compile(r"^[a-z0-9_][a-z0-9_.:-]{0,63}$")
_ETAPAS_MIDIA = ("fila_espera", "tmpfs_espera", "extracao", "download",
                 "conversao", "upload")

_lock = threading.Lock()
_histogramas = {}
_contadores = {}
_desde = time.monotonic()


def _valido(nome):
    return isinstance(nome, str) and bool(_ROTULO_OK.match(nome))


def registrar(nome, segundos):
    if not _valido(nome):
        return
    try:
        valor = float(segundos)
    except (TypeError, ValueError):
        return
    if not math.isfinite(valor) or valor < 0:
        return
    with _lock:
        hist = _histogramas.get(nome)
        if hist is None:
            if len(_histogramas) >= MAX_ROTULOS:
                return
            hist = {"buckets": [0] * (len(BUCKETS) + 1), "n": 0,
                    "soma": 0.0, "max": 0.0}
            _histogramas[nome] = hist
        for i, limite in enumerate(BUCKETS):
            if valor <= limite:
                hist["buckets"][i] += 1
                break
        else:
            hist["buckets"][-1] += 1
        hist["n"] += 1
        hist["soma"] += valor
        if valor > hist["max"]:
            hist["max"] = valor


def contar(nome, quantidade=1):
    if not _valido(nome):
        return
    with _lock:
        if nome not in _contadores and len(_contadores) >= MAX_ROTULOS:
            return
        _contadores[nome] = _contadores.get(nome, 0) + quantidade


def _percentil(hist, pct):
    if not hist["n"]:
        return 0.0
    alvo = max(1, math.ceil(pct / 100 * hist["n"]))
    acumulado = 0
    for i, qtd in enumerate(hist["buckets"]):
        acumulado += qtd
        if acumulado >= alvo:
            return BUCKETS[i] if i < len(BUCKETS) else hist["max"]
    return hist["max"]


def percentis(nome):
    with _lock:
        hist = _histogramas.get(nome)
        if hist is None or not hist["n"]:
            return None
        copia = {"buckets": list(hist["buckets"]), "n": hist["n"],
                 "soma": hist["soma"], "max": hist["max"]}
    return {
        "n": copia["n"],
        "media": copia["soma"] / copia["n"],
        "p50": _percentil(copia, 50),
        "p95": _percentil(copia, 95),
        "p99": _percentil(copia, 99),
        "max": copia["max"],
    }


def reset():
    global _desde
    with _lock:
        _histogramas.clear()
        _contadores.clear()
        _desde = time.monotonic()


def _fmt(segundos):
    if segundos < 1:
        return f"{segundos * 1000:.0f}ms"
    if segundos < 60:
        return f"{segundos:.1f}s"
    return f"{segundos / 60:.1f}min"


def _linha(nome, stats):
    return (f"{nome} n={stats['n']} p50={_fmt(stats['p50'])} "
            f"p95={_fmt(stats['p95'])} p99={_fmt(stats['p99'])} "
            f"max={_fmt(stats['max'])} media={_fmt(stats['media'])}")


def snapshot():
    with _lock:
        nomes = sorted(_histogramas)
        contadores = dict(sorted(_contadores.items()))
        desde = _desde
    stats = {nome: percentis(nome) for nome in nomes}
    linhas = [f"📊 Perf (janela de {_fmt(time.monotonic() - desde)})"]
    secoes = (
        ("Event loop", [n for n in nomes if n == "loop_atraso"]),
        ("Handlers", [n for n in nomes if n.startswith("handler_")]),
        ("Fila e mídia", [n for n in _ETAPAS_MIDIA if n in stats]),
    )
    exibidos = set()
    for titulo, secao in secoes:
        presentes = [n for n in secao if stats.get(n)]
        if not presentes:
            continue
        linhas.append(f"\n{titulo}:")
        for nome in presentes:
            linhas.append(_linha(nome, stats[nome]))
            exibidos.add(nome)
    outros = [n for n in nomes if n not in exibidos and stats.get(n)]
    if outros:
        linhas.append("\nOutros:")
        linhas.extend(_linha(nome, stats[nome]) for nome in outros)
    if contadores:
        linhas.append("\nContadores:")
        linhas.extend(f"{nome}={qtd}" for nome, qtd in contadores.items())
    if len(linhas) == 1:
        linhas.append("Sem amostras ainda.")
    texto = "\n".join(linhas)
    if len(texto) > 3900:
        texto = texto[:3900].rsplit("\n", 1)[0] + "\n… (truncado)"
    return texto


async def monitor_loop(intervalo=1.0):
    proximo = time.monotonic() + intervalo
    while True:
        await asyncio.sleep(max(0.0, proximo - time.monotonic()))
        agora = time.monotonic()
        registrar("loop_atraso", max(0.0, agora - proximo))
        proximo += intervalo
        if proximo <= agora:
            proximo = agora + intervalo


async def cmd_perf(update, context):
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return
    oid = owner_id()
    if not oid or user.id != oid:
        await message.reply_text("🔒 Somente o dono pode consultar o desempenho.")
        return
    args = getattr(context, "args", None) or []
    if args == ["reset"]:
        reset()
        await message.reply_text("📊 Métricas zeradas.")
        return
    if args:
        await message.reply_text("Use /perf ou /perf reset.")
        return
    await message.reply_text(snapshot())
