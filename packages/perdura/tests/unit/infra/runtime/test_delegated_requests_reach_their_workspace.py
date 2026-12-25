"""Delegated work and code that needs a decision, through a Host's own services."""

from pathlib import Path
from time import time

import anyio
import pytest
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import (
    build_native_scheduler,
)
from helpers.python_values import encoded_python_value
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context_operations import (
    ContextDelegateRequest,
    ContextHostOperation,
)
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.app.code_run_submission import record_inference_end, submit_model_code
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.contracts.public.context_creation import ContextCreated
from perdura.infra.runtime.context_supervisor import (
    ContextSupervisor,
)
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.code_run_definitions import (
    SUBMIT_CODE_RUN,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeDecisionRequest,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceExecution,
)
from perdura.kernel.context.execution_input import pending_context_event_origins
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.received_message import ContextMessageReceived
from perdura.kernel.context.routing import DeliveryBasis
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import COMPLETE_WORK
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase, WorkReturn
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    WorkItemId,
)

_OWNER = ContextId("personal")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


def _now() -> OccurredAt:
    return OccurredAt(time())


async def _delegate_from_code(
    contexts: ContextSupervisor,
    conversation: ContextConversationDispatcher,
    claim: CodeRunClaim,
    identity: str,
    request: ContextDelegateRequest,
) -> WorkItemRecord:
    """Delegate through the operation a running CodeRun's syscall records."""

    now = OccurredAt(time())
    origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
    operation_id = OperationId(identity)
    await contexts.submit(
        claim.context_id,
        Command(
            command_id=CommandId(f"request-{identity}"),
            name=RECORD_OPERATION,
            data=RecordOperation(
                operation_id=operation_id,
                occurred_at=now,
                request=RecordSyscallRequest(
                    operation_id=operation_id,
                    context_id=claim.context_id,
                    run_id=None,
                    origin=origin,
                    request=SyscallRequest(
                        name=SyscallName(ContextHostOperation.DELEGATE),
                        arguments=request.model_dump(mode="json"),
                        result_authority=MessageAuthority.RUNTIME,
                    ),
                    message_id=MessageId(f"requested-{identity}"),
                    occurred_at=now,
                    deadline_at=None,
                    host_handle_source_operation_id=None,
                ),
            ),
        ),
        deadline=create_local_deadline(2),
    )
    await contexts.submit(
        claim.context_id,
        Command(
            command_id=CommandId(f"started-{identity}"),
            name=RECORD_OPERATION,
            data=RecordOperation(
                operation_id=operation_id,
                occurred_at=now,
                started=RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=MessageId(f"started-{identity}"),
                    occurred_at=now,
                ),
            ),
        ),
        deadline=create_local_deadline(2),
    )
    return await conversation.delegate_from_code_operation(
        claim.context_id, origin, operation_id, request
    )


@pytest.mark.parametrize("revise_goal", [False, True])
async def test_code_judgment_is_a_durable_context_input(
    tmp_path: Path, revise_goal: bool
) -> None:
    now = OccurredAt(time())
    command = Command(
        command_id=CommandId("submit-judgment"),
        name=SUBMIT_CODE_RUN,
        data=SubmitCodeRun(
            message_id=MessageId("submitted-judgment"),
            occurred_at=now,
            source=_SOURCE,
            submission=CodeRunSubmission(
                code_run_id=CodeRunId("judgment"),
                context_id=_OWNER,
                canonical_code="raise NeedsDecision('Pick a revision')",
                inputs=CodeRuntimePreparation(args=encoded_python_value({})),
            ),
        ),
    )

    async def execute(
        submission: CodeRunSubmission, claim: CodeRunClaim
    ) -> CodeRunSettlement:
        assert submission.code_run_id == claim.code_run_id
        return CodeRunSettlement(
            claim=claim,
            outcome=CodeRunOutcome.NEEDS_DECISION,
            decision=CodeDecisionRequest(reason="Pick a revision"),
        )

    async with native_external_runs(tmp_path) as opened:
        contexts = opened.contexts
        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            execute_code=execute,
        ) as execution:
            await execution.start(_OWNER)
            subscription = contexts.subscribe(_OWNER)
            try:
                await contexts.submit(
                    _OWNER, command, deadline=create_local_deadline(2)
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while True:
                        state = await contexts.current(_OWNER)
                        if state.code_runs.settled:
                            break
                        await subscription.receive()
            finally:
                await subscription.aclose()

    async with native_external_runs(tmp_path, recover=True) as opened:
        contexts = opened.contexts
        await contexts.submit(_OWNER, command, deadline=create_local_deadline(2))
        state = await contexts.snapshot(_OWNER)
        definitions = contexts.artifacts_for(_OWNER).message_definitions
        items = pending_context_event_origins(state, definitions)
        assert len(items) == 1
        frame = state.inbox.get(items[0].message_id)
        assert frame.meta.name == CODE_RUN_SETTLED
        assert len(state.code_runs.settled) == 1

        if revise_goal:
            await contexts.submit(
                _OWNER,
                Command(
                    command_id=CommandId("revise-before-code-judgment"),
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=_OWNER,
                        expected_revision=state.record.revision,
                        instructions="A different goal",
                        message_id=MessageId("code-judgment-goal-revised"),
                        occurred_at=OccurredAt(time()),
                        source=_SOURCE,
                    ),
                ),
                deadline=create_local_deadline(2),
            )
        for _ in range(2):
            await opened.conversation.dispatch_pending_context_conversation(_OWNER)
        admitted = await contexts.snapshot(_OWNER)
        judgment_wakes = admitted.code_runs.admissions_reading(frame.meta.id)
        assert len(judgment_wakes) == (0 if revise_goal else 1)
        assert admitted.code_runs.settled == state.code_runs.settled
        assert all(
            item.message_id != frame.meta.id
            for item in pending_context_event_origins(admitted, definitions)
        )


async def _complete_delegated(
    opened: NativeExternalRuns,
    workspace: ContextId,
    work_item_id: WorkItemId,
    value: str,
) -> None:
    """Complete a delegated WorkItem with its result, as its owner's code would."""

    await opened.commands.submit(
        workspace,
        Command(
            command_id=CommandId(f"complete-{work_item_id}"),
            name=COMPLETE_WORK,
            data=CompleteWorkItem(
                work_item_id=work_item_id,
                returned=WorkReturn(value=value),
                message_id=MessageId(f"completed-{work_item_id}"),
                occurred_at=_now(),
            ),
        ),
        deadline=create_local_deadline(2),
    )


_FIRST_ANCHOR, _SECOND_ANCHOR = (
    MessageId("request-invoices"),
    MessageId("request-receipts"),
)


async def _delegate_two_requests(
    opened: NativeExternalRuns, tmp_path: Path
) -> tuple[ContextId, ContextId, dict[MessageId, WorkItemId]]:
    """Let Personal delegate two requests of the person to two Workspaces."""

    async def create_workspace(opened: NativeExternalRuns, key: str) -> ContextId:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": key},
            json={
                "instructions": key,
                "spec": {"model_id": "model", "mcp_servers": []},
            },
        )
        assert response.status_code == 200, response.text
        return ContextCreated.model_validate_json(response.content).context_id

    first = await create_workspace(opened, "route-invoices")
    second = await create_workspace(opened, "route-receipts")
    routes = {
        _FIRST_ANCHOR: (first, "Check invoices"),
        _SECOND_ANCHOR: (second, "Check receipts"),
    }
    delegated: dict[MessageId, WorkItemId] = {}

    async def route_inference(
        state: ContextState, execution: InferenceExecution
    ) -> None:
        origin = execution.admission.origin
        if origin.input_message_id not in routes:
            await record_inference_end(
                opened.commands,
                context_id=_OWNER,
                inference_id=origin.operation_id,
                goal_revision=state.code_runs.goal_revision.value,
                completion=ModelCompletion(finish_reason="stop", usage=UsageMetrics()),
                occurred_at=_now(),
                admission_deadline=create_local_deadline(2),
                inference_origin=origin,
            )
            return
        await submit_model_code(
            opened.commands,
            context_id=_OWNER,
            inference_id=origin.operation_id,
            goal_revision=state.code_runs.goal_revision.value,
            inference_origin=origin,
            completion=ModelCompletion(
                finish_reason="tool_calls",
                usage=UsageMetrics(),
                tool_calls=(
                    ModelToolCall(
                        name="code",
                        call_id=f"route-{origin.input_message_id}",
                        arguments={"code": "return None"},
                    ),
                ),
            ),
            occurred_at=_now(),
            admission_deadline=create_local_deadline(2),
        )

    async def route_code(
        submission: CodeRunSubmission, claim: CodeRunClaim
    ) -> CodeRunSettlement:
        assert submission.inference_origin is not None
        anchor = submission.inference_origin.input_message_id
        workspace, task = routes[anchor]
        item = await _delegate_from_code(
            opened.contexts,
            opened.conversation,
            claim,
            f"delegate-{anchor}",
            ContextDelegateRequest(context_id=workspace, task=task),
        )
        delegated[anchor] = item.work_item_id
        return CodeRunSettlement(claim=claim, outcome=CodeRunOutcome.SUCCEEDED)

    async with build_native_scheduler(
        opened.contexts,
        tmp_path,
        owner=_OWNER,
        execute_code=route_code,
        execute_inference=route_inference,
    ) as supervisor:
        subscription = opened.contexts.subscribe(_OWNER)
        try:
            await supervisor.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                for count, anchor in enumerate(routes, start=1):
                    await opened.commands.submit(
                        _OWNER,
                        Command(
                            command_id=CommandId(f"post-{anchor}"),
                            name=POST_MESSAGE,
                            data=PostCommunicationMessage(
                                channel_id=operator_channel_id(_OWNER),
                                sender_endpoint_id=dashboard_endpoint_id(_OWNER),
                                content=TextMessageContent(
                                    kind=MessageContentKind.TEXT, text=str(anchor)
                                ),
                                attachments=(),
                                message_id=anchor,
                                occurred_at=_now(),
                                reply_to=None,
                                origin=None,
                            ),
                        ),
                        deadline=create_local_deadline(2),
                    )
                    while len(delegated) < count:
                        await opened.conversation.dispatch_pending_context_conversation(
                            _OWNER
                        )
                        await subscription.receive()
                # Personal reads both outcomes and goes idle: each Workspace's
                # outcome arrived as an input, and every Inference ended.
                while True:
                    await opened.conversation.dispatch_pending_context_conversation(
                        _OWNER
                    )
                    current = await opened.contexts.current(_OWNER)
                    inputs = current.inbox.all_entries()
                    if (
                        len(current.code_runs.settled) == len(routes)
                        and len(inputs) == 2 * len(routes)
                        and all(item.claimed for item in inputs)
                        and all(
                            admission.lifecycle.settled_at is not None
                            for admission in current.code_runs.admissions
                        )
                    ):
                        break
                    await subscription.receive()
        finally:
            await subscription.aclose()
    return first, second, delegated


async def test_two_delegations_reach_their_own_requests_across_restart(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        first, second, delegated = await _delegate_two_requests(opened, tmp_path)
        for anchor, (workspace, task) in {
            _FIRST_ANCHOR: (first, "Check invoices"),
            _SECOND_ANCHOR: (second, "Check receipts"),
        }.items():
            received = await opened.contexts.current(workspace)
            item = received.work.require(delegated[anchor])
            assert (item.goal, item.phase) == (task, WorkPhase.ACTIVE)
        # The later request finishes first; its result reaches its own request.
        await _complete_delegated(
            opened, second, delegated[_SECOND_ANCHOR], "Receipts are ready"
        )
        await opened.conversation.dispatch_pending_context_conversation(second)
        # The earlier one finishes while nothing forwards it, then the Host stops.
        await _complete_delegated(
            opened, first, delegated[_FIRST_ANCHOR], "Invoices are ready"
        )

    async with native_external_runs(tmp_path, recover=True) as reopened:
        for workspace in (first, second, first, second):
            await reopened.conversation.dispatch_pending_context_conversation(workspace)
        personal = await reopened.contexts.snapshot(_OWNER)
        receipts = tuple(
            item.reply_to
            for item in personal.communication.all_messages()
            if item.sender_endpoint_id == context_endpoint_id(_OWNER)
        )
        assert sorted(receipts) == sorted((_FIRST_ANCHOR, _SECOND_ANCHOR))
        assert {
            record.anchor_message_id: record.outcome is not None
            and record.outcome.phase is WorkPhase.COMPLETED
            for record in personal.delegations
        } == {_FIRST_ANCHOR: True, _SECOND_ANCHOR: True}


async def _post_from_person(
    opened: NativeExternalRuns, message_id: MessageId, reply_to: MessageId | None
) -> None:
    await opened.commands.submit(
        _OWNER,
        Command(
            command_id=CommandId(f"post-{message_id}"),
            name=POST_MESSAGE,
            data=PostCommunicationMessage(
                channel_id=operator_channel_id(_OWNER),
                sender_endpoint_id=dashboard_endpoint_id(_OWNER),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text=f"About {reply_to}"
                ),
                attachments=(),
                message_id=message_id,
                occurred_at=_now(),
                reply_to=reply_to,
                origin=None,
            ),
        ),
        deadline=create_local_deadline(2),
    )


async def test_a_follow_up_under_a_delegated_request_reaches_its_workspace(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        first, second, delegated = await _delegate_two_requests(opened, tmp_path)
        admitted_before = len(
            (await opened.contexts.current(_OWNER)).code_runs.admissions
        )
        follow_up = MessageId("follow-up-invoices")
        await _post_from_person(opened, follow_up, _FIRST_ANCHOR)
        await opened.conversation.dispatch_pending_context_conversation(_OWNER)

        personal = await opened.contexts.current(_OWNER)
        assert len(personal.code_runs.admissions) == admitted_before
        (pending,) = (
            item
            for item in personal.inbox.all_entries()
            if item.source_message_id == follow_up
        )
        assert pending.claimed
        workspace = await opened.contexts.current(first)
        (routed,) = (
            item
            for item in workspace.inbox.all_entries()
            if item.source_message_id == follow_up
        )
        copy = workspace.communication.posted_message(routed.source_message_id)
        item = workspace.work.require(delegated[_FIRST_ANCHOR])
        assert item.delegation is not None
        assert copy.reply_to == item.delegation.request_message_id
        receipt = await opened.contexts.get_message(first, routed.message_id)
        assert receipt is not None
        assert isinstance(receipt[2].data, ContextMessageReceived)
        routing = receipt[2].data.routing
        assert routing is not None
        assert (
            routing.source_context_id,
            routing.target_context_id,
            routing.basis,
            routing.delegation_id,
        ) == (
            _OWNER,
            first,
            DeliveryBasis.REPLY_CHAIN,
            item.delegation.delegation_id,
        )
        assert not any(
            received.source_message_id == follow_up
            for received in (await opened.contexts.current(second)).inbox.all_entries()
        )

        # The Workspace's answer shows under the person's follow-up.
        answer = MessageId("answer-follow-up")
        await opened.commands.submit(
            first,
            Command(
                command_id=CommandId("answer-follow-up"),
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=parent_context_channel_id(first, _OWNER),
                    sender_endpoint_id=context_endpoint_id(first),
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="Found 3 invoices"
                    ),
                    attachments=(),
                    message_id=answer,
                    occurred_at=_now(),
                    reply_to=follow_up,
                    origin=None,
                ),
            ),
            deadline=create_local_deadline(2),
        )
        await opened.conversation.dispatch_pending_context_conversation(first)
        personal = await opened.contexts.snapshot(_OWNER)
        assert [
            message.content.text
            for message in personal.communication.all_messages()
            if message.reply_to == follow_up
            and isinstance(message.content, TextMessageContent)
        ] == ["Found 3 invoices"]
        assert len(personal.code_runs.admissions) == admitted_before


async def test_a_follow_up_under_a_request_nobody_delegated_wakes_personal(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        await _delegate_two_requests(opened, tmp_path)
        unrelated = MessageId("request-unrelated")
        await _post_from_person(opened, unrelated, None)
        follow_up = MessageId("follow-up-unrelated")
        await _post_from_person(opened, follow_up, unrelated)
        await opened.conversation.dispatch_pending_context_conversation(_OWNER)
        personal = await opened.contexts.current(_OWNER)
        (pending,) = (
            item
            for item in personal.inbox.all_entries()
            if item.source_message_id == follow_up
        )
        # Personal keeps the follow-up as its own input: no Workspace gets it,
        # and the Inference Personal admits claims it beside the request.
        active = personal.code_runs.active_inference()
        assert active is not None
        assert pending.claimed_by == InputClaim(
            kind=InputClaimKind.INFERENCE, consumer_id=str(active.origin.operation_id)
        )
        assert pending.message_id in {
            active.origin.input_message_id,
            *active.additional_input_ids,
        }
