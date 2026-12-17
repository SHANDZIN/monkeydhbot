"""Jogo da velha inline: versus, solo e placar."""
import os
import asyncio
import time
import uuid
import random
import inspect
from games.scores import register, leaderboard
from games import persistencia
from games import apagar_mensagem, editar_final, nao_modificada, proteger_flood, safe_name as _safe
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

WINS = (
    (0, 1, 2), (3, 4, 5), (6, 7, 8),
    (0, 3, 6), (1, 4, 7), (2, 5, 8),
    (0, 4, 8), (2, 4, 6),
)
MARKS = {'X': '❌', 'O': '⭕', ' ': '⬜'}
DIFFS = {'facil': 'Fácil 🙂', 'normal': 'Normal 😐', 'impossivel': 'Impossível 💀'}
TTL_SEGUNDOS = 2 * 3600
MAX_JOGOS = 200
BOT_ID = 0

BASE_VELHA = os.path.dirname(os.path.abspath(__file__))
DB_VELHA = os.path.join(BASE_VELHA, "velha.db")

jogos_velha = {}


JOGOS_DB = os.path.join(BASE_VELHA, "velha_jogos.db")
def _salvar_jogo(tok, g, geracao=None):
    return persistencia.salvar(JOGOS_DB, tok, g, geracao)


def _apagar_jogo(tok):
    return persistencia.apagar(JOGOS_DB, tok)


def _valido(g):
    pend = g.get('placar_pendente', [])
    board = g.get('board')
    status = g.get('status')
    if not (isinstance(board, list) and len(board) == 9
            and all(c in ('X', 'O', ' ') for c in board)):
        return False
    xs, os_ = board.count('X'), board.count('O')
    if xs not in (os_, os_ + 1):
        return False
    terminal = _vencedor(board) is not None or ' ' not in board
    if status in ('menu', 'lobby'):
        if g.get('o_id') is not None or xs or os_ or pend:
            return False
    elif status == 'playing':
        if g.get('o_id') is None or g.get('o_nome') is None or terminal or pend:
            return False
        if g.get('turn') != ('X' if xs == os_ else 'O'):
            return False
    elif status == 'over':
        if g.get('o_id') is None or g.get('o_nome') is None:
            return False
    else:
        return False
    if isinstance(g.get('bot'), bool) and g['bot'] != (BOT_ID in (g.get('x_id'), g.get('o_id'))):
        return False
    return (
        persistencia.inteiro(g.get('owner_id'))
        and persistencia.inteiro(g.get('x_id'))
        and (g.get('o_id') is None or persistencia.inteiro(g.get('o_id')))
        and persistencia.texto(g.get('x_nome'))
        and (g.get('o_nome') is None or persistencia.texto(g.get('o_nome')))
        and g.get('turn') in ('X', 'O')
        and persistencia.texto(g.get('resultado'))
        and isinstance(g.get('bot'), bool)
        and g.get('diff') in DIFFS
        and isinstance(g.get('placar_registrado', False), bool)
        and (g.get('placar_chave') is None or persistencia.texto(g.get('placar_chave')))
        and isinstance(pend, list)
        and all(isinstance(r, list) and len(r) == 3 and persistencia.inteiro(r[0])
                and (r[1] is None or persistencia.texto(r[1]))
                and r[2] in ('v', 'd', 'e') for r in pend)
    )


def _carregar_jogos():
    return persistencia.carregar(JOGOS_DB, TTL_SEGUNDOS, _valido)


def restaurar_jogos_velha():
    for tok in persistencia.restaurar(JOGOS_DB, TTL_SEGUNDOS, jogos_velha, MAX_JOGOS, _valido):
        g = jogos_velha[tok]
        g['_tok'] = tok
        if g.get('status') == 'over' and g.get('placar_pendente'):
            _registrar_placar_sync(g, tok)
            _salvar_jogo(tok, g)


def _novo_token():
    usados = set(jogos_velha) | persistencia.tokens(JOGOS_DB)
    while True:
        tok = uuid.uuid4().hex[:8]
        if tok not in usados:
            return tok


def _limpar():
    persistencia.aparar(jogos_velha, MAX_JOGOS, TTL_SEGUNDOS, _apagar_jogo,
                        ocupado=lambda tok: persistencia.ocupado(JOGOS_DB, tok))


async def _limpar_async():
    await persistencia.aparar_async(
        jogos_velha, MAX_JOGOS, TTL_SEGUNDOS, _apagar_jogo,
        ocupado=lambda tok: persistencia.ocupado(JOGOS_DB, tok))


async def _novo_token_async():
    while True:
        tok = uuid.uuid4().hex[:8]
        if tok not in jogos_velha \
                and tok not in await asyncio.to_thread(persistencia.tokens, JOGOS_DB):
            return tok


async def _editar_final(query, g, tok):
    return await editar_final(query, _texto(g), _teclado(g, tok),
                              g.get('resultado', ''))


def _vencedor(board):
    for a, b, c in WINS:
        if board[a] != ' ' and board[a] == board[b] == board[c]:
            return board[a]
    return None


def _reg(*results, chave=None):
    return register(DB_VELHA, results, chave)


def _chamar_reg(pend, chave):
    alvo = getattr(_reg, 'side_effect', None)
    params = inspect.signature(alvo if callable(alvo) else _reg).parameters
    if 'chave' in params or any(
            par.kind is inspect.Parameter.VAR_KEYWORD for par in params.values()):
        return _reg(*pend, chave=chave)
    return _reg(*pend)


def _aviso_placar(g):
    aviso = '\n⚠️ Não consegui salvar o placar desta partida.'
    if aviso not in g.get('resultado', ''):
        g['resultado'] = g.get('resultado', '') + aviso


def _registrar_placar_sync(g, tok=None):
    if not g.get('placar_pendente'):
        return True
    if g.get('placar_registrado') and not g.get('placar_chave'):
        g['placar_pendente'] = []
        return True
    tok = tok or g.get('_tok')
    if not g.get('placar_chave'):
        g['placar_chave'] = uuid.uuid4().hex
    pend = [tuple(r) for r in g['placar_pendente']]
    chave = g['placar_chave']
    g['placar_registrado'] = True
    if tok and _salvar_jogo(tok, g) is False:
        if not g.get('placar_pendente'):
            return True
        g['placar_registrado'] = False
        _aviso_placar(g)
        return False
    if _chamar_reg(pend, chave) is False:
        if not g.get('placar_pendente'):
            return True
        g['placar_registrado'] = False
        _aviso_placar(g)
        return False
    if g.get('placar_chave') == chave:
        g['placar_pendente'] = []
        g['placar_chave'] = None
    g['resultado'] = g.get('resultado', '').replace(
        '\n⚠️ Não consegui salvar o placar desta partida.', '')
    return True


async def _registrar_placar(tok, g):
    if not g.get('placar_pendente'):
        return True
    if g.get('placar_registrado') and not g.get('placar_chave'):
        g['placar_pendente'] = []
        return True
    if not g.get('placar_chave'):
        g['placar_chave'] = uuid.uuid4().hex
    pend = [tuple(r) for r in g['placar_pendente']]
    chave = g['placar_chave']
    g['placar_registrado'] = True
    if await asyncio.to_thread(_salvar_jogo, tok, g) is False:
        if not g.get('placar_pendente'):
            return True
        g['placar_registrado'] = False
        _aviso_placar(g)
        return False
    if await asyncio.to_thread(_chamar_reg, pend, chave) is False:
        if not g.get('placar_pendente'):
            return True
        g['placar_registrado'] = False
        _aviso_placar(g)
        return False
    if g.get('placar_chave') == chave:
        g['placar_pendente'] = []
        g['placar_chave'] = None
    g['resultado'] = g.get('resultado', '').replace(
        '\n⚠️ Não consegui salvar o placar desta partida.', '')
    return True


def _apos_jogada(g, registrar=False, tok=None):
    v = _vencedor(g['board'])
    if v:
        g['status'] = 'over'
        xv = v == 'X'
        nome_v = g['x_nome'] if xv else g['o_nome']
        g['resultado'] = (f"⭕❌ **Jogo da Velha**\n"
                          f"❌ {g['x_nome']}  vs  {g['o_nome']} ⭕\n\n"
                          f"🏆 **{nome_v}** venceu de {MARKS[v]}!")
        g['placar_pendente'] = [[g['x_id'] if xv else g['o_id'], nome_v, 'v'],
                                [g['o_id'] if xv else g['x_id'],
                                 g['o_nome'] if xv else g['x_nome'], 'd']]
        g['placar_registrado'] = False
        g['placar_chave'] = uuid.uuid4().hex
        if registrar:
            _registrar_placar_sync(g, tok)
    elif ' ' not in g['board']:
        g['status'] = 'over'
        g['resultado'] = (f"⭕❌ **Jogo da Velha**\n"
                          f"❌ {g['x_nome']}  vs  {g['o_nome']} ⭕\n\n"
                           f"🤝 **Empate!** Bom jogo.")
        g['placar_pendente'] = [[g['x_id'], g['x_nome'], 'e'],
                                [g['o_id'], g['o_nome'], 'e']]
        g['placar_registrado'] = False
        g['placar_chave'] = uuid.uuid4().hex
        if registrar:
            _registrar_placar_sync(g, tok)
    else:
        g['turn'] = 'O' if g['turn'] == 'X' else 'X'


def _minimax(board, is_max, me, opp):
    v = _vencedor(board)
    if v == me:
        return 1
    if v == opp:
        return -1
    if ' ' not in board:
        return 0
    mark = me if is_max else opp
    best = -2 if is_max else 2
    for i in range(9):
        if board[i] == ' ':
            board[i] = mark
            s = _minimax(board, not is_max, me, opp)
            board[i] = ' '
            best = max(best, s) if is_max else min(best, s)
    return best


def _bot_move(g):
    board = g['board'][:]
    me = 'X' if g.get('x_id') == BOT_ID else 'O'
    opp = 'O' if me == 'X' else 'X'
    livres = [i for i, x in enumerate(board) if x == ' ']
    d = g.get('diff', 'normal')
    if d == 'facil' or (d == 'normal' and random.random() < 0.35):
        return random.choice(livres)
    best, opts = -2, []
    for i in livres:
        board[i] = me
        s = _minimax(board, False, me, opp)
        board[i] = ' '
        if s > best:
            best, opts = s, [i]
        elif s == best:
            opts.append(i)
    return random.choice(opts)


def _texto(g):
    if g['status'] == 'menu':
        return (f"⭕❌ **Jogo da Velha**\n\n"
                f"**{g['x_nome']}**, escolha o modo:")
    if g['status'] == 'lobby':
        return (f"⭕❌ **Jogo da Velha**\n\n"
                f"❌ **{g['x_nome']}** está esperando um oponente!\n"
                f"Quem entrar joga de ⭕ (e o ❌ começa).")
    if g['status'] == 'over':
        return g['resultado']
    vez_nome = g['x_nome'] if g['turn'] == 'X' else g['o_nome']
    titulo = DIFFS.get(g.get('diff'), '') if g.get('bot') else ''
    titulo = f" _{titulo}_" if titulo else ""
    return (f"⭕❌ **Jogo da Velha**{titulo}\n"
            f"❌ {g['x_nome']}  vs  {g['o_nome']} ⭕\n"
            f"👉 Vez de **{vez_nome}** ({MARKS[g['turn']]})")


def _teclado(g, tok):
    if g['status'] == 'menu':
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("👥 Versus (2 jogadores)", callback_data=f"vh_{tok}_mode_vs")],
            [InlineKeyboardButton("🤖 Solo: Fácil", callback_data=f"vh_{tok}_mode_facil")],
            [InlineKeyboardButton("🤖 Solo: Normal", callback_data=f"vh_{tok}_mode_normal")],
            [InlineKeyboardButton("🤖 Solo: Impossível", callback_data=f"vh_{tok}_mode_impossivel")],
            [InlineKeyboardButton("🏆 Placar", callback_data=f"vh_{tok}_placar")],
            [InlineKeyboardButton("🔙 Lobby", callback_data=f"vh_{tok}_back")],
        ])
    if g['status'] == 'lobby':
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Entrar no jogo", callback_data=f"vh_{tok}_join")],
            [InlineKeyboardButton("🔙 Lobby", callback_data=f"vh_{tok}_back")],
        ])
    if g['status'] == 'over':
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Revanche (troca X/O)", callback_data=f"vh_{tok}_rematch")],
            [InlineKeyboardButton("🎮 Lobby", callback_data=f"vh_{tok}_lobby")],
        ])
    kb = []
    for r in range(3):
        kb.append([
            InlineKeyboardButton(MARKS[g['board'][r * 3 + c]], callback_data=f"vh_{tok}_c{r * 3 + c}")
            for c in range(3)
        ])
    if g.get('bot'):
        kb.append([InlineKeyboardButton("🚫 Encerrar", callback_data=f"vh_{tok}_cancel")])
    else:
        kb.append([InlineKeyboardButton("🏳️ Desistir", callback_data=f"vh_{tok}_resign")])
    return InlineKeyboardMarkup(kb)


def _iniciar_solo(g):
    g['o_id'] = BOT_ID
    g['o_nome'] = 'MonkeyBot 🤖'
    g['bot'] = True
    g['status'] = 'playing'


def _texto_placar():
    rows = leaderboard(DB_VELHA)
    if rows is None:
        return '⚠️ Não consegui consultar o placar agora. Tente novamente.'
    if not rows:
        return "🏆 **Placar da Velha**\n\nVazio — jogue uma partida!"
    linhas = ["🏆 **Placar da Velha**\n"]
    for i, (nome, v, e, d) in enumerate(rows, 1):
        nome = _safe(nome)
        medal = {1: '🥇', 2: '🥈', 3: '🥉'}.get(i, f"{i}.")
        linhas.append(f"{medal} {nome} — {v}V {e}E {d}D")
    return "\n".join(linhas)


async def cmd_velha(update: Update, context: ContextTypes.DEFAULT_TYPE, query=None):
    if query is None and not update.message:
        return
    await _limpar_async()
    user = query.from_user if query else update.effective_user
    if not user:
        return
    if not await persistencia.preparar_criacao(
            jogos_velha, MAX_JOGOS, JOGOS_DB,
            lambda g: g.get('owner_id'), user.id, _apagar_jogo):
        if query:
            await query.answer("⚠️ Muitos jogos abertos. Termine ou encerre um deles.",
                               show_alert=True)
        else:
            await update.message.reply_text(
                "⚠️ Muitos jogos abertos. Termine ou encerre um deles.")
        return
    tok = await _novo_token_async()
    g = {
        'owner_id': user.id, 'x_id': user.id, 'x_nome': _safe(user.first_name),
        'o_id': None, 'o_nome': None,
        'board': [' '] * 9, 'turn': 'X',
        'status': 'menu', 'resultado': '',
        'bot': False, 'diff': 'normal',
        'criado_em': time.time(),
        'placar_pendente': [], 'placar_registrado': False, 'placar_chave': None,
        '_tok': tok,
    }
    geracao = persistencia.geracao(JOGOS_DB, tok)
    jogos_velha[tok] = g
    try:
        if query:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        else:
            await update.message.reply_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
    except Exception as erro:
        if not nao_modificada(erro):
            if jogos_velha.get(tok) is g:
                jogos_velha.pop(tok, None)
            raise
    await asyncio.to_thread(_salvar_jogo, tok, g, geracao)


async def _callback_velha_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        _, tok, act = query.data.split('_', 2)
    except ValueError:
        await query.answer()
        return

    g = jogos_velha.get(tok)
    if not g or time.time() - g.get('criado_em', 0) > TTL_SEGUNDOS:
        if g and g.get('placar_pendente') and not await _registrar_placar(tok, g):
            g['criado_em'] = time.time()
            await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                               show_alert=True)
            return
        jogos_velha.pop(tok, None)
        await query.answer("Jogo expirado. Use /jogar para um novo.", show_alert=True)
        return

    uid = query.from_user.id
    nome = _safe(query.from_user.first_name)

    if act == 'mode_vs' or act in ('mode_facil', 'mode_normal', 'mode_impossivel'):
        if g['status'] != 'menu':
            await query.answer("Modo já escolhido.")
            return
        if uid != g['owner_id']:
            await query.answer("Só quem criou escolhe o modo.")
            return
        anterior = {k: g.get(k) for k in
                    ('status', 'diff', 'o_id', 'o_nome', 'bot', 'criado_em')}
        g['criado_em'] = time.time()
        if act == 'mode_vs':
            g['status'] = 'lobby'
            resposta = "Modo versus! Aguardando oponente."
        else:
            g['diff'] = {'mode_facil': 'facil', 'mode_normal': 'normal',
                         'mode_impossivel': 'impossivel'}[act]
            _iniciar_solo(g)
            resposta = f"Modo solo ({DIFFS[g['diff']]}). Você começa!"
        try:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        except Exception as erro:
            if nao_modificada(erro):
                await query.answer()
                return
            g.update(anterior)
            raise
        await query.answer(resposta)
        return

    if act == 'join':
        if g['status'] == 'menu':
            await query.answer("Escolha o modo primeiro!", show_alert=True)
            return
        if g['status'] != 'lobby':
            await query.answer("Esse jogo já começou.")
            return
        if uid == g['x_id']:
            await query.answer("Espere um oponente entrar! Você é o ❌.", show_alert=True)
            return
        anterior = {k: g.get(k) for k in ('o_id', 'o_nome', 'status', 'criado_em')}
        g['o_id'] = uid
        g['o_nome'] = nome
        g['status'] = 'playing'
        g['criado_em'] = time.time()
        try:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        except Exception as erro:
            if nao_modificada(erro):
                await query.answer()
                return
            g.update(anterior)
            raise
        await query.answer(f"Você entrou como ⭕! {g['x_nome']} começa.")
        return

    if act == 'placar':
        if uid != g['owner_id'] or g['status'] != 'menu':
            await query.answer("Abra o placar pelo menu do seu jogo.")
            return
        anterior = g.get('criado_em')
        g['criado_em'] = time.time()
        try:
            await query.edit_message_text(
                await asyncio.to_thread(_texto_placar),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Voltar", callback_data=f"vh_{tok}_pback"),
                ]]),
                parse_mode='Markdown')
        except Exception as erro:
            if nao_modificada(erro):
                await query.answer()
                return
            g['criado_em'] = anterior
            raise
        await query.answer()
        return

    if act == 'pback':
        if uid != g['owner_id']:
            await query.answer("Só quem chamou pode usar este menu.")
            return
        anterior = g.get('criado_em')
        g['criado_em'] = time.time()
        try:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        except Exception as erro:
            if nao_modificada(erro):
                await query.answer()
                return
            g['criado_em'] = anterior
            raise
        await query.answer()
        return

    if act == 'back':
        if g['status'] not in ('menu', 'lobby'):
            await query.answer("Esse menu já virou jogo.")
            return
        if uid != g['owner_id']:
            await query.answer("Só quem chamou pode voltar ao lobby.")
            return
        if not await _registrar_placar(tok, g):
            await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                               show_alert=True)
            return
        from lobby import voltar_lobby
        try:
            await voltar_lobby(query, g['owner_id'])
        except Exception:
            await query.answer("⚠️ Não consegui voltar ao lobby. Tente de novo.",
                               show_alert=True)
            return
        jogos_velha.pop(tok, None)
        await query.answer()
        return

    if act == 'resign':
        if g['status'] != 'playing' or g.get('bot'):
            await query.answer("Nada a desistir aqui.")
            return
        if uid not in (g['x_id'], g['o_id']):
            await query.answer("Você não está nesse jogo!")
            return
        if uid == g['x_id']:
            wid, wnome, lid, lnome, quitter = g['o_id'], g['o_nome'], g['x_id'], g['x_nome'], g['x_nome']
        else:
            wid, wnome, lid, lnome, quitter = g['x_id'], g['x_nome'], g['o_id'], g['o_nome'], g['o_nome']
        g['status'] = 'over'
        g['resultado'] = (f"⭕❌ **Jogo da Velha**\n"
                          f"❌ {g['x_nome']}  vs  {g['o_nome']} ⭕\n\n"
                          f"🏳️ **{quitter}** desistiu! **{wnome}** venceu por W.O.! 🏆")
        g['placar_pendente'] = [[wid, wnome, 'v'], [lid, lnome, 'd']]
        g['placar_registrado'] = False
        g['placar_chave'] = uuid.uuid4().hex
        g['criado_em'] = time.time()
        await _registrar_placar(tok, g)
        if not await _editar_final(query, g, tok):
            await query.answer("Você desistiu. 🏳️")
        return

    if act == 'cancel':
        solo = g.get('bot', False)
        if g['status'] not in ('lobby', 'menu') and not (solo and g['status'] == 'playing'):
            await query.answer("Esse jogo já terminou.")
            return
        if uid != g['owner_id']:
            await query.answer("Só quem criou pode encerrar.")
            return
        if not await _registrar_placar(tok, g):
            await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                               show_alert=True)
            return
        if not await apagar_mensagem(query):
            await query.answer("⚠️ Não consegui encerrar o jogo. Tente de novo.",
                               show_alert=True)
            return
        jogos_velha.pop(tok, None)
        await query.answer("Jogo encerrado.")
        return

    if act == 'lobby':
        if g['status'] != 'over':
            await query.answer("Termine o jogo atual primeiro.")
            return
        if uid not in (g['x_id'], g['o_id']) or uid == BOT_ID:
            await query.answer("Só os jogadores podem voltar ao lobby.")
            return
        if not await _registrar_placar(tok, g):
            await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                               show_alert=True)
            return
        from lobby import voltar_lobby
        try:
            await voltar_lobby(query, uid)
        except Exception:
            await query.answer("⚠️ Não consegui voltar ao lobby. Tente de novo.",
                               show_alert=True)
            return
        jogos_velha.pop(tok, None)
        await query.answer()
        return

    if act == 'rematch':
        if g['status'] != 'over':
            await query.answer("Termine o jogo atual primeiro.")
            return
        if uid not in (g['x_id'], g['o_id']):
            await query.answer("Só os jogadores podem pedir revanche.")
            return
        if not await _registrar_placar(tok, g):
            await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                               show_alert=True)
            return
        anterior = dict(g)
        anterior['board'] = list(g['board'])
        anterior['placar_pendente'] = list(g.get('placar_pendente') or [])
        g['placar_registrado'] = False
        g['placar_chave'] = None
        g['x_id'], g['o_id'] = g['o_id'], g['x_id']
        g['x_nome'], g['o_nome'] = g['o_nome'], g['x_nome']
        g['board'] = [' '] * 9
        g['turn'] = 'X'
        g['status'] = 'playing'
        g['resultado'] = ''
        g['criado_em'] = time.time()
        bl0 = 'X' if g.get('x_id') == BOT_ID else 'O'
        if g.get('bot') and bl0 == 'X':
            g['board'][await asyncio.to_thread(_bot_move, g)] = 'X'
            _apos_jogada(g, registrar=False)
            await _registrar_placar(tok, g)
        try:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        except Exception as erro:
            if nao_modificada(erro):
                await query.answer()
                return
            g.clear()
            g.update(anterior)
            raise
        await query.answer("Revanche!")
        return

    if act.startswith('c'):
        try:
            pos = int(act[1:])
        except ValueError:
            await query.answer()
            return
        if not 0 <= pos <= 8:
            await query.answer()
            return
        if g['status'] == 'menu':
            await query.answer("Escolha o modo primeiro!", show_alert=True)
            return
        if g['status'] == 'lobby':
            await query.answer("Espere um oponente entrar primeiro!", show_alert=True)
            return
        if g['status'] == 'over':
            await query.answer("Jogo encerrado. Peça a revanche! 🔄")
            return
        if uid not in (g['x_id'], g['o_id']):
            await query.answer("Você não está nesse jogo! Use /jogar para criar o seu.")
            return
        vez_id = g['x_id'] if g['turn'] == 'X' else g['o_id']
        if uid != vez_id:
            await query.answer("Aguarde sua vez! 👀")
            return
        if g['board'][pos] != ' ':
            await query.answer("Casa ocupada! Escolha outra.")
            return

        g['board'][pos] = g['turn']
        g['criado_em'] = time.time()
        _apos_jogada(g, registrar=False)
        bl = 'X' if g.get('x_id') == BOT_ID else 'O'
        if g['status'] == 'playing' and g.get('bot') and g['turn'] == bl:
            g['board'][await asyncio.to_thread(_bot_move, g)] = bl
            _apos_jogada(g, registrar=False)
        if g['status'] == 'over':
            await _registrar_placar(tok, g)

        if g['status'] == 'over':
            if not await _editar_final(query, g, tok):
                await query.answer()
        else:
            try:
                await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
            except Exception as erro:
                if not nao_modificada(erro):
                    raise
            await query.answer()
        return

    await query.answer()


@proteger_flood
async def callback_velha(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    tok = None
    try:
        if query and query.data:
            _, tok, _ = query.data.split('_', 2)
    except Exception:
        tok = None
    if not tok:
        await _callback_velha_impl(update, context)
        return
    async with persistencia.travar(JOGOS_DB, tok):
        try:
            await _callback_velha_impl(update, context)
        finally:
            g = jogos_velha.get(tok)
            if g is None:
                if await asyncio.to_thread(_apagar_jogo, tok) is False:
                    await asyncio.to_thread(_apagar_jogo, tok)
            else:
                await asyncio.to_thread(_salvar_jogo, tok, g)
