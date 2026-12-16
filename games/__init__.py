"""Jogos inline do bot: forca, velha e damas."""
import asyncio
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
