"""Jogo da memória solo inline: 8 pares, conta jogadas e tempo, top 5."""
import os
import re
import time
import uuid
import random
import asyncio
import sqlite3
from datetime import timedelta
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

PARES = ['🍎', '🚗', '🐶', '⚽', '🌙', '⭐', '🎈', '🎮']
TAM = 16
TTL_SEGUNDOS = 2 * 3600
MAX_JOGOS = 200
INTERVALO_EDICAO = 1.1
AGRUPAR_CLIQUES = 0.12
TEMPO_PAR = 1.2

BASE_MEM = os.path.dirname(os.path.abspath(__file__))
DB_MEM = os.path.join(BASE_MEM, "memoria.db")

jogos_mem = {}


# Uma única tarefa por tabuleiro edita a mensagem. O timer apenas altera estado.
_tarefas_mem = set()
_ritmo_chat = {}
_bloqueado_ate = 0.0


def _tarefa(coro):
    task = asyncio.create_task(coro)
    _tarefas_mem.add(task)

    def concluida(done):
        _tarefas_mem.discard(done)
        if not done.cancelled() and (error := done.exception()) is not None:
            print(f"Erro memória: {error}")

    task.add_done_callback(concluida)
    return task


def _cancelar_view(g):
    for key in ('_render_task', '_hide_task'):
        task = g.pop(key, None)
        if task is not None and not task.done():
            task.cancel()


async def _parar_view(g):
    tasks = [g.get(key) for key in ('_render_task', '_hide_task') if g.get(key)]
    _cancelar_view(g)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def shutdown_memoria():
    tasks = list(_tarefas_mem)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _tarefas_mem.difference_update(tasks)


async def _responder(query, *args, **kwargs):
    try:
        await query.answer(*args, **kwargs)
    except TelegramError:
        pass  # Callback vencido não pode impedir a recuperação do tabuleiro.


async def _esperar_edicao(chat_id):
    while True:
        now = time.monotonic()
        next_at, interval = _ritmo_chat.get(chat_id, (0.0, INTERVALO_EDICAO))
        delay = max(next_at, _bloqueado_ate) - now
        if delay > 0:
            await asyncio.sleep(delay)
            continue  # Reavalia: outro tabuleiro pode ter reservado o próximo envio.
        _ritmo_chat[chat_id] = (now + interval, interval)
        return


def _agendar_view(query, g, tok, mudou=True):
    g['_query'] = query
    if mudou:
        g['_revision'] = g.get('_revision', 0) + 1
    if g.get('_revision', 0) == g.get('_rendered', 0):
        return
    task = g.get('_render_task')
    if task is None or task.done():
        g['_render_task'] = _tarefa(_renderizar(g, tok))


async def _esconder_par(g, tok, token):
    await asyncio.sleep(TEMPO_PAR)
    if (jogos_mem.get(tok) is not g or g['status'] != 'playing'
            or g.get('_pair_token') is not token):
        return
    g['abertas'] = []
    g['fechar'] = ()
    g['_pair_token'] = None
    g['_visible_pair'] = None
    _agendar_view(g['_query'], g, tok)


async def _renderizar(g, tok):
    global _bloqueado_ate
    await asyncio.sleep(AGRUPAR_CLIQUES)
    failures = 0
    while jogos_mem.get(tok) is g and g.get('_rendered', 0) != g.get('_revision', 0):
        query = g['_query']
        chat_id = query.message.chat.id
        await _esperar_edicao(chat_id)
        if jogos_mem.get(tok) is not g:
            return
        revision = g['_revision']
        pair_token = g.get('_pair_token')
        try:
            await query.edit_message_text(
                _texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        except RetryAfter as error:
            delay = error.retry_after
            if isinstance(delay, timedelta):
                delay = delay.total_seconds()
            _bloqueado_ate = max(_bloqueado_ate, time.monotonic() + float(delay) + 0.1)
            next_at, interval = _ritmo_chat.get(chat_id, (0.0, INTERVALO_EDICAO))
            _ritmo_chat[chat_id] = (next_at, min(3.1, max(INTERVALO_EDICAO, interval) * 1.5))
            continue  # Respeita todo o prazo e reenvia o estado mais recente.
        except BadRequest as error:
            if 'message is not modified' not in str(error).lower():
                print(f"Erro memória: {error}")
                return
        except NetworkError as error:
            failures += 1
            if failures > 3:
                print(f"Erro memória: {error}")
                return  # O próximo clique retoma a atualização pendente.
            await asyncio.sleep(2 ** (failures - 1))
            continue
        g['_rendered'] = revision
        failures = 0
        if pair_token is not None and g.get('_pair_token') is pair_token:
            g['_visible_pair'] = pair_token
            if g.get('_hide_token') is not pair_token:
                g['_hide_token'] = pair_token
                g['_hide_task'] = _tarefa(_esconder_par(g, tok, pair_token))


def _safe(nome):
    return re.sub(r'[*_`\[\]]', '', nome or 'Jogador')[:30]


def _novo_token():
    return uuid.uuid4().hex[:6]


def _limpar():
    agora = time.time()
    for t in [t for t, g in jogos_mem.items() if agora - g.get('criado_em', agora) > TTL_SEGUNDOS]:
        _cancelar_view(jogos_mem.pop(t))
    while len(jogos_mem) > MAX_JOGOS:
        _cancelar_view(jogos_mem.pop(next(iter(jogos_mem))))
    now = time.monotonic()
    for cid in [cid for cid, (next_at, _) in _ritmo_chat.items() if next_at < now - 3600]:
        _ritmo_chat.pop(cid, None)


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
    g['_pair_token'] = None
    g['_visible_pair'] = None
    g['_hide_token'] = None
    g['_revision'] = 0
    g['_rendered'] = 0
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
        await _responder(query)
        return

    g = jogos_mem.get(tok)
    if not g or time.time() - g.get('criado_em', 0) > TTL_SEGUNDOS:
        if g:
            await _parar_view(g)
        jogos_mem.pop(tok, None)
        await _responder(query, "Jogo expirado. Use /jogar para um novo.", show_alert=True)
        return

    uid = query.from_user.id

    if act == 'x':
        await _responder(query)
        return

    if act == 'go':
        if uid != g['uid']:
            await _responder(query, "Só quem chamou pode jogar.")
            return
        if g['status'] not in ('menu', 'over'):
            await _responder(query, "O jogo já começou.")
            return
        await _parar_view(g)
        _iniciar(g)
        _agendar_view(query, g, tok)
        await _responder(query, "Boa sorte! 🍀")
        return

    if act == 'placar':
        if uid != g['uid'] or g['status'] != 'menu':
            await _responder(query, "Abra o placar pelo menu do seu jogo.")
            return
        await query.edit_message_text(
            _texto_placar(),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔙 Voltar", callback_data=f"mm_{tok}_pback"),
            ]]),
            parse_mode='Markdown')
        await _responder(query)
        return

    if act == 'pback':
        if g['status'] != 'menu':
            await _responder(query, "O jogo já começou.")
            return
        if uid != g['uid']:
            await _responder(query, "Só quem chamou pode usar este menu.")
            return
        await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        await _responder(query)
        return

    if act == 'back':
        if g['status'] != 'menu':
            await _responder(query, "Esse menu já virou jogo.")
            return
        if uid != g['uid']:
            await _responder(query, "Só quem chamou pode voltar ao lobby.")
            return
        from lobby import voltar_lobby
        await _parar_view(g)
        jogos_mem.pop(tok, None)
        await voltar_lobby(query, g['uid'])
        await _responder(query)
        return

    if act == 'cancel':
        if uid != g['uid']:
            await _responder(query, "Só quem criou pode encerrar.")
            return
        await _parar_view(g)
        jogos_mem.pop(tok, None)
        try:
            await query.message.delete()
        except Exception:
            pass
        await _responder(query, "Jogo encerrado.")
        return

    if act == 'lobby':
        if g['status'] != 'over':
            await _responder(query, "Termine o jogo atual primeiro.")
            return
        if uid != g['uid']:
            await _responder(query, "Só quem chamou pode voltar ao lobby.")
            return
        from lobby import voltar_lobby
        await _parar_view(g)
        jogos_mem.pop(tok, None)
        await voltar_lobby(query, g['uid'])
        await _responder(query)
        return

    if act.startswith('c'):
        try:
            pos = int(act[1:])
        except ValueError:
            await _responder(query)
            return
        if g['status'] != 'playing':
            await _responder(query, "Jogo encerrado. Inicie um novo jogo! 🔄")
            return
        if uid != g['uid']:
            await _responder(query, "Esse jogo é de outra pessoa! Use /jogar para o seu.", show_alert=True)
            return
        if not 0 <= pos < TAM:
            await _responder(query)
            return
        _agendar_view(query, g, tok, mudou=False)
        if pos in g['ok']:
            await _responder(query)
            return
        if g['fechar']:
            if g.get('_visible_pair') is not g.get('_pair_token'):
                await _responder(query, "Aguarde as duas cartas aparecerem.")
                return
            task = g.pop('_hide_task', None)
            if task is not None:
                task.cancel()
            g['abertas'] = []
            g['fechar'] = ()
            g['_pair_token'] = None
            g['_visible_pair'] = None
        if pos in g['abertas']:
            await _responder(query)
            return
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
                g['_pair_token'] = object()
                g['_visible_pair'] = None
        _agendar_view(query, g, tok)
        await _responder(query)
        return

    await _responder(query)
