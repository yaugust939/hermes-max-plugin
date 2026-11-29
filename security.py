"""Правила безопасности плагина MAX: кому можно отдавать токен и куда можно ходить.

Отдельный модуль без зависимостей от Hermes и aiohttp — чтобы правила
проверялись юнит-тестами на любой машине и не тонули в адаптере.

1. `host_allows_token` — бот-токен уходит только на домены MAX. URL картинки
   или документа может прийти из ответа модели, поэтому произвольный хост
   не должен получать `Authorization`.
2. `validate_remote_url` — SSRF-заграждение: только http/https, только
   публичные адреса (private / loopback / link-local / reserved / multicast
   блокируются, включая literal-IP и результат DNS).
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

# Домены MAX и его CDN, которым допустимо отправлять заголовок Authorization.
MAX_TOKEN_HOSTS = (
    "platform-api2.max.ru",
    "platform-api.max.ru",
    "max.ru",
    "oneme.ru",
    "okcdn.ru",
)

# Потолок на скачиваемое вложение, байт.
MAX_DOWNLOAD_LIMIT = 100 * 1024 * 1024
DOWNLOAD_CHUNK = 64 * 1024


def host_allows_token(host: str) -> bool:
    """True, если хост принадлежит MAX и может получить бот-токен."""
    host = (host or "").lower().strip(".")
    if not host:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in MAX_TOKEN_HOSTS)


def _blocked(ip: ipaddress._BaseAddress) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def validate_remote_url(url: str) -> str:
    """Проверка внешнего URL перед скачиванием.

    Возвращает причину отказа или пустую строку, если URL допустим.
    """
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return "некорректный URL"
    if parts.scheme not in ("http", "https"):
        return f"схема {parts.scheme!r} запрещена"
    host = (parts.hostname or "").strip()
    if not host:
        return "в URL нет хоста"

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return f"адрес {host} заблокирован" if _blocked(literal) else ""

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        return f"DNS не разрешился: {exc}"
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if _blocked(addr):
            return f"адрес {addr} заблокирован"
    return ""
