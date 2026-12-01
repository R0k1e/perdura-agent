"""YAML boundary for one memory document's frontmatter.

Round-tripping another producer's frontmatter is what this module exists for:
keys keep their order and values keep their form. Date-shaped scalars stay the
scalars they were written as, because loading them into `date` objects would
re-emit them quoted and silently change what the next reader of that file sees.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime

import yaml
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.plugin.memory_records import FrozenMemoryValue

_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"


class _MemoryYamlLoader(yaml.SafeLoader):
    """Safe loader that leaves a date-shaped scalar as the string it was written as."""


class _MemoryYamlDumper(yaml.SafeDumper):
    """Safe dumper that emits a date-shaped string plainly, as its producer wrote it."""


for _yaml_class in (_MemoryYamlLoader, _MemoryYamlDumper):
    _yaml_class.yaml_implicit_resolvers = {
        first_character: [
            (tag, regexp) for tag, regexp in resolvers if tag != _TIMESTAMP_TAG
        ]
        for first_character, resolvers in _yaml_class.yaml_implicit_resolvers.items()
    }


def freeze_value(value: object) -> FrozenMemoryValue:
    """Convert one loaded YAML value into the immutable memory value shape."""

    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, bytes | bytearray):
        raise OperationRefused(
            "memory: binary values are not part of the memory format, so a "
            "frontmatter value cannot be bytes.",
            details={"length": len(value)},
        )
    if isinstance(value, Mapping):
        return {str(key): freeze_value(item) for key, item in value.items()}
    if isinstance(value, Sequence):
        return tuple(freeze_value(item) for item in value)
    raise OperationRefused(
        "memory: frontmatter values must be text, numbers, booleans, lists or "
        "mappings of those.",
        details={"actual_type": type(value).__name__},
    )


def load_frontmatter(block: str) -> Mapping[str, FrozenMemoryValue]:
    """Load one frontmatter block, preserving key order and unknown keys."""

    document = _load_yaml(block)
    if document is None:
        return {}
    if not isinstance(document, Mapping):
        raise OperationRefused(
            "memory: the frontmatter must be a YAML mapping of keys to values.",
            details={"actual_type": type(document).__name__, "block": block[:200]},
        )
    return {str(key): freeze_value(value) for key, value in document.items()}


def dump_frontmatter(data: Mapping[str, FrozenMemoryValue]) -> str:
    """Render one frontmatter mapping in the order its keys were given."""

    return yaml.dump(
        {key: _thaw_value(value) for key, value in data.items()},
        Dumper=_MemoryYamlDumper,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
    )


def _load_yaml(block: str) -> object:
    loader = _MemoryYamlLoader(block)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _thaw_value(value: FrozenMemoryValue) -> object:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    return {key: _thaw_value(item) for key, item in value.items()}


__all__ = ["dump_frontmatter", "freeze_value", "load_frontmatter"]
