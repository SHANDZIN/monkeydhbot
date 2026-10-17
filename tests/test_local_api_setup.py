"""Valida a instalação/migração sem instalar pacotes nem chamar o Telegram."""
import hashlib
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import uuid
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from dotenv import dotenv_values
from oracle import local_api as setup


class LocalApiSetupTests(unittest.TestCase):
    def test_credentials_can_come_from_env_without_prompting_or_printing_hash(self):
        with patch("builtins.input") as prompt, patch.object(setup.getpass, "getpass") as hidden:
            values = setup.credentials({"TELEGRAM_API_ID": "1234", "TELEGRAM_API_HASH": "a" * 32}, {})
        self.assertEqual(values, ("1234", "a" * 32))
        prompt.assert_not_called()
        hidden.assert_not_called()

    def test_saved_credentials_and_hidden_prompt(self):
        with patch("builtins.input") as prompt, patch.object(setup.getpass, "getpass", return_value="b" * 32) as hidden:
            values = setup.credentials({}, {"TELEGRAM_API_ID": "1234"})
        self.assertEqual(values, ("1234", "b" * 32))
        prompt.assert_not_called()
        hidden.assert_called_once()
        for api_id, api_hash in (("0", "a" * 32), ("2147483648", "a" * 32), ("12", "bad")):
            with self.assertRaises(setup.SetupError):
                setup.credentials({"TELEGRAM_API_ID": api_id, "TELEGRAM_API_HASH": api_hash}, {})

    def test_env_is_prepared_without_changing_original_or_unrelated_config(self):
        with tempfile.TemporaryDirectory() as td:
            env = Path(td, ".env")
            original = "# configuração\nBOT_TOKEN=123:secret\nOTHER='text with spaces'\nUSE_LOCAL_API=false\n"
            env.write_text(original)
            staged = setup.prepare_env(env)
            try:
                self.assertEqual(env.read_text(), original)
                config = dotenv_values(staged)
                self.assertEqual(config["BOT_TOKEN"], "123:secret")
                self.assertEqual(config["OTHER"], "text with spaces")
                self.assertEqual(config["USE_LOCAL_API"], "true")
                self.assertEqual(config["LOCAL_API_URL"], setup.LOCAL_URL)
                self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
            finally:
                staged.unlink()

    def test_service_binds_only_loopback_and_keeps_credentials_out_of_command(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            commands = []
            with patch.object(setup, "run", side_effect=lambda *args: commands.append(args)), \
                    patch.object(setup, "port_open", return_value=True), \
                    patch.object(setup, "service_active", return_value=True):
                setup.install_service(state, state / "install/bin/telegram-bot-api", "123", "b" * 32)
            unit = (state / "local-api.service").read_text()
            self.assertIn("--local --http-ip-address=127.0.0.1 --http-port=8081", unit)
            self.assertNotIn("b" * 32, unit)
            self.assertNotIn("b" * 32, repr(commands))
            secret = state / "credentials.env"
            self.assertIn(f'EnvironmentFile={secret}\n', unit)
            self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
            self.assertEqual(dotenv_values(secret)["TELEGRAM_API_HASH"], "b" * 32)

    def test_cloud_migration_checks_token_then_stops_logs_out_and_switches(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            state.mkdir()
            env = root / ".env"
            original = "BOT_TOKEN=123:secret\nUSE_LOCAL_API=false\nOTHER=keep\n"
            env.write_text(original)
            events = []
            def call(base, token, method):
                events.append((base, method))
                if method == "logOut":
                    self.assertIn(("sudo", "systemctl", "stop", "bot.service"), events)
                    self.assertEqual(env.read_text(), original)
                if base == setup.LOCAL_URL:
                    self.assertEqual(dotenv_values(env)["USE_LOCAL_API"], "true")
            with patch.object(setup, "run", side_effect=lambda *args: events.append(args)), \
                    patch.object(setup, "telegram_call", side_effect=call):
                setup.migrate(root, state, "123:secret", already_local=False)
            self.assertEqual(events[0], ("https://api.telegram.org", "getMe"))
            self.assertLess(events.index(("https://api.telegram.org", "logOut")),
                            events.index((setup.LOCAL_URL, "getMe")))
            self.assertEqual((state / "bot.env.before-local-api").read_text(), original)
            self.assertEqual(dotenv_values(env)["OTHER"], "keep")
            self.assertFalse((state / "cloud-logout.done").exists())

    def test_failed_local_auth_leaves_recoverable_configuration_without_cloud_restart(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            state.mkdir()
            (root / ".env").write_text("BOT_TOKEN=123:secret\nUSE_LOCAL_API=false\n")
            def call(base, token, method):
                if base == setup.LOCAL_URL:
                    raise setup.SetupError("local indisponível")
            with patch.object(setup, "run") as run, patch.object(setup, "telegram_call", side_effect=call):
                with self.assertRaises(setup.SetupError):
                    setup.migrate(root, state, "123:secret", already_local=False)
            self.assertEqual(dotenv_values(root / ".env")["USE_LOCAL_API"], "true")
            self.assertTrue((state / "cloud-logout.done").exists())
            self.assertNotIn(("sudo", "systemctl", "restart", "bot.service"), [c.args for c in run.call_args_list])
            with patch.object(setup, "run"), patch.object(setup, "telegram_call") as api:
                setup.migrate(root, state, "123:secret", already_local=True)
            api.assert_called_once_with(setup.LOCAL_URL, "123:secret", "getMe")
            self.assertFalse((state / "cloud-logout.done").exists())

    def test_pending_migration_is_tied_to_the_same_bot_token(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            state.mkdir()
            (root / ".env").write_text("BOT_TOKEN=123:secret\nUSE_LOCAL_API=false\n")
            (state / "cloud-logout.done").write_text(hashlib.sha256(b"123:secret").hexdigest() + "\n")
            with patch.object(setup, "run"), patch.object(setup, "telegram_call") as api:
                setup.migrate(root, state, "123:secret", already_local=False)
            api.assert_called_once_with(setup.LOCAL_URL, "123:secret", "getMe")

    def test_public_api_failure_does_not_change_env_or_stop_the_running_bot(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            state.mkdir()
            original = "BOT_TOKEN=123:secret\n"
            (root / ".env").write_text(original)
            with patch.object(setup, "run") as run, \
                    patch.object(setup, "telegram_call", side_effect=setup.SetupError("offline")):
                with self.assertRaises(setup.SetupError):
                    setup.migrate(root, state, "123:secret", already_local=False)
            run.assert_not_called()
            self.assertEqual((root / ".env").read_text(), original)
            self.assertEqual(sorted(p.name for p in root.iterdir()), [".env", "state"])

    def test_api_errors_never_include_bot_token(self):
        secret_url = "https://api.telegram.org/bot123:secret/getMe"
        for error in (HTTPError(secret_url, 401, "Unauthorized", {}, None), URLError(secret_url)):
            with patch.object(setup, "urlopen", side_effect=error):
                with self.assertRaises(setup.SetupError) as caught:
                    setup.telegram_call("https://api.telegram.org", "123:secret", "getMe")
            self.assertNotIn("secret", str(caught.exception))
            if isinstance(error, HTTPError):
                error.close()
        response = Mock()
        response.__enter__ = Mock(return_value=io.BytesIO(b'{"ok":true,"result":{"id":123}}'))
        response.__exit__ = Mock(return_value=False)
        with patch.object(setup, "urlopen", return_value=response):
            self.assertEqual(setup.telegram_call(setup.LOCAL_URL, "123:secret", "getMe"), {"id": 123})

    def test_build_failure_cannot_start_migration(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / '.local/share/monkeydhbot/local-api').mkdir(parents=True)
            (root / ".env").write_text("BOT_TOKEN=123:secret\nTELEGRAM_API_ID=123\nTELEGRAM_API_HASH=" + "a" * 32)
            with patch.object(setup, "BOT_DIR", root), patch.object(setup.Path, "home", return_value=root), \
                    patch.object(setup, "preflight"), patch.object(setup, "build_server", side_effect=setup.SetupError("build")), \
                    patch.object(setup, "install_service") as install, patch.object(setup, "migrate") as migrate:
                with self.assertRaises(setup.SetupError):
                    setup.main()
            install.assert_not_called()
            migrate.assert_not_called()

    def test_preset_local_flag_does_not_skip_the_first_cloud_migration(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / ".local/share/monkeydhbot/local-api"
            state.mkdir(parents=True)
            (root / ".env").write_text("BOT_TOKEN=123:secret\nUSE_LOCAL_API=true\n"
                                      "TELEGRAM_API_ID=123\nTELEGRAM_API_HASH=" + "a" * 32)
            with patch.object(setup, "BOT_DIR", root), patch.object(setup.Path, "home", return_value=root), \
                    patch.object(setup, "preflight"), patch.object(setup, "build_server"), \
                    patch.object(setup, "install_service"), patch.object(setup, "migrate") as migrate:
                setup.main()
                self.assertFalse(migrate.call_args.args[3])
                (state / "local-configured.bot").write_text(hashlib.sha256(b"123:secret").hexdigest() + "\n")
                setup.main()
                self.assertTrue(migrate.call_args.args[3])

    def test_unit_paths_escape_percent_quotes_and_backslashes(self):
        self.assertEqual(setup.unit_quote('/home/user/a % "b"'), '"/home/user/a %% \\"b\\""')

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze indisponível")
    def test_generated_service_passes_real_systemd_validation(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "pasta com espaço e %"
            state.mkdir()
            with patch.object(setup, "run"), patch.object(setup, "port_open", return_value=True), \
                    patch.object(setup, "service_active", return_value=True):
                setup.install_service(state, Path("/usr/bin/true"), "123", "a" * 32)
            result = subprocess.run(["systemd-analyze", "verify", str(state / "local-api.service")],
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('not absolute', result.stderr)
            self.assertNotIn('ignoring', result.stderr.lower())

    @unittest.skipUnless(shutil.which('systemd-run'), 'systemd-run indisponível')
    def test_real_systemd_loads_credentials_from_generated_environment_file(self):
        manager = subprocess.run(['systemctl', '--user', 'is-system-running'],
                                 capture_output=True, text=True, check=False, timeout=5)
        if manager.stdout.strip() not in ('running', 'degraded', 'starting'):
            self.skipTest('systemd do usuário indisponível')
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / 'pasta com espaço'
            state.mkdir()
            with patch.object(setup, 'run'), patch.object(setup, 'port_open', return_value=True), \
                    patch.object(setup, 'service_active', return_value=True):
                setup.install_service(state, Path('/usr/bin/true'), '12345', 'a' * 32)
            unit = (state / 'local-api.service').read_text()
            environment_line = next(line for line in unit.splitlines() if line.startswith('EnvironmentFile='))
            # Serviço transitório do usuário: não instala nem modifica serviços do bot.
            code = ("import os; assert os.getenv('TELEGRAM_API_ID') == '12345'; "
                    "assert os.getenv('TELEGRAM_API_HASH') == 'a' * 32")
            result = subprocess.run([
                'systemd-run', '--user', '--wait', '--pipe', '--collect', '--quiet',
                '--unit=monkeydhbot-env-test-' + uuid.uuid4().hex,
                '--property=' + environment_line, '/usr/bin/python3', '-c', code],
                capture_output=True, text=True, check=False, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
