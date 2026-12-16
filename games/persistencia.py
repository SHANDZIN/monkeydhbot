import asyncio
import json
import logging
import math
import sqlite3
import threading
import time
from contextlib import asynccontextmanager

from utils import escrita_autorizada

logger = logging.getLogger(__name__)
_LOCK = threading.RLock()
_SCHEMA = set()
_SALVOS = {}
_GERACOES = {}
_APAGAR_PENDENTES = set()
_TOKEN_LOCKS = {}
PENDENTE_GRACA = 7 * 24 * 3600
MAX_POR_USUARIO = 5


def _db(path):
    conn = None
    try:
        conn = sqlite3.connect(path, timeout=15)
        conn.execute("PRAGMA busy_timeout=15000")
        if path not in _SCHEMA:
            with _LOCK:
                if path not in _SCHEMA:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("CREATE TABLE IF NOT EXISTS jogos (tok TEXT PRIMARY KEY, estado TEXT, ts REAL)")
                    conn.commit()
                    _SCHEMA.add(path)
        return conn
    except Exception:
        if conn is not None:
            conn.close()
        raise


def para_json(valor):
    if isinstance(valor, set):
        return {"__set__": [para_json(v) for v in sorted(valor, key=repr)]}
    if isinstance(valor, dict):
        return {k: para_json(v) for k, v in valor.items()
                if v is None or isinstance(v, (str, int, float, bool, dict, list, tuple, set))}
    if isinstance(valor, (list, tuple)):
        return [para_json(v) for v in valor]
    if valor is None or isinstance(valor, (str, int, float, bool)):
        return valor
    return None


def de_json(valor):
    if isinstance(valor, dict):
        if set(valor.keys()) == {"__set__"}:
            return {de_json(v) for v in valor["__set__"]}
        return {k: de_json(v) for k, v in valor.items()}
    if isinstance(valor, list):
        return [de_json(v) for v in valor]
    return valor


def geracao(path, tok):
    return _GERACOES.get((path, tok), 0)


def _apagar_linha(path, tok):
    conn = _db(path)
    try:
        conn.execute("DELETE FROM jogos WHERE tok=?", (tok,))
        conn.commit()
    finally:
        conn.close()


def _tentar_pendentes(exceto=None):
    for path, tok in list(_APAGAR_PENDENTES):
        if (path, tok) == exceto:
            continue
        try:
            _apagar_linha(path, tok)
        except Exception:
            logger.exception("Falha ao apagar jogo persistido pendente | tok=%s", tok)
        else:
            _APAGAR_PENDENTES.discard((path, tok))
            _SALVOS.pop((path, tok), None)


def salvar(path, tok, g, geracao_esperada=None):
    with escrita_autorizada() as autorizado:
        if not autorizado:
            logger.info("Jogo persistido não salvo durante o restore | tok=%s", tok)
            return False
        return _salvar(path, tok, g, geracao_esperada)


def _salvar(path, tok, g, geracao_esperada=None):
    chave = (path, tok)
    if geracao_esperada is None:
        geracao_esperada = geracao(path, tok)
    try:
        with _LOCK:
            if geracao(path, tok) != geracao_esperada:
                return True
            _APAGAR_PENDENTES.discard(chave)
            texto = json.dumps(para_json(g), sort_keys=True)
            if _SALVOS.get(chave) == texto:
                return True
            conn = _db(path)
            try:
                conn.execute("INSERT OR REPLACE INTO jogos (tok, estado, ts) VALUES (?,?,?)",
                             (tok, texto, time.time()))
                conn.commit()
            finally:
                conn.close()
            _SALVOS[chave] = texto
        return True
    except Exception:
        logger.exception("Falha ao salvar jogo persistido | tok=%s", tok)
        return False


def apagar(path, tok):
    with escrita_autorizada() as autorizado:
        if autorizado:
            return _apagar(path, tok)
    chave = (path, tok)
    with _LOCK:
        _GERACOES[chave] = geracao(path, tok) + 1
        _APAGAR_PENDENTES.add(chave)
    logger.info("Apagar jogo persistido adiado durante o restore | tok=%s", tok)
    return False


def _apagar(path, tok):
    chave = (path, tok)
    with _LOCK:
        _GERACOES[chave] = geracao(path, tok) + 1
        if len(_GERACOES) > 2000:
            for antiga in list(_GERACOES)[:1000]:
                if antiga != chave:
                    _GERACOES.pop(antiga, None)
        _tentar_pendentes(exceto=chave)
        erro = None
        for tentativa in range(3):
            try:
                _apagar_linha(path, tok)
            except Exception as exc:
                erro = exc
                if tentativa < 2:
                    time.sleep(0.05 * (tentativa + 1))
                continue
            _SALVOS.pop(chave, None)
            _APAGAR_PENDENTES.discard(chave)
            return True
        _APAGAR_PENDENTES.add(chave)
        logger.error("Falha ao apagar jogo persistido | tok=%s", tok,
                     exc_info=(type(erro), erro, erro.__traceback__))
        return False


def tokens(path):
    conhecidos = {tok for (p, tok) in _SALVOS if p == path}
    try:
        with _LOCK:
            conn = _db(path)
            try:
                conhecidos.update(row[0] for row in conn.execute("SELECT tok FROM jogos"))
            finally:
                conn.close()
    except Exception:
        logger.exception("Falha ao consultar tokens persistidos")
    return conhecidos


@asynccontextmanager
async def travar(path, tok):
    chave = (path, tok)
    entrada = _TOKEN_LOCKS.get(chave)
    if entrada is None:
        entrada = [asyncio.Lock(), 0]
        _TOKEN_LOCKS[chave] = entrada
    entrada[1] += 1
    try:
        async with entrada[0]:
            yield
    finally:
        entrada[1] -= 1
        if entrada[1] <= 0 and _TOKEN_LOCKS.get(chave) is entrada:
            _TOKEN_LOCKS.pop(chave, None)


def _numero(valor):
    return isinstance(valor, (int, float)) and not isinstance(valor, bool) \
        and math.isfinite(valor)


def inteiro(valor):
    return isinstance(valor, int) and not isinstance(valor, bool)


def texto(valor):
    return isinstance(valor, str)


def _pendente(g):
    return isinstance(g, dict) and bool(g.get('placar_pendente'))


def ocupado(path, tok):
    entrada = _TOKEN_LOCKS.get((path, tok))
    return bool(entrada and entrada[1] > 0)


def _candidatos_aparar(jogos, limite, ttl, ocupado=None):
    agora = time.time()
    toks = []
    for tok, g in list(jogos.items()):
        if ocupado is not None and ocupado(tok):
            continue
        if not isinstance(g, dict) or not _numero(g.get('criado_em')) \
                or agora - g['criado_em'] > ttl:
            if _pendente(g) and _numero(g.get('criado_em')) \
                    and agora - g['criado_em'] <= ttl + PENDENTE_GRACA:
                continue
            toks.append(tok)
    restantes = len(jogos) - len(toks)
    if restantes > limite:
        for tok, g in list(jogos.items()):
            if restantes <= limite:
                break
            if tok in toks or (ocupado is not None and ocupado(tok)):
                continue
            if _pendente(g) or (isinstance(g, dict) and g.get('status') == 'playing'):
                continue
            toks.append(tok)
            restantes -= 1
    if restantes > limite:
        teto = limite + max(10, limite // 4)
        for tok, g in list(jogos.items()):
            if restantes <= limite:
                break
            if tok in toks or (ocupado is not None and ocupado(tok)):
                continue
            if not _pendente(g):
                continue
            vencido = not _numero(g.get('criado_em')) \
                or agora - g['criado_em'] > ttl
            if not vencido and restantes <= teto:
                continue
            toks.append(tok)
            restantes -= 1
    return toks


def aparar(jogos, limite, ttl, apagar, ao_remover=None, ocupado=None):
    for tok in _candidatos_aparar(jogos, limite, ttl, ocupado):
        g = jogos.get(tok)
        if g is None and tok not in jogos:
            continue
        if apagar(tok) is False:
            continue
        if jogos.get(tok) is g:
            jogos.pop(tok, None)
            if ao_remover is not None and isinstance(g, dict):
                ao_remover(g)


async def aparar_async(jogos, limite, ttl, apagar, ao_remover=None, ocupado=None):
    candidatos = [(tok, jogos.get(tok))
                  for tok in _candidatos_aparar(jogos, limite, ttl, ocupado)]
    if not candidatos:
        return
    def _apagar_todos():
        return {tok: apagar(tok) is not False for tok, _ in candidatos}
    apagados = await asyncio.to_thread(_apagar_todos)
    for tok, g in candidatos:
        if not apagados.get(tok):
            continue
        if jogos.get(tok) is not g:
            continue
        if ocupado is not None and ocupado(tok):
            continue
        jogos.pop(tok, None)
        if ao_remover is not None and isinstance(g, dict):
            ao_remover(g)


async def preparar_criacao(jogos, limite, path, dono, uid, apagar,
                           ao_remover=None):
    proprios = [tok for tok, g in jogos.items()
                if isinstance(g, dict) and dono(g) == uid
                and g.get('status') != 'over']
    necessario_proprio = max(len(proprios) - MAX_POR_USUARIO + 1, 0)
    necessario_global = max(len(jogos) - limite + 1, 0)
    evictaveis_proprios = [tok for tok in proprios
                           if jogos[tok].get('status') in ('menu', 'lobby')
                           and not ocupado(path, tok)]
    if necessario_proprio > len(evictaveis_proprios):
        return False
    alvos_toks = evictaveis_proprios[:max(necessario_proprio, necessario_global)]
    if len(alvos_toks) < necessario_global:
        for tok, g in jogos.items():
            if len(alvos_toks) >= necessario_global:
                break
            if tok in alvos_toks or not isinstance(g, dict):
                continue
            if g.get('status') == 'playing' or _pendente(g) or ocupado(path, tok):
                continue
            alvos_toks.append(tok)
    if len(alvos_toks) < necessario_global:
        return False
    alvos = [(tok, jogos[tok]) for tok in alvos_toks]
    if alvos:
        def _apagar_todos():
            return {tok: apagar(tok) is not False for tok, _ in alvos}
        apagados = await asyncio.to_thread(_apagar_todos)
        for tok, g in alvos:
            if apagados.get(tok) and jogos.get(tok) is g \
                    and not ocupado(path, tok):
                jogos.pop(tok, None)
                if ao_remover is not None:
                    ao_remover(g)
    proprios = [tok for tok, g in jogos.items()
                if isinstance(g, dict) and dono(g) == uid
                and g.get('status') != 'over']
    return len(proprios) < MAX_POR_USUARIO and len(jogos) < limite


def carregar(path, ttl, validar=None):
    with escrita_autorizada() as autorizado:
        return _carregar(path, ttl, validar, autorizado)


def _carregar(path, ttl, validar=None, autorizado=True):
    try:
        with _LOCK:
            if autorizado:
                _tentar_pendentes()
            conn = _db(path)
            try:
                rows = conn.execute("SELECT tok, estado FROM jogos").fetchall()
                agora = time.time()
                validos = []
                remover = []
                for tok, estado in rows:
                    try:
                        if not isinstance(tok, str) or not tok:
                            raise ValueError(tok)
                        g = de_json(json.loads(estado))
                        if not isinstance(g, dict) or not _numero(g.get('criado_em')):
                            raise ValueError(tok)
                        if g.get('status') not in (None, 'menu', 'lobby', 'playing', 'over'):
                            raise ValueError(tok)
                        if validar is not None and not validar(g):
                            raise ValueError(tok)
                    except Exception:
                        remover.append(tok)
                        continue
                    if agora - g['criado_em'] > ttl and not (
                            _pendente(g)
                            and agora - g['criado_em'] <= ttl + PENDENTE_GRACA):
                        remover.append(tok)
                        continue
                    validos.append((tok, g))
                if autorizado:
                    for tok in remover:
                        conn.execute("DELETE FROM jogos WHERE tok=?", (tok,))
                        _SALVOS.pop((path, tok), None)
                    if remover:
                        conn.commit()
                for tok, g in validos:
                    _SALVOS[(path, tok)] = json.dumps(para_json(g), sort_keys=True)
            finally:
                conn.close()
    except Exception:
        logger.exception("Falha ao carregar jogos persistidos")
        return {}
    validos.sort(key=lambda item: item[1]['criado_em'])
    return dict(validos)


def restaurar(path, ttl, destino, limite=None, validar=None):
    try:
        novos = [(tok, g) for tok, g in carregar(path, ttl, validar).items()
                 if tok not in destino]
        if limite is not None:
            vagas = max(0, limite - len(destino))
            cortados = novos[:-vagas] if vagas else novos
            novos = novos[-vagas:] if vagas else []
            pendentes = [tok for tok, g in cortados if _pendente(g)]
            excesso = set(pendentes[:-limite]) if limite else set(pendentes)
            for tok, g in cortados:
                if not _pendente(g) or tok in excesso:
                    apagar(path, tok)
        for tok, g in novos:
            destino[tok] = g
        return [tok for tok, _ in novos]
    except Exception:
        logger.exception("Falha ao restaurar jogos persistidos")
        return []
