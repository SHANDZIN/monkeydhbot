"""Isola o processamento de mensagens sem disputar o estado de um tabuleiro."""
import asyncio
import inspect
import re
import time

from telegram.ext import BaseUpdateProcessor

import metricas
from utils import restore_ativo

MAX_POR_MENSAGEM = 5
_COMANDO = re.compile(r"^/([a-z0-9_]{1,32})(?:@\w+)?(?:\s|$)")
_CALLBACK = re.compile(r"^([a-z]{1,16})(?:[_:]|$)")


def _rotulo(update):
    callback = getattr(update, 'callback_query', None)
    if callback is not None:
        dados = getattr(callback, 'data', None) or ''
        m = _CALLBACK.match(dados)
        return f"callback:{m.group(1)}" if m else "callback"
    message = getattr(update, 'effective_message', None)
    texto = getattr(message, 'text', None) or ''
    m = _COMANDO.match(texto)
    if m:
        return f"comando:{m.group(1)}"
    if getattr(update, 'inline_query', None) is not None:
        return "inline"
    return "mensagem" if message is not None else "outro"


class MessageUpdateProcessor(BaseUpdateProcessor):
    def __init__(self, max_concurrent_updates=32):
        super().__init__(max_concurrent_updates)
        self._messages = {}

    async def initialize(self):
        pass

    async def shutdown(self):
        for key in [k for k, entry in self._messages.items() if not entry['users']]:
            self._messages.pop(key, None)

    async def do_process_update(self, update, coroutine):
        rotulo = _rotulo(update)
        inicio_restore = time.monotonic()
        while restore_ativo():
            await asyncio.sleep(0.2)
        espera_restore = time.monotonic() - inicio_restore
        if espera_restore >= 0.2:
            metricas.registrar("handler_restore_espera", espera_restore)
        message = getattr(update, 'effective_message', None)
        if message is None:
            inicio = time.monotonic()
            try:
                await coroutine
            finally:
                metricas.registrar(f"handler_exec:{rotulo}",
                                   time.monotonic() - inicio)
            return
        key = (message.chat_id, message.message_id)
        entry = self._messages.setdefault(key, {'lock': asyncio.Lock(), 'users': 0})
        if entry['users'] >= MAX_POR_MENSAGEM:
            metricas.contar("handler_descartado")
            if inspect.iscoroutine(coroutine):
                coroutine.close()
            return
        entry['users'] += 1
        started = False
        inicio_espera = time.monotonic()
        try:
            async with entry['lock']:
                started = True
                metricas.registrar(f"handler_espera:{rotulo}",
                                   time.monotonic() - inicio_espera)
                inicio = time.monotonic()
                try:
                    await coroutine
                finally:
                    metricas.registrar(f"handler_exec:{rotulo}",
                                       time.monotonic() - inicio)
        finally:
            if not started and inspect.iscoroutine(coroutine):
                coroutine.close()
            entry['users'] -= 1
            if not entry['users']:
                self._messages.pop(key, None)
