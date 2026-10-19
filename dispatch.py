"""Isola o processamento de mensagens sem disputar o estado de um tabuleiro."""
import asyncio
import inspect

from telegram.ext import BaseUpdateProcessor


class MessageUpdateProcessor(BaseUpdateProcessor):
    def __init__(self, max_concurrent_updates=32):
        super().__init__(max_concurrent_updates)
        self._messages = {}

    async def initialize(self):
        pass

    async def shutdown(self):
        self._messages.clear()

    async def do_process_update(self, update, coroutine):
        message = getattr(update, 'effective_message', None)
        if message is None:
            await coroutine
            return
        key = (message.chat_id, message.message_id)
        entry = self._messages.setdefault(key, {'lock': asyncio.Lock(), 'users': 0})
        entry['users'] += 1
        started = False
        try:
            async with entry['lock']:
                started = True
                await coroutine
        finally:
            if not started and inspect.iscoroutine(coroutine):
                coroutine.close()
            entry['users'] -= 1
            if not entry['users']:
                self._messages.pop(key, None)
