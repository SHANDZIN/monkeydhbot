"""Configuração compartilhada da conexão e dos limites de envio do Telegram."""
import os
from urllib.parse import urlsplit


def telegram_api_config():
    local = (os.getenv("USE_LOCAL_API") or "false").strip().lower() in ("true", "1", "yes")
    if not local:
        return False, "https://api.telegram.org", 48
    url = (os.getenv("LOCAL_API_URL") or "http://127.0.0.1:8081").strip().rstrip("/")
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme in ("http", "https") and parsed.hostname
                 and not parsed.username and not parsed.password
                 and not parsed.query and not parsed.fragment)
        port = parsed.port  # Valida portas inválidas antes de construir o cliente.
        valid = valid and port != 0
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("LOCAL_API_URL inválida: use o endereço HTTP/HTTPS do servidor Bot API, sem token.")
    return True, url, 1900
