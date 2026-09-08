"""Jogo da Velha via botões inline (tudo por botão, sem comandos extras).

/jogar abre o menu: Versus (2 pessoas), Solo (3 dificuldades),
Placar (com voltar) e Cancelar. Revanche troca X/O; Desistir dá W.O.
O bot arbitra: vez, casa ocupada, vitória, empate e placar.
"""
import os
import re
import time
import uuid
import random
import sqlite3
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

WINS = (
    (0, 1, 2), (3, 4, 5), (6, 7, 8),  # linhas
    (0, 3, 6), (1, 4, 7), (2, 5, 8),  # colunas
    (0, 4, 8), (2, 4, 6),             # diagonais
)
MARKS = {'X': '❌', 'O': '⭕', ' ': '⬜'}
DIFFS = {'facil': 'Fácil 🙂', 'normal': 'Normal 😐', 'impossivel': 'Impossível 💀'}
TTL_SEGUNDOS = 2 * 3600
MAX_JOGOS = 200
BOT_ID = 0

BASE_VELHA = os.path.dirname(os.path.abspath(__file__))
DB_VELHA = os.path.join(BASE_VELHA, "velha.db")

jogos_velha = {}


def _safe(nome):
    return re.sub(r'[*_`\[\]]', '', nome or 'Jogador')[:30]


def _novo_token():
    return uuid.uuid4().hex[:6]


def _limpar():
    agora = time.time()
    expirados = [t for t, g in jogos_velha.items() if agora - g.get('criado_em', agora) > TTL_SEGUNDOS]
    for t in expirados:
        jogos_velha.pop(t, None)
    while len(jogos_velha) > MAX_JOGOS:
        jogos_velha.pop(next(iter(jogos_velha)), None)


def _vencedor(board):
    for a, b, c in WINS:
        if board[a] != ' ' and board[a] == board[b] == board[c]:
            return board[a]
    return None


# ================= PLACAR =================

def _db():
    conn = sqlite3.connect(DB_VELHA)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS placar "
        "(user_id INTEGER PRIMARY KEY, nome TEXT, v INTEGER DEFAULT 0, "
        "d INTEGER DEFAULT 0, e INTEGER DEFAULT 0)"
    )
    return conn


def _reg(uid, nome, col):
    if not uid:
        return
    conn = _db()
    try:
        conn.execute(
            "INSERT INTO placar (user_id, nome, v, d, e) VALUES (?,?,0,0,0) "
            "ON CONFLICT(user_id) DO NOTHING", (uid, nome))
        conn.execute(f"UPDATE placar SET {col}={col}+1, nome=? WHERE user_id=?", (nome, uid))
        conn.commit()
    finally:
        conn.close()


def _apos_jogada(g):
    """Avalia tabuleiro: vitória / empate / troca o turno. Registra placar."""
    v = _vencedor(g['board'])
    if v:
        g['status'] = 'over'
        xv = v == 'X'
        nome_v = g['x_nome'] if xv else g['o_nome']
        g['resultado'] = (f"⭕❌ **Jogo da Velha**\n"
                          f"❌ {g['x_nome']}  vs  {g['o_nome']} ⭕\n\n"
                          f"🏆 **{nome_v}** venceu de {MARKS[v]}!")
        _reg(g['x_id'] if xv else g['o_id'], nome_v, 'v')
        _reg(g['o_id'] if xv else g['x_id'],
             g['o_nome'] if xv else g['x_nome'], 'd')
    elif ' ' not in g['board']:
        g['status'] = 'over'
        g['resultado'] = (f"⭕❌ **Jogo da Velha**\n"
                          f"❌ {g['x_nome']}  vs  {g['o_nome']} ⭕\n\n"
                          f"🤝 **Empate!** Ninguém vacilou.")
        _reg(g['x_id'], g['x_nome'], 'e')
        _reg(g['o_id'], g['o_nome'], 'e')
    else:
        g['turn'] = 'O' if g['turn'] == 'X' else 'X'


# ================= BOT (minimax) =================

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
    board, me, opp = g['board'], 'O', 'X'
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


# ================= TEXTO / TECLADO =================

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
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT nome, v, e, d FROM placar ORDER BY v DESC, e DESC LIMIT 10").fetchall()
    finally:
        conn.close()
    if not rows:
        return "🏆 **Placar da Velha**\n\nVazio — jogue uma partida!"
    linhas = ["🏆 **Placar da Velha**\n"]
    for i, (nome, v, e, d) in enumerate(rows, 1):
        medal = {1: '🥇', 2: '🥈', 3: '🥉'}.get(i, f"{i}.")
        linhas.append(f"{medal} {nome} — {v}V {e}E {d}D")
    return "\n".join(linhas)


# ================= COMANDOS =================

async def cmd_velha(update: Update, context: ContextTypes.DEFAULT_TYPE, query=None):
    """Com query (via lobby /jogar), reusa a mensagem do lobby."""
    if query is None and not update.message:
        return
    _limpar()
    user = query.from_user if query else update.effective_user
    tok = _novo_token()
    jogos_velha[tok] = {
        'x_id': user.id, 'x_nome': _safe(user.first_name),
        'o_id': None, 'o_nome': None,
        'board': [' '] * 9, 'turn': 'X',
        'status': 'menu', 'resultado': '',
        'bot': False, 'diff': 'normal',
        'criado_em': time.time(),
    }
    g = jogos_velha[tok]
    if query:
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
    else:
        await update.message.reply_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')


async def callback_velha(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    try:
        _, tok, act = query.data.split('_', 2)
    except ValueError:
        await query.answer()
        return

    g = jogos_velha.get(tok)
    if not g or time.time() - g.get('criado_em', 0) > TTL_SEGUNDOS:
        jogos_velha.pop(tok, None)
        await query.answer("Jogo expirado. Use /jogar para um novo.", show_alert=True)
        return

    uid = query.from_user.id
    nome = _safe(query.from_user.first_name)

    # ===== ESCOLHA DO MODO (tudo no botão) =====
    if act == 'mode_vs' or act in ('mode_facil', 'mode_normal', 'mode_impossivel'):
        if g['status'] != 'menu':
            await query.answer("Modo já escolhido.")
            return
        if uid != g['x_id']:
            await query.answer("Só quem criou escolhe o modo.")
            return
        if act == 'mode_vs':
            g['status'] = 'lobby'
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
            await query.answer("Modo versus! Aguardando oponente.")
        else:
            g['diff'] = {'mode_facil': 'facil', 'mode_normal': 'normal',
                         'mode_impossivel': 'impossivel'}[act]
            _iniciar_solo(g)
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
            await query.answer(f"Modo solo ({DIFFS[g['diff']]}). Você começa!")
        return

    # ===== ENTRAR (2P) =====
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
        g['o_id'] = uid
        g['o_nome'] = nome
        g['status'] = 'playing'
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer(f"Você entrou como ⭕! {g['x_nome']} começa.")
        return

    # ===== PLACAR (inline, com voltar) =====
    if act == 'placar':
        await query.edit_message_text(
            _texto_placar(),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔙 Voltar", callback_data=f"vh_{tok}_pback"),
            ]]),
            parse_mode='Markdown')
        await query.answer()
        return

    if act == 'pback':
        if g['status'] == 'menu':
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        else:
            from lobby import texto_lobby, teclado_lobby
            await query.edit_message_text(
                texto_lobby(), reply_markup=teclado_lobby(), parse_mode='Markdown')
        await query.answer()
        return

    if act == 'back':
        if g['status'] not in ('menu', 'lobby'):
            await query.answer("Esse menu já virou jogo.")
            return
        if uid != g['x_id']:
            await query.answer("Só quem chamou pode voltar ao lobby.")
            return
        from lobby import texto_lobby, teclado_lobby
        await query.edit_message_text(
            texto_lobby(), reply_markup=teclado_lobby(), parse_mode='Markdown')
        await query.answer()
        return

    # ===== DESISTIR (versus em andamento: quem toca perde por W.O.) =====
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
        _reg(wid, wnome, 'v')
        _reg(lid, lnome, 'd')
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer("Você desistiu. 🏳️")
        return

    # ===== SOLO a partir do lobby =====
    if act in ('solo_facil', 'solo_impossivel'):
        if g['status'] != 'lobby':
            await query.answer("Esse jogo já começou.")
            return
        if uid != g['x_id']:
            await query.answer("Só quem criou escolhe o modo.")
            return
        g['diff'] = 'facil' if act == 'solo_facil' else 'impossivel'
        _iniciar_solo(g)
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer(f"Modo solo ({DIFFS[g['diff']]}). Você começa!")
        return

    # ===== CANCELAR / ENCERRAR =====
    if act == 'cancel':
        solo = g.get('bot', False)
        if g['status'] not in ('lobby', 'menu') and not (solo and g['status'] == 'playing'):
            await query.answer("Esse jogo já terminou.")
            return
        if uid != g['x_id']:
            await query.answer("Só quem criou pode encerrar.")
            return
        jogos_velha.pop(tok, None)
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.answer("Jogo encerrado.")
        return

    # ===== VOLTAR AO LOBBY (só quem chamou) =====
    if act == 'lobby':
        if uid != g['x_id']:
            await query.answer("Só quem chamou pode voltar ao lobby.")
            return
        from lobby import texto_lobby, teclado_lobby
        await query.edit_message_text(
            texto_lobby(), reply_markup=teclado_lobby(), parse_mode='Markdown')
        await query.answer()
        return

    # ===== REVANCHE (troca X/O, mantém modo e dificuldade) =====
    if act == 'rematch':
        if g['status'] != 'over':
            await query.answer("Termine o jogo atual primeiro.")
            return
        if uid not in (g['x_id'], g['o_id']):
            await query.answer("Só os jogadores podem pedir revanche.")
            return
        g['x_id'], g['o_id'] = g['o_id'], g['x_id']
        g['x_nome'], g['o_nome'] = g['o_nome'], g['x_nome']
        if g.get('bot'):
            # Humano sempre de ❌ no solo (bot de ⭕)
            if g['x_id'] == BOT_ID:
                g['x_id'], g['o_id'] = g['o_id'], g['x_id']
                g['x_nome'], g['o_nome'] = g['o_nome'], g['x_nome']
        g['board'] = [' '] * 9
        g['turn'] = 'X'
        g['status'] = 'playing'
        g['resultado'] = ''
        g['criado_em'] = time.time()
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer("Revanche!")
        return

    # ===== JOGADA (c0..c8) =====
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
            await query.answer("Jogo encerrado. Peça revanche! 🔄")
            return
        if uid not in (g['x_id'], g['o_id']):
            await query.answer("Você não está nesse jogo! Use /jogar p/ criar o seu.")
            return
        vez_id = g['x_id'] if g['turn'] == 'X' else g['o_id']
        if uid != vez_id:
            await query.answer("Aguarde sua vez! 👀")
            return
        if g['board'][pos] != ' ':
            await query.answer("Casa ocupada! Escolha outra.")
            return

        g['board'][pos] = g['turn']
        _apos_jogada(g)
        # Resposta do bot no modo solo
        if g['status'] == 'playing' and g.get('bot') and g['turn'] == 'O':
            g['board'][_bot_move(g)] = 'O'
            _apos_jogada(g)

        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer()
        return

    await query.answer()
