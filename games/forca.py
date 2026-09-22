import random
import os
import re
import time
import sqlite3
import unicodedata
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

TTL_FORCA = 2 * 3600
MAX_JOGOS_FORCA = 300
PALAVRAS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'palavras.txt')
_BASE = os.path.dirname(os.path.abspath(__file__))
TEMAS = {
    'aleatorio': ('🎲 Aleatório', PALAVRAS),
    'filmes': ('🎬 Filmes', os.path.join(_BASE, 'temas_filmes.txt')),
    'animais': ('🐾 Animais', os.path.join(_BASE, 'temas_animais.txt')),
    'comidas': ('🍕 Comidas', os.path.join(_BASE, 'temas_comidas.txt')),
}
BASE_FORCA = os.path.dirname(os.path.abspath(__file__))
DB_FORCA = os.path.join(BASE_FORCA, "forca.db")


def _safe_nome(nome):
    return re.sub(r'[*_`\[\]]', '', nome or 'Jogador')[:30]


def aparar_forca():
    agora = time.time()
    velhos = [u for u, j in jogos_ativos.items()
              if agora - (j.finished_at or j.created_at) > TTL_FORCA]
    for u in velhos:
        jogos_ativos.pop(u, None)
    while len(jogos_ativos) > MAX_JOGOS_FORCA:
        for u, j in list(jogos_ativos.items()):
            if j.jogo_encerrado:
                jogos_ativos.pop(u, None)
                break
        else:
            break

class JogoDaForca:
    def __init__(self, caminho_arquivo=None, owner_id=0, owner_nome='Jogador', modo='solo', tema_nome=None):
        self.arquivo = caminho_arquivo or PALAVRAS
        self.tema_nome = tema_nome
        with open(self.arquivo, 'r', encoding='utf-8') as f:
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
        self.chat_id = None
        self.created_at = time.time()
        self.finished_at = None
        self.modo = modo
        self.pontos = {}
        self.vencedor_id = 0
        self.vencedor_nome = ''

    def _normalizar(self, texto):
        return unicodedata.normalize('NFD', texto).encode('ascii', 'ignore').decode('utf-8')

    def _status_jogo(self):
        if self.jogo_encerrado:
            return "Jogo encerrado. Use /jogar para começar um novo jogo."

        palavra_oculta = ""


        for ch in self.palavra_secreta:
            norm = self._normalizar(ch)
            alfas = [c for c in norm if c.isalpha()]
            if not ch.isalpha() or not alfas or all(c in self.letras_corretas for c in alfas):
                palavra_oculta += ch + " "
            else:
                palavra_oculta += "_ "

        tentativas_restantes = self.tentativas_maximas - len(self.letras_erradas)

        txt = ""
        if self.tema_nome:
            txt += f"🏷️ **Tema:** {self.tema_nome}\n"
        txt += (
            f"🔠 **Palavra:** `{palavra_oculta.strip()}`\n"
            f"❌ **Letras erradas:** {', '.join(sorted(self.letras_erradas)) or 'Nenhuma'}\n"
            f"💡 **Tentativas restantes:** {tentativas_restantes} | **Dicas:** {self.dicas_restantes}\n"
        )
        if self.modo == 'versus' and self.pontos:
            rank = sorted(self.pontos.values(), key=lambda v: v[1], reverse=True)
            txt += f"🏅 {' • '.join(f'{n} {p}' for n, p in rank)}\n"
        return txt + "\nEscolha uma letra no teclado abaixo:"

    def _gerar_teclado(self):
        keyboard = []
        linha = []
        for letra in sorted('ABCDEFGHIJKLMNOPQRSTUVWXYZ'):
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

    def tentar_letra(self, letra, uid=0, nome='Jogador'):
        if self.jogo_encerrado: return "O jogo já acabou."
        letra = letra.upper()
        if len(letra) != 1 or letra not in self.letras_disponiveis:
            return "Escolha uma letra de A a Z."
        if letra in self.letras_corretas or letra in self.letras_erradas:
            return "Você já usou essa letra!"

        palavra_normalizada = self._normalizar(self.palavra_secreta)
        if letra in palavra_normalizada:
            self.letras_corretas.add(letra)
            if self.modo == 'versus' and uid:
                e = self.pontos.setdefault(uid, [nome, 0])
                e[0] = nome
                e[1] += 1
            if self._checar_vitoria():
                if self.modo == 'versus' and uid:
                    self.vencedor_id = uid
                    self.vencedor_nome = nome
                return self._encerrar_vitoria()
            return f"👍 Boa! A letra {letra} existe."
        else:
            self.letras_erradas.add(letra)
            if len(self.letras_erradas) >= self.tentativas_maximas:
                self.jogo_encerrado = True
                if self.modo == 'versus':
                    return f"💀 **Fim de jogo!** A palavra era: {self.palavra_secreta}"
                return f"💀 **Game Over!** A palavra era: {self.palavra_secreta}"
            return f"👎 A letra {letra} não existe na palavra."

    def _encerrar_vitoria(self):
        self.jogo_encerrado = True
        self.finished_at = time.time()
        if self.modo == 'versus':
            if self.vencedor_id:
                _reg_f(self.vencedor_id, self.vencedor_nome, 'v')
                return (f"🎉 **Fim!** Palavra: {self.palavra_secreta}\n"
                        f"🏆 **{self.vencedor_nome}** fechou a palavra e venceu a rodada!")
            if self.pontos:
                wid = max(self.pontos.items(), key=lambda kv: kv[1][1])[0]
                wnome = self.pontos[wid][0]
                _reg_f(wid, wnome, 'v')
                return (f"🎉 **Fim!** Palavra: {self.palavra_secreta}\n"
                        f"🏆 **{wnome}** venceu a rodada!")
        return f"🎉 **Parabéns!** Você acertou: {self.palavra_secreta}"

    def usar_dica(self, uid=0, nome='Jogador'):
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
            if self.modo == 'versus' and uid:
                self.vencedor_id = uid
                self.vencedor_nome = nome
            return self._encerrar_vitoria(), False
        return f"💡 Dica: a letra **{revelada}** existe na palavra!", False

    def desistir(self):
        self.jogo_encerrado = True
        return f"🏳️ Você desistiu. A palavra era: {self.palavra_secreta}"

    def get_keyboard(self): return self._gerar_teclado()
    def is_game_over(self): return self.jogo_encerrado

jogos_ativos = {}
menus_forca = {}


def _db_f():
    conn = sqlite3.connect(DB_FORCA, timeout=15)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS placar "
        "(user_id INTEGER PRIMARY KEY, nome TEXT, v INTEGER DEFAULT 0, "
        "d INTEGER DEFAULT 0, e INTEGER DEFAULT 0)"
    )
    return conn


def _reg_f(uid, nome, col):
    if not uid:
        return
    conn = _db_f()
    try:
        conn.execute(
            "INSERT INTO placar (user_id, nome, v, d, e) VALUES (?,?,0,0,0) "
            "ON CONFLICT(user_id) DO NOTHING", (uid, nome))
        conn.execute(f"UPDATE placar SET {col}={col}+1, nome=? WHERE user_id=?", (nome, uid))
        conn.commit()
    finally:
        conn.close()


def _texto_placar_f():
    conn = _db_f()
    try:
        rows = conn.execute(
            "SELECT nome, v, e, d FROM placar ORDER BY v DESC, e DESC LIMIT 10").fetchall()
    finally:
        conn.close()
    if not rows:
        return "🏆 **Placar da Forca**\n\nVazio — jogue uma rodada!"
    linhas = ["🏆 **Placar da Forca** _(rodadas vencidas)_\n"]
    for i, (nome, v, e, d) in enumerate(rows, 1):
        medal = {1: '🥇', 2: '🥈', 3: '🥉'}.get(i, f"{i}.")
        linhas.append(f"{medal} {nome} — {v}V")
    return "\n".join(linhas)


def _texto_menu_forca(nome):
    return f"🔠 **Forca**\n\n**{nome}**, escolha o modo:"


def _teclado_menu_forca():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🤖 Solo", callback_data="f_solo")],
        [InlineKeyboardButton("👥 Versus (grupo)", callback_data="f_vs")],
        [InlineKeyboardButton("🏆 Placar", callback_data="f_placar")],
        [InlineKeyboardButton("🔙 Lobby", callback_data="f_back")],
    ])


def _teclado_temas_forca():
    rows = [[InlineKeyboardButton(rot, callback_data=f"f_tema_{ch}")] for ch, (rot, _) in TEMAS.items()]
    rows.append([InlineKeyboardButton("🔙 Voltar", callback_data="f_tback")])
    return InlineKeyboardMarkup(rows)


def _criar_jogo_forca(user_id, nome, mid, modo, arquivo=None, chat_id=None, tema_nome=None):
    aparar_forca()
    jogo = JogoDaForca(arquivo, owner_id=user_id, owner_nome=nome, modo=modo, tema_nome=tema_nome)
    jogo.msg_id = mid
    jogo.chat_id = chat_id
    jogos_ativos[user_id] = jogo
    return jogo

async def cmd_forca(update: Update, context: ContextTypes.DEFAULT_TYPE, query=None):
    aparar_forca()
    if query is None and not update.message:
        return
    user = query.from_user if query else update.effective_user
    if not user:
        return
    user_id = user.id

    ativo = jogos_ativos.get(user_id)
    if ativo and not ativo.jogo_encerrado:
        if query:
            await query.answer("Continue seu jogo em andamento!", show_alert=True)
        else:
            await update.message.reply_text("⚠️ Você já tem um jogo em andamento!")
        return

    if query:
        key = (query.message.chat.id, query.message.message_id)
        menus_forca[key] = {'owner': user_id}
        if len(menus_forca) > 200:
            menus_forca.pop(next(iter(menus_forca)), None)
        await query.edit_message_text(
            _texto_menu_forca(_safe_nome(user.first_name)),
            reply_markup=_teclado_menu_forca(),
            parse_mode="Markdown"
        )
    else:
        m = await update.message.reply_text(
            _texto_menu_forca(_safe_nome(user.first_name)),
            reply_markup=_teclado_menu_forca(),
            parse_mode="Markdown"
        )
        menus_forca[(m.chat.id, m.message_id)] = {'owner': user_id}
        if len(menus_forca) > 200:
            menus_forca.pop(next(iter(menus_forca)), None)


def _jogo_da_mensagem(mid, chat_id):
    for j in jogos_ativos.values():
        if j.msg_id == mid and j.chat_id == chat_id:
            return j
    return None


async def callback_forca(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    user_id = query.from_user.id
    data = query.data
    aparar_forca()
    mid = query.message.message_id
    chat_id = query.message.chat.id

    if data == "lobby":
        alvo_lb = _jogo_da_mensagem(mid, chat_id)
        if alvo_lb is None or not alvo_lb.jogo_encerrado:
            await query.answer("Use /jogar para abrir o lobby.")
            return
        if alvo_lb is not None and user_id != alvo_lb.owner_id:
            await query.answer("Só quem chamou pode voltar ao lobby.", show_alert=True)
            return
        from lobby import voltar_lobby
        jogos_ativos.pop(user_id, None)
        await voltar_lobby(query, user_id)
        await query.answer()
        return

    if data in ('f_solo', 'f_vs', 'f_placar', 'f_pback', 'f_back') or data.startswith('f_tema_') or data == 'f_tback':
        key = (query.message.chat.id, mid) if query.message else None
        rec = menus_forca.get(key) if key else None
        dono = rec.get('owner') if isinstance(rec, dict) else rec
        if dono is None:
            await query.answer("Menu expirado. Use /jogar para abrir outro.", show_alert=True)
            return
        if user_id != dono:
            await query.answer("Só quem chamou pode usar este menu.", show_alert=True)
            return
        if data == 'f_tback':
            rec.pop('modo', None)
            await query.edit_message_text(
                _texto_menu_forca(_safe_nome(query.from_user.first_name)),
                reply_markup=_teclado_menu_forca(), parse_mode='Markdown')
            await query.answer()
            return
        if data in ('f_solo', 'f_vs'):
            if dono is not None and user_id != dono:
                await query.answer("Só quem chamou escolhe o modo.", show_alert=True)
                return
            ativo = jogos_ativos.get(user_id)
            if ativo and not ativo.jogo_encerrado:
                await query.answer("Continue seu jogo em andamento!", show_alert=True)
                return
            rec = {'owner': user_id, 'modo': 'solo' if data == 'f_solo' else 'versus'}
            if key:
                menus_forca[key] = rec
            await query.edit_message_text(
                f"🔠 **Forca** — modo {'solo' if data == 'f_solo' else 'versus'}\n\nEscolha o tema:",
                reply_markup=_teclado_temas_forca(),
                parse_mode='Markdown')
            await query.answer()
            return
        if data.startswith('f_tema_'):
            ch = data[len('f_tema_'):]
            if ch not in TEMAS:
                await query.answer()
                return
            if dono is not None and user_id != dono:
                await query.answer("Só quem chamou escolhe o tema.", show_alert=True)
                return
            ativo = jogos_ativos.get(user_id)
            if ativo and not ativo.jogo_encerrado:
                await query.answer("Continue seu jogo em andamento!", show_alert=True)
                return
            modo = rec.get('modo', 'solo') if isinstance(rec, dict) else 'solo'
            try:
                jogo = _criar_jogo_forca(
                    user_id, _safe_nome(query.from_user.first_name), mid,
                    modo, TEMAS[ch][1], chat_id=chat_id, tema_nome=TEMAS[ch][0])
            except Exception as e:
                await query.answer(f"❌ Erro ao carregar palavras: {e}", show_alert=True)
                return
            menus_forca.pop(key, None)
            await query.edit_message_text(
                jogo._status_jogo(),
                reply_markup=jogo.get_keyboard(),
                parse_mode="Markdown"
            )
            await query.answer(f"Tema {TEMAS[ch][0]}! Boa sorte!" if modo == 'solo' else "Tema escolhido! Todos podem chutar.")
            return
        if data == 'f_placar':
            await query.edit_message_text(
                _texto_placar_f(),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Voltar", callback_data="f_pback"),
                ]]),
                parse_mode='Markdown')
            await query.answer()
            return
        if data == 'f_pback':
            if key and key not in menus_forca:
                menus_forca[key] = {'owner': user_id}
            await query.edit_message_text(
                _texto_menu_forca(_safe_nome(query.from_user.first_name)),
                reply_markup=_teclado_menu_forca(),
                parse_mode='Markdown')
            await query.answer()
            return
        if data == 'f_back':
            rec2 = menus_forca.get(key) if key else None
            dono2 = rec2.get('owner') if isinstance(rec2, dict) else rec2
            if dono2 is not None and user_id != dono2:
                await query.answer("Só quem chamou pode voltar ao lobby.", show_alert=True)
                return
        menus_forca.pop(key, None)
        from lobby import voltar_lobby
        await voltar_lobby(query, user_id)
        await query.answer()
        return

    if data == "novo_jogo":
        alvo = _jogo_da_mensagem(mid, chat_id)
        if alvo is None:
            await query.answer("Esse jogo expirou. Use /jogar para um novo.", show_alert=True)
            return
        if not alvo.jogo_encerrado:
            await query.answer("Termine o jogo atual primeiro.")
            return
        if alvo is not None and user_id != alvo.owner_id:
            await query.answer(
                f"Esse jogo é de {alvo.owner_nome}! Use /jogar para o seu.",
                show_alert=True)
            return
        ativo = jogos_ativos.get(user_id)
        if ativo and not ativo.jogo_encerrado and (alvo is None or alvo is not ativo):
            await query.answer("Continue seu jogo em andamento!", show_alert=True)
            return
        if alvo is not None:
            jogos_ativos.pop(alvo.owner_id, None)
        jogo = JogoDaForca((alvo.arquivo if alvo is not None else None),
                           owner_id=user_id,
                           owner_nome=_safe_nome(query.from_user.first_name),
                           modo=alvo.modo if alvo is not None else 'solo',
                           tema_nome=getattr(alvo, 'tema_nome', None) if alvo is not None else None)
        jogo.msg_id = mid
        jogo.chat_id = chat_id
        jogos_ativos[user_id] = jogo
        await query.edit_message_text(
            jogo._status_jogo(),
            reply_markup=jogo.get_keyboard(),
            parse_mode="Markdown"
        )
        await query.answer()
        return

    alvo = _jogo_da_mensagem(mid, chat_id)
    if alvo is None:
        await query.answer("Esse jogo expirou. Use /jogar para um novo.", show_alert=True)
        return
    jogo = alvo
    if jogo.jogo_encerrado:
        await query.answer("O jogo já terminou. Use Jogar Novamente.")
        return

    if data == "desistir":
        if user_id != jogo.owner_id:
            await query.answer(
                f"Esse jogo é de {jogo.owner_nome}! Use /jogar para o seu.",
                show_alert=True)
            return
    teclado_repetir = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Jogar Novamente", callback_data="novo_jogo")],
        [InlineKeyboardButton("🎮 Lobby", callback_data="lobby")],
    ])

    if data == "desistir":
        res = jogo.desistir()
        jogo.finished_at = time.time()
        if jogo.modo == 'versus':
            _reg_f(user_id, _safe_nome(query.from_user.first_name), 'd')
        await query.edit_message_text(res, reply_markup=teclado_repetir, parse_mode="Markdown")

    elif data == "dica":
        if jogo.modo == 'solo' and user_id != jogo.owner_id:
            await query.answer(
                f"Esse jogo é de {jogo.owner_nome}! Use /jogar para o seu.",
                show_alert=True)
            return
        resultado_msg, sem_dicas = jogo.usar_dica(
            user_id, _safe_nome(query.from_user.first_name))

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
        letra = data.removeprefix("letra_")
        if len(letra) != 1 or letra not in jogo.letras_disponiveis:
            await query.answer("Escolha uma letra de A a Z.")
            return

        if jogo.modo == 'solo' and user_id != jogo.owner_id:
            await query.answer(
                f"Esse jogo é de {jogo.owner_nome}! Use /jogar para o seu.",
                show_alert=True)
            return

        if letra in jogo.letras_corretas or letra in jogo.letras_erradas:
            await query.answer("Você já usou essa letra!")
            return

        resultado_msg = jogo.tentar_letra(
            letra, user_id, _safe_nome(query.from_user.first_name))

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

