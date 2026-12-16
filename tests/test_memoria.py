"""Cliques e falhas do Telegram simulados, sem mensagens reais."""
import asyncio
import sqlite3
import time
import unittest
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import BadRequest, NetworkError, RetryAfter
from games import memoria as mem


def make_query(pos):
    q = NS(data=f"mm_game_c{pos}", from_user=NS(id=1, first_name="Teste"),
           message=NS(chat=NS(id=10), message_id=20, delete=AsyncMock()),
           answer=AsyncMock(), edit_message_text=AsyncMock())
    return NS(callback_query=q), q


class MemoryRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.game = {"uid": 1, "nome": "Teste", "baralho": mem.PARES * 2,
                     "ok": set(), "abertas": [], "fechar": (), "jogadas": 0,
                     "inicio": time.time(), "criado_em": time.time(),
                     "status": "playing", "resultado": ""}
        self.mapping = patch.object(mem, "jogos_mem", {"game": self.game})
        self.mapping.start()
        self.pacing = patch.object(mem, "_ritmo_chat", {})
        self.pacing.start()
        self.blocked_chat = patch.object(mem, "_bloqueado_chat", {})
        self.blocked_chat.start()
        self.salvar = patch.object(mem, "_salvar_jogo", Mock(return_value=True))
        self.salvar.start()
        self.apagar = patch.object(mem, "_apagar_jogo", Mock(return_value=True))
        self.apagar.start()

    async def asyncTearDown(self):
        if hasattr(mem, "shutdown_memoria"):
            await mem.shutdown_memoria()
        self.apagar.stop()
        self.salvar.stop()
        self.blocked_chat.stop()
        self.pacing.stop()
        self.mapping.stop()

    async def click(self, pos):
        update, query = make_query(pos)
        await mem.callback_memoria(update, NS())
        return query

    async def test_quick_pair_is_coalesced_instead_of_two_immediate_edits(self):
        first = await self.click(0)
        second = await self.click(1)
        first.answer.assert_awaited_once()
        second.answer.assert_awaited_once()
        # O callback confirma o clique sem esperar pela edição ou pelo flood.
        self.assertEqual(first.edit_message_text.await_count + second.edit_message_text.await_count, 0)
        self.assertEqual(self.game["jogadas"], 1)
        self.assertEqual(self.game["abertas"], [0, 1])

    async def test_third_click_does_not_erase_an_unseen_pair(self):
        await self.click(0)
        await self.click(1)
        await self.click(2)
        self.assertEqual(self.game["abertas"], [0, 1])
        self.assertEqual(self.game["jogadas"], 1)

    async def test_telegram_wait_is_not_capped_at_ten_seconds(self):
        update, query = make_query(0)
        query.edit_message_text.side_effect = [RetryAfter(37), None]
        real_sleep = asyncio.sleep
        async def dormir(_delay):
            await real_sleep(0)
        with patch.object(mem.asyncio, "sleep", side_effect=dormir):
            await asyncio.wait_for(mem.callback_memoria(update, NS()), 1)
        # A espera deve pertencer à tarefa de renderização, não prender o handler.
        self.assertLessEqual(query.edit_message_text.await_count, 1)


    async def test_renderer_respects_full_retry_after_and_recovers(self):
        for seconds in (37, timedelta(seconds=37)):
            with self.subTest(retry_after=seconds):
                clock = [100.0]
                waits = []
                async def sleep(delay):
                    waits.append(delay)
                    clock[0] += delay
                update, query = make_query(0)
                query.edit_message_text.side_effect = [RetryAfter(seconds), RetryAfter(4), None]
                self.game["abertas"] = []
                self.game["_revision"] = 0
                self.game["_rendered"] = 0
                with patch.dict("os.environ", {"PTB_TIMEDELTA": "1" if isinstance(seconds, timedelta) else "0"}), \
                        patch.object(mem, "time", NS(time=time.time, monotonic=lambda: clock[0])), \
                        patch.object(mem.asyncio, "sleep", side_effect=sleep), \
                        patch.object(mem, "_ritmo_chat", {}), \
                        patch.object(mem, "_bloqueado_chat", {}):
                    await mem.callback_memoria(update, NS())
                    await self.game["_render_task"]
                    self.assertEqual(query.edit_message_text.await_count, 3)
                    self.assertTrue(any(w >= 37 for w in waits), waits)
                    self.assertTrue(any(4 <= w < 5 for w in waits), waits)
                    self.assertEqual(self.game["_rendered"], self.game["_revision"])
                    self.assertGreater(mem._ritmo_chat[10][1], mem.INTERVALO_EDICAO)

    async def test_pair_timer_starts_only_after_successful_display(self):
        entered, release = asyncio.Event(), asyncio.Event()
        snapshots = []
        async def edit(text, reply_markup, **kwargs):
            snapshots.append([b.text for row in reply_markup.inline_keyboard[:4] for b in row])
            entered.set()
            await release.wait()
        first = await self.click(0)
        update, query = make_query(1)
        query.edit_message_text.side_effect = edit
        with patch.object(mem, "AGRUPAR_CLIQUES", 0), \
                patch.object(mem, "INTERVALO_EDICAO", 0), \
                patch.object(mem, "TEMPO_PAR", 0.01):
            await mem.callback_memoria(update, NS())
            await asyncio.wait_for(entered.wait(), 1)
            self.assertEqual(self.game["abertas"], [0, 1])
            self.assertIsNone(self.game.get("_hide_task"))
            release.set()
            await self.game["_render_task"]
            self.assertEqual(self.game["abertas"], [0, 1])
            await asyncio.wait_for(self.game["_hide_task"], 1)
            await self.game["_render_task"]
        first.edit_message_text.assert_not_awaited()
        self.assertEqual(query.edit_message_text.await_count, 2)
        self.assertEqual(snapshots[0][:2], mem.PARES[:2])
        self.assertEqual(snapshots[1][:2], ["❓", "❓"])
        self.assertEqual(self.game["abertas"], [])

    async def test_new_click_after_display_cancels_old_pair_timer(self):
        with patch.object(mem, "AGRUPAR_CLIQUES", 0), \
                patch.object(mem, "INTERVALO_EDICAO", 0):
            await self.click(0)
            await self.click(1)
            await self.game["_render_task"]
            old_timer = self.game["_hide_task"]
            await self.click(2)
            await self.game["_render_task"]
            await asyncio.gather(old_timer, return_exceptions=True)
            self.assertTrue(old_timer.cancelled())
            self.assertEqual(self.game["abertas"], [2])
            self.assertEqual(self.game["fechar"], ())

    async def test_cancel_stops_pending_flood_retry(self):
        waiting = asyncio.Event()
        async def gate(chat_id):
            if waiting.is_set():
                await asyncio.Event().wait()
            waiting.set()
        # Primeira edição recebe 429; a próxima fica bloqueada no gate.
        update, query = make_query(0)
        query.edit_message_text.side_effect = RetryAfter(3600)
        with patch.object(mem, "AGRUPAR_CLIQUES", 0), \
                patch.object(mem, "_esperar_edicao", side_effect=gate):
            await mem.callback_memoria(update, NS())
            await asyncio.wait_for(waiting.wait(), 1)
            await asyncio.sleep(0)
            render = self.game["_render_task"]
            cancel_update, cancel = make_query(0)
            cancel.data = "mm_game_cancel"
            await asyncio.wait_for(mem.callback_memoria(cancel_update, NS()), 1)
        self.assertTrue(render.cancelled())
        self.assertNotIn("game", mem.jogos_mem)
        cancel.message.delete.assert_awaited_once()
        self.assertEqual(query.edit_message_text.await_count, 1)

    async def test_render_retries_failed_display_without_extra_move(self):
        clock = [100.0]
        async def sleep(delay):
            clock[0] += delay
        update, query = make_query(0)
        query.edit_message_text.side_effect = [NetworkError("offline")] * 4 + [None]
        with patch.object(mem, "time", NS(time=time.time, monotonic=lambda: clock[0])), \
                patch.object(mem.asyncio, "sleep", side_effect=sleep):
            await mem.callback_memoria(update, NS())
            await self.game["_render_task"]
            self.assertEqual(self.game.get("_rendered", 0), self.game["_revision"])
            await mem.callback_memoria(update, NS())
        self.assertEqual(query.edit_message_text.await_count, 5)
        self.assertEqual(self.game["_rendered"], self.game["_revision"])
        self.assertEqual(self.game["abertas"], [0])
        self.assertEqual(self.game["jogadas"], 0)

    async def test_one_chat_shares_edit_pacing_across_boards(self):
        clock = [100.0]
        waits = []
        async def sleep(delay):
            waits.append(delay)
            clock[0] += delay
        with patch.object(mem, "time", NS(monotonic=lambda: clock[0])), \
                patch.object(mem.asyncio, "sleep", side_effect=sleep):
            await mem._esperar_edicao(10)
            await mem._esperar_edicao(10)
            await mem._esperar_edicao(20)
        self.assertEqual(len(waits), 1)
        self.assertAlmostEqual(waits[0], mem.INTERVALO_EDICAO)

    async def test_matching_pair_counts_once(self):
        with patch.object(mem, "AGRUPAR_CLIQUES", 0):
            await self.click(0)
            query = await self.click(8)
            await self.game["_render_task"]
            await self.click(8)
        self.assertEqual(self.game["ok"], {0, 8})
        self.assertEqual(self.game["jogadas"], 1)
        self.assertEqual(self.game["abertas"], [])
        self.assertIsNone(self.game.get("_hide_task"))
        query.edit_message_text.assert_awaited_once()

    async def test_expired_callback_answer_does_not_lose_move(self):
        update, query = make_query(0)
        query.answer.side_effect = BadRequest("Query is too old")
        with patch.object(mem, "AGRUPAR_CLIQUES", 0):
            await mem.callback_memoria(update, NS())
            await self.game["_render_task"]
        self.assertEqual(self.game["abertas"], [0])
        query.edit_message_text.assert_awaited_once()

    async def test_shutdown_cancels_hiding_and_render_tasks(self):
        with patch.object(mem, "AGRUPAR_CLIQUES", 0):
            await self.click(0)
            await self.click(1)
            await self.game["_render_task"]
            hide = self.game["_hide_task"]
            await mem.shutdown_memoria()
        self.assertTrue(hide.cancelled())
        self.assertFalse(mem._tarefas_mem)

    async def test_other_user_cannot_change_the_board(self):
        update, query = make_query(0)
        query.from_user.id = 2
        await mem.callback_memoria(update, NS())
        self.assertEqual(self.game["abertas"], [])
        self.assertIsNone(self.game.get("_render_task"))
        query.answer.assert_awaited_once()

    async def test_stale_click_after_auto_hide_cannot_open_a_new_pair(self):
        with patch.object(mem, "AGRUPAR_CLIQUES", 0), \
                patch.object(mem, "INTERVALO_EDICAO", 0), \
                patch.object(mem, "TEMPO_PAR", 0.01):
            await self.click(0)
            await self.click(1)
            await self.game["_render_task"]
            stale_data = mem._teclado(self.game, "game").inline_keyboard[0][2].callback_data
            await self.game["_hide_task"]
            await self.game["_render_task"]
            update, query = make_query(2)
            query.data = stale_data
            await mem.callback_memoria(update, NS())
            self.assertEqual(self.game["abertas"], [])
            self.assertEqual(self.game["jogadas"], 1)
            query.data = mem._teclado(self.game, "game").inline_keyboard[0][2].callback_data
            await mem.callback_memoria(update, NS())
            await self.game["_render_task"]
            self.assertEqual(self.game["abertas"], [2])

    async def test_stale_click_after_match_cannot_start_another_move(self):
        stale_data = mem._teclado(self.game, "game").inline_keyboard[0][1].callback_data
        await self.click(0)
        await self.click(8)
        update, query = make_query(1)
        query.data = stale_data
        await mem.callback_memoria(update, NS())
        self.assertEqual(self.game["ok"], {0, 8})
        self.assertEqual(self.game["abertas"], [])
        self.assertEqual(self.game["jogadas"], 1)

    async def test_flood_pause_does_not_accept_invisible_moves(self):
        update, query = make_query(0)
        with patch.object(mem, "_bloqueado_chat", {10: time.monotonic() + 37}):
            await mem.callback_memoria(update, NS())
        self.assertEqual(self.game["abertas"], [])
        self.assertIsNone(self.game.get("_render_task"))
        self.assertIn("37s", query.answer.call_args.args[0])

    async def test_click_from_previous_game_does_not_change_new_game(self):
        stale_data = mem._teclado(self.game, "game").inline_keyboard[0][0].callback_data
        mem._iniciar(self.game)
        update, query = make_query(0)
        query.data = stale_data
        await mem.callback_memoria(update, NS())
        self.assertEqual(self.game["abertas"], [])

    async def test_group_pair_closes_on_next_choice_without_extra_edit(self):
        with patch.object(mem, "AGRUPAR_CLIQUES", 0), \
                patch.object(mem, "INTERVALO_GRUPO", 0):
            for pos in (0, 1):
                update, query = make_query(pos)
                query.message.chat.id = -10
                await mem.callback_memoria(update, NS())
            await self.game["_render_task"]
            self.assertIsNone(self.game.get("_hide_task"))
            self.assertEqual(self.game["abertas"], [0, 1])
            self.assertIn("próxima carta", query.edit_message_text.call_args.args[0])
            update, query = make_query(2)
            query.message.chat.id = -10
            query.data = mem._teclado(self.game, "game").inline_keyboard[0][2].callback_data
            await mem.callback_memoria(update, NS())
            await self.game["_render_task"]
            self.assertEqual(self.game["abertas"], [2])
            self.assertEqual(self.game["jogadas"], 1)
            query.edit_message_text.assert_awaited_once()

    async def test_group_pacing_is_more_conservative_than_private_chat(self):
        clock = [100.0]
        waits = []
        async def sleep(delay):
            waits.append(delay)
            clock[0] += delay
        with patch.object(mem, "time", NS(monotonic=lambda: clock[0])), \
                patch.object(mem.asyncio, "sleep", side_effect=sleep):
            await mem._esperar_edicao(-10)
            await mem._esperar_edicao(-10)
        self.assertAlmostEqual(waits[0], mem.INTERVALO_GRUPO)
        self.assertGreater(mem.INTERVALO_GRUPO, mem.INTERVALO_EDICAO)

    async def test_score_database_failure_still_finishes_and_displays_game(self):
        self.game["ok"] = set(range(mem.TAM)) - {0, 8}
        with patch.object(mem, "_salva_recorde", side_effect=sqlite3.OperationalError("locked")), \
                patch.object(mem, "AGRUPAR_CLIQUES", 0):
            await self.click(0)
            query = await self.click(8)
            await self.game["_render_task"]
        self.assertEqual(self.game["status"], "over")
        self.assertIn("não consegui salvar", self.game["resultado"])
        query.edit_message_text.assert_awaited_once()

    async def test_accepted_click_reports_pending_display(self):
        update, query = make_query(0)
        with patch.object(mem, "_ritmo_chat", {10: (time.monotonic() + 3, 3.1)}):
            await mem.callback_memoria(update, NS())
        self.assertEqual(self.game["abertas"], [0])
        self.assertIn("Atualizando", query.answer.call_args.args[0])

    async def test_final_board_waits_for_score_without_an_intermediate_edit(self):
        self.game['ok'] = set(range(mem.TAM)) - {0, 8}
        started, release = asyncio.Event(), asyncio.Event()
        real_to_thread = asyncio.to_thread
        async def save(func, *args):
            if func is not mem._salva_recorde:
                return await real_to_thread(func, *args)
            started.set()
            await release.wait()
            return True
        with patch.object(mem.asyncio, 'to_thread', side_effect=save), \
                patch.object(mem, 'AGRUPAR_CLIQUES', 0), \
                patch.object(mem, 'INTERVALO_EDICAO', 0):
            await self.click(0)
            update, query = make_query(8)
            task = asyncio.create_task(mem.callback_memoria(update, NS()))
            try:
                await asyncio.wait_for(started.wait(), 1)
                self.assertEqual(self.game['status'], 'over')
                query.edit_message_text.assert_not_awaited()
            finally:
                release.set()
                await task
            await self.game['_render_task']
        query.edit_message_text.assert_awaited_once()
        self.assertIn('Novo recorde', query.edit_message_text.call_args.args[0])

    async def test_complete_game_using_actual_buttons_in_private_and_group(self):
        for chat_id in (10, -10):
            with self.subTest(chat_id=chat_id), \
                    patch.object(mem, "AGRUPAR_CLIQUES", 0), \
                    patch.object(mem, "INTERVALO_EDICAO", 0), \
                    patch.object(mem, "INTERVALO_GRUPO", 0), \
                    patch.object(mem, "_ritmo_chat", {}), \
                    patch.object(mem, "_salva_recorde", return_value=True) as score:
                mem._iniciar(self.game)
                self.game["baralho"] = mem.PARES * 2
                for pair in range(8):
                    keyboard = mem._teclado(self.game, "game").inline_keyboard
                    for pos in (pair, pair + 8):
                        update, query = make_query(pos)
                        query.message.chat.id = chat_id
                        query.data = keyboard[pos // 4][pos % 4].callback_data
                        await mem.callback_memoria(update, NS())
                    await self.game["_render_task"]
                self.assertEqual(self.game["status"], "over")
                self.assertEqual(self.game["jogadas"], 8)
                self.assertEqual(len(self.game["ok"]), 16)
                self.assertIn("Memória completa", query.edit_message_text.call_args.args[0])
                score.assert_called_once()
