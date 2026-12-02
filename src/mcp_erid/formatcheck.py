"""Проверка формата токена erid. В реестр не ходит."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

_ERID_LABEL = re.compile(r"^erid:\s*", re.IGNORECASE)
_ERID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
SOURCE = "проверка формата токена erid (не реестр ЕРИР)"


def validate_erid_format(erid: str) -> tuple[bool, str | None]:
    token = erid.strip()
    if not token:
        return False, "Пустой токен erid."
    if len(token) < 8 or len(token) > 64:
        return False, "Длина erid должна быть от 8 до 64 символов."
    if not _ERID_RE.match(token):
        return False, (
            "Допустимы латиница, цифры, дефис и подчёркивание; "
            "первый символ — буква или цифра."
        )
    return True, None


def _link_token(value: str) -> tuple[str, str | None]:
    invalid_url = "Вставьте полную рекламную ссылку HTTP или HTTPS либо сам токен erid."
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return "", invalid_url
    try:
        url = urlparse(value)
        if url.scheme not in {"http", "https"} or not url.hostname:
            return "", invalid_url
    except ValueError:
        return "", invalid_url

    values = parse_qs(url.query, keep_blank_values=True).get("erid", [])
    if not values:
        return "", "В параметрах ссылки до знака # нет erid. Вставьте ссылку с erid или сам токен."
    if any(not token.strip() for token in values):
        return "", "В ссылке есть пустой параметр erid. Вставьте сам токен или исправьте ссылку."
    if len(set(values)) != 1:
        return "", "В ссылке несколько разных значений erid. Уточните, какой токен проверить."
    token = values[0]
    if token != token.strip():
        return "", "Значение erid в ссылке содержит пробелы по краям. Вставьте сам токен."
    return token, None


def format_result(erid: str) -> dict:
    token = _ERID_LABEL.sub("", erid.strip(), count=1)
    is_link = token.lower().startswith(("http:", "https:")) or any(
        mark in token for mark in ("/", "?", "#")
    )
    reason = None
    if is_link:
        token, reason = _link_token(token)
    valid = False
    if reason is None:
        valid, reason = validate_erid_format(token)
    return {
        "ready": True,
        "valid_format": valid,
        "found": "unknown",
        "erid": token if valid or not is_link else "",
        "source": SOURCE,
        "access": {"erir_lookup": "restricted"},
        "message_ru": (
            "Формат токена erid соответствует ожидаемому шаблону. "
            "Это не проверка регистрации в ЕРИР: полная база закрыта. "
            "Поиск в кабинете вашего ОРД — тул lookup_erid и ключ оператора."
            if valid
            else f"Формат erid не прошёл проверку: {reason}"
        ),
        "format_hint_ru": reason,
    }
