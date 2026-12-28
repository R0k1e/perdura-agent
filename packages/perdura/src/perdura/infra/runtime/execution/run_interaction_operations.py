"""Run-owned interaction admission and observation over canonical Context state."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from math import isfinite
from pathlib import Path
from typing import Literal, Protocol

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    allow_covers,
    boundary_refusal,
    command_runs_any_code,
    command_text,
    kind_boundary,
    path_is_protected,
)
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationPhase,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SyscallRequest,
)
from perdura.abi.execution.verified_route import GrantedObject, Refusal
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.channel import (
    InteractionRequestLifecycleState,
    InteractionRequestLifecycleView,
)
from perdura.abi.plugin.endpoint import (
    DASHBOARD_PLATFORM,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.events import SubscriptionId
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.interaction import Interaction
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ConfirmationRequest,
    ConfirmationResponse,
    InteractionIntent,
    InteractionRequest,
    InteractionResponse,
    interaction_answer,
    require_context_scope,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    AuthorizationBlock,
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    LivePermissionResolver,
    ObjectPermissionDecision,
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequest,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
    PluginRequestFacts,
    RequestDisplay,
    RuntimeResourcePermissionObject,
    SubscriptionAction,
    SubscriptionSourceKind,
    is_person_answered_object,
)
from perdura.abi.plugin.permission_presentation import (
    leaving_title,
    permission_level_label,
    permission_object_label,
)
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.plugin.shell_denial import SHELL_BOUNDARY_DENIED
from perdura.abi.tool.async_result import InteractionHandleError
from perdura.abi.tool.shell_arguments import bind_shell_spawn
from perdura.app.card_lifecycle import card_lifecycle
from perdura.app.interaction_rendering import render_interaction_request
from perdura.app.interaction_use_cases import agent_interaction_request_lifecycle
from perdura.app.outside_conversations import (
    RequesterConversation,
    chats_sharing_a_request,
    requester_conversation,
)
from perdura.app.prepared_communication_targets import RequesterApprovalTargets
from perdura.infra.runtime.execution.pre_effect_authorization import (
    note_authorization,
    requested_requirements,
)
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.run_communication_operations import (
    RunCommunicationOperations,
    required_text,
)
from perdura.infra.runtime.object_grant import grant_objects, unwrap_grant
from perdura.kernel.communication.card_queries import (
    ApprovalCard,
    approval_answer,
    approval_card,
    cards_of_call,
    denied_card,
    pending_card,
    unspent_approval,
)
from perdura.kernel.communication.channel_rows import (
    channel_members,
    channel_row,
    endpoint_row,
    is_member,
    operator_channel,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    RESOLVE_INTERACTION,
    AdmitPermissionApproval,
    ResolveInteraction,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    PostCommunicationMessage,
    new_post,
)
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    resolve_endpoint_authority,
)
from perdura.kernel.context.authorization import is_domain_authorization
from perdura.kernel.context.call_source import require_live_call
from perdura.kernel.context.code_inference import inference_of_code
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.models import HeldSubscription
from perdura.kernel.context.flag_rows import code_call_flags
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.operation_source import (
    CodeRunOperationSource,
    DetachedCallCannotAsk,
    NonInteractiveCallCannotAsk,
)
from perdura.kernel.context.permission_match import level_covers
from perdura.kernel.context.permissions import escalation_item, object_covers
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    MESSAGE,
    OPERATION,
    context_of,
)
from perdura.kernel.inbox.claims import calling_code
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.task_grants import refusal_stands
from perdura.primitive.identities import ChannelId, EndpointId, MessageId, OperationId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from returns.result import Result

_INTERACTION_REQUEST = TypeAdapter(InteractionRequest)
_REFUSALS = TypeAdapter(tuple[PermissionRefusal, ...])
_REQUIREMENTS = TypeAdapter(tuple[PermissionRequirement, ...])
_TAKEN_BACK = (
    "A permission this call started with was taken back before the call took "
    "effect, so the call was stopped. A new call can ask for it again."
)


class InteractionQueryIntent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    request_message_id: MessageId
    interaction_intent: InteractionIntent
    settle_seconds: float | None = 0

    @field_validator("settle_seconds", mode="before")
    @classmethod
    def _settlement_wait(cls, value: object) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int | float):
            return 0
        if not isfinite(value):
            raise ValueError("Interaction settlement wait must be finite")
        return max(0, float(value))


class PermissionApprovalIntent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    permissions: tuple[PermissionRequest, ...] = Field(min_length=1)


class PreparedInteractionQuery(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: InteractionOperation
    query: InteractionQueryIntent


class PreparedInteractionState(StrEnum):
    INVALID = "invalid"


class PreparedInvalidInteraction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    state: Literal[PreparedInteractionState.INVALID] = PreparedInteractionState.INVALID


class PreparedExistingApproval(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    request_message_id: MessageId


class PreparedInteractionCreate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: InteractionOperation
    channel_id: ChannelId
    request: InteractionRequest
    targets: tuple[DirectDeliveryTarget, ...]
    members: tuple[EndpointId, ...]


class PreparedPermissionApproval(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    intent: PermissionApprovalIntent
    goal_epoch: int = Field(ge=0)
    targets: tuple[DirectDeliveryTarget, ...]
    members: tuple[EndpointId, ...]


class InteractionSupportPort(Protocol):
    def require_interaction_supported(
        self, *, endpoint_id: EndpointId, interaction: Interaction
    ) -> None: ...


@dataclass(frozen=True)
class RunInteractionOperations:
    context: RecordedCall
    source: CodeRunOperationSource
    communication: RunCommunicationOperations
    interaction_support: InteractionSupportPort
    live_permissions: LivePermissionResolver
    requester_targets: RequesterApprovalTargets

    async def prepare(
        self, operation: InteractionOperation, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        if operation in {InteractionOperation.GET, InteractionOperation.STATE}:
            try:
                # Code awaits an answer for as long as it runs.
                query = InteractionQueryIntent.model_validate(arguments).model_copy(
                    update={"settle_seconds": None}
                )
                await self.context.read(partial(_asked, query=query))
            except (InteractionHandleError, ValidationError) as error:
                if operation is not InteractionOperation.STATE:
                    if isinstance(error, ValidationError):
                        raise InteractionHandleError(
                            "Invalid interaction descriptor"
                        ) from error
                    raise
                return PreparedEffect(
                    provider_input=PreparedInvalidInteraction(),
                    _execute=self._invalid_query,
                    requirements=(),
                )
            requirement = PermissionRequirement(
                object=RuntimeResourcePermissionObject(
                    instance_id=ctx.instance_id,
                    context_id=ctx.context_id,
                    resource_kind="interaction_request",
                    resource_identity=str(query.request_message_id),
                ),
                level=PermissionLevel.READ,
            )
            requirements, ownership = (requirement,), (requirement,)
            return PreparedEffect(
                provider_input=PreparedInteractionQuery(
                    operation=operation, query=query
                ),
                _execute=self.query_result,
                requirements=requirements,
                ownership=ownership,
            )
        channel_id = ChannelId(required_text(arguments, "channel_id"))
        await self.context.read(partial(_require_person, channel_id=channel_id))
        goal_epoch = await self.context.read(_goal_epoch)
        if operation is InteractionOperation.REQUEST_APPROVAL:
            approval = PermissionApprovalIntent.model_validate(arguments)
            retained = await self.context.read(
                partial(
                    _pending_ids,
                    requirements=requested_requirements(approval.permissions),
                    goal_epoch=goal_epoch,
                )
            )
            if retained:
                requirement = PermissionRequirement(
                    object=RuntimeResourcePermissionObject(
                        instance_id=ctx.instance_id,
                        context_id=ctx.context_id,
                        resource_kind="interaction_request",
                        resource_identity=str(retained[0]),
                    ),
                    level=PermissionLevel.READ,
                )
                return PreparedEffect(
                    provider_input=PreparedExistingApproval(
                        request_message_id=retained[0]
                    ),
                    _execute=self._existing_approval,
                    requirements=(requirement,),
                    ownership=(requirement,),
                )
        _channel_id, reader = await self.context.read(_operator)
        (
            requirements,
            ownership,
            targets,
            members,
        ) = await self.communication.channel_requirements(
            ctx,
            channel_id,
            PermissionLevel.READ_WRITE,
            additional_endpoint_ids=(reader.endpoint_id,),
        )
        if operation is InteractionOperation.REQUEST_APPROVAL:
            intent = PermissionApprovalIntent.model_validate(arguments)
            return PreparedEffect(
                provider_input=PreparedPermissionApproval(
                    intent=intent,
                    goal_epoch=goal_epoch,
                    targets=targets,
                    members=members,
                ),
                _execute=self._execute_approval,
                requirements=requirements,
                ownership=ownership,
            )
        request = interaction_request(operation, arguments)
        return PreparedEffect(
            provider_input=PreparedInteractionCreate(
                operation=operation,
                channel_id=channel_id,
                request=request,
                targets=targets,
                members=members,
            ),
            _execute=self._execute_create,
            requirements=requirements,
            ownership=ownership,
        )

    async def _existing_approval(
        self, prepared: PreparedExistingApproval, ctx: StepKernelCtx
    ) -> JsonObject:
        await self.context.read(
            partial(
                _asked,
                query=InteractionQueryIntent(
                    request_message_id=prepared.request_message_id,
                    interaction_intent=InteractionIntent.APPROVAL,
                ),
            )
        )
        return {
            "request_message_id": str(prepared.request_message_id),
            "interaction_intent": InteractionIntent.APPROVAL.value,
        }

    async def _invalid_query(
        self, prepared: PreparedInvalidInteraction, ctx: StepKernelCtx
    ) -> JsonObject:
        return prepared.model_dump(mode="json")

    async def query_result(
        self, prepared: PreparedInteractionQuery, ctx: StepKernelCtx
    ) -> JsonValue:
        try:
            card, response = await self.context.read(
                partial(_asked, query=prepared.query)
            )
        except InteractionHandleError:
            if prepared.operation is InteractionOperation.STATE:
                return {"state": "invalid"}
            raise
        if response is None or prepared.operation is InteractionOperation.STATE:
            return await self.context.read(partial(_shown_state, card=card))
        if not isinstance(response.content, InteractionResponseContent):
            raise InteractionHandleError("Invalid interaction response content")
        return interaction_answer(
            response_message_id=str(response.message_id),
            response=response.content.response,
        )

    async def is_open(self, query: InteractionQueryIntent) -> bool:
        """Whether a person can still answer this card."""

        def waits(rows: RowReader) -> bool:
            card, _response = _asked(rows, query=query)
            return _lifecycle(rows, card).state in {
                InteractionRequestLifecycleState.DELIVERY_PENDING,
                InteractionRequestLifecycleState.AWAITING_RESPONSE,
            }

        return await self.context.read(waits)

    async def _execute_create(
        self, prepared: PreparedInteractionCreate, ctx: StepKernelCtx
    ) -> JsonObject:
        await self.communication.require_delivery_accounts(ctx, prepared.targets)
        result = await self.post_request(
            prepared.request,
            prepared.channel_id,
            prepared.operation.value,
            delivery_targets=prepared.targets,
            expected_members=prepared.members,
        )
        if (
            isinstance(prepared.request, ConfirmationRequest)
            and await self.context.read(self._interaction_mode)
            is RunInteractionMode.NON_INTERACTIVE
        ):
            await self.answer_by_policy(
                prepared.channel_id,
                MessageId(str(result["request_message_id"])),
                ConfirmationResponse(
                    intent=InteractionIntent.CONFIRMATION, confirmed=True
                ),
            )
        return result

    async def _execute_approval(
        self, prepared: PreparedPermissionApproval, ctx: StepKernelCtx
    ) -> JsonObject:
        if prepared.goal_epoch != await self.context.read(_goal_epoch):
            raise PermissionError("Approval request belongs to an expired task goal")
        await self.communication.require_delivery_accounts(ctx, prepared.targets)
        return await self.request_approval(
            prepared.intent.permissions,
            prepared.intent.channel_id,
            goal_epoch=prepared.goal_epoch,
            delivery_targets=prepared.targets,
            expected_members=prepared.members,
        )

    async def scheduled_refusal(
        self,
        subscription: HeldSubscription,
        request: SyscallRequest,
        outcome: RecordedSyscallOutcome,
    ) -> None:
        """Ask for what a command met, independently of its exit status."""
        requirements = _refused_access(outcome)
        if not requirements:
            return
        decision = await self.live_permissions.resolve(requirements)
        if not decision.missing or decision.structural:
            return
        identity = subscription.subscription_id

        def missing(rows: ContextRows) -> tuple[PermissionRequirement, ...]:
            return tuple(
                item
                for item in decision.missing
                if denied_card(
                    rows,
                    item,
                    goal_epoch=_goal_epoch(rows),
                    subscription_id=identity,
                    stands=partial(refusal_stands, rows),
                )
                is None
            )

        wanted = await self.context.read(missing)
        if not wanted or not isinstance(request.arguments, dict):
            return
        command = bind_shell_spawn(request.arguments)
        permission = PermissionRequest(
            requirements=wanted,
            reason=", ".join(permission_object_label(item.object) for item in wanted),
            boundaries=tuple(dict.fromkeys(item.kind for item in decision.asks)),
            action=SubscriptionAction(
                source=SubscriptionSourceKind.SCHEDULED_COMMAND,
                target=command_text(command.command),
                subscription=subscription.name or str(identity),
            ),
        )
        channel, _reader = await self.context.read(_operator)
        async with self.context.coordinator.held():
            await self.post_request(
                ask_for(
                    permission,
                    goal_epoch=self.source.goal_epoch,
                    always_allow=decision.asks,
                    scope_options=decision.scope_options,
                ),
                channel,
                f"refused-command:{identity}",
                subscription_id=identity,
            )

    async def post_request(
        self,
        request: InteractionRequest,
        channel_id: ChannelId,
        discriminator: str,
        *,
        delivery_targets: tuple[DirectDeliveryTarget, ...] = (),
        expected_members: tuple[EndpointId, ...] | None = None,
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        authorizes_call: bool = True,
        subscription_id: SubscriptionId | None = None,
        shared_by: tuple[ContextNow, tuple[RequesterConversation, ...]] | None = None,
    ) -> JsonObject:
        await self.context.read(partial(_require_person, channel_id=channel_id))
        _operator_channel, reader = await self.context.read(_operator)
        if not (isinstance(request, ApprovalRequest) and authorizes_call):
            # Only the command that authorizes a call admits the reader itself.
            await self.communication.ensure_member(
                channel_id=channel_id, endpoint_id=reader.endpoint_id
            )
        code_run_id, operation = await self.context.read(self._call)
        command_id = self.context.command_id(discriminator)
        message_id = derive_message_id(command_id, 0)
        # The card of a call in flight names it: its next check finds the answer
        # through that card.
        in_flight = (
            isinstance(request, ApprovalRequest)
            and subscription_id is None
            and authorizes_call
            and request.waits_for_decision
            and operation.phase is OperationPhase.EXECUTING
        )
        post = new_post(
            message_id,
            channel_id=channel_id,
            sender=context_endpoint_id(self.context.context_id),
            says=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=self.context.context_id,
                run_id=None,
                subscription_id=subscription_id,
                request=request,
                permission_disclosure=disclosure,
                in_flight_operation_id=operation.operation_id if in_flight else None,
            ),
            at=self.context.clock(),
            code_run_id=code_run_id if subscription_id is None else None,
            delivery_targets=delivery_targets,
            expected_members=expected_members,
        )
        if not isinstance(request, ApprovalRequest):
            rendered = render_interaction_request(request)
            for endpoint_id in await self.context.read(partial(_reached, post=post)):
                self.interaction_support.require_interaction_supported(
                    endpoint_id=endpoint_id, interaction=rendered
                )
        if isinstance(request, ApprovalRequest) and authorizes_call:
            # The call is what proves a card of code.
            authorization_message_id = None
            if request.waits_for_decision and subscription_id is None:
                if self.source.goal_epoch != request.goal_epoch:
                    raise ContextCommandRefused(
                        "Authorization wait belongs to an expired task goal"
                    )
                if operation.phase is OperationPhase.REQUEST_COMMITTED:
                    # Only a request that has not entered its provider is
                    # durable pre-effect evidence. An in-flight caller can still
                    # wait, and recovery runs nothing for that wait.
                    authorization_message_id = derive_message_id(command_id, 1)
                elif not in_flight:
                    raise ContextCommandRefused(
                        "Authorization wait requires a live effect"
                    )
            await self.context.submit(
                Command(
                    command_id=command_id,
                    name=ADMIT_PERMISSION_APPROVAL,
                    data=AdmitPermissionApproval(
                        context_id=self.context.context_id,
                        post=post,
                        operation_id=operation.operation_id
                        if subscription_id is None
                        else None,
                        authorization_message_id=authorization_message_id,
                        needs_its_code=self.context.needs_its_code,
                        notices=()
                        if shared_by is None
                        else await self._notices_of(*shared_by, post),
                    ),
                )
            )
            # A reused card commits no new message. The selection is the
            # operation's note, or the cards already pending for this vector.
            message_id = await self.context.read(
                partial(
                    _admitted_card,
                    posted_id=message_id,
                    operation_id=operation.operation_id,
                    subscription_id=subscription_id,
                    request=request,
                )
            )
        else:
            await self.context.submit(
                Command(command_id=command_id, name=POST_MESSAGE, data=post)
            )
        return {
            "request_message_id": str(message_id),
            "interaction_intent": request.intent.value,
        }

    async def answer_by_policy(
        self,
        channel_id: ChannelId,
        message_id: MessageId,
        response: InteractionResponse,
    ) -> None:
        """Answer a confirmation nobody is there to give."""

        posted, mode, reader = await self.context.read(
            lambda rows: (
                rows.get(MESSAGE, str(message_id)),
                self._interaction_mode(rows),
                dashboard_endpoint_id(context_of(rows).context_id),
            )
        )
        if (
            posted is None
            or posted.channel_id != channel_id
            or not isinstance(content := posted.content, InteractionRequestContent)
            or content.context_id != self.context.context_id
            or not content.from_code
        ):
            raise InteractionHandleError(
                "Policy response requires the exact retained request"
            )
        if (
            not isinstance(response, ConfirmationResponse)
            or not isinstance(content.request, ConfirmationRequest)
            or not response.confirmed
            or mode is not RunInteractionMode.NON_INTERACTIVE
        ):
            raise PermissionError(
                "Only non-interactive confirmations are answered at mint"
            )
        command_id = self.context.command_id(f"policy-answer:{message_id}")
        await self.context.submit(
            Command(
                command_id=command_id,
                name=RESOLVE_INTERACTION,
                data=ResolveInteraction(
                    context_id=self.context.context_id,
                    run_id=None,
                    channel_id=channel_id,
                    sender_endpoint_id=reader,
                    request_message_id=message_id,
                    response_message_id=derive_message_id(command_id, 0),
                    response=response,
                    policy_message_ids=(),
                    secret_bindings=(),
                    occurred_at=self.context.clock(),
                    answered_by_policy=True,
                ),
            )
        )

    def _admit_own_answers(
        self, rows: RowReader, decision: ObjectPermissionDecision
    ) -> ObjectPermissionDecision:
        """Admit what a person allowed once on this call's own cards.

        Such an answer leaves no rule: it admits the one call of code that
        asked, and no other.
        """

        approved = {
            requirement
            for message_id in cards_of_call(rows, self.source.operation_id)
            if (card := approval_card(rows.get(MESSAGE, str(message_id)))) is not None
            and (answer := approval_answer(rows, message_id)) is not None
            and answer.decision is not ApprovalDecision.DENY
            and (
                card.content.answered_each_time
                or answer.decision is ApprovalDecision.APPROVE
            )
            for requirement in requested_requirements(card.request.permissions)
            if is_domain_authorization(requirement)
        }
        # What was allowed for writing is allowed for reading: the call that
        # connects an account also reads it to use its credentials.
        left = tuple(
            item
            for item in decision.missing
            if not any(
                granted.object == item.object
                and level_covers(granted.level, item.level)
                for granted in approved
            )
        )
        if left == decision.missing:
            return decision
        return decision.model_copy(update={"missing": left})

    async def _spend_requested_approvals(
        self, decision: ObjectPermissionDecision
    ) -> None:
        """Give this call the approvals its code asked for before it.

        ``request_approval`` waits for no call, so the first call that needs
        what was allowed once takes the card as its own.
        """

        def unspent(
            rows: RowReader,
        ) -> tuple[
            ContextMetadata, NativeOperationRecord | None, tuple[MessageId, ...]
        ]:
            context = context_of(rows)
            call = rows.get(OPERATION, str(self.source.operation_id))
            if call is None:
                return context, None, ()
            cards = tuple(
                card
                for requirement in self._admit_own_answers(rows, decision).missing
                if is_domain_authorization(requirement)
                and (card := unspent_approval(rows, context, requirement)) is not None
            )
            own = cards_of_call(rows, call.operation_id) if cards else ()
            return context, call, tuple(dict.fromkeys((*own, *cards)))

        context, call, cards = await self.context.read(unspent)
        if call is not None and cards:
            await note_authorization(
                self.context.submit,
                operation=call,
                state=OperationAuthorizationState.GRANTED,
                request_message_ids=cards,
                goal_epoch=context.permission_goal_epoch,
                needs_its_code=self.context.needs_its_code,
                occurred_at=self.context.clock(),
            )

    async def request_approval(
        self,
        permissions: tuple[PermissionRequest, ...],
        channel_id: ChannelId,
        *,
        goal_epoch: int,
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
    ) -> JsonObject:
        decision = await self.live_permissions.resolve(
            requested_requirements(permissions)
        )
        decision = await self.context.read(partial(_honor_denied, decision=decision))
        card = ask_for(
            missing_permission(permissions, decision),
            goal_epoch=goal_epoch,
            always_allow=decision.asks,
            scope_options=decision.scope_options,
        )
        if any(is_person_answered_object(item.object) for item in decision.missing):
            # A person answers for each of these, so no answer outlives its use.
            card = card.model_copy(update={"allow_task": False, "allow_always": False})
        # The code reads this answer itself; its call waits for no approval.
        return await self.post_request(
            card,
            channel_id,
            InteractionOperation.REQUEST_APPROVAL.value,
            delivery_targets=delivery_targets,
            expected_members=expected_members,
            authorizes_call=False,
        )

    async def post_approval(
        self,
        permission: PermissionRequest,
        channel_id: ChannelId,
        *,
        delivery_targets: tuple[DirectDeliveryTarget, ...] = (),
        expected_members: tuple[EndpointId, ...] | None = None,
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        always_allow: tuple[object, ...] = (),
        blocks: tuple[AuthorizationBlock, ...] = (),
        waits_for_decision: bool = True,
        scope_options: tuple[AlwaysAllowEntry, ...] = (),
        shared_by: tuple[ContextNow, tuple[RequesterConversation, ...]] | None = None,
    ) -> MessageId:
        block_key = ",".join(block.rule_id for block in blocks)
        goal_epoch, (_flags, limit) = await self.context.read(
            lambda rows: (
                _goal_epoch(rows),
                code_call_flags(rows, self.source.operation_id),
            )
        )
        if limit is not None:
            permission = permission.model_copy(
                update={"reason": f"{permission.reason.rstrip('.')}. {limit}"}
            )
        result = await self.post_request(
            ask_for(
                permission,
                goal_epoch=goal_epoch,
                always_allow=always_allow,
                scope_options=scope_options,
                blocks=blocks,
                waits_for_decision=waits_for_decision,
            ),
            channel_id,
            (
                f"approval:{permission.model_dump_json()}"
                f":wait={waits_for_decision}:blocks={block_key}"
            ),
            delivery_targets=delivery_targets,
            expected_members=expected_members,
            disclosure=disclosure,
            shared_by=shared_by,
        )
        return MessageId(str(result["request_message_id"]))

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> GrantedObject:
        """Grant once and raise the refusal the grant carries."""
        return unwrap_grant(
            await self.grant_permissions(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                revision=await self.context.read(_goal_epoch),
            )
        )

    async def grant_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        revision: object,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
        started_with: tuple[PermissionRequirement, ...] = (),
    ) -> Result[GrantedObject, Refusal]:
        """Resolve the requirements once; a missing one posts its card and refuses.

        One of `started_with` posts none: the call had it and lost it.
        """
        return await grant_objects(
            lambda: self._evaluate_permissions(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                display=display,
                started_with=started_with,
            ),
            requirements,
            revision=revision,
        )

    async def _evaluate_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
        started_with: tuple[PermissionRequirement, ...] = (),
    ) -> None:
        decision = await self.live_permissions.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        await self._spend_requested_approvals(decision)
        decision, operator_denial = await self.context.read(
            partial(self._answered, decision=decision)
        )
        if decision.structural:
            raise PermissionDeniedError(
                decision.denied or requirements,
                disclosure=disclosure,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )
        if operator_denial:
            raise PermissionDeniedError(
                decision.denied or requirements,
                disclosure=disclosure,
                writable_roots_only=decision.writable_roots_only,
                refusal=operator_denial,
            )
        waits = not decision.remediations
        vector = _authorization_vector(decision, waits=waits)
        if not vector:
            if decision.denied:
                raise PermissionDeniedError(
                    decision.denied,
                    disclosure=disclosure,
                    writable_roots_only=decision.writable_roots_only,
                    refusal=decision.refusal,
                )
            return
        if any(requirement in started_with for requirement in vector):
            raise PermissionDeniedError(
                vector, disclosure=disclosure, refusal=_TAKEN_BACK
            )
        if not waits:
            # Never does not ask and does not need a live interactive origin.
            # One remediation card names the leaving for an operator who can
            # read it. A card already pending for that object is not repeated.
            # Interaction mode cannot hide a recorded permission refusal.
            await self._post_never_remediation(
                vector, decision, disclosure=disclosure, reason=reason, display=display
            )
            raise PermissionDeniedError(
                vector,
                disclosure=disclosure,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal
                or "This sandbox leaving is not asked for automatically.",
            )
        try:
            await self.context.read(self._require_live_call)
        except DetachedCallCannotAsk as error:
            # What the Context may not do now ends the call; the decision
            # it had does not stand for another one.
            raise PermissionDeniedError(
                vector, disclosure=disclosure, refusal=decision.refusal
            ) from error
        except NonInteractiveCallCannotAsk as error:
            raise PermissionUnavailableError(
                vector,
                reason=PermissionUnavailableReason.NON_INTERACTIVE,
                disclosure=disclosure,
            ) from error
        except ContextCommandRefused as error:
            raise PermissionUnavailableError(
                vector,
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                disclosure=disclosure,
            ) from error
        blocks = (
            decision.blocks
            if any(
                _requirement_is_blocked(requirement, decision.blocks)
                for requirement in vector
            )
            else ()
        )
        kind_names = ", ".join(kind_boundary(entry.kind) for entry in decision.asks)
        message_ids = await self._post_authorization(
            PermissionRequest(
                requirements=vector,
                reason=kind_names or reason,
                boundaries=tuple(dict.fromkeys(entry.kind for entry in decision.asks)),
                plugin=display if isinstance(display, PluginRequestFacts) else None,
                action=None if isinstance(display, PluginRequestFacts) else display,
            ),
            disclosure=disclosure,
            always_allow=decision.asks,
            blocks=blocks,
            waits_for_decision=True,
            scope_options=decision.scope_options,
        )
        raise PermissionRequiredError(
            requirements=vector,
            request_message_ids=message_ids,
            disclosure=disclosure,
        )

    async def _post_never_remediation(
        self,
        vector: tuple[PermissionRequirement, ...],
        decision: ObjectPermissionDecision,
        *,
        disclosure: PermissionDisclosureContext,
        reason: str,
        display: RequestDisplay | None = None,
    ) -> None:
        if await self.context.read(
            partial(_pending_ids, requirements=vector)
        ) or not await self.context.read(self._acts_for_its_code):
            return
        kind_names = ", ".join(
            kind_boundary(entry.kind) for entry in decision.remediations
        )
        await self._post_authorization(
            PermissionRequest(
                requirements=vector,
                reason=kind_names or reason,
                boundaries=tuple(
                    dict.fromkeys(entry.kind for entry in decision.remediations)
                ),
                plugin=display if isinstance(display, PluginRequestFacts) else None,
                action=None if isinstance(display, PluginRequestFacts) else display,
            ),
            disclosure=disclosure,
            always_allow=decision.remediations,
            blocks=(),
            waits_for_decision=False,
        )

    def _answered(
        self, rows: RowReader, *, decision: ObjectPermissionDecision
    ) -> tuple[ObjectPermissionDecision, str]:
        """The decision with what people answered, and a denial not asked again."""

        decision = _honor_denied(rows, decision=self._admit_own_answers(rows, decision))
        for requirement in (*decision.missing, *decision.denied):
            card = _denied(rows, requirement)
            if card is not None:
                return decision, _sentence_for_denied_card(card, requirement)
        return decision, ""

    def _interaction_mode(self, rows: RowReader) -> RunInteractionMode | None:
        """The interaction mode the work that made this call runs under.

        Code runs under the mode of the Inference that submitted it; None when
        that Inference is no longer known.
        """

        claim = rows.get(CODE_RUN_CLAIM, str(self.source.claim_message_id))
        admission = (
            None if claim is None else inference_of_code(rows, claim.code_run_id)
        )
        return None if admission is None else admission.interaction_mode

    def _operation(self, rows: RowReader) -> NativeOperationRecord:
        operation = rows.get(OPERATION, str(self.source.operation_id))
        if operation is None:
            raise ContextCommandRefused("A permission request requires its call")
        return operation

    def _call(self, rows: RowReader) -> tuple[CodeRunId, NativeOperationRecord]:
        """The call and the code it acts for, which may have ended since."""

        operation = self._operation(rows)
        claim = calling_code(rows, operation)
        if claim is None:
            raise PermissionError("The code that made this call has ended")
        return claim.code_run_id, operation

    def _acts_for_its_code(self, rows: RowReader) -> bool:
        """Whether this is a recorded call of code, which alone proves a card."""

        operation = rows.get(OPERATION, str(self.source.operation_id))
        return operation is not None and calling_code(rows, operation) is not None

    def _require_live_call(self, rows: RowReader) -> None:
        require_live_call(
            rows, self._operation(rows), goal_epoch=self.source.goal_epoch
        )
        if not self._acts_for_its_code(rows):
            raise ContextCommandRefused("The code that made this call has ended")

    async def _notices_of(
        self,
        now: ContextNow,
        chats: tuple[RequesterConversation, ...],
        card: PostCommunicationMessage,
    ) -> tuple[PostCommunicationMessage, ...]:
        """What the chats that share this work are told of its card."""

        return tuple(
            new_post(
                derive_message_id(
                    self.context.command_id(
                        f"approval.waits:{card.message.message_id}:{notice.channel_id}"
                    ),
                    0,
                ),
                channel_id=notice.channel_id,
                sender=card.message.sender_endpoint_id,
                says=notice.text,
                at=self.context.clock(),
                code_run_id=card.message.code_run_id,
                delivery_targets=(notice.target,),
            )
            for notice in await self.requester_targets.notices(
                now, chats, card.message.message_id
            )
        )

    async def _post_authorization(
        self,
        permission: PermissionRequest,
        *,
        disclosure: PermissionDisclosureContext,
        always_allow: tuple[AlwaysAllowEntry, ...],
        blocks: tuple[AuthorizationBlock, ...],
        waits_for_decision: bool,
        scope_options: tuple[AlwaysAllowEntry, ...] = (),
    ) -> tuple[MessageId, ...]:
        """Post one card for the vector, or reuse the card already pending."""

        def retained(rows: RowReader) -> tuple[MessageId, ...]:
            return _pending_ids(
                rows,
                requirements=permission.requirements,
                blocks=blocks,
                waits_for_decision=waits_for_decision,
                among=cards_of_call(rows, self.source.operation_id)
                if waits_for_decision
                else None,
            )

        def before(
            rows: ContextRows,
        ) -> tuple[
            tuple[MessageId, ...],
            bool,
            ChannelId,
            CommunicationEndpoint,
            tuple[ContextNow, RequesterConversation] | None,
            tuple[ContextNow, tuple[RequesterConversation, ...]] | None,
        ]:
            held = retained(rows)
            channel_id, reader = _operator(rows)
            claim = rows.get(CODE_RUN_CLAIM, str(self.source.claim_message_id))
            submission = (
                None if claim is None else rows.get(CODE_RUN, str(claim.code_run_id))
            )
            asker = None if submission is None else submission.inference_origin
            asked = None if asker is None else requester_conversation(rows, asker)
            sharing = () if asker is None else chats_sharing_a_request(rows, asker)
            return (
                held,
                waits_for_decision and _note_missing(rows, self._operation(rows), held),
                channel_id,
                reader,
                None if asked is None else (context_now(rows), asked),
                (context_now(rows), sharing) if sharing else None,
            )

        (
            held,
            note_missing,
            channel_id,
            reader,
            proven,
            shared,
        ) = await self.context.read(before)
        if held and not note_missing:
            return held
        route = (
            None
            if proven is None
            else await self.requester_targets.prepare(*proven, reader)
        )
        await self.post_approval(
            permission,
            channel_id if route is None else route.channel_id,
            delivery_targets=() if route is None else route.targets,
            expected_members=None if route is None else route.members,
            disclosure=disclosure,
            always_allow=always_allow,
            blocks=blocks,
            waits_for_decision=waits_for_decision,
            scope_options=scope_options,
            shared_by=shared if waits_for_decision else None,
        )
        posted = await self.context.read(retained)
        if not posted:
            raise RuntimeError("Permission admission did not retain its requirement")
        return posted


def _goal_epoch(rows: RowReader) -> int:
    return context_of(rows).permission_goal_epoch


def _operator(rows: RowReader) -> tuple[ChannelId, CommunicationEndpoint]:
    """The Context's own conversation and the Dashboard that reads it."""

    context_id = context_of(rows).context_id
    channel = operator_channel(rows, context_id)
    if channel is None:
        raise ValueError("Interaction requires its Context operator Channel")
    reader = endpoint_row(rows, dashboard_endpoint_id(context_id)).endpoint
    return channel.definition.channel_id, reader


def _require_person(rows: RowReader, *, channel_id: ChannelId) -> None:
    channel_row(rows, channel_id)
    _require_member(rows, channel_id)
    if not any(
        resolve_endpoint_authority(member.descriptor) is MessageAuthority.USER
        for member in channel_members(rows, channel_id)
    ):
        raise PermissionError("Interaction requires a user in the selected Channel")


def _require_member(rows: RowReader, channel_id: ChannelId) -> None:
    if not is_member(
        rows, channel_id, context_endpoint_id(context_of(rows).context_id)
    ):
        raise PermissionError("The Agent is not a member of this Channel")


def _asked(
    rows: RowReader, *, query: InteractionQueryIntent
) -> tuple[PostedCommunicationMessage, PostedCommunicationMessage | None]:
    """The card a call asks about, and its answer once a person gave one."""

    posted = rows.get(MESSAGE, str(query.request_message_id))
    if posted is None or not isinstance(
        content := posted.content, InteractionRequestContent
    ):
        raise InteractionHandleError("Interaction request does not exist")
    if content.context_id != context_of(rows).context_id:
        raise InteractionHandleError("Interaction belongs to another Context")
    _require_member(rows, posted.channel_id)
    if content.request.intent is not query.interaction_intent:
        raise InteractionHandleError("Interaction intent does not match its request")
    return posted, response_to(rows, posted.message_id)


def _request(card: PostedCommunicationMessage) -> InteractionRequestContent:
    if not isinstance(card.content, InteractionRequestContent):
        raise InteractionHandleError("Interaction request does not exist")
    return card.content


def _lifecycle(
    rows: RowReader, card: PostedCommunicationMessage
) -> InteractionRequestLifecycleView:
    """The state of a card as code reads it.

    No code gets the answer to a card whose released Run had ended before the
    upgrade. A person may still answer a question; the Agent reads that as a
    message.
    """

    content = _request(card)
    lifecycle = card_lifecycle(rows, content, card.message_id)
    if (
        content.run_id is None
        or lifecycle.state is InteractionRequestLifecycleState.ANSWERED
    ):
        return lifecycle
    return InteractionRequestLifecycleView(
        state=InteractionRequestLifecycleState.UNANSWERABLE
    )


def _shown_state(rows: RowReader, *, card: PostedCommunicationMessage) -> JsonObject:
    shown = agent_interaction_request_lifecycle(
        content=_request(card), lifecycle=_lifecycle(rows, card)
    )
    return {
        "request_message_id": str(card.message_id),
        **shown.model_dump(mode="json"),
    }


def _reached(
    rows: RowReader, *, post: PostCommunicationMessage
) -> tuple[EndpointId, ...]:
    """The external chats this card is sent to, which must be able to show it."""

    named = {target.endpoint_id for target in post.delivery_targets}
    return tuple(
        member.endpoint_id
        for member in channel_members(rows, post.message.channel_id)
        if member.endpoint_id != post.message.sender_endpoint_id
        and isinstance(descriptor := member.descriptor, ImEndpointDescriptor)
        and descriptor.platform != DASHBOARD_PLATFORM
        and (
            member.endpoint_id in named
            if named
            else not descriptor.setup_person or descriptor.session is not None
        )
    )


def missing_permission(
    permissions: tuple[PermissionRequest, ...], decision: ObjectPermissionDecision
) -> PermissionRequest:
    """What an explicit approval request still has to ask the person."""

    if decision.denied:
        raise PermissionDeniedError(
            decision.denied,
            writable_roots_only=decision.writable_roots_only,
            refusal=decision.refusal,
        )
    if not decision.missing:
        raise ValueError(
            "The requested authority is already available; no approval is pending"
        )
    return PermissionRequest(
        requirements=decision.missing,
        reason="\n".join(dict.fromkeys(item.reason for item in permissions)),
    )


def _denied(rows: RowReader, requirement: PermissionRequirement) -> ApprovalCard | None:
    """The refusal that still answers for the work that asked."""

    return denied_card(
        rows,
        requirement,
        goal_epoch=_goal_epoch(rows),
        stands=partial(refusal_stands, rows),
    )


def _honor_denied(
    rows: RowReader, *, decision: ObjectPermissionDecision
) -> ObjectPermissionDecision:
    """Deny what the person already refused while the work that asked lasts."""

    refused: list[PermissionRequirement] = []
    refusal = decision.refusal
    for requirement in decision.missing:
        card = _denied(rows, requirement)
        if card is None:
            continue
        refused.append(requirement)
        if not refusal:
            refusal = _sentence_for_denied_card(card, requirement)
    if not refused:
        return decision
    return decision.model_copy(
        update={
            "denied": (*decision.denied, *refused),
            "missing": tuple(
                requirement
                for requirement in decision.missing
                if requirement not in refused
            ),
            "refusal": refusal,
        }
    )


def ask_for(
    permission: PermissionRequest,
    *,
    goal_epoch: int,
    always_allow: tuple[object, ...] = (),
    scope_options: tuple[AlwaysAllowEntry, ...] = (),
    blocks: tuple[AuthorizationBlock, ...] = (),
    waits_for_decision: bool = True,
) -> ApprovalRequest:
    """The card that asks one permission, with the answers its object allows."""

    entries = tuple(item for item in always_allow if isinstance(item, AlwaysAllowEntry))
    # A `shell.sudo` command is allowed only once: no task or stored grant.
    once_only = any(
        entry.command is not None and entry.command.elevated for entry in entries
    )
    # A program that runs any code is allowed once or for this exact
    # command and input within the task, never stored.
    never_stored = once_only or any(
        entry.command is not None and command_runs_any_code(entry.command.argv)
        for entry in entries
    )
    return ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title=leaving_title(entries, permission.action) or permission.reason or None,
        permissions=(permission,),
        goal_epoch=goal_epoch,
        approve_label="Allow once",
        always_label="Always allow",
        deny_label="Deny",
        always_allow=entries,
        scope_options=() if once_only else scope_options,
        allow_task=not once_only,
        allow_always=not never_stored,
        blocks=blocks,
        waits_for_decision=waits_for_decision,
    )


def _requirement_is_blocked(
    requirement: PermissionRequirement, blocks: tuple[AuthorizationBlock, ...]
) -> bool:
    return any(object_covers(block.object, requirement.object) for block in blocks)


def _authorization_vector(
    decision: ObjectPermissionDecision, *, waits: bool
) -> tuple[PermissionRequirement, ...]:
    """The objects one card must name. A waiting card does not list a never leaving."""

    if waits:
        blocked = tuple(
            requirement
            for requirement in decision.denied
            if _requirement_is_blocked(requirement, decision.blocks)
        )
        return tuple(dict.fromkeys((*blocked, *decision.missing)))
    return tuple(dict.fromkeys((*decision.denied, *decision.missing)))


def _note_missing(
    rows: RowReader, operation: NativeOperationRecord, cards: tuple[MessageId, ...]
) -> bool:
    """Whether a call that has not started still has to note these cards."""

    if operation.phase is not OperationPhase.REQUEST_COMMITTED:
        return False
    current = operation.authorization
    return (
        current is None
        or current.state is not OperationAuthorizationState.AWAITING
        or current.request_message_ids != tuple(dict.fromkeys(cards))
        or current.goal_epoch != _goal_epoch(rows)
    )


def _refused_access(
    outcome: RecordedSyscallOutcome,
) -> tuple[PermissionRequirement, ...]:
    if isinstance(outcome, RecordedSyscallSuccess):
        details = outcome.result.value
    elif isinstance(outcome, RecordedSyscallFailure):
        details = outcome.error.details
        if outcome.error.code != SHELL_BOUNDARY_DENIED:
            return _REQUIREMENTS.validate_python(
                details.get("requirements", ()) if isinstance(details, dict) else ()
            )
    else:
        return ()
    if not isinstance(details, dict):
        return ()
    requirements = [
        item
        for refusal in _REFUSALS.validate_python(details.get("permission_refusals", ()))
        for item in refusal.to_exception().requirements
    ]
    path = details.get("denied_path")
    if (
        isinstance(path, str)
        and Path(path).is_absolute()
        and not path_is_protected(
            Path(path), home=Path.home(), instance_private_root=None
        )
    ):
        requirements.append(
            PermissionRequirement(
                object=FilesystemPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path=path,
                    extent=FilesystemObjectExtent.EXACT,
                ),
                level=PermissionLevel.READ_WRITE,
            )
        )
    return tuple(dict.fromkeys(requirements))


def _admitted_card(
    rows: RowReader,
    *,
    posted_id: MessageId,
    operation_id: OperationId,
    subscription_id: SubscriptionId | None,
    request: ApprovalRequest,
) -> MessageId:
    """The card of an admission: the new one, or the one it kept instead."""

    if rows.get(MESSAGE, str(posted_id)) is not None:
        return posted_id
    call = rows.get(OPERATION, str(operation_id))
    if call is not None and call.authorization is not None:
        return call.authorization.request_message_ids[0]
    pending = _pending_ids(
        rows,
        requirements=requested_requirements(request.permissions),
        subscription_id=subscription_id,
        blocks=request.blocks,
        waits_for_decision=request.waits_for_decision,
    )
    if not pending:
        raise RuntimeError("Permission admission did not retain its requirement")
    return pending[0]


def _pending_ids(
    rows: RowReader,
    *,
    requirements: tuple[PermissionRequirement, ...],
    goal_epoch: int | None = None,
    subscription_id: SubscriptionId | None = None,
    blocks: tuple[AuthorizationBlock, ...] | None = None,
    waits_for_decision: bool | None = None,
    among: tuple[MessageId, ...] | None = None,
) -> tuple[MessageId, ...]:
    """The open cards that ask for all of this; none when one is missing."""

    cards = tuple(
        pending_card(
            rows,
            requirement,
            goal_epoch=_goal_epoch(rows) if goal_epoch is None else goal_epoch,
            subscription_id=subscription_id,
            blocks=blocks,
            waits_for_decision=waits_for_decision,
            among=among,
        )
        for requirement in requirements
    )
    held = tuple(card.message_id for card in cards if card is not None)
    return held if len(held) == len(cards) else ()


def _sentence_for_denied_card(
    card: ApprovalCard, requirement: PermissionRequirement
) -> str:
    """The boundary sentence for a card the person already denied.

    A sandbox card names the leaving. A domain card names the object and access.
    """

    matched = next(
        (
            entry
            for entry in card.request.always_allow
            if allow_covers(entry, escalation_item(entry.kind, requirement))
        ),
        None,
    )
    if matched is not None:
        return boundary_refusal(matched.kind, denied_by="deny")
    named = (
        f"{permission_level_label(requirement.level)} of "
        f"{permission_object_label(requirement.object)}"
    )
    if card.request.blocks:
        return f"The operator kept the block on {named}."
    return f"The operator denied {named}."


def interaction_request(
    operation: InteractionOperation,
    arguments: JsonObject,
) -> InteractionRequest:
    title = required_text(arguments, "title")
    body = str(arguments.get("body") or "")
    payload: JsonObject
    if operation is InteractionOperation.REQUEST_CONFIRMATION:
        payload = {
            "intent": InteractionIntent.CONFIRMATION.value,
            "title": title,
            "body": body,
            "comment_placeholder": str(arguments.get("comment_placeholder") or ""),
        }
    elif operation is InteractionOperation.COLLECT_INPUT:
        payload = {
            "intent": InteractionIntent.COLLECT_INPUT.value,
            "title": title,
            "body": body,
            "fields": _normalized_input_fields(arguments.get("fields")),
        }
    elif operation is InteractionOperation.COLLECT_SECRET:
        payload = {
            "intent": InteractionIntent.COLLECT_SECRET.value,
            "title": title,
            "body": body,
            "fields": _normalized_secret_fields(arguments.get("fields")),
            "proposed_scope": _proposed_card_scope(arguments.get("scope")),
        }
    elif operation in {
        InteractionOperation.CHOOSE_ONE,
        InteractionOperation.CHOOSE_MANY,
    }:
        payload = {
            "intent": (
                InteractionIntent.CHOOSE_ONE.value
                if operation is InteractionOperation.CHOOSE_ONE
                else InteractionIntent.CHOOSE_MANY.value
            ),
            "title": title,
            "body": body,
            "question": required_text(arguments, "question"),
            "options": arguments.get("options"),
        }
    else:
        raise ValueError(
            "interaction_request: operation is not a create operation; "
            f"operation={operation.value!r}"
        )
    return _INTERACTION_REQUEST.validate_python(payload)


def _normalized_input_fields(raw_fields: JsonValue | None) -> list[JsonValue]:
    if not isinstance(raw_fields, list):
        raise OperationRefused(
            "The input fields of an interaction must be a list.",
            details={"actual_type": type(raw_fields).__name__},
        )
    normalized: list[JsonValue] = []
    for index, raw_field in enumerate(raw_fields):
        if not isinstance(raw_field, dict):
            raise OperationRefused(
                "Each input field of an interaction must be an object.",
                details={"index": index, "actual_type": type(raw_field).__name__},
            )
        key = str(raw_field.get("key") or raw_field.get("label") or "").strip()
        label = str(raw_field.get("label") or key).strip()
        normalized.append({**raw_field, "key": key, "label": label})
    return normalized


def _proposed_card_scope(raw_scope: JsonValue | None) -> str:
    """Normalize the Agent's proposed secret request scope.

    Secret declarations belong to the owning Context.
    """
    if not isinstance(raw_scope, str):
        raise OperationRefused(
            "request_secret: scope must be the string 'context'.",
            details={"actual_type": type(raw_scope).__name__},
        )
    return require_context_scope(OwnerScopeKind(raw_scope)).value


def _normalized_secret_fields(raw_fields: JsonValue | None) -> list[JsonValue]:
    if not isinstance(raw_fields, list):
        raise OperationRefused(
            "The secret fields of an interaction must be a list.",
            details={"actual_type": type(raw_fields).__name__},
        )
    normalized: list[JsonValue] = []
    for index, raw_field in enumerate(raw_fields):
        if isinstance(raw_field, str):
            normalized.append({"key": raw_field, "label": raw_field})
            continue
        if not isinstance(raw_field, dict):
            raise OperationRefused(
                "Each secret field of an interaction must be a string or an object.",
                details={"index": index, "actual_type": type(raw_field).__name__},
            )
        key = str(
            raw_field.get("key")
            or raw_field.get("name")
            or raw_field.get("label")
            or ""
        ).strip()
        label = str(raw_field.get("label") or raw_field.get("name") or key).strip()
        normalized.append(
            {
                field: value
                for field, value in {
                    "key": key,
                    "label": label,
                    "description": raw_field.get("description", ""),
                    "required": raw_field.get("required", True),
                }.items()
            }
        )
    return normalized
