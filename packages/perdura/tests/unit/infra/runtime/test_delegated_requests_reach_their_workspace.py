"""Delegated work and code that needs a decision, through a Host's own services."""

from pathlib import Path
from time import time
from uuid import uuid4

import anyio
import pytest
from helpers.context_definitions import context_message_registry
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import (
    build_native_scheduler,
)
from helpers.python_values import encoded_python_value
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextDelegateRequest
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorization,
    OperationAuthorizationState,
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
    new_post,
)
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    SETTLE_CODE_RUN,
    SUBMIT_CODE_RUN,
    ClaimCodeRun,
    SettleCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_primitives import CodeDecisionRequest
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceAdmission,
    InferenceExecution,
)
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.received_message import ContextMessageReceived
from perdura.kernel.context.routing import DeliveryBasis
from perdura.kernel.context.rows import (
    CODE_RUN_SETTLEMENT,
    DELEGATION,
    INFERENCE,
    INPUT,
    MESSAGE,
    WORK_ITEM,
    active_inference,
    context_record,
)
from perdura.kernel.context.work.commands import COMPLETE_WORK
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase, WorkReturn
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.wake_rows import entry_wakes
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallAuthorization,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    WorkItemId,
)
from pydantic import BaseModel

_OWNER = ContextId("personal")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


def _now() -> OccurredAt:
    return OccurredAt(time())


def _admissions(rows: ContextRows) -> tuple[InferenceAdmission, ...]:
    return rows.all(INFERENCE)


def _settled(rows: ContextRows) -> tuple[CodeRunSettlement, ...]:
    return rows.all(CODE_RUN_SETTLEMENT)


def _inputs(rows: ContextRows) -> tuple[InboxEntry, ...]:
    return rows.all(INPUT)


def _messages(rows: ContextRows) -> tuple[PostedCommunicationMessage, ...]:
    return rows.all(MESSAGE)


def _waiting_events(definitions: EffectiveMessageDefinitionRegistry):
    """Events no Inference has taken that still wake the model."""

    def question(rows: ContextRows) -> tuple[InboxEntry, ...]:
        return tuple(
            item
            for item in rows.where(INPUT, "unclaimed", "1")
            if item.channel_id is None and entry_wakes(rows, item, definitions)
        )

    return question


def _work_item(work_item_id: WorkItemId):
    def question(rows: ContextRows):
        record = rows.get(WORK_ITEM, str(work_item_id))
        assert record is not None
        return record

    return question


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
                        if await contexts.read(_OWNER, _settled):
                            break
                        await subscription.receive()
            finally:
                await subscription.aclose()

    async with native_external_runs(tmp_path, recover=True) as opened:
        contexts = opened.contexts
        await contexts.submit(_OWNER, command, deadline=create_local_deadline(2))
        waiting = _waiting_events(context_message_registry())
        (frame,) = await contexts.read(_OWNER, waiting)
        assert frame.name == CODE_RUN_SETTLED
        settled = await contexts.read(_OWNER, _settled)
        assert len(settled) == 1

        if revise_goal:
            record = await contexts.read(_OWNER, context_record)
            await contexts.submit(
                _OWNER,
                Command(
                    command_id=CommandId("revise-before-code-judgment"),
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=_OWNER,
                        expected_revision=record.revision,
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
        judgment_wakes = tuple(
            admission
            for admission in await contexts.read(_OWNER, _admissions)
            if frame.message_id
            in (admission.origin.input_message_id, *admission.additional_input_ids)
        )
        assert len(judgment_wakes) == (0 if revise_goal else 1)
        assert await contexts.read(_OWNER, _settled) == settled
        assert all(
            item.message_id != frame.message_id
            for item in await contexts.read(_OWNER, waiting)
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


async def _create_workspace(opened: NativeExternalRuns, key: str) -> ContextId:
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


_FIRST_ANCHOR, _SECOND_ANCHOR = (
    MessageId("request-invoices"),
    MessageId("request-receipts"),
)


async def _delegate_two_requests(
    opened: NativeExternalRuns, tmp_path: Path
) -> tuple[ContextId, ContextId, dict[MessageId, WorkItemId]]:
    """Let Personal delegate two requests of the person to two Workspaces."""

    first = await _create_workspace(opened, "route-invoices")
    second = await _create_workspace(opened, "route-receipts")
    routes = {
        _FIRST_ANCHOR: (first, "Check invoices"),
        _SECOND_ANCHOR: (second, "Check receipts"),
    }
    delegated: dict[MessageId, WorkItemId] = {}

    async def route_inference(
        context_id: ContextId, execution: InferenceExecution
    ) -> None:
        origin = execution.admission.origin
        revision = await opened.contexts.read(context_id, goal_revision)
        if origin.input_message_id not in routes:
            await record_inference_end(
                opened.commands,
                context_id=_OWNER,
                inference_id=origin.operation_id,
                goal_revision=revision,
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
            goal_revision=revision,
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
                            data=new_post(
                                anchor,
                                channel_id=operator_channel_id(_OWNER),
                                sender=dashboard_endpoint_id(_OWNER),
                                says=str(anchor),
                                at=_now(),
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
                    inputs = await opened.contexts.read(_OWNER, _inputs)
                    if (
                        len(await opened.contexts.read(_OWNER, _settled)) == len(routes)
                        and len(inputs) == 2 * len(routes)
                        and all(item.claimed for item in inputs)
                        and all(
                            admission.lifecycle.settled_at is not None
                            for admission in await opened.contexts.read(
                                _OWNER, _admissions
                            )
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
            item = await opened.contexts.read(workspace, _work_item(delegated[anchor]))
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
        receipts = tuple(
            item.reply_to
            for item in await reopened.contexts.read(_OWNER, _messages)
            if item.sender_endpoint_id == context_endpoint_id(_OWNER)
        )
        assert sorted(receipts) == sorted((_FIRST_ANCHOR, _SECOND_ANCHOR))
        assert {
            record.anchor_message_id: record.outcome is not None
            and record.outcome.phase is WorkPhase.COMPLETED
            for record in await reopened.contexts.read(
                _OWNER, lambda rows: rows.all(DELEGATION)
            )
        } == {_FIRST_ANCHOR: True, _SECOND_ANCHOR: True}


async def test_a_delegation_approved_after_its_code_ended_answers_no_request(
    tmp_path: Path,
) -> None:
    asked = MessageId("request-files")
    async with native_external_runs(tmp_path) as opened:

        async def happens(name: CommandName, data: BaseModel) -> None:
            await opened.contexts.submit(
                _OWNER,
                Command(command_id=CommandId(uuid4().hex), name=name, data=data),
                deadline=create_local_deadline(2),
            )

        workspace = await _create_workspace(opened, "files")
        await _post_from_person(opened, asked, None)
        await opened.conversation.dispatch_pending_context_conversation(_OWNER)
        (admission,) = await opened.contexts.read(_OWNER, _admissions)
        assert admission.origin.input_message_id == asked
        claim = CodeRunClaim(
            code_run_id=CodeRunId("delegates"),
            context_id=_OWNER,
            claim_id=MessageId("claimed-delegates"),
        )
        await happens(
            SUBMIT_CODE_RUN,
            SubmitCodeRun(
                message_id=MessageId("submitted-delegates"),
                occurred_at=_now(),
                source=_SOURCE,
                submission=CodeRunSubmission(
                    code_run_id=claim.code_run_id,
                    context_id=_OWNER,
                    canonical_code="workspace.delegate('Check', files=['a'])",
                    inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                    inference_origin=admission.origin,
                ),
            ),
        )
        await happens(
            CLAIM_CODE_RUN,
            ClaimCodeRun(
                claim=claim,
                message_id=claim.claim_id,
                occurred_at=_now(),
                source=_SOURCE,
            ),
        )
        request = ContextDelegateRequest(context_id=workspace, task="Check")
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        call, at = OperationId("delegate-files"), _now()
        goal = (
            await opened.contexts.read(_OWNER, context_record)
        ).permission_goal_epoch
        await happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=call,
                occurred_at=at,
                request=RecordSyscallRequest(
                    operation_id=call,
                    context_id=_OWNER,
                    run_id=None,
                    origin=origin,
                    request=SyscallRequest(
                        name=SyscallName(ContextHostOperation.DELEGATE),
                        arguments=request.model_dump(mode="json"),
                        result_authority=MessageAuthority.RUNTIME,
                    ),
                    message_id=MessageId("requested-files"),
                    occurred_at=at,
                    deadline_at=None,
                    host_handle_source_operation_id=None,
                ),
                authorization=RecordSyscallAuthorization(
                    operation_id=call,
                    authorization=OperationAuthorization(
                        state=OperationAuthorizationState.AWAITING,
                        request_message_ids=(MessageId("card"),),
                        goal_epoch=goal,
                    ),
                    message_id=MessageId("asks-files"),
                    occurred_at=at,
                ),
            ),
        )
        await happens(
            SETTLE_CODE_RUN,
            SettleCodeRun(
                settlement=CodeRunSettlement(
                    claim=claim, outcome=CodeRunOutcome.SUCCEEDED
                ),
                message_id=MessageId("settled-delegates"),
                occurred_at=_now(),
                source=_SOURCE,
            ),
        )
        started = _now()
        await happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=call,
                occurred_at=started,
                started=RecordSyscallExecutionStarted(
                    operation_id=call,
                    message_id=MessageId("started-files"),
                    occurred_at=started,
                ),
            ),
        )

        item = await opened.conversation.delegate_from_code_operation(
            _OWNER, origin, call, request
        )

        assert (item.goal, item.phase) == ("Check", WorkPhase.ACTIVE)
        (record,) = await opened.contexts.read(
            _OWNER, lambda rows: rows.all(DELEGATION)
        )
        # Code that has settled no longer answers for the request it came from.
        assert record.anchor_message_id is None


async def _post_from_person(
    opened: NativeExternalRuns, message_id: MessageId, reply_to: MessageId | None
) -> None:
    await opened.commands.submit(
        _OWNER,
        Command(
            command_id=CommandId(f"post-{message_id}"),
            name=POST_MESSAGE,
            data=new_post(
                message_id,
                channel_id=operator_channel_id(_OWNER),
                sender=dashboard_endpoint_id(_OWNER),
                says=f"About {reply_to}",
                at=_now(),
                reply_to=reply_to,
            ),
        ),
        deadline=create_local_deadline(2),
    )


async def test_a_follow_up_under_a_delegated_request_reaches_its_workspace(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        first, second, delegated = await _delegate_two_requests(opened, tmp_path)
        admitted_before = len(await opened.contexts.read(_OWNER, _admissions))
        follow_up = MessageId("follow-up-invoices")
        await _post_from_person(opened, follow_up, _FIRST_ANCHOR)
        await opened.conversation.dispatch_pending_context_conversation(_OWNER)

        assert len(await opened.contexts.read(_OWNER, _admissions)) == admitted_before
        (pending,) = (
            item
            for item in await opened.contexts.read(_OWNER, _inputs)
            if item.source_message_id == follow_up
        )
        assert pending.claimed
        (routed,) = (
            item
            for item in await opened.contexts.read(first, _inputs)
            if item.source_message_id == follow_up
        )
        (copy,) = (
            message
            for message in await opened.contexts.read(first, _messages)
            if message.message_id == routed.source_message_id
        )
        item = await opened.contexts.read(first, _work_item(delegated[_FIRST_ANCHOR]))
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
            for received in await opened.contexts.read(second, _inputs)
        )

        # The Workspace's answer shows under the person's follow-up.
        answer = MessageId("answer-follow-up")
        await opened.commands.submit(
            first,
            Command(
                command_id=CommandId("answer-follow-up"),
                name=POST_MESSAGE,
                data=new_post(
                    answer,
                    channel_id=parent_context_channel_id(first, _OWNER),
                    sender=context_endpoint_id(first),
                    says="Found 3 invoices",
                    at=_now(),
                    reply_to=follow_up,
                ),
            ),
            deadline=create_local_deadline(2),
        )
        await opened.conversation.dispatch_pending_context_conversation(first)
        assert [
            message.content.text
            for message in await opened.contexts.read(_OWNER, _messages)
            if message.reply_to == follow_up
            and isinstance(message.content, TextMessageContent)
        ] == ["Found 3 invoices"]
        assert len(await opened.contexts.read(_OWNER, _admissions)) == admitted_before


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
        (pending,) = (
            item
            for item in await opened.contexts.read(_OWNER, _inputs)
            if item.source_message_id == follow_up
        )
        # Personal keeps the follow-up as its own input: no Workspace gets it,
        # and the Inference Personal admits claims it beside the request.
        active = await opened.contexts.read(_OWNER, active_inference)
        assert active is not None
        assert pending.claimed_by == InputClaim(
            kind=InputClaimKind.INFERENCE, consumer_id=str(active.origin.operation_id)
        )
        assert pending.message_id in {
            active.origin.input_message_id,
            *active.additional_input_ids,
        }
