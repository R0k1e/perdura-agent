"""The reviewed shapes of the rows and core Messages a store holds.

A row's body and the payload of a core `MessageDefinition` are the same kind of
claim: a reviewed digest of the shape this build writes. Each object's module
declares its own rows, by the name of their kind, and its Messages; this module
joins them. The declarations describe the current form only, and supply no
reader for what an earlier release wrote.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests import (
    context_channel,
    context_code_run,
    context_configuration,
    context_declaration,
    context_inbox,
    context_inference,
    context_legacy_execution,
    context_message,
    context_metadata,
    context_namespace,
    context_operation,
    context_resource,
    context_section,
    context_subscription,
    context_value,
    context_work,
    instance,
    lookups,
)
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

_OBJECTS: tuple[Mapping[MessageName, PersistedStructure], ...] = (
    context_metadata.STRUCTURES,
    context_declaration.STRUCTURES,
    context_section.STRUCTURES,
    context_namespace.STRUCTURES,
    context_channel.STRUCTURES,
    context_message.STRUCTURES,
    context_inbox.STRUCTURES,
    context_inference.STRUCTURES,
    context_code_run.STRUCTURES,
    context_operation.STRUCTURES,
    context_work.STRUCTURES,
    context_subscription.STRUCTURES,
    context_resource.STRUCTURES,
    context_value.STRUCTURES,
    context_legacy_execution.STRUCTURES,
    instance.STRUCTURES,
)


def _joined[NameT: str](
    declared: Iterable[Mapping[NameT, PersistedStructure]],
) -> dict[NameT, PersistedStructure]:
    joined: dict[NameT, PersistedStructure] = {}
    for structures in declared:
        repeated = joined.keys() & structures.keys()
        if repeated:
            raise ValueError(
                "A persisted structure is declared by more than one object; "
                f"names={sorted(str(name) for name in repeated)!r}"
            )
        joined.update(structures)
    return joined


PERSISTED_STRUCTURES = _joined(_OBJECTS)
CONTEXT_ROW_STRUCTURES = _joined(
    (
        context_metadata.ROWS,
        context_declaration.ROWS,
        context_section.ROWS,
        context_namespace.ROWS,
        context_channel.ROWS,
        context_message.ROWS,
        context_inbox.ROWS,
        context_inference.ROWS,
        context_code_run.ROWS,
        context_operation.ROWS,
        context_work.ROWS,
        context_subscription.ROWS,
        context_resource.ROWS,
        context_value.ROWS,
        context_configuration.ROWS,
    )
)
INSTANCE_ROW_STRUCTURES = instance.ROWS
LOOKUP_STRUCTURES = {
    (scope, kind): structure
    for scope, declared in (
        ("context", lookups.CONTEXT_LOOKUPS),
        ("instance", lookups.INSTANCE_LOOKUPS),
    )
    for kind, structure in declared.items()
}

__all__ = [
    "CONTEXT_ROW_STRUCTURES",
    "INSTANCE_ROW_STRUCTURES",
    "LOOKUP_STRUCTURES",
    "PERSISTED_STRUCTURES",
    "PersistedStructure",
]
