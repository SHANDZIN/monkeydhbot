"""Campo minado 5x5 solo inline: bandeiras, timer e top 5."""
import os
import logging
import asyncio
import time
import uuid
import random
import sqlite3
import threading
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
from games import persistencia
from utils import escrita_autorizada
from games import apagar_mensagem, editar_final, nao_modificada, proteger_flood, safe_name as _safe

TAM = 5
NMINAS = 5
TTL_SEGUNDOS = 2 * 3600
MAX_JOGOS = 200

BASE_MINAS = os.path.dirname(os.path.abspath(__file__))
DB_MINAS = os.path.join(BASE_MINAS, "minas.db")
_DB_MINAS_INIT_LOCK = threading.RLock()
_DB_MINAS_SCHEMA_READY = False
_MINAS_WRITE_LOCK = threading.Lock()
_DB_MINAS_TIMEOUT_SECONDS = 15.0

jogos_minas = {}


JOGOS_DB = os.path.join(BASE_MINAS, "minas_jogos.db")
def _salvar_jogo(tok, g, geracao=None):
    return persistencia.salvar(JOGOS_DB, tok, g, geracao)


def _apagar_jogo(tok):
    return persistencia.apagar(JOGOS_DB, tok)


def _celulas(v):
    return isinstance(v, set) and all(
        persistencia.inteiro(c) and 0 <= c < TAM * TAM for c in v)


def _valido(g):
    pend = g.get('placar_pendente', [])
    return (
        persistencia.inteiro(g.get('uid'))
        and persistencia.texto(g.get('nome'))
        and (g.get('minas') is None or (_celulas(g.get('minas'))
                                        and len(g['minas']) == NMINAS))
        and _celulas(g.get('abertas')) and _celulas(g.get('flags'))
        and len(g['flags']) <= NMINAS
        and not (g['abertas'] & g['flags'])
        and (g.get('status') != 'menu'
             or (g.get('minas') is None and not g['abertas'] and not g['flags']))
        and (g.get('status') != 'playing'
             or (not (g['abertas'] & (g.get('minas') or set()))
                 and len(g['abertas']) < TAM * TAM - NMINAS
                 and not pend))
        and (g.get('status') != 'over'
             or (g.get('minas') is not None
                 and (bool(g['abertas'] & g['minas'])
                      or len(g['abertas']) == TAM * TAM - NMINAS)
                 and (not pend or len(g['abertas']) == TAM * TAM - NMINAS)))
        and isinstance(g.get('flag'), bool)
        and persistencia._numero(g.get('inicio'))
        and g.get('status') in ('menu', 'playing', 'over')
        and persistencia.texto(g.get('resultado'))
        and isinstance(g.get('placar_registrado', False), bool)
        and isinstance(pend, list)
        and (not pend or (len(pend) == 3 and persistencia.inteiro(pend[0])
                          and (pend[1] is None or persistencia.texto(pend[1]))
                          and persistencia.inteiro(pend[2]) and pend[2] >= 0))
    )


def _carregar_jogos():
    return persistencia.carregar(JOGOS_DB, TTL_SEGUNDOS, _valido)


def restaurar_jogos_minas():
    for tok in persistencia.restaurar(JOGOS_DB, TTL_SEGUNDOS, jogos_minas, MAX_JOGOS, _valido):
        g = jogos_minas[tok]
        g['_tok'] = tok
        if g.get('status') == 'over' and g.get('placar_pendente'):
            g['placar_registrado'] = True
            if _salvar_jogo(tok, g) is False:
                g['placar_registrado'] = False
                continue
            try:
                _salva_recorde(*g['placar_pendente'])
                g['placar_pendente'] = []
            except sqlite3.Error:
                logger.exception("Falha ao salvar o recorde do minado")
                g['placar_registrado'] = False
            _salvar_jogo(tok, g)

logger = logging.getLogger(__name__)


def _novo_token():
    usados = set(jogos_minas) | persistencia.tokens(JOGOS_DB)
    while True:
        tok = uuid.uuid4().hex[:8]
        if tok not in usados:
            return tok


def _limpar():
    persistencia.aparar(jogos_minas, MAX_JOGOS, TTL_SEGUNDOS, _apagar_jogo,
                        ocupado=lambda tok: persistencia.ocupado(JOGOS_DB, tok))


async def _limpar_async():
    await persistencia.aparar_async(
        jogos_minas, MAX_JOGOS, TTL_SEGUNDOS, _apagar_jogo,
        ocupado=lambda tok: persistencia.ocupado(JOGOS_DB, tok))


async def _novo_token_async():
    while True:
        tok = uuid.uuid4().hex[:8]
        if tok not in jogos_minas \
                and tok not in await asyncio.to_thread(persistencia.tokens, JOGOS_DB):
            return tok


async def _editar_final(query, g, tok):
    return await editar_final(query, _texto(g), _teclado(g, tok),
                              g.get('resultado', ''))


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
    global _DB_MINAS_SCHEMA_READY
    conn = sqlite3.connect(DB_MINAS, timeout=_DB_MINAS_TIMEOUT_SECONDS)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(_DB_MINAS_TIMEOUT_SECONDS * 1000)}")
        if not _DB_MINAS_SCHEMA_READY:
            with _DB_MINAS_INIT_LOCK:
                if not _DB_MINAS_SCHEMA_READY:
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("CREATE TABLE IF NOT EXISTS placar (user_id INTEGER PRIMARY KEY, nome TEXT, segundos INTEGER)")
                    conn.commit()
                    _DB_MINAS_SCHEMA_READY = True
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
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Recorde não gravado durante o restore")
            return False
        return _salva_recorde_autorizado(uid, nome, segundos)


def _salva_recorde_autorizado(uid, nome, segundos):
    with _MINAS_WRITE_LOCK:
        conn = _db()
        try:
            cursor = conn.execute(
                "INSERT INTO placar (user_id, nome, segundos) VALUES (?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET nome=COALESCE(NULLIF(excluded.nome, ''), placar.nome), segundos=excluded.segundos "
                "WHERE excluded.segundos < placar.segundos", (uid, nome, segundos))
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
        logger.exception("Falha ao salvar o recorde do minado")
        g['placar_registrado'] = False
        return False
    g['placar_pendente'] = []
    return True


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
    await _limpar_async()
    user = query.from_user if query else update.effective_user
    if not user:
        return
    if not await persistencia.preparar_criacao(
            jogos_minas, MAX_JOGOS, JOGOS_DB,
            lambda g: g.get('uid'), user.id, _apagar_jogo):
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
        'minas': None, 'abertas': set(), 'flags': set(), 'flag': False,
        'inicio': time.time(), 'status': 'menu', 'resultado': '',
        'criado_em': time.time(),
        'placar_pendente': [], 'placar_registrado': False, '_tok': tok,
    }
    geracao = persistencia.geracao(JOGOS_DB, tok)
    jogos_minas[tok] = g
    try:
        if query:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        else:
            await update.message.reply_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
    except Exception as erro:
        if not nao_modificada(erro):
            if jogos_minas.get(tok) is g:
                jogos_minas.pop(tok, None)
            raise
    await asyncio.to_thread(_salvar_jogo, tok, g, geracao)


def _iniciar(g):
    g['minas'] = None
    g['abertas'] = set()
    g['flags'] = set()
    g['flag'] = False
    g['inicio'] = time.time()
    g['criado_em'] = g['inicio']
    g['status'] = 'playing'
    g['resultado'] = ''
    g['placar_pendente'] = []
    g['placar_registrado'] = False


def _revelar(g, pos, ver):
    if pos in g['abertas'] or pos in g['flags']:
        return
    g['abertas'].add(pos)
    if ver == 0:
        for v in _vizinhos(pos):
            if v not in g['abertas'] and v not in (g['minas'] or set()):
                _revelar(g, v, sum(1 for w in _vizinhos(v) if w in (g['minas'] or set())))


async def _callback_minas_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
        if g and g.get('placar_pendente') and not await _registrar_pendente(tok, g):
            g['criado_em'] = time.time()
            await query.answer("⚠️ Não consegui salvar o recorde. Tente de novo.",
                               show_alert=True)
            return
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
        if not await _registrar_pendente(tok, g):
            await query.answer("⚠️ Não consegui salvar o recorde. Tente de novo.",
                               show_alert=True)
            return
        anterior = dict(g)
        _iniciar(g)
        try:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        except Exception as erro:
            if nao_modificada(erro):
                await query.answer()
                return
            g.clear()
            g.update(anterior)
            raise
        await query.answer("Boa sorte! 🍀")
        return

    if act == 'placar':
        if uid != g['uid'] or g['status'] != 'menu':
            await query.answer("Abra o placar pelo menu do seu jogo.")
            return
        anterior = g.get('criado_em')
        g['criado_em'] = time.time()
        try:
            await query.edit_message_text(
                await asyncio.to_thread(_texto_placar),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Voltar", callback_data=f"mi_{tok}_pback"),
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
        if g['status'] != 'menu':
            await query.answer("O jogo já começou.")
            return
        if uid != g['uid']:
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
        if g['status'] != 'menu':
            await query.answer("Esse menu já virou jogo.")
            return
        if uid != g['uid']:
            await query.answer("Só quem chamou pode voltar ao lobby.")
            return
        if not await _registrar_pendente(tok, g):
            await query.answer("⚠️ Não consegui salvar o recorde. Tente de novo.",
                               show_alert=True)
            return
        from lobby import voltar_lobby
        try:
            await voltar_lobby(query, g['uid'])
        except Exception:
            await query.answer("⚠️ Não consegui voltar ao lobby. Tente de novo.",
                               show_alert=True)
            return
        jogos_minas.pop(tok, None)
        await query.answer()
        return

    if act == 'cancel':
        if uid != g['uid']:
            await query.answer("Só quem criou pode encerrar.")
            return
        if not await _registrar_pendente(tok, g):
            await query.answer("⚠️ Não consegui salvar o recorde. Tente de novo.",
                               show_alert=True)
            return
        if not await apagar_mensagem(query):
            await query.answer("⚠️ Não consegui encerrar o jogo. Tente de novo.",
                               show_alert=True)
            return
        jogos_minas.pop(tok, None)
        await query.answer("Jogo encerrado.")
        return

    if act == 'lobby':
        if g['status'] != 'over':
            await query.answer("Termine o jogo atual primeiro.")
            return
        if uid != g['uid']:
            await query.answer("Só quem chamou pode voltar ao lobby.")
            return
        if not await _registrar_pendente(tok, g):
            await query.answer("⚠️ Não consegui salvar o recorde. Tente de novo.",
                               show_alert=True)
            return
        from lobby import voltar_lobby
        try:
            await voltar_lobby(query, g['uid'])
        except Exception:
            await query.answer("⚠️ Não consegui voltar ao lobby. Tente de novo.",
                               show_alert=True)
            return
        jogos_minas.pop(tok, None)
        await query.answer()
        return

    if act == 'flag':
        if g['status'] != 'playing':
            await query.answer("Jogo encerrado. Inicie um novo jogo! 🔄")
            return
        if uid != g['uid']:
            await query.answer("Esse jogo é de outra pessoa! Use /jogar para o seu.", show_alert=True)
            return
        anterior = (g['flag'], g.get('criado_em'))
        g['flag'] = not g['flag']
        g['criado_em'] = time.time()
        try:
            await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
        except Exception as erro:
            if nao_modificada(erro):
                await query.answer()
                return
            g['flag'], g['criado_em'] = anterior
            raise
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
            if pos in g['abertas']:
                await query.answer("Casa já aberta! 🚩")
                return
            anterior = (set(g['flags']), g.get('criado_em'))
            if pos in g['flags']:
                g['flags'].remove(pos)
            elif len(g['flags']) < NMINAS:
                g['flags'].add(pos)
            else:
                await query.answer("Sem bandeiras! 🚩")
                return
            g['criado_em'] = time.time()
            try:
                await query.edit_message_text(_texto(g), reply_markup=_teclado(g, tok), parse_mode='Markdown')
            except Exception as erro:
                if nao_modificada(erro):
                    await query.answer()
                    return
                g['flags'], g['criado_em'] = anterior
                raise
            await query.answer()
            return
        if pos in g['abertas'] or pos in g['flags']:
            await query.answer()
            return
        g['criado_em'] = time.time()
        if g['minas'] is None:
            _plantar(g, pos)
            g['inicio'] = time.time()
        if pos in g['minas']:
            g['abertas'].add(pos)
            segs = _tempo(g)
            g['status'] = 'over'
            g['resultado'] = (f"💥 **BOOM!**\n"
                              f"👤 {g['nome']} • ⏱️ {_segs_fmt(segs)}")
            g['criado_em'] = time.time()
            if not await _editar_final(query, g, tok):
                await query.answer("💥 Explodiu!", show_alert=True)
            return
        _revelar(g, pos, sum(1 for v in _vizinhos(pos) if v in g['minas']))
        if len(g['abertas']) == TAM * TAM - NMINAS:
            segs = _tempo(g)
            g['status'] = 'over'
            g['resultado'] = (f"🏆 **Campo limpo!**\n"
                              f"👤 {g['nome']} • ⏱️ {_segs_fmt(segs)}\n")
            g['placar_pendente'] = [uid, g['nome'], segs]
            g['placar_registrado'] = True
            if await asyncio.to_thread(_salvar_jogo, tok, g) is False:
                g['placar_registrado'] = False
                recorde = "⚠️ Partida concluída, mas não consegui salvar o recorde."
            else:
                try:
                    rec = await asyncio.to_thread(_salva_recorde, uid, g['nome'], segs)
                    recorde = "🏆 **Novo recorde!**" if rec else ""
                    g['placar_pendente'] = []
                except sqlite3.Error:
                    logger.exception("Falha ao salvar o recorde do minado")
                    g['placar_registrado'] = False
                    recorde = "⚠️ Partida concluída, mas não consegui salvar o recorde."
            g['resultado'] += recorde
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
async def callback_minas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    tok = None
    try:
        if query and query.data:
            _, tok, _ = query.data.split('_', 2)
    except Exception:
        tok = None
    if not tok:
        await _callback_minas_impl(update, context)
        return
    async with persistencia.travar(JOGOS_DB, tok):
        try:
            await _callback_minas_impl(update, context)
        finally:
            g = jogos_minas.get(tok)
            if g is None:
                if await asyncio.to_thread(_apagar_jogo, tok) is False:
                    await asyncio.to_thread(_apagar_jogo, tok)
            else:
                await asyncio.to_thread(_salvar_jogo, tok, g)
