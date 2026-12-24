"""Atomic native permission admission, interaction answers and Context rules."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, allow_covers
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorization,
    OperationAuthorizationState,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageMeta,
    MessageSourceKind,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    CollectInputResponse,
    CollectSecretRequest,
    CollectSecretResponse,
    InteractionResponse,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.kernel.communication.channel_commands import (
    AddChannelMember,
    decide_add_member,
)
from perdura.kernel.communication.message_commands import (
    PostCommunicationMessage,
    decide_post_message,
)
from perdura.kernel.communication.messages import (
    DELIVERY_REQUESTED,
    MEMBER_ADDED,
)
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.communication.policy import (
    plan_provider_deliveries,
    validate_registered_context_resources,
)
from perdura.kernel.communication.queries import (
    approval_answer,
    channel_dashboard_reader_endpoint,
    context_operator_channel,
    interaction_response_for,
    message_by_id,
    pending_permission_request,
)
from perdura.kernel.communication.reducer import (
    CommunicationTransitionError,
    reduce_communication,
)
from perdura.kernel.context.authorization import (
    domain_rules_for_approval,
    is_domain_authorization,
    replace_rules,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.operation_source import (
    operation_source,
    validate_live_operation_permission_origin,
)
from perdura.kernel.context.permission_match import (
    object_covers,
    rule_applies_to_context,
)
from perdura.kernel.context.permissions import level_covers
from perdura.kernel.context.security_commands import (
    ContextPermissionsChanged,
    ContextSecretChanged,
)
from perdura.kernel.context.state import (
    ContextHistoryNotLoaded,
    ContextState,
    CurrentContextState,
)
from perdura.kernel.context.workspace_grants import (
    CONTEXT_WORKSPACE_GRANTED,
    workspace_grant_fact,
)
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.syscall.commands import (
    RecordSyscallAuthorization,
    decide_record_authorization,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_AUTHORIZATION_NOTED,
    reduce_syscall_message,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SecretBindingId,
    SecretName,
    SecretRevision,
    SubscriptionId,
)
from pydantic import BaseModel, ConfigDict, Field

ADMIT_PERMISSION_APPROVAL = CommandName("communication.admit_permission_approval")
RESOLVE_INTERACTION = CommandName("communication.resolve_interaction")
PERMISSIONS_CHANGED = parse_message_name("context.permissions_changed")
SECRET_CHANGED = parse_message_name("context.secret_changed")


class InteractionSecretBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: SecretName
    revision: SecretRevision
    binding_identity: SecretBindingId


class ResolveInteraction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    # None for a card a subscription raised.
    run_id: RunId | None
    channel_id: ChannelId
    sender_endpoint_id: EndpointId
    request_message_id: MessageId
    response_message_id: MessageId
    response: InteractionResponse
    policy_message_ids: tuple[MessageId, ...]
    secret_bindings: tuple[InteractionSecretBinding, ...]
    occurred_at: OccurredAt
    # The Host answered from the person's rules or access level; nobody did.
    answered_by_policy: bool = False


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="communication.interactions.state"
    )


def _require_request(
    command: ResolveInteraction, state: ContextState
) -> InteractionRequestContent:
    if command.context_id != state.record.context_id:
        raise LookupError("Interaction request does not exist in this Context")
    if command.run_id is not None:
        try:
            run_by_id(state, command.run_id)
        except ValueError as error:
            raise ContextCommandRefused(
                "Interaction owning Run is unavailable"
            ) from error
    if state.record.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("Interaction Context is not open")
    message = message_by_id(state.communication, command.request_message_id)
    if (
        message is None
        or message.channel_id != command.channel_id
        or not isinstance(message.content, InteractionRequestContent)
    ):
        raise LookupError("Interaction request does not exist in selected Channel")
    content = message.content
    if (
        isinstance(content.request, ApprovalRequest)
        and isinstance(command.response, ApprovalResponse)
        and command.response.decision is not ApprovalDecision.DENY
        and content.request.goal_epoch != state.record.permission_goal_epoch
    ):
        raise ContextCommandRefused("Approval belongs to an expired task goal")
    if (content.context_id, content.run_id) != (command.context_id, command.run_id):
        raise LookupError("Interaction request does not exist in this Run")
    if interaction_response_for(state.communication, message.message_id) is not None:
        raise ContextCommandRefused("Interaction request is already resolved")
    if content.request.intent != command.response.intent:
        raise CommunicationTransitionError(
            "Interaction response intent does not match its request"
        )
    if (
        isinstance(command.response, CollectInputResponse)
        and command.response.rejected
        and command.response.answers
    ):
        raise ValueError("A declined input request carries no answers")
    descriptor = state.communication.endpoint(
        command.sender_endpoint_id
    ).endpoint.descriptor
    if (
        not isinstance(descriptor, ImEndpointDescriptor)
        or descriptor.owner_context_id != content.context_id
    ):
        raise ContextCommandRefused(
            "Interaction response requires the owner's registered IM membership"
        )
    if (
        isinstance(content.request, ApprovalRequest)
        and content.request.waits_for_decision
        and isinstance(command.response, ApprovalResponse)
        and command.response.decision is not ApprovalDecision.DENY
    ):
        require_current_approval_source(
            state=state,
            run_id=content.run_id,
            subscription_id=content.subscription_id,
            request_message_id=command.request_message_id,
        )
    return content


def _fact(
    command: ResolveInteraction, ordinal: int, name, payload: BaseModel
) -> Message:
    return Message(
        meta=MessageMeta(
            id=command.policy_message_ids[ordinal],
            name=name,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=command.sender_endpoint_id
            ),
            at=command.occurred_at,
            caused_by=command.response_message_id,
        ),
        data=payload,
    )


def _policies(
    command: ResolveInteraction, content: InteractionRequestContent, state: ContextState
) -> tuple[Message, ...]:
    request, response = content.request, command.response
    if isinstance(request, CollectSecretRequest):
        if not isinstance(response, CollectSecretResponse):
            raise ValueError("Collect-secret response requires opaque references")
        if response.rejected:
            if command.secret_bindings:
                raise ValueError("Invalid rejection of a secret request")
            return ()
        if response.scope is not OwnerScopeKind.CONTEXT:
            raise ValueError("Collected secret belongs to the owning Context")
        fields = {field.key: field for field in request.fields}
        bindings = {str(binding.name): binding for binding in command.secret_bindings}
        answers = {answer.field_key: answer for answer in response.answers}
        if (
            bindings.keys() != answers.keys()
            or bindings.keys() - fields.keys()
            or any(
                field.required and field.key not in bindings for field in request.fields
            )
        ):
            raise ValueError("Collected secrets do not match request fields")
        if len(command.policy_message_ids) != len(bindings):
            raise ContextCommandRefused("Secret binding facts require exact identities")
        facts = []
        for index, binding in enumerate(command.secret_bindings):
            answer = answers[str(binding.name)]
            if (
                answer.secret_name != binding.name
                or answer.secret_revision != binding.revision
            ):
                raise ValueError("Secret response and binding revisions disagree")
            facts.append(
                _fact(
                    command,
                    index,
                    SECRET_CHANGED,
                    ContextSecretChanged(
                        context_id=command.context_id,
                        expected_revision=state.record.revision + index,
                        name=binding.name,
                        decision=SecretLocalDecision.BIND,
                        binding=InstanceSecretBinding(
                            name=binding.name,
                            revision=binding.revision,
                            binding_identity=binding.binding_identity,
                        ),
                    ),
                )
            )
        return tuple(facts)
    if command.secret_bindings:
        raise ValueError("Only a secret request response can contain secret bindings")
    if not isinstance(request, ApprovalRequest):
        return ()
    if content.answered_each_time:
        # The code's operation reads this answer itself and uses it once, so it
        # leaves no rule that would admit a second effect.
        return ()
    return approval_permission_facts(command, content, request, state)


def approval_permission_facts(
    command: ResolveInteraction,
    content: InteractionRequestContent,
    request: ApprovalRequest,
    state: ContextState,
) -> tuple[Message, ...]:
    response = command.response
    if not isinstance(response, ApprovalResponse):
        raise ValueError("Approval requires a typed approval response")
    if response.decision is ApprovalDecision.DENY:
        if response.rule_changes:
            raise ContextCommandRefused("A denial does not change a permission rule")
        return ()
    if response.decision is ApprovalDecision.ALWAYS and not request.allow_always:
        raise ValueError("This request does not offer continuing approval")
    if response.decision is ApprovalDecision.TASK and not request.allow_task:
        raise ContextCommandRefused("This request is allowed only once")
    if request.goal_epoch != state.record.permission_goal_epoch:
        raise ContextCommandRefused("Approval belongs to an expired task goal")
    _require_explicit_block_edits(request, response)
    # Sandbox Allow once stays on the Host for its one Operation. A sandbox
    # workspace answer is recorded on the requesting Context by
    # `_workspace_grants`. Sandbox Always allow stays on the instance. A
    # domain object becomes a rule on the requesting Context, except that
    # Allow once on a card of code admits its one call and leaves no rule.
    try:
        request.sandbox_entries_for(response)
        edited = replace_rules(
            state.record.declarations.permissions.rules,
            response.rule_changes,
            writer_context_id=state.record.context_id,
            writer_revision=state.record.revision,
            goal_epoch=state.record.permission_goal_epoch,
            blocks=request.blocks,
        )
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error
    added = (
        ()
        if content.run_id is None and response.decision is ApprovalDecision.APPROVE
        else domain_rules_for_approval(
            request,
            decision=response.decision,
            owner_context_id=state.record.context_id,
            request_message_id=command.request_message_id,
        )
    )
    merged = (*edited, *added)
    if merged == state.record.declarations.permissions.rules:
        return ()
    if not command.policy_message_ids:
        raise ContextCommandRefused("Permission grant requires its policy fact")
    return (
        _fact(
            command,
            0,
            PERMISSIONS_CHANGED,
            ContextPermissionsChanged(
                context_id=state.record.context_id,
                expected_revision=state.record.revision,
                permissions=PermissionConfiguration(rules=merged),
                edit_intent_digest=derive_intent_digest(
                    "approved-object-grant",
                    str(command.request_message_id),
                    response.decision.value,
                    *(change.rule_id for change in response.rule_changes),
                ),
            ),
        ),
    )


def _workspace_grants(
    command: ResolveInteraction, content: InteractionRequestContent, state: ContextState
) -> tuple[Message, ...]:
    """A workspace answer to a sandbox leaving, recorded on the asking Context."""

    request, response = content.request, command.response
    if (
        not isinstance(request, ApprovalRequest)
        or not isinstance(response, ApprovalResponse)
        or response.decision is not ApprovalDecision.TASK
    ):
        return ()
    entries = request.sandbox_entries_for(response)
    if not entries:
        return ()
    return workspace_grant_fact(
        state=state,
        entries=entries,
        goal_epoch=request.goal_epoch,
        request_message_id=command.request_message_id,
        response_message_id=command.response_message_id,
        occurred_at=command.occurred_at,
        source=EndpointMessageSource(
            kind=MessageSourceKind.ENDPOINT, endpoint_id=command.sender_endpoint_id
        ),
    )


def _require_explicit_block_edits(
    request: ApprovalRequest, response: ApprovalResponse
) -> None:
    """A positive answer cannot ignore a NONE or edit a rule the card did not show."""

    if request.blocks and response.decision is not ApprovalDecision.ALWAYS:
        raise ContextCommandRefused(
            "A recorded refusal requires an explicit continuing rule decision"
        )
    shown = {
        (block.writer_context_id, block.rule_id): block for block in request.blocks
    }
    for change in response.rule_changes:
        block = shown.get((change.writer_context_id, change.rule_id))
        if block is None or change.writer_context_id != block.writer_context_id:
            raise ContextCommandRefused(
                "Permission review must name the blocking rule on this card"
            )
        if change.expected_revision < block.writer_revision:
            raise ContextCommandRefused("Permission rule revision is stale")
        if block.broader and not change.acknowledged_broader:
            raise ContextCommandRefused(
                "A broader permission change must be acknowledged"
            )
    if not request.blocks:
        return
    required = _levels_by_object(request)
    for block in request.blocks:
        change = next(
            (
                item
                for item in response.rule_changes
                if item.rule_id == block.rule_id
                and item.writer_context_id == block.writer_context_id
            ),
            None,
        )
        if change is None or change.level is PermissionLevel.NONE:
            raise ContextCommandRefused(
                "A grant cannot override an explicit revocation"
            )
        needed = required.get(block.object, PermissionLevel.READ)
        if not level_covers(change.level, needed):
            raise ContextCommandRefused(
                "The reviewed rule still does not grant this object"
            )


def _levels_by_object(request: ApprovalRequest) -> dict[object, PermissionLevel]:
    levels: dict[object, PermissionLevel] = {}
    for permission in request.permissions:
        for requirement in permission.requirements:
            if not is_domain_authorization(requirement):
                continue
            current = levels.get(requirement.object)
            if current is None or (
                requirement.level is PermissionLevel.READ_WRITE
                and current is PermissionLevel.READ
            ):
                levels[requirement.object] = requirement.level
    return levels


def decide_resolve_interaction(
    data: BaseModel, state: BaseModel
) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=ResolveInteraction, location="communication.interactions.input"
    )
    current = _state(state)
    content = _require_request(command, current)
    policies = _policies(command, content, current)
    messages = decide_post_message(
        PostCommunicationMessage(
            channel_id=command.channel_id,
            sender_endpoint_id=command.sender_endpoint_id,
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=command.response,
                answered_by_policy=command.answered_by_policy,
            ),
            attachments=(),
            message_id=command.response_message_id,
            occurred_at=command.occurred_at,
            reply_to=command.request_message_id,
            origin=None,
        ),
        current.communication,
        resources=current.resources,
        resource_validator=validate_registered_context_resources,
        delivery_planner=plan_provider_deliveries,
    )
    workspace = _workspace_grants(command, content, current)
    return (*messages, *policies, *workspace)


class AdmitPermissionApproval(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    post: PostCommunicationMessage
    # Present only for a waiting card tied to one pre-effect operation.
    # The note commits in this same command, so a crash cannot keep the card
    # without the operation, or the operation without the card.
    operation_id: OperationId | None = None
    authorization_message_id: MessageId | None = None
    # What other Channels are told of the card. They commit with a new card and
    # not at all when a pending one is kept, so each is told once.
    notices: tuple[PostCommunicationMessage, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


def _require_code_call(
    command: AdmitPermissionApproval, request: ApprovalRequest, state: ContextState
) -> None:
    """Prove a card without a Run by the running code whose call asks."""

    operation = (
        None
        if command.operation_id is None
        else state.operations.get(command.operation_id)
    )
    in_flight = command.post.content
    in_flight_id = (
        in_flight.in_flight_operation_id
        if isinstance(in_flight, InteractionRequestContent)
        else None
    )
    # A call that has not entered asks with its pre-effect note; a call in
    # flight asks with a card that names it. Either way it is its code's call.
    phase = (
        OperationPhase.REQUEST_COMMITTED
        if in_flight_id is None
        else OperationPhase.EXECUTING
    )
    submission = (
        state.code_runs.running_submission(operation.origin.claim_message_id)
        if operation is not None
        and operation.context_id == state.record.context_id
        and operation.run_id is None
        and operation.phase is phase
        and (in_flight_id is None or in_flight_id == operation.operation_id)
        and isinstance(operation.origin, CodeRunOperationOrigin)
        else None
    )
    if (
        operation is None
        or submission is None
        or str(submission.code_run_id) != command.post.code_run_id
    ):
        raise ContextCommandRefused(
            "An approval without a Run requires the live call of running code"
        )
    validate_live_operation_permission_origin(
        operation_source(state, operation, goal_epoch=request.goal_epoch),
        state,
        require_interactive=request.waits_for_decision,
    )


def decide_admit_permission_approval(
    data: BaseModel, state: BaseModel
) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data,
        model_type=AdmitPermissionApproval,
        location="communication.permission_admission.input",
    )
    current = _state(state)
    content = command.post.content
    if (
        command.context_id != current.record.context_id
        or current.record.lifecycle is not ContextLifecycle.OPEN
        or not isinstance(content, InteractionRequestContent)
        or content.context_id != command.context_id
        or not isinstance(content.request, ApprovalRequest)
        or content.request.goal_epoch != current.record.permission_goal_epoch
        or len(content.request.permissions) != 1
    ):
        raise ContextCommandRefused(
            "Permission admission requires one current requirement vector"
        )
    from_code = content.from_code
    if content.run_id is not None:
        run_by_id(current, content.run_id)
    elif from_code:
        _require_code_call(command, content.request, current)
    else:
        # A subscription's card does not wait: no Run or operation holds it.
        require_current_approval_source(current, None, content.subscription_id)
        if command.operation_id is not None:
            raise ContextCommandRefused(
                "A subscription's approval is not an authorization wait"
            )
    permission = content.request.permissions[0]
    among = (
        cards_of_one_code_call(current, command.operation_id)
        if from_code and content.request.waits_for_decision
        else None
    )
    uncovered = []
    # None marks a requirement this command still has to post. A retained card
    # keeps its id. Requirement order is the canonical selection.
    selected: list[MessageId | None] = []
    for requirement in dict.fromkeys(permission.requirements):
        pending = pending_permission_request(
            current.communication,
            context_id=command.context_id,
            goal_epoch=content.request.goal_epoch,
            requirement=requirement,
            blocks=content.request.blocks,
            waits_for_decision=content.request.waits_for_decision,
            subscription_id=content.subscription_id,
            without_run=from_code,
            among=among,
        )
        if pending is None:
            uncovered.append(requirement)
            selected.append(None)
        else:
            selected.append(pending.message_id)
    if not uncovered:
        retained = tuple(
            dict.fromkeys(identity for identity in selected if identity is not None)
        )
        return _linked_authorization_note(command, current, command.post, retained)
    post = command.post.model_copy(
        update={
            "content": content.model_copy(
                update={
                    "request": content.request.model_copy(
                        update={
                            "permissions": (
                                permission.model_copy(
                                    update={"requirements": tuple(uncovered)}
                                ),
                            )
                        }
                    )
                }
            )
        }
    )
    # A native requester Channel may not yet contain the canonical Dashboard
    # reader. Admit that exact membership together with the card and wait;
    # preparation cannot submit a separate provider-side membership command.
    communication = current.communication
    memberships: tuple[Message, ...] = ()
    operator = context_operator_channel(communication, command.context_id)
    reader = (
        None
        if operator is None
        else channel_dashboard_reader_endpoint(
            communication, operator.definition.channel_id
        )
    )
    if reader is None:
        raise ContextCommandRefused(
            "Permission admission requires its Dashboard reader"
        )
    if not communication.is_member(post.channel_id, reader):
        member_command = derive_downstream_command_id(
            post.message_id, CommandName("authorization.admit_dashboard_reader")
        )
        memberships = decide_add_member(
            AddChannelMember(
                channel_id=post.channel_id,
                endpoint_id=reader,
                message_id=derive_message_id(member_command, 0),
                occurred_at=post.occurred_at,
            ),
            communication,
        )
        for membership in memberships:
            communication = reduce_communication(communication, membership)
    messages = decide_post_message(
        post,
        communication,
        resources=current.resources,
        resource_validator=validate_registered_context_resources,
        delivery_planner=plan_provider_deliveries,
    )
    told: list[Message] = []
    for posted in messages:
        communication = reduce_communication(communication, posted)
    for notice in command.notices:
        if (
            notice.content.kind is not MessageContentKind.TEXT
            or notice.sender_endpoint_id != post.sender_endpoint_id
            or notice.channel_id == post.channel_id
        ):
            raise ContextCommandRefused(
                "The notice of a card is its author's text to another Channel"
            )
        said = decide_post_message(
            notice,
            communication,
            resources=current.resources,
            resource_validator=validate_registered_context_resources,
            delivery_planner=plan_provider_deliveries,
        )
        for posted in said:
            communication = reduce_communication(communication, posted)
        told.extend(said)
    canonical: list[MessageId] = []
    for identity in selected:
        chosen = post.message_id if identity is None else identity
        if chosen not in canonical:
            canonical.append(chosen)
    return (
        *memberships,
        *messages,
        *told,
        *_linked_authorization_note(command, current, post, tuple(canonical)),
    )


_SETTLED_RUN_PHASES = frozenset(
    {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED}
)


def cards_of_one_code_call(
    state: ContextState, operation_id: OperationId | None
) -> tuple[MessageId, ...]:
    """The cards this call waits on.

    Allow once admits one call of code, so no other call waits on the same
    card.
    """

    operation = None if operation_id is None else _code_call(state, operation_id)
    if operation is None:
        return ()
    noted = (
        ()
        if operation.authorization is None
        else operation.authorization.request_message_ids
    )
    return tuple(dict.fromkeys((*noted, *_cards_naming(state, operation_id))))


def _cards_naming(
    state: ContextState, operation_id: OperationId | None
) -> tuple[MessageId, ...]:
    """The cards a call of code in flight waits on, in the order they were posted."""

    return tuple(
        posted.message_id
        for posted in state.communication.interaction_requests()
        if isinstance(content := posted.content, InteractionRequestContent)
        and content.in_flight_operation_id == operation_id
    )


def _in_flight_call(
    state: ContextState, request_message_id: MessageId
) -> OperationRecord | None:
    """The call of code in flight that a card names."""

    asked = message_by_id(state.communication, request_message_id)
    if asked is None or not isinstance(asked.content, InteractionRequestContent):
        return None
    operation_id = asked.content.in_flight_operation_id
    return None if operation_id is None else _code_call(state, operation_id)


def _code_call(
    state: ContextState, operation_id: OperationId
) -> OperationRecord | None:
    """A call of code by identity, read from a current view while it is unsettled.

    A current view holds every unsettled Operation; a settled one is history.
    """

    if not isinstance(state, CurrentContextState):
        return state.operations.get(operation_id)
    operation = state.current_operations.get(operation_id)
    if operation is None:
        raise ContextHistoryNotLoaded(
            state.record.context_id, f"operation:{operation_id}"
        )
    return operation


def allowed_once_for_code_call(
    state: ContextState, operation_id: OperationId
) -> tuple[AlwaysAllowEntry, ...]:
    """The leavings a person allowed once on this call's own cards.

    They admit traffic the call opens in another task, such as a browser
    page's requests, as they admit the call itself.
    """

    entries: list[AlwaysAllowEntry] = []
    for message_id in cards_of_one_code_call(state, operation_id):
        answer = approval_answer(state.communication, message_id)
        content = state.communication.posted_message(message_id).content
        if (
            answer is None
            or answer.decision is not ApprovalDecision.APPROVE
            or not isinstance(content, InteractionRequestContent)
            or not isinstance(content.request, ApprovalRequest)
        ):
            continue
        entries.extend(content.request.sandbox_entries_for(answer))
    return tuple(dict.fromkeys(entries))


def code_waits_on_card(state: ContextState, request_message_id: MessageId) -> bool:
    """Whether a call of code asked this card: its Allow once is that call's."""

    in_flight = _in_flight_call(state, request_message_id)
    if in_flight is not None and isinstance(in_flight.origin, CodeRunOperationOrigin):
        return True
    return any(
        operation.authorization is not None
        and request_message_id in operation.authorization.request_message_ids
        and isinstance(operation.origin, CodeRunOperationOrigin)
        for operation in state.operations.operations
    )


def unspent_approval(
    state: ContextState, requirement: PermissionRequirement
) -> MessageId | None:
    """The card code asked itself, allowed once, that no call has used yet."""

    return next(
        (
            posted.message_id
            for posted in state.communication.interaction_requests()
            if isinstance(content := posted.content, InteractionRequestContent)
            and content.from_code
            and isinstance(request := content.request, ApprovalRequest)
            and request.goal_epoch == state.record.permission_goal_epoch
            and any(
                requirement in permission.requirements
                for permission in request.permissions
            )
            and (answer := approval_answer(state.communication, posted.message_id))
            is not None
            and answer.decision is ApprovalDecision.APPROVE
            and not code_waits_on_card(state, posted.message_id)
        ),
        None,
    )


def answered_for_the_goal(
    state: ContextState, request_message_id: MessageId
) -> tuple[AlwaysAllowEntry, ...] | None:
    """The sandbox entries a lasting answer to another card allows a call of code.

    None while this card still needs its own answer. An object a lasting
    answer allows is a rule by then, which the call's next check reads.
    """

    asked = message_by_id(state.communication, request_message_id)
    if (
        asked is None
        or not isinstance(asked.content, InteractionRequestContent)
        or asked.content.run_id is not None
        or not isinstance(card := asked.content.request, ApprovalRequest)
        or card.blocks
    ):
        return None
    # An approval card takes one answer, and a current view holds the cards
    # of the current goal epoch with their answers.
    granted: list[AlwaysAllowEntry] = []
    for other in state.communication.interaction_requests():
        if (
            not isinstance(other.content, InteractionRequestContent)
            or not isinstance(request := other.content.request, ApprovalRequest)
            or request.goal_epoch != card.goal_epoch
        ):
            continue
        answer = state.communication.interaction_response_for(other.message_id)
        if (
            answer is not None
            and isinstance(answer.content, InteractionResponseContent)
            and isinstance(response := answer.content.response, ApprovalResponse)
            and response.decision
            not in {ApprovalDecision.APPROVE, ApprovalDecision.DENY}
        ):
            granted.extend(request.sandbox_entries_for(response))
    covered = all(
        any(allow_covers(entry, item) for entry in granted)
        for item in card.always_allow
    )
    ruled = all(
        _is_ruled(state, requirement)
        for permission in card.permissions
        for requirement in permission.requirements
        if is_domain_authorization(requirement)
    )
    return card.always_allow if covered and ruled else None


def _is_ruled(state: ContextState, requirement: PermissionRequirement) -> bool:
    """Whether a rule of this Context allows the object now."""

    context_id = state.record.context_id
    return any(
        rule_applies_to_context(
            rule, context_id, context_id, state.record.permission_goal_epoch
        )
        and object_covers(rule.object, requirement.object)
        and level_covers(rule.level, requirement.level)
        for rule in state.record.declarations.permissions.rules
    )


def _waiting_calls_ended(state: ContextState, request_message_id: MessageId) -> bool:
    """Whether calls of code waited on this card and every one of them ended."""

    def waits_on_it(operation: OperationRecord) -> bool:
        return (
            operation.authorization is not None
            and request_message_id in operation.authorization.request_message_ids
        )

    if any(
        waits_on_it(operation) and operation.phase is not OperationPhase.SETTLED
        for operation in state.current_operations.operations
    ):
        return False
    in_flight = _in_flight_call(state, request_message_id)
    if in_flight is not None and in_flight.phase is not OperationPhase.SETTLED:
        return False
    return code_waits_on_card(state, request_message_id)


def _approval_source_refusal(
    state: ContextState,
    run_id: RunId | None,
    subscription_id: SubscriptionId | None,
    request_message_id: MessageId | None,
    *,
    lasting_only: bool,
) -> str | None:
    """Why a positive answer to an approval of this Run is refused, if it is.

    A pause refuses for as long as it lasts; ``lasting_only`` leaves it out
    and names only what no later event undoes. A card a CodeRun asked belongs
    to its Context and is current while that is open, whether or not the code
    still waits. A card one of the code's calls waits on is current only until
    the last such call ended: allowing it later would grant what nobody asks
    for any more. A card a subscription raised has no Run either: it is current
    while its Context is open and the subscription is not cancelled. The goal
    epoch is checked against the request.
    """

    record = state.record
    if run_id is None and subscription_id is None:
        if record.lifecycle is not ContextLifecycle.OPEN:
            return "Approval belongs to an Agent that is closed"
        if request_message_id is not None and _waiting_calls_ended(
            state, request_message_id
        ):
            return "The call that asked for this approval has ended"
        return None
    if run_id is None:
        subscription = (
            None if subscription_id is None else state.events.get(subscription_id)
        )
        if (
            record.lifecycle is not ContextLifecycle.OPEN
            or subscription is None
            or subscription.cancelled
        ):
            return "Approval belongs to a subscription that is no longer active"
        return None
    if record.lifecycle is not ContextLifecycle.OPEN:
        return "Approval belongs to a task that is no longer current"
    if not lasting_only and record.paused:
        return "Approval belongs to a task that is no longer current"
    try:
        run = run_by_id(state, run_id)
    except ValueError:
        return "Interaction owning Run is unavailable"
    if run.permission_goal_epoch != record.permission_goal_epoch:
        return "Approval belongs to an expired task goal"
    if (
        run.phase in _SETTLED_RUN_PHASES
        or run.cancellation_mode is not None
        or run.cancellation_reason is not None
        or run.error is not None
    ):
        return "Approval belongs to a task that is no longer current"
    if not lasting_only and (
        run.phase not in {RunPhase.RUNNING, RunPhase.WAITING} or run.pause_requested
    ):
        return "Approval belongs to a task that is no longer current"
    return None


def require_current_approval_source(
    state: ContextState,
    run_id: RunId | None,
    subscription_id: SubscriptionId | None = None,
    request_message_id: MessageId | None = None,
) -> None:
    """Refuse an approval whose requesting task is no longer this goal."""

    refusal = _approval_source_refusal(
        state, run_id, subscription_id, request_message_id, lasting_only=False
    )
    if refusal is not None:
        raise ContextCommandRefused(refusal)


def approval_still_applies(
    state: ContextState,
    content: InteractionRequestContent,
    request_message_id: MessageId,
) -> bool:
    """Whether a waiting approval can still be allowed, ever.

    ``state`` is the requesting Context. A request whose goal ended, whose Run
    settled or whose goal epoch passed is refused by every positive answer,
    so no surface offers one. Any other request applies, and so does one whose
    calls only the history that is not loaded could show as ended: its answer
    reads that history and decides.
    """

    request = content.request
    if not isinstance(request, ApprovalRequest) or not request.waits_for_decision:
        return True
    if request.goal_epoch != state.record.permission_goal_epoch:
        return False
    try:
        refusal = _approval_source_refusal(
            state,
            content.run_id,
            content.subscription_id,
            request_message_id,
            lasting_only=True,
        )
    except ContextHistoryNotLoaded:
        return True
    return refusal is None


def approval_answer_is_current(
    command: ResolveInteraction, state: ContextState
) -> None:
    """Refuse an answer that cannot commit before any other Context is edited.

    An exact recorded answer is idempotent. A different answer, an expired
    goal, a closed Context, or a rule edit the card did not show refuses
    without writing an ancestor.
    """

    if command.context_id != state.record.context_id:
        raise ContextCommandRefused("Approval belongs to another Context")
    if state.record.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("Interaction Context is not open")
    existing = interaction_response_for(state.communication, command.request_message_id)
    if existing is not None:
        body = existing.content
        if (
            existing.message_id == command.response_message_id
            and isinstance(body, InteractionResponseContent)
            and body.response == command.response
        ):
            return
        raise ContextCommandRefused("This approval already has another answer")
    content = _require_request(command, state)
    request = content.request
    response = command.response
    if not isinstance(request, ApprovalRequest) or not isinstance(
        response, ApprovalResponse
    ):
        return
    if response.decision is ApprovalDecision.DENY:
        return
    if request.waits_for_decision:
        require_current_approval_source(
            state,
            content.run_id,
            content.subscription_id,
            command.request_message_id,
        )
    if response.decision is ApprovalDecision.ALWAYS and not request.allow_always:
        raise ContextCommandRefused("This request does not offer continuing approval")
    if response.decision is ApprovalDecision.TASK and not request.allow_task:
        raise ContextCommandRefused("This request is allowed only once")
    _require_explicit_block_edits(request, response)
    try:
        request.sandbox_entries_for(response)
        replace_rules(
            state.record.declarations.permissions.rules,
            response.rule_changes,
            writer_context_id=state.record.context_id,
            writer_revision=state.record.revision,
            goal_epoch=state.record.permission_goal_epoch,
            blocks=request.blocks,
        )
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error


def _linked_authorization_note(
    command: AdmitPermissionApproval,
    state: ContextState,
    post: PostCommunicationMessage,
    request_message_ids: tuple[MessageId, ...],
) -> tuple[Message, ...]:
    """The waiting note for these cards, or nothing when the card is not a wait.

    The ids are this operation's full deduplicated selection. A retry that
    already recorded that selection emits nothing. No new card is required.
    """

    if command.operation_id is None:
        return ()
    content = post.content
    if not isinstance(content, InteractionRequestContent) or not isinstance(
        content.request, ApprovalRequest
    ):
        raise ContextCommandRefused("An authorization wait requires its card")
    if not content.request.waits_for_decision:
        if content.run_id is None:
            # Code names its call to prove who asks; that card waits for nothing.
            return ()
        raise ContextCommandRefused("A non-waiting card is not an authorization wait")
    if content.in_flight_operation_id is not None:
        # The card names the call in flight; its effect began, so no
        # pre-effect note records the wait.
        return ()
    if command.authorization_message_id is None:
        raise ContextCommandRefused("Authorization wait requires its note identity")
    if not request_message_ids:
        raise ContextCommandRefused("Authorization wait requires its card")
    operation = state.operations.get(command.operation_id)
    if (
        operation is None
        or operation.context_id != state.record.context_id
        or operation.run_id != content.run_id
        or operation.phase is not OperationPhase.REQUEST_COMMITTED
    ):
        raise ContextCommandRefused(
            "Authorization wait requires an effect that has not started"
        )
    authorization = OperationAuthorization(
        state=OperationAuthorizationState.AWAITING,
        request_message_ids=request_message_ids,
        goal_epoch=content.request.goal_epoch,
    )
    if operation.authorization == authorization:
        return ()
    noted = decide_record_authorization(
        RecordSyscallAuthorization(
            operation_id=command.operation_id,
            authorization=authorization,
            message_id=command.authorization_message_id,
            occurred_at=post.occurred_at,
        ),
        state.operations,
    )
    try:
        reduce_syscall_message(state.operations, noted[0])
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error
    return noted


def interaction_message_definitions() -> tuple[MessageDefinition, ...]:
    return ()


def interaction_command_definitions(
    post_source_validator: Callable[[PostCommunicationMessage, BaseModel], None],
) -> tuple[CommandDefinition, ...]:
    def admit(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        command = require_closed_frozen_model_instance(
            data,
            model_type=AdmitPermissionApproval,
            location="communication.permission_admission.input",
        )
        for post in (command.post, *command.notices):
            post_source_validator(post, state)
        return decide_admit_permission_approval(command, state)

    return (
        CommandDefinition(
            name=ADMIT_PERMISSION_APPROVAL,
            actor_scope=ActorScope.CONTEXT,
            input_model=AdmitPermissionApproval,
            fingerprint_projector=default_fingerprint_projector(
                AdmitPermissionApproval
            ),
            authorizer=lambda data, state: isinstance(data, AdmitPermissionApproval)
            and data.context_id == _state(state).record.context_id,
            decision=admit,
            emitted_message_names=(
                MEMBER_ADDED,
                MESSAGE_POSTED,
                DELIVERY_REQUESTED,
                SYSCALL_AUTHORIZATION_NOTED,
            ),
        ),
        CommandDefinition(
            name=RESOLVE_INTERACTION,
            actor_scope=ActorScope.CONTEXT,
            input_model=ResolveInteraction,
            fingerprint_projector=default_fingerprint_projector(ResolveInteraction),
            authorizer=lambda data, state: isinstance(data, ResolveInteraction)
            and data.context_id == _state(state).record.context_id,
            decision=decide_resolve_interaction,
            emitted_message_names=(
                MESSAGE_POSTED,
                DELIVERY_REQUESTED,
                PERMISSIONS_CHANGED,
                SECRET_CHANGED,
                CONTEXT_WORKSPACE_GRANTED,
            ),
        ),
    )
