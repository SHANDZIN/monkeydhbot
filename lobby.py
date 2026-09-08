"""Lobby único de games: /jogar abre Forca, Velha ou Damas no botão."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes


async def cmd_jogar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    await update.message.reply_text(
        texto_lobby(),
        reply_markup=teclado_lobby(),
        parse_mode='Markdown',
    )


def texto_lobby():
    return "🎮 **Lobby de Games**\n\nEscolha um jogo:"


def teclado_lobby():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔠 Forca", callback_data="lb_forca")],
        [InlineKeyboardButton("⭕ Velha", callback_data="lb_velha")],
            [InlineKeyboardButton("🎲 Damas", callback_data="lb_damas")],
        [InlineKeyboardButton("❌ Fechar", callback_data="lb_close")],
    ])


async def callback_lobby(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    act = query.data[3:] if query.data.startswith('lb_') else ''

    if act == 'close':
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.answer()
        return

    try:
        if act == 'forca':
            from forca import cmd_forca
            await cmd_forca(update, context, query=query)
        elif act == 'velha':
            from velha import cmd_velha
            await cmd_velha(update, context, query=query)
        elif act == 'damas':
            from damas import cmd_damas
            await cmd_damas(update, context, query=query)
        else:
            await query.answer()
            return
    except Exception as e:
        print(f"Erro lobby ({act}): {e}")
        try:
            await query.answer("❌ Não consegui abrir o jogo.", show_alert=True)
        except Exception:
            pass
        return
    try:
        await query.answer()
    except Exception:
        pass
