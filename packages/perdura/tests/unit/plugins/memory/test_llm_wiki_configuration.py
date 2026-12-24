"""The LLM-Wiki configuration surface, from manifest field to ranking effect.

Every recall value and every ranking weight is declared in the shipped
manifest, so the panel can edit it; the names the composition root and the
store read must be exactly those names, and editing one must change what the
store returns.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import (
    builtin_implementations,
    builtin_plugin_package_snapshot,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.infra.runtime.execution.memory_runtimes import (
    RECALL_POLICY_CONFIG_NAMES,
)
from perdura.kernel.memory.message_recall import MemoryRecallPolicy
from perdura.plugins.builtin.llm_wiki.config_provider import LLMWikiPluginConfigProvider
from perdura.plugins.builtin.llm_wiki.format import serialize_document
from perdura.plugins.builtin.llm_wiki.models import WikiFieldWeights
from perdura.plugins.builtin.llm_wiki.runtime_settings import (
    WIKI_FIELD_WEIGHT_CONFIG_NAMES,
    read_wiki_field_weights,
)


def _manifest() -> PluginManifest:
    packages = [
        package
        for package in builtin_plugin_package_snapshot()
        if package.manifest.name == "llm-wiki"
    ]
    if len(packages) != 1:
        raise AssertionError(f"expected one llm_wiki package; found {len(packages)}")
    return packages[0].manifest


def _declared_names() -> frozenset[str]:
    return frozenset(field.name for field in _manifest().config.optional)


def test_the_manifest_declares_every_recall_value_and_weight() -> None:
    assert _declared_names() == frozenset(RECALL_POLICY_CONFIG_NAMES).union(
        WIKI_FIELD_WEIGHT_CONFIG_NAMES
    )


def test_declared_names_map_onto_the_types_that_consume_them() -> None:
    assert set(RECALL_POLICY_CONFIG_NAMES.values()) == set(
        MemoryRecallPolicy.model_fields
    )
    assert set(WIKI_FIELD_WEIGHT_CONFIG_NAMES.values()) == set(
        WikiFieldWeights.model_fields
    )


def test_the_weights_are_named_after_the_record_fields_they_rank() -> None:
    """`type` and `path` are the record's own words; nothing spells them twice."""

    assert set(WIKI_FIELD_WEIGHT_CONFIG_NAMES) == {
        "weight_title",
        "weight_tags",
        "weight_path",
        "weight_description",
        "weight_body",
        "weight_type",
        "weight_resource",
    }


def test_the_shipped_defaults_are_the_values_the_code_applies() -> None:
    defaults = {field.name: field.default for field in _manifest().config.optional}
    policy = MemoryRecallPolicy.model_validate(
        {
            field_name: defaults[config_name]
            for config_name, field_name in RECALL_POLICY_CONFIG_NAMES.items()
        }
    )

    assert policy == MemoryRecallPolicy()
    assert read_wiki_field_weights(defaults) == WikiFieldWeights()


def test_normalize_coerces_declared_text_and_refuses_the_rest() -> None:
    provider = LLMWikiPluginConfigProvider()
    manifest = _manifest()

    normalized = provider.normalize(
        manifest=manifest,
        values={"recall_hit_limit": "5", "weight_body": "0.9"},
    )

    assert normalized.payload == {"recall_hit_limit": 5, "weight_body": 0.9}
    with pytest.raises(ValueError, match="Unknown plugin config fields"):
        provider.normalize(manifest=manifest, values={"weight_nothing": "1"})
    with pytest.raises(ValueError, match="'recall_hit_limit' expects"):
        provider.normalize(manifest=manifest, values={"recall_hit_limit": "many"})
    with pytest.raises(ValueError, match="less than or equal to 1"):
        provider.normalize(manifest=manifest, values={"weight_body": "4"})
    with pytest.raises(ValueError, match="Unknown plugin config fields"):
        provider.normalize(manifest=manifest, values={"index_char_limit": "10"})


def test_a_key_the_manifest_no_longer_declares_fails_loudly() -> None:
    """The rename carries no alias: a stale `weight_kind` is refused, not ignored."""

    provider = LLMWikiPluginConfigProvider()

    with pytest.raises(ValueError, match="Unknown plugin config fields"):
        provider.normalize(manifest=_manifest(), values={"weight_kind": "0.5"})
    with pytest.raises(ValueError, match="Unknown plugin config fields"):
        provider.normalize(manifest=_manifest(), values={"weight_concept_id": "0.5"})
    with pytest.raises(ValueError, match="Unknown plugin config fields"):
        provider.normalize(
            manifest=_manifest(), values={"recall_excerpt_char_limit": "120"}
        )


def _corpus(root: Path) -> None:
    records = (
        MemoryRecord(
            path="a-titled.md",
            type="insight",
            title="deploy",
            content="unrelated prose",
        ),
        MemoryRecord(
            path="b-bodied.md",
            type="insight",
            title="unrelated",
            content="deploy",
        ),
    )
    for record in records:
        file_path = root / record.path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(serialize_document(record), encoding="utf-8")


def _order(store: AuthorizedMemoryStore) -> tuple[str, ...]:
    hits = asyncio.run(store.search("deploy", limit=10))
    return tuple(hit.record.path for hit in hits)


def test_raising_the_body_weight_changes_the_ranking() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "memory"
        root.mkdir(parents=True)
        _corpus(root)
        shipped = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        reweighted = shipped.with_plugin_configuration(
            {"weight_title": "0.2", "weight_body": "1.0"}
        )

        assert _order(shipped) == ("a-titled.md", "b-bodied.md")
        assert _order(reweighted) == ("b-bodied.md", "a-titled.md")
