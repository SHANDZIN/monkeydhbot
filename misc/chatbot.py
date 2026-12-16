import asyncio
import html
import httpx
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

from utils import escrita_autorizada, owner_id

BASE = Path(__file__).resolve().parent.parent
DB = BASE / "rotina.db"
logger = logging.getLogger(__name__)

COOLDOWN_SEGUNDOS = 5
IA_INTERVALO_MINIMO = 5
IA_URL_GROQ = "https://api.groq.com/openai/v1/chat/completions"
IA_MODELO_GROQ = "openai/gpt-oss-120b"
MAX_RESPOSTA = 1500
MAX_TOKENS_IA = 2000
HISTORICO_MAXIMO = 20
HISTORICO_MAX_CHARS = 500
ATIVO_CACHE_MAXIMO = 500

_ultima_resposta = {}
_ativo_cache = {}
_ultima_ia = 0.0
_ia_em_andamento = False
_ia_retry_ate = 0.0
_ia_falhas = 0
IA_TIMEOUT_TOTAL = 30
IA_BACKOFF_BASE = 15
IA_BACKOFF_MAX = 300
_historico = {}
_cliente_ia = None
_cliente_ia_loop = None


def _db(db_path=None):
    conn = None
    try:
        conn = sqlite3.connect(str(db_path or DB), timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("CREATE TABLE IF NOT EXISTS chatbot_config (chat_id INTEGER PRIMARY KEY, ativo INTEGER NOT NULL)")
        return conn
    except BaseException:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        raise


def _nome_usuario(user):
    return getattr(user, "first_name", None) or getattr(user, "username", None) or "alguém"


def _registrar_historico(chat_id, role, conteudo):
    lista = _historico.setdefault(chat_id, [])
    lista.append({"role": role, "content": str(conteudo)[:HISTORICO_MAX_CHARS]})
    del lista[:-HISTORICO_MAXIMO]
    while len(_historico) > 500:
        _historico.pop(next(iter(_historico)))


def _guardar_ativo(chave, ativo):
    _ativo_cache.pop(chave, None)
    _ativo_cache[chave] = bool(ativo)
    while len(_ativo_cache) > ATIVO_CACHE_MAXIMO:
        _ativo_cache.pop(next(iter(_ativo_cache)))


def chatbot_ativo(chat_id, db_path=None):
    chave = (str(DB), chat_id)
    if db_path is None and chave in _ativo_cache:
        return _ativo_cache[chave]
    conn = _db(db_path)
    try:
        row = conn.execute("SELECT ativo FROM chatbot_config WHERE chat_id=?", (chat_id,)).fetchone()
        ativo = bool(row and row[0])
    finally:
        conn.close()
    if db_path is None:
        _guardar_ativo(chave, ativo)
    return ativo


async def chatbot_ativo_async(chat_id):
    chave = (str(DB), chat_id)
    if chave in _ativo_cache:
        return _ativo_cache[chave]
    return await asyncio.to_thread(chatbot_ativo, chat_id)


def _definir_ativo(chat_id, ativo, db_path=None):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Config do chatbot não gravada durante o restore")
            return
        conn = _db(db_path)
        try:
            with conn:
                conn.execute("INSERT OR REPLACE INTO chatbot_config VALUES (?,?)", (chat_id, 1 if ativo else 0))
        finally:
            conn.close()
        if db_path is None:
            _guardar_ativo((str(DB), chat_id), ativo)


async def _chamar_ia(corpo, url, headers=None):
    global _cliente_ia, _cliente_ia_loop
    loop = asyncio.get_running_loop()
    if _cliente_ia is None or _cliente_ia_loop is not loop or _cliente_ia.is_closed:
        antigo = _cliente_ia
        _cliente_ia = httpx.AsyncClient(timeout=25)
        _cliente_ia_loop = loop
        if antigo is not None and not antigo.is_closed:
            try:
                await antigo.aclose()
            except Exception:
                pass
    resposta = await _cliente_ia.post(url, json=corpo, headers=headers)
    return resposta.status_code, resposta.text


def _ia_disponivel():
    agora = time.monotonic()
    return (not _ia_em_andamento and agora >= _ia_retry_ate
            and agora - _ultima_ia >= IA_INTERVALO_MINIMO
            and bool((os.getenv("GROQ_API_KEY") or "").strip()))


def _registrar_falha_ia():
    global _ia_retry_ate, _ia_falhas
    _ia_falhas += 1
    espera = min(IA_BACKOFF_MAX, IA_BACKOFF_BASE * 2 ** (_ia_falhas - 1))
    _ia_retry_ate = time.monotonic() + espera


async def resposta_ia(texto, historico=None, autor=None):
    global _ultima_ia, _ia_em_andamento, _ia_retry_ate, _ia_falhas
    agora = time.monotonic()
    if _ia_em_andamento or agora < _ia_retry_ate or agora - _ultima_ia < IA_INTERVALO_MINIMO:
        return None
    chave = (os.getenv("GROQ_API_KEY") or "").strip()
    if not chave:
        return None
    sistema = ("Você é o MonkeyBOT, assistente de IA deste grupo no Telegram, rodando o modelo gpt-oss-120b via Groq. "
               "Você NÃO é o ChatGPT nem o GPT-4; se perguntarem seu nome ou modelo, diga MonkeyBOT, gpt-oss-120b via Groq. "
               "Só falam com você quando te chamam, "
               "então responda à pergunta de forma útil e direta, como uma IA que responde perguntas: "
               "explique o necessário, sem enrolar, em português claro e informal, com tom de resenha: "
               "zoeiro, bem-humorado, pode tirar uma onda leve de quem perguntou e usar gíria de grupo, "
               "sem ser ofensivo nem perder a resposta certa no meio da zoeira. "
               "Pergunta simples, resposta curta; pergunta complexa, até uns 3 parágrafos curtos ou uma lista simples. "
               "O histórico mistura várias pessoas: cada mensagem de usuário começa com o nome de quem falou, "
               "Responda SOMENTE à última mensagem, "
               "sem misturar assuntos ou perguntas de outras pessoas do histórico. "
               "Seu conhecimento próprio vai até 2024: para fatos atuais ou recentes, use a busca na web antes de responder, sem citar fontes nem colar links. "
               "Se não souber, diga que não sabe em vez de inventar.")
    if autor:
        sistema += f" A última mensagem é de {autor}; responda para {autor}."
    mensagens = [{"role": "system", "content": sistema}]
    if historico:
        mensagens.extend(
            {"role": m.get("role", "user"),
             "content": str(m.get("content", ""))[:HISTORICO_MAX_CHARS]}
            for m in historico)
    else:
        mensagens.append({"role": "user", "content": texto[:HISTORICO_MAX_CHARS]})
    corpo = {"model": IA_MODELO_GROQ, "messages": mensagens,
             "max_tokens": MAX_TOKENS_IA, "reasoning_effort": "low",
             "tools": [{"type": "browser_search"}]}
    _ia_em_andamento = True
    try:
        try:
            status, corpo_resposta = await asyncio.wait_for(
                _chamar_ia(corpo, IA_URL_GROQ, {"Authorization": "Bearer " + chave}),
                IA_TIMEOUT_TOTAL)
            if status != 200:
                logger.warning("Groq respondeu com status %s", status)
                if status == 429 or status >= 500:
                    _registrar_falha_ia()
                return None
            conteudo = json.loads(corpo_resposta)["choices"][0]["message"]["content"].strip()
        except Exception as exc:
            logger.warning("Falha ao chamar a Groq: %s", type(exc).__name__)
            _registrar_falha_ia()
            return None
        if not conteudo:
            return None
        _ultima_ia = time.monotonic()
        _ia_falhas = 0
        _ia_retry_ate = 0.0
        conteudo = re.sub(r"^(\s*\(\s*para\b[^)]*\)\s*)+", "", conteudo, flags=re.IGNORECASE)
        return conteudo.replace("@", "@\u200b")[:MAX_RESPOSTA]
    finally:
        _ia_em_andamento = False
_ia_retry_ate = 0.0
_ia_falhas = 0
IA_TIMEOUT_TOTAL = 30
IA_BACKOFF_BASE = 15
IA_BACKOFF_MAX = 300


def _sem_cooldown(chat_id, agora):
    return agora - _ultima_resposta.get(chat_id, 0) >= COOLDOWN_SEGUNDOS


async def _digitando(context, chat_id):
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action="typing")
    except Exception:
        pass




def _formatar_resposta(texto):
    texto = re.sub(r"^#{1,6}\s+", "", texto, flags=re.M)
    trechos = []

    def guardar(marcacao):
        trechos.append(marcacao)
        return "\x00%d\x00" % (len(trechos) - 1)

    texto = re.sub(r"```[^\n]*\n(.*?)```",
                   lambda m: guardar("<pre>" + html.escape(m.group(1).rstrip("\n")) + "</pre>"),
                   texto, flags=re.S)
    texto = re.sub(r"`([^`\n]+)`",
                   lambda m: guardar("<code>" + html.escape(m.group(1)) + "</code>"),
                   texto)
    texto = html.escape(texto)
    texto = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', texto)
    texto = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", texto, flags=re.S)
    texto = re.sub(r"__(.+?)__", r"<b>\1</b>", texto, flags=re.S)
    texto = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", texto)
    texto = re.sub(r"(?<![\w])_([^_\n]+)_(?![\w])", r"<i>\1</i>", texto)
    for indice, marcacao in enumerate(trechos):
        texto = texto.replace("\x00%d\x00" % indice, marcacao)
    return texto


def _texto_puro(texto):
    texto = re.sub(r"^#{1,6}\s+", "", texto, flags=re.M)
    texto = re.sub(r"\[([^\]]+)\]\(https?://[^)\s]+\)", r"\1", texto)
    texto = texto.replace("**", "").replace("__", "").replace("```", "").replace("`", "")
    return re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", texto)


async def chatbot_watch(update, context):
    try:
        msg = update.message
        if not msg or not msg.from_user or msg.from_user.is_bot or not msg.text:
            return
        chat = update.effective_chat
        if chat is None or chat.type not in ("group", "supergroup"):
            return
        texto = msg.text.strip()
        if not texto:
            return
        if not await chatbot_ativo_async(chat.id):
            return
        reply_to = getattr(msg, "reply_to_message", None)
        bot_id = getattr(context.bot, "id", None)
        falando_com_bot = bool(reply_to and getattr(reply_to, "from_user", None) and reply_to.from_user.is_bot and reply_to.from_user.id == bot_id)
        if re.match(r"!gpt(?![\w])", texto, re.IGNORECASE):
            falando_com_bot = True
            texto = texto[5:].strip()
            if not texto:
                return
        username = getattr(context.bot, "username", None)
        if not falando_com_bot and username:
            falando_com_bot = bool(re.search(
                r"@" + re.escape(username) + r"(?![\w])", texto, re.IGNORECASE))
        if not falando_com_bot:
            for ent in getattr(msg, "entities", None) or []:
                user = getattr(ent, "user", None)
                if user is not None and getattr(user, "id", None) == bot_id:
                    falando_com_bot = True
                    break
        autor = _nome_usuario(msg.from_user)
        registro = autor + ": " + texto
        if reply_to and getattr(reply_to, "text", None) and not falando_com_bot:
            registro = (autor + " (respondendo a "
                        + _nome_usuario(reply_to.from_user) + ": \""
                        + reply_to.text.strip()[:120] + "\"): " + texto)
        _registrar_historico(chat.id, "user", registro)
        agora = time.monotonic()
        if not _sem_cooldown(chat.id, agora):
            return
        if not falando_com_bot:
            return
        if not _ia_disponivel():
            return
        _ultima_resposta[chat.id] = agora
        while len(_ultima_resposta) > 500:
            _ultima_resposta.pop(next(iter(_ultima_resposta)))
        await _digitando(context, chat.id)
        resposta = await resposta_ia(texto, _historico.get(chat.id, []), autor)
        if not resposta:
            return
        await _digitando(context, chat.id)
        try:
            await msg.reply_text(_formatar_resposta(resposta), parse_mode="HTML")
        except Exception:
            await msg.reply_text(_texto_puro(resposta))
        _registrar_historico(chat.id, "assistant", resposta)
    except Exception:
        logger.exception("Falha no chatbot")


async def cmd_chatbot(update, context):
    if not update.message or not update.effective_user:
        return
    chat = update.effective_chat
    if chat is None or chat.type not in ("group", "supergroup"):
        await update.message.reply_text("🤖 O chatbot só funciona em grupos.")
        return
    args = context.args or []
    if not args or args[0].lower() not in ("on", "off"):
        estado = "ligado" if await chatbot_ativo_async(chat.id) else "desligado"
        await update.message.reply_text(f"🤖 Chatbot {estado} neste grupo.\n\nUse /chatbot on ou /chatbot off (só o administrador do bot).")
        return
    if owner_id() != update.effective_user.id:
        await update.message.reply_text("🔒 Só o administrador do bot pode ligar ou desligar o chatbot.")
        return
    ligar = args[0].lower() == "on"
    await asyncio.to_thread(_definir_ativo, chat.id, ligar)
    await update.message.reply_text(f"🤖 Chatbot {'ligado' if ligar else 'desligado'} neste grupo.")
