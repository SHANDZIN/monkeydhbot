"""Jogos inline do bot: forca, velha e damas."""
import re


def safe_name(value, default='Jogador'):
    """Nome curto para Markdown, sem escapes soltos ou linhas injetadas."""
    value = re.sub(r'[*_`\[\]\\]', '', value or '')
    return re.sub(r'\s+', ' ', value).strip()[:30] or default
