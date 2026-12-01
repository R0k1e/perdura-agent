"""Committed LLM-Wiki configuration, read into the values the store ranks by."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.plugins.builtin.llm_wiki.models import WikiFieldWeights

WIKI_FIELD_WEIGHT_CONFIG_NAMES: Mapping[str, str] = {
    "weight_title": "title",
    "weight_tags": "tags",
    "weight_path": "path",
    "weight_description": "description",
    "weight_body": "body",
    "weight_type": "type",
    "weight_resource": "resource",
}


def read_wiki_field_weights(values: Mapping[str, object]) -> WikiFieldWeights:
    """Build the ranking weights from one committed configuration payload.

    Absent fields keep the shipped weight; a declared field that cannot be a
    weight in `[0.0, 1.0]` is a configuration error rather than a silent
    fallback, because a dropped weight would change the ranking invisibly.
    """

    declared = {
        field_name: values[config_name]
        for config_name, field_name in WIKI_FIELD_WEIGHT_CONFIG_NAMES.items()
        if config_name in values
    }
    return WikiFieldWeights.model_validate(declared)


__all__ = [
    "WIKI_FIELD_WEIGHT_CONFIG_NAMES",
    "read_wiki_field_weights",
]
