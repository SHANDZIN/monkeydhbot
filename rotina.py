import re
import logging
import time
import asyncio
import sqlite3
import os
import tempfile
import threading
from functools import wraps
from telegram import Update
from telegram.ext import ContextTypes
from utils import clima_chats, clima_texto, owner_id
from diagnostics import redact
from games import safe_name

BASE_ROT = os.path.dirname(os.path.abspath(__file__))
DB_ROT = os.path.join(BASE_ROT, "rotina.db")
logger = logging.getLogger(__name__)
_maintenance_busy = False
_DB_INIT_LOCK = threading.RLock()
_ROT_WRITE_LOCK = threading.Lock()
_DB_SCHEMA_READY = False
_DB_TIMEOUT_SECONDS = 15.0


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


async def _run_command(args, timeout):
    process = await asyncio.create_subprocess_exec(
        *args, cwd=BASE_ROT, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.communicate()
        raise
    return process.returncode, redact(output.decode("utf-8", "replace").strip())


async def _restart_process(status, text):
    import sys
    import json
    await asyncio.sleep(1)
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
    os.execv(sys.executable, [sys.executable, os.path.join(BASE_ROT, "main.py")])

def _db():
    """Abre o banco de rotina com espera por lock e schema inicializado uma vez.

    O handler de mensagens roda em threads; criar tabelas/índices em cada conexão
    aumenta desnecessariamente a contenção entre mensagens simultâneas.
    WAL melhora a convivência entre leitores e escritores, enquanto busy_timeout
    deixa o SQLite aguardar uma transação curta em vez de falhar após 500 ms.
    """
    global _DB_SCHEMA_READY
    conn = sqlite3.connect(DB_ROT, timeout=_DB_TIMEOUT_SECONDS)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(_DB_TIMEOUT_SECONDS * 1000)}")
        if not _DB_SCHEMA_READY:
            with _DB_INIT_LOCK:
                if not _DB_SCHEMA_READY:
                    # journal_mode é persistente no arquivo; só precisa ser definido
                    # durante a inicialização, não em cada conexão.
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS msgs "
                        "(chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER DEFAULT 0, "
                        "PRIMARY KEY (chat_id, user_id, dia))")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS chats "
                        "(chat_id INTEGER PRIMARY KEY, tipo TEXT, titulo TEXT)")
                    conn.execute('CREATE INDEX IF NOT EXISTS msgs_por_dia ON msgs(chat_id, dia)')
                    conn.commit()
                    _DB_SCHEMA_READY = True
    except BaseException:
        conn.close()
        raise
    return conn


def _safe(nome):
    return safe_name(nome, 'alguém')


async def contar_msg(update: Update, context: ContextTypes.DEFAULT_TYPE):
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


def _registrar_msg(chat_id, tipo, titulo, user_id, nome, dia):
    # Serializa as escritas dentro do processo: cada mensagem já chega por
    # asyncio.to_thread, então sem este lock várias threads disputavam o
    # mesmo arquivo SQLite e estouravam o busy_timeout (database is locked).
    # Leituras (_top/_chats_grupo) ficam fora do lock; com WAL elas convivem
    # com o escritor sem travar o ranking.
    with _ROT_WRITE_LOCK:
        conn = _db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO chats (chat_id, tipo, titulo) VALUES (?,?,?) "
                    "ON CONFLICT(chat_id) DO UPDATE SET tipo=excluded.tipo, titulo=excluded.titulo",
                    (chat_id, tipo, titulo))
                conn.execute(
                    "INSERT INTO msgs (chat_id, user_id, nome, dia, qtd) VALUES (?,?,?,?,1) "
                    "ON CONFLICT(chat_id, user_id, dia) DO UPDATE SET qtd=qtd+1, nome=excluded.nome",
                    (chat_id, user_id, nome, dia))
        finally:
            conn.close()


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


def _chats_grupo():
    conn = _db()
    try:
        return [r[0] for r in conn.execute(
            "SELECT chat_id FROM chats WHERE tipo IN ('group','supergroup')").fetchall()]
    finally:
        conn.close()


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
                conn.execute("VACUUM")
                conn.commit()
            finally:
                conn.close()
            return os.path.getsize(path)
    except Exception:
        logger.exception("Falha ao compactar banco | arquivo=%s", os.path.basename(path))
    return -1


def _db_files():
    base_media = os.path.join(BASE_ROT, "media")
    base_games = os.path.join(BASE_ROT, "games")
    return [
        os.path.join(base_media, "media_cache.db"),
        os.path.join(base_media, "kang.db"),
        os.path.join(BASE_ROT, "clima.db"),
        os.path.join(BASE_ROT, "rotina.db"),
        os.path.join(base_games, "velha.db"),
        os.path.join(base_games, "damas.db"),
        os.path.join(base_games, "forca.db"),
        os.path.join(base_games, "memoria.db"),
        os.path.join(base_games, "minas.db"),
    ]


_DESTINOS_DB = {
    "velha.db": "games", "damas.db": "games", "forca.db": "games",
    "memoria.db": "games", "minas.db": "games",
    "kang.db": "media", "media_cache.db": "media",
    "clima.db": ".", "rotina.db": ".",
}


_DB_SCHEMAS = {
    "clima.db": {"cfg": {"chat_id", "cidade"}},
    "rotina.db": {"msgs": {"chat_id", "user_id", "nome", "dia", "qtd"},
                  "chats": {"chat_id", "tipo", "titulo"}},
    "kang.db": {"packs": {"user_id", "pack_type", "pack_name", "sticker_count"}},
    "media_cache.db": {"cache": {"url", "file_id", "kind", "ts"}},
    "minas.db": {"placar": {"user_id", "nome", "segundos"}},
    "memoria.db": {"placar": {"user_id", "nome", "jogadas", "segundos"}},
    **{name: {"placar": {"user_id", "nome", "v", "d", "e"}}
       for name in ("velha.db", "damas.db", "forca.db")},
}


def _copiar_db(origem, destino, validar=False):
    """Copia um snapshot consistente, incluindo transações já gravadas no WAL."""
    from pathlib import Path

    source = sqlite3.connect(Path(origem).resolve().as_uri() + "?mode=ro", uri=True,
                             timeout=15)
    try:
        if validar:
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
        target = sqlite3.connect(destino, timeout=15)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


@_exclusive_maintenance
async def cmd_restaurar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    doc = (msg.reply_to_message and msg.reply_to_message.document) or None
    if not doc or not (doc.file_name or "").endswith(".db"):
        await msg.reply_text("💡 Responda a um arquivo `.db` do backup com /restaurar.")
        return
    pasta = _DESTINOS_DB.get(doc.file_name or "")
    if pasta is None:
        await msg.reply_text(f"❌ Não conheço `{doc.file_name}`.")
        return
    try:
        tg = await context.bot.get_file(doc.file_id)
        dest = os.path.join(BASE_ROT, pasta, doc.file_name) if pasta != "." else os.path.join(BASE_ROT, doc.file_name)

        with tempfile.TemporaryDirectory(prefix="bot-restore-") as tmpdir:
            backup = os.path.join(tmpdir, doc.file_name)
            await tg.download_to_drive(backup)
            await asyncio.to_thread(_copiar_db, backup, dest, True)
        await msg.reply_text(f"✅ `{doc.file_name}` restaurado. Reinicie com /reiniciar.")
    except Exception as e:
        logger.exception("Falha ao restaurar banco | arquivo=%s", doc.file_name)
        await msg.reply_text(f"❌ Falha ao restaurar: {str(e)[:150]}")


async def limpeza_diaria():
    """Expira cache velho + VACUUM em todos os .db (roda 1x/dia)."""
    def _work():
        res = {}
        try:
            from media.fastpath import DB_PATH, CACHE_TTL
            if os.path.exists(DB_PATH):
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
            sz = _vacuum(p)
            if sz >= 0:
                res[os.path.basename(p)] = sz

        try:
            tmpd = (os.getenv("BOT_TMPDIR") or "/dev/shm/bot-tmp").strip()
            if os.path.isdir(tmpd):
                agora = time.time()
                n = 0
                for nome in os.listdir(tmpd):
                    if not nome.startswith(("bot-download-", "bot-kang-", "bot-backup-", "bot-restore-")):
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
    print(f"🧹 limpeza diária: {res}")
    return res


async def _exec_backup(bot, dest):
    files = [(p, os.path.basename(p)) for p in _db_files() if os.path.exists(p)]
    enviados = 0
    for path, name in files:
        try:
            with tempfile.TemporaryDirectory(prefix="bot-backup-") as tmpdir:
                snapshot = os.path.join(tmpdir, name)
                await asyncio.to_thread(_copiar_db, path, snapshot)
                with open(snapshot, "rb") as f:
                    await bot.send_document(
                        chat_id=dest, document=f, filename=name,
                        caption=f"🗄️ backup {name} ({time.strftime('%Y-%m-%d')})")
            enviados += 1
        except Exception:
            logger.exception("Falha no backup | arquivo=%s", name)
    return enviados


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manda os .db do bot como documentos (backup anti-desastre).

    Só para o dono. Fora disso, recusa (vazaria dados).
    """
    msg = update.message
    chat = update.effective_chat
    uid = update.effective_user.id if update.effective_user else 0
    owner = owner_id()
    if not owner or uid != owner:
        await msg.reply_text("🔒 `/backup` somente para o dono (OWNER_ID no .env).")
        return
    dest = owner
    files = [(p, os.path.basename(p)) for p in _db_files() if os.path.exists(p)]
    if not files:
        await msg.reply_text("❌ Nenhum .db encontrado.")
        return
    await msg.reply_text(f"📦 Enviando {len(files)} arquivo(s)...")
    enviados = await _exec_backup(context.bot, dest)
    if enviados < len(files):
        await msg.reply_text(
            f"⚠️ Foram enviados {enviados} de {len(files)} arquivos. "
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


@_exclusive_maintenance
async def cmd_atualizar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """git pull + pip install + restart (dono). Repo privado precisa de auth
    não-interativa: chave SSH deploy (recomendado, ver oracle/git-ssh.sh)
    ou credencial salva. Funciona sob systemd (execv mantém o mesmo PID)."""
    status = await update.message.reply_text("⬇️ Baixando atualização...")
    try:
        try:
            code, log = await _run_command(["git", "pull", "--ff-only"], timeout=120)
        except asyncio.TimeoutError:
            await status.edit_text("❌ `git pull` travou (120s).")
            return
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
        resumo = ("código já atualizado" if "already up to date" in log.lower()
                  else _resumir_pull(log))

        await status.edit_text(f"✅ Atualizado: {resumo}\n\n📦 Instalando dependências...",
                               disable_web_page_preview=True)
        try:
            import sys as _sys
            try:
                code2, log2 = await _run_command([
                    _sys.executable, "-m", "pip", "install", "--no-cache-dir",
                    "-q", "-r", os.path.join(BASE_ROT, "requirements.txt")], timeout=300)
            except asyncio.TimeoutError:
                await status.edit_text("❌ `pip install` travou (300s). Não reiniciei — versão antiga segue rodando.")
                return
            if code2 != 0:
                await status.edit_text(f"❌ pip install falhou, não reiniciei:\n{log2[-800:]}",
                                       disable_web_page_preview=True)
                return
        except Exception as e:
            await status.edit_text(f"❌ pip install falhou, não reiniciei: {str(e)[:200]}")
            return
        await status.edit_text(f"✅ Atualizado: {resumo}\n\n🔄 Reiniciando...",
                               disable_web_page_preview=True)
        await _restart_process(status, "✅ Atualizado e reiniciado com sucesso.")
    except FileNotFoundError:
        await status.edit_text("❌ git não instalado (`sudo apt install -y git`).")
    except Exception as e:
        await status.edit_text(f"❌ Erro: {str(e)[:200]}")


def _horario_pendente(hm, horarios):
    """Tolera até quatro minutos de atraso sem trocar a chave do agendamento."""
    hour, minute = map(int, hm.split(':'))
    now = hour * 60 + minute
    for slot in horarios:
        hour, minute = map(int, slot.split(':'))
        if 0 <= now - (hour * 60 + minute) < 5:
            return slot
    return None


async def rotina_loop(app):
    enviados = set()
    while True:
        try:
            agora = time.time() - 3 * 3600
            hm = time.strftime('%H:%M', time.gmtime(agora))
            dia = time.strftime('%Y-%m-%d', time.gmtime(agora))
            wd = time.gmtime(agora).tm_wday
            dm = time.gmtime(agora).tm_mday
            bot = app.bot

            slot = _horario_pendente(hm, ('12:00', '20:00'))
            if slot and ('dia', dia, slot) not in enviados:
                enviados.add(('dia', dia, slot))
                for cid in await asyncio.to_thread(_chats_grupo):
                    t = _fmt_top("📊 **Ranking do dia**", await asyncio.to_thread(_top, cid, 0))
                    if t:
                        try:
                            await bot.send_message(chat_id=cid, text=t, parse_mode='Markdown')
                        except Exception:
                            pass

            slot = _horario_pendente(hm, ('07:30', '13:30', '19:30'))
            if slot and ('clima', dia, slot) not in enviados:
                enviados.add(('clima', dia, slot))
                for cid, cidade in await asyncio.to_thread(clima_chats):
                    try:
                        t = await clima_texto(cidade)
                        if t:
                            await bot.send_message(chat_id=cid, text=t, parse_mode='Markdown')
                    except Exception:
                        pass

            if wd == 6 and _horario_pendente(hm, ('22:00',)) and ('bak', dia) not in enviados:
                enviados.add(('bak', dia))
                owner = owner_id()
                if owner and await _exec_backup(bot, owner):
                    try:
                        await bot.send_message(chat_id=owner, text="💾 Backup automático semanal.")
                    except Exception:
                        pass

            if wd == 0 and _horario_pendente(hm, ('20:05',)) and ('sem', dia) not in enviados:
                enviados.add(('sem', dia))
                for cid in await asyncio.to_thread(_chats_grupo):
                    t = _fmt_top("📊 **Ranking da semana** (últimos 7 dias)", await asyncio.to_thread(_top, cid, 7))
                    if t:
                        try:
                            await bot.send_message(chat_id=cid, text=t + "\n\n🏁 O ranking diário continua normalmente todos os dias.", parse_mode='Markdown')
                        except Exception:
                            pass

            if dm == 1 and _horario_pendente(hm, ('20:10',)) and ('mes', dia) not in enviados:
                enviados.add(('mes', dia))
                for cid in await asyncio.to_thread(_chats_grupo):
                    t = _fmt_top("📊 **Ranking do mês** (últimos 30 dias)", await asyncio.to_thread(_top, cid, 30))
                    tot = await asyncio.to_thread(_top, cid, 3650, 1)
                    if t:
                        if tot:
                            t += f"\n\n👑 Líder geral: **{_safe(tot[0][0])}** ({tot[0][1]} msgs)"
                        try:
                            await bot.send_message(chat_id=cid, text=t, parse_mode='Markdown')
                        except Exception:
                            pass

            if len(enviados) > 200:

                enviados = {e for e in enviados if len(e) > 1 and e[1] == dia}
        except Exception:
            logger.exception("Falha na rotina agendada")
        await asyncio.sleep(30)
