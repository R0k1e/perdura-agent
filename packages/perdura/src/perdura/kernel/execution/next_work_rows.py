"""Whether a Context can work on an input that is about to be stored."""

from __future__ import annotations

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.flag_rows import Arriving, arriving_flags
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import (
    CONFIGURATION,
    MESSAGE,
    NOTE,
    TURN,
    last_inference,
    latest,
)
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.execution.current_state_rows import (
    StateReading,
    current_state_entries,
)
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.run.configuration_storage import configuration_ref


def read_what_answers(
    rows: RowReader,
    arriving: Arriving,
    lineage: ContextLineage,
    *,
    defaults: ExecutionSettings | ResolvedSettings,
) -> bool:
    """Read each row the Inference that answers this input will read.

    A damaged one raises here, before the input is stored. Any other damaged
    row, such as an old message or the configuration of an earlier Inference,
    is not read and blocks nothing. False when no Inference answers the input.
    """

    flags = arriving_flags(
        rows,
        arriving,
        instance=RequestFlags(sandbox=lineage.sandbox, approval=lineage.approval),
    )
    if flags is None:
        return False
    # Its admission takes the last Inference's Skills and every waiting input,
    # and its end adds to the notes.
    last_inference(rows)
    rows.all(NOTE)
    for entry in sound_inputs(rows, "unclaimed"):
        rows.get(MESSAGE, str(entry.source_message_id))
    # Its prompt.
    latest(rows, TURN)
    read_sections(rows)
    current_state_entries(StateReading(rows))
    # The configuration it names is stored once and read back when it starts.
    reference = configuration_ref(
        resolve_context(
            lineage,
            defaults=defaults,
            run_sandbox=flags.sandbox,
            run_approval=flags.approval,
        )
    )
    if rows.get(CONFIGURATION, reference.sha256) is not None:
        kept_configuration(rows, reference)
    return True


__all__ = ["read_what_answers"]
