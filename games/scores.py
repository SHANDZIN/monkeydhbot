"""Placares de vitória/derrota/empate com gravação atômica da partida."""
import logging
import sqlite3
from contextlib import closing

logger = logging.getLogger(__name__)


def _connect(path):
    connection = sqlite3.connect(path, timeout=0.5)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS placar "
            "(user_id INTEGER PRIMARY KEY, nome TEXT, v INTEGER DEFAULT 0, "
            "d INTEGER DEFAULT 0, e INTEGER DEFAULT 0)")
    except BaseException:
        connection.close()
        raise
    return connection


def register(path, results):
    """Confirma todos os jogadores juntos; um banco indisponível não trava o fim do jogo."""
    results = [(uid, name, column) for uid, name, column in results if uid]
    if any(column not in ('v', 'd', 'e') for _, _, column in results):
        raise ValueError("Tipo de resultado inválido")
    try:
        with closing(_connect(path)) as connection, connection:
            for uid, name, column in results:
                connection.execute(
                    f"INSERT INTO placar (user_id, nome, {column}) VALUES (?, ?, 1) "
                    f"ON CONFLICT(user_id) DO UPDATE SET {column}={column}+1, nome=excluded.nome",
                    (uid, name))
        return True
    except sqlite3.Error:
        logger.exception("Falha ao salvar resultado da partida")
        return False


def leaderboard(path):
    try:
        with closing(_connect(path)) as connection:
            return connection.execute(
                "SELECT nome, v, e, d FROM placar ORDER BY v DESC, e DESC LIMIT 10").fetchall()
    except sqlite3.Error:
        logger.exception("Falha ao consultar placar")
        return None
