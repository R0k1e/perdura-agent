"""Closing ends the own Inference through real Context Actor transactions."""

from functools import partial
from pathlib import Path

import pytest
from helpers.active_inference import admit_active_inference
from helpers.context_view import view_context
from helpers.native_external_runs import native_external_runs
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.context_run_closing import ContextRunClosing
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.lifecycle_commands import (
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)


class _ExecutionWake:
    def __init__(self) -> None:
        self.owners: list[ContextId] = []

    async def start(self, context_id: ContextId) -> None:
        self.owners.append(context_id)


@pytest.mark.parametrize("settles_before_cancel", [True, False])
async def test_close_rereads_the_exact_inference_after_cancellation_is_refused(
    tmp_path: Path, settles_before_cancel: bool
) -> None:
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test.close-race"),
    )
    async with native_external_runs(tmp_path) as opened:
        owner, admission = await admit_active_inference(opened)
        inference_id = admission.origin.operation_id
        before = await view_context(opened.contexts, owner)
        await opened.commands.submit(
            owner,
            Command(
                command_id=CommandId("request-racing-close"),
                name=REQUEST_CONTEXT_CLOSE,
                data=RequestContextClose(
                    context_id=owner,
                    expected_revision=before.record.revision,
                    message_id=MessageId("racing-close-requested"),
                    occurred_at=OccurredAt(6),
                    source=source,
                ),
            ),
            deadline=create_local_deadline(5),
        )
        closing_state = await view_context(opened.contexts, owner)
        refusal = ContextCommandRefused("The cancellation was refused")
        failure = RunFailure(
            category=ErrorCategory.POLICY_DENIED,
            developer=DeveloperDiagnostic(summary="Ended before close"),
            agent_sentence="Ended before close",
            exit_code=1,
        )

        class InterleavedCloseCommands:
            async def submit_held(
                self,
                context_id: ContextId,
                command: Command,
                *,
                deadline: LocalDeadline,
            ) -> AppendReceipt:
                assert command.name == TERMINATE_INFERENCE
                if not settles_before_cancel:
                    raise refusal
                # The Inference can end on its own while close holds admission.
                await opened.contexts.submit(
                    context_id,
                    Command(
                        command_id=CommandId("ended-before-close-cancel"),
                        name=TERMINATE_INFERENCE,
                        data=TerminateInference(
                            context_id=owner,
                            inference_id=inference_id,
                            phase=InferencePhase.FAILED,
                            failure=failure,
                            message_id=MessageId("ended-before-close-cancel"),
                            occurred_at=OccurredAt(7),
                            source=source,
                        ),
                    ),
                    deadline=deadline,
                )
                return await opened.commands.submit_held(
                    context_id, command, deadline=deadline
                )

        wake = _ExecutionWake()
        closing = ContextRunClosing(
            contexts=opened.contexts,
            directory=lambda: opened.instance.state.contexts,
            commands=InterleavedCloseCommands(),
            coordinator=opened.coordinator,
            execution=wake,
            deadline=partial(create_local_deadline, 5),
            clock=lambda: OccurredAt(8),
        )
        if not settles_before_cancel:
            with pytest.raises(ContextCommandRefused) as raised:
                await closing(owner)
            assert raised.value is refusal
            assert await view_context(opened.contexts, owner) == closing_state
            assert wake.owners == []
            return

        await closing(owner)
        settled = await view_context(opened.contexts, owner)
        assert settled.active_inference is None
        ended = settled.find_inference(inference_id)
        assert ended is not None and ended.lifecycle is not None
        assert ended.lifecycle.phase is InferencePhase.FAILED
        assert ended.lifecycle.failure == failure
        await closing(owner)
        assert await view_context(opened.contexts, owner) == settled
        assert wake.owners == [owner, owner]
