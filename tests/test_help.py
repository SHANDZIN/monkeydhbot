import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from misc import help as help_mod


class HelpVozTests(unittest.TestCase):
    def test_voz_menciona_limites(self):
        titulo, texto = help_mod.TOPICS["voz"]
        self.assertEqual(titulo, "Voz")
        self.assertIn("5 minutos", texto)
        self.assertIn("10 MB", texto)


class HelpCallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        owners_patch = patch.object(help_mod, "_owners", {})
        owners_patch.start()
        self.addCleanup(owners_patch.stop)

    async def _abrir_menu(self, user_id=7):
        mensagem = NS(chat_id=-100, message_id=20)
        update = NS(
            message=NS(reply_text=AsyncMock(return_value=mensagem)),
            effective_user=NS(id=user_id))
        await help_mod.cmd_help(update, NS())
        return update.message.reply_text

    def _query(self, data, user_id=7):
        query = NS(
            data=data,
            from_user=NS(id=user_id),
            message=NS(chat_id=-100, message_id=20, delete=AsyncMock()),
            answer=AsyncMock(),
            edit_message_text=AsyncMock())
        return NS(callback_query=query), query

    async def test_menu_lista_topicos_e_fechar(self):
        reply_text = await self._abrir_menu()
        texto = reply_text.call_args.args[0]
        self.assertIn("Ajuda", texto)
        self.assertIn("Dev SHAND", texto)
        self.assertNotIn("@SHAND", texto)
        markup = reply_text.call_args.kwargs["reply_markup"]
        dados = [botao.callback_data
                 for linha in markup.inline_keyboard for botao in linha]
        self.assertEqual(
            dados,
            [f"help_{chave}" for chave in help_mod.ORDER] + ["help_x"])
        self.assertEqual(help_mod._owners, {(-100, 20): 7})

    async def test_topico_voltar_e_fechar(self):
        await self._abrir_menu()
        update, query = self._query("help_voz")
        await help_mod.help_callback(update, NS())
        titulo, corpo = help_mod.TOPICS["voz"]
        query.edit_message_text.assert_awaited_once_with(
            f"{titulo}\n\n{corpo}", parse_mode="HTML",
            reply_markup=query.edit_message_text.call_args.kwargs["reply_markup"])
        botoes = [botao.callback_data
                  for linha in query.edit_message_text.call_args.kwargs[
                      "reply_markup"].inline_keyboard for botao in linha]
        self.assertEqual(botoes, ["help_back", "help_x"])
        query.answer.assert_awaited_once_with()

        update, query = self._query("help_back")
        await help_mod.help_callback(update, NS())
        self.assertIn("Ajuda", query.edit_message_text.call_args.args[0])
        query.answer.assert_awaited_once_with()

        update, query = self._query("help_x")
        await help_mod.help_callback(update, NS())
        query.message.delete.assert_awaited_once_with()
        query.answer.assert_awaited_once_with()
        self.assertEqual(help_mod._owners, {})

    async def test_outro_usuario_nao_mexe(self):
        await self._abrir_menu()
        update, query = self._query("help_voz", user_id=8)
        await help_mod.help_callback(update, NS())
        query.answer.assert_awaited_once_with(
            "❌ Só quem pediu pode mexer.", show_alert=True)
        query.edit_message_text.assert_not_awaited()
        query.message.delete.assert_not_awaited()

    async def test_menu_expirado_avisa(self):
        update, query = self._query("help_voz")
        await help_mod.help_callback(update, NS())
        query.answer.assert_awaited_once_with(
            "Menu expirado. Use /help para abrir outro.", show_alert=True)
        query.edit_message_text.assert_not_awaited()

    async def test_callback_sem_query_ou_sem_mensagem_ignora(self):
        await help_mod.help_callback(NS(callback_query=None), NS())
        update, query = self._query("help_voz")
        query.message = None
        await help_mod.help_callback(update, NS())
        query.answer.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
