"""Menu /help com botões por comando."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
from utils import owner_id

TOPICS = {
    "yt": ("Midias", (
        "<b>/yt nome ou link</b> — busca e baixa áudio/vídeo.\n\n"
        "Músicas são enviadas em MP3. Nos vídeos, escolha 720p ou 1080p.\n"
        "Link de publicação de <b>TikTok/Insta/X/FB</b> no chat baixa a mídia, sem comando.\n"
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
        "Se houver vários resultados, escolha na lista.")),
    "pergunta": ("Pergunta", (
        "<b>/pergunta texto</b> — pesquisa na internet e responde.\n\n"
        "Ex.: <code>/pergunta o que é cromossomos?</code>\n"
        "A resposta inclui fontes. Se o dono ativou a IA, ela ajuda a resumir a pesquisa.")),
}

TOPICS['livro'] = ('Livros', (
    '<b>/livro título ou autor</b> — busca livros e mostra os formatos disponíveis.\n\n'
    'Ex.: <code>/livro Dom Casmurro</code>\n'
    'Escolha uma edição para receber PDF/EPUB quando houver download liberado pela fonte. '
    'Outros títulos mostram o link do catálogo e opções de leitura.'))

ORDER = ("yt", "kang", "jogar", "d", "pergunta", "livro")

FOOTER = "\n\n➕ <b>/clima cidade</b> tempo • <b>/pergunta</b> pesquisa"


def _footer(uid):
    admin = "\n\n🔧 <b>/logs</b> — receber diagnóstico no privado." if uid == owner_id() else ""
    return FOOTER + admin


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
        "🐒 <b>Ajuda</b> — toque em um comando para ver como usar:" + _footer(update.effective_user.id),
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
        await query.answer("Menu expirado — mande /help de novo.", show_alert=True)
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
                "🐒 <b>Ajuda</b> — toque em um comando para ver como usar:" + _footer(query.from_user.id),
                parse_mode='HTML', reply_markup=_menu())
        elif arg in TOPICS:
            title, body = TOPICS[arg]
            await query.edit_message_text(f"{title}\n\n{body}",
                                          parse_mode='HTML', reply_markup=_back())
    except Exception:
        pass
    try:
        await query.answer()
    except Exception:
        pass
