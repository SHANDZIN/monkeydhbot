import random
import unicodedata
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

# --- 1. A CLASSE DO JOGO ---
class JogoDaForca:
    def __init__(self, caminho_arquivo='palavras.txt'):
        with open(caminho_arquivo, 'r', encoding='utf-8') as f:
            self.palavras = [linha.strip().upper() for linha in f if linha.strip()]
        self.palavra_secreta = random.choice(self.palavras).upper()
        self.letras_corretas = set()
        self.letras_erradas = set()
        self.tentativas_maximas = 6
        self.jogo_encerrado = False
        self.letras_disponiveis = set('ABCDEFGHIJKLMNOPQRSTUVWXYZ')

    def _normalizar(self, texto):
        return unicodedata.normalize('NFD', texto).encode('ascii', 'ignore').decode('utf-8')

    def _status_jogo(self):
        if self.jogo_encerrado:
            return "Jogo encerrado. Use /forca para começar um novo jogo."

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
            f"💡 **Tentativas restantes:** {tentativas_restantes}\n\n"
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
        keyboard.append([InlineKeyboardButton("🏳️ Desistir", callback_data="desistir")])
        return InlineKeyboardMarkup(keyboard)

    def tentar_letra(self, letra):
        if self.jogo_encerrado: return "O jogo já acabou."
        letra = letra.upper()

        palavra_normalizada = self._normalizar(self.palavra_secreta)
        if letra in palavra_normalizada:
            self.letras_corretas.add(letra)
            # Verifica vitória
            venceu = True
            for l in palavra_normalizada:
                if l.isalpha() and l not in self.letras_corretas:
                    venceu = False
                    break
            if venceu:
                self.jogo_encerrado = True
                return f"🎉 **Parabéns!** Você acertou: {self.palavra_secreta}"
            return f"👍 Boa! A letra {letra} existe."
        else:
            self.letras_erradas.add(letra)
            if len(self.letras_erradas) >= self.tentativas_maximas:
                self.jogo_encerrado = True
                return f"💀 **Game Over!** A palavra era: {self.palavra_secreta}"
            return f"👎 Ops! Não tem a letra {letra}."

    def desistir(self):
        self.jogo_encerrado = True
        return f"🏳️ Você desistiu. A palavra era: {self.palavra_secreta}"

    def get_keyboard(self): return self._gerar_teclado()
    def is_game_over(self): return self.jogo_encerrado

# --- 2. GESTÃO DOS JOGOS E COMANDOS ---
jogos_ativos = {}

async def cmd_forca(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    # Verifica se o usuário já tem um jogo ativo no dicionário
    if user_id in jogos_ativos:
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
        jogo = JogoDaForca('palavras.txt')
        jogos_ativos[user_id] = jogo

        await update.message.reply_text(
            jogo._status_jogo(),
            reply_markup=jogo.get_keyboard(),
            parse_mode="Markdown"
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Erro ao carregar palavras: {e}")


async def callback_forca(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    data = query.data

    # Lógica para o botão "Jogar Novamente"
    if data == "novo_jogo":
        jogo = JogoDaForca('palavras.txt')
        jogos_ativos[user_id] = jogo
        await query.edit_message_text(
            jogo._status_jogo(),
            reply_markup=jogo.get_keyboard(),
            parse_mode="Markdown"
        )
        await query.answer()
        return

    if user_id not in jogos_ativos:
        await query.answer("Inicie um novo jogo com /forca", show_alert=True)
        return

    jogo = jogos_ativos[user_id]
    teclado_repetir = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Jogar Novamente", callback_data="novo_jogo")]])

    if data == "desistir":
        res = jogo.desistir()
        del jogos_ativos[user_id]
        await query.edit_message_text(res, reply_markup=teclado_repetir, parse_mode="Markdown")

    elif data.startswith("letra_"):
        letra = data.split("_")[1]

        if letra in jogo.letras_corretas or letra in jogo.letras_erradas:
            await query.answer("Você já usou essa letra!")
            return

        resultado_msg = jogo.tentar_letra(letra)

        if jogo.is_game_over():
            await query.edit_message_text(
                resultado_msg,
                reply_markup=teclado_repetir,
                parse_mode="Markdown"
            )
            del jogos_ativos[user_id]
        else:
            await query.edit_message_text(
                f"{resultado_msg}\n\n{jogo._status_jogo()}",
                reply_markup=jogo.get_keyboard(),
                parse_mode="Markdown"
            )
    await query.answer()

