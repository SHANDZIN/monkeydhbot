"""Jogo da memória solo inline: 8 pares, conta jogadas e tempo, top 5."""
import os
import logging
import time
import uuid
import random
import asyncio
import math
import sqlite3
from datetime import timedelta
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from games import safe_name as _safe

PARES = ['🍎', '🚗', '🐶', '⚽', '🌙', '⭐', '🎈', '🎮']
TAM = 16
TTL_SEGUNDOS = 2 * 3600
MAX_JOGOS = 200
INTERVALO_EDICAO = 1.1
INTERVALO_GRUPO = 3.1
AGRUPAR_CLIQUES = 0.12
TEMPO_PAR = 1.2

BASE_MEM = os.path.dirname(os.path.abspath(__file__))
DB_MEM = os.path.join(BASE_MEM, "memoria.db")

jogos_mem = {}
logger = logging.getLogger(__name__)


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
            logger.error("Falha na tarefa do jogo da memória",
                         exc_info=(type(error), error, error.__traceback__))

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
        base = INTERVALO_GRUPO if chat_id < 0 else INTERVALO_EDICAO
        next_at, interval = _ritmo_chat.get(chat_id, (0.0, base))
        delay = max(next_at, _bloqueado_ate) - now
        if delay > 0:
            await asyncio.sleep(delay)
            continue  # Reavalia: outro tabuleiro pode ter reservado o próximo envio.
        _ritmo_chat[chat_id] = (now + interval, interval)
        return


def _aviso_espera(query):
    now = time.monotonic()
    remaining = _bloqueado_ate - now
    if remaining > 0:
        return f'⏳ Telegram pediu uma pausa de {math.ceil(remaining)}s. A partida continua depois.'
    next_at, _ = _ritmo_chat.get(query.message.chat.id, (0.0, 0.0))
    if next_at > now + 0.2:
        return f'⏳ Atualizando as cartas em cerca de {math.ceil(next_at - now)}s.'
    return '⏳ Aguarde as cartas aparecerem antes da próxima jogada.'


def _agendar_view(query, g, tok, mudou=True):
    g['_query'] = query
    g['_chat_id'] = query.message.chat.id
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
    g['_turn'] = g.get('_turn', 0) + 1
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
            base = INTERVALO_GRUPO if chat_id < 0 else INTERVALO_EDICAO
            next_at, interval = _ritmo_chat.get(chat_id, (0.0, base))
            _ritmo_chat[chat_id] = (next_at, min(base * 3, max(base, interval) * 1.5))
            continue  # Respeita todo o prazo e reenvia o estado mais recente.
        except BadRequest as error:
            if 'message is not modified' not in str(error).lower():
                logger.exception("Não foi possível atualizar o tabuleiro da memória")
                return
        except NetworkError:
            failures += 1
            if failures > 3:
                logger.exception("Falha de rede ao atualizar o tabuleiro da memória")
                return  # O próximo clique retoma a atualização pendente.
            await asyncio.sleep(2 ** (failures - 1))
            continue
        g['_rendered'] = revision
        failures = 0
        if pair_token is not None and g.get('_pair_token') is pair_token:
            g['_visible_pair'] = pair_token
            # Em grupos, fechar junto com a próxima escolha poupa uma edição por erro.
            if chat_id >= 0 and g.get('_hide_token') is not pair_token:
                g['_hide_token'] = pair_token
                g['_hide_task'] = _tarefa(_esconder_par(g, tok, pair_token))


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
    conn = sqlite3.connect(DB_MEM, timeout=0.5)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS placar "
            "(user_id INTEGER PRIMARY KEY, nome TEXT, jogadas INTEGER, segundos INTEGER)")
    except BaseException:
        conn.close()
        raise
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
        cursor = conn.execute(
            "INSERT INTO placar (user_id, nome, jogadas, segundos) VALUES (?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET nome=excluded.nome, "
            "jogadas=excluded.jogadas, segundos=excluded.segundos "
            "WHERE (excluded.jogadas, excluded.segundos) < (placar.jogadas, placar.segundos)",
            (uid, nome, jogadas, segundos))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def _texto_placar():
    try:
        rows = _top5()
    except sqlite3.Error:
        logger.exception('Falha ao consultar o placar da memória')
        return '⚠️ Não consegui consultar o placar agora. Tente novamente.'
    if not rows:
        return "🏆 **Memória — Top 5**\n\nVazio — jogue uma partida!"
    linhas = ["🏆 **Memória — Top 5** _(menos jogadas)_\n"]
    for i, (nome, jogadas, segundos) in enumerate(rows, 1):
        nome = _safe(nome)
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
    instrucao = ("\nPares diferentes fecham ao escolher a próxima carta."
                 if g.get('_chat_id', 0) < 0 else "")
    return (f"🃏 **Jogo da Memória**\n"
            f"👤 {g['nome']} • 🎯 {pares}/8 pares • "
            f"👆 {g['jogadas']} jogadas • ⏱️ {_tempo(g)}s{instrucao}")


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
            row.append(InlineKeyboardButton(label, callback_data=f"mm_{tok}_c{pos}:{g.get('_turn', 0)}"))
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
    g['_turn'] = g.get('_turn', 0) + 1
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
            await asyncio.to_thread(_texto_placar),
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
            cell, sep, turn = act[1:].partition(':')
            pos = int(cell)
            turn = int(turn) if sep else None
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
        # Um clique recebido depois de virar/esconder o par pertence à tela antiga.
        if turn is not None and turn != g.get('_turn', 0):
            await _responder(query, _aviso_espera(query))
            return
        if time.monotonic() < _bloqueado_ate:
            await _responder(query, _aviso_espera(query))
            return
        if pos in g['ok']:
            await _responder(query)
            return
        if g['fechar']:
            if g.get('_visible_pair') is not g.get('_pair_token'):
                await _responder(query, _aviso_espera(query))
                return
            task = g.pop('_hide_task', None)
            if task is not None:
                task.cancel()
            g['abertas'] = []
            g['fechar'] = ()
            g['_turn'] = g.get('_turn', 0) + 1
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
                g['_turn'] = g.get('_turn', 0) + 1
                if len(g['ok']) == TAM:
                    segs = _tempo(g)
                    g['status'] = 'over'
                    # Finaliza o painel depois do placar, sem renderizar um estado intermediário.
                    await _parar_view(g)
                    try:
                        rec = await asyncio.to_thread(_salva_recorde, uid, g['nome'], g['jogadas'], segs)
                        recorde = '🏆 **Novo recorde!**' if rec else ''
                    except sqlite3.Error:
                        logger.exception("Falha ao salvar o recorde da memória")
                        recorde = '⚠️ Partida concluída, mas não consegui salvar o recorde.'
                    g['resultado'] = (
                        f"🃏 **Memória completa!**\n"
                        f"👤 {g['nome']} • 👆 {g['jogadas']} jogadas • ⏱️ {segs}s\n"
                        + recorde)
            else:
                g['fechar'] = (a, b)
                g['_pair_token'] = object()
                g['_visible_pair'] = None
        _agendar_view(query, g, tok)
        next_at, _ = _ritmo_chat.get(query.message.chat.id, (0.0, 0.0))
        aviso = _aviso_espera(query) if next_at > time.monotonic() + 0.2 else None
        await _responder(query, aviso)
        return

    await _responder(query)
