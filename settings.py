"""Configuração compartilhada da conexão e dos limites de envio do Telegram."""
import ipaddress
import logging
import os
from urllib.parse import urlsplit, urlunsplit


logger = logging.getLogger(__name__)


def telegram_api_config():
    bruto = (os.getenv("USE_LOCAL_API") or "false").strip().lower()
    if bruto in ("true", "1", "yes", "on", "sim", "s"):
        local = True
    elif bruto in ("false", "0", "no", "off", "nao", "não", ""):
        local = False
    else:
        logger.warning("USE_LOCAL_API=%r não reconhecido; usando a API na nuvem.", bruto)
        local = False
    if not local:
        return False, "https://api.telegram.org", 48
    url = (os.getenv("LOCAL_API_URL") or "http://127.0.0.1:8081").strip().rstrip("/")
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if host != (parsed.hostname or "").lower():
            netloc = host + (f":{parsed.port}" if parsed.port else "")
            url = urlunsplit(parsed._replace(netloc=netloc))
            parsed = urlsplit(url)
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        valid = (parsed.scheme in ("http", "https") and loopback
                 and parsed.path in ("", "/")
                 and not parsed.username and not parsed.password
                 and not parsed.query and not parsed.fragment)
        port = parsed.port  # Valida portas inválidas antes de construir o cliente.
        valid = valid and port != 0
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("LOCAL_API_URL inválida: use um endereço loopback (127.0.0.1/localhost) do servidor Bot API local, sem token.")
    return True, url, 1900
