"""Câmbio e cripto com fonte e horário próprios, sem trocar USD por USDT."""
import asyncio
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)
BRASILIA = ZoneInfo("America/Sao_Paulo")
CACHE_TTL = 60
_CACHE = {"ts": 0.0, "consulta": None, "valores": {}, "salvos": set()}
_LOCK = asyncio.Lock()
_MOEDAS = (("USD", "🇺🇸 Dólar"), ("EUR", "🇪🇺 Euro"), ("BTC", "₿ BTC"), ("ETH", "Ξ ETH"))


@dataclass(frozen=True)
class Cotacao:
    valor: float
    variacao: float | None
    horario: datetime
    fonte: str
    referencia: str = ""


def _agora():
    return datetime.now(BRASILIA)


def _numero(value, *, positivo=False):
    number = float(value)
    if not math.isfinite(number) or positivo and number <= 0:
        raise ValueError("Valor de cotação inválido")
    return number


def _variacao(value):
    try:
        return _numero(value)
    except (ValueError, TypeError):
        return None


async def _cambio(client):
    response = await client.get("https://economia.awesomeapi.com.br/json/last/USD-BRL,EUR-BRL")
    response.raise_for_status()
    data = response.json()
    out = {}
    for moeda in ("USD", "EUR"):
        item = data.get(moeda + "BRL") or {}
        try:
            if item.get("code") != moeda or item.get("codein") != "BRL":
                continue
            out[moeda] = Cotacao(
                _numero(item["ask"], positivo=True), _variacao(item.get("pctChange")),
                datetime.fromtimestamp(_numero(item["timestamp"], positivo=True), BRASILIA),
                "AwesomeAPI")
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
    return out


async def _cripto(client):
    response = await client.get(
        "https://api.binance.com/api/v3/ticker/24hr",
        params={"symbols": '["BTCBRL","ETHBRL"]'})
    response.raise_for_status()
    data = response.json()
    out = {}
    for item in data:
        if not isinstance(item, dict) or item.get("symbol") not in ("BTCBRL", "ETHBRL"):
            continue
        try:
            out[item["symbol"][:-3]] = Cotacao(
                _numero(item["lastPrice"], positivo=True), _variacao(item.get("priceChangePercent")),
                datetime.fromtimestamp(_numero(item["closeTime"], positivo=True) / 1000, BRASILIA),
                "Binance", "24h")
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
    return out


async def _ptax(client, moeda, agora):
    """Uma consulta por moeda, incluindo feriados e o fechamento anterior."""
    response = await client.get(
        "https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
        "CotacaoMoedaPeriodo(moeda=@moeda,dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)",
        params={"@moeda": f"'{moeda}'",
                "@dataInicial": (agora - timedelta(days=14)).strftime("'%m-%d-%Y'"),
                "@dataFinalCotacao": agora.strftime("'%m-%d-%Y'"), "$top": 100, "$format": "json"})
    response.raise_for_status()
    days = {}
    for item in response.json().get("value") or []:
        try:
            stamp = datetime.fromisoformat(item["dataHoraCotacao"]).replace(tzinfo=BRASILIA)
            price = _numero(item["cotacaoVenda"], positivo=True)
            if stamp > agora:
                continue
            days.setdefault(stamp.date(), []).append(
                (stamp, price, item.get("tipoBoletim") == "Fechamento"))
        except (KeyError, ValueError, TypeError):
            continue
    if not days:
        return {}

    def bulletin(items):
        closings = [item for item in items if item[2]]
        return max(closings or items, key=lambda item: item[0])

    dates = sorted(days, reverse=True)
    stamp, price, closed = bulletin(days[dates[0]])
    previous = next((bulletin(days[day])[1] for day in dates[1:]
                     if any(item[2] for item in days[day])), None)
    change = (price / previous - 1) * 100 if previous else None
    source = "BCB/PTAX · " + ("fechamento" if closed else "boletim")
    return {moeda: Cotacao(price, change, stamp, source, "vs. fechamento anterior")}


async def _consultar(coro, fonte):
    try:
        return await asyncio.wait_for(coro, 12)
    except Exception as error:
        logger.warning("Cotação indisponível | fonte=%s | erro=%s", fonte, type(error).__name__)
        return {}


def _br(valor):
    return f"{valor:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _texto(valores, consulta, agora, salvos):
    lines = ["💵 *Cotações*", f"🕒 Consulta: {consulta:%d/%m/%Y %H:%M} (Brasília)", ""]
    for moeda, nome in _MOEDAS:
        quote = valores.get(moeda)
        if quote is None:
            lines.extend((f"{nome}: indisponível", ""))
            continue
        label = f"{nome} ({moeda})" if moeda in ("USD", "EUR") else nome
        variation = ""
        if quote.variacao is not None:
            arrow = "🔺" if quote.variacao >= 0 else "🔻"
            percent = f"{quote.variacao:+.2f}".replace(".", ",")
            variation = f" {arrow} {percent}%"
            if quote.referencia:
                variation += f" ({quote.referencia})"
        lines.append(f"{label}: R$ {_br(quote.valor)}{variation}")
        origin = f"↳ {quote.fonte} · {quote.horario:%d/%m/%Y %H:%M}"
        if quote.horario.date() < agora.date():
            origin += " · sem atualização de hoje"
        if moeda in salvos:
            origin += " · valor salvo"
        lines.extend((origin, ""))
    lines.append("Câmbio: valor de venda. Horários de Brasília.")
    if salvos:
        lines.append("⚠️ Não consegui atualizar todos os valores; os salvos mantêm a data original.")
    return "\n".join(lines)


async def moedas_texto(*, force=False):
    """Envios agendados consultam as fontes; /dolar reutiliza cache de até 1 min."""
    async with _LOCK:
        agora = _agora()
        previous = _CACHE["valores"]
        consulta = _CACHE["consulta"]
        if (not force and previous and consulta and consulta.date() == agora.date()
                and 0 <= time.monotonic() - _CACHE["ts"] < CACHE_TTL):
            return _texto(previous, consulta, agora, _CACHE["salvos"])
        async with httpx.AsyncClient(timeout=10) as client:
            cambio, cripto = await asyncio.gather(
                _consultar(_cambio(client), "AwesomeAPI"),
                _consultar(_cripto(client), "Binance"))
            missing = [code for code in ("USD", "EUR") if code not in cambio]
            fallback = await asyncio.gather(*[
                _consultar(_ptax(client, code, agora), f"BCB/{code}") for code in missing])
        values = {**cambio, **cripto}
        for item in fallback:
            values.update(item)
        saved = set()
        for code, quote in previous.items():
            if code not in values or quote.horario > values[code].horario:
                values[code] = quote
                saved.add(code)
        if not values:
            return None
        consulta = _agora()
        _CACHE.update(ts=time.monotonic(), consulta=consulta, valores=values, salvos=saved)
        return _texto(values, consulta, consulta, saved)
