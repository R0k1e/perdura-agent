"""Normalization of the LLM-Wiki ranking and recall configuration."""

from __future__ import annotations

import re
from collections.abc import Mapping

from perdura.abi.plugin.config_provider import PluginConfigProvider
from perdura.abi.plugin.configuration import PluginConfigNormalization
from perdura.abi.plugin.manifest import PluginManifest
from perdura.plugins.builtin.llm_wiki.runtime_settings import (
    read_wiki_field_weights,
)

_NUMBER_TEXT = re.compile(r"^-?\d+(\.\d+)?$")
_INTEGER_TEXT = re.compile(r"^-?\d+$")
_NUMBER_FORMAT = "number"
_INTEGER_FORMAT = "integer"


def _coerce_number(name: str, value: object) -> float:
    if isinstance(value, bool):
        raise ValueError(
            "llm_wiki/config_provider.py: configuration field expects a number; "
            f"field={name!r} received={value!r}"
        )
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str) and _NUMBER_TEXT.match(value.strip()):
        return float(value.strip())
    raise ValueError(
        "llm_wiki/config_provider.py: configuration field expects a number; "
        f"field={name!r} received={value!r}"
    )


def _coerce_integer(name: str, value: object) -> int:
    if isinstance(value, bool):
        raise ValueError(
            "llm_wiki/config_provider.py: configuration field expects an integer; "
            f"field={name!r} received={value!r}"
        )
    if isinstance(value, int):
        return value
    if isinstance(value, str) and _INTEGER_TEXT.match(value.strip()):
        return int(value.strip())
    raise ValueError(
        "llm_wiki/config_provider.py: configuration field expects an integer; "
        f"field={name!r} received={value!r}"
    )


def _coerce_declared(name: str, value: object, declared_format: str) -> object:
    if declared_format == _NUMBER_FORMAT:
        return _coerce_number(name, value)
    if declared_format == _INTEGER_FORMAT:
        return _coerce_integer(name, value)
    raise ValueError(
        "llm_wiki/config_provider.py: configuration field declares an "
        f"unsupported format; field={name!r} format={declared_format!r}"
    )


class LLMWikiPluginConfigProvider(PluginConfigProvider):
    """Coerce every declared value to the format its manifest field states."""

    def normalize(
        self,
        *,
        manifest: PluginManifest,
        values: Mapping[str, object],
    ) -> PluginConfigNormalization:
        accepted = super().normalize(manifest=manifest, values=values)
        declared_formats = {
            field.name: field.format for field in manifest.config.optional
        }
        normalized = {
            name: _coerce_declared(name, value, declared_formats[name])
            for name, value in accepted.payload.items()
        }
        read_wiki_field_weights(normalized)
        return PluginConfigNormalization.model_validate({"payload": normalized})


__all__ = ["LLMWikiPluginConfigProvider"]
