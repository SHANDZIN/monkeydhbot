"""Damas brasileiras 100% inline (versus 2P ou solo vs bot).

/jogar abre o menu: Versus, Solo (Fácil/Normal/Impossível) e Cancelar.
Regras: captura obrigatória, pedra captura p/ frente e p/ trás,
promove a dama voadora no fim, vence quem captura tudo ou trava o rival.
Toque na peça (amarelo) -> destinos verdes -> toque p/ mover.
"""
import re
import os
import time
import uuid
import random
import sqlite3
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

# Peças: 'w' = azul (criador/humano, anda p/ cima), 'b' = vermelho.
# Tabuleiro P&B clássico; cor só nas peças (🔵/🔴 pedra, 🔷/♦️ dama).
PECAS = {'w': '🔵', 'b': '🔴', 'W': '🔷', 'B': '♦️'}
CLARA, ESCURA = '⬜', '⬛'
DESTINO, SELEC = '🟢', '🟡'
DIAG = ((-1, -1), (-1, 1), (1, -1), (1, 1))

TTL_SEGUNDOS = 2 * 3600
MAX_JOGOS = 200
SEM_CAPTURA_MAX = 80  # meias-jogadas sem captura/promoção = empate

BASE_DAMAS = os.path.dirname(os.path.abspath(__file__))
DB_DAMAS = os.path.join(BASE_DAMAS, "damas.db")

jogos_damas = {}


def _db():
    conn = sqlite3.connect(DB_DAMAS)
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


def _ids(g, lado):
    """((id,nome) vencedor, (id,nome) perdedor) p/ quem jogou `lado`."""
    if lado == 'w':
        return (g['w_id'], g['w_nome']), (g['b_id'], g['b_nome'])
    return (g['b_id'], g['b_nome']), (g['w_id'], g['w_nome'])


def _texto_placar():
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT nome, v, e, d FROM placar ORDER BY v DESC, e DESC LIMIT 10").fetchall()
    finally:
        conn.close()
    if not rows:
        return "🏆 **Placar das Damas**\n\nVazio — jogue uma partida!"
    linhas = ["🏆 **Placar das Damas**\n"]
    for i, (nome, v, e, d) in enumerate(rows, 1):
        medal = {1: '🥇', 2: '🥈', 3: '🥉'}.get(i, f"{i}.")
        linhas.append(f"{medal} {nome} — {v}V {e}E {d}D")
    return "\n".join(linhas)


def _safe(nome):
    return re.sub(r'[*_`\[\]]', '', nome or 'Jogador')[:30]


def _novo_token():
    return uuid.uuid4().hex[:6]


def _limpar():
    agora = time.time()
    for t in [t for t, g in jogos_damas.items() if agora - g.get('criado_em', agora) > TTL_SEGUNDOS]:
        jogos_damas.pop(t, None)
    while len(jogos_damas) > MAX_JOGOS:
        jogos_damas.pop(next(iter(jogos_damas)), None)


def _rc(pos):
    return divmod(pos, 8)


def _pos(r, c):
    return r * 8 + c if 0 <= r < 8 and 0 <= c < 8 else -1


def _escura(r, c):
    return (r + c) % 2 == 1


def _tabuleiro_novo():
    b = [' '] * 64
    for r in range(8):
        for c in range(8):
            if not _escura(r, c):
                continue
            if r < 3:
                b[_pos(r, c)] = 'b'
            elif r > 4:
                b[_pos(r, c)] = 'w'
    return b


def _dono(p):
    return p.lower() if p in ('w', 'b', 'W', 'B') else None


def _gen_passos(board, lado, travada=None):
    """Passos legais: (de, para, capturada|None). Captura é obrigatória."""
    capts, calmas = [], []
    pecas = [travada] if travada is not None else [
        i for i, p in enumerate(board) if _dono(p) == lado]
    for fr in pecas:
        r, c = _rc(fr)
        p = board[fr]
        rei = p in ('W', 'B')
        if rei:
            for dr, dc in DIAG:
                rr, cc, achou = r + dr, c + dc, -1
                while 0 <= rr < 8 and 0 <= cc < 8 and _escura(rr, cc):
                    q = board[_pos(rr, cc)]
                    if q == ' ' and achou == -1:
                        if travada is None:
                            calmas.append((fr, _pos(rr, cc), None))
                    elif q == ' ' and achou != -1:
                        capts.append((fr, _pos(rr, cc), achou))
                    elif _dono(q) == lado:
                        break
                    else:
                        if achou != -1:
                            break
                        achou = _pos(rr, cc)
                    rr, cc = rr + dr, cc + dc
        else:
            fwd = -1 if lado == 'w' else 1
            for dr, dc in ((fwd, -1), (fwd, 1)):
                t = _pos(r + dr, c + dc)
                if t != -1 and board[t] == ' ' and travada is None:
                    calmas.append((fr, t, None))
            for dr, dc in DIAG:  # pedra captura p/ frente e p/ trás
                m, t = _pos(r + dr, c + dc), _pos(r + 2 * dr, c + 2 * dc)
                if t != -1 and board[m] != ' ' and _dono(board[m]) not in (None, lado) \
                        and board[t] == ' ':
                    capts.append((fr, t, m))
    if travada is not None:
        return capts
    return capts if capts else calmas


def _aplica(board, passo, lado):
    fr, to, cap = passo
    p = board[fr]
    board[fr] = ' '
    board[to] = p
    if cap is not None:
        board[cap] = ' '
    promoveu = False
    if p == 'w' and to // 8 == 0:
        board[to] = 'W'
        promoveu = True
    elif p == 'b' and to // 8 == 7:
        board[to] = 'B'
        promoveu = True
    return promoveu


def _conta(board, lado):
    return sum(1 for p in board if _dono(p) == lado)


def _outro(lado):
    return 'b' if lado == 'w' else 'w'


# ================= BOT (minimax) =================

_PESO = {'w': 100, 'b': 100, 'W': 275, 'B': 275}


def _avalia(board, eu):
    s = 0.0
    for i, p in enumerate(board):
        d = _dono(p)
        if not d:
            continue
        r, c = _rc(i)
        v = _PESO[p]
        if p in ('w', 'b'):
            v += (7 - r) * 4 if p == 'w' else r * 4
        else:
            v += (3.5 - abs(3.5 - r) - abs(3.5 - c)) * 2
        s += v if d == eu else -v
    return s


def _proximo(board, lado, to, capturou, promoveu):
    if promoveu:  # promoção encerra o lance
        return _outro(lado), None
    if capturou and _gen_passos(board, lado, travada=to):
        return lado, to  # segue capturando com a mesma peça
    return _outro(lado), None


def _busca(board, lado, travada, prof, alfa, beta, eu, nos):
    passos = _gen_passos(board, lado, travada)
    if not passos:
        return (-100000 if lado == eu else 100000)
    if prof <= 0 or nos[0] > 40000:
        return _avalia(board, eu)
    cap_first = sorted(passos, key=lambda s: s[2] is None)
    if lado == eu:
        val = -10**9
        for st in cap_first:
            snap = (board[st[0]], board[st[1]], board[st[2]] if st[2] is not None else None)
            prom = _aplica(board, st, lado)
            nt, nl = _proximo(board, lado, st[1], st[2] is not None, prom)
            nos[0] += 1
            val = max(val, _busca(board, nt, nl, prof - 1, alfa, beta, eu, nos))
            board[st[0]], board[st[1]] = snap[0], snap[1]
            if st[2] is not None:
                board[st[2]] = snap[2]
            alfa = max(alfa, val)
            if alfa >= beta:
                break
        return val
    val = 10**9
    for st in cap_first:
        snap = (board[st[0]], board[st[1]], board[st[2]] if st[2] is not None else None)
        prom = _aplica(board, st, lado)
        nt, nl = _proximo(board, lado, st[1], st[2] is not None, prom)
        nos[0] += 1
        val = min(val, _busca(board, nt, nl, prof - 1, alfa, beta, eu, nos))
        board[st[0]], board[st[1]] = snap[0], snap[1]
        if st[2] is not None:
            board[st[2]] = snap[2]
        beta = min(beta, val)
        if alfa >= beta:
            break
    return val


def _jogada_bot(g):
    board, eu, adv = g['board'], 'b', 'w'
    passos = _gen_passos(board, eu, g.get('travada'))
    d = g.get('diff', 'normal')
    if d == 'facil' or (d == 'normal' and random.random() < 0.35):
        return random.choice(passos)
    prof = 2 if d == 'normal' else 4
    best, opts, nos = -10**9, [], [0]
    for st in sorted(passos, key=lambda s: s[2] is None):
        snap = (board[st[0]], board[st[1]], board[st[2]] if st[2] is not None else None)
        prom = _aplica(board, st, eu)
        nt, nl = _proximo(board, eu, st[1], st[2] is not None, prom)
        nos[0] += 1
        v = _busca(board, nt, nl, prof - 1, -10**9, 10**9, eu, nos)
        board[st[0]], board[st[1]] = snap[0], snap[1]
        if st[2] is not None:
            board[st[2]] = snap[2]
        if v > best:
            best, opts = v, [st]
        elif v == best:
            opts.append(st)
    return random.choice(opts)


# ================= ESTADO / REGRAS =================

def _fim_de_turno(g, lado_que_jogou):
    """Após o turno passar: vitória de quem jogou? Retorna texto ou None."""
    adv = _outro(lado_que_jogou)
    if _conta(g['board'], adv) == 0:
        return True
    if not _gen_passos(g['board'], adv):
        return True
    return False


def _texto_resultado(g, vencedor_lado, motivo):
    nw = g['w_nome'] if vencedor_lado == 'w' else g['b_nome']
    return (f"🎲 **Damas**\n"
            f"🔵 {g['w_nome']}  vs  {g['b_nome']} 🔴\n\n"
            f"🏆 **{nw}** venceu! _{motivo}_")


def _texto(g):
    if g['status'] == 'menu':
        return (f"🎲 **Damas Brasileiras**\n\n"
                f"**{g['w_nome']}**, escolha o modo:\n"
                f"_Captura obrigatória • pedra promove a dama voadora 👑_")
    if g['status'] == 'lobby':
        return (f"🎲 **Damas Brasileiras**\n\n"
                f"🔵 **{g['w_nome']}** espera um oponente!\n"
                f"Quem entrar joga de 🔴 (e o 🔵 começa).")
    if g['status'] == 'over':
        return g['resultado']
    vez_nome = g['w_nome'] if g['turn'] == 'w' else g['b_nome']
    marca = '🔵' if g['turn'] == 'w' else '🔴'
    titulo = f" _{DIFFS[g['diff']]}_" if g.get('bot') else ""
    linhas = [f"🎲 **Damas**{titulo}",
               f"🔵 {g['w_nome']} ({_conta(g['board'], 'w')})  vs  "
               f"({ _conta(g['board'], 'b')}) {g['b_nome']} 🔴",
               f"👉 Vez de **{vez_nome}** {marca}"]
    if g.get('travada') is not None:
        linhas.append("⛓️ Continue a captura com a mesma peça!")
    elif _gen_passos(g['board'], g['turn']) and \
            any(s[2] is not None for s in _gen_passos(g['board'], g['turn'])):
        linhas.append("⚠️ Captura obrigatória!")
    return "\n".join(linhas)


DIFFS = {'facil': 'Fácil 🙂', 'normal': 'Normal 😐', 'impossivel': 'Impossível 💀'}


def _teclado(g, tok):
    if g['status'] == 'menu':
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("👥 Versus (2 jogadores)", callback_data=f"dm_{tok}_mode_vs")],
            [InlineKeyboardButton("🤖 Solo: Fácil", callback_data=f"dm_{tok}_mode_facil")],
            [InlineKeyboardButton("🤖 Solo: Normal", callback_data=f"dm_{tok}_mode_normal")],
            [InlineKeyboardButton("🤖 Solo: Impossível", callback_data=f"dm_{tok}_mode_impossivel")],
            [InlineKeyboardButton("🏆 Placar", callback_data=f"dm_{tok}_placar")],
            [InlineKeyboardButton("🔙 Lobby", callback_data=f"dm_{tok}_back")],
        ])
    if g['status'] == 'lobby':
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Entrar no jogo", callback_data=f"dm_{tok}_join")],
            [InlineKeyboardButton("🔙 Lobby", callback_data=f"dm_{tok}_back")],
        ])
    if g['status'] == 'over':
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Revanche (troca as cores)", callback_data=f"dm_{tok}_rematch")],
            [InlineKeyboardButton("🎮 Lobby", callback_data=f"dm_{tok}_lobby")],
        ])
    sel = g.get('sel')
    dests = set()
    if sel is not None:
        for fr, to, _ in _gen_passos(g['board'], g['turn'],
                                     travada=g.get('travada') if sel == g.get('travada') else None):
            if fr == sel:
                dests.add(to)
    kb = []
    for r in range(8):
        row = []
        for c in range(8):
            pos = _pos(r, c)
            if not _escura(r, c):
                row.append(InlineKeyboardButton(CLARA, callback_data=f"dm_{tok}_x"))
                continue
            if pos == sel:
                row.append(InlineKeyboardButton(SELEC, callback_data=f"dm_{tok}_s{pos}"))
            elif pos in dests:
                row.append(InlineKeyboardButton(DESTINO, callback_data=f"dm_{tok}_s{pos}"))
            else:
                p = g['board'][pos]
                row.append(InlineKeyboardButton(PECAS.get(p, ESCURA), callback_data=f"dm_{tok}_s{pos}"))
        kb.append(row)
    kb.append([InlineKeyboardButton(
        "🚫 Encerrar" if g.get('bot') else "🏳️ Desistir",
        callback_data=f"dm_{tok}_cancel" if g.get('bot') else f"dm_{tok}_resign")])
    return InlineKeyboardMarkup(kb)


def _iniciar_solo(g):
    g['b_id'] = 0
    g['b_nome'] = 'MonkeyBot 🤖'
    g['bot'] = True
    g['status'] = 'playing'


def _fazer_passo(g, passo):
    """Executa o passo; retorna True se o turno passou (ou o jogo acabou)."""
    lado = g['turn']
    prom = _aplica(g['board'], passo, lado)
    capturou = passo[2] is not None
    g['sel'] = None
    if capturou or prom:
        g['sem_cap'] = 0
    else:
        g['sem_cap'] = g.get('sem_cap', 0) + 1
    if g['sem_cap'] >= SEM_CAPTURA_MAX:
        g['status'] = 'over'
        g['resultado'] = (f"🎲 **Damas**\n🤝 **Empate!** 40 lances sem captura.")
        _reg(g['w_id'], g['w_nome'], 'e')
        _reg(g['b_id'], g['b_nome'], 'e')
        return True
    if prom:
        g['turn'], g['travada'] = _outro(lado), None
    elif capturou and _gen_passos(g['board'], lado, travada=passo[1]):
        g['travada'] = passo[1]
        g['sel'] = passo[1]
        return False
    else:
        g['turn'], g['travada'] = _outro(lado), None
    if _fim_de_turno(g, lado):
        motivo = 'sem peças' if _conta(g['board'], _outro(lado)) == 0 else 'travou o rival'
        g['status'] = 'over'
        g['resultado'] = _texto_resultado(g, lado, motivo)
        (wid, wnome), (lid, lnome) = _ids(g, lado)
        _reg(wid, wnome, 'v')
        _reg(lid, lnome, 'd')
    return True


# ================= COMANDOS =================

async def cmd_damas(update: Update, context: ContextTypes.DEFAULT_TYPE, query=None):
    """Com query (via lobby /jogar), reusa a mensagem do lobby."""
    if query is None and not update.message:
        return
    _limpar()
    user = query.from_user if query else update.effective_user
    tok = _novo_token()
    jogos_damas[tok] = {
        'w_id': user.id, 'w_nome': _safe(user.first_name),
        'b_id': None, 'b_nome': None,
        'board': _tabuleiro_novo(), 'turn': 'w',
        'sel': None, 'travada': None, 'sem_cap': 0,
        'status': 'menu', 'resultado': '',
        'bot': False, 'diff': 'normal',
        'criado_em': time.time(),
    }
    g = jogos_damas[tok]
    if query:
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
    else:
        await update.message.reply_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')


async def callback_damas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    try:
        _, tok, act = query.data.split('_', 2)
    except ValueError:
        await query.answer()
        return

    g = jogos_damas.get(tok)
    if not g or time.time() - g.get('criado_em', 0) > TTL_SEGUNDOS:
        jogos_damas.pop(tok, None)
        await query.answer("Jogo expirado. Use /jogar para um novo.", show_alert=True)
        return

    uid = query.from_user.id

    if act == 'x':
        await query.answer()
        return

    # ===== MODO =====
    if act == 'mode_vs' or act in ('mode_facil', 'mode_normal', 'mode_impossivel'):
        if g['status'] != 'menu':
            await query.answer("Modo já escolhido.")
            return
        if uid != g['w_id']:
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

    # ===== ENTRAR =====
    if act == 'join':
        if g['status'] == 'menu':
            await query.answer("Escolha o modo primeiro!", show_alert=True)
            return
        if g['status'] != 'lobby':
            await query.answer("Esse jogo já começou.")
            return
        if uid == g['w_id']:
            await query.answer("Espere um oponente entrar! Você é o 🔵.", show_alert=True)
            return
        g['b_id'] = uid
        g['b_nome'] = _safe(query.from_user.first_name)
        g['status'] = 'playing'
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer(f"Você entrou como 🔴! {g['w_nome']} começa.")
        return

    # ===== CANCELAR / ENCERRAR =====
    if act == 'cancel':
        solo = g.get('bot', False)
        if g['status'] not in ('lobby', 'menu') and not (solo and g['status'] == 'playing'):
            await query.answer("Esse jogo já terminou.")
            return
        if uid != g['w_id']:
            await query.answer("Só quem criou pode encerrar.")
            return
        jogos_damas.pop(tok, None)
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.answer("Jogo encerrado.")
        return

    # ===== PLACAR (inline, com voltar) =====
    if act == 'placar':
        await query.edit_message_text(
            _texto_placar(),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔙 Voltar", callback_data=f"dm_{tok}_pback"),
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
        if uid != g['w_id']:
            await query.answer("Só quem chamou pode voltar ao lobby.")
            return
        from lobby import texto_lobby, teclado_lobby
        await query.edit_message_text(
            texto_lobby(), reply_markup=teclado_lobby(), parse_mode='Markdown')
        await query.answer()
        return

    # ===== DESISTIR (versus: W.O.) =====
    if act == 'resign':
        if g['status'] != 'playing' or g.get('bot'):
            await query.answer("Nada a desistir aqui.")
            return
        if uid not in (g['w_id'], g['b_id']):
            await query.answer("Você não está nesse jogo!")
            return
        lado_q = 'w' if uid == g['w_id'] else 'b'
        lado_v = _outro(lado_q)
        quitter = g['w_nome'] if lado_q == 'w' else g['b_nome']
        g['status'] = 'over'
        g['resultado'] = _texto_resultado(g, lado_v, f"W.O. ({quitter} desistiu)")
        (wid, wnome), (lid, lnome) = _ids(g, lado_v)
        _reg(wid, wnome, 'v')
        _reg(lid, lnome, 'd')
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer("Você desistiu. 🏳️")
        return

    # ===== VOLTAR AO LOBBY (só quem chamou) =====
    if act == 'lobby':
        if uid != g['w_id']:
            await query.answer("Só quem chamou pode voltar ao lobby.")
            return
        from lobby import texto_lobby, teclado_lobby
        await query.edit_message_text(
            texto_lobby(), reply_markup=teclado_lobby(), parse_mode='Markdown')
        await query.answer()
        return

    # ===== REVANCHE (troca as cores) =====
    if act == 'rematch':
        if g['status'] != 'over':
            await query.answer("Termine o jogo atual primeiro.")
            return
        if uid not in (g['w_id'], g['b_id']):
            await query.answer("Só os jogadores podem pedir revanche.")
            return
        g['w_id'], g['b_id'] = g['b_id'], g['w_id']
        g['w_nome'], g['b_nome'] = g['b_nome'], g['w_nome']
        if g.get('bot') and g['w_id'] == 0:
            g['w_id'], g['b_id'] = g['b_id'], g['w_id']
            g['w_nome'], g['b_nome'] = g['b_nome'], g['w_nome']
        g['board'] = _tabuleiro_novo()
        g['turn'] = 'w'
        g['sel'] = None
        g['travada'] = None
        g['sem_cap'] = 0
        g['status'] = 'playing'
        g['resultado'] = ''
        g['criado_em'] = time.time()
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer("Revanche! Cores trocadas.")
        return

    # ===== TOQUE NO TABULEIRO =====
    if act.startswith('s'):
        try:
            pos = int(act[1:])
        except ValueError:
            await query.answer()
            return
        if g['status'] == 'menu':
            await query.answer("Escolha o modo primeiro!", show_alert=True)
            return
        if g['status'] != 'playing':
            await query.answer("Jogo encerrado. Peça revanche! 🔄")
            return
        meu_lado = 'w' if uid == g['w_id'] else ('b' if uid == g['b_id'] else None)
        if meu_lado is None:
            await query.answer("Você não está nesse jogo! Use /jogar p/ criar o seu.")
            return
        if meu_lado != g['turn']:
            await query.answer("Aguarde sua vez! 👀")
            return

        trav = g.get('travada')
        passos = _gen_passos(g['board'], g['turn'], travada=trav)
        por_origem = {}
        for fr, to, cap in passos:
            por_origem.setdefault(fr, []).append((to, cap))

        if trav is not None and pos != trav and pos not in [t for _, t, _ in passos]:
            await query.answer("⛓️ Continue a captura com a mesma peça!")
            return

        # Toque num destino da peça selecionada -> move
        if g.get('sel') is not None:
            for to, cap in por_origem.get(g['sel'], []):
                if to == pos:
                    _fazer_passo(g, (g['sel'], to, cap))
                    g['sel'] = g.get('travada')
                    # Vez do bot no solo (repete enquanto ele segue capturando)
                    while g['status'] == 'playing' and g.get('bot') and g['turn'] == 'b':
                        if not _gen_passos(g['board'], 'b', g.get('travada')):
                            break
                        _fazer_passo(g, _jogada_bot(g))
                        g['sel'] = None
                    await query.edit_message_text(
                        _texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
                    await query.answer()
                    return
        # Toque na própria peça -> seleciona (ou desseleciona)
        if pos == g.get('sel'):
            g['sel'] = trav
            await query.edit_message_text(
                _texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
            await query.answer()
            return
        if pos in por_origem:
            g['sel'] = pos
            await query.edit_message_text(
                _texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
            await query.answer("Peça selecionada — toque no 🟢.")
            return
        if 0 <= pos < 64 and _dono(g['board'][pos]) == meu_lado:
            await query.answer("Essa peça não tem lance — veja a captura obrigatória! ⚠️")
        else:
            await query.answer("Toque numa peça sua! 🔵🔴")
        return

    await query.answer()
