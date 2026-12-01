"""One digest of the Message definitions a registry decodes history with.

Retained Messages never change, so whether they decode depends only on the
definitions that decode them. A store records this digest beside the position
its history was last checked through, and a later check with the same digest
starts after that position instead of decoding the whole history again.
"""

from functools import cache
from hashlib import sha256

from perdura.abi.notice.json_migration import JsonMigrationChain
from perdura.abi.notice.message_definition import MessageDefinition
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.json import canonical_json
from pydantic import BaseModel

from .definition_registry import MessageDefinitionRegistry
from .payload_digest import structure_digest

_DIGESTS: DerivedIndex[MessageDefinitionRegistry, str] = DerivedIndex()


def definitions_digest(registry: MessageDefinitionRegistry) -> str:
    """The digest of every definition of one closed registry."""

    return _DIGESTS.of(registry, lambda: _digest(registry.definitions()))


def _digest(definitions: tuple[MessageDefinition, ...]) -> str:
    lines = sorted(
        "\0".join(
            (
                str(definition.name),
                definition.scope.value,
                str(definition.schema_version),
                _payload_digest(definition),
                _migration_digest(definition.migration_chain),
            )
        )
        for definition in definitions
    )
    return sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _payload_digest(definition: MessageDefinition) -> str:
    payload = definition.payload
    if isinstance(payload, type):
        return _model_digest(payload)
    return sha256(canonical_json(payload.json_schema()).encode("utf-8")).hexdigest()


@cache
def _model_digest(payload: type[BaseModel]) -> str:
    return structure_digest(payload)


def _migration_digest(chain: JsonMigrationChain | None) -> str:
    if chain is None:
        return ""
    return canonical_json(
        {
            "owner": chain.owner,
            "version_field": chain.version_field,
            "baseline": int(chain.baseline),
            "current": int(chain.current),
            "steps": [
                {
                    "from": int(step.from_version),
                    "to": int(step.to_version),
                    "removes": sorted(str(path) for path in step.removes),
                    "introduces": sorted(str(path) for path in step.introduces),
                    "migrate": None
                    if step.migrate is None
                    else getattr(step.migrate, "__qualname__", repr(step.migrate)),
                }
                for step in chain.steps
            ],
        }
    )


__all__ = ["definitions_digest"]
