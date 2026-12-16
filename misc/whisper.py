import asyncio
import html
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Update,
)
from telegram.ext import ContextTypes
from games import safe_name as _safe
from utils import escrita_autorizada

logger = logging.getLogger(__name__)

BASE_WHISPER = os.path.dirname(os.path.abspath(__file__))
WHISPER_DB = os.path.join(BASE_WHISPER, "whisper.db")
ROTINA_DB = os.path.join(os.path.dirname(BASE_WHISPER), "rotina.db")
_DIR_CACHE = None
_DIR_TTL = 60
_DIR_FALHA_TTL = 10
_DIR_LOCK = threading.Lock()
MAX_HOMONIMOS = 10
PREVIA_COOLDOWN_SEGUNDOS = 10
_previa_cooldown = {}
_WHISPER_LOCK = threading.Lock()
_WHISPER_SCHEMA = set()
SEGREDO_TTL = 86400
ALERTA_MAX = 200
MAX_SEGREDOS_POR_REMETENTE = 50
MAX_SEGREDOS_TOTAL = 5000
_USUARIO_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")


def _db():
    conn = None
    try:
        conn = sqlite3.connect(WHISPER_DB, timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        if WHISPER_DB not in _WHISPER_SCHEMA:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS segredos "
                "(token TEXT PRIMARY KEY, sender_id INTEGER, sender_nome TEXT, "
                "sender_username TEXT, target TEXT, target_id INTEGER, segredo TEXT, criado REAL)")
            cols = [r[1] for r in conn.execute("PRAGMA table_info(segredos)")]
            for col in ("target_id", "sender_username"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE segredos ADD COLUMN {col} TEXT"
                                 if col == "sender_username" else
                                 f"ALTER TABLE segredos ADD COLUMN {col} INTEGER")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS usuarios "
                "(user_id INTEGER PRIMARY KEY, nome TEXT, username TEXT)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_segredos_criado ON segredos (criado)")
            conn.commit()
            _WHISPER_SCHEMA.add(WHISPER_DB)
        return conn
    except Exception:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return None


def _dia_hoje():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() - 3 * 3600))


def _linha_segredo(row):
    if row is None:
        return None
    return {"token": row[0], "sender_id": row[1], "sender_nome": row[2],
            "sender_username": row[3], "target": row[4], "target_id": row[5],
            "segredo": row[6], "criado": row[7]}


def whisper_save(sender_id, sender_nome, target, segredo, target_id=None, sender_username=None):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("whisper_save pulado durante o restore")
            return None
        return _whisper_save_autorizado(sender_id, sender_nome, target, segredo,
                                       target_id, sender_username)


def _whisper_save_autorizado(sender_id, sender_nome, target, segredo, target_id=None, sender_username=None):
    token = uuid.uuid4().hex[:16]
    try:
        conn = _db()
        if conn is None:
            return None
        with _WHISPER_LOCK:
            try:
                conn.execute("DELETE FROM segredos WHERE criado < ?",
                             (time.time() - SEGREDO_TTL,))
                conn.execute(
                    "DELETE FROM segredos WHERE sender_id=? AND token NOT IN "
                    "(SELECT token FROM segredos WHERE sender_id=? "
                    "ORDER BY criado DESC LIMIT ?)",
                    (sender_id, sender_id, MAX_SEGREDOS_POR_REMETENTE - 1))
                conn.execute(
                    "DELETE FROM segredos WHERE token NOT IN "
                    "(SELECT token FROM segredos ORDER BY criado DESC LIMIT ?)",
                    (MAX_SEGREDOS_TOTAL - 1,))
                conn.execute(
                    "INSERT OR REPLACE INTO segredos "
                    "(token, sender_id, sender_nome, sender_username, target, target_id, segredo, criado) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (token, sender_id, sender_nome, sender_username, target, target_id, segredo, time.time()))
                conn.execute(
                    "INSERT OR REPLACE INTO usuarios (user_id, nome, username) VALUES (?,?,?)",
                    (sender_id, sender_nome, sender_username))
                conn.commit()
            finally:
                conn.close()
    except Exception:
        return None
    if sender_nome:
        with _DIR_LOCK:
            if _DIR_CACHE is not None and all(
                    u["user_id"] != sender_id for u in _DIR_CACHE[1]):
                entrada = {"user_id": sender_id, "nome": sender_nome,
                           "titulo": "", "dia": _dia_hoje()}
                _DIR_CACHE[1].append(entrada)
                _DIR_CACHE[2].setdefault(sender_nome.casefold(), []).append(entrada)
    return token


def whisper_get(token):
    with escrita_autorizada() as autorizado:
        return _whisper_get_autorizado(token, expirar=autorizado)


def _whisper_get_autorizado(token, expirar=True):
    try:
        conn = _db()
        if conn is None:
            return None
        with _WHISPER_LOCK:
            try:
                if expirar:
                    conn.execute("DELETE FROM segredos WHERE criado < ?",
                                 (time.time() - SEGREDO_TTL,))
                row = conn.execute(
                    "SELECT token, sender_id, sender_nome, sender_username, target, target_id, segredo, criado "
                    "FROM segredos WHERE token=?", (token,)).fetchone()
                if expirar:
                    conn.commit()
            finally:
                conn.close()
        return _linha_segredo(row)
    except Exception:
        return None


def whisper_claim(token):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("whisper_claim pulado durante o restore")
            return None
        return _whisper_claim_autorizado(token)


def _whisper_claim_autorizado(token):
    try:
        conn = _db()
        if conn is None:
            return None
        with _WHISPER_LOCK:
            try:
                conn.execute("DELETE FROM segredos WHERE criado < ?",
                             (time.time() - SEGREDO_TTL,))
                row = conn.execute(
                    "DELETE FROM segredos WHERE token=? AND criado >= ? "
                    "RETURNING token, sender_id, sender_nome, sender_username, target, target_id, segredo, criado",
                    (token, time.time() - SEGREDO_TTL)).fetchone()
                conn.commit()
            finally:
                conn.close()
        return _linha_segredo(row)
    except Exception:
        return None


def whisper_restore(row):
    if not row:
        return False
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("whisper_restore pulado durante o restore")
            return False
        return _whisper_restore_autorizado(row)


def _whisper_restore_autorizado(row):
    try:
        conn = _db()
        if conn is None:
            return False
        with _WHISPER_LOCK:
            try:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO segredos "
                    "(token, sender_id, sender_nome, sender_username, target, target_id, segredo, criado) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (row["token"], row["sender_id"], row["sender_nome"],
                     row["sender_username"], row["target"], row["target_id"],
                     row["segredo"], row["criado"]))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()
    except Exception:
        return False


def whisper_delete(token):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("whisper_delete pulado durante o restore")
            return False
        return _whisper_delete_autorizado(token)


def _whisper_delete_autorizado(token):
    try:
        conn = _db()
        if conn is None:
            return False
        with _WHISPER_LOCK:
            try:
                cur = conn.execute("DELETE FROM segredos WHERE token=?", (token,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()
    except Exception:
        return False


def _diretorio():
    global _DIR_CACHE
    with _DIR_LOCK:
        agora = time.time()
        if _DIR_CACHE is not None and agora - _DIR_CACHE[0] < _DIR_TTL:
            return _DIR_CACHE[1]
        vistos = {}
        falhou = False
        try:
            conn = sqlite3.connect(f"file:{ROTINA_DB}?mode=ro", uri=True, timeout=15)
            try:
                titulos = dict(conn.execute("SELECT chat_id, titulo FROM chats"))
                for user_id, nome, chat_id, dia in conn.execute(
                        "SELECT user_id, nome, chat_id, dia FROM ("
                        "SELECT user_id, nome, chat_id, dia, "
                        "ROW_NUMBER() OVER (PARTITION BY user_id "
                        "ORDER BY dia DESC, chat_id ASC, nome ASC) AS rn "
                        "FROM msgs WHERE nome IS NOT NULL AND nome <> '') "
                        "WHERE rn = 1"):
                    if nome:
                        vistos[user_id] = {"user_id": user_id, "nome": nome,
                                           "titulo": titulos.get(chat_id, "") or "",
                                           "dia": dia or ""}
            finally:
                conn.close()
        except Exception:
            falhou = True
        try:
            conn = _db()
            if conn is None:
                falhou = True
            else:
                try:
                    for user_id, nome, _username in conn.execute(
                            "SELECT user_id, nome, username FROM usuarios "
                            "WHERE nome IS NOT NULL AND nome <> ''"):
                        if not nome:
                            continue
                        if user_id in vistos:
                            vistos[user_id]["nome"] = nome
                        else:
                            vistos[user_id] = {"user_id": user_id, "nome": nome,
                                               "titulo": "", "dia": ""}
                finally:
                    conn.close()
        except Exception:
            falhou = True
        if falhou and _DIR_CACHE is not None:
            _DIR_CACHE = (agora - _DIR_TTL + _DIR_FALHA_TTL,
                          _DIR_CACHE[1], _DIR_CACHE[2])
            return _DIR_CACHE[1]
        lista = sorted(vistos.values(),
                       key=lambda u: ((u.get("nome") or "").casefold(),
                                      u.get("user_id") or 0))
        lista.sort(key=lambda u: u.get("dia") or "", reverse=True)
        indice = {}
        for entrada in lista:
            if entrada.get("nome"):
                indice.setdefault(entrada["nome"].casefold(), []).append(entrada)
        carimbo = agora if not falhou else agora - _DIR_TTL + _DIR_FALHA_TTL
        _DIR_CACHE = (carimbo, lista, indice)
        return lista


def _indice_diretorio():
    _diretorio()
    return _DIR_CACHE[2]


def _candidatos(text):
    if not text:
        return None
    palavras = text.strip().split()
    if not palavras:
        return None
    if palavras[0].startswith("@"):
        target = palavras[0].lstrip("@")
        segredo = " ".join(palavras[1:]).strip()
        if not _USUARIO_RE.match(target) or not segredo:
            return None
        return segredo, [("@" + target, target, None, "")]
    for fim in range(len(palavras), 0, -1):
        nome = " ".join(palavras[:fim])
        segredo = " ".join(palavras[fim:]).strip()
        if not segredo:
            continue
        achados = _indice_diretorio().get(nome.casefold(), [])
        if achados:
            recentes = sorted(achados, key=lambda u: u.get("dia") or "",
                              reverse=True)[:MAX_HOMONIMOS]
            return segredo, [(u["nome"], u["nome"], u["user_id"], u["titulo"])
                             for u in recentes]
    return None


def _exibir(target, target_id):
    if target_id is not None:
        return target
    return "@" + target


def _placeholder(sender_nome, display):
    return (f"🔒 Mensagem secreta de <b>{html.escape(sender_nome)}</b> "
            f"para {html.escape(display)}")


def _artigo_ajuda():
    return InlineQueryResultArticle(
        id="ajuda",
        title="🔒 Sussurro secreto",
        description="Digite @usuario ou nome e a mensagem",
        input_message_content=InputTextMessageContent(
            "🔒 <b>Sussurro secreto</b>\n\n"
            "Digite <code>@monkeydhyegobot @usuario &lt;mensagem&gt;</code> ou "
            "<code>@monkeydhyegobot nome &lt;mensagem&gt;</code> "
            "e toque no resultado para enviar.",
            parse_mode="HTML"),
    )


async def whisper_inline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.inline_query
    if not query or not query.from_user:
        return
    parsed = await asyncio.to_thread(_candidatos, query.query or "")
    if parsed is None:
        try:
            await query.answer([_artigo_ajuda()], cache_time=0, is_personal=True)
        except Exception:
            pass
        return
    segredo, candidatos = parsed
    sender_nome = _safe(query.from_user.first_name)
    artigos = []
    for display, target, target_id, titulo in candidatos:
        token = await asyncio.to_thread(
            whisper_save, query.from_user.id, sender_nome, target, segredo, target_id,
            getattr(query.from_user, "username", None))
        if token is None:
            continue
        descricao = "Somente você e a pessoa marcada vão conseguir ler (janela de aviso de até 200 caracteres)"
        if len(candidatos) > 1 and titulo:
            descricao = f"Do grupo {titulo} — " + descricao[0].lower() + descricao[1:]
        artigos.append(InlineQueryResultArticle(
            id=token,
            title=f"🔒 Sussurro para {display}",
            description=descricao,
            input_message_content=InputTextMessageContent(
                _placeholder(sender_nome, display), parse_mode="HTML"),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("👁️ Ver mensagem secreta", callback_data=f"wh_{token}"),
            ]]),
        ))
    if not artigos:
        artigos = [InlineQueryResultArticle(
            id="erro",
            title="❌ Não consegui criar o sussurro",
            description="Tente de novo em instantes",
            input_message_content=InputTextMessageContent(
                "❌ Não consegui criar o sussurro, tente de novo."),
        )]
    try:
        await query.answer(artigos, cache_time=0, is_personal=True)
    except Exception:
        pass


async def callback_whisper(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("wh_"):
        return
    row = await asyncio.to_thread(whisper_get, query.data[3:])
    if row is None:
        await query.answer("Esta mensagem expirou ou já foi lida.", show_alert=True)
        return
    if row["target_id"] is not None:
        is_target = query.from_user is not None and query.from_user.id == row["target_id"]
    else:
        clicou = (getattr(query.from_user, "username", None) or "").lower()
        is_target = clicou == row["target"].lower()
    is_sender = query.from_user is not None and query.from_user.id == row["sender_id"]
    if not (is_target or is_sender):
        await query.answer("🔒 Esta mensagem não é para você.", show_alert=True)
        return
    if time.time() - row["criado"] > SEGREDO_TTL:
        await asyncio.to_thread(whisper_delete, row["token"])
        await query.answer("Esta mensagem expirou.", show_alert=True)
        return
    if is_target:
        row = await asyncio.to_thread(whisper_claim, row["token"])
        if row is None:
            await query.answer("Esta mensagem expirou ou já foi lida.", show_alert=True)
            return
    if is_sender and not is_target:
        agora = time.monotonic()
        ultimo = _previa_cooldown.get(row["token"])
        if ultimo is not None and agora - ultimo < PREVIA_COOLDOWN_SEGUNDOS:
            await query.answer("Aguarde alguns segundos para ver a prévia de novo.")
            return
        _previa_cooldown[row["token"]] = agora
        while len(_previa_cooldown) > 500:
            _previa_cooldown.pop(next(iter(_previa_cooldown)))
    segredo = row["segredo"]
    if len(segredo) > ALERTA_MAX:
        segredo = segredo[:ALERTA_MAX - 1] + "…"
    try:
        await query.answer(segredo, show_alert=True)
    except BaseException:
        if is_target:
            await asyncio.to_thread(whisper_restore, row)
        raise
    if not is_target:
        return
    if row.get("sender_username"):
        prefill = f"@{row['sender_username']} "
    else:
        prefill = f"{row['sender_nome']} "
    try:
        await query.edit_message_text(
            f"🔒 Mensagem secreta de {html.escape(row['sender_nome'])} para "
            f"{html.escape(_exibir(row['target'], row['target_id']))} — lida.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("↩️ Responder", switch_inline_query_current_chat=prefill),
            ]]))
    except Exception:
        pass
