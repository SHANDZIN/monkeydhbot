"""Lobby de games: /jogar."""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
import logging
import time

from games import apagar_mensagem, persistencia, proteger_flood

logger = logging.getLogger(__name__)

donos_lobby = {}
_donos_lobby_ts = {}
TTL_LOBBY = 2 * 3600


def _registrar_dono(key, owner_id):
    anterior = (donos_lobby.get(key), _donos_lobby_ts.get(key))
    donos_lobby[key] = owner_id
    _donos_lobby_ts[key] = time.time()
    _aparar_lobby(key)
    return anterior


def _restaurar_dono(key, anterior):
    dono, ts = anterior
    if dono is None:
        donos_lobby.pop(key, None)
        _donos_lobby_ts.pop(key, None)
    else:
        donos_lobby[key] = dono
        if ts is None:
            _donos_lobby_ts.pop(key, None)
        else:
            _donos_lobby_ts[key] = ts


def _aparar_lobby(manter):
    agora = time.time()
    for key in [k for k in donos_lobby
                if k != manter and (k not in _donos_lobby_ts
                                    or agora - _donos_lobby_ts[k] > TTL_LOBBY)]:
        donos_lobby.pop(key, None)
        _donos_lobby_ts.pop(key, None)
    for key in [k for k in _donos_lobby_ts if k not in donos_lobby]:
        _donos_lobby_ts.pop(key, None)
    while len(donos_lobby) > 200:
        antiga = next((k for k in donos_lobby if k != manter), None)
        if antiga is None:
            break
        donos_lobby.pop(antiga, None)
        _donos_lobby_ts.pop(antiga, None)


async def cmd_jogar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    m = await update.message.reply_text(
        texto_lobby(),
        reply_markup=teclado_lobby(),
        parse_mode='Markdown',
    )
    _registrar_dono((m.chat.id, m.message_id), update.effective_user.id)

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


async def _callback_lobby_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    act = query.data[3:] if query.data.startswith('lb_') else ''
    uid = query.from_user.id
    key = (query.message.chat.id, query.message.message_id) if query.message else None
    dono = donos_lobby.get(key) if key else None
    if dono is not None and (key not in _donos_lobby_ts
                             or time.time() - _donos_lobby_ts[key] > TTL_LOBBY):
        donos_lobby.pop(key, None)
        _donos_lobby_ts.pop(key, None)
        dono = None
    if dono is None:
        await query.answer("Lobby expirado. Use /jogar para abrir outro.", show_alert=True)
        return
    if uid != dono:
        await query.answer("Só quem chamou pode usar este lobby.")
        return

    donos_lobby.pop(key, None)
    _donos_lobby_ts.pop(key, None)

    if act == 'close':
        if not await apagar_mensagem(query):
            _restaurar_dono(key, (dono, time.time()))
            await query.answer("⚠️ Não consegui fechar o lobby. Tente de novo.",
                               show_alert=True)
            return
        await query.answer()
        return

    try:
        if act == 'forca':
            from games.forca import cmd_forca
            if await cmd_forca(update, context, query=query) is False:
                _restaurar_dono(key, (dono, time.time()))
                return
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
            _restaurar_dono(key, (dono, time.time()))
            await query.answer()
            return
    except Exception:
        _restaurar_dono(key, (dono, time.time()))
        logger.exception("Falha ao abrir o jogo | jogo=%s", act)
        try:
            await query.answer("❌ Não consegui abrir o jogo.", show_alert=True)
        except Exception:
            pass
        return
    try:
        await query.answer()
    except Exception:
        pass


@proteger_flood
async def callback_lobby(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.message:
        await _callback_lobby_impl(update, context)
        return
    key = f"{query.message.chat.id}:{query.message.message_id}"
    async with persistencia.travar('lobby', key):
        await _callback_lobby_impl(update, context)


async def voltar_lobby(query, owner_id):
    """Preserva o dono ao voltar de um jogo aberto por comando ou pelo lobby."""
    key = (query.message.chat.id, query.message.message_id)
    async with persistencia.travar('lobby', f"{key[0]}:{key[1]}"):
        anterior = _registrar_dono(key, owner_id)
        try:
            await query.edit_message_text(
                texto_lobby(), reply_markup=teclado_lobby(), parse_mode='Markdown')
        except Exception:
            _restaurar_dono(key, anterior)
            raise
