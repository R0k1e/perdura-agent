"""Closing reconciles all own Runs through real Context Actor transactions."""

from functools import partial
from pathlib import Path

import pytest
from helpers.active_inference import admit_active_inference
from helpers.context_execution import read_responsible
from helpers.historical_step_commands import (
    START_RUN,
    RunOpeningFacts,
    StartRun,
    opening_brief_message_ids,
)
from helpers.native_external_runs import historical_external_runs
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.context_run_closing import ContextRunClosing
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.commands import AdmitRun, ContextCommandRefused
from perdura.kernel.context.definitions import ADMIT_RUN
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.lifecycle_commands import (
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.models import (
    CancellationMode,
    ErrorCategory,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.commands import CancelRun
from perdura.kernel.run.definitions import CANCEL_RUN
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)


class _ExecutionWake:
    def __init__(self) -> None:
        self.owners: list[ContextId] = []

    async def start(self, context_id: ContextId) -> None:
        self.owners.append(context_id)


async def test_close_gracefully_cancels_each_nonterminal_own_run_once(
    tmp_path: Path,
) -> None:
    owner = ContextId("personal")
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test.close"),
    )
    async with historical_external_runs(tmp_path) as opened:

        async def admit(identity: str) -> None:
            current = await opened.contexts.snapshot(owner)
            lineage = ContextLineage(nodes=(current.record,))
            await opened.contexts.submit(
                owner,
                Command(
                    command_id=CommandId(f"admit-{identity}"),
                    name=ADMIT_RUN,
                    data=AdmitRun(
                        invocation=RunInvocation(
                            context_id=owner,
                            run_id=RunId(identity),
                            operation_id=OperationId(f"invoke-{identity}"),
                        ),
                        lineage=lineage,
                        configuration=resolve_context(lineage),
                        responsible=read_responsible(current),
                        message_id=MessageId(f"admitted-{identity}"),
                        occurred_at=OccurredAt(3),
                        source=source,
                        system_recovery_ceiling=3,
                    ),
                ),
                deadline=create_local_deadline(5),
            )

        await admit("running")
        await opened.contexts.submit(
            owner,
            Command(
                command_id=CommandId("start-running"),
                name=START_RUN,
                data=StartRun(
                    context_id=owner,
                    run_id=RunId("running"),
                    message_id=MessageId("started-running"),
                    occurred_at=OccurredAt(4),
                    source=source,
                    opening_facts=RunOpeningFacts(),
                    opening_brief_message_ids=opening_brief_message_ids(
                        CommandId("start-running")
                    ),
                ),
            ),
            deadline=create_local_deadline(5),
        )
        await admit("queued")
        await admit("settled")
        await opened.contexts.submit(
            owner,
            Command(
                command_id=CommandId("already-settled"),
                name=CANCEL_RUN,
                data=CancelRun(
                    context_id=owner,
                    run_id=RunId("settled"),
                    mode=CancellationMode.HARD,
                    message_id=MessageId("settled-hard"),
                    occurred_at=OccurredAt(5),
                    source=source,
                ),
            ),
            deadline=create_local_deadline(5),
        )
        before = await opened.contexts.snapshot(owner)
        await opened.contexts.submit(
            owner,
            Command(
                command_id=CommandId("request-close"),
                name=REQUEST_CONTEXT_CLOSE,
                data=RequestContextClose(
                    context_id=owner,
                    expected_revision=before.record.revision,
                    message_id=MessageId("closing"),
                    occurred_at=OccurredAt(6),
                    source=source,
                ),
            ),
            deadline=create_local_deadline(5),
        )
        wake = _ExecutionWake()
        closing = ContextRunClosing(
            contexts=opened.contexts,
            directory=lambda: opened.instance.state.contexts,
            commands=opened.commands,
            coordinator=opened.coordinator,
            execution=wake,
            deadline=partial(create_local_deadline, 5),
            clock=lambda: OccurredAt(7),
        )
        await closing(owner)
        settled = await opened.contexts.snapshot(owner)
        for identity in ("running", "queued"):
            run = run_by_id(settled, RunId(identity))
            assert run.phase is RunPhase.CANCELLED
            assert run.cancellation_mode is CancellationMode.GRACEFUL
        assert run_by_id(settled, RunId("settled")) == run_by_id(
            before, RunId("settled")
        )
        await closing(owner)
        retried = await opened.contexts.snapshot(owner)
        assert retried.log_position == settled.log_position
        assert retried.runs == settled.runs
        assert wake.owners == [owner, owner]


@pytest.mark.parametrize("settles_before_cancel", [True, False])
async def test_close_rereads_the_exact_inference_after_cancellation_is_refused(
    tmp_path: Path, settles_before_cancel: bool
) -> None:
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test.close-race"),
    )
    async with historical_external_runs(tmp_path) as opened:
        owner, admission = await admit_active_inference(opened)
        inference_id = admission.origin.operation_id
        before = await opened.contexts.snapshot(owner)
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
        closing_state = await opened.contexts.snapshot(owner)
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
            assert await opened.contexts.snapshot(owner) == closing_state
            assert wake.owners == []
            return

        await closing(owner)
        settled = await opened.contexts.snapshot(owner)
        assert settled.code_runs.active_inference() is None
        ended = settled.code_runs.inference_admission(inference_id)
        assert ended is not None and ended.lifecycle is not None
        assert ended.lifecycle.phase is InferencePhase.FAILED
        assert ended.lifecycle.failure == failure
        await closing(owner)
        assert await opened.contexts.snapshot(owner) == settled
        assert wake.owners == [owner, owner]
