"""Menu /help com botões por comando."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes
from utils import versao_bot

TOPICS = {
    "yt": ("Midias", (
        "<b>/yt nome ou link</b> — busca e baixa áudio/vídeo.\n\n"
        "Músicas são enviadas em MP3. Nos vídeos, escolha 720p ou 1080p.\n"
        "Link de publicação de <b>TikTok/Insta/X/FB/Shorts/Bluesky/Reddit/Threads</b> no chat baixa a mídia, sem comando.\n"
        "Fotos públicas também são aceitas. Perfis e páginas sem mídia são ignorados.")),
    "kang": ("Stickers", (
        "<b>/kang</b> respondendo foto, vídeo, gif, sticker ou arquivo de imagem.\n\n"
        "• Pode passar emoji: <code>/kang 🔥</code>\n"
        "• É preciso ter iniciado o bot no privado com /start (exigência do Telegram)\n"
        "• Aceita stickers estáticos, animados (.TGS) e de vídeo (.WEBM).\n"
        "• O primeiro pack é criado automaticamente. Com um pack ou um padrão, salva direto.\n"
        "• Com vários packs e sem padrão, você escolhe pelos botões.\n"
        "• Envie <b>/kang sem responder nada, no privado</b>, para ver seus packs e definir o padrão.\n"
        "• O botão <b>Criar pack novo</b> pede título e emoji no chat.\n"
        "• Cada pessoa usa somente os próprios packs (até 10 packs, 120 figurinhas por pack).\n"
        "• Para recuperar um pack antigo, o dono do bot pode responder a uma figurinha dele com <code>/kang vincular</code>.")),
    "jogar": ("Games", (
        "<b>/jogar</b> — lobby de jogos no grupo.\n\n"
        "Forca (solo/versus), velha, damas, memória e minado.")),
    "d": ("Specs", (
        "<b>!d modelo</b> — ficha técnica do GSMArena.\n\n"
        "Ex.: <code>!d s23 ultra</code>\n"
        "Se houver vários resultados, escolha na lista.\n\n"
        "Também acha placa de vídeo no TechPowerUp. Ex.: <code>!d rtx 4090</code>")),
    "afk": ("AFK", (
        "<b>/afk motivo</b> — informa que você está ausente.\n\n"
        "Quando alguém mencionar você ou responder a sua mensagem, o bot informa que você está ausente, com o motivo e há quanto tempo. "
        "Ao voltar a falar no grupo, o bot dá as boas-vindas e informa quem procurou por você.")),
    "slap": ("Slap", (
        "<b>/slap</b> respondendo à mensagem de alguém — dá um tapa com um item aleatório.\n\n"
        "Também funciona com <code>/slap @nome</code>.")),
    "whisper": ("Sussurro", (
        "<b>@monkeydhyegobot @usuario mensagem</b> ou <b>@monkeydhyegobot nome mensagem</b> — sussurro inline.\n\n"
        "Digite isso em qualquer conversa e escolha o resultado: o grupo recebe somente um placeholder com botão, "
        "e somente a pessoa marcada e você conseguem ler a mensagem, em uma janela de aviso. Quem não tem @username pode ser marcado pelo nome, desde que já tenha falado em algum grupo com o bot. "
        "Mensagens de até 200 caracteres na janela de aviso; depois de lida, o sussurro é apagado. "
        "Depois de lida, o alvo pode responder pelo botão ↩️ Responder, sem precisar digitar o endereço de novo.")),
    "voz": ("Voz", (
        "Envie uma <b>mensagem de voz</b> no grupo ou no privado do bot e ele responde com a transcrição em português.\n\n"
        "Só mensagens de voz são transcritas; áudios de música e vídeos não. "
        "Limite de 5 minutos e 10 MB por mensagem de voz. "
        "O áudio é apagado logo após a transcrição — só o texto fica no chat.")),
    "chatbot": ("Chatbot", (
        "<b>/chatbot on</b> ou <b>/chatbot off</b> — liga ou desliga o chatbot do grupo (só o administrador do bot).\n\n"
        "Ligado, o bot vira um assistente de IA que responde perguntas quando chamam ele: "
        "marcando @monkeydhyegobot, respondendo a uma mensagem do bot ou com <code>!gpt pergunta</code>. "
        "Use /chatbot sem argumento para ver se está ligado ou desligado.")),
}

ORDER = ("yt", "kang", "jogar", "d", "afk", "slap", "whisper", "voz", "chatbot")


def _footer():
    versao = versao_bot()
    return (f"\n\n🐒 <b>MonkeyBOT - v{versao} - Python</b>\n👨‍💻 Dev SHAND" if versao
            else "\n\n👨‍💻 Dev SHAND")


_owners = {}


def _remember(chat_id, message_id, owner):
    _owners[(chat_id, message_id)] = owner
    while len(_owners) > 200:
        _owners.pop(next(iter(_owners)))


def _menu():
    rows, row = [], []
    for key in ORDER:
        row.append(InlineKeyboardButton(TOPICS[key][0], callback_data=f"help_{key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("❌ Fechar", callback_data="help_x")])
    return InlineKeyboardMarkup(rows)


def _back():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔙 Voltar", callback_data="help_back"),
          InlineKeyboardButton("❌ Fechar", callback_data="help_x")]])


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    m = await update.message.reply_text(
        "🐒 <b>Ajuda</b> — toque em um comando para ver como usar:" + _footer(),
        parse_mode='HTML', reply_markup=_menu())
    _remember(m.chat_id, m.message_id, update.effective_user.id)


async def help_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    arg = query.data.split("_", 1)[1] if "_" in query.data else ""
    key = (query.message.chat_id, query.message.message_id)
    owner = _owners.get(key)
    if owner is None:
        try:
            await query.answer("Menu expirado. Use /help para abrir outro.", show_alert=True)
        except Exception:
            pass
        return
    if query.from_user.id != owner:
        try:
            await query.answer("❌ Só quem pediu pode mexer.", show_alert=True)
        except Exception:
            pass
        return
    try:
        if arg == "x":
            await query.message.delete()
            _owners.pop(key, None)
        elif arg == "back":
            await query.edit_message_text(
                "🐒 <b>Ajuda</b> — toque em um comando para ver como usar:" + _footer(),
                parse_mode='HTML', reply_markup=_menu())
        elif arg in TOPICS:
            title, body = TOPICS[arg]
            await query.edit_message_text(f"{title}\n\n{body}",
                                          parse_mode='HTML', reply_markup=_back())
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            pass
    except Exception:
        pass
    try:
        await query.answer()
    except Exception:
        pass
