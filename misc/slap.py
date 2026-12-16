import random
import time
from telegram import Update
from telegram.ext import ContextTypes
from games import safe_name as _safe

SLAP_COOLDOWN_SEGUNDOS = 10
_slap_cooldown = {}

_SLAP_ACOES = (
    ("hit", ("um peixe 🐟", "uma frigideira 🍳", "um taco de beisebol",
             "uma pá", "uma baguete 🥖", "um martelo 🔨", "um chinelo 🩴")),
    ("throw", ("do penhasco", "pela janela", "na lama", "na água", "numa poça")),
    ("push", ("na lava 🌋", "escada abaixo", "no meio da rua")),
)


def _slap_text(user, target, rng=None):
    rng = rng or random
    acao, variacoes = rng.choice(_SLAP_ACOES)
    var = rng.choice(variacoes)
    if acao == "hit":
        return f"👋 **{user}** deu um tapa em **{target}** com {var}!"
    if acao == "throw":
        return f"👋 **{user}** jogou **{target}** {var}!"
    return f"👋 **{user}** empurrou **{target}** {var}!"


async def cmd_slap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = update.effective_user
    if not msg or not user:
        return
    if getattr(update.effective_chat, "type", None) not in ("group", "supergroup"):
        await msg.reply_text("O /slap só funciona em grupos.")
        return
    target = None
    target_id = None
    reply = getattr(msg, "reply_to_message", None)
    if reply is not None and getattr(reply, "from_user", None) is not None:
        target = _safe(reply.from_user.first_name)
        target_id = reply.from_user.id
    elif getattr(context, "args", None):
        bruto = " ".join(context.args).strip()
        if _safe(bruto.lstrip("@").strip(), default=""):
            target = _safe(bruto)
    if not target:
        await msg.reply_text("Responda a mensagem de alguém com /slap, ou use /slap @nome.")
        return
    if target_id == user.id:
        await msg.reply_text("Você não pode dar um tapa em si mesmo!")
        return
    if target_id is None and getattr(context, "args", None):
        arg = " ".join(context.args).strip().lstrip("@")
        if ((getattr(user, "username", None)
                and arg.casefold() == user.username.casefold())
                or arg.casefold() == (user.first_name or "").casefold()):
            await msg.reply_text("Você não pode dar um tapa em si mesmo!")
            return
    chave = (getattr(update.effective_chat, "id", None), user.id)
    agora = time.monotonic()
    if chave in _slap_cooldown and agora - _slap_cooldown[chave] < SLAP_COOLDOWN_SEGUNDOS:
        return
    _slap_cooldown.pop(chave, None)
    _slap_cooldown[chave] = agora
    while len(_slap_cooldown) > 500:
        _slap_cooldown.pop(next(iter(_slap_cooldown)))
    try:
        await msg.reply_text(_slap_text(_safe(user.first_name), target), parse_mode="Markdown")
    except BaseException:
        if _slap_cooldown.get(chave) == agora:
            _slap_cooldown.pop(chave, None)
        raise
