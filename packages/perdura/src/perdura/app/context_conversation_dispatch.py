"""Admit directed canonical input through the same Context command writer."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256

from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import (
    ContextDelegateRequest,
    ContextSendRequest,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import (
    OperationOrigin,
    OperationPhase,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
    require_context_control_access,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_delegation import (
    Attach,
    ContextDelegationActorPort,
    ContextDelegations,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.message_copies import RECEIVED_FILE, copy_files, receive_copy
from perdura.app.reclaimed_workspace_reopening import (
    ReclaimedWorkspaceSender,
    deliver_to_workspace,
)
from perdura.app.resource_use_cases import ResourceApplicationService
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
)
from perdura.kernel.communication.shared_channels import (
    SharedChannel,
    answered_request,
    delegated_reply_command_id,
    is_a_copy,
    owed_messages,
    shared_channels,
    shown_under,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.commands import (
    ADMIT_CONVERSATION_INFERENCE,
    ADMIT_INFERENCE,
    AdmitConversationInference,
    AdmitInference,
)
from perdura.kernel.context.conversation import (
    InferenceInvocation,
    RunCommunicationOrigin,
)
from perdura.kernel.context.delegation_records import Delegation
from perdura.kernel.context.flag_rows import (
    code_call_flags,
    posted_flags,
    refused_inputs,
)
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.lost_inferences import (
    damaged_inferences,
    inference_to_release,
)
from perdura.kernel.context.maintenance_rows import maintenance_to_start
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.open_code import open_code_run
from perdura.kernel.context.reads import ContextRows, StandingQuestion
from perdura.kernel.context.routing import DeliveryBasis, DeliveryRouting
from perdura.kernel.context.rows import (
    DELEGATION,
    INFERENCE,
    MEMBERSHIP,
    MESSAGE,
    OPERATION,
    WORK_ITEM,
)
from perdura.kernel.context.work.commands import CANCEL_WORK
from perdura.kernel.context.work.models import CancelWorkItem
from perdura.kernel.context.work.records import (
    WorkCancellationReason,
    WorkItemRecord,
)
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.inbox.claims import calling_code, find_input
from perdura.kernel.inbox.damaged_inputs import lost_inputs
from perdura.kernel.inbox.lost_input_notice import (
    NOTICE_LOST_INPUT,
    NoticeLostInput,
    notice_command_id,
    untold_inputs,
)
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.next_inference import (
    NextInference,
    forgotten_work,
    inference_with_what_waits,
    may_start_inference,
    next_inference,
    responsible_endpoint,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.maintenance_round import (
    idle_maintenance_inference_id,
)
from perdura.kernel.run.runtime_projection import (
    flags_for_a_child,
    instance_flags,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    WorkItemId,
)

_MAY_START_INFERENCE = StandingQuestion(may_start_inference)
_SHARED_CHANNELS = StandingQuestion(shared_channels)


@dataclass(frozen=True)
class _CodeCall:
    """One call of running code, with who makes it, at one position."""

    now: ContextNow
    operation: NativeOperationRecord
    claim: CodeRunClaim
    flags: RequestFlags


def _code_call(rows: ContextRows, operation_id: OperationId) -> _CodeCall | None:
    operation = rows.get(OPERATION, str(operation_id))
    claim = None if operation is None else calling_code(rows, operation)
    if operation is None or claim is None:
        return None
    flags, _reason = code_call_flags(rows, operation_id)
    return _CodeCall(
        now=context_now(rows), operation=operation, claim=claim, flags=flags
    )


def _send_command_id(
    sender_id: ContextId, receiver_id: ContextId, operation_id: OperationId
) -> CommandId:
    return CommandId(
        derive_intent_digest(
            "context.send", str(sender_id), str(receiver_id), str(operation_id)
        )
    )


def sent_message_id(
    sender_id: ContextId, receiver_id: ContextId, operation_id: OperationId
) -> MessageId:
    """The message one ``send`` operation posts into its receiver."""

    return derive_message_id(_send_command_id(sender_id, receiver_id, operation_id), 0)


def call_target(operation: NativeOperationRecord) -> ContextId | None:
    """The Agent a recorded call names; an identity is always recorded whole."""

    arguments = operation.request.arguments
    target = arguments.get("context_id") if isinstance(arguments, dict) else None
    return ContextId(target) if isinstance(target, str) else None


@dataclass(frozen=True)
class PersonalRequestDelegation:
    """One delegation made under a Personal request, as Personal can show it."""

    request_id: MessageId
    record: Delegation
    # None while the Workspace cannot be read.
    item: WorkItemRecord | None
    unavailable: ContextRuntimeUnavailableError | None


def _delegation_anchor(
    rows: ContextRows, *, call: _CodeCall, request: ContextDelegateRequest
) -> MessageId | None:
    """The person's request a Personal delegation answers, if there is one.

    A delegation made for one of the delegator's own WorkItems hangs under
    that WorkItem, not under a message. Otherwise it answers the message that
    woke the Inference, or the message a subscription claimed.
    """

    own = rows.context.context_id
    if request.parent is not None or rows.context.layer is not AgentRole.PERSONAL:
        return None
    submission = open_code_run(rows, call.claim.code_run_id)
    if submission is None:
        return None
    candidate = submission.claimed_message_id
    if submission.inference_origin is not None:
        candidate = submission.inference_origin.input_message_id
        received = find_input(rows, candidate)
        if received is not None and received.channel_id is not None:
            candidate = received.source_message_id
    posted = None if candidate is None else rows.get(MESSAGE, str(candidate))
    if (
        posted is None
        or posted.channel_id != operator_channel_id(own)
        or posted.sender_endpoint_id != dashboard_endpoint_id(own)
    ):
        return None
    return posted.message_id


def _conversation_id(
    context_id: ContextId, lead: InboxEntry, previous: tuple[str, ...]
) -> OperationId:
    identity = sha256(
        json.dumps(
            (
                "context-conversation",
                context_id,
                lead.channel_id,
                lead.message_id,
                previous,
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return OperationId(f"conversation-{identity}")


def _admits_again(admission: InferenceAdmission, *input_ids: MessageId) -> CommandId:
    """Each time it takes more, so its inputs tell one time from another."""

    return CommandId(
        derive_intent_digest(
            "inference.admitted_again",
            str(admission.origin.operation_id),
            *map(str, input_ids),
        )
    )


def _source(component: str) -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId(component),
    )


class ContextConversationDispatcher:
    def __init__(
        self,
        *,
        contexts: ContextDelegationActorPort,
        definitions: Callable[[ContextId], EffectiveMessageDefinitionRegistry],
        commands: ContextCommandAdmission,
        configurations: ContextRuntimeQueries,
        coordinator: ContextAdmissionCoordinator,
        deadline: Callable[[], LocalDeadline],
        execution_config: ExecutionConfig,
        resources: Callable[[ContextId], ResourceApplicationService],
        reopening: ReclaimedWorkspaceSender,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._clock = clock
        self._reopening = reopening
        self._contexts = contexts
        # Contexts whose execution settles the CodeRuns a stop or start ended.
        self._held: set[ContextId] = set()
        self._definitions = definitions
        self._commands = commands
        self._configurations = configurations
        self._coordinator = coordinator
        self._deadline = deadline
        self._execution = execution_config
        self._maintenance_due = StandingQuestion(
            partial(
                maintenance_to_start,
                idle_seconds=execution_config.maintenance_idle_seconds,
                min_tail_chars=execution_config.maintenance_idle_min_tail_chars,
            )
        )
        self._resources = resources
        self._delegations = ContextDelegations(
            contexts=contexts,
            commands=commands,
            configurations=configurations,
            deadline=deadline,
            resources=resources,
            definitions=definitions,
        )

    def hold_admission(self, context_id: ContextId) -> None:
        """Admit nothing for this Context until `release_admission`.

        Held while its execution settles the CodeRuns a stop ends or a start
        finds left running, one commit each; admitting after the first would
        start one inference per settlement.
        """

        self._held.add(context_id)

    def release_admission(self, context_id: ContextId) -> None:
        """Admit again; the holder dispatches what was held back."""

        self._held.discard(context_id)

    def cannot_answer(
        self, context_id: ContextId, error: ContextRuntimeUnavailableError
    ) -> None:
        """State that an admitted Inference waits, and which row it waits for."""

        self._commands.cannot_answer(context_id, error)

    async def dispatch_pending_context_conversation(
        self, context_id: ContextId
    ) -> None:
        async with self._coordinator.hold():
            with self._waiting_for_a_damaged_row(context_id):
                await self._dispatch_held(context_id)

    @contextmanager
    def _waiting_for_a_damaged_row(self, context_id: ContextId) -> Iterator[None]:
        """Leave what meets a damaged row until this Context changes again."""

        try:
            yield
        except ContextRuntimeUnavailableError as error:
            if error.record is None or error.context_id != context_id:
                raise
            self._commands.cannot_answer(context_id, error)

    async def _dispatch_held(self, context_id: ContextId) -> None:
        await self.forward_messages_held(context_id)
        await self._delegations.reconcile_held(context_id)
        await self._delegations.route_inputs_held(context_id)
        await self._delegations.claim_for_subscriptions_held(context_id)
        if context_id in self._held:
            # Messages still move; only admission waits for the
            # interrupted CodeRuns to settle.
            return
        await self._release_lost_held(context_id)
        if not await self._contexts.read(context_id, _MAY_START_INFERENCE):
            return
        await self._start_inference_held(context_id)

    async def _start_inference_held(self, context_id: ContextId) -> None:
        try:
            await self._configurations.require_context_access_held(context_id)
        except ContextAccessDenied:
            return
        await self._notice_lost_inputs(context_id)
        definitions = self._definitions(context_id)
        due, forgotten, refused, damaged = await self._contexts.read(
            context_id,
            lambda rows: (
                next_inference(rows, definitions),
                forgotten_work(rows, definitions),
                refused_inputs(rows),
                (*lost_inputs(rows), *damaged_inferences(rows)),
            ),
        )
        self._delegations.name_damage(
            context_id, (*(damage for _entry, damage in refused), *damaged)
        )
        if due is None:
            if forgotten is not None:
                await self._delegations.remind_held(*forgotten)
        elif due.message is None:
            if due.wake is None:
                raise ValueError("A wake names the fact it answers")
            await self._admit_wake(
                context_id, due.wake, due.occurred_at, claimed=due.claimed
            )
        else:
            await self._admit_message(context_id, due, due.message)

    async def take_what_waits(
        self, context_id: ContextId, inference_id: OperationId
    ) -> bool:
        """Admit an Inference again with what arrived since; whether it was.

        Asked by the Inference itself, between its prompt and its first request.
        What awaiting code, a subscription or another Agent gets, it leaves.
        """

        definitions = self._definitions(context_id)

        def due(rows: ContextRows) -> NextInference | None:
            return inference_with_what_waits(rows, definitions, inference_id)

        if await self._contexts.read(context_id, due) is None:
            return False
        async with self._coordinator.hold():
            with self._waiting_for_a_damaged_row(context_id):
                await self._delegations.route_inputs_held(context_id)
                await self._delegations.claim_for_subscriptions_held(context_id)
                try:
                    await self._configurations.require_context_access_held(context_id)
                except ContextAccessDenied:
                    return False
                taken, admitted = await self._contexts.read(
                    context_id,
                    lambda rows: (due(rows), rows.get(INFERENCE, str(inference_id))),
                )
                if taken is None or admitted is None:
                    return False
                if taken.message is not None:
                    await self._admit_message(
                        context_id, taken, taken.message, again=admitted
                    )
                elif taken.wake is not None:
                    await self._admit_wake(
                        context_id,
                        taken.wake,
                        taken.occurred_at,
                        claimed=taken.claimed,
                        again=admitted,
                    )
                return True
        return False

    async def _release_lost_held(self, context_id: ContextId) -> None:
        """Give back what each lost Inference took and did not answer."""

        while True:
            # Asked of the rows after every commit: damage writes none, and what
            # is kept would take a lost Inference for one that still runs.
            lost, position = await self._contexts.read(
                context_id, lambda rows: (inference_to_release(rows), rows.position)
            )
            if lost is None:
                return
            # A row that reads again can be damaged again after it took more.
            command_id = CommandId(
                derive_intent_digest("inference.lost", str(lost), str(position))
            )
            summary = "The stored row of this Inference is damaged"
            await self._commands.submit_held(
                context_id,
                Command(
                    command_id=command_id,
                    name=TERMINATE_INFERENCE,
                    data=TerminateInference(
                        context_id=context_id,
                        inference_id=lost,
                        phase=InferencePhase.FAILED,
                        failure=RunFailure(
                            category=ErrorCategory.UNKNOWN,
                            developer=DeveloperDiagnostic(summary=summary),
                            agent_sentence=f"{summary}.",
                            exit_code=1,
                        ),
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self._clock(),
                        source=_source("context-conversation"),
                    ),
                ),
                deadline=self._deadline(),
            )

    async def _notice_lost_inputs(self, context_id: ContextId) -> None:
        """Record once for each damaged input that the Agent has to know of it."""

        for lost in await self._contexts.read(context_id, untold_inputs):
            await self._commands.submit_held(
                context_id,
                Command(
                    command_id=notice_command_id(context_id, lost.key),
                    name=NOTICE_LOST_INPUT,
                    data=NoticeLostInput(
                        context_id=context_id,
                        input_id=MessageId(lost.key),
                        occurred_at=self._clock(),
                        source=_source("context-conversation"),
                    ),
                ),
                deadline=self._deadline(),
            )

    async def _is_lost(self, context_id: ContextId, inference_id: OperationId) -> bool:
        """Whether this identity belongs to an Inference whose row is damaged."""

        return await self._contexts.read(
            context_id,
            lambda rows: (
                rows.number(INFERENCE, str(inference_id)) is not None
                and rows.sound_row(INFERENCE, str(inference_id)) is None
            ),
        )

    async def _admit_message(
        self,
        context_id: ContextId,
        due: NextInference,
        lead: InboxEntry,
        *,
        again: InferenceAdmission | None = None,
    ) -> None:
        """Admit the Inference that answers a message."""

        if lead.channel_id is None:
            raise ValueError("A message arrives in a Channel")
        now, responsible = await self._contexts.read(
            context_id, lambda rows: (context_now(rows), responsible_endpoint(rows))
        )
        configuration = await self._configurations.configuration_for_admission_held(
            now, input_message_id=lead.source_message_id
        )
        # What it was given to and nobody reads any more: a Run before native
        # execution, or a lost Inference. It is answered under another identity.
        previous = tuple(str(delivery.run_id) for delivery in lead.run_deliveries)
        while await self._is_lost(
            context_id, inference_id := _conversation_id(context_id, lead, previous)
        ):
            previous = (*previous, str(inference_id))
        command_id = (
            CommandId(
                derive_intent_digest(
                    "conversation-admission", str(lead.message_id), *previous
                )
            )
            if previous
            else derive_downstream_command_id(
                lead.message_id, ADMIT_CONVERSATION_INFERENCE
            )
        )
        if again is not None:
            inference_id = again.origin.operation_id
            command_id = _admits_again(again, lead.message_id, *due.claimed)
        await self._commands.submit_held(
            context_id,
            Command(
                command_id=command_id,
                name=ADMIT_CONVERSATION_INFERENCE,
                data=AdmitConversationInference(
                    invocation=InferenceInvocation(
                        context_id=context_id,
                        operation_id=inference_id,
                        communication_origin=RunCommunicationOrigin(
                            channel_id=lead.channel_id,
                            source_context_id=lead.source_context_id,
                            message_id=lead.source_message_id,
                        ),
                        wake_message_id=due.wake,
                    ),
                    configuration=configuration,
                    responsible=responsible,
                    claimed_input_ids=due.claimed,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=due.occurred_at,
                    source=_source("context-conversation"),
                ),
            ),
            deadline=self._deadline(),
        )

    async def send_from_code_operation(
        self,
        context_id: ContextId,
        origin: OperationOrigin,
        operation_id: OperationId,
        request: ContextSendRequest,
        attach: Attach | None = None,
    ) -> MessageId:
        """Post one message from this Agent into an Agent directly below it."""

        receiver_id = request.context_id

        async def admit() -> tuple[_CodeCall, ContextId]:
            call = await self.require_code_operation_held(
                context_id,
                origin,
                operation_id,
                ContextHostOperation.SEND,
                target=receiver_id,
            )
            target = await self._contexts.now(receiver_id)
            if target.record.parent_context_id != context_id:
                raise ContextAccessDenied(
                    "send reaches only the Agents directly below you"
                )
            require_context_control_access(
                await self._configurations.lineage_for_held(target),
                context_id,
                FileAccess.READ_WRITE,
            )
            return call, receiver_id

        async def deliver(call: _CodeCall, _restored: ContextNow | None) -> MessageId:
            await self._configurations.require_context_access_held(receiver_id)
            channel_id = parent_context_channel_id(receiver_id, context_id)
            sender = context_endpoint_id(context_id)
            command_id = _send_command_id(context_id, receiver_id, operation_id)
            message_id = derive_message_id(command_id, 0)
            receiver, member, posted = await self._contexts.read(
                receiver_id,
                lambda rows: (
                    rows.context,
                    rows.get(MEMBERSHIP, str(channel_id), str(sender)),
                    rows.get(MESSAGE, str(message_id)),
                ),
            )
            if member is None:
                raise ContextAccessDenied(
                    "send reaches only the Agents directly below you"
                )
            if receiver.lifecycle is not ContextLifecycle.OPEN:
                raise ContextAccessDenied(
                    "That Agent is closed: reopen() it before sending to it"
                )
            policy = await self._configurations.runtime_file_policy(call.now)
            channel = PermissionRequirement(
                object=ChannelPermissionObject(
                    instance_id=policy.instance_id,
                    context_id=receiver_id,
                    channel_id=channel_id,
                ),
                level=PermissionLevel.READ_WRITE,
            )
            decision = policy.resolve((channel,), ownership=(channel,))
            if not decision.permits_effect:
                raise PermissionDeniedError(
                    tuple(dict.fromkeys((*decision.denied, *decision.missing))),
                    refusal=decision.refusal,
                )
            if posted is not None:
                await self.forward_messages_held(receiver_id, only=context_id)
                return message_id
            occurred_at = call.operation.requested_at
            await self._commands.submit_held(
                receiver_id,
                Command(
                    command_id=command_id,
                    name=POST_MESSAGE,
                    data=new_post(
                        message_id,
                        channel_id=channel_id,
                        sender=sender,
                        says=request.message,
                        at=occurred_at,
                        attachments=()
                        if attach is None
                        else await attach(command_id, occurred_at),
                        request_flags=flags_for_a_child(
                            call.flags, instance=instance_flags(policy)
                        )
                        if receiver.layer is AgentRole.CHILD
                        else None,
                    ),
                ),
                deadline=self._deadline(),
            )
            await self.forward_messages_held(receiver_id, only=context_id)
            return message_id

        return await deliver_to_workspace(
            self._coordinator.hold, self._reopening, admit, deliver
        )

    async def delegate_from_code_operation(
        self,
        context_id: ContextId,
        origin: OperationOrigin,
        operation_id: OperationId,
        request: ContextDelegateRequest,
        attach: Attach | None = None,
    ) -> WorkItemRecord:
        """Delegate the task one CodeRun operation asked for."""

        async def admit() -> tuple[_CodeCall, ContextId | None]:
            call = await self.require_code_operation_held(
                context_id,
                origin,
                operation_id,
                ContextHostOperation.DELEGATE,
                target=request.context_id,
            )
            try:
                target = await self._contexts.now(request.context_id)
            except ContextNotFoundError:
                # The delivery below refuses it with its own reason.
                return call, None
            below = target.record.parent_context_id == context_id
            if below:
                require_context_control_access(
                    await self._configurations.lineage_for_held(target),
                    context_id,
                    FileAccess.READ_WRITE,
                )
            return call, request.context_id if below else None

        async def deliver(
            call: _CodeCall, _restored: ContextNow | None
        ) -> WorkItemRecord:
            return await self._delegations.delegate_held(
                call.now,
                request,
                intent=str(operation_id),
                anchor_message_id=await self._contexts.read(
                    context_id, partial(_delegation_anchor, call=call, request=request)
                ),
                occurred_at=call.operation.requested_at,
                attach=attach,
                code_run_id=call.claim.code_run_id,
                request_flags=flags_for_a_child(
                    call.flags,
                    instance=instance_flags(
                        await self._configurations.runtime_file_policy(call.now)
                    ),
                ),
            )

        return await deliver_to_workspace(
            self._coordinator.hold, self._reopening, admit, deliver
        )

    async def require_code_operation_held(
        self,
        context_id: ContextId,
        origin: OperationOrigin,
        operation_id: OperationId,
        name: ContextHostOperation,
        *,
        target: ContextId | None = None,
    ) -> _CodeCall:
        """The running call with this identity, made to ``target`` when named.

        Its other arguments are not compared: the record keeps a long text apart.
        """

        self._coordinator.require_held()
        await self._configurations.require_context_access_held(context_id)
        call = await self._contexts.read(
            context_id, partial(_code_call, operation_id=operation_id)
        )
        if (
            call is None
            or call.operation.origin != origin
            or call.operation.phase is not OperationPhase.EXECUTING
            or call.operation.request.name != name
            or (target is not None and call_target(call.operation) != target)
        ):
            raise ContextAccessDenied(f"{name} requires its current CodeRun operation")
        return call

    async def request_cancel_from_code(
        self,
        context_id: ContextId,
        receiver_id: ContextId,
        work_item_id: WorkItemId,
        *,
        operation_id: OperationId,
        reason: str | None,
        occurred_at: OccurredAt,
    ) -> WorkItemRecord:
        async with self._coordinator.hold():
            await self._configurations.require_context_access_held(receiver_id)
            return await self._delegations.request_cancel_held(
                context_id,
                receiver_id,
                work_item_id,
                intent=str(operation_id),
                reason=reason,
                occurred_at=occurred_at,
            )

    async def _project_delegated_reply(
        self,
        receiver_id: ContextId,
        parent_id: ContextId,
        posted: PostedCommunicationMessage,
    ) -> bool:
        """Show an Agent's reply on a delegated request in Personal's conversation."""

        answered = await self._contexts.read(
            receiver_id, lambda rows: answered_request(rows, posted, parent_id)
        )
        reply_to = answered and await self._contexts.read(
            parent_id, lambda rows: shown_under(rows, answered)
        )
        if not reply_to:
            return False
        command_id = delegated_reply_command_id(
            receiver_id, posted.message_id, parent_id
        )
        await self._commands.submit_held(
            parent_id,
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=new_post(
                    derive_message_id(command_id, 0),
                    channel_id=operator_channel_id(parent_id),
                    sender=context_endpoint_id(parent_id),
                    says=posted.content,
                    at=posted.occurred_at,
                    reply_to=reply_to,
                    attachments=await copy_files(
                        self._resources,
                        posted,
                        source_id=receiver_id,
                        target_id=parent_id,
                        command_id=command_id,
                        intent=RECEIVED_FILE,
                    ),
                ),
            ),
            deadline=self._deadline(),
        )
        return True

    async def personal_request_delegations(
        self,
        workspace_id: ContextId,
        parent_id: ContextId,
        request_ids: frozenset[MessageId],
    ) -> tuple[PersonalRequestDelegation, ...]:
        """The WorkItems of one Workspace that answer the given Personal requests.

        A Workspace that cannot be read keeps the delegations Personal
        recorded for it, each carrying why it cannot be read.
        """

        async with self._coordinator.hold():
            try:
                await self._configurations.require_context_access_held(parent_id)
            except ContextAccessDenied:
                return ()
            delegations = await self._contexts.read(
                parent_id, lambda rows: rows.readable(DELEGATION, RowPage())
            )
            sent = [
                (record.anchor_message_id, record)
                for _number, record in delegations
                if not isinstance(record, StoredRowInvalid)
                and record.receiver_context_id == workspace_id
                and record.anchor_message_id is not None
                and record.anchor_message_id in request_ids
            ]
            if not sent:
                return ()
            try:
                await self._configurations.require_context_access_held(workspace_id)
                self._contexts.require_available(workspace_id)
                items = await self._contexts.read(
                    workspace_id,
                    lambda rows: [
                        rows.get(WORK_ITEM, str(record.work_item_id))
                        for _, record in sent
                    ],
                )
            except ContextAccessDenied:
                return ()
            except ContextRuntimeUnavailableError as unavailable:
                return tuple(
                    PersonalRequestDelegation(request_id, record, None, unavailable)
                    for request_id, record in sent
                )
            return tuple(
                PersonalRequestDelegation(request_id, record, item, None)
                for (request_id, record), item in zip(sent, items, strict=True)
                if item is not None
            )

    async def cancel_workspace_delegation(
        self,
        workspace_id: ContextId,
        request_id: MessageId,
        work_id: WorkItemId,
        *,
        idempotency_key: IdempotencyKey,
        occurred_at: OccurredAt,
    ) -> None:
        """Cancel, for the person, a WorkItem delegated under their request."""

        async with self._coordinator.hold():
            await self._configurations.require_context_access_held(workspace_id)
            parent_id, item = await self._contexts.read(
                workspace_id,
                lambda rows: (
                    rows.context.parent_context_id,
                    rows.get(WORK_ITEM, str(work_id)),
                ),
            )
            if parent_id is None:
                raise LookupError("Personal delegation is absent")
            await self._configurations.require_context_access_held(parent_id)
            layer, delegations = await self._contexts.read(
                parent_id,
                lambda rows: (
                    rows.context.layer,
                    rows.where(DELEGATION, "work_item", str(work_id)),
                ),
            )
            if layer is not AgentRole.PERSONAL or not any(
                record.receiver_context_id == workspace_id
                and record.anchor_message_id == request_id
                for record in delegations
            ):
                raise LookupError("WorkItem does not belong to the Personal request")
            if item is None:
                raise LookupError("The delegated WorkItem is absent")
            if item.phase.is_terminal:
                return
            command_id = CommandId(
                derive_intent_digest(
                    "work.delegation.cancel",
                    str(idempotency_key),
                    str(request_id),
                    str(workspace_id),
                    str(work_id),
                )
            )
            await self._commands.submit_held(
                workspace_id,
                Command(
                    command_id=command_id,
                    name=CANCEL_WORK,
                    data=CancelWorkItem(
                        work_item_id=work_id,
                        reason=WorkCancellationReason.REQUESTED,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=occurred_at,
                    ),
                ),
                deadline=self._deadline(),
            )

    async def forward_messages_held(
        self, source_id: ContextId, only: ContextId | None = None
    ) -> None:
        """Hand the Contexts that share a Channel their copies, or `only` one its.

        A sender gets its copy before its send answers: the next line of its
        code may name the Message, as what its work waits for.
        """

        for shared in await self._contexts.read(source_id, _SHARED_CHANNELS):
            for receiver_id in shared.receivers:
                if only not in (None, receiver_id):
                    continue
                try:
                    owed = await owed_messages(
                        self._contexts,
                        source_id,
                        shared.channel.definition.channel_id,
                        receiver_id,
                    )
                    await self._forward_owed(source_id, receiver_id, owed, shared)
                except ContextRuntimeUnavailableError as error:
                    if error.context_id == source_id:
                        raise
                    # The sender keeps what it owes and goes on with its own work.
                    logger.warning(
                        "Context {} cannot take the messages of {}: {}",
                        receiver_id,
                        source_id,
                        error.agent_sentence,
                    )

    async def _forward_owed(
        self,
        source_context_id: ContextId,
        receiver_id: ContextId,
        owed: tuple[PostedCommunicationMessage, ...],
        shared: SharedChannel,
    ) -> None:
        """Hand one receiver the Messages it is owed, while it is open."""

        for posted in owed:
            if await self._contexts.read(
                source_context_id,
                lambda rows, sent=posted: is_a_copy(rows, sent.message_id),
            ):
                # Its own store hands it to the others.
                continue
            await self._configurations.require_context_access_held(receiver_id)
            if await self._project_delegated_reply(
                source_context_id, receiver_id, posted
            ):
                continue
            identity = derive_intent_digest(
                "context.message_received",
                str(source_context_id),
                str(posted.message_id),
                str(receiver_id),
            )
            command_id = CommandId(identity)
            flags = await self._contexts.read(
                source_context_id, lambda rows, sent=posted: posted_flags(rows, sent)
            )
            await self._commands.submit_held(
                receiver_id,
                receive_copy(
                    command_id,
                    posted.model_copy(
                        update={
                            "attachments": await copy_files(
                                self._resources,
                                posted,
                                source_id=source_context_id,
                                target_id=receiver_id,
                                command_id=command_id,
                                intent=RECEIVED_FILE,
                            ),
                            "request_flags": flags or posted.request_flags,
                        }
                    ),
                    received_as=derive_message_id(command_id, 0),
                    routing=DeliveryRouting(
                        source_context_id=source_context_id,
                        source_message_id=posted.message_id,
                        target_context_id=receiver_id,
                        basis=DeliveryBasis.CHANNEL,
                    ),
                    channel=shared.channel.definition,
                    endpoints=shared.members,
                    members=tuple(member.endpoint_id for member in shared.members),
                    source=_source("context-conversation"),
                ),
                deadline=self._deadline(),
            )

    async def reconcile_idle_maintenance(
        self,
        context_id: ContextId,
        now: OccurredAt,
    ) -> OccurredAt | None:
        """Start Maintenance when it is due; otherwise say when to ask again."""

        async with self._coordinator.hold():
            with self._waiting_for_a_damaged_row(context_id):
                due = await self._contexts.read(context_id, self._maintenance_due)
                if due is None or now < due.due_at:
                    return None if due is None else due.due_at
                try:
                    await self._configurations.require_context_access_held(context_id)
                    await self._admit_wake(
                        context_id,
                        due.wake,
                        now,
                        idle_maintenance=True,
                    )
                except ContextAccessDenied:
                    pass
            return None

    async def _admit_wake(
        self,
        context_id: ContextId,
        message_id: MessageId,
        occurred_at: OccurredAt,
        *,
        idle_maintenance: bool = False,
        claimed: tuple[MessageId, ...] = (),
        again: InferenceAdmission | None = None,
    ) -> None:
        now, responsible = await self._contexts.read(
            context_id, lambda rows: (context_now(rows), responsible_endpoint(rows))
        )
        lineage = await self._configurations.lineage_for_held(now)
        configuration = await self._configurations.configuration_for_admission_held(
            now, input_message_id=message_id
        )
        if idle_maintenance:
            inference_id = idle_maintenance_inference_id(context_id, message_id)
        else:
            parts = (str(context_id), str(message_id))
            while await self._is_lost(
                context_id,
                inference_id := OperationId(
                    derive_intent_digest("context.wake", *parts)
                ),
            ):
                parts = (*parts, str(inference_id))
        command_id = CommandId(str(inference_id))
        if again is not None:
            inference_id = again.origin.operation_id
            command_id = _admits_again(again, message_id, *claimed)
        invocation = InferenceInvocation(
            context_id=context_id,
            operation_id=inference_id,
            wake_message_id=message_id,
            maintenance=idle_maintenance,
        )
        await self._commands.submit_held(
            context_id,
            Command(
                command_id=command_id,
                name=ADMIT_INFERENCE,
                data=AdmitInference(
                    invocation=invocation,
                    lineage=lineage,
                    configuration=configuration,
                    responsible=responsible,
                    additional_input_ids=claimed,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=occurred_at,
                    source=_source("context-wake"),
                ),
            ),
            deadline=self._deadline(),
        )
