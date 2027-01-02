"""Shared text-redaction pipeline for diagnostic/support bundle exports."""

from __future__ import annotations

import asyncio
import getpass
import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from functools import lru_cache, partial
from pathlib import Path
from typing import Final, NamedTuple

from perdura.app.secret_reads import off_the_event_loop
from perdura.infra.config.paths import KEYRING_INDEX_FILENAME, instance_secrets_dir
from perdura.infra.diagnostics.message_log_access import iter_context_roots
from perdura.infra.persistence.instance.store_layout import (
    DOMAIN_DB_NAME,
    instance_message_log_path,
)
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.infra.persistence.message_log.schema import readonly_uri
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.persistence.security.secrets.factory import (
    LOCAL_SECRETS_FILENAME,
    stored_secret_values,
)
from perdura.kernel.context.plugin_commands import (
    CONTEXT_PLUGIN_CONFIGURED,
    ContextPluginConfigured,
)
from perdura.kernel.context.security_commands import (
    CONTEXT_SECRET_CHANGED,
    ContextSecretChanged,
)
from perdura.kernel.instance.settings_models import INSTANCE_SECRET_BINDING_SET_NAME

_SECRET_ENV_FRAGMENTS = (
    "secret",
    "token",
    "password",
    "credential",
    "api_key",
    "apikey",
    "auth",
    "cookie",
    "session",
)
_CREDENTIAL_VALUE_PLACEHOLDER = "<redacted:credential>"
# Substring redaction replaces every occurrence of a registered secret value
# across all bundle text. That is only safe for values long enough that a
# collision with structural or legitimate text is improbable: a short value --
# e.g. an env var like ``FOO_SESSION=1`` that the name heuristic flags as a
# "secret" -- would rewrite every ``1`` in generated JSON and corrupt the
# document into unparsable output. Values below this length carry negligible
# secret entropy and are never registered as replacements.
_MIN_REDACTABLE_SECRET_LEN = 8
_TEXT_CONTENT_TYPES = frozenset(
    {
        "application/json",
        "application/jsonl",
        "text/markdown; charset=utf-8",
        "text/plain; charset=utf-8",
    }
)
_AUTH_HEADER_PATTERN = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*)(?:bearer|basic|token)\s+[^\s\",}]+"
)
# A provider can put a token in an exception without its field name. Match
# distinctive formats only, leaving ordinary identifiers and paths readable.
_TOKEN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b"
)
_BEARER_PATTERN = re.compile(r"(?i)\b(Bearer[ \t]+)[A-Za-z0-9._~+/-]{16,}=*")
_COOKIE_HEADER_PATTERN = re.compile(r"(?i)\b((?:set-)?cookie\s*[:=]\s*)[^\r\n]+")
# Which key names carry a credential, and where that key's value begins. Both
# value shapes -- the scalar the field pattern rewrites and the container the
# bracket scan replaces -- are recognised by this one prefix.
_CREDENTIAL_FIELD_PREFIX = (
    r"(?P<field>(?<![\w-])[\"']?\b(?:access[_-]?token|api[_-]?key|apikey|auth(?:orization)?|"
    r"cookie|credential|password|refresh[_-]?token|secret|session(?:_id)?|"
    r"token)(?P<key_close_quote>[\"'])?\s*[:=]\s*)"
)
# A quoted value ends at its own quote, so a value that itself opens with the
# other quote character -- ``"api_key": "'secret'"``, the shape a repr-rendered
# local takes -- stays inside the match instead of ending it. Terminating on
# either quote both left the credential in place and rewrote the punctuation
# around it, corrupting the document it was meant to protect.
_CREDENTIAL_FIELD_PATTERN = re.compile(
    r"(?i)" + _CREDENTIAL_FIELD_PREFIX + r"(?:\"(?P<double_quoted_value>"
    r"(?:[^\"\r\n\\]|\\.)*)(?:\"|\\?\Z)"
    r"|'(?P<single_quoted_value>(?:[^'\r\n\\]|\\.)*)(?:'|\\?\Z)"
    r"|(?P<bare_value>[^\s\"'\r\n,}\]\[{](?:\\.|[^\"'\\\r\n,}\]])*))"
)
# A regex cannot count brackets, so a credential whose value is a list or an
# object matched only its opening bracket: the placeholder consumed ``[`` and
# every secret inside the container survived into the exported bundle. A
# container opener is excluded from the scalar pattern above and owned here
# instead, so exactly one pass rewrites any one value.
_CREDENTIAL_CONTAINER_PATTERN = re.compile(
    r"(?i)" + _CREDENTIAL_FIELD_PREFIX + r"(?P<container_open>[\[{])"
)
_CONTAINER_OPENERS = frozenset("[{")
_CONTAINER_CLOSERS = frozenset("]}")
_CONTAINER_QUOTES = frozenset("\"'")
_KEYED_VALUE_MARKERS = frozenset(":=")
_CONTAINER_PUNCTUATION = _CONTAINER_OPENERS | _CONTAINER_CLOSERS | _KEYED_VALUE_MARKERS
_BARE_TOKEN_BOUNDARY = (
    _CONTAINER_PUNCTUATION | _CONTAINER_QUOTES | frozenset(", \t\r\n")
)
_URL_USERINFO_PATTERN = re.compile(
    r"://(?P<userinfo>[^/\s@]+)@",
)
_URL_QUERY_PATTERN = re.compile(
    r"(?i)([?&](?:access[_-]?token|api[_-]?key|apikey|auth|"
    r"credential|password|secret|session(?:_id)?|token)=)([^&#\s]+)"
)


def _delimited_placeholder(key_close_quote: str | None) -> str:
    """Render the placeholder as a value the surrounding document can hold.

    The placeholder is a string. Dropped in bare where the document expected a
    literal or a container, it is not a value the surrounding syntax admits, so
    a bundle member that parsed before redaction stops parsing after it. The
    quote that closed the key is the delimiter this document uses for strings,
    so the placeholder reuses it. Text that quotes neither key nor value
    (``TOKEN=abc``) has no delimiter to reuse and no structure to keep.
    """

    if key_close_quote is None:
        return _CREDENTIAL_VALUE_PLACEHOLDER
    return f"{key_close_quote}{_CREDENTIAL_VALUE_PLACEHOLDER}{key_close_quote}"


def _credential_placeholder_replacement(match: re.Match[str]) -> str:
    field = match.group("field")
    if match.group("double_quoted_value") is not None:
        return f'{field}"{_CREDENTIAL_VALUE_PLACEHOLDER}"'
    if match.group("single_quoted_value") is not None:
        return f"{field}'{_CREDENTIAL_VALUE_PLACEHOLDER}'"
    return f"{field}{_delimited_placeholder(match.group('key_close_quote'))}"


def _string_literal_end(text: str, start: int, limit: int) -> int:
    """Index just past the string literal opened at ``start``, or ``limit``.

    A backslash escapes whatever follows it, including the closing quote, so
    ``"a\\"b"`` is one literal and not two.
    """

    quote = text[start]
    index = start + 1
    while index < limit:
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == quote:
            return index + 1
        index += 1
    return limit


def _container_end(text: str, start: int) -> int | None:
    """Index just past the container opened at ``start``, or None if unclosed.

    Brackets inside a string literal punctuate that string rather than the
    document, so ``["a]b"]`` closes at its own bracket and not at the one the
    value spells.
    """

    depth = 0
    index = start
    limit = len(text)
    while index < limit:
        char = text[index]
        if char in _CONTAINER_QUOTES:
            index = _string_literal_end(text, index, limit)
            continue
        if char in _CONTAINER_OPENERS:
            depth += 1
            index += 1
            continue
        if char in _CONTAINER_CLOSERS:
            depth -= 1
            index += 1
            if depth == 0:
                return index
            continue
        index += 1
    return None


def _next_significant(text: str, start: int, limit: int) -> str:
    for index in range(start, limit):
        char = text[index]
        if not char.isspace():
            return char
    return ""


class _ContainerScalar(NamedTuple):
    """One scalar found inside a container, and what the document says it is."""

    start: int
    end: int
    content: str
    quote: str
    names_a_key: bool
    stands_under_a_key: bool


def _container_scalars(text: str, start: int, end: int) -> tuple[_ContainerScalar, ...]:
    """Every scalar inside the container spanning ``[start, end)``.

    ``start`` is the opening bracket and ``end`` is one past the closing one, so
    the container is terminated and every string literal within it closes too.
    A scalar names a key when a ``:`` follows it and stands under one when a
    ``:`` or ``=`` precedes it; a member of a list is neither.
    """

    scalars: list[_ContainerScalar] = []
    interior_end = end - 1
    index = start + 1
    previous = text[start]
    while index < interior_end:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if char in _CONTAINER_QUOTES:
            literal_end = _string_literal_end(text, index, interior_end)
            scalars.append(
                _ContainerScalar(
                    start=index,
                    end=literal_end,
                    content=text[index + 1 : literal_end - 1],
                    quote=char,
                    names_a_key=_next_significant(text, literal_end, interior_end)
                    == ":",
                    stands_under_a_key=previous in _KEYED_VALUE_MARKERS,
                )
            )
            previous = char
            index = literal_end
            continue
        if char in _CONTAINER_PUNCTUATION or char == ",":
            previous = char
            index += 1
            continue
        token_end = index
        while token_end < interior_end and text[token_end] not in _BARE_TOKEN_BOUNDARY:
            token_end += 1
        scalars.append(
            _ContainerScalar(
                start=index,
                end=token_end,
                content=text[index:token_end],
                quote="",
                names_a_key=_next_significant(text, token_end, interior_end) == ":",
                stands_under_a_key=previous in _KEYED_VALUE_MARKERS,
            )
        )
        previous = text[token_end - 1]
        index = token_end
    return tuple(scalars)


def _is_container_secret(scalar: _ContainerScalar) -> bool:
    """Whether one scalar inside a credential-named container may be the secret.

    A key names structure and is never the secret. Everything else inside a
    container the document itself calls a credential is treated as secret once
    it carries enough characters to be one -- the same floor that decides
    whether a registered value is worth replacing at all. Below that floor a
    value is diagnostic detail (``"timeout": 30``) and is kept.
    """

    return not scalar.names_a_key and _is_redactable_secret_value(scalar.content)


def _redact_credential_containers(value: str) -> str:
    """Redact the lists and objects held by a credential-named key.

    A container whose secrets are all attached to a key keeps its shape: only
    those values are replaced, so a configuration section that happens to be
    named after a credential still reaches whoever reads the bundle. A container
    holding a secret no key explains -- a bare list of credentials -- has no
    structure worth keeping and is replaced whole. When no closing bracket is
    found the text is truncated mid-container and everything after the opening
    bracket is discarded: the credential is somewhere in the part that cannot be
    delimited, so over-redacting is the only safe reading.
    """

    rendered: list[str] = []
    cursor = 0
    while True:
        match = _CREDENTIAL_CONTAINER_PATTERN.search(value, cursor)
        if match is None:
            rendered.append(value[cursor:])
            return "".join(rendered)
        key_close_quote = match.group("key_close_quote")
        container_start = match.start("container_open")
        rendered.append(value[cursor : match.end("field")])
        container_end = _container_end(value, container_start)
        if container_end is None:
            rendered.append(_delimited_placeholder(key_close_quote))
            return "".join(rendered)
        scalars = _container_scalars(value, container_start, container_end)
        unexplained = tuple(
            scalar
            for scalar in scalars
            if _is_container_secret(scalar) and not scalar.stands_under_a_key
        )
        if unexplained:
            rendered.append(_delimited_placeholder(key_close_quote))
            cursor = container_end
            continue
        rendered.append(
            _redact_container_scalars(
                value,
                scalars,
                container_start=container_start,
                container_end=container_end,
                key_close_quote=key_close_quote,
            )
        )
        cursor = container_end


def _redact_container_scalars(
    text: str,
    scalars: tuple[_ContainerScalar, ...],
    *,
    container_start: int,
    container_end: int,
    key_close_quote: str | None,
) -> str:
    """Rewrite the secrets inside one container and copy everything else."""

    rendered: list[str] = []
    cursor = container_start
    for scalar in scalars:
        if not _is_container_secret(scalar):
            continue
        rendered.append(text[cursor : scalar.start])
        rendered.append(_delimited_placeholder(scalar.quote or key_close_quote))
        cursor = scalar.end
    rendered.append(text[cursor:container_end])
    return "".join(rendered)


_HOME_PLACEHOLDER = "~"
_USER_PLACEHOLDER = "<user>"
# Path-component characters: a home prefix or login name ends where none follows.
_PATH_NAME_CHARACTERS = r"A-Za-z0-9._-"


def _login_name() -> str | None:
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return None


@lru_cache(maxsize=8)
def _host_identity_patterns(
    homes: tuple[str, ...], login_name: str | None
) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Patterns that replace this user's home directory and login name.

    The home directory, as configured and as resolved, becomes ``~``; the
    login name becomes ``<user>`` wherever it stands as a whole word, which
    covers other home spellings (``/Users/<name>``, ``/home/<name>``) and
    path-derived slugs. A login name without a letter is left alone: replacing
    a bare number would rewrite JSON numbers and break the member.
    """

    patterns: list[tuple[re.Pattern[str], str]] = [
        (
            re.compile(re.escape(home) + rf"(?![{_PATH_NAME_CHARACTERS}])"),
            _HOME_PLACEHOLDER,
        )
        for home in sorted(homes, key=len, reverse=True)
    ]
    if login_name and any(character.isalpha() for character in login_name):
        patterns.append(
            (
                re.compile(
                    rf"(?<![A-Za-z0-9_]){re.escape(login_name)}(?![A-Za-z0-9_])"
                ),
                _USER_PLACEHOLDER,
            )
        )
    return tuple(patterns)


def _redact_host_identity(value: str) -> str:
    home = os.path.expanduser("~")
    homes = tuple(
        candidate
        for candidate in dict.fromkeys((home, os.path.realpath(home)))
        if candidate not in {"", "/"}
    )
    redacted = value
    for pattern, placeholder in _host_identity_patterns(homes, _login_name()):
        redacted = pattern.sub(placeholder, redacted)
    return redacted


def _normalized_secret_name(name: str) -> str:
    return name.upper().replace("-", "_")


def _redact_credentials(value: str, replacements: tuple[tuple[str, str], ...]) -> str:
    redacted = value
    redacted = _AUTH_HEADER_PATTERN.sub(
        lambda match: f"{match.group(1)}{_CREDENTIAL_VALUE_PLACEHOLDER}",
        redacted,
    )
    redacted = _COOKIE_HEADER_PATTERN.sub(
        lambda match: f"{match.group(1)}{_CREDENTIAL_VALUE_PLACEHOLDER}",
        redacted,
    )
    redacted = _redact_credential_containers(redacted)
    redacted = _CREDENTIAL_FIELD_PATTERN.sub(
        _credential_placeholder_replacement,
        redacted,
    )
    redacted = _URL_USERINFO_PATTERN.sub(
        lambda match: f"://{_CREDENTIAL_VALUE_PLACEHOLDER}@",
        redacted,
    )
    redacted = _URL_QUERY_PATTERN.sub(
        lambda match: f"{match.group(1)}{_CREDENTIAL_VALUE_PLACEHOLDER}",
        redacted,
    )
    for plaintext, placeholder in replacements:
        if plaintext in redacted:
            redacted = redacted.replace(plaintext, placeholder)
    redacted = _BEARER_PATTERN.sub(
        lambda match: f"{match.group(1)}{_CREDENTIAL_VALUE_PLACEHOLDER}", redacted
    )
    redacted = _TOKEN_PATTERN.sub(_CREDENTIAL_VALUE_PLACEHOLDER, redacted)
    return redacted


def _is_secret_env_name(name: str) -> bool:
    normalized = name.lower()
    return any(fragment in normalized for fragment in _SECRET_ENV_FRAGMENTS)


def _is_redactable_secret_value(value: str) -> bool:
    """Only substring-redact values long enough to redact without corrupting text.

    Subsumes the empty-string check (``len("") == 0``).
    """
    return len(value) >= _MIN_REDACTABLE_SECRET_LEN


class SecretsUnreadable(RuntimeError):
    """What must be masked is not known, so no text may leave unmasked."""


def _recorded_binding(path: Path) -> bool:
    """Look up binding evidence by name, including credentials set with a Plugin."""

    if not path.exists():
        return False
    try:
        with closing(
            sqlite3.connect(readonly_uri(path.resolve()), uri=True)
        ) as connection:
            for name, payload in connection.execute(
                "SELECT name, data_json FROM message_log WHERE name IN (?, ?, ?)",
                (
                    INSTANCE_SECRET_BINDING_SET_NAME,
                    CONTEXT_SECRET_CHANGED,
                    CONTEXT_PLUGIN_CONFIGURED,
                ),
            ):
                if name == INSTANCE_SECRET_BINDING_SET_NAME:
                    return True
                if name == CONTEXT_SECRET_CHANGED:
                    change = ContextSecretChanged.model_validate_json(
                        decode_payload_bytes(payload)
                    )
                    if change.binding is not None:
                        return True
                else:
                    configured = ContextPluginConfigured.model_validate_json(
                        decode_payload_bytes(payload)
                    )
                    if any(
                        change.binding is not None
                        for change in configured.secret_changes
                    ):
                        return True
    except sqlite3.DatabaseError as error:
        if error.sqlite_errorcode != sqlite3.SQLITE_NOTADB:
            raise
        # A non-database supplies no binding evidence. The bundle reports
        # unreadable stores separately.
    return False


def _require_secret_store(store_root: Path) -> None:
    """A past binding can still appear in the logs after its removal."""

    directory = instance_secrets_dir(store_root)
    if (directory / LOCAL_SECRETS_FILENAME).exists() or (
        directory / KEYRING_INDEX_FILENAME
    ).exists():
        return
    if _recorded_binding(instance_message_log_path(store_root)) or any(
        _recorded_binding(root / DOMAIN_DB_NAME)
        for root in iter_context_roots(store_root)
    ):
        raise SecretsUnreadable(
            "The Instance or a Context recorded secrets, but the secret store "
            "is missing. "
            "The stored secrets could not be read for masking."
        )


def load_registered_secret_replacements(
    store_root: Path,
) -> tuple[tuple[str, str], ...]:
    """Build replacements from Instance and consumer credential authorities.

    Raises ``SecretsUnreadable`` when an authority that is there cannot be read.
    """

    replacements_by_plaintext: dict[str, str] = {}

    try:
        api_token = InstanceApiToken(store_root).read()
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        raise SecretsUnreadable(
            "The API token of this Instance, which must be masked, could not be "
            f"read ({type(error).__name__})."
        ) from error
    else:
        replacements_by_plaintext[api_token] = "<secret:instance-api-token>"

    for env_name, env_value in os.environ.items():
        if not _is_redactable_secret_value(env_value) or not _is_secret_env_name(
            env_name
        ):
            continue
        if env_value in replacements_by_plaintext:
            continue
        replacements_by_plaintext[env_value] = (
            f"<secret:{_normalized_secret_name(env_name)}>"
        )

    try:
        _require_secret_store(store_root)
        for value in stored_secret_values(instance_secrets_dir(store_root)):
            if _is_redactable_secret_value(value):
                replacements_by_plaintext.setdefault(value, "<secret:backend>")
    except SecretsUnreadable:
        raise
    except Exception as error:
        raise SecretsUnreadable(
            "The stored secrets, which must be masked, could not be read "
            f"({type(error).__name__})."
        ) from error

    ordered_replacements = sorted(
        replacements_by_plaintext.items(),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    return tuple(ordered_replacements)


def redact_text_value(
    value: str,
    replacements: tuple[tuple[str, str], ...],
) -> str:
    return _redact_host_identity(_redact_credentials(value, replacements))


# How long pages wait for one read of the store, which then waits for a person.
_PAGES_WAIT_SECONDS: Final = 1.0


class _Reading:
    """One read of what must be masked, and until when a page waits for it."""

    def __init__(self, read: Callable[[], Callable[[str], str]]) -> None:
        self.answer = asyncio.ensure_future(off_the_event_loop(read))
        self._until = asyncio.get_running_loop().time() + _PAGES_WAIT_SECONDS

    async def ended(self) -> bool:
        left = self._until - asyncio.get_running_loop().time()
        await asyncio.wait({self.answer}, timeout=max(0.0, left))
        return self.answer.done()


class InstanceTextMask:
    """Masks the texts of a page, or withholds them while the store waits.

    A page asks after it has read its texts, and only a read that began after it
    asked may answer: an earlier one may miss a value stored since. One thread
    at a time asks the store, so a locked one asks the person once. No value
    stays here after its read.
    """

    def __init__(self, store_root: Path) -> None:
        self._store_root = store_root
        self._reading: _Reading | None = None

    async def now(self) -> Callable[[str], str]:
        """What masks any number of texts, as far as the store answers now."""

        credentials = await self.credentials()
        return lambda text: _redact_host_identity(credentials(text))

    async def credentials(self) -> Callable[[str], str]:
        """Protect credentials while keeping local paths usable in approval errors."""

        earlier = self._reading
        if earlier is not None and not await earlier.ended():
            return _withhold_until_read
        reading = self._reading or self._read()
        if not await reading.ended():
            return _withhold_until_read
        return reading.answer.result()

    def _read(self) -> _Reading:
        reading = self._reading = _Reading(self._mask)
        reading.answer.add_done_callback(self._end)
        return reading

    def _end(self, _answer: asyncio.Future[Callable[[str], str]]) -> None:
        self._reading = None

    def _mask(self) -> Callable[[str], str]:
        try:
            replacements = load_registered_secret_replacements(self._store_root)
        except SecretsUnreadable as error:
            withheld = f"This text is withheld. {error}"
            return lambda _value: withheld
        return partial(_redact_credentials, replacements=replacements)


def _withhold_until_read(_value: str) -> str:
    return (
        "This text is withheld until the stored secrets, which must be masked in "
        "it, can be read. The secret store may wait for you to unlock it."
    )


__all__ = [
    "InstanceTextMask",
    "SecretsUnreadable",
    "load_registered_secret_replacements",
    "redact_text_value",
]
