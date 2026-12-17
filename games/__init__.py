"""Jogos inline do bot: forca, velha e damas."""
import asyncio
import functools
import logging
import re
from datetime import timedelta

logger = logging.getLogger(__name__)


def safe_name(value, default='Jogador'):
    """Nome curto para Markdown, sem escapes soltos ou linhas injetadas."""
    value = re.sub(r'[*_`\[\]\\]', '', value or '')
    return re.sub(r'\s+', ' ', value).strip()[:30] or default


async def apagar_mensagem(query):
    for tentativa in range(2):
        try:
            await query.message.delete()
            return True
        except Exception as erro:
            if 'not found' in str(erro).lower():
                return True
            logger.exception("Falha ao apagar mensagem do jogo")
            if tentativa == 0:
                await asyncio.sleep(0.2)
    return False


async def aviso_flood(query, erro):
    espera = getattr(erro, 'retry_after', None)
    if isinstance(espera, timedelta):
        espera = espera.total_seconds()
    try:
        segundos = max(1, int(float(espera)))
    except (TypeError, ValueError):
        segundos = None
    texto = (f"⏳ Telegram pediu uma pausa de {segundos}s. Tente de novo."
             if segundos else "⏳ Telegram pediu uma pausa. Tente de novo.")
    logger.info("Flood do Telegram em jogo: pausa de %ss", segundos)
    if query is None:
        return
    try:
        await query.answer(texto, show_alert=True)
    except Exception:
        pass


def proteger_flood(func):
    @functools.wraps(func)
    async def wrapper(update, context):
        from telegram.error import RetryAfter
        try:
            return await func(update, context)
        except RetryAfter as erro:
            await aviso_flood(getattr(update, 'callback_query', None), erro)
    return wrapper


def nao_modificada(erro):
    return 'message is not modified' in str(erro).lower()


async def editar_final(query, texto, teclado, resultado):
    from telegram.error import RetryAfter, TelegramError
    for tentativa in range(2):
        try:
            await query.edit_message_text(texto, reply_markup=teclado,
                                          parse_mode='Markdown')
            return False
        except TelegramError as erro:
            if nao_modificada(erro):
                return False
            if tentativa == 0:
                espera = 0.5
                if isinstance(erro, RetryAfter):
                    espera = erro.retry_after
                    if isinstance(espera, timedelta):
                        espera = espera.total_seconds()
                    if espera > 10:
                        break
                    espera = max(0.5, float(espera))
                await asyncio.sleep(espera)
                continue
    try:
        await query.answer(resultado.replace('**', '')[:200], show_alert=True)
    except TelegramError:
        pass
    return True
