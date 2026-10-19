"""Lobby de games: /jogar."""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
import logging

logger = logging.getLogger(__name__)

donos_lobby = {}


async def cmd_jogar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    m = await update.message.reply_text(
        texto_lobby(),
        reply_markup=teclado_lobby(),
        parse_mode='Markdown',
    )
    donos_lobby[(m.chat.id, m.message_id)] = update.effective_user.id
    if len(donos_lobby) > 200:
        donos_lobby.pop(next(iter(donos_lobby)), None)

def texto_lobby():
    return "🎮 **Lobby de Games**\n\nEscolha um jogo:"


def teclado_lobby():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔠 Forca", callback_data="lb_forca")],
        [InlineKeyboardButton("⭕ Velha", callback_data="lb_velha")],
        [InlineKeyboardButton("🎲 Damas", callback_data="lb_damas")],
        [InlineKeyboardButton("🃏 Memória", callback_data="lb_memoria")],
        [InlineKeyboardButton("💣 Minado", callback_data="lb_minas")],
        [InlineKeyboardButton("❌ Fechar", callback_data="lb_close")],
    ])


async def callback_lobby(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    act = query.data[3:] if query.data.startswith('lb_') else ''
    uid = query.from_user.id
    key = (query.message.chat.id, query.message.message_id) if query.message else None
    dono = donos_lobby.get(key) if key else None
    if dono is None:
        await query.answer("Lobby expirado. Use /jogar para abrir outro.", show_alert=True)
        return
    if uid != dono:
        await query.answer("Só quem chamou pode usar este lobby.")
        return

    if act == 'close':
        donos_lobby.pop(key, None)
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.answer()
        return

    try:
        if act == 'forca':
            from games.forca import cmd_forca
            if await cmd_forca(update, context, query=query) is False:
                return  # O lobby continua utilizável quando já existe outra forca ativa.
        elif act == 'velha':
            from games.velha import cmd_velha
            await cmd_velha(update, context, query=query)
        elif act == 'damas':
            from games.damas import cmd_damas
            await cmd_damas(update, context, query=query)
        elif act == 'memoria':
            from games.memoria import cmd_memoria
            await cmd_memoria(update, context, query=query)
        elif act == 'minas':
            from games.minas import cmd_minas
            await cmd_minas(update, context, query=query)
        else:
            await query.answer()
            return
    except Exception:
        logger.exception("Falha ao abrir o jogo | jogo=%s", act)
        try:
            await query.answer("❌ Não consegui abrir o jogo.", show_alert=True)
        except Exception:
            pass
        return
    # Os botões antigos do lobby não podem substituir uma partida em andamento.
    donos_lobby.pop(key, None)
    try:
        await query.answer()
    except Exception:
        pass


async def voltar_lobby(query, owner_id):
    """Preserva o dono ao voltar de um jogo aberto por comando ou pelo lobby."""
    key = (query.message.chat.id, query.message.message_id)
    donos_lobby[key] = owner_id
    if len(donos_lobby) > 200:
        donos_lobby.pop(next(iter(donos_lobby)), None)
    await query.edit_message_text(
        texto_lobby(), reply_markup=teclado_lobby(), parse_mode='Markdown')
