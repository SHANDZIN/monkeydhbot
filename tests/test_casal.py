import calendar
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import utils
from misc import casal


def _db_com_falantes(path, linhas):
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE msgs (chat_id INTEGER, user_id INTEGER, nome TEXT, dia TEXT, qtd INTEGER)")
        conn.executemany("INSERT INTO msgs VALUES (?,?,?,?,?)", linhas)
        conn.commit()
    finally:
        conn.close()


class EscolherCasalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "rotina.db")
        _db_com_falantes(self.db, [
            (-100, 1, "Ana", "2026-11-01", 3),
            (-100, 2, "Beto", "2026-11-01", 2),
            (-100, 3, "Cris", "2026-11-01", 1),
            (-100, 1, "Ana Nova", "2026-11-03", 1),
            (-200, 9, "Outro", "2026-11-01", 5),
        ])

    def test_falantes_usam_nome_mais_recente(self):
        fal = dict(casal._falantes(-100, self.db))
        self.assertEqual(len(fal), 3)
        self.assertEqual(fal[1], "Ana Nova")

    def test_escolhe_dois_distintos_do_mesmo_chat(self):
        import random
        par = casal.escolher_casal(-100, rng=random.Random(1), db_path=self.db)
        self.assertEqual(len(par), 2)
        self.assertEqual(len({p[0] for p in par}), 2)
        self.assertTrue(all(p[0] in (1, 2, 3) for p in par))

    def test_um_falante_nao_forma_casal(self):
        db2 = os.path.join(os.path.dirname(self.db), "outro.db")
        _db_com_falantes(db2, [(-300, 7, "Sozinho", "2026-11-01", 1)])
        self.assertIsNone(casal.escolher_casal(-300, db_path=db2))

    def test_chat_sem_falantes_nao_forma_casal(self):
        self.assertIsNone(casal.escolher_casal(-999, db_path=self.db))


class TextoCasalTests(unittest.TestCase):
    def test_formato_e_contagem_do_exemplo(self):
        agora = calendar.timegm((2026, 11, 5, 2, 21, 34, 0, 0, 0)) - 3 * 3600
        texto = casal.texto_casal(((10, "Felipe"), (20, "bombvex")), agora)
        self.assertIn("Casal do dia:", texto)
        self.assertIn("Felipe + bombvex = \u2764\ufe0f", texto)
        self.assertIn("Novo casal do dia poderá ser escolhido em 21 horas 38 minutos 26 segundos", texto)
        self.assertNotIn("Obs:", texto)

    def test_as_21h_exatas_a_contagem_e_zero(self):
        agora = calendar.timegm((2026, 11, 5, 0, 0, 0, 0, 0, 0)) - 3 * 3600
        texto = casal.texto_casal(((1, "A"), (2, "B")), agora)
        self.assertIn("0 horas 0 minutos 0 segundos", texto)
        self.assertNotIn("24 horas", texto)

    def test_entidades_mencionam_por_id(self):
        from telegram import MessageEntity
        texto, entidades = casal.mensagem_casal(((10, "Felipe"), (20, "bombvex")), 0)
        self.assertEqual(len(entidades), 2)
        for ent, uid, nome in ((entidades[0], 10, "Felipe"), (entidades[1], 20, "bombvex")):
            self.assertEqual(ent.type, MessageEntity.TEXT_MENTION)
            self.assertEqual(ent.user.id, uid)
            self.assertEqual(texto[ent.offset:ent.offset + ent.length], nome)

    def test_entidades_usam_unidades_utf16(self):
        texto, entidades = casal.mensagem_casal(((1, "Ana\U0001f389"), (2, "Beto")), 0)
        self.assertEqual(entidades[0].length, 5)
        self.assertEqual(entidades[1].offset, 14 + 5 + 3)
        raw = texto.encode("utf-16-le")
        for ent, nome in ((entidades[0], "Ana\U0001f389"), (entidades[1], "Beto")):
            self.assertEqual(raw[ent.offset * 2:(ent.offset + ent.length) * 2].decode("utf-16-le"), nome)


class ObterCasalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "rotina.db")
        _db_com_falantes(self.db, [
            (-100, 1, "Ana", "2026-11-01", 3),
            (-100, 2, "Beto", "2026-11-01", 2),
            (-100, 3, "Cris", "2026-11-01", 1),
        ])

    def test_segunda_chamada_no_mesmo_dia_devolve_o_mesmo_casal(self):
        import random
        par = casal.obter_casal(-100, "2026-11-04", rng=random.Random(1), db_path=self.db)
        self.assertEqual(len(par), 2)
        par2 = casal.obter_casal(-100, "2026-11-04", rng=random.Random(99), db_path=self.db)
        self.assertEqual(par, par2)

    def test_dia_diferente_grava_outro_registro(self):
        import random
        par = casal.obter_casal(-100, "2026-11-05", rng=random.Random(2), db_path=self.db)
        self.assertEqual(len(par), 2)
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM casal WHERE chat_id=? AND dia=?",
                                (-100, "2026-11-05")).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 1)

    def test_durante_restore_nao_grava_e_fora_dele_grava(self):
        import random
        self.addCleanup(utils.marcar_restore, False)
        utils.marcar_restore(True)
        self.assertIsNone(casal.obter_casal(
            -100, "2026-11-04", rng=random.Random(1), db_path=self.db))
        utils.marcar_restore(False)
        par = casal.obter_casal(-100, "2026-11-04",
                                rng=random.Random(1), db_path=self.db)
        self.assertEqual(len(par), 2)
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(
                "SELECT COUNT(*) FROM casal WHERE chat_id=? AND dia=?",
                (-100, "2026-11-04")).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 1)

    def test_sem_falantes_nao_grava_nada(self):
        self.assertIsNone(casal.obter_casal(-300, "2026-11-04", db_path=self.db))
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM casal WHERE chat_id=?", (-300,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 0)

    def test_casal_e_separado_por_grupo(self):
        import random
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("INSERT INTO msgs VALUES (-200, 9, 'Outro', '2026-11-01', 5)")
            conn.commit()
        finally:
            conn.close()
        par_a = casal.obter_casal(-100, "2026-11-04", rng=random.Random(1), db_path=self.db)
        par_b = casal.obter_casal(-200, "2026-11-04", rng=random.Random(1), db_path=self.db)
        self.assertIsNone(par_b)
        self.assertEqual(casal.obter_casal(-100, "2026-11-04", rng=random.Random(99), db_path=self.db), par_a)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("INSERT INTO msgs VALUES (-200, 8, 'Dois', '2026-11-01', 5)")
            conn.commit()
        finally:
            conn.close()
        par_b = casal.obter_casal(-200, "2026-11-04", rng=random.Random(1), db_path=self.db)
        self.assertEqual({p[0] for p in par_b}, {9, 8})
        self.assertEqual(casal.obter_casal(-100, "2026-11-04", rng=random.Random(99), db_path=self.db), par_a)


def _bot_membros(status_por_id):
    def _membro(chat_id, user_id):
        status = status_por_id.get(user_id)
        if status is None:
            raise Exception("user not found")
        return NS(status=status, is_member=(status == "restricted"))
    return NS(get_chat_member=AsyncMock(side_effect=_membro))


class MembrosAtuaisTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.falantes = [(1, "Ana"), (2, "Beto"), (3, "Cris"),
                         (4, "Duda"), (5, "Eva"), (6, "Fabio")]

    async def test_mantem_membros_e_descarta_quem_saiu(self):
        bot = _bot_membros({1: "member", 2: "left", 3: "administrator",
                            4: "kicked", 5: "creator", 6: "restricted"})
        atuais = await casal.membros_atuais(bot, -100, self.falantes)
        self.assertEqual(atuais, [(1, "Ana"), (3, "Cris"), (5, "Eva"), (6, "Fabio")])

    async def test_usuario_nao_encontrado_e_descartado(self):
        bot = _bot_membros({1: "member", 2: "member"})
        atuais = await casal.membros_atuais(bot, -100, [(1, "Ana"), (2, "Beto"), (3, "Cris")])
        self.assertEqual(atuais, [(1, "Ana"), (2, "Beto")])

    async def test_falha_em_todas_as_verificacoes_devolve_vazio(self):
        bot = _bot_membros({})
        atuais = await casal.membros_atuais(bot, -100, self.falantes)
        self.assertEqual(atuais, [])

    async def test_lista_vazia_devolve_lista_vazia(self):
        bot = _bot_membros({})
        self.assertEqual(await casal.membros_atuais(bot, -100, []), [])


class ObterCasalVerificadoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "rotina.db")
        _db_com_falantes(self.db, [
            (-100, 1, "Ana", "2026-11-01", 3),
            (-100, 2, "Beto", "2026-11-01", 2),
            (-100, 3, "Cris", "2026-11-01", 1),
        ])

    def test_sorteio_usa_apenas_falantes_verificados(self):
        import random
        par = casal.obter_casal(-100, "2026-11-04", rng=random.Random(1),
                                db_path=self.db, falantes=[(1, "Ana"), (2, "Beto")])
        self.assertEqual({p[0] for p in par}, {1, 2})
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute("SELECT user_a, user_b FROM casal WHERE chat_id=? AND dia=?",
                               (-100, "2026-11-04")).fetchone()
        finally:
            conn.close()
        self.assertEqual(set(row), {1, 2})

    def test_menos_de_dois_verificados_nao_forma_casal(self):
        self.assertIsNone(casal.obter_casal(-100, "2026-11-04", db_path=self.db,
                                            falantes=[(1, "Ana")]))
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM casal WHERE chat_id=?", (-100,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 0)


class MembrosAtuaisParaleloTests(unittest.IsolatedAsyncioTestCase):
    async def test_verifica_em_paralelo_com_semaforo_e_ordem(self):
        import asyncio
        ativos = 0
        maximo = 0
        liberar = asyncio.Event()

        async def membro(chat_id, user_id):
            nonlocal ativos, maximo
            ativos += 1
            maximo = max(maximo, ativos)
            if ativos >= 10:
                liberar.set()
            await asyncio.wait_for(liberar.wait(), 10)
            ativos -= 1
            return NS(status="member")

        bot = NS(get_chat_member=AsyncMock(side_effect=membro))
        falantes = [(i, f"U{i}") for i in range(25)]
        atuais = await casal.membros_atuais(bot, -100, falantes)
        self.assertEqual(atuais, falantes)
        self.assertEqual(maximo, 10)

    async def test_todos_sairam_devolve_vazio(self):
        bot = _bot_membros({1: "left", 2: "kicked"})
        self.assertEqual(await casal.membros_atuais(bot, -100, [(1, "Ana"), (2, "Beto")]), [])


class CasalCorrecoesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "rotina.db")
        _db_com_falantes(self.db, [
            (-100, 1, "Ana", "2026-11-01", 3),
            (-100, 2, "Beto", "2026-11-01", 2),
            (-100, 1, None, "2026-11-03", 1),
            (-100, 3, None, "2026-11-03", 1),
        ])

    async def test_restricted_sem_is_member_e_descartado(self):
        bot = _bot_membros({1: "restricted", 2: "member"})
        bot.get_chat_member.side_effect = lambda chat_id, user_id: NS(
            status="restricted" if user_id == 1 else "member", is_member=False)
        self.assertEqual(await casal.membros_atuais(bot, -100, [(1, "Ana"), (2, "Beto")]),
                         [(2, "Beto")])

    async def test_verificacao_em_lotes_limita_tasks(self):
        import asyncio
        from unittest.mock import patch
        iniciados = []
        liberar = asyncio.Event()

        async def membro(chat_id, user_id):
            iniciados.append(user_id)
            await liberar.wait()
            return NS(status="member")

        bot = NS(get_chat_member=AsyncMock(side_effect=membro))
        falantes = [(i, f"U{i}") for i in range(12)]
        with patch.object(casal, "LOTE_VERIFICACAO", 5):
            tarefa = asyncio.create_task(casal.membros_atuais(bot, -100, falantes))
            for _ in range(1000):
                if len(iniciados) >= 5:
                    break
                await asyncio.sleep(0)
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertEqual(len(iniciados), 5)
            liberar.set()
            self.assertEqual(await asyncio.wait_for(tarefa, 10), falantes)

    def test_nome_null_filtrado_e_mensagem_robusta(self):
        self.assertEqual(dict(casal._falantes(-100, self.db)), {1: "Ana", 2: "Beto", 3: None})
        par = casal.escolher_casal(-100, db_path=self.db,
                                   falantes=[(1, "Ana"), (2, None), (3, "Cris")])
        self.assertEqual({p[0] for p in par}, {1, 3})
        texto, _ = casal.mensagem_casal(((1, None), (2, "Beto")), 0)
        self.assertIn("Alguém + Beto", texto)

    def test_poda_casal_com_mais_de_180_dias(self):
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE casal (chat_id INTEGER, dia TEXT, user_a INTEGER, "
                     "nome_a TEXT, user_b INTEGER, nome_b TEXT, PRIMARY KEY (chat_id, dia))")
        conn.execute("INSERT INTO casal VALUES (-100, '2026-01-01', 1, 'Ana', 2, 'Beto')")
        conn.execute("INSERT INTO casal VALUES (-100, '2026-10-01', 1, 'Ana', 2, 'Beto')")
        conn.commit()
        conn.close()
        casal.obter_casal(-100, "2026-11-04", db_path=self.db)
        conn = sqlite3.connect(self.db)
        dias = [r[0] for r in conn.execute("SELECT dia FROM casal ORDER BY dia")]
        conn.close()
        self.assertNotIn("2026-01-01", dias)
        self.assertIn("2026-10-01", dias)

    def test_insert_or_ignore_rele_o_casal_da_corrida(self):
        from unittest.mock import patch

        def escolher_e_gravar_outro(*args, **kwargs):
            conn = sqlite3.connect(self.db)
            conn.execute("INSERT INTO casal VALUES (-100, '2026-11-04', 1, 'Ana', 2, 'Beto')")
            conn.commit()
            conn.close()
            return ((2, "Beto"), (1, "Ana"))

        with patch.object(casal, "escolher_casal", side_effect=escolher_e_gravar_outro):
            par = casal.obter_casal(-100, "2026-11-04", db_path=self.db)
        self.assertEqual(par, ((1, "Ana"), (2, "Beto")))


class CasalCorrecoes2Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "rotina.db")
        _db_com_falantes(self.db, [
            (-100, 1, "Ana", "2026-11-01", 3),
            (-100, 2, "Beto", "2026-11-01", 2),
            (-100, 3, "Cris", "2026-11-01", 1),
            (-100, 4, "Duda", "2026-11-01", 1),
        ])

    def _gravar_par(self, par):
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE IF NOT EXISTS casal (chat_id INTEGER, dia TEXT, "
                     "user_a INTEGER, nome_a TEXT, user_b INTEGER, nome_b TEXT, "
                     "PRIMARY KEY (chat_id, dia))")
        conn.execute("INSERT OR REPLACE INTO casal VALUES (-100, '2026-11-04', ?, ?, ?, ?)",
                     (par[0][0], par[0][1], par[1][0], par[1][1]))
        conn.commit()
        conn.close()

    def test_par_gravado_valido_continua_o_mesmo(self):
        import random
        self._gravar_par(((1, "Ana"), (2, "Beto")))
        par = casal.obter_casal(-100, "2026-11-04", rng=random.Random(99),
                                db_path=self.db,
                                falantes=[(1, "Ana"), (2, "Beto"), (3, "Cris")])
        self.assertEqual(par, ((1, "Ana"), (2, "Beto")))

    def test_par_gravado_com_quem_saiu_sorteia_de_novo(self):
        import random
        self._gravar_par(((1, "Ana"), (2, "Beto")))
        par = casal.obter_casal(-100, "2026-11-04", rng=random.Random(1),
                                db_path=self.db,
                                falantes=[(1, "Ana"), (3, "Cris"), (4, "Duda")])
        self.assertNotIn(2, {p[0] for p in par})
        self.assertTrue({p[0] for p in par} <= {1, 3, 4})
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute("SELECT user_a, user_b FROM casal "
                               "WHERE chat_id=-100 AND dia='2026-11-04'").fetchone()
        finally:
            conn.close()
        self.assertEqual(set(row), {p[0] for p in par})

    def test_par_gravado_invalido_sem_substituto_nao_devolve(self):
        self._gravar_par(((1, "Ana"), (2, "Beto")))
        par = casal.obter_casal(-100, "2026-11-04", db_path=self.db,
                                falantes=[(1, "Ana")])
        self.assertIsNone(par)
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM casal WHERE chat_id=-100").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 0)

    async def test_status_quebrado_conta_como_falha_de_verificacao(self):
        class MembroQuebrado:
            @property
            def status(self):
                raise RuntimeError("status")

        def membro(chat_id, user_id):
            if user_id == 1:
                return MembroQuebrado()
            return NS(status="member", is_member=False)

        bot = NS(get_chat_member=AsyncMock(side_effect=membro))
        atuais = await casal.membros_atuais(bot, -100, [(1, "Ana"), (2, "Beto")])
        self.assertEqual(atuais, [(2, "Beto")])
        bot_todo_quebrado = NS(get_chat_member=AsyncMock(
            side_effect=lambda chat_id, user_id: MembroQuebrado()))
        atuais = await casal.membros_atuais(
            bot_todo_quebrado, -100, [(1, "Ana"), (2, "Beto")])
        self.assertEqual(atuais, [])

    def test_conexoes_fecham_em_erro_de_pragma(self):
        from unittest.mock import patch

        class FakeConn:
            def __init__(self):
                self.fechada = False

            def execute(self, sql, params=None):
                raise RuntimeError("pragma")

            def close(self):
                self.fechada = True

        for func in (lambda: casal._falantes(-100, self.db),
                     lambda: casal.obter_casal(-100, "2026-11-04", db_path=self.db)):
            conn = FakeConn()
            with patch.object(casal.sqlite3, "connect", return_value=conn):
                with self.assertRaises(RuntimeError):
                    func()
            self.assertTrue(conn.fechada)
