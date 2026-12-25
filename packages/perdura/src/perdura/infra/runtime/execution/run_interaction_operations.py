"""Run-owned interaction admission and observation over canonical Context state."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from math import isfinite
from typing import Literal, Protocol

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    allow_covers,
    boundary_refusal,
    command_runs_any_code,
    kind_boundary,
)
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationPhase,
)
from perdura.abi.execution.verified_route import GrantedObject, Refusal
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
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
    is_person_answered_object,
)
from perdura.abi.plugin.permission_presentation import (
    leaving_title,
    permission_level_label,
    permission_object_label,
)
from perdura.abi.tool.async_result import InteractionHandleError
from perdura.app.interaction_rendering import render_interaction_request
from perdura.app.interaction_use_cases import (
    agent_interaction_request_lifecycle,
    interaction_request_lifecycle,
)
from perdura.app.prepared_communication_targets import (
    ApprovalAsker,
    RequesterApprovalTargets,
    chats_sharing_a_request,
    requester_approval_source,
)
from perdura.infra.runtime.execution.pre_effect_authorization import note_authorization
from perdura.infra.runtime.execution.run_communication_operations import (
    RunCommunicationOperations,
    required_text,
)
from perdura.infra.runtime.execution.run_work_operations import RunMessageContext
from perdura.infra.runtime.object_grant import grant_objects, unwrap_grant
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    RESOLVE_INTERACTION,
    AdmitPermissionApproval,
    ResolveInteraction,
    cards_of_one_code_call,
    unspent_approval,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.policy import plan_provider_deliveries
from perdura.kernel.communication.queries import (
    approval_answer,
    channel_dashboard_reader_endpoint,
    context_operator_channel,
    denied_permission_request,
    interaction_response_for,
    members_for_channel,
    message_by_id,
    pending_permission_request,
)
from perdura.kernel.context.authorization import is_domain_authorization
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.operation_source import (
    CodeRunOperationSource,
    DetachedCallCannotAsk,
    validate_live_operation_permission_origin,
)
from perdura.kernel.context.permission_match import level_covers
from perdura.kernel.context.permissions import escalation_item, object_covers
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.runtime_projection import limit_sentence
from perdura.kernel.run.task_grants import refusal_stands
from perdura.primitive.identities import ChannelId, EndpointId, MessageId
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
    context: RunMessageContext
    communication: RunCommunicationOperations
    interaction_support: InteractionSupportPort
    live_permissions: LivePermissionResolver
    requester_targets: RequesterApprovalTargets

    async def prepare(
        self, operation: InteractionOperation, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        if operation in {InteractionOperation.GET, InteractionOperation.STATE}:
            try:
                query = InteractionQueryIntent.model_validate(arguments)
                if self.communication.from_code:
                    # Code awaits an answer for as long as it runs.
                    query = query.model_copy(update={"settle_seconds": None})
                posted = message_by_id(
                    self.context.snapshot().communication, query.request_message_id
                )
                self.projection(query)
                if posted is None:
                    raise InteractionHandleError("Interaction request does not exist")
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
        self.require_membership(channel_id)
        if operation is InteractionOperation.REQUEST_APPROVAL:
            approval = PermissionApprovalIntent.model_validate(arguments)
            state = self.context.snapshot()
            existing = tuple(
                pending_permission_request(
                    state.communication,
                    context_id=ctx.context_id,
                    goal_epoch=state.record.permission_goal_epoch,
                    requirement=requirement,
                )
                for permission in approval.permissions
                for requirement in permission.requirements
            )
            if existing and all(item is not None for item in existing):
                retained = existing[0]
                if retained is None:
                    raise RuntimeError(
                        "Pending approval projection lost its retained request"
                    )
                self.projection(
                    InteractionQueryIntent(
                        request_message_id=retained.message_id,
                        interaction_intent=InteractionIntent.APPROVAL,
                    )
                )
                requirement = PermissionRequirement(
                    object=RuntimeResourcePermissionObject(
                        instance_id=ctx.instance_id,
                        context_id=ctx.context_id,
                        resource_kind="interaction_request",
                        resource_identity=str(retained.message_id),
                    ),
                    level=PermissionLevel.READ,
                )
                return PreparedEffect(
                    provider_input=PreparedExistingApproval(
                        request_message_id=retained.message_id
                    ),
                    _execute=self._existing_approval,
                    requirements=(requirement,),
                    ownership=(requirement,),
                )
        state = self.context.snapshot()
        operator = context_operator_channel(
            state.communication, self.context.context_id
        )
        if operator is None:
            raise ValueError("Interaction requires its Context operator Channel")
        reader = channel_dashboard_reader_endpoint(
            state.communication, operator.definition.channel_id
        )
        if reader is None:
            raise ValueError("Context operator Channel has no canonical reader")
        (
            requirements,
            ownership,
            targets,
            members,
        ) = await self.communication.channel_requirements(
            ctx,
            channel_id,
            PermissionLevel.READ_WRITE,
            additional_endpoint_ids=(reader,),
        )
        if operation is InteractionOperation.REQUEST_APPROVAL:
            intent = PermissionApprovalIntent.model_validate(arguments)
            return PreparedEffect(
                provider_input=PreparedPermissionApproval(
                    intent=intent,
                    goal_epoch=state.record.permission_goal_epoch,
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
        self.projection(
            InteractionQueryIntent(
                request_message_id=prepared.request_message_id,
                interaction_intent=InteractionIntent.APPROVAL,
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
        if prepared.operation is InteractionOperation.STATE:
            try:
                self.projection(prepared.query)
            except InteractionHandleError:
                return {"state": "invalid"}
            return self.lifecycle(prepared.query)
        _request, response = self.projection(prepared.query)
        if response is None:
            return self.lifecycle(prepared.query)
        if not isinstance(response.content, InteractionResponseContent):
            raise InteractionHandleError("Invalid interaction response content")
        return interaction_answer(
            response_message_id=str(response.message_id),
            response=response.content.response,
        )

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
        if self._interaction_mode(
            self.context.snapshot()
        ) is RunInteractionMode.NON_INTERACTIVE and isinstance(
            prepared.request, ConfirmationRequest
        ):
            await self.answer_by_policy(
                prepared.channel_id,
                MessageId(str(result["request_message_id"])),
                ConfirmationResponse(
                    intent=InteractionIntent.CONFIRMATION, confirmed=True
                ),
                0,
            )
        return result

    async def _execute_approval(
        self, prepared: PreparedPermissionApproval, ctx: StepKernelCtx
    ) -> JsonObject:
        if prepared.goal_epoch != self.context.snapshot().record.permission_goal_epoch:
            raise PermissionError("Approval request belongs to an expired task goal")
        await self.communication.require_delivery_accounts(ctx, prepared.targets)
        return await self.request_approval(
            prepared.intent.permissions,
            prepared.intent.channel_id,
            goal_epoch=prepared.goal_epoch,
            delivery_targets=prepared.targets,
            expected_members=prepared.members,
        )

    def require_membership(self, channel_id: ChannelId) -> None:
        self.communication.require_member(channel_id)
        if not any(
            resolve_endpoint_authority(member.endpoint.descriptor)
            is MessageAuthority.USER
            for member in members_for_channel(
                self.context.snapshot().communication, channel_id
            )
        ):
            raise PermissionError("Interaction requires a user in the selected Channel")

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
        shared_by: ApprovalAsker | None = None,
    ) -> JsonObject:
        self.require_membership(channel_id)
        state = self.context.snapshot()
        operator = context_operator_channel(
            state.communication, self.context.context_id
        )
        if operator is None:
            raise ValueError("Interaction requires its Context operator Channel")
        reader = channel_dashboard_reader_endpoint(
            state.communication, operator.definition.channel_id
        )
        if reader is None:
            raise ValueError("Context operator Channel has no canonical reader")
        if not isinstance(request, ApprovalRequest):
            await self.communication._ensure_member(
                channel_id=channel_id, endpoint_id=reader
            )
        state = self.context.snapshot()
        command_id = self.context.command_id(discriminator)
        message_id = derive_message_id(command_id, 0)
        post = PostCommunicationMessage(
            channel_id=channel_id,
            sender_endpoint_id=self.communication.sender_endpoint_id,
            content=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=self.context.context_id,
                run_id=self.communication.asking_run_id,
                request=request,
                permission_disclosure=disclosure,
            ),
            attachments=(),
            message_id=message_id,
            occurred_at=self.context.clock(),
            reply_to=None,
            origin=self.communication.origin,
            code_run_id=self.communication.code_run_id,
            delivery_targets=delivery_targets,
            expected_members=expected_members,
        )
        rendered = render_interaction_request(request)
        if not isinstance(request, ApprovalRequest):
            for draft in plan_provider_deliveries(post, state.communication):
                descriptor = state.communication.endpoint(
                    draft.endpoint_id
                ).endpoint.descriptor
                if (
                    isinstance(descriptor, ImEndpointDescriptor)
                    and descriptor.platform != "dashboard"
                ):
                    self.interaction_support.require_interaction_supported(
                        endpoint_id=draft.endpoint_id, interaction=rendered
                    )
        if isinstance(request, ApprovalRequest) and authorizes_call:
            operation_id = None
            authorization_message_id = None
            origin = self.communication.operation_origin
            if request.waits_for_decision and origin is not None:
                if origin.goal_epoch != request.goal_epoch:
                    raise ContextCommandRefused(
                        "Authorization wait belongs to an expired task goal"
                    )
                operation = state.operations.get(origin.operation_id)
                if (
                    operation is None
                    or operation.context_id != self.context.context_id
                    or operation.run_id != self.communication.asking_run_id
                    or operation.phase
                    not in {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
                ):
                    raise ContextCommandRefused(
                        "Authorization wait requires a live effect"
                    )
                # Only a request that has not entered its provider is durable
                # pre-effect evidence. An in-flight caller can still wait, and
                # that wait is not recorded as something recovery may run.
                if operation.phase is OperationPhase.REQUEST_COMMITTED:
                    operation_id = origin.operation_id
                    authorization_message_id = derive_message_id(command_id, 1)
                elif isinstance(origin, CodeRunOperationSource):
                    # A call of code in flight: its card names it, and the
                    # call's next check finds the answer through that card.
                    operation_id = origin.operation_id
                    post = post.model_copy(
                        update={
                            "content": post.content.model_copy(
                                update={"in_flight_operation_id": operation_id}
                            )
                        }
                    )
            elif isinstance(origin, CodeRunOperationSource):
                # The call is what proves a card that names no Run.
                operation_id = origin.operation_id
            await self.context.submit(
                Command(
                    command_id=command_id,
                    name=ADMIT_PERMISSION_APPROVAL,
                    data=AdmitPermissionApproval(
                        context_id=self.context.context_id,
                        post=post,
                        operation_id=operation_id,
                        authorization_message_id=authorization_message_id,
                        notices=()
                        if shared_by is None
                        else await self._notices_of(state, shared_by, message_id),
                    ),
                )
            )
            # A reused card commits no new message. The selection is the
            # operation's note, or the cards already pending for this vector.
            if message_by_id(self.context.snapshot().communication, message_id) is None:
                message_id = _recovered_card_id(
                    self.context.snapshot(),
                    context_id=self.context.context_id,
                    operation_id=operation_id,
                    request=request,
                    without_run=isinstance(origin, CodeRunOperationSource),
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
        count: int,
    ) -> None:
        state = self.context.snapshot()
        posted = message_by_id(state.communication, message_id)
        if (
            posted is None
            or posted.channel_id != channel_id
            or not isinstance(posted.content, InteractionRequestContent)
        ):
            raise InteractionHandleError(
                "Policy response requires the exact retained request"
            )
        content = posted.content
        # Code asks under no Run; its request names none.
        asking_run_id = self.communication.asking_run_id
        if (content.context_id, content.run_id) != (
            self.context.context_id,
            asking_run_id,
        ):
            raise InteractionHandleError("Policy response targets another Run")
        if (
            not isinstance(response, ConfirmationResponse)
            or not isinstance(content.request, ConfirmationRequest)
            or not response.confirmed
            or self._interaction_mode(state) is not RunInteractionMode.NON_INTERACTIVE
            or count != 0
        ):
            raise PermissionError(
                "Only non-interactive confirmations are answered at mint"
            )
        sender = channel_dashboard_reader_endpoint(
            self.context.snapshot().communication, channel_id
        )
        if sender is None:
            raise PermissionError(
                "Policy answer requires the canonical owner reader membership"
            )
        command_id = self.context.command_id(f"policy-answer:{message_id}")
        await self.context.submit(
            Command(
                command_id=command_id,
                name=RESOLVE_INTERACTION,
                data=ResolveInteraction(
                    context_id=self.context.context_id,
                    run_id=asking_run_id,
                    channel_id=channel_id,
                    sender_endpoint_id=sender,
                    request_message_id=message_id,
                    response_message_id=derive_message_id(command_id, 0),
                    response=response,
                    policy_message_ids=tuple(
                        derive_message_id(command_id, index + 1)
                        for index in range(count)
                    ),
                    secret_bindings=(),
                    occurred_at=self.context.clock(),
                    answered_by_policy=True,
                ),
            )
        )

    def _admit_own_answers(
        self, decision: ObjectPermissionDecision
    ) -> ObjectPermissionDecision:
        """Admit what a person allowed once on this call's own cards.

        Such an answer leaves no rule: it admits the one call of code that
        asked, and no other.
        """

        state = self.context.snapshot()
        approved = {
            requirement
            for message_id in self._own_cards(state) or ()
            if (answer := approval_answer(state.communication, message_id)) is not None
            and answer.decision is not ApprovalDecision.DENY
            and isinstance(
                card := state.communication.posted_message(message_id).content,
                InteractionRequestContent,
            )
            and (card.answered_each_time or answer.decision is ApprovalDecision.APPROVE)
            and isinstance(card.request, ApprovalRequest)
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

        state = self.context.snapshot()
        own = self._own_cards(state)
        origin = self.communication.operation_origin
        if own is None or not isinstance(origin, CodeRunOperationSource):
            return
        cards = tuple(
            card
            for requirement in self._admit_own_answers(decision).missing
            if is_domain_authorization(requirement)
            and (card := unspent_approval(state, requirement)) is not None
        )
        if cards:
            await note_authorization(
                self.context.submit,
                operation=state.operations.require(origin.operation_id),
                state=OperationAuthorizationState.GRANTED,
                request_message_ids=tuple(dict.fromkeys((*own, *cards))),
                goal_epoch=state.record.permission_goal_epoch,
                occurred_at=self.context.clock(),
            )

    def _honor_denied_answers(
        self, decision: ObjectPermissionDecision
    ) -> ObjectPermissionDecision:
        return honor_denied_answers(self.context.snapshot(), decision)

    async def request_approval(
        self,
        permissions: tuple[PermissionRequest, ...],
        channel_id: ChannelId,
        *,
        goal_epoch: int,
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
    ) -> JsonObject:
        decision = self._honor_denied_answers(
            await self.live_permissions.resolve(requested_requirements(permissions))
        )
        if self.communication.from_code:
            card = approval_card(
                missing_permission(permissions, decision),
                goal_epoch=goal_epoch,
                always_allow=decision.asks,
                scope_options=decision.scope_options,
            )
            if any(is_person_answered_object(item.object) for item in decision.missing):
                # A person answers for each of these, so no answer outlives its use.
                card = card.model_copy(
                    update={"allow_task": False, "allow_always": False}
                )
            # The code reads this answer itself; its call waits for no approval.
            return await self.post_request(
                card,
                channel_id,
                InteractionOperation.REQUEST_APPROVAL.value,
                delivery_targets=delivery_targets,
                expected_members=expected_members,
                authorizes_call=False,
            )
        message_id = await self.post_approval(
            missing_permission(permissions, decision),
            channel_id,
            goal_epoch=goal_epoch,
            delivery_targets=delivery_targets,
            expected_members=expected_members,
            always_allow=decision.asks,
            scope_options=decision.scope_options,
        )
        return {
            "request_message_id": str(message_id),
            "interaction_intent": InteractionIntent.APPROVAL.value,
        }

    async def post_approval(
        self,
        permission: PermissionRequest,
        channel_id: ChannelId,
        *,
        goal_epoch: int | None = None,
        delivery_targets: tuple[DirectDeliveryTarget, ...] = (),
        expected_members: tuple[EndpointId, ...] | None = None,
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        always_allow: tuple[object, ...] = (),
        blocks: tuple[AuthorizationBlock, ...] = (),
        waits_for_decision: bool = True,
        scope_options: tuple[AlwaysAllowEntry, ...] = (),
        shared_by: ApprovalAsker | None = None,
    ) -> MessageId:
        block_key = ",".join(block.rule_id for block in blocks)
        code_run_id = self.communication.code_run_id
        limit = (
            None
            if code_run_id is None
            else limit_sentence(self.context.snapshot(), code_run_id)
        )
        if limit is not None:
            permission = permission.model_copy(
                update={"reason": f"{permission.reason.rstrip('.')}. {limit}"}
            )
        result = await self.post_request(
            approval_card(
                permission,
                goal_epoch=self.context.snapshot().record.permission_goal_epoch
                if goal_epoch is None
                else goal_epoch,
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
                revision=self.context.snapshot().record.permission_goal_epoch,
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
    ) -> Result[GrantedObject, Refusal]:
        """Resolve the requirements once; a missing one posts its card and refuses."""
        return await grant_objects(
            lambda: self._evaluate_permissions(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                display=display,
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
    ) -> None:
        decision = await self.live_permissions.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        await self._spend_requested_approvals(decision)
        decision = self._honor_denied_answers(self._admit_own_answers(decision))
        if decision.structural:
            raise PermissionDeniedError(
                decision.denied or requirements,
                disclosure=disclosure,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )
        operator_denial = self._operator_denial_sentence(
            (*decision.missing, *decision.denied)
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
        state = self.context.snapshot()
        if self.communication.operation_origin is not None:
            try:
                validate_live_operation_permission_origin(
                    self.communication.operation_origin,
                    state,
                )
            except DetachedCallCannotAsk as error:
                # What the Context may not do now ends the call; the decision
                # it had does not stand for another one.
                raise PermissionDeniedError(
                    vector, disclosure=disclosure, refusal=decision.refusal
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
        state = self.context.snapshot()
        epoch = state.record.permission_goal_epoch
        if all(
            pending_permission_request(
                state.communication,
                context_id=self.context.context_id,
                goal_epoch=epoch,
                requirement=requirement,
            )
            is not None
            for requirement in vector
        ):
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

    def _operator_denial_sentence(
        self, requirements: tuple[PermissionRequirement, ...]
    ) -> str:
        """A recorded denial for the current work. It is not asked again."""

        state = self.context.snapshot()
        for requirement in requirements:
            posted = denied_permission_request(
                state.communication,
                context_id=self.context.context_id,
                goal_epoch=state.record.permission_goal_epoch,
                stands=partial(refusal_stands, state),
                requirement=requirement,
            )
            if posted is None:
                continue
            return _sentence_for_denied_card(posted, requirement) or (
                "The operator denied "
                f"{permission_level_label(requirement.level)} of "
                f"{permission_object_label(requirement.object)}."
            )
        return ""

    def _interaction_mode(self, state: ContextState) -> RunInteractionMode | None:
        """The interaction mode the work that made this call runs under.

        Code runs under the mode of the Inference that submitted it; None when
        that Inference is no longer known.
        """

        if not self.communication.from_code:
            return run_by_id(
                state, self.context.run_id
            ).configuration.settings.interaction_mode
        origin = self.communication.operation_origin
        if not isinstance(origin, CodeRunOperationSource):
            return None
        submission = state.code_runs.running_submission(origin.claim_message_id)
        request = None if submission is None else submission.inference_origin
        admission = (
            None
            if request is None
            else state.code_runs.inference_admission(request.operation_id)
        )
        if admission is None:
            return None
        return state.inference_configuration(
            admission.configuration_ref.sha256
        ).settings.interaction_mode

    def _own_cards(self, state: ContextState) -> tuple[MessageId, ...] | None:
        """The cards this call of code waits on; None for a Run, which shares."""

        origin = self.communication.operation_origin
        if not isinstance(origin, CodeRunOperationSource):
            return None
        return cards_of_one_code_call(state, origin.operation_id)

    async def _notices_of(
        self, state: ContextState, asker: ApprovalAsker, card_id: MessageId
    ) -> tuple[PostCommunicationMessage, ...]:
        """What the chats that share this work are told of its card."""

        if not chats_sharing_a_request(state, asker):
            return ()
        return tuple(
            PostCommunicationMessage(
                channel_id=notice.channel_id,
                sender_endpoint_id=self.communication.sender_endpoint_id,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text=notice.text
                ),
                attachments=(),
                message_id=derive_message_id(
                    self.context.command_id(
                        f"approval.waits:{card_id}:{notice.channel_id}"
                    ),
                    0,
                ),
                occurred_at=self.context.clock(),
                reply_to=None,
                origin=self.communication.origin,
                code_run_id=self.communication.code_run_id,
                delivery_targets=(notice.target,),
            )
            for notice in await self.requester_targets.notices(state, asker, card_id)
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

        state = self.context.snapshot()
        retained = _pending_ids(
            state,
            context_id=self.context.context_id,
            requirements=permission.requirements,
            blocks=blocks,
            waits_for_decision=waits_for_decision,
            without_run=self.communication.from_code,
            among=self._own_cards(state) if waits_for_decision else None,
        )
        if retained is not None and not _authorization_note_missing(
            state,
            self.communication.operation_origin,
            retained,
            waits_for_decision=waits_for_decision,
        ):
            return retained
        channel = context_operator_channel(state.communication, self.context.context_id)
        if channel is None:
            raise ValueError("Run Context has no canonical operator Channel")
        reader_id = channel_dashboard_reader_endpoint(
            state.communication, channel.definition.channel_id
        )
        if reader_id is None:
            raise ValueError("Context operator Channel has no canonical reader")
        route = None
        submission = self.communication.submission
        asker = (
            self.context.run_id if submission is None else submission.inference_origin
        )
        if asker is not None and requester_approval_source(state, asker) is not None:
            route = await self.requester_targets.prepare(
                state,
                asker,
                state.communication.endpoint(reader_id).endpoint,
            )
        await self.post_approval(
            permission,
            channel.definition.channel_id if route is None else route.channel_id,
            delivery_targets=() if route is None else route.targets,
            expected_members=None if route is None else route.members,
            disclosure=disclosure,
            always_allow=always_allow,
            blocks=blocks,
            waits_for_decision=waits_for_decision,
            scope_options=scope_options,
            shared_by=asker if route is None and waits_for_decision else None,
        )
        retained = _pending_ids(
            self.context.snapshot(),
            context_id=self.context.context_id,
            requirements=permission.requirements,
            blocks=blocks,
            waits_for_decision=waits_for_decision,
            without_run=submission is not None,
            among=self._own_cards(self.context.snapshot())
            if waits_for_decision
            else None,
        )
        if retained is None:
            raise RuntimeError("Permission admission did not retain its requirement")
        return retained

    def projection(
        self, query: InteractionQueryIntent
    ) -> tuple[InteractionRequestContent, PostedCommunicationMessage | None]:
        message_id, intent = query.request_message_id, query.interaction_intent
        state = self.context.snapshot().communication
        posted = message_by_id(state, message_id)
        if posted is None or not isinstance(posted.content, InteractionRequestContent):
            raise InteractionHandleError("Interaction request does not exist")
        content = posted.content
        if content.context_id != self.context.context_id:
            raise InteractionHandleError("Interaction belongs to another Context")
        self.communication.require_member(posted.channel_id)
        if content.request.intent is not intent:
            raise InteractionHandleError(
                "Interaction intent does not match its request"
            )
        return content, interaction_response_for(state, message_id)

    def lifecycle(self, query: InteractionQueryIntent) -> JsonObject:
        message_id = query.request_message_id
        state = self.context.snapshot()
        content, _response = self.projection(query)
        owner = content.run_id if self.communication.from_code else self.context.run_id
        lifecycle = interaction_request_lifecycle(
            communication=state.communication,
            delivery=state.delivery,
            request_message_id=message_id,
            owning_run_phase=None if owner is None else run_by_id(state, owner).phase,
            owned_without_run=owner is None,
        )
        agent_lifecycle = agent_interaction_request_lifecycle(
            content=content, lifecycle=lifecycle
        )
        return {
            "request_message_id": str(message_id),
            **agent_lifecycle.model_dump(mode="json"),
        }


def requested_requirements(
    permissions: tuple[PermissionRequest, ...],
) -> tuple[PermissionRequirement, ...]:
    return tuple(
        dict.fromkeys(
            requirement
            for permission in permissions
            for requirement in permission.requirements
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


def honor_denied_answers(
    state: ContextState, decision: ObjectPermissionDecision
) -> ObjectPermissionDecision:
    """Deny what the person already refused while the work that asked lasts."""

    refused: list[PermissionRequirement] = []
    refusal = decision.refusal
    for requirement in decision.missing:
        posted = denied_permission_request(
            state.communication,
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            stands=partial(refusal_stands, state),
            requirement=requirement,
        )
        if posted is None:
            continue
        refused.append(requirement)
        if not refusal:
            refusal = _sentence_for_denied_card(posted, requirement)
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


def approval_card(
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


def _authorization_note_missing(
    state,
    origin,
    message_ids: tuple[MessageId, ...],
    *,
    waits_for_decision: bool,
) -> bool:
    """Whether this pre-effect operation still lacks its canonical card note."""

    if not waits_for_decision or origin is None:
        return False
    operation = state.operations.get(origin.operation_id)
    if operation is None or operation.phase is not OperationPhase.REQUEST_COMMITTED:
        return False
    current = operation.authorization
    canonical = tuple(dict.fromkeys(message_ids))
    return not (
        current is not None
        and current.state is OperationAuthorizationState.AWAITING
        and current.request_message_ids == canonical
        and current.goal_epoch == state.record.permission_goal_epoch
    )


def _recovered_card_id(
    state,
    *,
    context_id,
    operation_id,
    request: ApprovalRequest,
    without_run: bool,
) -> MessageId:
    """The posted card an admission kept when it did not post a new one."""

    if operation_id is not None:
        noted = state.operations.get(operation_id)
        if noted is not None and noted.authorization is not None:
            identity = noted.authorization.request_message_ids[0]
            if message_by_id(state.communication, identity) is not None:
                return identity
    pending = _pending_ids(
        state,
        context_id=context_id,
        requirements=tuple(
            requirement
            for permission in request.permissions
            for requirement in permission.requirements
        ),
        blocks=request.blocks,
        waits_for_decision=request.waits_for_decision,
        without_run=without_run,
    )
    if pending is None:
        raise RuntimeError("Permission admission did not retain its requirement")
    return pending[0]


def _pending_ids(
    state,
    *,
    context_id,
    requirements: tuple[PermissionRequirement, ...],
    blocks: tuple[AuthorizationBlock, ...],
    waits_for_decision: bool,
    without_run: bool,
    among: tuple[MessageId, ...] | None = None,
) -> tuple[MessageId, ...] | None:
    identities: list[MessageId] = []
    for requirement in requirements:
        posted = pending_permission_request(
            state.communication,
            context_id=context_id,
            goal_epoch=state.record.permission_goal_epoch,
            requirement=requirement,
            blocks=blocks,
            waits_for_decision=waits_for_decision,
            without_run=without_run,
            among=among,
        )
        if posted is None:
            return None
        identities.append(posted.message_id)
    return tuple(identities)


def _sentence_for_denied_card(
    posted: PostedCommunicationMessage, requirement: PermissionRequirement
) -> str:
    """The boundary sentence for a card the person already denied.

    A sandbox card names the leaving. A domain card names the object and access.
    """

    content = posted.content
    if not isinstance(content, InteractionRequestContent) or not isinstance(
        content.request, ApprovalRequest
    ):
        return ""
    matched = next(
        (
            entry
            for entry in content.request.always_allow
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
    if content.request.blocks:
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
