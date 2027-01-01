"""What a diagnostic bundle needs of one Context, in one answer.

A bundle reads a store on a connection of its own, so its question goes through
the whole history without holding up the Context.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    inference_public_id,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD, INFERENCE, context_of
from perdura.kernel.messaging.rows import RowPage
from perdura.primitive.identities import LogPosition


@dataclass(frozen=True)
class BundledContext:
    """The executions of one Context at `position`, by the address people use."""

    metadata: ContextMetadata
    position: LogPosition
    # Oldest first.
    origins: Mapping[str, ContextInferenceOrigin]
    # The execution of each CodeRun that has one.
    execution_of: Mapping[str, str]


def bundled_context(rows: ContextRows) -> BundledContext:
    admitted = sorted(
        (row for _number, row in rows.sound(INFERENCE, RowPage())),
        key=lambda item: float(item.admitted_at),
    )
    return BundledContext(
        metadata=context_of(rows),
        position=rows.position,
        origins={
            str(inference_public_id(item.origin)): item.origin
            for item in admitted
            if item.lifecycle is not None
        },
        execution_of={
            str(record.code_run_id): str(execution)
            for record in rows.all(CODE_RUN_RECORD)
            if (execution := record.run_id or record.inference_id) is not None
        },
    )


__all__ = ["BundledContext", "bundled_context"]
