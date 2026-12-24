"""The configurations Inferences name, each kept once as a body and its parts."""

from __future__ import annotations

from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.rows import (
    CONFIGURATION,
    CONFIGURATION_PART,
    ContextTransaction,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.run.configuration_parts import (
    configuration_parts,
    stored_configuration,
)
from perdura.kernel.run.configuration_storage import configuration_ref
from pydantic import JsonValue


def keep_configuration(
    tx: ContextTransaction, configuration: ResolvedContext
) -> RunConfigurationRef:
    """Keep the body an Inference names, once however many name it."""

    reference = configuration_ref(configuration)
    if tx.get(CONFIGURATION, reference.sha256) is None:
        tx.put(
            stored_configuration(configuration), *configuration_parts((configuration,))
        )
    return reference


def kept_configuration(
    rows: RowReader, reference: RunConfigurationRef
) -> ResolvedContext:
    """The configuration an Inference was given, as it was written."""

    held = rows.get(CONFIGURATION, reference.sha256)
    if held is None:
        raise ValueError(
            f"The configuration of an Inference is absent; sha256={reference.sha256}"
        )
    if isinstance(held, ResolvedContext):
        return held

    def part(digest: str) -> JsonValue:
        row = rows.get(CONFIGURATION_PART, digest)
        if row is None:
            raise ValueError(f"A configuration part is absent; sha256={digest}")
        return row.value

    return held.hydrate(part)


__all__ = ["keep_configuration", "kept_configuration"]
