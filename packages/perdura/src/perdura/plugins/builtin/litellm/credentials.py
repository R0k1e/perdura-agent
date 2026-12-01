"""What a LiteLLM request carries that an Agent must never be shown."""

from __future__ import annotations

import re
from collections.abc import Mapping

from perdura.abi.plugin.upstream_error import upstream_error_text

_CREDENTIAL_WORDS = frozenset(
    {
        "auth",
        "authorization",
        "credential",
        "credentials",
        "key",
        "password",
        "secret",
        "token",
    }
)
_WORD_BREAK = re.compile(r"[^a-z0-9]+")


def _names_a_credential(name: str) -> bool:
    """Whether an argument or header name says its value authenticates."""

    return any(word in _CREDENTIAL_WORDS for word in _WORD_BREAK.split(name.lower()))


def _with_its_bare_form(value: str) -> tuple[str, ...]:
    """A header value, and what follows its scheme when it has one.

    ``Bearer <token>`` is sent whole, and an upstream that echoes it may quote
    the token alone.
    """

    scheme, _, rest = value.partition(" ")
    return (value, rest.strip()) if scheme and rest.strip() else (value,)


def litellm_request_credentials(
    api_key: str | None, arguments: Mapping[str, object]
) -> tuple[str, ...]:
    """The one statement of what a LiteLLM request authenticates with.

    The model's API key, and every string the operator's own request
    arguments send under a name that says it authenticates: a top-level
    argument such as ``aws_secret_access_key`` or ``azure_ad_token``, or a
    header such as ``Authorization`` or ``x-api-key``. It reads the request's
    own arguments and never the error it is used to mask.
    """

    carried: list[str] = [api_key] if api_key else []

    def collect(value: object) -> None:
        if isinstance(value, Mapping):
            for name, item in value.items():
                if isinstance(item, str) and _names_a_credential(str(name)):
                    carried.extend(_with_its_bare_form(item))
                else:
                    collect(item)
        elif isinstance(value, list | tuple):
            for item in value:
                collect(item)

    collect(arguments)
    return tuple(dict.fromkeys(item for item in carried if item))


def redact_litellm_debug_arguments(
    arguments: Mapping[str, object],
    *,
    credentials: tuple[str, ...] = (),
) -> dict[str, object]:
    """Mask credential-named values and echoed request credentials recursively."""

    def redact(value: object) -> object:
        if isinstance(value, Mapping):
            return redact_litellm_debug_arguments(
                {str(name): item for name, item in value.items()},
                credentials=credentials,
            )
        if isinstance(value, list | tuple):
            return [redact(item) for item in value]
        if isinstance(value, str):
            return upstream_error_text(
                body=None, text=value, error_type="", credentials=credentials
            ).message
        return value

    return {
        str(name): "<redacted>" if _names_a_credential(str(name)) else redact(value)
        for name, value in arguments.items()
    }


__all__ = [
    "litellm_request_credentials",
    "redact_litellm_debug_arguments",
]
