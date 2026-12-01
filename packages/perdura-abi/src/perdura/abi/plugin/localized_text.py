"""Plugin display text stated once or per language (PLUGIN-DISPLAY-TEXT-001).

On the wire a localized text is a plain string or a locale map such as
``{"en": "Title weight", "zh-CN": "标题权重"}``. The typed value keeps the map
as an ordered tuple of closed entries, so models holding it stay frozen and
hashable, and serializes back to the same map.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    PlainSerializer,
    WithJsonSchema,
    field_validator,
)


class LocaleText(BaseModel):
    """The text one locale reads."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    locale: str
    text: str

    @field_validator("locale", "text")
    @classmethod
    def _require_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("A localized text locale and its text must be non-empty")
        return normalized


type LocaleEntries = tuple[LocaleText, ...]


def _entries_from_wire(value: object) -> object:
    if isinstance(value, Mapping):
        return tuple({"locale": locale, "text": text} for locale, text in value.items())
    return value


def _require_locales(value: LocaleEntries) -> LocaleEntries:
    if not value:
        raise ValueError("A localized text map must name at least one locale")
    locales = [entry.locale for entry in value]
    if len(set(locales)) != len(locales):
        raise ValueError("A localized text map names each locale once")
    return value


def _strip_or_check(value: str | LocaleEntries) -> str | LocaleEntries:
    if isinstance(value, str):
        return value.strip()
    return _require_locales(value)


def _to_wire(value: str | LocaleEntries) -> str | dict[str, str]:
    if isinstance(value, str):
        return value
    return {entry.locale: entry.text for entry in value}


_MAP_SCHEMA = {
    "type": "object",
    "additionalProperties": {"type": "string"},
    "minProperties": 1,
}

# A locale map: the reader's locale is shown, else "en", else the first value.
LocaleTextMap = Annotated[
    tuple[LocaleText, ...],
    BeforeValidator(_entries_from_wire),
    AfterValidator(_require_locales),
    PlainSerializer(_to_wire),
    WithJsonSchema(_MAP_SCHEMA),
]

# One plain string for every reader, or a locale map.
LocalizedText = Annotated[
    str | tuple[LocaleText, ...],
    BeforeValidator(_entries_from_wire),
    AfterValidator(_strip_or_check),
    PlainSerializer(_to_wire),
    WithJsonSchema({"anyOf": [{"type": "string"}, _MAP_SCHEMA]}),
]


def localized_text_with_default(
    entries: LocaleEntries, *, locale: str, text: str
) -> LocaleEntries:
    """``entries`` with ``text`` for ``locale`` first when they state none."""

    if any(entry.locale == locale for entry in entries):
        return entries
    return (LocaleText(locale=locale, text=text), *entries)


__all__ = [
    "LocaleText",
    "LocaleTextMap",
    "LocalizedText",
    "localized_text_with_default",
    "resolve_localized_text",
]


def resolve_localized_text(value: LocalizedText, *, locale: str = "en") -> str:
    """Resolve declared text for a reader, with English then declaration fallback."""
    if isinstance(value, str):
        return value
    return next(
        (entry.text for entry in value if entry.locale == locale),
        next((entry.text for entry in value if entry.locale == "en"), value[0].text),
    )
