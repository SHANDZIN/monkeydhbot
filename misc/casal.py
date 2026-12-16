import asyncio
import logging
import random
import sqlite3
import time
from pathlib import Path

from telegram import MessageEntity, User

from utils import escrita_autorizada

BASE = Path(__file__).resolve().parent.parent
DB = BASE / "rotina.db"
logger = logging.getLogger(__name__)
LOTE_VERIFICACAO = 50


def _falantes(chat_id, db_path=None):
    conn = sqlite3.connect(str(db_path or DB), timeout=15)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn.execute(
            "SELECT m.user_id, (SELECT latest.nome FROM msgs latest "
            "WHERE latest.chat_id=m.chat_id AND latest.user_id=m.user_id "
            "AND latest.nome IS NOT NULL AND latest.nome <> '' "
            "ORDER BY latest.dia DESC LIMIT 1) "
            "FROM msgs m WHERE m.chat_id=? GROUP BY m.user_id",
            (chat_id,)).fetchall()
    finally:
        conn.close()


def escolher_casal(chat_id, rng=None, db_path=None, falantes=None):
    if falantes is None:
        falantes = _falantes(chat_id, db_path)
    falantes = [(uid, nome) for uid, nome in falantes if nome]
    if len(falantes) < 2:
        return None
    return tuple((rng or random).sample(falantes, 2))


async def membros_atuais(bot, chat_id, falantes):
    semaforo = asyncio.Semaphore(10)

    async def verificar(user_id, nome):
        async with semaforo:
            try:
                membro = await bot.get_chat_member(chat_id, user_id)
                status = membro.status
                if status in ("creator", "administrator", "member"):
                    return (user_id, nome)
                if status == "restricted" and getattr(membro, "is_member", False):
                    return (user_id, nome)
            except Exception:
                return None
        return False

    resultados = []
    for inicio in range(0, len(falantes), LOTE_VERIFICACAO):
        lote = falantes[inicio:inicio + LOTE_VERIFICACAO]
        resultados.extend(await asyncio.gather(
            *(verificar(uid, nome) for uid, nome in lote)))
    return [r for r in resultados if r]


def _dia_hoje():
    return time.strftime('%Y-%m-%d', time.gmtime(time.time() - 3 * 3600))


def obter_casal(chat_id, dia=None, rng=None, db_path=None, falantes=None):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Casal não gravado durante o restore")
            return None
        return _obter_casal(chat_id, dia, rng, db_path, falantes)


def _obter_casal(chat_id, dia=None, rng=None, db_path=None, falantes=None):
    dia = dia or _dia_hoje()
    conn = sqlite3.connect(str(db_path or DB), timeout=15)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS casal "
            "(chat_id INTEGER, dia TEXT, user_a INTEGER, nome_a TEXT, "
            "user_b INTEGER, nome_b TEXT, PRIMARY KEY (chat_id, dia))")
        with conn:
            conn.execute(
                "DELETE FROM casal WHERE dia < date(?, '-180 days')", (dia,))
        validos = None
        if falantes is not None:
            validos = {uid for uid, nome in falantes if nome}
        for _tentativa in range(3):
            row = conn.execute(
                "SELECT user_a, nome_a, user_b, nome_b FROM casal "
                "WHERE chat_id=? AND dia=?", (chat_id, dia)).fetchone()
            if row:
                if validos is None or {row[0], row[2]} <= validos:
                    return ((row[0], row[1]), (row[2], row[3]))
                with conn:
                    conn.execute(
                        "DELETE FROM casal WHERE chat_id=? AND dia=?",
                        (chat_id, dia))
                continue
            par = escolher_casal(chat_id, rng, db_path, falantes)
            if not par:
                return None
            (id_a, nome_a), (id_b, nome_b) = par
            with conn:
                conn.execute("INSERT OR IGNORE INTO casal VALUES (?,?,?,?,?,?)",
                             (chat_id, dia, id_a, nome_a, id_b, nome_b))
        return None
    finally:
        conn.close()


def _segundos_ate_21h(agora):
    t = time.gmtime(agora)
    resto = 21 * 3600 - (t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec)
    if resto < 0:
        resto += 86400
    return resto


def _u16(texto):
    return len(texto.encode("utf-16-le")) // 2


def mensagem_casal(par, agora=None):
    (id_a, nome_a), (id_b, nome_b) = par
    nome_a = str(nome_a or "Alguém")
    nome_b = str(nome_b or "Alguém")
    resto = _segundos_ate_21h(time.time() - 3 * 3600 if agora is None else agora)
    horas, resto = divmod(resto, 3600)
    minutos, segundos = divmod(resto, 60)
    prefixo = "Casal do dia:\n"
    texto = (
        prefixo + f"{nome_a} + {nome_b} = ❤️\n\n"
        f"Novo casal do dia poderá ser escolhido em {horas} horas {minutos} minutos {segundos} segundos"
    )
    entidades = [
        MessageEntity(MessageEntity.TEXT_MENTION, _u16(prefixo), _u16(nome_a),
                      user=User(id_a, nome_a, False)),
        MessageEntity(MessageEntity.TEXT_MENTION, _u16(prefixo) + _u16(nome_a) + _u16(" + "),
                      _u16(nome_b), user=User(id_b, nome_b, False)),
    ]
    return texto, entidades


def texto_casal(par, agora=None):
    return mensagem_casal(par, agora)[0]
