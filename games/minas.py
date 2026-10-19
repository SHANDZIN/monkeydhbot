"""Campo minado 5x5 solo inline: bandeiras, timer e top 5."""
import os
import logging
import asyncio
import time
import uuid
import random
import sqlite3
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
from games import safe_name as _safe

TAM = 5
NMINAS = 5
TTL_SEGUNDOS = 2 * 3600
MAX_JOGOS = 200

BASE_MINAS = os.path.dirname(os.path.abspath(__file__))
DB_MINAS = os.path.join(BASE_MINAS, "minas.db")

jogos_minas = {}
logger = logging.getLogger(__name__)


def _novo_token():
    return uuid.uuid4().hex[:6]


def _limpar():
    agora = time.time()
    for t in [t for t, g in jogos_minas.items() if agora - g.get('criado_em', agora) > TTL_SEGUNDOS]:
        jogos_minas.pop(t, None)
    while len(jogos_minas) > MAX_JOGOS:
        jogos_minas.pop(next(iter(jogos_minas)), None)


def _vizinhos(pos):
    r, c = divmod(pos, TAM)
    out = []
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr == 0 and dc == 0:
                continue
            rr, cc = r + dr, c + dc
            if 0 <= rr < TAM and 0 <= cc < TAM:
                out.append(rr * TAM + cc)
    return out


def _plantar(g, livre):
    cells = [p for p in range(TAM * TAM) if p != livre]
    g['minas'] = set(random.sample(cells, NMINAS))


def _db():
    conn = sqlite3.connect(DB_MINAS, timeout=0.5)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS placar (user_id INTEGER PRIMARY KEY, nome TEXT, segundos INTEGER)")
    except BaseException:
        conn.close()
        raise
    return conn


def _top5():
    conn = _db()
    try:
        return conn.execute(
            "SELECT nome, segundos FROM placar ORDER BY segundos LIMIT 5").fetchall()
    finally:
        conn.close()


def _salva_recorde(uid, nome, segundos):
    conn = _db()
    try:
        cursor = conn.execute(
            "INSERT INTO placar (user_id, nome, segundos) VALUES (?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET nome=excluded.nome, segundos=excluded.segundos "
            "WHERE excluded.segundos < placar.segundos", (uid, nome, segundos))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def _texto_placar():
    try:
        rows = _top5()
    except sqlite3.Error:
        logger.exception('Falha ao consultar o placar do minado')
        return '⚠️ Não consegui consultar o placar agora. Tente novamente.'
    if not rows:
        return "🏆 **Minado — Top 5**\n\nVazio — jogue uma partida!"
    linhas = ["🏆 **Minado — Top 5** _(menor tempo)_\n"]
    for i, (nome, segundos) in enumerate(rows, 1):
        nome = _safe(nome)
        medal = {1: '🥇', 2: '🥈', 3: '🥉'}.get(i, f"{i}.")
        linhas.append(f"{medal} {nome} — {_segs_fmt(segundos)}")
    return "\n".join(linhas)


def _segs_fmt(s):
    return f"{s // 60}:{s % 60:02d}" if s >= 60 else f"{s}s"


def _tempo(g):
    return int(time.time() - g['inicio'])


def _texto(g):
    if g['status'] == 'menu':
        return ("💣 **Campo Minado** (5x5, 5 minas)\n\n"
                f"**{g['nome']}**, ache tudo sem explodir!")
    if g['status'] == 'over':
        return g['resultado']
    return (f"💣 **Campo Minado**\n"
            f"👤 {g['nome']} • 🚩 {len(g['flags'])}/{NMINAS} • ⏱️ {_segs_fmt(_tempo(g))}")


def _rotulo(g, pos):
    if pos in g['flags']:
        return "🚩"
    if pos not in g['abertas']:
        return "🟦"
    if pos in (g['minas'] or set()):
        return "💥"
    n = sum(1 for v in _vizinhos(pos) if v in (g['minas'] or set()))
    return str(n) if n else "⬜"


def _teclado(g, tok):
    if g['status'] == 'menu':
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("▶️ Jogar", callback_data=f"mi_{tok}_go")],
            [InlineKeyboardButton("🏆 Placar", callback_data=f"mi_{tok}_placar")],
            [InlineKeyboardButton("🔙 Lobby", callback_data=f"mi_{tok}_back")],
        ])
    if g['status'] == 'over':
        fim = g.get('minas') or set()
        kb = []
        for r in range(TAM):
            row = []
            for c in range(TAM):
                pos = r * TAM + c
                if pos in fim and pos not in g['abertas']:
                    row.append(InlineKeyboardButton("💣", callback_data=f"mi_{tok}_x"))
                else:
                    row.append(InlineKeyboardButton(_rotulo(g, pos), callback_data=f"mi_{tok}_x"))
            kb.append(row)
        kb.append([InlineKeyboardButton("🔄 Novo jogo", callback_data=f"mi_{tok}_go")])
        kb.append([InlineKeyboardButton("🎮 Lobby", callback_data=f"mi_{tok}_lobby")])
        return InlineKeyboardMarkup(kb)
    kb = []
    for r in range(TAM):
        kb.append([InlineKeyboardButton(_rotulo(g, r * TAM + c),
                                        callback_data=f"mi_{tok}_s{r * TAM + c}")
                   for c in range(TAM)])
    kb.append([InlineKeyboardButton(
        f"🚩 Bandeira: {'ON' if g['flag'] else 'OFF'}", callback_data=f"mi_{tok}_flag")])
    kb.append([InlineKeyboardButton("🚫 Encerrar", callback_data=f"mi_{tok}_cancel")])
    return InlineKeyboardMarkup(kb)


async def cmd_minas(update: Update, context: ContextTypes.DEFAULT_TYPE, query=None):
    if query is None and not update.message:
        return
    _limpar()
    user = query.from_user if query else update.effective_user
    if not user:
        return
    tok = _novo_token()
    jogos_minas[tok] = {
        'uid': user.id, 'nome': _safe(user.first_name),
        'minas': None, 'abertas': set(), 'flags': set(), 'flag': False,
        'inicio': time.time(), 'status': 'menu', 'resultado': '',
        'criado_em': time.time(),
    }
    g = jogos_minas[tok]
    if query:
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
    else:
        await update.message.reply_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')


def _iniciar(g):
    g['minas'] = None
    g['abertas'] = set()
    g['flags'] = set()
    g['flag'] = False
    g['inicio'] = time.time()
    g['criado_em'] = g['inicio']
    g['status'] = 'playing'
    g['resultado'] = ''


def _revelar(g, pos, ver):
    if pos in g['abertas'] or pos in g['flags']:
        return
    g['abertas'].add(pos)
    if ver == 0:
        for v in _vizinhos(pos):
            if v not in g['abertas'] and v not in (g['minas'] or set()):
                _revelar(g, v, sum(1 for w in _vizinhos(v) if w in (g['minas'] or set())))


async def callback_minas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        _, tok, act = query.data.split('_', 2)
    except ValueError:
        await query.answer()
        return

    g = jogos_minas.get(tok)
    if not g or time.time() - g.get('criado_em', 0) > TTL_SEGUNDOS:
        jogos_minas.pop(tok, None)
        await query.answer("Jogo expirado. Use /jogar para um novo.", show_alert=True)
        return

    uid = query.from_user.id

    if act == 'x':
        await query.answer()
        return

    if act == 'go':
        if uid != g['uid']:
            await query.answer("Só quem chamou pode jogar.")
            return
        if g['status'] not in ('menu', 'over'):
            await query.answer("O jogo já começou.")
            return
        _iniciar(g)
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer("Boa sorte! 🍀")
        return

    if act == 'placar':
        if uid != g['uid'] or g['status'] != 'menu':
            await query.answer("Abra o placar pelo menu do seu jogo.")
            return
        await query.edit_message_text(
            await asyncio.to_thread(_texto_placar),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔙 Voltar", callback_data=f"mi_{tok}_pback"),
            ]]),
            parse_mode='Markdown')
        await query.answer()
        return

    if act == 'pback':
        if g['status'] != 'menu':
            await query.answer("O jogo já começou.")
            return
        if uid != g['uid']:
            await query.answer("Só quem chamou pode usar este menu.")
            return
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer()
        return

    if act == 'back':
        if g['status'] != 'menu':
            await query.answer("Esse menu já virou jogo.")
            return
        if uid != g['uid']:
            await query.answer("Só quem chamou pode voltar ao lobby.")
            return
        from lobby import voltar_lobby
        jogos_minas.pop(tok, None)
        await voltar_lobby(query, g['uid'])
        await query.answer()
        return

    if act == 'cancel':
        if uid != g['uid']:
            await query.answer("Só quem criou pode encerrar.")
            return
        jogos_minas.pop(tok, None)
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.answer("Jogo encerrado.")
        return

    if act == 'lobby':
        if g['status'] != 'over':
            await query.answer("Termine o jogo atual primeiro.")
            return
        if uid != g['uid']:
            await query.answer("Só quem chamou pode voltar ao lobby.")
            return
        from lobby import voltar_lobby
        jogos_minas.pop(tok, None)
        await voltar_lobby(query, g['uid'])
        await query.answer()
        return

    if act == 'flag':
        if g['status'] != 'playing':
            await query.answer("Jogo encerrado. Inicie um novo jogo! 🔄")
            return
        if uid != g['uid']:
            await query.answer("Esse jogo é de outra pessoa! Use /jogar para o seu.", show_alert=True)
            return
        g['flag'] = not g['flag']
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer(f"Modo bandeira {'ON 🚩' if g['flag'] else 'OFF'}")
        return

    if act.startswith('s'):
        try:
            pos = int(act[1:])
        except ValueError:
            await query.answer()
            return
        if g['status'] != 'playing':
            await query.answer("Jogo encerrado. Inicie um novo jogo! 🔄")
            return
        if uid != g['uid']:
            await query.answer("Esse jogo é de outra pessoa! Use /jogar para o seu.", show_alert=True)
            return
        if not 0 <= pos < TAM * TAM:
            await query.answer()
            return
        if g['flag']:
            if pos not in g['abertas']:
                if pos in g['flags']:
                    g['flags'].remove(pos)
                elif len(g['flags']) < NMINAS:
                    g['flags'].add(pos)
                else:
                    await query.answer("Sem bandeiras! 🚩")
                    return
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
            await query.answer()
            return
        if pos in g['abertas'] or pos in g['flags']:
            await query.answer()
            return
        if g['minas'] is None:
            _plantar(g, pos)
            g['inicio'] = time.time()
        if pos in g['minas']:
            g['abertas'].add(pos)
            segs = _tempo(g)
            g['status'] = 'over'
            g['resultado'] = (f"💥 **BOOM!**\n"
                              f"👤 {g['nome']} • ⏱️ {_segs_fmt(segs)}")
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
            await query.answer("💥 Explodiu!", show_alert=True)
            return
        _revelar(g, pos, sum(1 for v in _vizinhos(pos) if v in g['minas']))
        if len(g['abertas']) == TAM * TAM - NMINAS:
            segs = _tempo(g)
            try:
                rec = await asyncio.to_thread(_salva_recorde, uid, g['nome'], segs)
                recorde = "🏆 **Novo recorde!**" if rec else ""
            except sqlite3.Error:
                logger.exception("Falha ao salvar o recorde do minado")
                recorde = "⚠️ Partida concluída, mas não consegui salvar o recorde."
            g['status'] = 'over'
            g['resultado'] = (f"🏆 **Campo limpo!**\n"
                              f"👤 {g['nome']} • ⏱️ {_segs_fmt(segs)}\n"
                              + recorde)
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await query.answer()
        return

    await query.answer()
