import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent


class UpdateShTests(unittest.TestCase):
    def _ambiente(self, tmp):
        base = Path(tmp)
        (base / "oracle").mkdir()
        shutil.copy(RAIZ / "oracle" / "update.sh", base / "oracle" / "update.sh")
        (base / "requirements.txt").write_text("pacote==2\n", encoding="utf-8")
        (base / "head.txt").write_text("antes\n", encoding="utf-8")
        (base / "chamadas.log").write_text("", encoding="utf-8")
        venv_bin = base / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        fake_bin = base / "fakebin"
        fake_bin.mkdir()

        def script(caminho, corpo):
            caminho.write_text("#!/usr/bin/env bash\n" + corpo, encoding="utf-8")
            caminho.chmod(0o755)

        script(fake_bin / "git", f"""
echo "git $*" >> "{base}/chamadas.log"
case "$1" in
  status) [ -n "${{SUJO:-}}" ] && echo " M arquivo.py" ;;
  rev-parse) cat "{base}/head.txt" ;;
  pull) echo depois > "{base}/head.txt" ;;
  reset) echo antes > "{base}/head.txt" ;;
esac
""")
        script(fake_bin / "sudo", f'echo "sudo $*" >> "{base}/chamadas.log"\n')
        script(venv_bin / "python", f"""
echo "python $*" >> "{base}/chamadas.log"
[ -n "${{COMPILE_FALHA:-}}" ] && exit 1
exit 0
""")
        script(venv_bin / "pip", f"""
echo "pip $*" >> "{base}/chamadas.log"
case "$*" in
  freeze) echo "pacote==1" ;;
  *"install"*"requirements.txt"*) [ -n "${{PIP_FALHA:-}}" ] && exit 1 ;;
  *"install"*"-U"*) ;;
  *"install"*) echo "snapshot-reinstalado" >> "{base}/chamadas.log" ;;
esac
exit 0
""")
        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        return base, env

    def _rodar(self, base, env, **extra):
        env = dict(env, **extra)
        resultado = subprocess.run(
            ["bash", "oracle/update.sh"], cwd=base, env=env,
            capture_output=True, text=True, timeout=60)
        chamadas = (base / "chamadas.log").read_text(encoding="utf-8")
        return resultado, chamadas

    def test_pip_falhando_reverte_codigo_e_dependencias_sem_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, env = self._ambiente(tmp)
            resultado, chamadas = self._rodar(base, env, PIP_FALHA="1")
            self.assertEqual(resultado.returncode, 1)
            self.assertIn("git reset --hard antes", chamadas)
            self.assertIn("snapshot-reinstalado", chamadas)
            self.assertNotIn("systemctl restart", chamadas)
            self.assertEqual((base / "head.txt").read_text(encoding="utf-8").strip(), "antes")

    def test_compileall_falhando_reverte_codigo_e_dependencias_sem_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, env = self._ambiente(tmp)
            resultado, chamadas = self._rodar(base, env, COMPILE_FALHA="1")
            self.assertEqual(resultado.returncode, 1)
            self.assertIn("git reset --hard antes", chamadas)
            self.assertIn("snapshot-reinstalado", chamadas)
            self.assertNotIn("systemctl restart", chamadas)

    def test_sucesso_reinicia_sem_reverter(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, env = self._ambiente(tmp)
            resultado, chamadas = self._rodar(base, env)
            self.assertEqual(resultado.returncode, 0, resultado.stderr)
            self.assertIn("pip freeze", chamadas)
            self.assertIn("git pull --ff-only origin master", chamadas)
            self.assertIn("sudo systemctl restart bot", chamadas)
            self.assertNotIn("git reset", chamadas)
            self.assertNotIn("snapshot-reinstalado", chamadas)

    def test_arvore_suja_aborta_antes_do_pull(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, env = self._ambiente(tmp)
            resultado, chamadas = self._rodar(base, env, SUJO="1")
            self.assertEqual(resultado.returncode, 1)
            self.assertNotIn("git pull", chamadas)
            self.assertNotIn("systemctl restart", chamadas)


if __name__ == "__main__":
    unittest.main()
