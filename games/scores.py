"""Placares de vitória/derrota/empate com gravação atômica da partida."""
import logging
import sqlite3
import threading
from contextlib import closing

from utils import escrita_autorizada

logger = logging.getLogger(__name__)
_SCORES_INIT_LOCK = threading.RLock()
_SCORES_SCHEMA_PATHS = set()
_SCORES_WRITE_LOCK = threading.Lock()
_SCORES_TIMEOUT_SECONDS = 15.0


def _connect(path):
    connection = sqlite3.connect(path, timeout=_SCORES_TIMEOUT_SECONDS)
    try:
        connection.execute(f"PRAGMA busy_timeout = {int(_SCORES_TIMEOUT_SECONDS * 1000)}")
        if path not in _SCORES_SCHEMA_PATHS:
            with _SCORES_INIT_LOCK:
                if path not in _SCORES_SCHEMA_PATHS:
                    connection.execute("PRAGMA journal_mode = WAL")
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS placar "
                        "(user_id INTEGER PRIMARY KEY, nome TEXT, v INTEGER DEFAULT 0, "
                        "d INTEGER DEFAULT 0, e INTEGER DEFAULT 0)")
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS partidas_registradas "
                        "(chave TEXT PRIMARY KEY)")
                    connection.commit()
                    _SCORES_SCHEMA_PATHS.add(path)
    except BaseException:
        connection.close()
        raise
    return connection


def register(path, results, chave=None):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Placar não gravado durante o restore")
            return False
        return _register(path, results, chave)


def _register(path, results, chave=None):
    """Confirma todos os jogadores juntos; um banco indisponível não trava o fim do jogo."""
    vistos = set()
    unicos = []
    for uid, name, column in results:
        if uid and uid not in vistos:
            vistos.add(uid)
            unicos.append((uid, name, column))
    results = unicos
    if any(column not in ('v', 'd', 'e') for _, _, column in results):
        raise ValueError("Tipo de resultado inválido")
    try:
        with _SCORES_WRITE_LOCK, closing(_connect(path)) as connection, connection:
            if chave:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS partidas_registradas "
                    "(chave TEXT PRIMARY KEY)")
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO partidas_registradas (chave) VALUES (?)",
                    (chave,))
                if cursor.rowcount == 0:
                    return True
                connection.execute(
                    "DELETE FROM partidas_registradas WHERE rowid <= "
                    "(SELECT COALESCE(MAX(rowid), 0) - 5000 FROM partidas_registradas)")
            for uid, name, column in results:
                connection.execute(
                    f"INSERT INTO placar (user_id, nome, {column}) VALUES (?, ?, 1) "
                    f"ON CONFLICT(user_id) DO UPDATE SET {column}={column}+1, nome=COALESCE(NULLIF(excluded.nome, ''), placar.nome)",
                    (uid, name))
        return True
    except sqlite3.Error:
        logger.exception("Falha ao salvar resultado da partida")
        return False


def leaderboard(path):
    try:
        with closing(_connect(path)) as connection:
            return connection.execute(
                "SELECT nome, v, e, d FROM placar ORDER BY v DESC, e DESC, d ASC, nome ASC LIMIT 10").fetchall()
    except sqlite3.Error:
        logger.exception("Falha ao consultar placar")
        return None
