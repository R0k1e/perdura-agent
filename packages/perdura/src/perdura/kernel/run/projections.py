"""One Step's canonical execution facts under its exact Context and Run."""

from __future__ import annotations

from perdura.abi.execution.reference_input import (
    StepReferenceInput,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.execution.code_history_compaction import CodeHistoryCompactionPlan
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, model_validator


class StepProjectionFacts(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", revalidate_instances="always"
    )
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    seq: StepSeq
    attempt: AttemptOrdinal
    started_message_id: MessageId
    started_at: OccurredAt
    inbox_message_ids: tuple[MessageId, ...]
    wake_message_ids: tuple[MessageId, ...] = ()
    work_item_ids: tuple[WorkItemId, ...] = ()
    mode: StepMode = StepMode.NORMAL
    retained_turn_window: RetainedTurnWindow | None = None
    code_history_compaction: CodeHistoryCompactionPlan | None = None
    reference_inputs: tuple[StepReferenceInput, ...] = ()
    terminal_message_id: MessageId | None = None
    terminal_at: OccurredAt | None = None
    terminal: StepTerminal | None = None
    # The Context namespace head this Step's generation replaced; the lineage
    # is the head walked through these links.
    namespace_predecessor: NamespaceLineageEntry | None = None


class StepProjection(StepProjectionFacts):
    execution: StepExecutionRecord | None = None

    @model_validator(mode="after")
    def _require_complete_terminal(self) -> StepProjection:
        if self.work_item_ids != tuple(sorted(set(self.work_item_ids))):
            raise ValueError("Step Work identities must be unique and ordered")
        if (self.terminal is None) != (self.terminal_message_id is None) or (
            self.terminal is None
        ) != (self.terminal_at is None):
            raise ValueError(
                "Step terminal requires its committed identity and timestamp"
            )
        if self.execution is not None:
            if self.terminal is None:
                raise ValueError("Recorded execution requires a terminal Step")
            runtime = self.execution.runtime_context.decode()
            if (
                runtime.context_id != self.context_id
                or runtime.run_id != self.run_id
                or runtime.step_id != self.step_id
                or runtime.step != self.seq
            ):
                raise ValueError(
                    "Recorded Step execution must retain all four exact origin identities"
                )
            if runtime.context.reference_inputs != self.reference_inputs:
                raise ValueError(
                    "Step runtime references must equal its admitted input versions"
                )
            expected = (
                self.terminal.output
                if self.terminal.kind is StepTerminalKind.COMPLETED
                else self.terminal.execution_result
            )
            if self.execution.execution_result != expected:
                raise ValueError(
                    "Step terminal output must equal its recorded execution result"
                )
        elif self.terminal is not None and self.terminal.execution_result is not None:
            raise ValueError("A Step execution result requires recorded execution")
        if self.namespace_predecessor is not None and (
            self.terminal is None or self.terminal.namespace_manifest_sha256 is None
        ):
            raise ValueError(
                "A namespace predecessor belongs to a generation-bearing terminal Step"
            )
        return self
