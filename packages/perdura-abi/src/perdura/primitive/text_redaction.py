"""Shared sanitization for text crossing diagnostic boundaries."""

from __future__ import annotations

import re

from perdura.primitive.json import JsonValue
from perdura.primitive.secret_input import secret_input_covers

_SENSITIVE_QUERY = re.compile(
    r"(?i)([?&](?:[a-z0-9_-]*?(?:access[_-]?key|api[_-]?key|encrypt[_-]?key|"
    r"secret|token|password|signature|ticket)|code)=)"
    r"[^&\s]+"
)
_SENSITIVE_TELEGRAM_BOT_URL = re.compile(r"(?i)(/(?:file/)?bot)[^/\s'\"?]+(/)")
_SENSITIVE_URL_USERINFO = re.compile(
    r"(?i)(https?://|imaps?://|smtps?://)([^/\s:@'\"<>]+:)[^/\s@'\"<>]+(@)"
)
_SENSITIVE_BEARER = re.compile(r"(?i)\b(bearer\s+)[^\s,'\"&}\])>]+")
_SENSITIVE_HEADER = re.compile(
    r"(?im)^((?:authorization|cookie|set-cookie|sec-websocket-key|"
    r"x[-_]?(?:signature|token|api[-_]?key))\s*:\s*).+$"
)
_SENSITIVE_AUTHORIZATION = re.compile(r"(?i)(authorization\b\s*[=:]\s*)[^\n'\"},]+")
_SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:authorization|cookie|ticket|signature|qr(?:_code|_content)?|"
    r"[a-z0-9_-]*?(?:access[_-]?key|api[_-]?key|encrypt[_-]?key|"
    r"secret|token|password))\b\s*[=:]\s*)"
    r"(['\"]?)[^\s,'\"&}]+\2"
)
REDACTION_PLACEHOLDER = "<secret:agent-input>"


def sanitize_diagnostic_text(value: str) -> str:
    sanitized_query = _SENSITIVE_QUERY.sub(r"\1[REDACTED]", value)
    sanitized_telegram = _SENSITIVE_TELEGRAM_BOT_URL.sub(
        r"\1[REDACTED]\2", sanitized_query
    )
    sanitized_userinfo = _SENSITIVE_URL_USERINFO.sub(
        r"\1\2[REDACTED]\3", sanitized_telegram
    )
    sanitized_headers = _SENSITIVE_HEADER.sub(r"\1[REDACTED]", sanitized_userinfo)
    sanitized_authorization = _SENSITIVE_AUTHORIZATION.sub(
        r"\1[REDACTED]", sanitized_headers
    )
    sanitized_bearer = _SENSITIVE_BEARER.sub(r"\1[REDACTED]", sanitized_authorization)
    return _SENSITIVE_ASSIGNMENT.sub(r"\1[REDACTED]", sanitized_bearer)


MINIMUM_SUBSTRING_REDACTION_LENGTH = 4
"""A shorter secret value is replaced only where it is a whole text.

Replacing a one- to three-character value inside other text masks ordinary
words letter by letter and hides nothing such a short value could protect.
"""


def redact_exact_text(
    value: str,
    replacements: tuple[tuple[str, str], ...],
) -> str:
    """Replace registered plaintext values using longest-first exact substrings.

    A value shorter than ``MINIMUM_SUBSTRING_REDACTION_LENGTH`` is replaced
    only when it is the whole text.
    """

    redacted = value
    for plaintext, placeholder in sorted(
        replacements,
        key=lambda item: len(item[0]),
        reverse=True,
    ):
        if not plaintext:
            continue
        if len(plaintext) >= MINIMUM_SUBSTRING_REDACTION_LENGTH:
            redacted = redacted.replace(plaintext, placeholder)
        elif redacted == plaintext:
            redacted = placeholder
    return redacted


def redact_exact_json(
    value: JsonValue,
    replacements: tuple[tuple[str, str], ...],
) -> JsonValue:
    """Recursively redact exact values in one JSON-compatible projection."""

    if isinstance(value, str):
        return redact_exact_text(value, replacements)
    if isinstance(value, list):
        return [redact_exact_json(item, replacements) for item in value]
    if isinstance(value, dict):
        return {
            key: redact_exact_json(item, replacements) for key, item in value.items()
        }
    return value


def secret_argument_replacements(
    value: object,
    secret_parameters: tuple[str, ...] = (),
) -> tuple[tuple[str, str], ...]:
    """Register exact plaintext in declared secret positions and secret_args.

    A declared position is a top-level argument name, or a dotted path to a
    nested one such as ``fields.token``.
    """
    replacements: dict[str, str] = {}

    def visit(
        current: object, force_secret: bool = False, path: tuple[str, ...] = ()
    ) -> None:
        if isinstance(current, str):
            if force_secret and current:
                replacements[current] = REDACTION_PLACEHOLDER
            return
        if isinstance(current, dict):
            if set(current) == {"kind", "name"}:
                return
            for key, child in current.items():
                key_path = (*path, str(key))
                visit(
                    child,
                    force_secret
                    or key == "secret_args"
                    or any(
                        secret_input_covers(pattern, key_path)
                        for pattern in secret_parameters
                    ),
                    key_path,
                )
        elif isinstance(current, list | tuple):
            for index, child in enumerate(current):
                visit(child, force_secret, (*path, str(index)))

    visit(value)
    return tuple(
        sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True)
    )


def redact_exact_object(
    value: object,
    replacements: tuple[tuple[str, str], ...],
) -> object:
    """Recursively redact exact values in a JSON-like diagnostic object."""

    if isinstance(value, str):
        return redact_exact_text(value, replacements)
    if isinstance(value, list):
        return [redact_exact_object(item, replacements) for item in value]
    if isinstance(value, dict):
        return {
            key: redact_exact_object(item, replacements) for key, item in value.items()
        }
    return value


__all__ = [
    "MINIMUM_SUBSTRING_REDACTION_LENGTH",
    "REDACTION_PLACEHOLDER",
    "redact_exact_json",
    "redact_exact_object",
    "redact_exact_text",
    "sanitize_diagnostic_text",
    "secret_argument_replacements",
]
