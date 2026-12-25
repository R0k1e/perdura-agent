"""Normalization of the LLM-Wiki ranking and recall configuration."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.plugin.config_provider import PluginConfigProvider
from perdura.abi.plugin.configuration import PluginConfigNormalization
from perdura.abi.plugin.manifest import PluginManifest
from perdura.plugins.builtin.llm_wiki.runtime_settings import (
    read_wiki_field_weights,
)
from pydantic import FiniteFloat, TypeAdapter

_DECLARED_FORMATS = {"number": TypeAdapter(FiniteFloat), "integer": TypeAdapter(int)}


def _coerce_declared(name: str, value: object, declared_format: str) -> object:
    try:
        if isinstance(value, bool):
            raise ValueError("a truth value is not a number")
        return _DECLARED_FORMATS[declared_format].validate_python(value)
    except ValueError as failure:
        raise ValueError(
            f"llm_wiki/config_provider.py: field {name!r} expects the declared "
            f"format {declared_format!r}; received={value!r}"
        ) from failure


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
