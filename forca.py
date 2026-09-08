import random
import re
import time
import unicodedata
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

TTL_FORCA = 2 * 3600
MAX_JOGOS_FORCA = 300


def _safe_nome(nome):
    return re.sub(r'[*_`\[\]]', '', nome or 'Jogador')[:30]


def aparar_forca():
    agora = time.time()
    velhos = [u for u, j in jogos_ativos.items()
              if j.jogo_encerrado and agora - (j.finished_at or agora) > TTL_FORCA]
    for u in velhos:
        jogos_ativos.pop(u, None)
    while len(jogos_ativos) > MAX_JOGOS_FORCA:
        for u, j in list(jogos_ativos.items()):
            if j.jogo_encerrado:
                jogos_ativos.pop(u, None)
                break
        else:
            break

# --- 1. A CLASSE DO JOGO ---
class JogoDaForca:
    def __init__(self, caminho_arquivo='palavras.txt', owner_id=0, owner_nome='Jogador'):
        with open(caminho_arquivo, 'r', encoding='utf-8') as f:
            self.palavras = [linha.strip().upper() for linha in f if linha.strip()]
        self.palavra_secreta = random.choice(self.palavras).upper()
        self.letras_corretas = set()
        self.letras_erradas = set()
        self.tentativas_maximas = 6
        self.dicas_restantes = 2
        self.jogo_encerrado = False
        self.letras_disponiveis = set('ABCDEFGHIJKLMNOPQRSTUVWXYZ')
        self.owner_id = owner_id
        self.owner_nome = owner_nome
        self.msg_id = None
        self.finished_at = None

    def _normalizar(self, texto):
        return unicodedata.normalize('NFD', texto).encode('ascii', 'ignore').decode('utf-8')

    def _status_jogo(self):
        if self.jogo_encerrado:
            return "Jogo encerrado. Use /jogar para começar um novo jogo."

        # Cria a palavra com underscores ou letras reveladas
        palavra_oculta = ""
        palavra_normalizada = self._normalizar(self.palavra_secreta)

        for letra_original, letra_norm in zip(self.palavra_secreta, palavra_normalizada):
            if letra_norm in self.letras_corretas or not letra_original.isalpha():
                palavra_oculta += letra_original + " "
            else:
                palavra_oculta += "_ "

        tentativas_restantes = self.tentativas_maximas - len(self.letras_erradas)

        return (
            f"🔠 **Palavra:** `{palavra_oculta.strip()}`\n"
            f"❌ **Letras erradas:** {', '.join(sorted(self.letras_erradas)) or 'Nenhuma'}\n"
            f"💡 **Tentativas restantes:** {tentativas_restantes} | **Dicas:** {self.dicas_restantes}\n\n"
            "Escolha uma letra no teclado abaixo:"
        )

    def _gerar_teclado(self):
        keyboard = []
        linha = []
        for letra in sorted('ABCDEFGHIJKLMNOPQRSTUVWXYZ'):
            # Verifica se a letra já foi usada para mudar o visual do botão
            if letra in self.letras_corretas:
                label = f"✅"
            elif letra in self.letras_erradas:
                label = f"❌"
            else:
                label = letra

            linha.append(InlineKeyboardButton(label, callback_data=f"letra_{letra}"))

            if len(linha) == 7:
                keyboard.append(linha)
                linha = []
        if linha: keyboard.append(linha)
        keyboard.append([
            InlineKeyboardButton(f"💡 Dica ({self.dicas_restantes})", callback_data="dica"),
            InlineKeyboardButton("🏳️ Desistir", callback_data="desistir"),
        ])
        return InlineKeyboardMarkup(keyboard)

    def _checar_vitoria(self):
        palavra_normalizada = self._normalizar(self.palavra_secreta)
        for l in palavra_normalizada:
            if l.isalpha() and l not in self.letras_corretas:
                return False
        return True

    def tentar_letra(self, letra):
        if self.jogo_encerrado: return "O jogo já acabou."
        letra = letra.upper()

        palavra_normalizada = self._normalizar(self.palavra_secreta)
        if letra in palavra_normalizada:
            self.letras_corretas.add(letra)
            # Verifica vitória
            if self._checar_vitoria():
                self.jogo_encerrado = True
                return f"🎉 **Parabéns!** Você acertou: {self.palavra_secreta}"
            return f"👍 Boa! A letra {letra} existe."
        else:
            self.letras_erradas.add(letra)
            if len(self.letras_erradas) >= self.tentativas_maximas:
                self.jogo_encerrado = True
                return f"💀 **Game Over!** A palavra era: {self.palavra_secreta}"
            return f"👎 Ops! Não tem a letra {letra}."

    def usar_dica(self):
        """Revela uma letra escondida. Retorna (mensagem, sem_dicas: bool)."""
        if self.jogo_encerrado:
            return "O jogo já acabou.", False
        if self.dicas_restantes <= 0:
            return "⚠️ Suas dicas acabaram!", True

        palavra_normalizada = self._normalizar(self.palavra_secreta)
        escondidas = sorted({
            l for l in palavra_normalizada
            if l.isalpha() and l not in self.letras_corretas
        })
        if not escondidas:
            return "🤔 Não há mais letras para revelar.", True

        revelada = random.choice(escondidas)
        self.letras_corretas.add(revelada)
        self.dicas_restantes -= 1

        if self._checar_vitoria():
            self.jogo_encerrado = True
            return f"🎉 **Parabéns!** Você acertou: {self.palavra_secreta}", False
        return f"💡 Dica: a letra **{revelada}** existe na palavra!", False

    def desistir(self):
        self.jogo_encerrado = True
        return f"🏳️ Você desistiu. A palavra era: {self.palavra_secreta}"

    def get_keyboard(self): return self._gerar_teclado()
    def is_game_over(self): return self.jogo_encerrado

# --- 2. GESTÃO DOS JOGOS E COMANDOS ---
jogos_ativos = {}

async def cmd_forca(update: Update, context: ContextTypes.DEFAULT_TYPE, query=None):
    """Inicia a forca. Com query (via lobby /jogar), reusa a mensagem do lobby."""
    aparar_forca()
    user = query.from_user if query else update.effective_user
    user_id = user.id

    ativo = jogos_ativos.get(user_id)
    if ativo and not ativo.jogo_encerrado:
        if query:
            await query.answer("Continue seu jogo em andamento!", show_alert=True)
            return
        await update.message.reply_text(
            "⚠️ **Você já tem um jogo em andamento!**\n"
            "Continue jogando na mensagem anterior ou clique abaixo para resetar.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 Reiniciar e Novo Jogo", callback_data="novo_jogo")
            ]]),
            parse_mode="Markdown"
        )
        return

    # Se não houver jogo, cria um normalmente
    try:
        jogo = JogoDaForca('palavras.txt', owner_id=user_id,
                           owner_nome=_safe_nome(user.first_name))
        # Descarta registro finalizado do mesmo usuário, se houver
        jogos_ativos.pop(user_id, None)
        jogos_ativos[user_id] = jogo

        if query:
            await query.edit_message_text(
                jogo._status_jogo(),
                reply_markup=jogo.get_keyboard(),
                parse_mode="Markdown"
            )
            jogo.msg_id = query.message.message_id
        else:
            m = await update.message.reply_text(
                jogo._status_jogo(),
                reply_markup=jogo.get_keyboard(),
                parse_mode="Markdown"
            )
            jogo.msg_id = m.message_id
    except Exception as e:
        if query:
            await query.answer(f"❌ Erro ao carregar palavras: {e}", show_alert=True)
        else:
            await update.message.reply_text(f"❌ Erro ao carregar palavras: {e}")


def _jogo_da_mensagem(mid):
    for j in jogos_ativos.values():
        if j.msg_id == mid:
            return j
    return None


async def callback_forca(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    data = query.data
    aparar_forca()
    mid = query.message.message_id if query.message else None

    # Voltar ao lobby (só o dono do jogo)
    if data == "lobby":
        alvo_lb = _jogo_da_mensagem(mid)
        if alvo_lb is not None and user_id != alvo_lb.owner_id:
            await query.answer("Só quem chamou pode voltar ao lobby.", show_alert=True)
            return
        from lobby import texto_lobby, teclado_lobby
        await query.edit_message_text(
            texto_lobby(), reply_markup=teclado_lobby(), parse_mode='Markdown')
        await query.answer()
        return

    # Lógica para o botão "Jogar Novamente" — só o dono da mensagem
    if data == "novo_jogo":
        alvo = _jogo_da_mensagem(mid)
        if alvo is not None and user_id != alvo.owner_id:
            await query.answer(
                f"Esse jogo é de {alvo.owner_nome}! Use /jogar p/ o seu.",
                show_alert=True)
            return
        ativo = jogos_ativos.get(user_id)
        if ativo and not ativo.jogo_encerrado and (alvo is None or alvo is not ativo):
            await query.answer("Continue seu jogo em andamento!", show_alert=True)
            return
        if alvo is not None:
            jogos_ativos.pop(alvo.owner_id, None)
        jogo = JogoDaForca('palavras.txt', owner_id=user_id,
                           owner_nome=_safe_nome(query.from_user.first_name))
        jogo.msg_id = mid
        jogos_ativos[user_id] = jogo
        await query.edit_message_text(
            jogo._status_jogo(),
            reply_markup=jogo.get_keyboard(),
            parse_mode="Markdown"
        )
        await query.answer()
        return

    alvo = _jogo_da_mensagem(mid)
    if alvo is None:
        await query.answer("Esse jogo expirou. Use /jogar p/ um novo.", show_alert=True)
        return
    if user_id != alvo.owner_id:
        await query.answer(
            f"Esse jogo é de {alvo.owner_nome}! Use /jogar p/ o seu.",
            show_alert=True)
        return

    jogo = alvo
    teclado_repetir = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Jogar Novamente", callback_data="novo_jogo")],
        [InlineKeyboardButton("🎮 Lobby", callback_data="lobby")],
    ])

    if data == "desistir":
        res = jogo.desistir()
        jogo.finished_at = time.time()
        await query.edit_message_text(res, reply_markup=teclado_repetir, parse_mode="Markdown")

    elif data == "dica":
        resultado_msg, sem_dicas = jogo.usar_dica()

        if sem_dicas:
            await query.answer(resultado_msg, show_alert=True)
            return

        if jogo.is_game_over():
            jogo.finished_at = time.time()
            await query.edit_message_text(
                resultado_msg,
                reply_markup=teclado_repetir,
                parse_mode="Markdown"
            )
        else:
            await query.edit_message_text(
                f"{resultado_msg}\n\n{jogo._status_jogo()}",
                reply_markup=jogo.get_keyboard(),
                parse_mode="Markdown"
            )

    elif data.startswith("letra_"):
        letra = data.split("_")[1]

        if letra in jogo.letras_corretas or letra in jogo.letras_erradas:
            await query.answer("Você já usou essa letra!")
            return

        resultado_msg = jogo.tentar_letra(letra)

        if jogo.is_game_over():
            jogo.finished_at = time.time()
            await query.edit_message_text(
                resultado_msg,
                reply_markup=teclado_repetir,
                parse_mode="Markdown"
            )
        else:
            await query.edit_message_text(
                f"{resultado_msg}\n\n{jogo._status_jogo()}",
                reply_markup=jogo.get_keyboard(),
                parse_mode="Markdown"
            )
    await query.answer()

