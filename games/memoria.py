"""Jogo da memória solo inline: 8 pares, conta jogadas e tempo, top 5."""
import os
import logging
import time
import uuid
import random
import asyncio
import math
import sqlite3
import threading
from datetime import timedelta
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from games import persistencia
from utils import escrita_autorizada
from games import apagar_mensagem, nao_modificada, proteger_flood, safe_name as _safe

PARES = ['🍎', '🚗', '🐶', '⚽', '🌙', '⭐', '🎈', '🎮']
TAM = 16
TTL_SEGUNDOS = 2 * 3600
MAX_JOGOS = 200
INTERVALO_EDICAO = 1.1
INTERVALO_GRUPO = 1.6
AGRUPAR_CLIQUES = 0.12
TEMPO_PAR = 1.2

BASE_MEM = os.path.dirname(os.path.abspath(__file__))
DB_MEM = os.path.join(BASE_MEM, "memoria.db")
_DB_MEM_INIT_LOCK = threading.RLock()
_DB_MEM_SCHEMA_READY = False
_MEM_WRITE_LOCK = threading.Lock()
_DB_MEM_TIMEOUT_SECONDS = 15.0

jogos_mem = {}


JOGOS_DB = os.path.join(BASE_MEM, "memoria_jogos.db")
def _salvar_jogo(tok, g, geracao=None):
    return persistencia.salvar(JOGOS_DB, tok, g, geracao)


def _apagar_jogo(tok):
    return persistencia.apagar(JOGOS_DB, tok)


def _celulas(v, tipo):
    return isinstance(v, tipo) and all(
        persistencia.inteiro(c) and 0 <= c < TAM for c in v)


def _valido(g):
    pend = g.get('placar_pendente', [])
    baralho = g.get('baralho')
    ok = g.get('ok')
    abertas = g.get('abertas')
    fechar = g.get('fechar')
    status = g.get('status')
    if not (isinstance(baralho, list) and all(persistencia.texto(c) for c in baralho)
            and _celulas(ok, set)
            and _celulas(abertas, list) and len(abertas) <= 2
            and len(set(abertas)) == len(abertas)
            and _celulas(fechar, (list, tuple)) and len(fechar) <= 2
            and len(set(fechar)) == len(fechar)
            and not (ok & set(abertas)) and not (ok & set(fechar))):
        return False
    if status == 'menu':
        if baralho and len(baralho) != TAM:
            return False
        if ok or abertas or fechar or g.get('jogadas') != 0:
            return False
    elif status in ('playing', 'over'):
        if len(baralho) != TAM:
            return False
    else:
        return False
    if len(baralho) == TAM:
        if sorted(baralho) != sorted(PARES * 2):
            return False
        for simbolo in PARES:
            if sum(1 for pos in ok if baralho[pos] == simbolo) not in (0, 2):
                return False
        if fechar:
            if len(fechar) != 2 or set(fechar) != set(abertas) \
                    or baralho[fechar[0]] == baralho[fechar[1]]:
                return False
        elif len(abertas) == 2 and baralho[abertas[0]] != baralho[abertas[1]]:
            return False
    if pend and status != 'over':
        return False
    if status == 'over' and len(ok) != TAM:
        return False
    if status == 'playing' and len(ok) == TAM:
        return False
    return (
        persistencia.inteiro(g.get('uid'))
        and persistencia.texto(g.get('nome'))
        and persistencia.inteiro(g.get('jogadas')) and g['jogadas'] >= len(ok) // 2
        and persistencia._numero(g.get('inicio'))
        and persistencia.texto(g.get('resultado'))
        and persistencia.inteiro(g.get('_turn', 0)) and g.get('_turn', 0) >= 0
        and isinstance(g.get('placar_registrado', False), bool)
        and isinstance(pend, list)
        and (not pend or (len(pend) == 4 and persistencia.inteiro(pend[0])
                          and (pend[1] is None or persistencia.texto(pend[1]))
                          and persistencia.inteiro(pend[2]) and pend[2] >= 0
                          and persistencia.inteiro(pend[3]) and pend[3] >= 0))
    )

def _carregar_jogos():
    return persistencia.carregar(JOGOS_DB, TTL_SEGUNDOS, _valido)


def restaurar_jogos_memoria():
    for tok in persistencia.restaurar(JOGOS_DB, TTL_SEGUNDOS, jogos_mem, MAX_JOGOS, _valido):
        g = jogos_mem[tok]
        g['_tok'] = tok
        g['_saved_revision'] = g.get('_revision', 0)
        if g.get('status') == 'over' and g.get('placar_pendente'):
            g['placar_registrado'] = True
            if _salvar_jogo(tok, g) is False:
                g['placar_registrado'] = False
                continue
            try:
                _salva_recorde(*g['placar_pendente'])
                g['placar_pendente'] = []
            except sqlite3.Error:
                logger.exception("Falha ao salvar o recorde da memória")
                g['placar_registrado'] = False
            _salvar_jogo(tok, g)

logger = logging.getLogger(__name__)


# Uma única tarefa por tabuleiro edita a mensagem. O timer apenas altera estado.
_tarefas_mem = set()
_ritmo_chat = {}
_bloqueado_chat = {}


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
        delay = max(next_at, _bloqueado_chat.get(chat_id, 0.0)) - now
        if delay > 0:
            await asyncio.sleep(delay)
            continue  # Reavalia: outro tabuleiro pode ter reservado o próximo envio.
        _ritmo_chat[chat_id] = (now + interval, interval)
        return


def _aviso_espera(query):
    now = time.monotonic()
    remaining = _bloqueado_chat.get(query.message.chat.id, 0.0) - now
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
    if await asyncio.to_thread(_salvar_jogo, tok, g) is not False:
        g['_saved_revision'] = g.get('_revision', 0)


async def _renderizar(g, tok):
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
            _bloqueado_chat[chat_id] = max(
                _bloqueado_chat.get(chat_id, 0.0),
                time.monotonic() + float(delay) + 0.1)
            base = INTERVALO_GRUPO if chat_id < 0 else INTERVALO_EDICAO
            next_at, interval = _ritmo_chat.get(chat_id, (0.0, base))
            _ritmo_chat[chat_id] = (next_at, min(base * 3, max(base, interval) * 1.5))
            continue  # Respeita todo o prazo e reenvia o estado mais recente.
        except BadRequest as error:
            texto_erro = str(error).lower()
            if 'message is not modified' in texto_erro:
                pass
            elif any(trecho in texto_erro for trecho in (
                    'message to edit not found', "message can't be edited",
                    'message_id_invalid', 'chat not found', 'bot was blocked',
                    "can't parse entities")):
                logger.exception("Não foi possível atualizar o tabuleiro da memória")
                g['_rendered'] = revision
                return
            else:
                failures += 1
                await asyncio.sleep(min(30, 2 ** min(failures, 5)))
                continue
        except (NetworkError, TelegramError):
            failures += 1
            await asyncio.sleep(min(30, 2 ** min(failures - 1, 5)))
            continue
        g['_rendered'] = revision
        failures = 0
        base = INTERVALO_GRUPO if chat_id < 0 else INTERVALO_EDICAO
        next_at, interval = _ritmo_chat.get(chat_id, (0.0, base))
        if interval > base:
            _ritmo_chat[chat_id] = (next_at, max(base, interval * 0.85))
        if pair_token is not None and g.get('_pair_token') is pair_token:
            g['_visible_pair'] = pair_token
            # Em grupos, fechar junto com a próxima escolha poupa uma edição por erro.
            if chat_id >= 0 and g.get('_hide_token') is not pair_token:
                g['_hide_token'] = pair_token
                g['_hide_task'] = _tarefa(_esconder_par(g, tok, pair_token))


def _novo_token():
    usados = set(jogos_mem) | persistencia.tokens(JOGOS_DB)
    while True:
        tok = uuid.uuid4().hex[:8]
        if tok not in usados:
            return tok


def _aparar_ritmo():
    now = time.monotonic()
    for cid in [cid for cid, (next_at, _) in _ritmo_chat.items() if next_at < now - 3600]:
        _ritmo_chat.pop(cid, None)
    for cid in [cid for cid, ate in _bloqueado_chat.items() if ate < now - 3600]:
        _bloqueado_chat.pop(cid, None)


def _limpar():
    persistencia.aparar(jogos_mem, MAX_JOGOS, TTL_SEGUNDOS, _apagar_jogo,
                        _cancelar_view,
                        ocupado=lambda tok: persistencia.ocupado(JOGOS_DB, tok))
    _aparar_ritmo()


async def _limpar_async():
    await persistencia.aparar_async(
        jogos_mem, MAX_JOGOS, TTL_SEGUNDOS, _apagar_jogo, _cancelar_view,
        ocupado=lambda tok: persistencia.ocupado(JOGOS_DB, tok))
    _aparar_ritmo()


async def _novo_token_async():
    while True:
        tok = uuid.uuid4().hex[:8]
        if tok not in jogos_mem \
                and tok not in await asyncio.to_thread(persistencia.tokens, JOGOS_DB):
            return tok


def _db():
    global _DB_MEM_SCHEMA_READY
    conn = sqlite3.connect(DB_MEM, timeout=_DB_MEM_TIMEOUT_SECONDS)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(_DB_MEM_TIMEOUT_SECONDS * 1000)}")
        if not _DB_MEM_SCHEMA_READY:
            with _DB_MEM_INIT_LOCK:
                if not _DB_MEM_SCHEMA_READY:
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS placar "
                        "(user_id INTEGER PRIMARY KEY, nome TEXT, jogadas INTEGER, segundos INTEGER)")
                    conn.commit()
                    _DB_MEM_SCHEMA_READY = True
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
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Recorde não gravado durante o restore")
            return False
        return _salva_recorde_autorizado(uid, nome, jogadas, segundos)


def _salva_recorde_autorizado(uid, nome, jogadas, segundos):
    with _MEM_WRITE_LOCK:
        conn = _db()
        try:
            cursor = conn.execute(
                "INSERT INTO placar (user_id, nome, jogadas, segundos) VALUES (?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "nome=COALESCE(NULLIF(excluded.nome, ''), placar.nome), "
                "jogadas=excluded.jogadas, segundos=excluded.segundos "
                "WHERE (excluded.jogadas, excluded.segundos) < (placar.jogadas, placar.segundos)",
                (uid, nome, jogadas, segundos))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


async def _registrar_pendente(tok, g):
    if not g.get('placar_pendente'):
        return True
    pend = list(g['placar_pendente'])
    g['placar_registrado'] = True
    if await asyncio.to_thread(_salvar_jogo, tok, g) is False:
        g['placar_registrado'] = False
        return False
    try:
        if await asyncio.to_thread(_salva_recorde, *pend) is False:
            g['placar_registrado'] = False
            return False
    except sqlite3.Error:
        logger.exception("Falha ao salvar o recorde da memória")
        g['placar_registrado'] = False
        return False
    g['placar_pendente'] = []
    g['_save_dirty'] = True
    return True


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
    await _limpar_async()
    user = query.from_user if query else update.effective_user
    if not user:
        return
    if not await persistencia.preparar_criacao(
            jogos_mem, MAX_JOGOS, JOGOS_DB,
            lambda g: g.get('uid'), user.id, _apagar_jogo, _cancelar_view):
        if query:
            await query.answer("⚠️ Muitos jogos abertos. Termine ou encerre um deles.",
                               show_alert=True)
        else:
            await update.message.reply_text(
                "⚠️ Muitos jogos abertos. Termine ou encerre um deles.")
        return
    tok = await _novo_token_async()
    g = {
        'uid': user.id, 'nome': _safe(user.first_name),
        'baralho': [], 'ok': set(), 'abertas': [],
        'fechar': (), 'jogadas': 0, 'inicio': time.time(),
        'status': 'menu', 'resultado': '',
        'criado_em': time.time(),
        'placar_pendente': [], 'placar_registrado': False, '_tok': tok,
        '_revision': 0, '_rendered': 0, '_saved_revision': -1,
    }
    geracao = persistencia.geracao(JOGOS_DB, tok)
    jogos_mem[tok] = g
    try:
        if query:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        else:
            await update.message.reply_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
    except Exception as erro:
        if not nao_modificada(erro):
            if jogos_mem.get(tok) is g:
                jogos_mem.pop(tok, None)
            raise
    if await asyncio.to_thread(_salvar_jogo, tok, g, geracao) is not False:
        g['_saved_revision'] = g.get('_revision', 0)


def _iniciar(g):
    g['_turn'] = g.get('_turn', 0) + 1
    g['_pair_token'] = None
    g['_visible_pair'] = None
    g['_hide_token'] = None
    g['_revision'] = 0
    g['_rendered'] = 0
    g['_saved_revision'] = -1
    g['baralho'] = _novo_baralho()
    g['ok'] = set()
    g['abertas'] = []
    g['fechar'] = ()
    g['jogadas'] = 0
    g['inicio'] = time.time()
    g['criado_em'] = g['inicio']
    g['status'] = 'playing'
    g['resultado'] = ''
    g['placar_pendente'] = []
    g['placar_registrado'] = False


async def _callback_memoria_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
        if g and g.get('placar_pendente') and not await _registrar_pendente(tok, g):
            g['criado_em'] = time.time()
            g['_save_dirty'] = True
            await _responder(query, "⚠️ Não consegui salvar o recorde. Tente de novo.",
                             show_alert=True)
            return
        if g:
            await _parar_view(g)
        jogos_mem.pop(tok, None)
        await _responder(query, "Jogo expirado. Use /jogar para um novo.", show_alert=True)
        return

    uid = query.from_user.id

    if act == 'x':
        _agendar_view(query, g, tok, mudou=False)
        await _responder(query)
        return

    if act == 'go':
        if uid != g['uid']:
            await _responder(query, "Só quem chamou pode jogar.")
            return
        if g['status'] not in ('menu', 'over'):
            await _responder(query, "O jogo já começou.")
            return
        if not await _registrar_pendente(tok, g):
            await _responder(query, "⚠️ Não consegui salvar o recorde. Tente de novo.",
                             show_alert=True)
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
        anterior = g.get('criado_em')
        g['criado_em'] = time.time()
        g['_save_dirty'] = True
        try:
            await query.edit_message_text(
                await asyncio.to_thread(_texto_placar),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Voltar", callback_data=f"mm_{tok}_pback"),
                ]]),
                parse_mode='Markdown')
        except Exception as erro:
            if nao_modificada(erro):
                await _responder(query)
                return
            g['criado_em'] = anterior
            raise
        await _responder(query)
        return

    if act == 'pback':
        if g['status'] != 'menu':
            await _responder(query, "O jogo já começou.")
            return
        if uid != g['uid']:
            await _responder(query, "Só quem chamou pode usar este menu.")
            return
        anterior = g.get('criado_em')
        g['criado_em'] = time.time()
        g['_save_dirty'] = True
        try:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        except Exception as erro:
            if nao_modificada(erro):
                await _responder(query)
                return
            g['criado_em'] = anterior
            raise
        await _responder(query)
        return

    if act == 'back':
        if g['status'] != 'menu':
            await _responder(query, "Esse menu já virou jogo.")
            return
        if uid != g['uid']:
            await _responder(query, "Só quem chamou pode voltar ao lobby.")
            return
        if not await _registrar_pendente(tok, g):
            await _responder(query, "⚠️ Não consegui salvar o recorde. Tente de novo.",
                             show_alert=True)
            return
        from lobby import voltar_lobby
        await _parar_view(g)
        try:
            await voltar_lobby(query, g['uid'])
        except Exception:
            _agendar_view(query, g, tok, mudou=False)
            await _responder(query, "⚠️ Não consegui voltar ao lobby. Tente de novo.",
                             show_alert=True)
            return
        jogos_mem.pop(tok, None)
        await _responder(query)
        return

    if act == 'cancel':
        if uid != g['uid']:
            await _responder(query, "Só quem criou pode encerrar.")
            return
        if not await _registrar_pendente(tok, g):
            await _responder(query, "⚠️ Não consegui salvar o recorde. Tente de novo.",
                             show_alert=True)
            return
        await _parar_view(g)
        if not await apagar_mensagem(query):
            _agendar_view(query, g, tok, mudou=False)
            await _responder(query, "⚠️ Não consegui encerrar o jogo. Tente de novo.",
                             show_alert=True)
            return
        jogos_mem.pop(tok, None)
        await _responder(query, "Jogo encerrado.")
        return

    if act == 'lobby':
        if g['status'] != 'over':
            await _responder(query, "Termine o jogo atual primeiro.")
            return
        if uid != g['uid']:
            await _responder(query, "Só quem chamou pode voltar ao lobby.")
            return
        if not await _registrar_pendente(tok, g):
            await _responder(query, "⚠️ Não consegui salvar o recorde. Tente de novo.",
                             show_alert=True)
            return
        from lobby import voltar_lobby
        await _parar_view(g)
        try:
            await voltar_lobby(query, g['uid'])
        except Exception:
            _agendar_view(query, g, tok, mudou=False)
            await _responder(query, "⚠️ Não consegui voltar ao lobby. Tente de novo.",
                             show_alert=True)
            return
        jogos_mem.pop(tok, None)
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
        if time.monotonic() < _bloqueado_chat.get(query.message.chat.id, 0.0):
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
        g['criado_em'] = time.time()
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
                    g['resultado'] = (
                        f"🃏 **Memória completa!**\n"
                        f"👤 {g['nome']} • 👆 {g['jogadas']} jogadas • ⏱️ {segs}s\n")
                    g['placar_pendente'] = [uid, g['nome'], g['jogadas'], segs]
                    g['placar_registrado'] = True
                    await _parar_view(g)
                    if await asyncio.to_thread(_salvar_jogo, tok, g) is False:
                        g['placar_registrado'] = False
                        recorde = '⚠️ Partida concluída, mas não consegui salvar o recorde.'
                    else:
                        try:
                            rec = await asyncio.to_thread(
                                _salva_recorde, uid, g['nome'], g['jogadas'], segs)
                            recorde = '🏆 **Novo recorde!**' if rec else ''
                            g['placar_pendente'] = []
                        except sqlite3.Error:
                            logger.exception("Falha ao salvar o recorde da memória")
                            g['placar_registrado'] = False
                            recorde = '⚠️ Partida concluída, mas não consegui salvar o recorde.'
                    g['resultado'] += recorde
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


@proteger_flood
async def callback_memoria(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    tok = None
    try:
        if query and query.data:
            _, tok, _ = query.data.split('_', 2)
    except Exception:
        tok = None
    if not tok:
        await _callback_memoria_impl(update, context)
        return
    async with persistencia.travar(JOGOS_DB, tok):
        try:
            await _callback_memoria_impl(update, context)
        finally:
            g = jogos_mem.get(tok)
            if g is None:
                if await asyncio.to_thread(_apagar_jogo, tok) is False:
                    await asyncio.to_thread(_apagar_jogo, tok)
            elif g.get('_save_dirty') or g.get('_revision', 0) != g.get('_saved_revision', 0):
                if await asyncio.to_thread(_salvar_jogo, tok, g) is not False:
                    g['_saved_revision'] = g.get('_revision', 0)
                    g['_save_dirty'] = False
