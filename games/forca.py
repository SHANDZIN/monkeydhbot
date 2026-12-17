import random
import logging
import os
import asyncio
import json
import sqlite3
import threading
import time
import uuid
from games.scores import register, leaderboard
from utils import escrita_autorizada
from games import editar_final, nao_modificada, persistencia, proteger_flood, safe_name as _safe_nome
import unicodedata
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

TTL_FORCA = 2 * 3600
logger = logging.getLogger(__name__)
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


def _pendente_forca(jogo):
    return bool(getattr(jogo, 'placar_pendente', None))


def _ocupado_forca(jogo):
    return persistencia.ocupado(
        FORCA_JOGOS_DB, f"{getattr(jogo, 'chat_id', None)}:{getattr(jogo, 'msg_id', None)}")


def _candidatos_forca():
    agora = time.time()
    toks = []
    for u, j in list(jogos_ativos.items()):
        if _ocupado_forca(j):
            continue
        base = j.finished_at or j.created_at
        if agora - base > TTL_FORCA and not (
                _pendente_forca(j)
                and agora - base <= TTL_FORCA + persistencia.PENDENTE_GRACA):
            toks.append(u)
    restantes = len(jogos_ativos) - len(toks)
    if restantes > MAX_JOGOS_FORCA:
        for u, j in list(jogos_ativos.items()):
            if restantes <= MAX_JOGOS_FORCA:
                break
            if u in toks or _ocupado_forca(j):
                continue
            if j.jogo_encerrado and not _pendente_forca(j):
                toks.append(u)
                restantes -= 1
    if restantes > MAX_JOGOS_FORCA:
        teto = MAX_JOGOS_FORCA + max(10, MAX_JOGOS_FORCA // 4)
        for u, j in list(jogos_ativos.items()):
            if restantes <= MAX_JOGOS_FORCA:
                break
            if u in toks or _ocupado_forca(j) or not _pendente_forca(j):
                continue
            base = j.finished_at or j.created_at
            if agora - base <= TTL_FORCA and restantes <= teto:
                continue
            toks.append(u)
            restantes -= 1
    return toks


def aparar_forca():
    for u in _candidatos_forca():
        jogo = jogos_ativos.get(u)
        if jogo is None:
            continue
        if _apagar_jogo_forca(u) is False:
            continue
        if jogos_ativos.get(u) is jogo and not _ocupado_forca(jogo):
            jogos_ativos.pop(u, None)


async def aparar_forca_async():
    candidatos = [(u, jogos_ativos.get(u)) for u in _candidatos_forca()]
    candidatos = [(u, j) for u, j in candidatos if j is not None]
    if not candidatos:
        return
    def _apagar_todos():
        return {u: _apagar_jogo_forca(u) is not False for u, _ in candidatos}
    apagados = await asyncio.to_thread(_apagar_todos)
    for u, jogo in candidatos:
        if apagados.get(u) and jogos_ativos.get(u) is jogo \
                and not _ocupado_forca(jogo):
            jogos_ativos.pop(u, None)


_PALAVRAS_CACHE = {}
_PALAVRAS_LOCK = threading.Lock()


def _carregar_palavras(caminho):
    st = os.stat(caminho)
    chave = (caminho, st.st_mtime_ns, st.st_size)
    with _PALAVRAS_LOCK:
        if chave in _PALAVRAS_CACHE:
            return _PALAVRAS_CACHE[chave]
        with open(caminho, 'r', encoding='utf-8') as f:
            palavras = tuple(dict.fromkeys(
                linha.strip().upper() for linha in f if linha.strip()))
        if not palavras:
            raise ValueError(f"Arquivo de palavras vazio: {caminho}")
        for antiga in [k for k in _PALAVRAS_CACHE if k[0] == caminho]:
            _PALAVRAS_CACHE.pop(antiga, None)
        _PALAVRAS_CACHE[chave] = palavras
        return palavras


class JogoDaForca:
    def __init__(self, caminho_arquivo=None, owner_id=0, owner_nome='Jogador', modo='solo', tema_nome=None):
        self.arquivo = caminho_arquivo or PALAVRAS
        self.tema_nome = tema_nome
        self.palavras = _carregar_palavras(self.arquivo)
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
        self.participantes = {}
        self.placar_pendente = []
        self.placar_registrado = False
        self.placar_chave = None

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

        if self.modo == 'versus' and uid:
            if getattr(self, 'participantes', None) is None:
                self.participantes = {}
            self.participantes[uid] = nome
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
                self.finished_at = time.time()
                if self.modo == 'versus':
                    self.placar_pendente = [[u, n, 'd']
                                            for u, n in getattr(self, 'participantes', {}).items()]
                    self.placar_registrado = False
                    self.placar_chave = uuid.uuid4().hex
                    return f"💀 **Fim de jogo!** A palavra era: {self.palavra_secreta}"
                return f"💀 **Game Over!** A palavra era: {self.palavra_secreta}"
            return f"👎 A letra {letra} não existe na palavra."

    def _encerrar_vitoria(self):
        self.jogo_encerrado = True
        self.finished_at = time.time()
        if self.modo == 'versus':
            if self.vencedor_id:
                vencedores = [(self.vencedor_id, self.vencedor_nome)]
                fechou = True
            elif self.pontos:
                maior = max(v[1] for v in self.pontos.values())
                vencedores = [(u, v[0]) for u, v in self.pontos.items()
                              if v[1] == maior]
                fechou = False
            else:
                vencedores = []
                fechou = False
            ids_v = {u for u, _ in vencedores}
            self.placar_pendente = [[u, n, 'v'] for u, n in vencedores] + [
                [u, n, 'd'] for u, n in getattr(self, 'participantes', {}).items() if u not in ids_v]
            self.placar_registrado = False
            self.placar_chave = uuid.uuid4().hex
            if vencedores:
                nomes = ', '.join(n for _, n in vencedores)
                extra = " fechou a palavra e" if fechou else ""
                return (f"🎉 **Fim!** Palavra: {self.palavra_secreta}\n"
                        f"🏆 **{nomes}**{extra} venceu a rodada!")
            return (f"💀 **Fim!** Palavra: {self.palavra_secreta}\n"
                    f"Ninguém venceu a rodada.")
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
        if self.modo == 'versus' and uid:
            if getattr(self, 'participantes', None) is None:
                self.participantes = {}
            self.participantes[uid] = nome

        if self._checar_vitoria():
            return self._encerrar_vitoria(), False
        return f"💡 Dica: a letra **{revelada}** existe na palavra!", False

    def desistir(self, uid=0, nome='Jogador'):
        self.jogo_encerrado = True
        self.finished_at = time.time()
        if self.modo == 'versus':
            if getattr(self, 'participantes', None) is None:
                self.participantes = {}
            if uid:
                self.participantes[uid] = nome
            if self.owner_id and self.owner_id not in self.participantes:
                self.participantes[self.owner_id] = self.owner_nome
            self.placar_pendente = [[u, n, 'd']
                                    for u, n in self.participantes.items()]
            self.placar_registrado = False
            self.placar_chave = uuid.uuid4().hex
        return f"🏳️ Você desistiu. A palavra era: {self.palavra_secreta}"

    def get_keyboard(self): return self._gerar_teclado()
    def is_game_over(self): return self.jogo_encerrado

FORCA_JOGOS_DB = os.path.join(BASE_FORCA, "forca_jogos.db")
_FORCA_JOGOS_LOCK = threading.RLock()
_FORCA_JOGOS_SCHEMA = set()
_FORCA_SALVOS = {}
_FORCA_GERACOES = {}
_FORCA_APAGAR_PENDENTES = set()
_COLUNAS = ("owner_id, chat_id, msg_id, palavra, corretas, erradas, dicas, encerrado, "
            "modo, tema, arquivo, owner_nome, pontos, vencedor_id, vencedor_nome, "
            "created, finished, participantes, placar_pendente, placar_registrado, "
            "placar_chave")


def _forca_jogos_db():
    conn = None
    try:
        conn = sqlite3.connect(FORCA_JOGOS_DB, timeout=15)
        conn.execute("PRAGMA busy_timeout=15000")
        if FORCA_JOGOS_DB not in _FORCA_JOGOS_SCHEMA:
            with _FORCA_JOGOS_LOCK:
                if FORCA_JOGOS_DB not in _FORCA_JOGOS_SCHEMA:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("CREATE TABLE IF NOT EXISTS jogos (owner_id INTEGER PRIMARY KEY, chat_id INTEGER, msg_id INTEGER, palavra TEXT, corretas TEXT, erradas TEXT, dicas INTEGER, encerrado INTEGER, modo TEXT, tema TEXT, arquivo TEXT, owner_nome TEXT, pontos TEXT, vencedor_id INTEGER, vencedor_nome TEXT, created REAL, finished REAL)")
                    existentes = {r[1] for r in conn.execute("PRAGMA table_info(jogos)")}
                    for coluna, tipo in (("participantes", "TEXT"),
                                         ("placar_pendente", "TEXT"),
                                         ("placar_registrado", "INTEGER"),
                                         ("placar_chave", "TEXT")):
                        if coluna not in existentes:
                            conn.execute(f"ALTER TABLE jogos ADD COLUMN {coluna} {tipo}")
                    conn.commit()
                    _FORCA_JOGOS_SCHEMA.add(FORCA_JOGOS_DB)
        return conn
    except Exception:
        if conn is not None:
            conn.close()
        raise


def _valores_forca(jogo):
    return (jogo.owner_id, jogo.chat_id, jogo.msg_id, jogo.palavra_secreta,
            "".join(sorted(jogo.letras_corretas)), "".join(sorted(jogo.letras_erradas)),
            jogo.dicas_restantes, 1 if jogo.jogo_encerrado else 0, jogo.modo,
            jogo.tema_nome, jogo.arquivo, jogo.owner_nome,
            json.dumps({str(k): v for k, v in jogo.pontos.items()}),
            jogo.vencedor_id, jogo.vencedor_nome, jogo.created_at, jogo.finished_at,
            json.dumps({str(k): v for k, v in
                        getattr(jogo, 'participantes', {}).items()}),
            json.dumps(getattr(jogo, 'placar_pendente', [])),
            1 if getattr(jogo, 'placar_registrado', False) else 0,
            getattr(jogo, 'placar_chave', None))


def _geracao_forca(owner_id):
    return _FORCA_GERACOES.get((FORCA_JOGOS_DB, owner_id), 0)


def _apagar_linha_forca(owner_id):
    conn = _forca_jogos_db()
    try:
        conn.execute("DELETE FROM jogos WHERE owner_id=?", (owner_id,))
        conn.commit()
    finally:
        conn.close()


def _tentar_pendentes_forca(exceto=None):
    for chave in list(_FORCA_APAGAR_PENDENTES):
        if chave == exceto or chave[0] != FORCA_JOGOS_DB:
            continue
        try:
            _apagar_linha_forca(chave[1])
        except Exception:
            logger.exception("Falha ao apagar jogo da forca pendente")
        else:
            _FORCA_APAGAR_PENDENTES.discard(chave)
            _FORCA_SALVOS.pop(chave, None)


def _salvar_jogo_forca(jogo, geracao=None):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Jogo da forca não salvo durante o restore")
            return False
        return _salvar_jogo_forca_autorizado(jogo, geracao)


def _salvar_jogo_forca_autorizado(jogo, geracao=None):
    try:
        if jogo is None or jogo.chat_id is None or jogo.msg_id is None:
            return False
        if geracao is None:
            geracao = _geracao_forca(jogo.owner_id)
        with _FORCA_JOGOS_LOCK:
            if _geracao_forca(jogo.owner_id) != geracao:
                return True
            _FORCA_APAGAR_PENDENTES.discard((FORCA_JOGOS_DB, jogo.owner_id))
            valores = _valores_forca(jogo)
            texto = json.dumps(valores)
            if _FORCA_SALVOS.get((FORCA_JOGOS_DB, jogo.owner_id)) == texto:
                return True
            conn = _forca_jogos_db()
            try:
                conn.execute(
                    f"INSERT OR REPLACE INTO jogos ({_COLUNAS}) "
                    f"VALUES ({','.join('?' * len(valores))})", valores)
                conn.commit()
            finally:
                conn.close()
            _FORCA_SALVOS[(FORCA_JOGOS_DB, jogo.owner_id)] = texto
        return True
    except Exception:
        logger.exception("Falha ao salvar jogo da forca")
        return False


def _apagar_jogo_forca(owner_id):
    with escrita_autorizada() as autorizado:
        if autorizado:
            return _apagar_jogo_forca_autorizado(owner_id)
    chave = (FORCA_JOGOS_DB, owner_id)
    with _FORCA_JOGOS_LOCK:
        _FORCA_GERACOES[chave] = _geracao_forca(owner_id) + 1
        _FORCA_APAGAR_PENDENTES.add(chave)
    logger.info("Apagar jogo da forca adiado durante o restore")
    return False


def _apagar_jogo_forca_autorizado(owner_id):
    chave = (FORCA_JOGOS_DB, owner_id)
    with _FORCA_JOGOS_LOCK:
        _FORCA_GERACOES[chave] = _geracao_forca(owner_id) + 1
        if len(_FORCA_GERACOES) > 2000:
            for antiga in list(_FORCA_GERACOES)[:1000]:
                if antiga != chave:
                    _FORCA_GERACOES.pop(antiga, None)
        _tentar_pendentes_forca(exceto=chave)
        erro = None
        for tentativa in range(3):
            try:
                _apagar_linha_forca(owner_id)
            except Exception as exc:
                erro = exc
                if tentativa < 2:
                    time.sleep(0.05 * (tentativa + 1))
                continue
            _FORCA_SALVOS.pop(chave, None)
            _FORCA_APAGAR_PENDENTES.discard(chave)
            return True
        _FORCA_APAGAR_PENDENTES.add(chave)
        logger.error("Falha ao apagar jogo da forca",
                     exc_info=(type(erro), erro, erro.__traceback__))
        return False


def _inteiro(valor):
    return isinstance(valor, int) and not isinstance(valor, bool)


def _instante(valor):
    return isinstance(valor, (int, float)) and not isinstance(valor, bool) and valor == valor \
        and valor not in (float('inf'), float('-inf'))


def _carregar_jogos_forca():
    with escrita_autorizada() as autorizado:
        return _carregar_jogos_forca_autorizado(autorizado)


def _carregar_jogos_forca_autorizado(autorizado=True):
    try:
        with _FORCA_JOGOS_LOCK:
            if autorizado:
                _tentar_pendentes_forca()
            conn = _forca_jogos_db()
            try:
                rows = conn.execute(f"SELECT {_COLUNAS} FROM jogos").fetchall()
                agora = time.time()
                validos = []
                remover = []
                for row in rows:
                    try:
                        (owner_id, chat_id, msg_id, palavra, corretas, erradas, dicas,
                         encerrado, modo, tema, arquivo, owner_nome, pontos,
                         vencedor_id, vencedor_nome, created, finished,
                         participantes, placar_pendente, placar_registrado,
                         placar_chave) = row
                        if not _inteiro(owner_id) or not _inteiro(chat_id) or not _inteiro(msg_id):
                            raise ValueError(owner_id)
                        if not isinstance(palavra, str) or not palavra:
                            raise ValueError(owner_id)
                        if not all(v is None or isinstance(v, str)
                                   for v in (corretas, erradas, tema, arquivo, owner_nome,
                                             vencedor_nome)):
                            raise ValueError(owner_id)
                        letras = set('ABCDEFGHIJKLMNOPQRSTUVWXYZ')
                        if not set(corretas or '') <= letras \
                                or not set(erradas or '') <= letras \
                                or set(corretas or '') & set(erradas or ''):
                            raise ValueError(owner_id)
                        if dicas is not None and (not _inteiro(dicas) or not 0 <= dicas <= 2):
                            raise ValueError(owner_id)
                        if encerrado not in (None, 0, 1):
                            raise ValueError(owner_id)
                        if modo not in (None, 'solo', 'versus'):
                            raise ValueError(owner_id)
                        if vencedor_id is not None and not _inteiro(vencedor_id):
                            raise ValueError(owner_id)
                        if not _instante(created) or (finished is not None
                                                       and not _instante(finished)):
                            raise ValueError(owner_id)
                        raw = json.loads(pontos) if pontos else {}
                        if not isinstance(raw, dict) or not all(
                                isinstance(v, list) and len(v) == 2
                                and isinstance(v[0], str) and _inteiro(v[1]) and v[1] >= 0
                                for v in raw.values()):
                            raise ValueError(owner_id)
                        pontos_ok = {int(k): v for k, v in raw.items()}
                        raw_part = json.loads(participantes) if participantes else {}
                        if not isinstance(raw_part, dict) or not all(
                                isinstance(v, str) for v in raw_part.values()):
                            raise ValueError(owner_id)
                        participantes_ok = {int(k): v for k, v in raw_part.items()}
                        pend = json.loads(placar_pendente) if placar_pendente else []
                        if not isinstance(pend, list) or not all(
                                isinstance(r, list) and len(r) == 3 and _inteiro(r[0])
                                and (r[1] is None or isinstance(r[1], str))
                                and r[2] in ('v', 'd', 'e') for r in pend):
                            raise ValueError(owner_id)
                        if placar_registrado not in (None, 0, 1):
                            raise ValueError(owner_id)
                        if placar_chave is not None \
                                and not isinstance(placar_chave, str):
                            raise ValueError(owner_id)
                        norm = unicodedata.normalize('NFD', palavra) \
                            .encode('ascii', 'ignore').decode('utf-8').upper()
                        letras_palavra = {c for c in norm if c.isalpha()}
                        if not set(corretas or '') <= letras_palavra \
                                or set(erradas or '') & letras_palavra:
                            raise ValueError(owner_id)
                        if not encerrado and (letras_palavra <= set(corretas or '')
                                              or len(set(erradas or '')) >= 6
                                              or pend):
                            raise ValueError(owner_id)
                    except Exception:
                        remover.append(row[0])
                        continue
                    base = finished if encerrado and _instante(finished) and finished else created
                    if agora - base > TTL_FORCA and not (
                            pend and agora - base
                            <= TTL_FORCA + persistencia.PENDENTE_GRACA):
                        remover.append(owner_id)
                        continue
                    jogo = JogoDaForca.__new__(JogoDaForca)
                    jogo.arquivo = arquivo
                    jogo.tema_nome = tema
                    jogo.palavras = []
                    jogo.palavra_secreta = palavra
                    jogo.letras_corretas = set(corretas or "")
                    jogo.letras_erradas = set(erradas or "")
                    jogo.tentativas_maximas = 6
                    jogo.dicas_restantes = dicas if dicas is not None else 2
                    jogo.jogo_encerrado = bool(encerrado)
                    jogo.letras_disponiveis = set('ABCDEFGHIJKLMNOPQRSTUVWXYZ')
                    jogo.owner_id = owner_id
                    jogo.owner_nome = owner_nome or 'Jogador'
                    jogo.msg_id = msg_id
                    jogo.chat_id = chat_id
                    jogo.created_at = created
                    jogo.finished_at = finished
                    jogo.modo = modo or 'solo'
                    jogo.pontos = pontos_ok
                    jogo.participantes = participantes_ok
                    jogo.placar_pendente = pend
                    jogo.placar_registrado = bool(placar_registrado)
                    jogo.placar_chave = placar_chave
                    jogo.vencedor_id = vencedor_id or 0
                    jogo.vencedor_nome = vencedor_nome or ''
                    _FORCA_SALVOS[(FORCA_JOGOS_DB, owner_id)] = json.dumps(
                        _valores_forca(jogo))
                    validos.append((owner_id, jogo))
                if autorizado:
                    for owner_id in remover:
                        conn.execute("DELETE FROM jogos WHERE owner_id=?", (owner_id,))
                        _FORCA_SALVOS.pop((FORCA_JOGOS_DB, owner_id), None)
                    if remover:
                        conn.commit()
            finally:
                conn.close()
    except Exception:
        logger.exception("Falha ao carregar jogos da forca")
        return {}
    validos.sort(key=lambda item: item[1].created_at)
    return dict(validos)


def _registrar_placar_forca_sync(jogo):
    if not getattr(jogo, 'placar_pendente', None):
        return True
    if jogo.placar_registrado and not getattr(jogo, 'placar_chave', None):
        jogo.placar_pendente = []
        return True
    if not getattr(jogo, 'placar_chave', None):
        jogo.placar_chave = uuid.uuid4().hex
    pend = [tuple(r) for r in jogo.placar_pendente]
    chave = jogo.placar_chave
    jogo.placar_registrado = True
    if _salvar_jogo_forca(jogo) is False:
        if not jogo.placar_pendente:
            return True
        jogo.placar_registrado = False
        return False
    if register(DB_FORCA, pend, chave) is False:
        if not jogo.placar_pendente:
            return True
        jogo.placar_registrado = False
        return False
    if getattr(jogo, 'placar_chave', None) == chave:
        jogo.placar_pendente = []
        jogo.placar_chave = None
    return True


def restaurar_jogos_forca():
    try:
        novos = [(uid, jogo) for uid, jogo in _carregar_jogos_forca().items()
                 if uid not in jogos_ativos]
        vagas = max(0, MAX_JOGOS_FORCA - len(jogos_ativos))
        cortados = novos[:-vagas] if vagas else novos
        pendentes = [uid for uid, jogo in cortados if _pendente_forca(jogo)]
        excesso = set(pendentes[:-MAX_JOGOS_FORCA])
        for uid, jogo in cortados:
            if _pendente_forca(jogo) and uid not in excesso:
                if _registrar_placar_forca_sync(jogo):
                    _apagar_jogo_forca(uid)
                else:
                    _salvar_jogo_forca(jogo)
                continue
            _apagar_jogo_forca(uid)
        for uid, jogo in (novos[-vagas:] if vagas else []):
            jogos_ativos[uid] = jogo
            if jogo.jogo_encerrado and jogo.placar_pendente:
                _registrar_placar_forca_sync(jogo)
                _salvar_jogo_forca(jogo)
    except Exception:
        logger.exception("Falha ao restaurar jogos da forca")


async def _registrar_placar_forca(jogo):
    if not getattr(jogo, 'placar_pendente', None):
        return None
    if jogo.placar_registrado and not getattr(jogo, 'placar_chave', None):
        jogo.placar_pendente = []
        return None
    if not getattr(jogo, 'placar_chave', None):
        jogo.placar_chave = uuid.uuid4().hex
    pend = [tuple(r) for r in jogo.placar_pendente]
    chave = jogo.placar_chave
    jogo.placar_registrado = True
    if await asyncio.to_thread(_salvar_jogo_forca, jogo) is False:
        if not jogo.placar_pendente:
            return None
        jogo.placar_registrado = False
        return '\n⚠️ Não consegui salvar o placar desta partida.'
    if await asyncio.to_thread(register, DB_FORCA, pend, chave) is False:
        if not jogo.placar_pendente:
            return None
        jogo.placar_registrado = False
        return '\n⚠️ Não consegui salvar o placar desta partida.'
    if getattr(jogo, 'placar_chave', None) == chave:
        jogo.placar_pendente = []
        jogo.placar_chave = None
    return None


jogos_ativos = {}
menus_forca = {}


def _reg_f(uid, nome, col):
    return register(DB_FORCA, [(uid, nome, col)])


def _texto_placar_f():
    rows = leaderboard(DB_FORCA)
    if rows is None:
        return '⚠️ Não consegui consultar o placar agora. Tente novamente.'
    if not rows:
        return "🏆 **Placar da Forca**\n\nVazio — jogue uma rodada!"
    linhas = ["🏆 **Placar da Forca** _(rodadas vencidas)_\n"]
    for i, (nome, v, _e, _d) in enumerate(rows, 1):
        nome = _safe_nome(nome)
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


def _aparar_menus_forca(manter=None):
    agora = time.time()
    for key in [k for k, rec in menus_forca.items()
                if k != manter and (not isinstance(rec, dict)
                                    or not _instante(rec.get('criado_em'))
                                    or agora - rec['criado_em'] > TTL_FORCA)]:
        menus_forca.pop(key, None)
    while len(menus_forca) > 200:
        antiga = next((k for k in menus_forca if k != manter), None)
        if antiga is None:
            break
        menus_forca.pop(antiga, None)


async def cmd_forca(update: Update, context: ContextTypes.DEFAULT_TYPE, query=None):
    if query is None and not update.message:
        return
    await aparar_forca_async()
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
        return False
    if ativo and _pendente_forca(ativo):
        await _registrar_placar_forca(ativo)
        await asyncio.to_thread(_salvar_jogo_forca, ativo)
        if _pendente_forca(ativo):
            if query:
                await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                                   show_alert=True)
            else:
                await update.message.reply_text(
                    "⚠️ Não consegui salvar o placar da partida anterior. Tente de novo.")
            return False
    atual = jogos_ativos.get(user_id)
    if atual is not ativo and atual is not None and not atual.jogo_encerrado:
        if query:
            await query.answer("Continue seu jogo em andamento!", show_alert=True)
        else:
            await update.message.reply_text("⚠️ Você já tem um jogo em andamento!")
        return False

    _aparar_menus_forca()
    if query:
        key = (query.message.chat.id, query.message.message_id)
        anterior = menus_forca.get(key)
        rec = {'owner': user_id, 'criado_em': time.time()}
        menus_forca[key] = rec
        _aparar_menus_forca(key)
        try:
            await query.edit_message_text(
                _texto_menu_forca(_safe_nome(user.first_name)),
                reply_markup=_teclado_menu_forca(),
                parse_mode="Markdown"
            )
        except Exception as erro:
            if nao_modificada(erro):
                await query.answer()
                return
            if menus_forca.get(key) is rec:
                if anterior is None:
                    menus_forca.pop(key, None)
                else:
                    menus_forca[key] = anterior
            raise
    else:
        m = await update.message.reply_text(
            _texto_menu_forca(_safe_nome(user.first_name)),
            reply_markup=_teclado_menu_forca(),
            parse_mode="Markdown"
        )
        key = (m.chat.id, m.message_id)
        menus_forca[key] = {'owner': user_id, 'criado_em': time.time()}
        _aparar_menus_forca(key)


def _jogo_da_mensagem(mid, chat_id):
    for j in jogos_ativos.values():
        if j.msg_id == mid and j.chat_id == chat_id:
            return j
    return None


async def _editar_final_forca(query, texto, teclado):
    return await editar_final(query, texto, teclado, texto)


async def _callback_forca_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    user_id = query.from_user.id
    data = query.data
    await aparar_forca_async()
    mid = query.message.message_id
    chat_id = query.message.chat.id

    if data == "lobby":
        alvo_lb = _jogo_da_mensagem(mid, chat_id)
        if alvo_lb is None:
            await query.answer("Esse jogo expirou. Use /jogar para um novo.", show_alert=True)
            return
        if alvo_lb is not None and not alvo_lb.jogo_encerrado:
            await query.answer("Use /jogar para abrir o lobby.")
            return
        if user_id != alvo_lb.owner_id and user_id not in getattr(
                alvo_lb, 'participantes', {}):
            await query.answer("Só os jogadores podem voltar ao lobby.", show_alert=True)
            return
        aviso = await _registrar_placar_forca(alvo_lb)
        if aviso:
            await asyncio.to_thread(_salvar_jogo_forca, alvo_lb)
        if _pendente_forca(alvo_lb):
            await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                               show_alert=True)
            return
        from lobby import voltar_lobby
        try:
            await voltar_lobby(query, user_id)
        except Exception:
            await query.answer("⚠️ Não consegui voltar ao lobby. Tente de novo.",
                               show_alert=True)
            return
        if jogos_ativos.get(alvo_lb.owner_id) is alvo_lb:
            jogos_ativos.pop(alvo_lb.owner_id, None)
            if await asyncio.to_thread(_apagar_jogo_forca, alvo_lb.owner_id) is False:
                await asyncio.to_thread(_apagar_jogo_forca, alvo_lb.owner_id)
        await query.answer()
        return

    if data in ('f_solo', 'f_vs', 'f_placar', 'f_pback', 'f_back') or data.startswith('f_tema_') or data == 'f_tback':
        key = (query.message.chat.id, mid) if query.message else None
        _aparar_menus_forca()
        rec = menus_forca.get(key) if key else None
        dono = rec.get('owner') if isinstance(rec, dict) else None
        if dono is None:
            await query.answer("Menu expirado. Use /jogar para abrir outro.", show_alert=True)
            return
        if user_id != dono:
            await query.answer("Só quem chamou pode usar este menu.", show_alert=True)
            return
        if data == 'f_tback':
            anterior = dict(rec)
            rec.pop('modo', None)
            rec['criado_em'] = time.time()
            try:
                await query.edit_message_text(
                    _texto_menu_forca(_safe_nome(query.from_user.first_name)),
                    reply_markup=_teclado_menu_forca(), parse_mode='Markdown')
            except Exception as erro:
                if nao_modificada(erro):
                    await query.answer()
                    return
                if menus_forca.get(key) is rec:
                    menus_forca[key] = anterior
                raise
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
            anterior = rec
            rec = {'owner': user_id, 'modo': 'solo' if data == 'f_solo' else 'versus',
                   'criado_em': time.time()}
            if key:
                menus_forca[key] = rec
            try:
                await query.edit_message_text(
                    f"🔠 **Forca** — modo {'solo' if data == 'f_solo' else 'versus'}\n\nEscolha o tema:",
                    reply_markup=_teclado_temas_forca(),
                    parse_mode='Markdown')
            except Exception as erro:
                if nao_modificada(erro):
                    await query.answer()
                    return
                if key and menus_forca.get(key) is rec:
                    menus_forca[key] = anterior
                raise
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
            if ativo and _pendente_forca(ativo):
                aviso = await _registrar_placar_forca(ativo)
                if aviso:
                    await asyncio.to_thread(_salvar_jogo_forca, ativo)
                if _pendente_forca(ativo):
                    await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                                       show_alert=True)
                    return
            if menus_forca.get(key) is not rec:
                await query.answer("Menu expirado. Use /jogar para abrir outro.",
                                   show_alert=True)
                return
            atual = jogos_ativos.get(user_id)
            if atual is not ativo and atual is not None \
                    and not atual.jogo_encerrado:
                await query.answer("Continue seu jogo em andamento!", show_alert=True)
                return
            modo = rec.get('modo', 'solo') if isinstance(rec, dict) else 'solo'
            await aparar_forca_async()
            if menus_forca.get(key) is not rec:
                await query.answer("Menu expirado. Use /jogar para abrir outro.",
                                   show_alert=True)
                return
            atual = jogos_ativos.get(user_id)
            if atual is not None and atual is not ativo \
                    and not atual.jogo_encerrado:
                await query.answer("Continue seu jogo em andamento!", show_alert=True)
                return
            try:
                jogo = JogoDaForca(
                    TEMAS[ch][1], owner_id=user_id,
                    owner_nome=_safe_nome(query.from_user.first_name),
                    modo=modo, tema_nome=TEMAS[ch][0])
                jogo.msg_id = mid
                jogo.chat_id = chat_id
            except Exception as e:
                await query.answer(f"❌ Erro ao carregar palavras: {e}", show_alert=True)
                return
            anterior_menu = menus_forca.get(key)
            anterior_jogo = jogos_ativos.get(user_id)
            geracao = _geracao_forca(user_id)
            menus_forca.pop(key, None)
            jogos_ativos[user_id] = jogo
            try:
                await query.edit_message_text(
                    jogo._status_jogo(),
                    reply_markup=jogo.get_keyboard(),
                    parse_mode="Markdown"
                )
            except Exception as erro:
                if not nao_modificada(erro):
                    if key not in menus_forca and anterior_menu is not None:
                        menus_forca[key] = anterior_menu
                    if jogos_ativos.get(user_id) is jogo:
                        if anterior_jogo is None:
                            jogos_ativos.pop(user_id, None)
                        else:
                            jogos_ativos[user_id] = anterior_jogo
                    raise
            if jogos_ativos.get(user_id) is jogo:
                await asyncio.to_thread(_salvar_jogo_forca, jogo, geracao)
            await query.answer(f"Tema {TEMAS[ch][0]}! Boa sorte!" if modo == 'solo' else "Tema escolhido! Todos podem chutar.")
            return
        if data == 'f_placar':
            anterior = rec.get('criado_em')
            rec['criado_em'] = time.time()
            try:
                await query.edit_message_text(
                    await asyncio.to_thread(_texto_placar_f),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("🔙 Voltar", callback_data="f_pback"),
                    ]]),
                    parse_mode='Markdown')
            except Exception as erro:
                if nao_modificada(erro):
                    await query.answer()
                    return
                if menus_forca.get(key) is rec:
                    rec['criado_em'] = anterior
                raise
            await query.answer()
            return
        if data == 'f_pback':
            anterior = rec.get('criado_em')
            rec['criado_em'] = time.time()
            try:
                await query.edit_message_text(
                    _texto_menu_forca(_safe_nome(query.from_user.first_name)),
                    reply_markup=_teclado_menu_forca(),
                    parse_mode='Markdown')
            except Exception as erro:
                if nao_modificada(erro):
                    await query.answer()
                    return
                if menus_forca.get(key) is rec:
                    rec['criado_em'] = anterior
                raise
            await query.answer()
            return
        if data == 'f_back':
            rec2 = menus_forca.get(key) if key else None
            dono2 = rec2.get('owner') if isinstance(rec2, dict) else None
            if dono2 is not None and user_id != dono2:
                await query.answer("Só quem chamou pode voltar ao lobby.", show_alert=True)
                return
        from lobby import voltar_lobby
        try:
            await voltar_lobby(query, user_id)
        except Exception:
            await query.answer("⚠️ Não consegui voltar ao lobby. Tente de novo.",
                               show_alert=True)
            return
        if menus_forca.get(key) is rec:
            menus_forca.pop(key, None)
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
        if user_id != alvo.owner_id and user_id not in getattr(alvo, 'participantes', {}):
            await query.answer(
                f"Esse jogo é de {alvo.owner_nome}! Use /jogar para o seu.",
                show_alert=True)
            return
        ativo = jogos_ativos.get(user_id)
        if ativo and not ativo.jogo_encerrado and ativo is not alvo:
            await query.answer("Continue seu jogo em andamento!", show_alert=True)
            return
        if ativo is not None and ativo is not alvo and _pendente_forca(ativo):
            aviso_ativo = await _registrar_placar_forca(ativo)
            if aviso_ativo:
                await asyncio.to_thread(_salvar_jogo_forca, ativo)
            if _pendente_forca(ativo):
                await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                                   show_alert=True)
                return
        aviso = await _registrar_placar_forca(alvo)
        if aviso:
            await asyncio.to_thread(_salvar_jogo_forca, alvo)
        if _pendente_forca(alvo):
            await query.answer("⚠️ Não consegui salvar o placar. Tente de novo.",
                               show_alert=True)
            return
        if jogos_ativos.get(alvo.owner_id) is not alvo:
            await query.answer("Esse jogo expirou. Use /jogar para um novo.",
                               show_alert=True)
            return
        atual = jogos_ativos.get(user_id)
        if atual is not ativo and atual is not alvo and atual is not None \
                and not atual.jogo_encerrado:
            await query.answer("Continue seu jogo em andamento!", show_alert=True)
            return
        try:
            jogo = JogoDaForca(alvo.arquivo,
                               owner_id=user_id,
                               owner_nome=_safe_nome(query.from_user.first_name),
                               modo=alvo.modo,
                               tema_nome=getattr(alvo, 'tema_nome', None))
        except Exception as e:
            await query.answer(f"❌ Erro ao carregar palavras: {e}", show_alert=True)
            return
        jogo.msg_id = mid
        jogo.chat_id = chat_id
        anterior_alvo = jogos_ativos.get(alvo.owner_id)
        anterior_user = jogos_ativos.get(user_id)
        geracao = _geracao_forca(user_id)
        jogos_ativos.pop(alvo.owner_id, None)
        jogos_ativos[user_id] = jogo
        try:
            await query.edit_message_text(
                jogo._status_jogo(),
                reply_markup=jogo.get_keyboard(),
                parse_mode="Markdown"
            )
        except Exception as erro:
            if not nao_modificada(erro):
                if jogos_ativos.get(user_id) is jogo:
                    if anterior_user is None:
                        jogos_ativos.pop(user_id, None)
                    else:
                        jogos_ativos[user_id] = anterior_user
                if alvo.owner_id != user_id \
                        and alvo.owner_id not in jogos_ativos \
                        and anterior_alvo is not None:
                    jogos_ativos[alvo.owner_id] = anterior_alvo
                raise
        if alvo.owner_id != user_id and alvo.owner_id not in jogos_ativos:
            if await asyncio.to_thread(_apagar_jogo_forca, alvo.owner_id) is False:
                await asyncio.to_thread(_apagar_jogo_forca, alvo.owner_id)
        if jogos_ativos.get(user_id) is jogo:
            await asyncio.to_thread(_salvar_jogo_forca, jogo, geracao)
        await query.answer()
        return

    alvo = _jogo_da_mensagem(mid, chat_id)
    if alvo is None:
        await query.answer("Esse jogo expirou. Use /jogar para um novo.", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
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

    respondido = False
    if data == "desistir":
        res = jogo.desistir(user_id, _safe_nome(query.from_user.first_name))
        if jogo.modo == 'versus':
            aviso = await _registrar_placar_forca(jogo)
            if aviso:
                res += aviso
        await asyncio.to_thread(_salvar_jogo_forca, jogo)
        respondido = await _editar_final_forca(query, res, teclado_repetir)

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

        jogo.created_at = time.time()
        if jogo.is_game_over():
            jogo.finished_at = time.time()
            aviso = await _registrar_placar_forca(jogo)
            if aviso:
                resultado_msg += aviso
            await asyncio.to_thread(_salvar_jogo_forca, jogo)
            respondido = await _editar_final_forca(query, resultado_msg, teclado_repetir)
        else:
            await asyncio.to_thread(_salvar_jogo_forca, jogo)
            try:
                await query.edit_message_text(
                    f"{resultado_msg}\n\n{jogo._status_jogo()}",
                    reply_markup=jogo.get_keyboard(),
                    parse_mode="Markdown"
                )
            except Exception as erro:
                if not nao_modificada(erro):
                    raise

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

        jogo.created_at = time.time()
        if jogo.is_game_over():
            jogo.finished_at = time.time()
            aviso = await _registrar_placar_forca(jogo)
            if aviso:
                resultado_msg += aviso
            await asyncio.to_thread(_salvar_jogo_forca, jogo)
            respondido = await _editar_final_forca(query, resultado_msg, teclado_repetir)
        else:
            await asyncio.to_thread(_salvar_jogo_forca, jogo)
            try:
                await query.edit_message_text(
                    f"{resultado_msg}\n\n{jogo._status_jogo()}",
                    reply_markup=jogo.get_keyboard(),
                    parse_mode="Markdown"
                )
            except Exception as erro:
                if not nao_modificada(erro):
                    raise
    if not respondido:
        await query.answer()



@proteger_flood
async def callback_forca(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data or not query.message:
        await _callback_forca_impl(update, context)
        return
    chave = f"{query.message.chat.id}:{query.message.message_id}"
    async with persistencia.travar(FORCA_JOGOS_DB, chave):
        await _callback_forca_impl(update, context)
