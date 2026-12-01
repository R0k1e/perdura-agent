"""An upstream's own error, as it is stated to an Agent.

One rule for every surface that quotes what a provider or a search backend
answered: the parsed error body's fields when there are any, and a mask over
every credential the request was configured with. A length cut, when the text
is still longer than a mailbox gist, is that gist's fold. It reads no response
header and no request content, because neither is among its inputs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from perdura.abi.json import JsonObject
from pydantic import BaseModel, ConfigDict

CREDENTIAL_MASK = "***"
# Where a provider failure's context and a failure's details carry it.
UPSTREAM_ERROR_KEY = "upstream_error"
_STATED_FIELDS = ("code", "type", "param")


class UpstreamErrorText(BaseModel):
    """What an upstream said of one refused or failed request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message: str
    status: int | None = None
    code: str | None = None
    type: str | None = None
    param: str | None = None

    def as_details(self) -> JsonObject:
        """The JSON object a failure's details carry."""

        return self.model_dump(mode="json", exclude_none=True)

    def as_sentence(self) -> str:
        """One line: the status, the stated fields, then the message."""

        stated = [] if self.status is None else [f"HTTP {self.status}"]
        stated.extend(
            f"{name}={value}"
            for name in _STATED_FIELDS
            if (value := getattr(self, name)) is not None
        )
        prefix = f"({', '.join(stated)}) " if stated else ""
        return f"{prefix}{self.message}"


def error_body(parsed: object) -> Mapping[str, object] | None:
    """The error object of a decoded response body, when it has one.

    A provider nests it under ``error``; some answer the object itself. A
    string under ``error`` or ``detail`` is that upstream's whole message.
    """

    if not isinstance(parsed, Mapping):
        return None
    for key in ("error", "detail"):
        nested = parsed.get(key)
        if isinstance(nested, Mapping):
            return {str(name): value for name, value in nested.items()}
        if isinstance(nested, str) and nested:
            return {"message": nested}
    return {str(name): value for name, value in parsed.items()}


def upstream_error_text(
    *,
    body: Mapping[str, object] | None,
    text: str,
    error_type: str,
    credentials: Iterable[str | None],
    status: int | None = None,
) -> UpstreamErrorText:
    """State one upstream error under the mask.

    ``body`` is the parsed error object, ``text`` the response text or the
    exception's own message, and ``error_type`` what names the failure when
    both are empty. The message is the masked full text.
    """

    stated: dict[str, str] = {}
    message = ""
    if body is not None:
        raw_message = body.get("message")
        if isinstance(raw_message, str):
            message = raw_message.strip()
        for name in _STATED_FIELDS:
            value = body.get(name)
            if isinstance(value, str) and value:
                stated[name] = _masked(value, credentials)
    if not message:
        message = text.strip() or error_type
    return UpstreamErrorText(
        message=_masked(message, credentials),
        status=status,
        code=stated.get("code"),
        type=stated.get("type"),
        param=stated.get("param"),
    )


def masked_text(text: str, credentials: Iterable[str | None]) -> str:
    """The text with every configured credential replaced by the mask."""

    return _masked(text, credentials)


def _masked(text: str, credentials: Iterable[str | None]) -> str:
    masked = text
    for credential in credentials:
        if credential:
            masked = masked.replace(credential, CREDENTIAL_MASK)
    return masked


__all__ = [
    "CREDENTIAL_MASK",
    "UPSTREAM_ERROR_KEY",
    "UpstreamErrorText",
    "error_body",
    "masked_text",
    "upstream_error_text",
]
