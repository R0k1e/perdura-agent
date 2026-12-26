"""Shared sanitization for text crossing diagnostic boundaries."""

from __future__ import annotations

import re

from perdura.primitive.json import JsonValue
from perdura.primitive.secret_input import secret_input_covers

_QUERY_PARAM = re.compile(r"([?&])([A-Za-z0-9_-]++)=([^&\s]++)")
_SENSITIVE_TELEGRAM_BOT_URL = re.compile(
    r"(?i)(api\.telegram\.org/(?:file/)?bot)([^/\s'\"?]++)(/)"
)
_SENSITIVE_URL_USERINFO = re.compile(
    r"(?i)((?:https?|imaps?|smtps?)://)([^/\s:@'\"<>]++:)([^/\s@'\"<>]++)(@)"
)
_SENSITIVE_HEADER = re.compile(
    r"(?im)^((?:authorization|cookie|set-cookie|sec-websocket-key|"
    r"x[-_]?(?:signature|token|api[-_]?key))[ \t]*+:[ \t]*+).++$"
)
_SENSITIVE_AUTHORIZATION = re.compile(
    r"(?i)(authorization\b[ \t]*+[=:][ \t]*+)([^\n'\"},]++)"
)
_BEARER_CANDIDATE = re.compile(r"(?i)\b(bearer[ \t]++)([A-Za-z0-9._~+/=:-]{16,})")
_ASSIGNED_NAME = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]++)[ \t]*+[=:][ \t]*+")
_ASSIGNED_VALUE = re.compile(r"(['\"]?)([^\s,'\"&}]++)\1")

_HAS_ASCII_DIGIT = re.compile(r"[0-9]")
_HAS_ASCII_UPPER = re.compile(r"[A-Z]")
_HAS_ASCII_LOWER = re.compile(r"[a-z]")

_SENSITIVE_CREDENTIAL_SUFFIXES = (
    "_access_key",
    "-access-key",
    "_api_key",
    "-api-key",
    "_apikey",
    "_encrypt_key",
    "-encrypt-key",
    "_password",
    "-password",
    "_secret",
    "-secret",
    "_signature",
    "-signature",
    "_ticket",
    "-ticket",
    "_token",
    "-token",
)
_SENSITIVE_QUERY_EXACT = frozenset(
    {
        "access_key",
        "access-key",
        "api_key",
        "api-key",
        "apikey",
        "code",
        "encrypt_key",
        "encrypt-key",
        "password",
        "secret",
        "signature",
        "ticket",
        "token",
    }
)
_SENSITIVE_ASSIGNMENT_EXACT = frozenset(
    {
        "access_key",
        "access-key",
        "api_key",
        "api-key",
        "apikey",
        "authorization",
        "cookie",
        "encrypt_key",
        "encrypt-key",
        "password",
        "qr",
        "qr_code",
        "qr_content",
        "secret",
        "signature",
        "ticket",
        "token",
    }
)
_NON_SECRET_ASSIGNMENT_VALUES = frozenset(
    {
        "none",
        "null",
        "nil",
        "true",
        "false",
        "missing",
        "empty",
        "unset",
        "[redacted]",
    }
)
REDACTION_PLACEHOLDER = "<secret:agent-input>"


def _is_sensitive_query_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SENSITIVE_QUERY_EXACT or lowered.endswith(
        _SENSITIVE_CREDENTIAL_SUFFIXES
    )


def _is_sensitive_assignment_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SENSITIVE_ASSIGNMENT_EXACT or lowered.endswith(
        _SENSITIVE_CREDENTIAL_SUFFIXES
    )


def _redact_query_param(match: re.Match[str]) -> str:
    prefix, key, _value = match.group(1), match.group(2), match.group(3)
    if not _is_sensitive_query_key(key):
        return match.group(0)
    return f"{prefix}{key}=[REDACTED]"


def _looks_like_bearer_credential(candidate: str) -> bool:
    if len(candidate) < 16:
        return False
    if _HAS_ASCII_DIGIT.search(candidate) is not None:
        return True
    return (
        _HAS_ASCII_UPPER.search(candidate) is not None
        and _HAS_ASCII_LOWER.search(candidate) is not None
    )


def _redact_bearer(match: re.Match[str]) -> str:
    prefix, candidate = match.group(1), match.group(2)
    if not _looks_like_bearer_credential(candidate):
        return match.group(0)
    return f"{prefix}[REDACTED]"


def _redact_assignments(text: str) -> str:
    """Mask the value of each credential name, also one inside another value."""

    kept: list[str] = []
    copied = position = 0
    while (name := _ASSIGNED_NAME.search(text, position)) is not None:
        position = name.end()
        if not _is_sensitive_assignment_key(name.group(1)):
            continue
        value = _ASSIGNED_VALUE.match(text, position)
        if value is None or value.group(2).lower() in _NON_SECRET_ASSIGNMENT_VALUES:
            continue
        kept += (text[copied:position], "[REDACTED]")
        copied = position = value.end()
    return "".join((*kept, text[copied:]))


def sanitize_diagnostic_text(value: str) -> str:
    sanitized_query = _QUERY_PARAM.sub(_redact_query_param, value)
    sanitized_telegram = _SENSITIVE_TELEGRAM_BOT_URL.sub(
        r"\1[REDACTED]\3", sanitized_query
    )
    sanitized_userinfo = _SENSITIVE_URL_USERINFO.sub(
        r"\1\2[REDACTED]\4", sanitized_telegram
    )
    sanitized_headers = _SENSITIVE_HEADER.sub(r"\1[REDACTED]", sanitized_userinfo)
    sanitized_authorization = _SENSITIVE_AUTHORIZATION.sub(
        r"\1[REDACTED]", sanitized_headers
    )
    sanitized_bearer = _BEARER_CANDIDATE.sub(_redact_bearer, sanitized_authorization)
    return _redact_assignments(sanitized_bearer)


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
