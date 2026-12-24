"""Context owner faults and cancellation fence native Inferences and their code.

Each test drives a native Host with a scripted provider: an Inference asks the
model, its code runs as a CodeRun, and what the Context committed is read back.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from time import time
from zipfile import ZipFile

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.observability import InterruptedCallReason
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.coderun.code_residency import ContextCodeRuntimeFactory
from perdura.infra.diagnostics.bundle import write_inference_diagnostic_bundle
from perdura.infra.inbox.scheduler import ExecuteCodeRun
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_workspace_root,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.execution import code_inference
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.code_run_definitions import (
    CANCEL_CODE_RUN,
    END_INFERENCE,
    CancelCodeRun,
    CodeRunCancelRequested,
    EndInference,
    InferenceEnded,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
    CodeRunSubmission,
    InferencePhase,
    inference_public_id,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.entries import inbox_entries_named
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.sdk import ContextId as PublicContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]

# The code waits until the test lets it end, inside the Context's Workspace.
_WAIT_FOR_RELEASE = (
    "import asyncio\n"
    "from pathlib import Path\n"
    "while not Path('release').exists():\n"
    "    await asyncio.sleep(0.05)\n"
    "'released'"
)


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:owner-recovery"),
    )


def _phase(state: ContextState) -> InferencePhase | None:
    (admission,) = state.code_runs.admissions
    assert admission.lifecycle is not None
    return admission.lifecycle.phase


def _both_ended(state: ContextState) -> bool:
    """The recovered Inference and the one its code's settlement woke ended."""

    admissions = state.code_runs.admissions
    return (
        len(admissions) == 2
        and all(
            item.lifecycle is not None
            and item.lifecycle.phase is InferencePhase.SUCCEEDED
            for item in admissions
        )
        and state.code_runs.active_inference() is None
    )


def _runtime(host: LaneHost) -> ContextHostRuntime:
    runtime = host_server_state(host.app).services.runtime
    assert isinstance(runtime, ContextHostRuntime)
    return runtime


async def test_a_reply_after_a_cancel_does_not_continue_the_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model answers an Inference the person cancelled while it asked."""

    script = (code_tool_turn("Add.", "total = 3\ntotal"), "Three.")
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        inference.hold_first_response()
        try:
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                owner = ContextId(context)
                server = host_server_state(host.app)
                runtime = _runtime(host)
                await post_directed_message(host, context, "Add one and two")
                assert await anyio.to_thread.run_sync(
                    inference.first_response_requested.wait, 60.0
                )
                asking = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda snapshot: snapshot.code_runs.active_inference()
                    is not None,
                    what="the Inference to ask the model",
                )
                admission = asking.code_runs.active_inference()
                assert admission is not None
                (
                    await host.sdk.contexts.cancel(
                        PublicContextId(context),
                        PublicContextControlRequest(
                            expected_revision=asking.record.control_revision
                        ),
                        idempotency_key=IdempotencyKey("cancel-the-asking-inference"),
                    )
                ).unwrap()
                cancelled = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda snapshot: _phase(snapshot)
                    is InferencePhase.CANCELLED,
                    what="the Inference to be cancelled",
                )
                inference.release_first_response()
                # The reply the cancelled Inference asked for is a stale
                # continuation: it cannot end, or go on with, that Inference.
                stale = Command(
                    command_id=CommandId("stale-inference-reply"),
                    name=END_INFERENCE,
                    data=EndInference(
                        ended=InferenceEnded(
                            context_id=owner,
                            inference_id=admission.origin.operation_id,
                            goal_revision=cancelled.code_runs.goal_revision.value,
                            inference_origin=admission.origin,
                            provider_completion=ModelCompletion(
                                content="Three.",
                                finish_reason="stop",
                                usage=UsageMetrics(),
                            ).model_dump(mode="json"),
                            inference_turn=0,
                        ),
                        message_id=MessageId("stale-inference-reply"),
                        occurred_at=OccurredAt(time()),
                        source=_source(),
                    ),
                )
                with pytest.raises(ContextCommandRefused):
                    await runtime.commands.submit(
                        owner, stale, deadline=actor_test_deadline()
                    )
                assert (
                    await runtime.read_command_receipt(owner, stale.command_id) is None
                )
                after = await runtime.current(owner)
                assert after.code_runs == cancelled.code_runs
        finally:
            inference.release_first_response()
        assert after.runs == ()
        # The cancel recorded the call it cut, which neither ran code nor answered.
        (cut,) = after.code_runs.turns
        assert cut.code_run_id is None
        assert cut.failure_codes == (InterruptedCallReason.INTERRUPTED,)
        assert not after.code_runs.pending
        assert not after.code_runs.settled
        assert len(inference.received_payloads) == 1


async def test_an_owner_fault_closes_its_code_then_recovery_settles_what_was_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[ContextId] = []
    entered = anyio.Event()
    closed = anyio.Event()
    open_residency = ContextCodeRuntimeFactory.__call__

    @asynccontextmanager
    async def observed_residency(
        self: ContextCodeRuntimeFactory,
        submission: CodeRunSubmission,
        *,
        file_policy: CurrentFilePolicy,
    ) -> AsyncIterator[ExecuteCodeRun]:
        opened.append(submission.context_id)
        try:
            async with open_residency(
                self, submission, file_policy=file_policy
            ) as execute:
                entered.set()
                yield execute
        finally:
            closed.set()

    monkeypatch.setattr(ContextCodeRuntimeFactory, "__call__", observed_residency)
    cancel_id = CommandId("cancel-the-waiting-code")
    async with scripted_inference(
        tmp_path, monkeypatch, (code_tool_turn("Wait.", _WAIT_FOR_RELEASE),)
    ):
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            owner = ContextId(context)
            runtime = _runtime(host)
            await post_directed_message(host, context, "Wait for the release")
            before = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.running),
                what="the code to run",
            )
            (claim,) = before.code_runs.running
            # The code runs in its residency before the owner faults.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
            with sqlite_transaction(context_store_path(tmp_path, owner)) as connection:
                connection.execute(
                    "CREATE TRIGGER reject_actor_state_root BEFORE UPDATE ON actor_state_root BEGIN SELECT RAISE(ABORT, 'injected owner commit failure'); END"
                )
            with pytest.raises(ActorFaultedError):
                await runtime.commands.submit(
                    owner,
                    Command(
                        command_id=cancel_id,
                        name=CANCEL_CODE_RUN,
                        data=CancelCodeRun(
                            cancellation=CodeRunCancelRequested(
                                code_run_id=claim.code_run_id,
                                context_id=owner,
                                reason="The owner faults before this commits.",
                            ),
                            message_id=MessageId("cancel-the-waiting-code"),
                            occurred_at=OccurredAt(time()),
                            source=_source(),
                        ),
                    ),
                    deadline=actor_test_deadline(),
                )
            with pytest.raises(ContextRuntimeUnavailableError):
                await runtime.snapshot(owner)
            # The code ends after the fault; its result has no owner to commit
            # to, and the owner's code residency is closed.
            (context_workspace_root(tmp_path, owner) / "release").touch()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await closed.wait()
            assert opened == [owner]
        with sqlite_transaction(context_store_path(tmp_path, owner)) as connection:
            connection.execute("DROP TRIGGER reject_actor_state_root")

    async with scripted_inference(
        tmp_path,
        monkeypatch,
        ("The wait was interrupted.", "The code was interrupted."),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            runtime = _runtime(host)
            await runtime.snapshot(owner)
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=_both_ended,
                what="the recovered Inference and the one reading its code to end",
            )
            assert await runtime.read_command_receipt(owner, cancel_id) is None
        assert len(inference.received_payloads) == 2
    # Recovery settles the code from what the owner committed: the code
    # was running, and its uncommitted result is not taken as its outcome.
    (settlement,) = settled.code_runs.settled
    assert settlement.claim == claim
    assert settlement.outcome is CodeRunOutcome.INTERRUPTED
    assert not settled.code_runs.running
    assert not settled.code_runs.pending
    # The window the recovered Inference waited in closed with the Host, so
    # it goes on with the code in the background, and the settlement wakes
    # the next Inference.
    assert not settlement.claimed_inline and settlement.wakes
    (recovered, reading) = settled.code_runs.admissions
    assert recovered.origin == before.code_runs.admissions[0].origin
    (frame,) = inbox_entries_named(settled, CODE_RUN_SETTLED)
    assert reading.origin.input_message_id == frame.meta.id
    assert settled.runs == ()
    # The code did not run again.
    assert opened == [owner]

    async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
        async with open_lane_host(tmp_path) as host:
            reopened = await _runtime(host).current(owner)
            assert reopened.code_runs == settled.code_runs
        assert inference.request_count == 0


async def test_diagnosis_archive_contains_the_recorded_internal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = "The test inference could not record its prompt"

    async def failing_record(*_args: object, **_request: object) -> None:
        raise ValueError(reason)

    monkeypatch.setattr(code_inference, "record_inference_prompt", failing_record)
    async with scripted_inference(
        tmp_path, monkeypatch, ("Never asked.",)
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Add one and two")
            state = await _runtime(host).current(ContextId(context))
        assert inference.received_payloads == []

    (admission,) = state.code_runs.admissions
    assert admission.lifecycle is not None
    assert admission.lifecycle.phase is InferencePhase.FAILED
    failure = admission.lifecycle.failure
    assert failure is not None
    summary = failure.developer.summary
    assert reason in summary
    inference_id = inference_public_id(admission.origin)
    archive = tmp_path / "diagnosis.zip"
    await anyio.to_thread.run_sync(
        write_inference_diagnostic_bundle,
        tmp_path,
        ContextId(context),
        InferenceAddress(inference_id),
        archive,
    )
    with ZipFile(archive) as export:
        manifest = json.loads(export.read("manifest.json"))
        messages = [
            json.loads(line) for line in export.read("messages.jsonl").splitlines()
        ]
    assert manifest["context_id"] == context
    assert manifest["run_id"] == str(inference_id)
    failure_records = [
        recorded["developer"]["summary"]
        for message in messages
        if (recorded := message["message"]["data"].get("failure"))
    ]
    assert summary in failure_records
