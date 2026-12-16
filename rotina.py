import hashlib
import json
import re
import html
import signal
import logging
import time
import asyncio
import shutil
import sqlite3
import os
import tempfile
import threading
import zipfile
from functools import wraps
from telegram import Update
from telegram.ext import ContextTypes
from utils import (RESTORE_MAX_SEGUNDOS, escrita_autorizada, marcar_restore,
                   owner_id, restore_ativo, versao_bot)
from diagnostics import flush_pendentes, redact
from games import safe_name
from misc.casal import _falantes, membros_atuais, mensagem_casal, obter_casal

BASE_ROT = os.path.dirname(os.path.abspath(__file__))
DB_ROT = os.path.join(BASE_ROT, "rotina.db")
logger = logging.getLogger(__name__)
_maintenance_busy = False
_restore_busy = False
_DB_INIT_LOCK = threading.RLock()
_ROT_WRITE_LOCK = threading.Lock()
_DB_SCHEMA_PATHS = set()
_DB_TIMEOUT_SECONDS = 15.0
_ZIP_ARQUIVO_MAX = 512 * 1024 * 1024
_ZIP_TOTAL_MAX = 1024 * 1024 * 1024
_MANIFESTO_NOME = "manifesto.json"
_MANIFESTO_MAX = 1024 * 1024


def _restore_em_andamento():
    return _restore_busy or restore_ativo()


async def _aguardar_fim_restore():
    limite = time.monotonic() + RESTORE_MAX_SEGUNDOS
    while _restore_em_andamento() and time.monotonic() < limite:
        await asyncio.sleep(0.5)


def _exclusive_maintenance(callback):
    @wraps(callback)
    async def guarded(update, context):
        global _maintenance_busy
        user = update.effective_user
        message = getattr(update, 'effective_message', None) or getattr(update, 'message', None)
        if not user or not message:
            return
        owner = owner_id()
        if not owner or user.id != owner:
            await message.reply_text("🔒 Somente o dono.")
            return
        if _maintenance_busy:
            await message.reply_text("⏳ Já há uma atualização, reinicialização ou restauração em andamento.")
            return
        _maintenance_busy = True
        try:
            return await callback(update, context)
        finally:
            _maintenance_busy = False
    return guarded


async def _run_command(args, timeout, env_extra=None):
    env = None
    if env_extra:
        env = {**os.environ, **env_extra}
    process = await asyncio.create_subprocess_exec(
        *args, cwd=BASE_ROT, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True, env=env)
    limite = 262144
    partes = []
    tamanho = 0

    async def _ler():
        nonlocal tamanho
        while True:
            chunk = await process.stdout.read(65536)
            if not chunk:
                return
            partes.append(chunk)
            tamanho += len(chunk)
            while tamanho > limite and len(partes) > 1:
                tamanho -= len(partes.pop(0))
            if tamanho > limite:
                partes[0] = partes[0][-limite:]
                tamanho = limite

    try:
        if getattr(process, "stdout", None) is None:
            output, _ = await asyncio.wait_for(process.communicate(), timeout)
            return process.returncode, redact(output[-limite:].decode("utf-8", "replace").strip())
        await asyncio.wait_for(asyncio.gather(_ler(), process.wait()), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        try:
            if getattr(process, "stdout", None) is None:
                await process.communicate()
            else:
                await process.wait()
        except Exception:
            pass
        raise
    return process.returncode, redact(b"".join(partes).decode("utf-8", "replace").strip())


async def _restart_process(status, text, espera=1):
    import sys
    import json
    await asyncio.sleep(espera)
    path = os.path.join(BASE_ROT, ".restart.json")
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=BASE_ROT, delete=False) as target:
            staged = target.name
            json.dump({"chat": status.chat_id, "msg": status.message_id, "text": text}, target)
        try:
            os.replace(staged, path)
        finally:
            if os.path.exists(staged):
                os.unlink(staged)
    except OSError:
        logger.warning("Não foi possível salvar a confirmação do reinício", exc_info=True)
    try:
        flush_pendentes()
    except Exception:
        pass
    try:
        os.execv(sys.executable, [sys.executable, os.path.join(BASE_ROT, "main.py")])
    except OSError:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise

def _db(check_same_thread=True):
    if not os.path.exists(DB_ROT):
        _DB_SCHEMA_PATHS.discard(DB_ROT)
    conn = sqlite3.connect(DB_ROT, timeout=_DB_TIMEOUT_SECONDS,
                           check_same_thread=check_same_thread)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(_DB_TIMEOUT_SECONDS * 1000)}")
        if DB_ROT not in _DB_SCHEMA_PATHS:
            with _DB_INIT_LOCK:
                if DB_ROT not in _DB_SCHEMA_PATHS:
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS msgs "
                        "(chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER DEFAULT 0, "
                        "PRIMARY KEY (chat_id, user_id, dia))")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS chats "
                        "(chat_id INTEGER PRIMARY KEY, tipo TEXT, titulo TEXT)")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS envios "
                        "(tipo TEXT, dia TEXT, slot TEXT, PRIMARY KEY (tipo, dia, slot))")
                    conn.execute('CREATE INDEX IF NOT EXISTS msgs_por_dia ON msgs(chat_id, dia)')
                    conn.commit()
                    _DB_SCHEMA_PATHS.add(DB_ROT)
    except BaseException:
        conn.close()
        raise
    return conn


def _safe(nome):
    return safe_name(nome, 'alguém')


async def contar_msg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if _restore_em_andamento():
        return
    try:
        msg = update.message
        if not msg or not msg.from_user or msg.from_user.is_bot:
            return
        chat = update.effective_chat
        if chat is None:
            return
        dia = time.strftime('%Y-%m-%d', time.gmtime(time.time() - 3 * 3600))
        await asyncio.to_thread(_registrar_msg, chat.id, chat.type, (chat.title or 'pv')[:60],
                                msg.from_user.id, _safe(msg.from_user.first_name), dia)
    except Exception:
        logger.exception("Falha ao registrar contagem de mensagens")


_write_conn = None
_write_conn_db = None
_chats_vistos = {}


def _registrar_msg(chat_id, tipo, titulo, user_id, nome, dia):
    global _write_conn, _write_conn_db
    with escrita_autorizada() as autorizado:
        if not autorizado or _restore_busy:
            logger.info("Escrita pulada durante o restore: contagem de mensagens")
            return
        with _ROT_WRITE_LOCK:
            if _write_conn is None or _write_conn_db != DB_ROT:
                if _write_conn is not None:
                    _write_conn.close()
                _write_conn = _db(check_same_thread=False)
                _write_conn_db = DB_ROT
            conn = _write_conn
            pendente = None
            try:
                with conn:
                    if _chats_vistos.get((DB_ROT, chat_id)) != (tipo, titulo):
                        conn.execute(
                            "INSERT INTO chats (chat_id, tipo, titulo) VALUES (?,?,?) "
                            "ON CONFLICT(chat_id) DO UPDATE SET tipo=excluded.tipo, titulo=excluded.titulo",
                            (chat_id, tipo, titulo))
                        pendente = (tipo, titulo)
                    conn.execute(
                        "INSERT INTO msgs (chat_id, user_id, nome, dia, qtd) VALUES (?,?,?,?,1) "
                        "ON CONFLICT(chat_id, user_id, dia) DO UPDATE SET qtd=qtd+1, nome=excluded.nome",
                        (chat_id, user_id, nome, dia))
                if pendente is not None:
                    _chats_vistos.pop((DB_ROT, chat_id), None)
                    _chats_vistos[(DB_ROT, chat_id)] = pendente
                    while len(_chats_vistos) > 1000:
                        _chats_vistos.pop(next(iter(_chats_vistos)), None)
            except Exception:
                _write_conn = None
                _write_conn_db = None
                conn.close()
                raise


def _top(chat_id, dias, limite=5):
    conn = _db()
    try:
        desde = time.strftime('%Y-%m-%d', time.gmtime(
            time.time() - 3 * 3600 - max(dias - 1, 0) * 86400))
        return conn.execute(
            "SELECT (SELECT latest.nome FROM msgs latest WHERE latest.chat_id=m.chat_id "
            "AND latest.user_id=m.user_id ORDER BY latest.dia DESC LIMIT 1), SUM(m.qtd) "
            "FROM msgs m WHERE m.chat_id=? AND m.dia>=? "
            "GROUP BY m.user_id ORDER BY SUM(m.qtd) DESC, m.user_id LIMIT ?",
            (chat_id, desde, limite)).fetchall()
    finally:
        conn.close()


def _top_periodo(chat_id, inicio, fim, limite=5):
    conn = _db()
    try:
        return conn.execute(
            "SELECT (SELECT latest.nome FROM msgs latest WHERE latest.chat_id=m.chat_id "
            "AND latest.user_id=m.user_id ORDER BY latest.dia DESC LIMIT 1), SUM(m.qtd) "
            "FROM msgs m WHERE m.chat_id=? AND m.dia>=? AND m.dia<=? "
            "GROUP BY m.user_id ORDER BY SUM(m.qtd) DESC, m.user_id LIMIT ?",
            (chat_id, inicio, fim, limite)).fetchall()
    finally:
        conn.close()


def _mes_anterior(ano, mes):
    if mes == 1:
        ano_ant, mes_ant = ano - 1, 12
    else:
        ano_ant, mes_ant = ano, mes - 1
    if mes_ant == 2:
        ultimo = 29 if ano_ant % 4 == 0 and (ano_ant % 100 != 0 or ano_ant % 400 == 0) else 28
    elif mes_ant in (4, 6, 9, 11):
        ultimo = 30
    else:
        ultimo = 31
    nomes = ("janeiro", "fevereiro", "março", "abril", "maio", "junho",
             "julho", "agosto", "setembro", "outubro", "novembro", "dezembro")
    return (f"{ano_ant:04d}-{mes_ant:02d}-01",
            f"{ano_ant:04d}-{mes_ant:02d}-{ultimo:02d}", nomes[mes_ant - 1])


def _chats_grupo():
    conn = _db()
    try:
        return [r[0] for r in conn.execute(
            "SELECT chat_id FROM chats WHERE tipo IN ('group','supergroup')").fetchall()]
    finally:
        conn.close()


def _chat_morto(error):
    texto = str(error).lower()
    return any(t in texto for t in (
        "chat not found", "bot was kicked", "bot is not a member",
        "group chat was deleted", "chat_id_invalid", "peer_id_invalid"))


def _esquecer_chat(chat_id):
    with escrita_autorizada() as autorizado:
        if not autorizado or _restore_busy:
            logger.info("Escrita pulada durante o restore: esquecer chat")
            return
        with _ROT_WRITE_LOCK:
            try:
                conn = _db()
                try:
                    with conn:
                        conn.execute("DELETE FROM chats WHERE chat_id=?", (chat_id,))
                finally:
                    conn.close()
            except Exception:
                logger.warning("Não foi possível esquecer o chat %s", chat_id, exc_info=True)
            _chats_vistos.pop((DB_ROT, chat_id), None)

def _migrar_chat_id(antigo, novo):
    if not antigo or not novo or antigo == novo:
        return False
    with escrita_autorizada() as autorizado:
        if not autorizado or _restore_busy:
            logger.info("Escrita pulada durante o restore: migração de chat")
            return False
        with _ROT_WRITE_LOCK:
            conn = _db()
            try:
                conn.execute(f"PRAGMA busy_timeout = {int(_DB_TIMEOUT_SECONDS * 1000)}")
                tabelas = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                with conn:
                    conn.execute(
                        "INSERT INTO msgs (chat_id, user_id, nome, dia, qtd) "
                        "SELECT ?, user_id, nome, dia, qtd FROM msgs WHERE chat_id=? "
                        "ON CONFLICT(chat_id, user_id, dia) DO UPDATE SET "
                        "qtd=qtd+excluded.qtd, nome=excluded.nome", (novo, antigo))
                    conn.execute("DELETE FROM msgs WHERE chat_id=?", (antigo,))
                    conn.execute(
                        "INSERT INTO chats (chat_id, tipo, titulo) "
                        "SELECT ?, 'supergroup', titulo FROM chats WHERE chat_id=? "
                        "ON CONFLICT(chat_id) DO UPDATE SET tipo='supergroup', "
                        "titulo=excluded.titulo", (novo, antigo))
                    conn.execute("DELETE FROM chats WHERE chat_id=?", (antigo,))
                    if "casal" in tabelas:
                        conn.execute(
                            "INSERT OR IGNORE INTO casal "
                            "(chat_id, dia, user_a, nome_a, user_b, nome_b) "
                            "SELECT ?, dia, user_a, nome_a, user_b, nome_b "
                            "FROM casal WHERE chat_id=?", (novo, antigo))
                        conn.execute("DELETE FROM casal WHERE chat_id=?", (antigo,))
                    if "chatbot_config" in tabelas:
                        conn.execute(
                            "INSERT OR IGNORE INTO chatbot_config (chat_id, ativo) "
                            "SELECT ?, ativo FROM chatbot_config WHERE chat_id=?",
                            (novo, antigo))
                        conn.execute(
                            "DELETE FROM chatbot_config WHERE chat_id=?", (antigo,))
            finally:
                conn.close()
            _chats_vistos.pop((DB_ROT, antigo), None)
            _chats_vistos.pop((DB_ROT, novo), None)
        return True


async def migrar_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if msg is None:
        return
    antigo = getattr(msg, "migrate_from_chat_id", None)
    novo = getattr(msg, "migrate_to_chat_id", None)
    chat = update.effective_chat
    if antigo and not novo and chat is not None:
        novo = chat.id
    if novo and not antigo and chat is not None:
        antigo = chat.id
    if not antigo or not novo or antigo == novo:
        return
    try:
        if await asyncio.to_thread(_migrar_chat_id, antigo, novo):
            logger.info("Chat migrado: %s -> %s (dados movidos)", antigo, novo)
    except Exception:
        logger.exception("Falha ao migrar dados do chat %s -> %s", antigo, novo)


def _apagar_casal(chat_id, dia):
    with escrita_autorizada() as autorizado:
        if not autorizado or _restore_busy:
            logger.info("Escrita pulada durante o restore: apagar casal")
            return
        try:
            conn = _db()
            try:
                with conn:
                    conn.execute("DELETE FROM casal WHERE chat_id=? AND dia=?", (chat_id, dia))
            finally:
                conn.close()
        except Exception:
            pass


def _fmt_top(titulo, rows):
    if not rows:
        return None
    linhas = [titulo, ""]
    for i, (nome, qtd) in enumerate(rows, 1):
        nome = _safe(nome)
        medal = {1: '🥇', 2: '🥈', 3: '🥉'}.get(i, f"{i}.")
        linhas.append(f"{medal} {nome} — {qtd} msgs")
    return "\n".join(linhas)


def _vacuum(path):
    """VACUUM compacta o sqlite (reaproveita espaço de linhas apagadas)."""
    try:
        if os.path.exists(path):
            conn = sqlite3.connect(path, timeout=15)
            try:
                paginas = conn.execute("PRAGMA page_count").fetchone()[0]
                livres = conn.execute("PRAGMA freelist_count").fetchone()[0]
                if not paginas or livres < 64 or livres / paginas < 0.2:
                    return -2
                conn.execute("VACUUM")
                conn.commit()
            finally:
                conn.close()
            return os.path.getsize(path)
    except Exception as e:
        logger.warning("Falha ao compactar banco | arquivo=%s | %s",
                       os.path.basename(path), e)
    return -1


def _db_files():
    base_media = os.path.join(BASE_ROT, "media")
    base_games = os.path.join(BASE_ROT, "games")
    base_misc = os.path.join(BASE_ROT, "misc")
    return [
        os.path.join(base_media, "media_cache.db"),
        os.path.join(base_media, "kang.db"),
        os.path.join(BASE_ROT, "rotina.db"),
        os.path.join(base_games, "velha.db"),
        os.path.join(base_games, "damas.db"),
        os.path.join(base_games, "forca.db"),
        os.path.join(base_games, "forca_jogos.db"),
        os.path.join(base_games, "velha_jogos.db"),
        os.path.join(base_games, "damas_jogos.db"),
        os.path.join(base_games, "memoria.db"),
        os.path.join(base_games, "memoria_jogos.db"),
        os.path.join(base_games, "minas.db"),
        os.path.join(base_games, "minas_jogos.db"),
        os.path.join(base_misc, "afk.db"),
        os.path.join(base_misc, "whisper.db"),
        os.path.join(base_misc, "gsmarena.db"),
    ]


_DESTINOS_DB = {
    "velha.db": "games", "damas.db": "games", "forca.db": "games",
    "forca_jogos.db": "games", "velha_jogos.db": "games", "damas_jogos.db": "games",
    "memoria.db": "games", "memoria_jogos.db": "games", "minas.db": "games", "minas_jogos.db": "games",
    "kang.db": "media", "media_cache.db": "media",
    "rotina.db": ".", "afk.db": "misc", "whisper.db": "misc",
    "gsmarena.db": "misc",
}


_DB_SCHEMAS = {
    "rotina.db": {"msgs": {"chat_id", "user_id", "nome", "dia", "qtd"},
                  "chats": {"chat_id", "tipo", "titulo"}},
    "kang.db": {"packs": {"user_id", "pack_type", "pack_name", "sticker_count"}},
    "media_cache.db": {"cache": {"url", "file_id", "kind", "ts"}},
    "minas.db": {"placar": {"user_id", "nome", "segundos"}},
    "memoria.db": {"placar": {"user_id", "nome", "jogadas", "segundos"}},
    **{name: {"placar": {"user_id", "nome", "v", "d", "e"}}
       for name in ("velha.db", "damas.db", "forca.db")},
    "forca_jogos.db": {"jogos": {"owner_id", "chat_id", "msg_id", "palavra", "corretas", "erradas", "dicas", "encerrado", "modo", "tema", "arquivo", "owner_nome", "pontos", "vencedor_id", "vencedor_nome", "created", "finished"}},
    "afk.db": {"afk": {"user_id", "nome", "username", "motivo", "desde", "mencoes"}},
    "whisper.db": {"segredos": {"token", "sender_id", "sender_nome", "sender_username", "target", "target_id", "segredo", "criado"}, "usuarios": {"user_id", "nome", "username"}},
    "gsmarena.db": {"devices": {"id", "name", "maker", "aliases", "image"},
                    "specs": {"id", "payload", "updated_at", "retry_at"},
                    "catalog_state": {"key", "value"}},
    **{name: {"jogos": {"tok", "estado", "ts"}}
       for name in ("velha_jogos.db", "damas_jogos.db", "memoria_jogos.db", "minas_jogos.db")},
}


def _validar_db(origem, destino):
    from pathlib import Path

    source = sqlite3.connect(Path(origem).resolve().as_uri() + "?mode=ro", uri=True,
                             timeout=15)
    try:
        if source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("o arquivo não é um banco SQLite íntegro")
        if not source.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
            raise ValueError("o banco não contém tabelas")
        schema = _DB_SCHEMAS.get(os.path.basename(destino))
        if schema is None:
            raise ValueError("destino de restauração desconhecido")
        for table, required in schema.items():
            columns = {row[1] for row in source.execute(f'PRAGMA table_info("{table}")')}
            if not required <= columns:
                raise ValueError(f"backup incompatível: tabela {table}")
    finally:
        source.close()


def _copiar_db(origem, destino, validar=False):
    from pathlib import Path

    if validar:
        _validar_db(origem, destino)
    source = sqlite3.connect(Path(origem).resolve().as_uri() + "?mode=ro", uri=True,
                             timeout=15)
    try:
        target = sqlite3.connect(destino, timeout=15)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def _destino_db(name):
    pasta = _DESTINOS_DB[name]
    return os.path.join(BASE_ROT, pasta, name) if pasta != "." else os.path.join(BASE_ROT, name)


def _fechar_write_conn():
    global _write_conn, _write_conn_db
    with _ROT_WRITE_LOCK:
        if _write_conn is not None:
            try:
                _write_conn.close()
            except Exception:
                pass
        _write_conn = None
        _write_conn_db = None
        _chats_vistos.clear()


def _aplicar_restore(itens, tmpdir):
    rollback_dir = os.path.join(tmpdir, "rollback")
    os.makedirs(rollback_dir, exist_ok=True)
    anteriores = {}
    for name, _extraido in itens:
        dest = _destino_db(name)
        if os.path.exists(dest):
            copia = os.path.join(rollback_dir, name)
            try:
                _copiar_db(dest, copia)
            except Exception:
                logger.warning("Snapshot de rollback falhou para %s; tentando cópia bruta", name,
                               exc_info=True)
                try:
                    shutil.copyfile(dest, copia)
                except OSError:
                    copia = None
            anteriores[name] = copia
        else:
            anteriores[name] = None
    _fechar_write_conn()
    aplicados = []
    try:
        for name, extraido in itens:
            aplicados.append(name)
            dest = _destino_db(name)
            for sufixo in ("", "-wal", "-shm"):
                try:
                    os.unlink(dest + sufixo)
                except OSError:
                    pass
            _copiar_db(extraido, dest, True)
    except Exception:
        _fechar_write_conn()
        for name in aplicados:
            dest = _destino_db(name)
            try:
                for sufixo in ("", "-wal", "-shm"):
                    try:
                        os.unlink(dest + sufixo)
                    except OSError:
                        pass
                if anteriores[name]:
                    _copiar_db(anteriores[name], dest)
                elif os.path.exists(dest):
                    os.unlink(dest)
            except Exception:
                logger.exception("Falha no rollback do restore | arquivo=%s", name)
        raise
    return aplicados


def _sha256_arquivo(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonico_db(name):
    if not isinstance(name, str):
        return None
    return next((k for k in _DESTINOS_DB if k.lower() == name.lower()), None)


def _ler_manifesto(zf, infos):
    entradas = [i for i in infos
                if not i.is_dir()
                and os.path.basename(i.filename).lower() == _MANIFESTO_NOME]
    if not entradas:
        return None, []
    if len(entradas) > 1:
        return None, ["manifesto.json: duplicado no zip"]
    info = entradas[0]
    if info.file_size > _MANIFESTO_MAX:
        return None, ["manifesto.json: grande demais"]
    try:
        bruto = json.loads(zf.read(info).decode("utf-8"))
    except Exception:
        return None, ["manifesto.json: ilegível"]
    if not isinstance(bruto, dict) or not isinstance(bruto.get("arquivos"), list):
        return None, ["manifesto.json: formato inválido"]
    arquivos = {}
    for item in bruto["arquivos"]:
        if not isinstance(item, dict):
            return None, ["manifesto.json: formato inválido"]
        nome = _canonico_db(item.get("nome"))
        tamanho = item.get("tamanho")
        sha = item.get("sha256")
        if nome is None or nome in arquivos or not isinstance(tamanho, int) \
                or isinstance(tamanho, bool) or tamanho < 0 \
                or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            return None, ["manifesto.json: formato inválido"]
        arquivos[nome] = {"tamanho": tamanho, "sha256": sha}
    for campo in ("esperados", "faltantes"):
        valor = bruto.get(campo)
        if valor is not None:
            if not isinstance(valor, list) or any(
                    _canonico_db(v) is None for v in valor):
                return None, ["manifesto.json: formato inválido"]
            bruto[campo] = [_canonico_db(v) for v in valor]
    esperados = bruto.get("esperados")
    faltantes = bruto.get("faltantes")
    if esperados is not None:
        if not set(arquivos) <= set(esperados):
            return None, ["manifesto.json: inconsistente com os esperados"]
        if faltantes is not None and set(faltantes) != set(esperados) - set(arquivos):
            return None, ["manifesto.json: inconsistente com os faltantes"]
    if "completo" in bruto:
        if not isinstance(bruto["completo"], bool):
            return None, ["manifesto.json: formato inválido"]
        if esperados is not None and bruto["completo"] != (
                bool(esperados) and set(arquivos) == set(esperados)):
            return None, ["manifesto.json: flag completo inconsistente"]
    bruto["_arquivos_map"] = arquivos
    return bruto, []


def _manifesto_do_zip(path):
    try:
        with zipfile.ZipFile(path) as zf:
            manifesto, falhas = _ler_manifesto(zf, zf.infolist())
        return manifesto if not falhas else None
    except Exception:
        return None


def _restaurar_zip(arquivo, tmpdir):
    falhas = []
    ignorados = []
    itens = []
    vistos = set()
    extraidos = {}
    manifesto = None
    total_real = 0
    with zipfile.ZipFile(arquivo) as zf:
        infos = zf.infolist()
        if len(infos) > 64:
            return [], ["zip com entradas demais (máximo 64)"]
        manifesto, falhas_manifesto = _ler_manifesto(zf, infos)
        falhas.extend(falhas_manifesto)
        for info in infos:
            name = os.path.basename(info.filename)
            if info.is_dir() or name.lower() == _MANIFESTO_NOME:
                continue
            canonico = _canonico_db(name)
            if canonico is None:
                if name and name not in ignorados:
                    ignorados.append(name)
                continue
            name = canonico
            if name in vistos:
                falhas.append(f"{name}: duplicado no zip")
                continue
            vistos.add(name)
            extraido = os.path.join(tmpdir, name)
            try:
                gravado = 0
                digest = hashlib.sha256()
                with zf.open(info) as origem, open(extraido, "wb") as destino:
                    while True:
                        chunk = origem.read(1024 * 1024)
                        if not chunk:
                            break
                        gravado += len(chunk)
                        total_real += len(chunk)
                        if gravado > _ZIP_ARQUIVO_MAX:
                            raise ValueError("grande demais")
                        if total_real > _ZIP_TOTAL_MAX:
                            raise ValueError("zip descompactado grande demais")
                        digest.update(chunk)
                        destino.write(chunk)
                extraidos[name] = {"tamanho": gravado, "sha256": digest.hexdigest()}
                _validar_db(extraido, _destino_db(name))
                itens.append((name, extraido))
            except Exception as e:
                logger.exception("Falha ao validar banco do zip | arquivo=%s", name)
                falhas.append(f"{name}: {str(e)[:80]}")
    if manifesto is not None:
        esperados_manifesto = manifesto["_arquivos_map"]
        for nome in sorted(set(esperados_manifesto) - vistos):
            falhas.append(f"{nome}: listado no manifesto, ausente no zip")
        for nome in sorted(vistos - set(esperados_manifesto)):
            falhas.append(f"{nome}: fora do manifesto")
        for nome in sorted(set(extraidos) & set(esperados_manifesto)):
            if extraidos[nome] != esperados_manifesto[nome]:
                falhas.append(f"{nome}: tamanho ou SHA-256 diverge do manifesto")
    nota = [f"ignorados: {', '.join(ignorados[:10])}"] if ignorados else []
    if manifesto is not None and manifesto.get("completo") is False:
        faltantes = manifesto.get("faltantes") or []
        nota.append("backup parcial" + (
            f" (faltou: {', '.join(faltantes)})" if faltantes else ""))
    if falhas or not itens:
        return [], falhas + nota
    try:
        return _aplicar_restore(itens, tmpdir), nota
    except Exception as e:
        logger.exception("Falha ao aplicar restore do zip")
        return [], [f"restore revertido: {str(e)[:80]}"] + nota


@_exclusive_maintenance
async def cmd_restaurar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _restore_busy
    msg = update.message
    doc = (msg.reply_to_message and msg.reply_to_message.document) or None
    nome = (doc.file_name or "") if doc else ""
    nome_lower = nome.lower()
    if not doc or not nome_lower.endswith((".db", ".zip")):
        await msg.reply_text("💡 Responda ao arquivo de backup (.zip ou .db) com /restaurar.")
        return
    canonico = next((k for k in _DESTINOS_DB if k.lower() == nome_lower), None)
    if nome_lower.endswith(".db") and canonico is None:
        await msg.reply_text(f"❌ Não conheço `{nome}`.")
        return
    limite = 1024 * 1024 * 1024 if nome_lower.endswith(".zip") else 512 * 1024 * 1024
    if getattr(doc, "file_size", None) and doc.file_size > limite:
        await msg.reply_text("❌ Arquivo de backup grande demais.")
        return
    _restore_busy = True
    marcar_restore(True)
    try:
        tg = await context.bot.get_file(doc.file_id)
        with tempfile.TemporaryDirectory(prefix="bot-restore-") as tmpdir:
            backup = os.path.join(tmpdir, os.path.basename(nome))
            await tg.download_to_drive(backup)
            if os.path.getsize(backup) > limite:
                await msg.reply_text("❌ Arquivo de backup grande demais.")
                return
            if nome_lower.endswith(".zip"):
                restaurados, falhas = await asyncio.to_thread(_restaurar_zip, backup, tmpdir)
                if not restaurados:
                    detalhe = f" Falhas: {'; '.join(falhas)}" if falhas else ""
                    await msg.reply_text(f"❌ Nada foi restaurado.{detalhe}")
                    return
                texto = f"✅ {len(restaurados)} banco(s) restaurado(s): {', '.join(restaurados)}."
                if falhas:
                    texto += f" ({'; '.join(falhas)})"
            else:
                await asyncio.to_thread(_validar_db, backup, _destino_db(canonico))
                await asyncio.to_thread(_aplicar_restore, [(canonico, backup)], tmpdir)
                texto = f"✅ `{canonico}` restaurado."
        status = await msg.reply_text(texto + "\n🔄 Reiniciando para aplicar...")
        await _restart_process(status, texto, espera=0.1)
    except Exception as e:
        logger.exception("Falha ao restaurar banco | arquivo=%s", nome)
        await msg.reply_text(f"❌ Falha ao restaurar: {str(e)[:150]}")
    finally:
        _restore_busy = False
        marcar_restore(False)


async def limpeza_diaria():
    """Expira cache velho + VACUUM em todos os .db (roda 1x/dia)."""
    if _restore_em_andamento():
        logger.info("🧹 limpeza diária adiada: restauração em andamento")
        return {}
    def _work():
        if _restore_em_andamento():
            return {}
        res = {}
        try:
            from media.fastpath import DB_PATH, CACHE_TTL
            with escrita_autorizada() as autorizado:
                if not autorizado or _restore_busy:
                    logger.info("🧹 expiração do cache pulada: "
                                "restauração em andamento")
                elif os.path.exists(DB_PATH):
                    conn = sqlite3.connect(DB_PATH, timeout=15)
                    try:
                        cur = conn.execute(
                            "DELETE FROM cache WHERE ts < ?",
                            (time.time() - CACHE_TTL,))
                        res["cache_rows"] = cur.rowcount
                        conn.commit()
                    finally:
                        conn.close()
        except Exception:
            logger.exception("Falha ao expirar cache")
        for p in _db_files():
            with escrita_autorizada() as autorizado:
                if not autorizado or _restore_busy:
                    logger.info("🧹 VACUUM interrompido: "
                                "restauração em andamento")
                    break
                sz = _vacuum(p)
            if sz >= 0:
                res[os.path.basename(p)] = sz
            elif sz == -2:
                res[os.path.basename(p)] = "pulado"

        try:
            tmpd = (os.getenv("BOT_TMPDIR") or "/dev/shm/bot-tmp").strip()
            if os.path.isdir(tmpd):
                agora = time.time()
                n = 0
                for nome in os.listdir(tmpd):
                    if not nome.startswith(("bot-download-", "bot-kang-", "bot-backup-", "bot-restore-", "bot-voz-")):
                        continue
                    fp = os.path.join(tmpd, nome)
                    if os.path.islink(fp) or not os.path.isdir(fp):
                        continue
                    try:
                        if agora - os.path.getmtime(fp) > 86400:
                            if os.path.isdir(fp):
                                import shutil as _sh
                                _sh.rmtree(fp, ignore_errors=True)
                            else:
                                os.unlink(fp)
                            n += 1
                    except Exception:
                        pass
                if n:
                    res["tmp_limp"] = n
        except Exception:
            pass
        return res
    res = await asyncio.to_thread(_work)
    logger.info(f"🧹 limpeza diária: {res}")
    return res


def _montar_backup_zip(tmpdir):
    arquivos = []
    esperados_nomes = [os.path.basename(path) for path in _db_files()
                       if os.path.exists(path)]
    esperados = len(esperados_nomes)
    destino = os.path.join(tmpdir, f"monkeydhbot-backup-{time.strftime('%Y%m%d')}.zip")
    with zipfile.ZipFile(destino, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in _db_files():
            if _restore_em_andamento():
                return destino, 0, esperados
            name = os.path.basename(path)
            if not os.path.exists(path):
                continue
            try:
                snapshot = os.path.join(tmpdir, name)
                _copiar_db(path, snapshot)
                zf.write(snapshot, name)
                arquivos.append({"nome": name,
                                 "tamanho": os.path.getsize(snapshot),
                                 "sha256": _sha256_arquivo(snapshot)})
            except Exception:
                logger.exception("Falha no backup | arquivo=%s", name)
        incluidos_nomes = [a["nome"] for a in arquivos]
        faltantes = [n for n in esperados_nomes if n not in incluidos_nomes]
        manifesto = {
            "versao": 1,
            "gerado_em": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "completo": bool(esperados_nomes) and not faltantes,
            "esperados": esperados_nomes,
            "faltantes": faltantes,
            "arquivos": arquivos,
        }
        zf.writestr(_MANIFESTO_NOME,
                    json.dumps(manifesto, ensure_ascii=False, indent=2, sort_keys=True))
    return destino, len(arquivos), esperados


async def _exec_backup_detalhe(bot, dest):
    if _restore_em_andamento():
        return 0, 0
    with tempfile.TemporaryDirectory(prefix="bot-backup-") as tmpdir:
        arquivo, incluidos, esperados = await asyncio.to_thread(_montar_backup_zip, tmpdir)
        if not incluidos:
            return 0, esperados
        rotulo = (f"backup completo ({incluidos} bancos" if incluidos >= esperados
                  else f"backup PARCIAL ({incluidos} de {esperados} bancos")
        if incluidos < esperados:
            manifesto = _manifesto_do_zip(arquivo)
            faltantes = (manifesto or {}).get("faltantes") or []
            if faltantes:
                rotulo += f"; faltou: {', '.join(faltantes)}"
        with open(arquivo, "rb") as f:
            await bot.send_document(
                chat_id=dest, document=f, filename=os.path.basename(arquivo),
                caption=(f"🗄️ {rotulo}, {time.strftime('%Y-%m-%d')}). "
                         "Pra restaurar, responda a este arquivo com /restaurar."))
    return incluidos, esperados


async def _exec_backup(bot, dest):
    incluidos, _esperados = await _exec_backup_detalhe(bot, dest)
    return incluidos


@_exclusive_maintenance
async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manda os .db do bot como documentos (backup anti-desastre).

    Só para o dono. Fora disso, recusa (vazaria dados).
    """
    msg = update.message
    chat = update.effective_chat
    dest = owner_id()
    files = [(p, os.path.basename(p)) for p in _db_files() if os.path.exists(p)]
    if not files:
        await msg.reply_text("❌ Nenhum .db encontrado.")
        return
    await msg.reply_text(f"📦 Montando backup com {len(files)} banco(s)...")
    try:
        enviados = await _exec_backup(context.bot, dest)
    except Exception as e:
        logger.exception("Falha no backup manual")
        await msg.reply_text(f"❌ Falha ao montar/enviar o backup: {str(e)[:150]}")
        return
    if enviados < len(files):
        await msg.reply_text(
            f"⚠️ O backup incluiu {enviados} de {len(files)} bancos. "
            "Verifique se você já abriu o privado do bot com /start e tente novamente.")
    elif dest != chat.id:
        await msg.reply_text("✅ Backup enviado no seu privado.")


@_exclusive_maintenance
async def cmd_restart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reinicia o bot (dono). Uso: /atualizar ou git pull + /reiniciar no Telegram."""
    m = await update.message.reply_text("🔄 Reiniciando...")
    await _restart_process(m, "✅ Reiniciado com sucesso.")


def _resumir_pull(log):
    """Resume o git pull: `abc1234 → def5678 (2 arquivos, +24 −10)`."""
    intervalo, arquivos = "", ""
    m = re.search(r"([0-9a-f]{7})[0-9a-f]*\.\.([0-9a-f]{7})", log)
    if m:
        intervalo = f"{m.group(1)} → {m.group(2)}"
    m = re.search(r"(\d+) files? changed(?:, (\d+) insertions?\(\+\))?"
                  r"(?:, (\d+) deletions?\(-\))?", log)
    if m:
        arquivos = f"{m.group(1)} arquivo(s)"
        extras = []
        if m.group(2):
            extras.append(f"+{m.group(2)}")
        if m.group(3):
            extras.append(f"−{m.group(3)}")
        if extras:
            arquivos += f" ({' '.join(extras)})"
    partes = [p for p in (intervalo, arquivos) if p]
    return " • ".join(partes) if partes else "código novo baixado"


def _formatar_changelog(bruto):
    blocos = []
    for parte in (bruto or '').split('\x1e'):
        if not parte.strip():
            continue
        titulo, _, corpo = parte.partition('\x00')
        titulo = titulo.strip()[:160]
        if titulo.lower().startswith('monkeydhbot:'):
            titulo = titulo[len('monkeydhbot:'):].strip()
        if not titulo:
            continue
        linhas = [f"<b>{html.escape(titulo)}</b>"]
        for linha in corpo.splitlines():
            linha = linha.strip().lstrip('-•').strip()
            if linha:
                linhas.append(f"• {html.escape(linha[:300])}")
        blocos.append('\n'.join(linhas))
        if len(blocos) >= 10:
            break
    texto = ""
    for bloco in blocos:
        candidato = bloco if not texto else texto + "\n\n" + bloco
        if len(candidato) > 3500:
            break
        texto = candidato
    return texto


@_exclusive_maintenance
async def cmd_atualizar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """git pull + pip install + restart (dono). Repo privado precisa de auth
    não-interativa: chave SSH deploy (recomendado, ver oracle/git-ssh.sh)
    ou credencial salva. Funciona sob systemd (execv mantém o mesmo PID)."""
    status = await update.message.reply_text("⬇️ Baixando atualização...")
    try:
        try:
            ssh_cmd = (os.getenv("GIT_SSH_COMMAND") or "ssh").strip()
            if "BatchMode" not in ssh_cmd:
                ssh_cmd += " -o BatchMode=yes -o ConnectTimeout=15"
            code, log = await _run_command(
                ["git", "pull", "--ff-only", "origin", "master"], timeout=120,
                env_extra={"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": ssh_cmd})
        except asyncio.TimeoutError:
            await status.edit_text("❌ `git pull` travou (120s).")
            return
        log_completo = log
        log = log[-1200:] or "(sem saída)"
        if code != 0:
            low = log.lower()
            if ("permission denied" in low or "could not read" in low
                    or "authentication failed" in low or "repository not found" in low
                    or "could not resolve hostname" in low):
                await status.edit_text(
                    "❌ Sem acesso ao repo (privado sem auth).\n\n"
                    "Na VM, rode `oracle/git-ssh.sh`, cadastre a chave como "
                    "Deploy key (read-only) no GitHub e troque o remote p/ SSH.",
                    disable_web_page_preview=True)
                return
            await status.edit_text(f"❌ git pull falhou:\n{log}",
                                   disable_web_page_preview=True)
            return
        # Conclui instalação e reinício mesmo quando não há commits novos.
        resumo = ("código já atualizado" if "already up to date" in log_completo.lower()
                  else _resumir_pull(log_completo))
        faixa = re.search(r"([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})", log_completo)
        changelog = ""
        if faixa:
            try:
                code_log, log_log = await _run_command(
                    ["git", "log", f"{faixa.group(1)}..{faixa.group(2)}",
                     "--pretty=format:%s%x00%b%x1e"], timeout=30)
                changelog = _formatar_changelog(log_log) if code_log == 0 else ""
            except asyncio.TimeoutError:
                changelog = ""
        versao = versao_bot()
        texto_final = "✅ Atualizado e reiniciado com sucesso."
        if changelog:
            texto_final += f"\n\n📋 Novidades:\n{changelog}"
        if versao:
            texto_final += f"\n\n\n🐒 <b>MonkeyBOT - v{versao} - Python</b>"

        await status.edit_text(f"✅ Atualizado: {resumo}\n\n📦 Instalando dependências...",
                               disable_web_page_preview=True)
        async def _reverter():
            if not faixa:
                return False
            try:
                codigo, _log = await _run_command(
                    ["git", "reset", "--hard", faixa.group(1)], timeout=60)
                return codigo == 0
            except Exception:
                logger.exception("Falha ao reverter código novo")
                return False
        import sys as _sys
        snapshot_deps = None
        try:
            code_f, log_f = await _run_command(
                [_sys.executable, "-m", "pip", "freeze"], timeout=60)
            if code_f == 0 and log_f.strip():
                snapshot_deps = log_f
            else:
                logger.warning("Snapshot de dependências indisponível (pip freeze: %s)",
                               log_f[-300:])
        except Exception as e:
            logger.warning("Snapshot de dependências indisponível: %s", e)

        async def _restaurar_deps():
            if not snapshot_deps:
                return False
            caminho = None
            try:
                with tempfile.NamedTemporaryFile(
                        "w", encoding="utf-8", suffix=".txt", delete=False) as arquivo:
                    arquivo.write(snapshot_deps + "\n")
                    caminho = arquivo.name
                codigo, log_r = await _run_command([
                    _sys.executable, "-m", "pip", "install", "--no-cache-dir",
                    "-q", "-r", caminho], timeout=300)
                if codigo != 0:
                    logger.warning("Restaurar snapshot de dependências falhou: %s",
                                   log_r[-500:])
                    return False
                logger.info("Dependências restauradas do snapshot anterior")
                return True
            except Exception:
                logger.exception("Falha ao restaurar snapshot de dependências")
                return False
            finally:
                if caminho:
                    try:
                        os.unlink(caminho)
                    except OSError:
                        pass

        async def _reverter_tudo():
            revertido = await _reverter()
            deps = await _restaurar_deps()
            partes = []
            if revertido:
                partes.append("Código revertido para o commit anterior.")
            if deps:
                partes.append("Dependências restauradas do snapshot anterior.")
            return (" " + " ".join(partes)) if partes else ""
        try:
            try:
                code2, log2 = await _run_command([
                    _sys.executable, "-m", "pip", "install", "--no-cache-dir",
                    "-q", "-r", os.path.join(BASE_ROT, "requirements.txt")], timeout=300)
            except asyncio.TimeoutError:
                sufixo = await _reverter_tudo()
                await status.edit_text(
                    "❌ `pip install` travou (300s). Não reiniciei — versão antiga segue rodando."
                    + sufixo)
                return
            if code2 != 0:
                sufixo = await _reverter_tudo()
                await status.edit_text(
                    f"❌ pip install falhou, não reiniciei:\n{log2[-800:]}" + sufixo,
                    disable_web_page_preview=True)
                return
        except Exception as e:
            sufixo = await _reverter_tudo()
            await status.edit_text(
                f"❌ pip install falhou, não reiniciei: {str(e)[:200]}" + sufixo)
            return
        try:
            code3, log3 = await _run_command([
                _sys.executable, "-m", "pip", "install", "--no-cache-dir",
                "-q", "-U", "yt-dlp[default]"], timeout=300)
            if code3 != 0:
                logger.warning("yt-dlp upgrade falhou: %s", log3[-500:])
        except asyncio.TimeoutError:
            logger.warning("yt-dlp upgrade travou (300s), seguindo sem ele")
        except Exception as e:
            logger.warning("yt-dlp upgrade falhou: %s", e)
        try:
            code4, log4 = await _run_command([
                _sys.executable, "-m", "compileall", "-q",
                "-x", r"(^|[/\\])(tests|__pycache__|\.venv|venv)([/\\]|$)", BASE_ROT], timeout=120)
        except asyncio.TimeoutError:
            sufixo = await _reverter_tudo()
            await status.edit_text(
                "❌ Validação do código novo travou (120s). Não reiniciei — versão antiga segue rodando."
                + sufixo)
            return
        if code4 != 0:
            sufixo = await _reverter_tudo()
            await status.edit_text(
                f"❌ O código novo não compila, não reiniciei:\n{log4[-800:]}" + sufixo,
                disable_web_page_preview=True)
            return
        await status.edit_text(f"✅ Atualizado: {resumo}\n\n🔄 Reiniciando...",
                               disable_web_page_preview=True)
        await _restart_process(status, texto_final)
    except FileNotFoundError:
        await status.edit_text("❌ git não instalado (`sudo apt install -y git`).")
    except Exception as e:
        await status.edit_text(f"❌ Erro: {str(e)[:200]}")


def _reivindicar_slot(tipo, dia, slot):
    with escrita_autorizada() as autorizado:
        if not autorizado or _restore_busy:
            logger.info("Escrita pulada durante o restore: reivindicar slot de rotina")
            return None
        try:
            conn = sqlite3.connect(DB_ROT, timeout=_DB_TIMEOUT_SECONDS)
            try:
                conn.execute(f"PRAGMA busy_timeout = {int(_DB_TIMEOUT_SECONDS * 1000)}")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS envios "
                    "(tipo TEXT, dia TEXT, slot TEXT, PRIMARY KEY (tipo, dia, slot))")
                cur = conn.execute(
                    "INSERT OR IGNORE INTO envios (tipo, dia, slot) VALUES (?, ?, ?)",
                    (tipo, dia, slot))
                conn.execute("DELETE FROM envios WHERE dia < date(?, '-7 days')", (dia,))
                conn.commit()
                return cur.rowcount == 1
            finally:
                conn.close()
        except sqlite3.Error:
            logger.warning("Não foi possível reivindicar slot de rotina", exc_info=True)
            return None


def _liberar_slot(tipo, dia, slot):
    with escrita_autorizada() as autorizado:
        if not autorizado or _restore_busy:
            logger.info("Escrita pulada durante o restore: liberar slot de rotina")
            return
        try:
            conn = sqlite3.connect(DB_ROT, timeout=_DB_TIMEOUT_SECONDS)
            try:
                conn.execute(f"PRAGMA busy_timeout = {int(_DB_TIMEOUT_SECONDS * 1000)}")
                conn.execute("DELETE FROM envios WHERE tipo=? AND dia=? AND slot=?", (tipo, dia, slot))
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error:
            logger.warning("Não foi possível liberar slot de rotina", exc_info=True)


_JANELA_RECUPERACAO_MIN = 120
_JANELA_DIA_MIN = 24 * 60
_MAX_TENTATIVAS_ROTINA = {"bak": 16, "cookies": 16, "resumo": 16}
_MAX_TENTATIVAS_PADRAO = 8
_BACKOFF_BASE_SEGUNDOS = 60
_BACKOFF_MAX_SEGUNDOS = 1800


def _horario_pendente(hm, horarios, janela_min=_JANELA_RECUPERACAO_MIN):
    hour, minute = map(int, hm.split(':'))
    now = hour * 60 + minute
    for slot in horarios:
        hour, minute = map(int, slot.split(':'))
        if 0 <= now - (hour * 60 + minute) < janela_min:
            return slot
    return None


class _RetryRotina:
    def __init__(self):
        self.tentativas = {}
        self.proxima = {}
        self.desistidas = set()

    def pode(self, chave, agora):
        return chave not in self.desistidas and agora >= self.proxima.get(chave, 0)

    def falhou(self, chave, agora):
        numero = self.tentativas.get(chave, 0) + 1
        self.tentativas[chave] = numero
        maximo = _MAX_TENTATIVAS_ROTINA.get(chave[0], _MAX_TENTATIVAS_PADRAO)
        if numero >= maximo:
            self.desistidas.add(chave)
            self.proxima.pop(chave, None)
            return True
        espera = min(_BACKOFF_BASE_SEGUNDOS * 2 ** (numero - 1),
                     _BACKOFF_MAX_SEGUNDOS)
        self.proxima[chave] = agora + espera
        return False

    def sucesso(self, chave):
        self.tentativas.pop(chave, None)
        self.proxima.pop(chave, None)
        self.desistidas.discard(chave)

    def podar(self, dia):
        self.tentativas = {k: v for k, v in self.tentativas.items() if k[1] == dia}
        self.proxima = {k: v for k, v in self.proxima.items() if k[1] == dia}
        self.desistidas = {k for k in self.desistidas if k[1] == dia}


async def rotina_loop(app):
    enviados = set()
    tarefas = set()
    retry = _RetryRotina()
    feitos = {}

    async def _pode_enviar(tipo, dia_ref, slot):
        if _restore_em_andamento():
            return False
        chave = (tipo, dia_ref, slot)
        if chave in enviados or not retry.pode(chave, time.time()):
            return False
        resultado = await asyncio.to_thread(_reivindicar_slot, tipo, dia_ref, slot)
        if resultado is None:
            return False
        enviados.add(chave)
        return resultado

    async def _liberar(tipo, dia_ref, slot, bot=None):
        chave = (tipo, dia_ref, slot)
        if retry.falhou(chave, time.time()):
            numero = retry.tentativas[chave]
            logger.error("Rotina %s de %s desistiu após %d tentativas",
                         tipo, dia_ref, numero)
            owner = owner_id()
            if bot is not None and owner:
                try:
                    await bot.send_message(
                        chat_id=owner,
                        text=(f"⚠️ A rotina '{tipo}' de {dia_ref} falhou {numero} "
                              "vezes e desisti por hoje. Veja os logs quando puder."))
                except Exception:
                    logger.warning("Não consegui alertar o dono sobre a rotina %s", tipo)
            return
        enviados.discard(chave)
        await _aguardar_fim_restore()
        await asyncio.to_thread(_liberar_slot, tipo, dia_ref, slot)

    def _despachar(coro):
        async def _rodar_generico():
            await _aguardar_fim_restore()
            await coro

        tarefa = asyncio.create_task(_rodar_generico())
        tarefas.add(tarefa)

        def _done(t):
            tarefas.discard(t)
            if not t.cancelled() and t.exception() is not None:
                logger.exception("Falha em tarefa da rotina", exc_info=t.exception())

        tarefa.add_done_callback(_done)

    def _despachar_slot(tipo, dia_ref, slot, fabrica, bot=None):
        chave = (tipo, dia_ref, slot)
        prontos = feitos.setdefault(chave, set())

        async def _rodar():
            await _aguardar_fim_restore()
            try:
                sucesso = await fabrica(prontos)
            except Exception:
                logger.exception("Falha em tarefa da rotina (%s)", tipo)
                sucesso = False
            if sucesso:
                feitos.pop(chave, None)
                retry.sucesso(chave)
            else:
                await _liberar(tipo, dia_ref, slot, bot)

        _despachar(_rodar())

    async def _enviar_grupo_status(bot, cid, texto, rotulo, **kwargs):
        if _restore_em_andamento():
            return "transitorio"
        try:
            await bot.send_message(chat_id=cid, text=texto, **kwargs)
            return "ok"
        except Exception as e:
            if _chat_morto(e):
                await _aguardar_fim_restore()
                await asyncio.to_thread(_esquecer_chat, cid)
                logger.info("%s: chat %s removido (bot fora ou chat inexistente)", rotulo, cid)
                return "morto"
            logger.warning("%s: falha ao enviar para o chat %s: %s", rotulo, cid, e)
            return "transitorio"

    async def _ranking_dia(bot, prontos):
        sucesso = True
        for cid in await asyncio.to_thread(_chats_grupo):
            if cid in prontos:
                continue
            try:
                t = _fmt_top("📊 **Ranking do dia**", await asyncio.to_thread(_top, cid, 0))
                if not t:
                    prontos.add(cid)
                    continue
                resultado = await _enviar_grupo_status(
                    bot, cid, t, "Ranking do dia", parse_mode='Markdown')
            except Exception as e:
                logger.warning("Ranking do dia: falha no chat %s: %s", cid, e)
                resultado = "morto" if _chat_morto(e) else "transitorio"
                if resultado == "morto":
                    await _aguardar_fim_restore()
                    await asyncio.to_thread(_esquecer_chat, cid)
            if resultado == "transitorio":
                sucesso = False
            else:
                prontos.add(cid)
        return sucesso

    async def _backup_semanal(bot, dia):
        try:
            owner = owner_id()
            if not owner:
                await _liberar('bak', dia, '', bot)
                return
            incluidos, esperados = await _exec_backup_detalhe(bot, owner)
            if not incluidos:
                await _liberar('bak', dia, '', bot)
                return
            if incluidos < esperados:
                try:
                    await bot.send_message(
                        chat_id=owner,
                        text=(f"⚠️ Backup semanal parcial: {incluidos} de {esperados} "
                              "bancos. Vou tentar de novo em instantes."))
                except Exception:
                    pass
                await _liberar('bak', dia, '', bot)
                return
            try:
                await bot.send_message(chat_id=owner, text="💾 Backup automático semanal.")
            except Exception:
                pass
        except Exception:
            logger.exception("Falha no backup semanal")
            await _liberar('bak', dia, '', bot)

    async def _ranking_semana(bot, prontos):
        sucesso = True
        for cid in await asyncio.to_thread(_chats_grupo):
            if cid in prontos:
                continue
            try:
                t = _fmt_top("📊 **Ranking da semana** (últimos 7 dias)",
                             await asyncio.to_thread(_top, cid, 7))
                if not t:
                    prontos.add(cid)
                    continue
                resultado = await _enviar_grupo_status(
                    bot, cid,
                    t + "\n\n🏁 O ranking diário continua normalmente todos os dias.",
                    "Ranking da semana", parse_mode='Markdown')
            except Exception as e:
                logger.warning("Ranking da semana: falha no chat %s: %s", cid, e)
                resultado = "morto" if _chat_morto(e) else "transitorio"
                if resultado == "morto":
                    await _aguardar_fim_restore()
                    await asyncio.to_thread(_esquecer_chat, cid)
            if resultado == "transitorio":
                sucesso = False
            else:
                prontos.add(cid)
        return sucesso

    async def _ranking_mes(bot, dia, prontos):
        ano_atual, mes_atual = map(int, dia.split('-')[:2])
        inicio, fim, nome_mes = _mes_anterior(ano_atual, mes_atual)
        sucesso = True
        for cid in await asyncio.to_thread(_chats_grupo):
            if cid in prontos:
                continue
            try:
                t = _fmt_top(f"📊 **Ranking do mês** ({nome_mes})",
                             await asyncio.to_thread(_top_periodo, cid, inicio, fim))
                if not t:
                    prontos.add(cid)
                    continue
                tot = await asyncio.to_thread(_top, cid, 3650, 1)
                if tot:
                    t += f"\n\n👑 Líder geral: **{_safe(tot[0][0])}** ({tot[0][1]} msgs)"
                resultado = await _enviar_grupo_status(
                    bot, cid, t, "Ranking do mês", parse_mode='Markdown')
            except Exception as e:
                logger.warning("Ranking do mês: falha no chat %s: %s", cid, e)
                resultado = "morto" if _chat_morto(e) else "transitorio"
                if resultado == "morto":
                    await _aguardar_fim_restore()
                    await asyncio.to_thread(_esquecer_chat, cid)
            if resultado == "transitorio":
                sucesso = False
            else:
                prontos.add(cid)
        return sucesso

    async def _aviso_cookies(bot, dia):
        owner = owner_id()
        if not owner:
            await _liberar('cookies', dia, '', bot)
            return
        try:
            from media.downloader import cookies_dias_restantes
            dias = await asyncio.to_thread(cookies_dias_restantes)
            if dias is not None and dias <= 7:
                texto = ("🍪 Os cookies do YouTube já venceram. Envie um cookies.txt novo "
                         "no privado do bot pra os downloads não começarem a falhar."
                         if dias <= 0 else
                         f"🍪 Os cookies do YouTube vencem em {max(1, int(dias))} dia(s). "
                         "Envie um cookies.txt novo no privado do bot quando puder.")
                await bot.send_message(chat_id=owner, text=texto)
        except Exception:
            logger.exception("Falha no aviso de cookies")
            await _liberar('cookies', dia, '', bot)

    async def _resumo_erros(bot, dia):
        service = getattr(app, "bot_data", {}).get("_diagnostics")
        if service is None or not getattr(service, "owner", 0):
            await _liberar('resumo', dia, '', bot)
            return
        try:
            texto = service.daily_summary(clear=False)
            await bot.send_message(chat_id=service.owner, text=texto)
            service.reset_daily_counts()
        except Exception:
            logger.exception("Falha no resumo diário de erros")
            await _liberar('resumo', dia, '', bot)

    async def _casal(bot, dia, agora, prontos):
        sucesso = True
        for cid in await asyncio.to_thread(_chats_grupo):
            if cid in prontos:
                continue
            if _restore_em_andamento():
                sucesso = False
                break
            try:
                falantes = await asyncio.to_thread(_falantes, cid)
                atuais = await membros_atuais(bot, cid, falantes)
                par = await asyncio.to_thread(obter_casal, cid, dia, falantes=atuais)
                if par:
                    texto, entidades = mensagem_casal(par, agora)
                    resultado = await _enviar_grupo_status(
                        bot, cid, texto, "Casal", entities=entidades)
                    for espera in (3, 10):
                        if resultado != "transitorio":
                            break
                        await asyncio.sleep(espera)
                        resultado = await _enviar_grupo_status(
                            bot, cid, texto, "Casal", entities=entidades)
                    if resultado == "morto":
                        await _aguardar_fim_restore()
                        await asyncio.to_thread(_apagar_casal, cid, dia)
                        prontos.add(cid)
                    elif resultado != "ok":
                        logger.warning("Casal: envio transitório falhou no chat %s; "
                                       "par mantido para nova tentativa", cid)
                        sucesso = False
                    else:
                        prontos.add(cid)
                else:
                    prontos.add(cid)
            except Exception as e:
                if _chat_morto(e):
                    await _aguardar_fim_restore()
                    await asyncio.to_thread(_esquecer_chat, cid)
                    prontos.add(cid)
                else:
                    logger.warning("Casal: falha no chat %s: %s", cid, e)
                    sucesso = False
        return sucesso

    while True:
        try:
            if _restore_em_andamento():
                await asyncio.sleep(30)
                continue
            agora = time.time() - 3 * 3600
            hm = time.strftime('%H:%M', time.gmtime(agora))
            dia = time.strftime('%Y-%m-%d', time.gmtime(agora))
            wd = time.gmtime(agora).tm_wday
            dm = time.gmtime(agora).tm_mday
            bot = app.bot

            slot = _horario_pendente(hm, ('12:00', '20:00'))
            if slot and await _pode_enviar('dia', dia, slot):
                _despachar_slot('dia', dia, slot, lambda prontos, bot=bot: _ranking_dia(bot, prontos), bot=bot)

            if wd == 6 and _horario_pendente(hm, ('22:00',), _JANELA_DIA_MIN) and await _pode_enviar('bak', dia, ''):
                _despachar(_backup_semanal(bot, dia))

            if wd == 0 and _horario_pendente(hm, ('20:05',)) and await _pode_enviar('sem', dia, ''):
                _despachar_slot('sem', dia, '', lambda prontos, bot=bot: _ranking_semana(bot, prontos), bot=bot)

            if dm == 1 and _horario_pendente(hm, ('20:10',)) and await _pode_enviar('mes', dia, ''):
                _despachar_slot('mes', dia, '', lambda prontos, bot=bot, dia=dia: _ranking_mes(bot, dia, prontos), bot=bot)

            if _horario_pendente(hm, ('09:00',), _JANELA_DIA_MIN) and await _pode_enviar('cookies', dia, ''):
                _despachar(_aviso_cookies(bot, dia))

            if _horario_pendente(hm, ('09:00',), _JANELA_DIA_MIN) and await _pode_enviar('resumo', dia, ''):
                _despachar(_resumo_erros(bot, dia))

            if _horario_pendente(hm, ('21:00',)) and await _pode_enviar('casal', dia, ''):
                _despachar_slot('casal', dia, '', lambda prontos, bot=bot, dia=dia, agora=agora: _casal(bot, dia, agora, prontos), bot=bot)

            if len(enviados) > 200:
                enviados = {e for e in enviados if len(e) > 1 and e[1] == dia}
            if len(retry.tentativas) > 200:
                retry.podar(dia)
            if len(feitos) > 200:
                for chave in [k for k in feitos if len(k) > 1 and k[1] != dia]:
                    feitos.pop(chave, None)
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            pendentes = list(tarefas)
            for tarefa in pendentes:
                tarefa.cancel()
            if pendentes:
                await asyncio.gather(*pendentes, return_exceptions=True)
            raise
        except Exception:
            logger.exception("Falha na rotina agendada")
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                pendentes = list(tarefas)
                for tarefa in pendentes:
                    tarefa.cancel()
                if pendentes:
                    await asyncio.gather(*pendentes, return_exceptions=True)
                raise
