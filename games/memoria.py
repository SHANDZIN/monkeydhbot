"""Jogo da memória solo inline: 8 pares, conta jogadas e tempo, top 5."""
import os
import re
import time
import uuid
import random
import asyncio
import sqlite3
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

PARES = ['🍎', '🚗', '🐶', '⚽', '🌙', '⭐', '🎈', '🎮']
TAM = 16
TTL_SEGUNDOS = 2 * 3600
MAX_JOGOS = 200

BASE_MEM = os.path.dirname(os.path.abspath(__file__))
DB_MEM = os.path.join(BASE_MEM, "memoria.db")

jogos_mem = {}


def _safe(nome):
    return re.sub(r'[*_`\[\]]', '', nome or 'Jogador')[:30]


def _novo_token():
    return uuid.uuid4().hex[:6]


def _limpar():
    agora = time.time()
    for t in [t for t, g in jogos_mem.items() if agora - g.get('criado_em', agora) > TTL_SEGUNDOS]:
        jogos_mem.pop(t, None)
    while len(jogos_mem) > MAX_JOGOS:
        jogos_mem.pop(next(iter(jogos_mem)), None)


def _db():
    conn = sqlite3.connect(DB_MEM, timeout=15)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS placar "
        "(user_id INTEGER PRIMARY KEY, nome TEXT, jogadas INTEGER, segundos INTEGER)"
    )
    return conn


def _top5():
    conn = _db()
    try:
        return conn.execute(
            "SELECT nome, jogadas, segundos FROM placar "
            "ORDER BY jogadas, segundos LIMIT 5").fetchall()
    finally:
        conn.close()


def _salva_recorde(uid, nome, jogadas, segundos):
    conn = _db()
    try:
        row = conn.execute("SELECT jogadas, segundos FROM placar WHERE user_id=?", (uid,)).fetchone()
        if row is None or (jogadas, segundos) < (row[0], row[1]):
            conn.execute(
                "INSERT INTO placar (user_id, nome, jogadas, segundos) VALUES (?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET nome=excluded.nome, "
                "jogadas=excluded.jogadas, segundos=excluded.segundos",
                (uid, nome, jogadas, segundos))
            conn.commit()
            return True
        return False
    finally:
        conn.close()


def _texto_placar():
    rows = _top5()
    if not rows:
        return "🏆 **Memória — Top 5**\n\nVazio — jogue uma partida!"
    linhas = ["🏆 **Memória — Top 5** _(menos jogadas)_\n"]
    for i, (nome, jogadas, segundos) in enumerate(rows, 1):
        medal = {1: '🥇', 2: '🥈', 3: '🥉'}.get(i, f"{i}.")
        linhas.append(f"{medal} {nome} — {jogadas} jogadas em {segundos}s")
    return "\n".join(linhas)


def _novo_baralho():
    b = PARES * 2
    random.shuffle(b)
    return b


def _tempo(g):
    return int(time.time() - g['inicio'])


def _texto(g):
    if g['status'] == 'menu':
        return ("🃏 **Jogo da Memória**\n\n"
                f"**{g['nome']}**, ache os 8 pares em menos jogadas!")
    if g['status'] == 'over':
        return g['resultado']
    pares = len(g['ok']) // 2
    return (f"🃏 **Jogo da Memória**\n"
            f"👤 {g['nome']} • 🎯 {pares}/8 pares • "
            f"👆 {g['jogadas']} jogadas • ⏱️ {_tempo(g)}s")


def _teclado(g, tok):
    if g['status'] == 'menu':
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("▶️ Jogar", callback_data=f"mm_{tok}_go")],
            [InlineKeyboardButton("🏆 Placar", callback_data=f"mm_{tok}_placar")],
            [InlineKeyboardButton("🔙 Lobby", callback_data=f"mm_{tok}_back")],
        ])
    if g['status'] == 'over':
        kb = []
        for r in range(4):
            kb.append([InlineKeyboardButton(g['baralho'][r * 4 + c],
                                            callback_data=f"mm_{tok}_x")
                       for c in range(4)])
        kb.append([InlineKeyboardButton("🔄 Novo jogo", callback_data=f"mm_{tok}_go")])
        kb.append([InlineKeyboardButton("🎮 Lobby", callback_data=f"mm_{tok}_lobby")])
        return InlineKeyboardMarkup(kb)
    kb = []
    for r in range(4):
        row = []
        for c in range(4):
            pos = r * 4 + c
            label = g['baralho'][pos] if (pos in g['ok'] or pos in g['abertas']) else "❓"
            row.append(InlineKeyboardButton(label, callback_data=f"mm_{tok}_c{pos}"))
        kb.append(row)
    kb.append([InlineKeyboardButton("🚫 Encerrar", callback_data=f"mm_{tok}_cancel")])
    return InlineKeyboardMarkup(kb)


async def cmd_memoria(update: Update, context: ContextTypes.DEFAULT_TYPE, query=None):
    if query is None and not update.message:
        return
    _limpar()
    user = query.from_user if query else update.effective_user
    if not user:
        return
    tok = _novo_token()
    jogos_mem[tok] = {
        'uid': user.id, 'nome': _safe(user.first_name),
        'baralho': [], 'ok': set(), 'abertas': [],
        'fechar': (), 'jogadas': 0, 'inicio': time.time(),
        'status': 'menu', 'resultado': '',
        'criado_em': time.time(),
    }
    g = jogos_mem[tok]
    if query:
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
    else:
        await update.message.reply_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')


def _iniciar(g):
    g['baralho'] = _novo_baralho()
    g['ok'] = set()
    g['abertas'] = []
    g['fechar'] = ()
    g['jogadas'] = 0
    g['inicio'] = time.time()
    g['criado_em'] = g['inicio']
    g['status'] = 'playing'
    g['resultado'] = ''


async def callback_memoria(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        _, tok, act = query.data.split('_', 2)
    except ValueError:
        await query.answer()
        return

    g = jogos_mem.get(tok)
    if not g or time.time() - g.get('criado_em', 0) > TTL_SEGUNDOS:
        jogos_mem.pop(tok, None)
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
            _texto_placar(),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔙 Voltar", callback_data=f"mm_{tok}_pback"),
            ]]),
            parse_mode='Markdown')
        await query.answer()
        return

    if act == 'pback':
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
        jogos_mem.pop(tok, None)
        await voltar_lobby(query, g['uid'])
        await query.answer()
        return

    if act == 'cancel':
        if uid != g['uid']:
            await query.answer("Só quem criou pode encerrar.")
            return
        jogos_mem.pop(tok, None)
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
        jogos_mem.pop(tok, None)
        await voltar_lobby(query, g['uid'])
        await query.answer()
        return

    if act.startswith('c'):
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
        if not 0 <= pos < TAM:
            await query.answer()
            return
        if pos in g['ok'] or pos in g['abertas']:
            await query.answer()
            return
        if g['fechar']:
            for p in g['fechar']:
                if p in g['abertas']:
                    g['abertas'].remove(p)
            g['fechar'] = ()
        g['abertas'].append(pos)
        if len(g['abertas']) == 2:
            g['jogadas'] += 1
            a, b = g['abertas']
            if g['baralho'][a] == g['baralho'][b]:
                g['ok'] = g['ok'] | {a, b}
                g['abertas'] = []
                if len(g['ok']) == TAM:
                    segs = _tempo(g)
                    rec = _salva_recorde(uid, g['nome'], g['jogadas'], segs)
                    g['status'] = 'over'
                    g['resultado'] = (
                        f"🃏 **Memória completa!**\n"
                        f"👤 {g['nome']} • 👆 {g['jogadas']} jogadas • ⏱️ {segs}s\n"
                        + ("🏆 **Novo recorde!**" if rec else ""))
            else:
                g['fechar'] = (a, b)
                par = (a, b)

                async def _esconder():
                    await asyncio.sleep(1.2)
                    try:
                        if jogos_mem.get(tok) is not g or g.get('status') != 'playing' or g.get('fechar') != par:
                            return
                        for p in par:
                            if p in g['abertas']:
                                g['abertas'].remove(p)
                        g['fechar'] = ()
                        await query.edit_message_text(
                            _texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
                    except Exception:
                        pass

                asyncio.create_task(_esconder())
        try:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        except Exception as e:
            msg = str(e).lower()
            if 'retry after' in msg or 'flood' in msg or 'too many' in msg:
                try:
                    espera = float(getattr(e, 'retry_after', 2) or 2)
                except Exception:
                    espera = 2
                await asyncio.sleep(min(espera, 10))
                try:
                    await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
                except Exception:
                    pass
            else:
                print(f"Erro memoria: {e}")
        try:
            await query.answer()
        except Exception:
            pass
        return

    await query.answer()
