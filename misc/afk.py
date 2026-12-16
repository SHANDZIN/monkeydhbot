import asyncio
import html
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from telegram import Update
from telegram.ext import ContextTypes
from games import safe_name as _safe
from utils import escrita_autorizada

logger = logging.getLogger(__name__)

BASE_AFK = os.path.dirname(os.path.abspath(__file__))
AFK_DB = os.path.join(BASE_AFK, "afk.db")
_AFK_LOCK = threading.Lock()
_AFK_SCHEMA = set()
MAX_MENCOES = 5
MAX_MOTIVO_CHARS = 100
AVISO_COOLDOWN_SEGUNDOS = 60
IDS_FALHA_TTL_SEGUNDOS = 30
_afk_ids = set()
_afk_ids_db = None
_afk_ids_falha_db = None
_afk_ids_falha_ate = 0.0
_aviso_cooldown = {}


def _ids_afk():
    global _afk_ids, _afk_ids_db, _afk_ids_falha_db, _afk_ids_falha_ate
    if _afk_ids_db != AFK_DB:
        if _afk_ids_falha_db == AFK_DB and time.monotonic() < _afk_ids_falha_ate:
            return _afk_ids
        try:
            conn = _db()
            if conn is None:
                raise RuntimeError("afk db indisponível")
            with _AFK_LOCK:
                try:
                    novos = {row[0] for row in conn.execute("SELECT user_id FROM afk")}
                finally:
                    conn.close()
        except Exception:
            _afk_ids_falha_db = AFK_DB
            _afk_ids_falha_ate = time.monotonic() + IDS_FALHA_TTL_SEGUNDOS
            return _afk_ids
        _afk_ids = novos
        _afk_ids_db = AFK_DB
        _afk_ids_falha_db = None
        _afk_ids_falha_ate = 0.0
    return _afk_ids


def _limpar_falha_ids():
    global _afk_ids_falha_db, _afk_ids_falha_ate
    if _afk_ids_falha_db == AFK_DB:
        _afk_ids_falha_db = None
        _afk_ids_falha_ate = 0.0


async def _ids_afk_async():
    if _afk_ids_db == AFK_DB or (
            _afk_ids_falha_db == AFK_DB and time.monotonic() < _afk_ids_falha_ate):
        return _afk_ids
    return await asyncio.to_thread(_ids_afk)


def _db():
    conn = None
    try:
        conn = sqlite3.connect(AFK_DB, timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        if AFK_DB not in _AFK_SCHEMA:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS afk "
                "(user_id INTEGER, nome TEXT, username TEXT, "
                "motivo TEXT, desde REAL, mencoes TEXT, PRIMARY KEY (user_id))")
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='afk'").fetchone()
            if row and "PRIMARY KEY (user_id)" not in row[0]:
                conn.execute("DROP TABLE afk")
                conn.execute(
                    "CREATE TABLE afk "
                    "(user_id INTEGER, nome TEXT, username TEXT, "
                    "motivo TEXT, desde REAL, mencoes TEXT, PRIMARY KEY (user_id))")
            conn.commit()
            _AFK_SCHEMA.add(AFK_DB)
        return conn
    except Exception:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return None


def _linha(row):
    if row is None:
        return None
    try:
        mencoes = json.loads(row[5]) if row[5] else []
    except Exception:
        mencoes = []
    if not isinstance(mencoes, list):
        mencoes = []
    mencoes = [m for m in mencoes if isinstance(m, dict)
               and (isinstance(m.get("nome"), str) or isinstance(m.get("username"), str))]
    try:
        desde = float(row[4])
        if not math.isfinite(desde):
            desde = time.time()
    except (TypeError, ValueError):
        desde = time.time()
    return {"user_id": row[0], "nome": row[1] or "", "username": row[2],
            "motivo": row[3] or "", "desde": desde, "mencoes": mencoes}


def afk_set(user_id, nome, username, motivo):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("afk_set pulado durante o restore")
            return False
        return _afk_set_autorizado(user_id, nome, username, motivo)


def _afk_set_autorizado(user_id, nome, username, motivo):
    try:
        conn = _db()
        if conn is None:
            return False
        with _AFK_LOCK:
            try:
                conn.execute(
                    "INSERT INTO afk "
                    "(user_id, nome, username, motivo, desde, mencoes) "
                    "VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "nome=excluded.nome, username=excluded.username, "
                    "motivo=CASE WHEN excluded.motivo='' THEN afk.motivo "
                    "ELSE excluded.motivo END, "
                    "desde=COALESCE(afk.desde, excluded.desde)",
                    (user_id, nome, username, (motivo or "")[:MAX_MOTIVO_CHARS],
                     time.time(), "[]"))
                conn.commit()
            finally:
                conn.close()
    except Exception:
        return False
    _limpar_falha_ids()
    _ids_afk().add(user_id)
    return True


def afk_get(user_id):
    try:
        conn = _db()
        if conn is None:
            return None
        with _AFK_LOCK:
            try:
                row = conn.execute(
                    "SELECT user_id, nome, username, motivo, desde, mencoes "
                    "FROM afk WHERE user_id=?", (user_id,)).fetchone()
            finally:
                conn.close()
        return _linha(row)
    except Exception:
        return None


def afk_get_by_username(username):
    if not username:
        return None
    try:
        conn = _db()
        if conn is None:
            return None
        with _AFK_LOCK:
            try:
                row = conn.execute(
                    "SELECT user_id, nome, username, motivo, desde, mencoes "
                    "FROM afk WHERE lower(username)=lower(?)", (username,)).fetchone()
            finally:
                conn.close()
        return _linha(row)
    except Exception:
        return None


def afk_clear(user_id):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("afk_clear pulado durante o restore")
            return None
        return _afk_clear_autorizado(user_id)


def _afk_clear_autorizado(user_id):
    try:
        conn = _db()
        if conn is None:
            return None
        with _AFK_LOCK:
            try:
                row = _linha(conn.execute(
                    "SELECT user_id, nome, username, motivo, desde, mencoes "
                    "FROM afk WHERE user_id=?", (user_id,)).fetchone())
                if row is not None:
                    conn.execute("DELETE FROM afk WHERE user_id=?", (user_id,))
                    conn.commit()
            finally:
                conn.close()
    except Exception:
        return None
    _limpar_falha_ids()
    _ids_afk().discard(user_id)
    return row


def afk_add_mention(user_id, uid, nome, username=None):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Menção AFK não gravada durante o restore")
            return afk_get(user_id)
        return _afk_add_mention_autorizado(user_id, uid, nome, username)


def _afk_add_mention_autorizado(user_id, uid, nome, username=None):
    try:
        conn = _db()
        if conn is None:
            return None
        with _AFK_LOCK:
            try:
                row = _linha(conn.execute(
                    "SELECT user_id, nome, username, motivo, desde, mencoes "
                    "FROM afk WHERE user_id=?", (user_id,)).fetchone())
                if row is None:
                    return None
                mencoes = row["mencoes"]
                if all(m.get("uid") != uid for m in mencoes):
                    mencoes = (mencoes + [{"uid": uid, "nome": nome,
                                           "username": username}])[-MAX_MENCOES:]
                    cur = conn.execute(
                        "UPDATE afk SET mencoes=? WHERE user_id=?",
                        (json.dumps(mencoes), user_id))
                    if cur.rowcount == 0:
                        conn.rollback()
                        return None
                    conn.commit()
                    row["mencoes"] = mencoes
                return row
            finally:
                conn.close()
    except Exception:
        return None


def _desde_fmt(desde, agora=None):
    try:
        desde = float(desde)
        if not math.isfinite(desde):
            desde = agora if agora is not None else time.time()
    except (TypeError, ValueError):
        desde = agora if agora is not None else time.time()
    segs = int((agora if agora is not None else time.time()) - desde)
    if segs < 60:
        return "menos de 1 min"
    if segs < 3600:
        return f"{segs // 60} min"
    if segs < 86400:
        return f"{segs // 3600}h {(segs % 3600) // 60}min"
    return f"{segs // 86400}d {(segs % 86400) // 3600}h"


def _trecho_utf16(texto, offset, length):
    bruto = texto.encode("utf-16-le")
    return bruto[offset * 2:(offset + length) * 2].decode("utf-16-le", errors="ignore")


async def _alvos(msg):
    alvos = []

    def add(uid):
        if uid and uid not in alvos:
            alvos.append(uid)

    reply = getattr(msg, "reply_to_message", None)
    if reply is not None and getattr(reply, "from_user", None) is not None:
        add(reply.from_user.id)
    for entidades, texto in ((getattr(msg, "entities", None), getattr(msg, "text", None)),
                             (getattr(msg, "caption_entities", None), getattr(msg, "caption", None))):
        if not entidades or not texto:
            continue
        for ent in entidades:
            if ent.type == "text_mention" and getattr(ent, "user", None) is not None:
                add(ent.user.id)
            elif ent.type == "mention":
                nome = _trecho_utf16(texto, ent.offset, ent.length).lstrip("@").strip()
                row = await asyncio.to_thread(afk_get_by_username, nome)
                if row is not None:
                    add(row["user_id"])
    return alvos


async def cmd_afk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = update.effective_user
    if not msg or not user:
        return
    if getattr(update.effective_chat, "type", None) not in ("group", "supergroup"):
        await msg.reply_text("O /afk só funciona em grupos.")
        return
    motivo = re.sub(r"\s+", " ", re.sub(
        r"[*_`\[\]\\]", "",
        " ".join(getattr(context, "args", []) or []))).strip()[:MAX_MOTIVO_CHARS]
    nome = _safe(user.first_name)
    anterior = await asyncio.to_thread(afk_get, user.id)
    ja = anterior is not None
    if not motivo and anterior is not None:
        motivo = anterior["motivo"]
    if not await asyncio.to_thread(afk_set, user.id, nome, getattr(user, "username", None), motivo):
        await msg.reply_text("❌ Não consegui registrar seu AFK, tente de novo.")
        return
    linha = f"\nMotivo: {motivo}" if motivo else ""
    if ja:
        await msg.reply_text(f"💤 **{nome}** continua ausente.{linha}", parse_mode="Markdown")
    else:
        await msg.reply_text(f"💤 **{nome}** está ausente no momento.{linha}", parse_mode="Markdown")


def _comando(msg):
    texto = (getattr(msg, "text", None) or "").lstrip()
    if not texto.startswith("/"):
        return None
    bruto = texto[1:].split(None, 1)[0] if texto[1:].strip() else ""
    nome = bruto.split("@", 1)[0].lower()
    return nome or None


async def afk_watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = update.effective_user
    if not msg or not user or getattr(user, "is_bot", False):
        return
    comando = _comando(msg)
    if comando == "afk":
        return
    bruto = (getattr(msg, "text", None) or "").lstrip()
    if bruto.startswith("/") and "@" in bruto.split(None, 1)[0]:
        alvo_bot = bruto.split(None, 1)[0].split("@", 1)[1].lower()
        meu = (getattr(getattr(context, "bot", None), "username", None) or "").lower()
        if alvo_bot and alvo_bot != meu:
            return
    ids = await _ids_afk_async()
    falou = bool((getattr(msg, "text", None) or "").strip()
                 or (getattr(msg, "caption", None) or "").strip())
    volta = await asyncio.to_thread(afk_clear, user.id) if falou and user.id in ids else None
    if volta is not None:
        texto = (f"👋 <b>{html.escape(_safe(user.first_name))}</b> voltou! "
                 f"Você esteve ausente por {_desde_fmt(volta['desde'])}.")
        nomes = [("@" + html.escape(m["username"])) if m.get("username")
                 else html.escape(m.get("nome") or "")
                 for m in volta["mencoes"] if m.get("nome") or m.get("username")]
        if nomes:
            texto += f"\n\nEnquanto você estava fora, procuraram por você: {', '.join(nomes)}."
        try:
            await msg.reply_text(texto, parse_mode="HTML")
        except Exception:
            pass
    if comando is not None:
        return
    if not ids:
        return
    for tid in await _alvos(msg):
        if tid == user.id or tid not in ids:
            continue
        row = await asyncio.to_thread(
            afk_add_mention, tid, user.id, _safe(user.first_name),
            getattr(user, "username", None))
        if row is None:
            continue
        chave = (getattr(update.effective_chat, "id", None), tid, user.id)
        agora = time.monotonic()
        if chave in _aviso_cooldown and agora - _aviso_cooldown[chave] < AVISO_COOLDOWN_SEGUNDOS:
            continue
        _aviso_cooldown.pop(chave, None)
        _aviso_cooldown[chave] = agora
        while len(_aviso_cooldown) > 500:
            _aviso_cooldown.pop(next(iter(_aviso_cooldown)))
        linha = f"\nMotivo: {row['motivo']}" if row["motivo"] else ""
        try:
            await msg.reply_text(
                f"💤 **{row['nome']}** está ausente há {_desde_fmt(row['desde'])}, "
                f"irei avisá-lo quando voltar.{linha}",
                parse_mode="Markdown")
        except Exception:
            if _aviso_cooldown.get(chave) == agora:
                _aviso_cooldown.pop(chave, None)
            continue
