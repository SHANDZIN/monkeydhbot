"""Instalação assistida da Bot API oficial para a VM Ubuntu do projeto."""
import getpass
import hashlib
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import dotenv_values, set_key

BOT_DIR = Path(__file__).resolve().parent.parent
LOCAL_URL = "http://127.0.0.1:8081"
SERVICE = "monkeydhbot-local-api.service"
MARKER = "# Managed by MonkeyDhBot oracle/local_api.py\n"


class SetupError(Exception):
    pass


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def service_property(name):
    return run("systemctl", "show", "bot.service", f"--property={name}",
               "--value", capture_output=True, text=True).stdout.strip()


def unit_quote(value):
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def preflight(bot_dir, state):
    if any(char in str(state) for char in ("\n", "\r")):
        raise SetupError("O caminho da pasta pessoal não pode conter quebras de linha.")
    if sys.platform != "linux" or not Path("/run/systemd/system").is_dir() or not shutil.which("apt-get"):
        raise SetupError("Este instalador requer Ubuntu com systemd, como a VM Oracle do projeto.")
    if os.geteuid() == 0:
        raise SetupError("Execute sem sudo: bash oracle/local-api.sh. O instalador pedirá sudo quando precisar.")
    if service_property("LoadState") != "loaded":
        raise SetupError("Instale primeiro o serviço do bot: bash oracle/install.sh")
    if (service_property("User") != pwd.getpwuid(os.getuid()).pw_name
            or Path(service_property("WorkingDirectory")).resolve() != bot_dir):
        raise SetupError("Execute na pasta e com o mesmo usuário usado na instalação do serviço bot.")
    if not (bot_dir / ".env").is_file():
        raise SetupError("Preencha primeiro o BOT_TOKEN no .env do bot.")
    unit = Path("/etc/systemd/system") / SERVICE
    if unit.exists() and not unit.read_text().startswith(MARKER):
        raise SetupError(f"O serviço {SERVICE} já existe e não foi criado por este instalador.")
    if port_open() and not (unit.exists() and service_active()):
        raise SetupError("A porta 8081 já está ocupada por outro serviço. Nenhuma migração foi feita.")
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    state.chmod(0o700)
    run("sudo", "-v")


def credentials(bot_env, saved):
    api_id = (bot_env.get("TELEGRAM_API_ID") or saved.get("TELEGRAM_API_ID") or "").strip()
    api_hash = (bot_env.get("TELEGRAM_API_HASH") or saved.get("TELEGRAM_API_HASH") or "").strip()
    if not api_id:
        api_id = input("Telegram API ID (my.telegram.org): ").strip()
    if not api_hash:
        api_hash = getpass.getpass("Telegram API hash (entrada oculta): ").strip()
    if not re.fullmatch(r"[0-9]+", api_id) or not 0 < int(api_id) <= 2147483647:
        raise SetupError("API ID inválido: use o número fornecido em my.telegram.org.")
    if not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        raise SetupError("API hash inválido: use os 32 caracteres fornecidos em my.telegram.org.")
    return api_id, api_hash


def port_open():
    try:
        with socket.create_connection(("127.0.0.1", 8081), timeout=1):
            return True
    except OSError:
        return False


def service_active():
    return subprocess.run(["systemctl", "is-active", "--quiet", SERVICE], check=False).returncode == 0


def build_server(state):
    binary = state / "install/bin/telegram-bot-api"
    if binary.is_file():
        return binary
    print("Instalando dependências e compilando o servidor oficial. A primeira vez pode demorar.", flush=True)
    run("sudo", "apt-get", "update", "-qq")
    run("sudo", "apt-get", "install", "-y", "--no-install-recommends", "build-essential",
        "cmake", "gperf", "libssl-dev", "zlib1g-dev", "git", "ca-certificates")
    source = state / "source"
    if not source.exists():
        with tempfile.TemporaryDirectory(prefix='clone-', dir=state) as temp:
            staged_source = Path(temp) / 'source'
            run("git", "clone", "--recursive", "--depth", "1",
                "https://github.com/tdlib/telegram-bot-api.git", str(staged_source))
            os.replace(staged_source, source)
    else:
        run("git", "-C", str(source), "submodule", "update", "--init", "--recursive")
    build = source / "build"
    run("cmake", "-S", str(source), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
        f"-DCMAKE_INSTALL_PREFIX={state / 'install'}")
    # Limita a memória usada pela compilação na VM; não altera os workers do bot.
    run("cmake", "--build", str(build), "--parallel", "2")
    run("cmake", "--install", str(build))
    if not binary.is_file():
        raise SetupError("A compilação não produziu o servidor. O bot não foi migrado.")
    return binary


def secure_write(path, content):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            os.chmod(temporary, 0o600)
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def install_service(state, binary, api_id, api_hash):
    secret = state / "credentials.env"
    secure_write(secret, f"TELEGRAM_API_ID={api_id}\nTELEGRAM_API_HASH={api_hash}\n")
    data = state / "data"
    data.mkdir(exist_ok=True, mode=0o700)
    user = pwd.getpwuid(os.getuid()).pw_name
    unit = MARKER + f"""[Unit]
Description=Telegram Bot API local (MonkeyDhBot)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
WorkingDirectory={str(data).replace('%', '%%')}
EnvironmentFile={str(secret).replace('%', '%%')}
ExecStart={unit_quote(binary)} --local --http-ip-address=127.0.0.1 --http-port=8081
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
"""
    staged = state / "local-api.service"
    secure_write(staged, unit)
    run("sudo", "install", "-m", "644", str(staged), f"/etc/systemd/system/{SERVICE}")
    run("sudo", "systemctl", "daemon-reload")
    run("sudo", "systemctl", "enable", SERVICE)
    run("sudo", "systemctl", "restart", SERVICE)
    for _ in range(60):
        if port_open() and service_active():
            return
        time.sleep(1)
    raise SetupError(f"O servidor local não iniciou. Consulte: sudo journalctl -u {SERVICE} -n 30")


def telegram_call(base, token, method):
    # Não imprimir URL/exceção original: a URL contém o token do bot.
    request = Request(f"{base}/bot{token}/{method}", data=b"", method="POST")
    try:
        with urlopen(request, timeout=30) as response:
            body = json.load(response)
    except HTTPError as error:
        raise SetupError(f"Telegram recusou {method} (HTTP {error.code}).") from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise SetupError(f"Não foi possível confirmar {method} com o Telegram. Confira a conexão e tente novamente.") from None
    if not isinstance(body, dict) or not body.get("ok"):
        raise SetupError(f"O Telegram não confirmou {method}.")
    return body.get("result")


def prepare_env(env_path):
    with tempfile.NamedTemporaryFile(dir=env_path.parent, delete=False) as temp:
        staged = Path(temp.name)
    try:
        staged.write_bytes(env_path.read_bytes())
        staged.chmod(0o600)
        set_key(staged, "USE_LOCAL_API", "true", quote_mode="never")
        set_key(staged, "LOCAL_API_URL", LOCAL_URL, quote_mode="never")
        return staged
    except BaseException:
        staged.unlink(missing_ok=True)
        raise


def migrate(bot_dir, state, token, already_local):
    env_path = bot_dir / ".env"
    staged = prepare_env(env_path)
    migrated = state / "cloud-logout.done"
    token_id = hashlib.sha256(token.encode()).hexdigest() + "\n"
    logged_out = migrated.is_file() and migrated.read_text() == token_id
    try:
        if not already_local and not logged_out:
            telegram_call("https://api.telegram.org", token, "getMe")
        backup = state / "bot.env.before-local-api"
        if not backup.exists():
            secure_write(backup, env_path.read_text())
        print("Servidor pronto. Configurando o bot para usar a API local...", flush=True)
        run("sudo", "systemctl", "stop", "bot.service")
        if not already_local and not logged_out:
            telegram_call("https://api.telegram.org", token, "logOut")
            secure_write(migrated, token_id)
        os.replace(staged, env_path)
        telegram_call(LOCAL_URL, token, "getMe")
        dropin = state / "local-api.conf"
        secure_write(dropin, f"[Unit]\nAfter={SERVICE}\nWants={SERVICE}\n")
        run("sudo", "install", "-d", "/etc/systemd/system/bot.service.d")
        run("sudo", "install", "-m", "644", str(dropin), "/etc/systemd/system/bot.service.d/local-api.conf")
        run("sudo", "systemctl", "daemon-reload")
        run("sudo", "systemctl", "restart", "bot.service")
        run("systemctl", "is-active", "--quiet", "bot.service")
        secure_write(state / "local-configured.bot", token_id)
        migrated.unlink(missing_ok=True)
    finally:
        staged.unlink(missing_ok=True)


def main():
    state = Path.home() / ".local/share/monkeydhbot/local-api"
    preflight(BOT_DIR, state)
    with (state / 'setup.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError('Já existe uma instalação da API local em andamento.') from None
        _configure(state)


def _configure(state):
    bot_env = dotenv_values(BOT_DIR / ".env", interpolate=False)
    token = (bot_env.get("BOT_TOKEN") or "").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SetupError("Preencha um BOT_TOKEN válido no .env antes de continuar.")
    already_local = (bot_env.get("USE_LOCAL_API") or "false").strip().lower() in ('true', '1', 'yes')
    if already_local and (bot_env.get("LOCAL_API_URL") or "http://localhost:8081").rstrip("/") not in (
            LOCAL_URL, "http://localhost:8081"):
        raise SetupError("Seu bot já aponta para outro servidor local. Esta configuração não será substituída.")
    saved = dotenv_values(state / "credentials.env", interpolate=False)
    api_id, api_hash = credentials(bot_env, saved)
    binary = build_server(state)
    install_service(state, binary, api_id, api_hash)
    configured = state / "local-configured.bot"
    token_id = hashlib.sha256(token.encode()).hexdigest() + "\n"
    # Apenas colocar USE_LOCAL_API=true antes da instalação não faz a migração.
    confirmed_local = already_local and configured.is_file() and configured.read_text() == token_id
    migrate(BOT_DIR, state, token, confirmed_local)
    print("Pronto! API local ativa; teto de envio do bot: 1900 MB.")
    print("Os dois serviços iniciam automaticamente com a VM. As próximas atualizações continuam por /atualizar.")


if __name__ == "__main__":
    try:
        main()
    except (SetupError, subprocess.CalledProcessError, OSError, EOFError, KeyboardInterrupt) as error:
        # CalledProcessError pode ter argumentos sensíveis em outros instaladores;
        # aqui só SetupError contém mensagens próprias preparadas para exibição.
        detail = str(error) if isinstance(error, SetupError) else "A instalação não foi concluída."
        print(f"\n{detail}", file=sys.stderr)
        print("Resolva a falha e execute novamente: bash oracle/local-api.sh", file=sys.stderr)
        print("Se a migração já começou, o bot pode estar parado; não volte à API pública imediatamente.", file=sys.stderr)
        sys.exit(1)
