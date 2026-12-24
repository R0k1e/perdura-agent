"""Native interaction replies and delivery projections over canonical Context state."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import NamedTuple, Protocol

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, allow_covers
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.plugin.channel import (
    InteractionDeliveryErrorView,
    InteractionRequestLifecycleState,
    InteractionRequestLifecycleView,
    SentMessageDelivery,
    SentMessageDeliveryState,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ChooseManyResponse,
    ChooseOneResponse,
    CollectInputResponse,
    CollectSecretRequest,
    CollectSecretResponse,
    ConfirmationResponse,
    InteractionIntent,
    InteractionResponse,
    SecretReferenceAnswer,
)
from perdura.abi.plugin.permission import (
    PermissionDisclosure,
    PermissionRuleLifetime,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    authorize_operator_call,
    boundary_result,
)
from perdura.app.authorization_review import (
    plan_ancestor_reviews,
    reconsidered_grant_command,
    reconsidered_grant_id,
    recorded_ancestor_digest,
    reviewed_permission_command,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_row_reads import OperatorRowReads
from perdura.app.reclaimed_workspace_reopening import (
    OperatorWorkspaceSenders,
    deliver_to_workspace,
    reaching,
)
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.messaging.interactions import InteractionResponseReceipt
from perdura.contracts.public.interaction.responses import (
    AuthorizationBlockReview,
    AuthorizationReviewReceipt,
    InteractionReply,
    SecretInteractionReply,
)
from perdura.kernel.communication.card_queries import (
    approval_refusal,
    code_waits_on_card,
)
from perdura.kernel.communication.channel_rows import channel_members
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    InteractionSecretBinding,
    ResolveInteraction,
)
from perdura.kernel.communication.interaction_rows import require_answer_is_current
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.messages import ImDeliveryTarget
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.queries import interaction_response_for, message_by_id
from perdura.kernel.communication.read_cursor_commands import (
    ADVANCE_READ_CURSOR,
    AdvanceChannelReadCursor,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.context.authorization import is_domain_authorization
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    escalation_item,
    record_answer_grants,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import MESSAGE
from perdura.kernel.context.workspace_grants import GRANT_WORKSPACE, GrantWorkspace
from perdura.kernel.delivery.models import DeliveryPhase, DeliveryRecord, DeliveryState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_ingress_command_id,
    derive_intent_digest,
    derive_message_id,
    derive_secret_binding_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
    SecretName,
)
from returns.result import Result


def _deliveries_by_message(
    delivery: DeliveryState,
) -> Mapping[MessageId, tuple[DeliveryRecord, ...]]:
    """Every delivery record, grouped by its Message, once per state value."""

    def build() -> Mapping[MessageId, tuple[DeliveryRecord, ...]]:
        grouped: dict[MessageId, list[DeliveryRecord]] = {}
        for record in delivery.deliveries:
            grouped.setdefault(record.message_id, []).append(record)
        return {key: tuple(records) for key, records in grouped.items()}

    return _DELIVERIES_BY_MESSAGE.of(delivery, build)


_DELIVERIES_BY_MESSAGE: DerivedIndex[
    DeliveryState, Mapping[MessageId, tuple[DeliveryRecord, ...]]
] = DerivedIndex()


def sent_message_delivery(
    delivery: DeliveryState,
    message_id: MessageId,
) -> SentMessageDelivery:
    """Project the provider deliveries of one posted Message from Context state.

    The one reading of "was this Message delivered": a send receipt and an IM
    activation both state it from here. An unsettled delivery outranks an
    abandoned one, because the Message's outcome is not known until every
    delivery of it has settled.
    """

    records = _deliveries_by_message(delivery).get(message_id, ())
    if not records:
        return SentMessageDelivery(
            message_id=message_id, state=SentMessageDeliveryState.NOT_ROUTED
        )
    if any(
        record.phase not in (DeliveryPhase.SUCCEEDED, DeliveryPhase.ABANDONED)
        for record in records
    ):
        return SentMessageDelivery(
            message_id=message_id, state=SentMessageDeliveryState.PENDING
        )
    abandoned = tuple(
        record for record in records if record.phase is DeliveryPhase.ABANDONED
    )
    if not abandoned:
        return SentMessageDelivery(
            message_id=message_id, state=SentMessageDeliveryState.DELIVERED
        )
    error = abandoned[0].last_error
    if error is None:
        raise ValueError(
            "sent_message_delivery: an abandoned delivery carries no error; "
            f"message_id={message_id!r} delivery_id={abandoned[0].delivery_id!r}"
        )
    return SentMessageDelivery(
        message_id=message_id,
        state=SentMessageDeliveryState.FAILED,
        error_category=error.category.value,
        error_detail=error.detail,
        possibly_delivered=error.possibly_delivered,
    )


def _host_policy_refusal(
    communication: CommunicationState, request_message_id: MessageId
) -> bool:
    """An approval the Host already refused is not waiting on an operator."""

    posted = message_by_id(communication, request_message_id)
    if posted is None or not isinstance(posted.content, InteractionRequestContent):
        return False
    request = posted.content.request
    return isinstance(request, ApprovalRequest) and not request.waits_for_decision


def interaction_request_lifecycle(
    *,
    communication: CommunicationState,
    delivery: DeliveryState,
    request_message_id: MessageId,
    owning_run_phase: RunPhase | None,
    owned_without_run: bool = False,
    applies: bool = True,
) -> InteractionRequestLifecycleView:
    """Project the request's durable delivery and answer evidence.

    A card a subscription raised or a CodeRun asked has no owning Run and
    stays answerable.
    ``applies`` is false for a waiting approval no positive answer can
    allow any more; such a request reads as unanswerable.
    """
    records = tuple(
        record
        for record in _deliveries_by_message(delivery).get(request_message_id, ())
        if not (
            isinstance(record.provider_target, ImDeliveryTarget)
            and record.provider_target.provider == "dashboard"
        )
    )
    if len(records) > 1:
        return InteractionRequestLifecycleView(
            state=InteractionRequestLifecycleState.INVALID
        )
    response = interaction_response_for(communication, request_message_id)
    if response is not None:
        # Answered before the Run ended is still answered; that reply happened.
        return InteractionRequestLifecycleView(
            state=InteractionRequestLifecycleState.ANSWERED
        )
    if (owning_run_phase is None and not owned_without_run) or not applies:
        return InteractionRequestLifecycleView(
            state=InteractionRequestLifecycleState.UNANSWERABLE
        )
    if _host_policy_refusal(communication, request_message_id):
        return InteractionRequestLifecycleView(
            state=InteractionRequestLifecycleState.POLICY_REFUSED
        )
    if not records:
        return InteractionRequestLifecycleView(
            state=InteractionRequestLifecycleState.AWAITING_RESPONSE
        )
    record = records[0]
    provider_message_id = (
        record.provider_receipt.receipt_id
        if record.provider_receipt is not None
        else ""
    )
    error = (
        InteractionDeliveryErrorView(
            category=record.last_error.category.value,
            detail=record.last_error.detail,
        )
        if record.last_error is not None
        else None
    )
    if record.phase is DeliveryPhase.SUCCEEDED:
        lifecycle_state = InteractionRequestLifecycleState.AWAITING_RESPONSE
    elif record.phase is DeliveryPhase.ABANDONED:
        lifecycle_state = InteractionRequestLifecycleState.DELIVERY_FAILED
    else:
        lifecycle_state = InteractionRequestLifecycleState.DELIVERY_PENDING
    return InteractionRequestLifecycleView(
        state=lifecycle_state,
        delivery_id=str(record.delivery_id),
        provider_message_id=provider_message_id,
        error=error,
    )


def card_lifecycle(
    rows: RowReader, card: PostedCommunicationMessage, *, applies: bool = True
) -> InteractionRequestLifecycleView:
    """Whether one card is answered, and else whether a person can answer it.

    A card a released Run asked reads as unanswerable: the task it asked for
    has ended. ``applies`` is false for a waiting approval no positive answer
    can allow any more.
    """

    content = card.content
    if not isinstance(content, InteractionRequestContent):
        raise ValueError("Only an interaction request has a lifecycle")
    if response_to(rows, card.message_id) is not None:
        # Answered before the Run ended is still answered; that reply happened.
        state = InteractionRequestLifecycleState.ANSWERED
    elif content.run_id is not None or not applies:
        state = InteractionRequestLifecycleState.UNANSWERABLE
    elif (
        isinstance(content.request, ApprovalRequest)
        and not content.request.waits_for_decision
    ):
        state = InteractionRequestLifecycleState.POLICY_REFUSED
    else:
        state = InteractionRequestLifecycleState.AWAITING_RESPONSE
    return InteractionRequestLifecycleView(state=state)


def agent_interaction_request_lifecycle(
    *,
    content: InteractionRequestContent,
    lifecycle: InteractionRequestLifecycleView,
) -> InteractionRequestLifecycleView:
    """Keep provider diagnostics private for the Host's model approval card."""

    disclosure = content.permission_disclosure
    if (
        disclosure.kind is not PermissionDisclosure.MODEL_CONFIGURATION
        or lifecycle.error is None
    ):
        return lifecycle
    if disclosure.model_id is None:
        raise ValueError("Model approval disclosure has no actual selected identity")
    return lifecycle.model_copy(
        update={
            "error": InteractionDeliveryErrorView(
                category=lifecycle.error.category,
                detail=f"Model approval delivery failed for {disclosure.model_id}.",
            ),
        }
    )


class InteractionApplicationService(Protocol):
    async def respond(
        self,
        context_id: ContextId,
        reply: InteractionReply,
        *,
        call_context: MutationCallContext,
    ) -> Result[InteractionResponseReceipt, BoundaryError]: ...

    async def revise_recorded_block(
        self,
        context_id: ContextId,
        review: AuthorizationBlockReview,
        *,
        call_context: MutationCallContext,
    ) -> Result[AuthorizationReviewReceipt, BoundaryError]: ...


class SecretInteractionApplicationService(Protocol):
    async def respond(
        self,
        context_id: ContextId,
        reply: SecretInteractionReply,
        *,
        call_context: MutationCallContext,
    ) -> Result[InteractionResponseReceipt, BoundaryError]: ...


class InteractionRuntime(OperatorRowReads, Protocol):
    """What answering a card needs of the Contexts it reaches."""

    def hold(self) -> AbstractAsyncContextManager[None]: ...
    async def require_context_access_held(self, context_id: ContextId) -> None: ...
    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt: ...
    def command_time(self) -> OccurredAt: ...
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...
    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None: ...


class _Card(NamedTuple):
    """One card as its reader meets it, with the Context it asks for."""

    context: ContextNow
    content: InteractionRequestContent
    reader: EndpointId
    answer: PostedCommunicationMessage | None


def _card(rows: ContextRows, channel_id: ChannelId, message_id: MessageId) -> _Card:
    context = context_now(rows)
    context_id = context.record.context_id
    message = rows.get(MESSAGE, str(message_id))
    if message is None or message.channel_id != channel_id:
        raise LookupError("Interaction request does not exist in this Channel")
    content = message.content
    if not isinstance(content, InteractionRequestContent):
        raise ValueError("Interaction response target is not a request")
    if content.context_id != context_id:
        raise LookupError("Interaction request does not exist in this Context")
    readers = tuple(
        member.endpoint_id
        for member in channel_members(rows, channel_id)
        if isinstance(member.descriptor, ImEndpointDescriptor)
        and member.descriptor.platform == "dashboard"
        and member.descriptor.owner_context_id == context_id
    )
    if len(readers) != 1:
        raise ContextAccessDenied(
            "Interaction requires registered operator Channel membership"
        )
    return _Card(context, content, readers[0], response_to(rows, message_id))


class _PreparedAnswer(NamedTuple):
    """An answer to commit, and what the card allowed when it was decided."""

    content: InteractionRequestContent
    command: ResolveInteraction
    # Why a positive answer would be refused now, for the rules of ancestors.
    source_refusal: str | None
    asked_by_code: bool


def _result(
    *,
    context_id: ContextId,
    run_id: RunId | None,
    message_id: MessageId,
    response: InteractionResponse,
) -> InteractionResponseReceipt:
    name: str | None = None
    decision: str | None = None
    selected_value: str | None = None
    count: int | None = None
    if isinstance(response, ApprovalResponse):
        decision = response.decision.value
    elif isinstance(response, ConfirmationResponse):
        decision = "confirmed" if response.confirmed else "cancelled"
    elif isinstance(response, CollectInputResponse | CollectSecretResponse):
        count = len(response.answers)
        name = response.answers[0].field_key if response.answers else None
    elif isinstance(response, ChooseOneResponse):
        selected_value = response.selected_value
        count = 0 if selected_value is None else 1
    elif isinstance(response, ChooseManyResponse):
        selected_value = (
            response.selected_values[0] if response.selected_values else None
        )
        count = len(response.selected_values)
    return InteractionResponseReceipt(
        status="ok",
        context_id=context_id,
        run_id=run_id,
        message_id=message_id,
        name=name,
        decision=decision,
        selected_value=selected_value,
        count=count,
    )


async def _read_through_request(
    runtime: InteractionRuntime,
    call_context: MutationCallContext,
    context_id: ContextId,
    channel_id: ChannelId,
    reader: EndpointId,
    request_message_id: MessageId,
    response_message_id: MessageId,
) -> None:
    """An answer reads its question: the reader's cursor covers the request."""

    command_id = derive_downstream_command_id(response_message_id, ADVANCE_READ_CURSOR)
    await runtime.submit(
        call_context,
        context_id,
        Command(
            command_id=command_id,
            name=ADVANCE_READ_CURSOR,
            data=AdvanceChannelReadCursor(
                channel_id=channel_id,
                reader_endpoint_id=reader,
                through_message_id=request_message_id,
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
            ),
        ),
    )


class InteractionUseCases:
    def __init__(
        self,
        runtime: InteractionRuntime,
        *,
        approval_grants: HostApprovalGrants,
        reopen_reclaimed: OperatorWorkspaceSenders | None = None,
        remember_always: Callable[[tuple[AlwaysAllowEntry, ...], str], Awaitable[None]]
        | None = None,
    ) -> None:
        self._runtime = runtime
        self._approval_grants = approval_grants
        self._reopen_reclaimed = reopen_reclaimed
        self._remember_always = remember_always

    async def respond(
        self,
        context_id: ContextId,
        reply: InteractionReply,
        *,
        call_context: MutationCallContext,
    ) -> Result[InteractionResponseReceipt, BoundaryError]:
        command_id = derive_ingress_command_id(
            call_context.idempotency_key, RESOLVE_INTERACTION
        )
        response_message_id = derive_message_id(command_id, 0)

        def prepared(rows: ContextRows, occurred_at: OccurredAt) -> _PreparedAnswer:
            card = _card(rows, reply.channel_id, reply.reply_to_message_id)
            request = card.content.request
            command = ResolveInteraction(
                context_id=context_id,
                run_id=card.content.run_id,
                channel_id=reply.channel_id,
                sender_endpoint_id=card.reader,
                request_message_id=reply.reply_to_message_id,
                response_message_id=response_message_id,
                response=reply.response,
                policy_message_ids=tuple(
                    derive_message_id(command_id, index + 1)
                    for index in range(
                        len(request.permissions)
                        if isinstance(request, ApprovalRequest)
                        else 0
                    )
                ),
                secret_bindings=(),
                occurred_at=occurred_at,
            )
            if isinstance(request, ApprovalRequest) and isinstance(
                reply.response, ApprovalResponse
            ):
                require_answer_is_current(rows, command)
            return _PreparedAnswer(
                content=card.content,
                command=command,
                source_refusal=approval_refusal(
                    rows, rows.context, card.content, reply.reply_to_message_id
                ),
                asked_by_code=code_waits_on_card(rows, reply.reply_to_message_id),
            )

        async def answer() -> InteractionResponseReceipt:
            await self._runtime.require_context_access_held(context_id)
            occurred_at = self._runtime.command_time()
            content, command, source_refusal, asked_by_code = await self._runtime.read(
                call_context.call,
                context_id,
                lambda rows: prepared(rows, occurred_at),
            )
            sender = command.sender_endpoint_id
            planned: tuple[tuple[ContextId, Command], ...] = ()
            sandbox_entries: tuple[AlwaysAllowEntry, ...] = ()
            if isinstance(content.request, ApprovalRequest) and isinstance(
                reply.response, ApprovalResponse
            ):
                sandbox_entries = content.request.sandbox_entries_for(reply.response)

                async def applied_digest(
                    writer_id: ContextId, command_id: CommandId
                ) -> str | None:
                    return await recorded_ancestor_digest(
                        await self._runtime.read_command_receipt(
                            call_context.call, writer_id, command_id
                        ),
                        command_id=command_id,
                        writer_id=writer_id,
                        get_message=lambda message_id: self._runtime.get_message(
                            writer_id, message_id
                        ),
                    )

                planned = await plan_ancestor_reviews(
                    requesting_id=context_id,
                    source_refusal=source_refusal,
                    request=content.request,
                    response=reply.response,
                    sender_endpoint_id=sender,
                    request_message_id=reply.reply_to_message_id,
                    response_message_id=response_message_id,
                    occurred_at=command.occurred_at,
                    snapshot=lambda writer_id: self._runtime.read(
                        call_context.call, writer_id, context_now
                    ),
                    subscription_id=content.subscription_id,
                    applied_digest=applied_digest,
                )
            await self._runtime.submit(
                call_context,
                context_id,
                Command(
                    command_id=command_id,
                    name=RESOLVE_INTERACTION,
                    data=command,
                ),
            )
            if (
                sandbox_entries
                and isinstance(content.request, ApprovalRequest)
                and isinstance(reply.response, ApprovalResponse)
                and not (
                    reply.response.decision is ApprovalDecision.APPROVE
                    and asked_by_code
                )
            ):
                record_answer_grants(
                    self._approval_grants,
                    str(context_id),
                    content.request.goal_epoch,
                    message_id=str(reply.reply_to_message_id),
                    once=reply.response.decision is ApprovalDecision.APPROVE,
                    entries=sandbox_entries,
                )
            if (
                self._remember_always is not None
                and isinstance(reply.response, ApprovalResponse)
                and reply.response.decision is ApprovalDecision.ALWAYS
                and sandbox_entries
            ):
                await self._remember_always(sandbox_entries, str(response_message_id))
            for writer_id, ancestor in planned:
                await self._runtime.submit(call_context, writer_id, ancestor)
            await _read_through_request(
                self._runtime,
                call_context,
                context_id,
                reply.channel_id,
                sender,
                reply.reply_to_message_id,
                response_message_id,
            )
            return _result(
                context_id=context_id,
                run_id=content.run_id,
                message_id=response_message_id,
                response=reply.response,
            )

        async def execute() -> InteractionResponseReceipt:
            # An answer is the person's input: it reopens a workspace Perdura
            # reclaimed, as a message does.
            authorize_operator_call(call_context.call)
            return await deliver_to_workspace(
                self._runtime.hold,
                None
                if self._reopen_reclaimed is None
                else self._reopen_reclaimed.sender(call_context),
                lambda: reaching(None, context_id),
                lambda _admitted, _restored: answer(),
            )

        return await boundary_result(execute)

    async def revise_recorded_block(
        self,
        context_id: ContextId,
        review: AuthorizationBlockReview,
        *,
        call_context: MutationCallContext,
    ) -> Result[AuthorizationReviewReceipt, BoundaryError]:
        """Change the blocking rule a denied card showed, without resuming it."""

        authorize_operator_call(call_context.call)

        async def execute() -> AuthorizationReviewReceipt:
            async with self._runtime.hold():
                await self._runtime.require_context_access_held(context_id)
                now, content, sender, answer = await self._runtime.read(
                    call_context.call,
                    context_id,
                    lambda rows: _card(
                        rows, review.channel_id, review.request_message_id
                    ),
                )
                request = content.request
                if not isinstance(request, ApprovalRequest):
                    raise ValueError("Permission review requires an approval card")
                if answer is None and request.waits_for_decision:
                    raise ContextCommandRefused(
                        "Answer the pending approval to change this rule and continue"
                    )
                body = None if answer is None else answer.content
                if request.waits_for_decision and (
                    not isinstance(body, InteractionResponseContent)
                    or not isinstance(body.response, ApprovalResponse)
                    or body.response.decision is not ApprovalDecision.DENY
                ):
                    raise ContextCommandRefused(
                        "Permission review follows a recorded denial"
                    )
                source = EndpointMessageSource(
                    kind=MessageSourceKind.ENDPOINT, endpoint_id=sender
                )
                if review.grant is not None:
                    return await self._reconsider_grant(
                        now,
                        request,
                        review,
                        source=source,
                        call_context=call_context,
                    )
                change = review.change
                if change is None or not any(
                    block.rule_id == change.rule_id
                    and block.writer_context_id == change.writer_context_id
                    for block in request.blocks
                ):
                    raise ContextCommandRefused(
                        "Permission review must name the blocking rule on this card"
                    )
                writer_id = change.writer_context_id
                writer = (
                    now
                    if writer_id == context_id
                    else await self._runtime.read(
                        call_context.call, writer_id, context_now
                    )
                )
                command_id = derive_ingress_command_id(
                    call_context.idempotency_key,
                    CommandName(f"context.change_permissions:{writer_id}"),
                )
                command = reviewed_permission_command(
                    writer=writer,
                    blocks=request.blocks,
                    changes=(change,),
                    command_id=command_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._runtime.command_time(),
                    source=source,
                    request_message_id=review.request_message_id,
                )
                if command is not None:
                    await self._runtime.submit(call_context, writer_id, command)
                    writer = await self._runtime.read(
                        call_context.call, writer_id, context_now
                    )
                return AuthorizationReviewReceipt(
                    writer_context_id=writer_id,
                    rule_id=change.rule_id,
                    revision=writer.record.revision,
                )

        return await boundary_result(execute)

    async def _reconsider_grant(
        self,
        now: ContextNow,
        request: ApprovalRequest,
        review: AuthorizationBlockReview,
        *,
        source: EndpointMessageSource,
        call_context: MutationCallContext,
    ) -> AuthorizationReviewReceipt:
        """Record a future grant for one exact object. The stopped work stays stopped."""

        context_id = now.record.context_id
        grant = review.grant
        if grant is None:
            raise ContextCommandRefused(
                "Permission review names one block edit or one new grant"
            )
        shown = next(
            (
                requirement
                for permission in request.permissions
                for requirement in permission.requirements
                if requirement.object == grant.object
                and requirement.level == grant.level
            ),
            None,
        )
        if shown is None or any(
            block.object == grant.object for block in request.blocks
        ):
            raise ContextCommandRefused(
                "Permission review must name an uncovered object on this card"
            )
        if (
            grant.lifetime is PermissionRuleLifetime.CONTINUING
            and not request.allow_always
        ):
            raise ContextCommandRefused(
                "This request does not offer continuing approval"
            )
        if (
            grant.lifetime is PermissionRuleLifetime.TASK
            and now.record.permission_goal_epoch != request.goal_epoch
        ):
            raise ContextCommandRefused("Approval belongs to an expired task goal")
        if not is_domain_authorization(shown):
            matches = tuple(
                entry
                for entry in request.always_allow
                if allow_covers(entry, escalation_item(entry.kind, shown))
            )
            if len(matches) != 1:
                raise ContextCommandRefused(
                    "This card did not ask for that sandbox leaving"
                )
            entry = matches[0]
            if grant.lifetime is PermissionRuleLifetime.CONTINUING:
                if self._remember_always is None:
                    raise ContextCommandRefused(
                        "Continuing sandbox approval is unavailable"
                    )
                await self._remember_always((entry,), str(review.request_message_id))
            else:
                command_id = derive_ingress_command_id(
                    call_context.idempotency_key, GRANT_WORKSPACE
                )
                await self._runtime.submit(
                    call_context,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=GRANT_WORKSPACE,
                        data=GrantWorkspace(
                            context_id=context_id,
                            goal_epoch=request.goal_epoch,
                            entries=(entry,),
                            request_message_id=review.request_message_id,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                            source=source,
                        ),
                    ),
                )
                self._approval_grants.grant(
                    str(context_id), request.goal_epoch, (entry,)
                )
            return AuthorizationReviewReceipt(
                writer_context_id=context_id,
                rule_id=derive_intent_digest(
                    "reconsidered-sandbox-grant",
                    str(review.request_message_id),
                    entry.kind.value,
                    entry.target,
                    grant.lifetime.value,
                ),
                revision=now.record.revision,
            )
        command_id = derive_ingress_command_id(
            call_context.idempotency_key,
            CommandName(f"context.change_permissions:{context_id}"),
        )
        command = reconsidered_grant_command(
            writer=now,
            grant=grant,
            command_id=command_id,
            message_id=derive_message_id(command_id, 0),
            occurred_at=self._runtime.command_time(),
            source=source,
            request_message_id=review.request_message_id,
        )
        if command is not None:
            await self._runtime.submit(call_context, context_id, command)
            now = await self._runtime.read(call_context.call, context_id, context_now)
        return AuthorizationReviewReceipt(
            writer_context_id=context_id,
            rule_id=reconsidered_grant_id(review.request_message_id, grant),
            revision=now.record.revision,
        )


class SecretInteractionUseCases:
    def __init__(self, runtime: InteractionRuntime, settings: SettingsUseCases) -> None:
        self._runtime = runtime
        self._settings = settings

    async def respond(
        self,
        context_id: ContextId,
        reply: SecretInteractionReply,
        *,
        call_context: MutationCallContext,
    ) -> Result[InteractionResponseReceipt, BoundaryError]:
        async def execute() -> InteractionResponseReceipt:
            async with self._runtime.hold():
                await self._runtime.require_context_access_held(context_id)
                now, content, sender, existing = await self._runtime.read(
                    call_context.call,
                    context_id,
                    lambda rows: _card(
                        rows, reply.channel_id, reply.reply_to_message_id
                    ),
                )
                request = content.request
                if not isinstance(request, CollectSecretRequest):
                    raise ValueError("Secret response requires a secret request")
                command_id = derive_ingress_command_id(
                    call_context.idempotency_key, RESOLVE_INTERACTION
                )
                response_message_id = derive_message_id(command_id, 0)
                if existing is not None and existing.message_id != response_message_id:
                    raise ContextCommandRefused(
                        "Secret interaction is already answered"
                    )
                if (
                    existing is None
                    and now.record.lifecycle is not ContextLifecycle.OPEN
                ):
                    raise ContextCommandRefused("Interaction Context is not open")
                fields = {field.key: field for field in request.fields}
                answers = {answer.field_key: answer for answer in reply.answers}
                if answers.keys() - fields.keys() or (
                    not reply.rejected
                    and any(
                        field.required and field.key not in answers
                        for field in request.fields
                    )
                ):
                    raise ValueError("Secret answers do not match the requested fields")
                ordered_fields = tuple(
                    (field.key, answers[field.key].value.get_secret_value())
                    for field in request.fields
                    if field.key in answers
                )
                prepared = (
                    ()
                    if not ordered_fields
                    else await self._settings.prepare_context_secret_batch(
                        context_id=context_id,
                        command_id=command_id,
                        fields=ordered_fields,
                        binding_identities=tuple(
                            (
                                SecretName(name),
                                next(
                                    (
                                        item.binding_identity
                                        for item in now.record.declarations.secret_bindings
                                        if item.name == name
                                    ),
                                    derive_secret_binding_id(
                                        command_id, SecretName(name)
                                    ),
                                ),
                            )
                            for name, _value in ordered_fields
                        ),
                    )
                )
                response = CollectSecretResponse(
                    intent=InteractionIntent.COLLECT_SECRET,
                    answers=tuple(
                        SecretReferenceAnswer(
                            field_key=item.name,
                            secret_name=item.name,
                            secret_revision=str(item.revision),
                        )
                        for item in prepared
                    ),
                    scope=reply.scope,
                    rejected=reply.rejected,
                    comment=reply.comment,
                )
                response_message_id = derive_message_id(command_id, 0)
                await self._runtime.submit(
                    call_context,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=RESOLVE_INTERACTION,
                        data=ResolveInteraction(
                            context_id=context_id,
                            run_id=content.run_id,
                            channel_id=reply.channel_id,
                            sender_endpoint_id=sender,
                            request_message_id=reply.reply_to_message_id,
                            response_message_id=response_message_id,
                            response=response,
                            policy_message_ids=tuple(
                                derive_message_id(command_id, index + 1)
                                for index in range(len(prepared))
                            ),
                            secret_bindings=tuple(
                                InteractionSecretBinding(
                                    name=item.name,
                                    revision=item.revision,
                                    binding_identity=item.binding_identity,
                                )
                                for item in prepared
                            ),
                            occurred_at=self._runtime.command_time(),
                        ),
                    ),
                )
                await _read_through_request(
                    self._runtime,
                    call_context,
                    context_id,
                    reply.channel_id,
                    sender,
                    reply.reply_to_message_id,
                    response_message_id,
                )
                if prepared:
                    settled = await self._runtime.read(
                        call_context.call, context_id, context_now
                    )
                    await self._settings.finalize_secret_batch(
                        prepared, before=now.record, after=settled.record
                    )
                return _result(
                    context_id=context_id,
                    run_id=content.run_id,
                    message_id=response_message_id,
                    response=response,
                )

        return await boundary_result(execute)
