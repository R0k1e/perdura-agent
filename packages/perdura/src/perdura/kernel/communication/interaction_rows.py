"""Ask a person with a card, and record the one answer to it.

A card and the wait of the call it is for commit together, so a crash keeps
both or neither. An answer commits with everything it allows: the rules, the
secrets and the workspace grants of the Context that asked. Every check reads
the rows of that same transaction.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorization,
    OperationAuthorizationState,
    OperationPhase,
)
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    CollectInputResponse,
    CollectSecretRequest,
    CollectSecretResponse,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
)
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.kernel.communication.card_queries import (
    approval_refusal,
    cards_of_call,
    pending_card,
)
from perdura.kernel.communication.channel_commands import AddChannelMember
from perdura.kernel.communication.channel_records import CommunicationTransitionError
from perdura.kernel.communication.channel_rows import (
    add_member,
    endpoint_row,
    is_member,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    RESOLVE_INTERACTION,
    AdmitPermissionApproval,
    ResolveInteraction,
)
from perdura.kernel.communication.message_commands import (
    PostCommunicationMessage,
    new_post,
    post_content,
)
from perdura.kernel.communication.message_rows import (
    require_post_source,
    response_to,
    write_post,
)
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.context.authorization import (
    domain_rules_for_approval,
    is_domain_authorization,
    replace_rules,
)
from perdura.kernel.context.call_source import require_live_call
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.declaration_commands import write_secret_decision
from perdura.kernel.context.events.subscription_reads import firing_subscription
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.permissions import level_covers
from perdura.kernel.context.rows import (
    CHANNEL,
    CODE_RUN,
    CODE_RUN_CLAIM,
    MESSAGE,
    OPERATION,
    PERMISSION_RULE,
    WORKSPACE_GRANTS,
    ContextTransaction,
    context_of,
)
from perdura.kernel.context.security_commands import (
    CONTEXT_PERMISSIONS_CHANGED,
    CONTEXT_SECRET_CHANGED,
    ContextPermissionsChanged,
    ContextSecretChanged,
)
from perdura.kernel.context.workspace_grants import (
    CONTEXT_WORKSPACE_GRANTED,
    GRANT_WORKSPACE,
    ContextWorkspaceGranted,
    add_workspace_grants,
)
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.syscall.commands import (
    RecordOperation,
    RecordSyscallAuthorization,
)
from perdura.kernel.syscall.operation_rows import record_operation
from perdura.primitive.identities import CommandName, EndpointId, MessageId
from pydantic import BaseModel


def admit_permission_approval(
    tx: ContextTransaction, data: AdmitPermissionApproval
) -> None:
    """Post one card for what no open card asks yet, and note the wait on it."""

    for post in (data.post, *data.notices):
        require_post_source(tx, post)
    context, content = tx.context, data.post.message.content
    if (
        data.context_id != context.context_id
        or not isinstance(content, InteractionRequestContent)
        or content.context_id != data.context_id
        or not isinstance(request := content.request, ApprovalRequest)
        or request.goal_epoch != context.permission_goal_epoch
        or len(request.permissions) != 1
    ):
        raise ContextCommandRefused(
            "Permission admission requires one current requirement vector"
        )
    among: tuple[MessageId, ...] | None = None
    if content.from_code or data.operation_id is not None:
        _require_code_call(tx, data, content, request)
        if (
            request.waits_for_decision
            and data.operation_id is not None
            and content.subscription_id is None
        ):
            # Allow once admits one call, so no other call waits on its card.
            among = cards_of_call(tx, data.operation_id)
    permission = request.permissions[0]
    # A retained card keeps its id; None marks what this card still has to ask.
    # Requirement order is the canonical selection.
    selected = {
        requirement: None if held is None else held.message_id
        for requirement in dict.fromkeys(permission.requirements)
        for held in (
            pending_card(
                tx,
                requirement,
                goal_epoch=request.goal_epoch,
                subscription_id=content.subscription_id,
                blocks=request.blocks,
                waits_for_decision=request.waits_for_decision,
                among=among,
            ),
        )
    }
    uncovered = tuple(item for item, held in selected.items() if held is None)
    if uncovered:
        narrowed = request.model_copy(
            update={
                "permissions": (
                    permission.model_copy(update={"requirements": uncovered}),
                )
            }
        )
        card = data.post.message.model_copy(
            update={"content": content.model_copy(update={"request": narrowed})}
        )
        _post_card(tx, data.post.model_copy(update={"message": card}))
        for notice in data.notices:
            _post_notice(tx, data.post, notice)
    _note_wait(
        tx,
        data,
        content,
        request,
        tuple(
            dict.fromkeys(
                data.post.message.message_id if held is None else held
                for held in selected.values()
            )
        ),
    )


def _require_code_call(
    tx: ContextTransaction,
    data: AdmitPermissionApproval,
    content: InteractionRequestContent,
    request: ApprovalRequest,
) -> None:
    """Prove a card of code by the running code whose call asks.

    A call that has not entered asks with its pre-effect note; a call in
    flight asks with a card that names it. Either way it is its code's call.
    A card that waits for no decision explains a refusal, at either time.
    """

    operation = (
        None if data.operation_id is None else tx.get(OPERATION, str(data.operation_id))
    )
    in_flight = content.in_flight_operation_id
    phases = {
        OperationPhase.REQUEST_COMMITTED
        if in_flight is None
        else OperationPhase.EXECUTING
    }
    if not request.waits_for_decision:
        phases.add(OperationPhase.EXECUTING)
    claim = (
        tx.get(CODE_RUN_CLAIM, str(operation.origin.claim_message_id))
        if operation is not None
        and operation.context_id == tx.context.context_id
        and operation.run_id is None
        and operation.phase in phases
        and in_flight in {None, operation.operation_id}
        and isinstance(operation.origin, CodeRunOperationOrigin)
        else None
    )
    if (
        claim is None
        or tx.get(CODE_RUN, str(claim.code_run_id)) is None
        or (
            content.subscription_id is None
            and str(claim.code_run_id) != data.post.message.code_run_id
        )
    ):
        raise ContextCommandRefused(
            "An approval without a Run requires the live call of running code"
        )
    if content.subscription_id is not None:
        subscription = firing_subscription(tx, claim.claim_id)
        if (
            subscription is None
            or subscription.subscription_id != content.subscription_id
        ):
            raise ContextCommandRefused("Approval belongs to another subscription")
    require_live_call(
        tx,
        operation,
        goal_epoch=request.goal_epoch,
        require_interactive=request.waits_for_decision,
    )


def _post_card(tx: ContextTransaction, post: PostCommunicationMessage) -> None:
    """Post a card where the person who answers it can read it.

    The Channel the request came from may not hold the Dashboard yet. Its
    membership commits with the card and the wait.
    """

    reader = _dashboard_reader(tx)
    if not is_member(tx, post.message.channel_id, reader):
        add_member(
            tx,
            AddChannelMember(
                channel_id=post.message.channel_id,
                endpoint_id=reader,
                message_id=derive_message_id(
                    derive_downstream_command_id(
                        post.message.message_id,
                        CommandName("authorization.admit_dashboard_reader"),
                    ),
                    0,
                ),
                occurred_at=post.message.occurred_at,
            ),
        )
    write_post(tx, post)


def _post_notice(
    tx: ContextTransaction,
    card: PostCommunicationMessage,
    notice: PostCommunicationMessage,
) -> None:
    """Tell a Channel that shares the work of a card that the card waits."""

    if (
        notice.message.content.kind is not MessageContentKind.TEXT
        or notice.message.sender_endpoint_id != card.message.sender_endpoint_id
        or notice.message.channel_id == card.message.channel_id
    ):
        raise ContextCommandRefused(
            "The notice of a card is its author's text to another Channel"
        )
    write_post(tx, notice)


def _dashboard_reader(tx: ContextTransaction) -> EndpointId:
    """The Dashboard in the Context's own conversation, which must be open."""

    context_id = tx.context.context_id
    channel_id = operator_channel_id(context_id)
    channel = tx.get(CHANNEL, str(channel_id))
    reader = dashboard_endpoint_id(context_id)
    if (
        channel is None
        or not channel.is_open
        or not is_member(tx, channel_id, context_endpoint_id(context_id))
        or not is_member(tx, channel_id, reader)
    ):
        raise ContextCommandRefused(
            "Permission admission requires its Dashboard reader"
        )
    return reader


def _note_wait(
    tx: ContextTransaction,
    data: AdmitPermissionApproval,
    content: InteractionRequestContent,
    request: ApprovalRequest,
    card_ids: tuple[MessageId, ...],
) -> None:
    """Note on the call which cards it waits for, unless it waits for none.

    A card that waits for no decision names its call only to prove who asks,
    and a card of a call in flight names that call itself. A retry that
    already noted these cards states nothing.
    """

    if (
        data.operation_id is None
        or not request.waits_for_decision
        or content.in_flight_operation_id is not None
    ):
        return
    if data.authorization_message_id is None:
        raise ContextCommandRefused("Authorization wait requires its note identity")
    operation = tx.get(OPERATION, str(data.operation_id))
    if operation is None or operation.phase is not OperationPhase.REQUEST_COMMITTED:
        raise ContextCommandRefused(
            "Authorization wait requires an effect that has not started"
        )
    authorization = OperationAuthorization(
        state=OperationAuthorizationState.AWAITING,
        request_message_ids=card_ids,
        goal_epoch=request.goal_epoch,
        needs_its_code=data.needs_its_code,
    )
    if operation.authorization == authorization:
        return
    try:
        record_operation(
            tx,
            RecordOperation(
                operation_id=data.operation_id,
                occurred_at=data.post.message.occurred_at,
                authorization=RecordSyscallAuthorization(
                    operation_id=data.operation_id,
                    authorization=authorization,
                    message_id=data.authorization_message_id,
                    occurred_at=data.post.message.occurred_at,
                ),
            ),
        )
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error


def resolve_interaction(tx: ContextTransaction, data: ResolveInteraction) -> None:
    """Record the one answer to a card with everything it allows."""

    context = tx.context
    content = _require_open_card(tx, context, data)
    secrets = _collected_secrets(context, data, content)
    rules = _allowed_rules(tx, context, data, content)
    write_post(
        tx,
        new_post(
            data.response_message_id,
            channel_id=data.channel_id,
            sender=data.sender_endpoint_id,
            says=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=data.response,
                answered_by_policy=data.answered_by_policy,
            ),
            at=data.occurred_at,
            reply_to=data.request_message_id,
        ),
    )
    for index, changed in enumerate(secrets):
        write_secret_decision(tx, changed)
        _state_answer(
            tx, data, data.policy_message_ids[index], CONTEXT_SECRET_CHANGED, changed
        )
    if rules is not None:
        tx.put(*rules.permissions.rules)
        _state_answer(
            tx, data, data.policy_message_ids[0], CONTEXT_PERMISSIONS_CHANGED, rules
        )
    changes = len(secrets) if rules is None else 1
    if changes:
        tx.put(context.model_copy(update={"revision": context.revision + changes}))
    _grant_workspace(tx, data, content)


def _state_answer(
    tx: ContextTransaction,
    data: ResolveInteraction,
    fact_id: MessageId,
    name: MessageName,
    fact: BaseModel,
) -> None:
    """Append what an answer allowed, as the act of the person who answered."""

    tx.fact(
        fact_id,
        name,
        fact,
        at=data.occurred_at,
        source=EndpointMessageSource(
            kind=MessageSourceKind.ENDPOINT, endpoint_id=data.sender_endpoint_id
        ),
        caused_by=data.response_message_id,
    )


def _require_open_card(
    rows: RowReader, context: ContextMetadata, data: ResolveInteraction
) -> InteractionRequestContent:
    """The unanswered card this answer is for, which this person may answer."""

    if data.context_id != context.context_id:
        raise LookupError("Interaction request does not exist in this Context")
    if context.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("Interaction Context is not open")
    message = rows.get(MESSAGE, str(data.request_message_id))
    if (
        message is None
        or message.channel_id != data.channel_id
        or not isinstance(content := message.content, InteractionRequestContent)
    ):
        raise LookupError("Interaction request does not exist in selected Channel")
    request, response = content.request, data.response
    allows = (
        isinstance(request, ApprovalRequest)
        and isinstance(response, ApprovalResponse)
        and response.decision is not ApprovalDecision.DENY
    )
    if (
        allows
        and isinstance(request, ApprovalRequest)
        and request.goal_epoch != context.permission_goal_epoch
    ):
        raise ContextCommandRefused("Approval belongs to an expired task goal")
    if (content.context_id, content.run_id) != (data.context_id, data.run_id):
        raise LookupError("Interaction request does not exist in this Run")
    if response_to(rows, message.message_id) is not None:
        raise ContextCommandRefused("Interaction request is already resolved")
    if request.intent != response.intent:
        raise CommunicationTransitionError(
            "Interaction response intent does not match its request"
        )
    if (
        isinstance(response, CollectInputResponse)
        and response.rejected
        and response.answers
    ):
        raise ValueError("A declined input request carries no answers")
    descriptor = endpoint_row(rows, data.sender_endpoint_id).endpoint.descriptor
    if (
        not isinstance(descriptor, ImEndpointDescriptor)
        or descriptor.owner_context_id != content.context_id
    ):
        raise ContextCommandRefused(
            "Interaction response requires the owner's registered IM membership"
        )
    if (
        allows
        and isinstance(request, ApprovalRequest)
        and request.waits_for_decision
        and (
            refusal := approval_refusal(rows, context, content, data.request_message_id)
        )
        is not None
    ):
        raise ContextCommandRefused(refusal)
    return content


def _collected_secrets(
    context: ContextMetadata,
    data: ResolveInteraction,
    content: InteractionRequestContent,
) -> tuple[ContextSecretChanged, ...]:
    """The secrets this answer binds, each at the revision it is decided on."""

    request, response = content.request, data.response
    if not isinstance(request, CollectSecretRequest):
        if data.secret_bindings:
            raise ValueError(
                "Only a secret request response can contain secret bindings"
            )
        return ()
    if not isinstance(response, CollectSecretResponse):
        raise ValueError("Collect-secret response requires opaque references")
    if response.rejected:
        if data.secret_bindings:
            raise ValueError("Invalid rejection of a secret request")
        return ()
    if response.scope is not OwnerScopeKind.CONTEXT:
        raise ValueError("Collected secret belongs to the owning Context")
    fields = {field.key: field for field in request.fields}
    bindings = {str(binding.name): binding for binding in data.secret_bindings}
    answers = {answer.field_key: answer for answer in response.answers}
    if (
        bindings.keys() != answers.keys()
        or bindings.keys() - fields.keys()
        or any(field.required and field.key not in bindings for field in request.fields)
    ):
        raise ValueError("Collected secrets do not match request fields")
    if len(data.policy_message_ids) != len(bindings):
        raise ContextCommandRefused("Secret binding facts require exact identities")
    if any(
        (answers[name].secret_name, answers[name].secret_revision)
        != (binding.name, binding.revision)
        for name, binding in bindings.items()
    ):
        raise ValueError("Secret response and binding revisions disagree")
    return tuple(
        ContextSecretChanged(
            context_id=data.context_id,
            expected_revision=context.revision + index,
            name=binding.name,
            decision=SecretLocalDecision.BIND,
            binding=InstanceSecretBinding(
                name=binding.name,
                revision=binding.revision,
                binding_identity=binding.binding_identity,
            ),
        )
        for index, binding in enumerate(data.secret_bindings)
    )


def _allowed_rules(
    rows: RowReader,
    context: ContextMetadata,
    data: ResolveInteraction,
    content: InteractionRequestContent,
) -> ContextPermissionsChanged | None:
    """The permission rules after this answer, None when it changes none.

    A leaving of the sandbox becomes no rule: Allow once stays with its one
    call, a workspace answer is a grant of the Context, and Always allow is
    the Instance's. An object becomes a rule, except that Allow once on a card
    of code admits its one call. A card that is answered each time leaves no
    rule either: the code that asked reads the answer and uses it once.
    """

    request, response = content.request, data.response
    if not isinstance(request, ApprovalRequest) or content.answered_each_time:
        return None
    if not isinstance(response, ApprovalResponse):
        raise ValueError("Approval requires a typed approval response")
    if response.decision is ApprovalDecision.DENY:
        if response.rule_changes:
            raise ContextCommandRefused("A denial does not change a permission rule")
        return None
    held = rows.all(PERMISSION_RULE)
    rules = _edited_rules(held, context, request, response)
    if response.decision is not ApprovalDecision.APPROVE:
        rules += domain_rules_for_approval(
            request,
            decision=response.decision,
            owner_context_id=context.context_id,
            request_message_id=data.request_message_id,
        )
    if rules == held:
        return None
    if not data.policy_message_ids:
        raise ContextCommandRefused("Permission grant requires its policy fact")
    return ContextPermissionsChanged(
        context_id=context.context_id,
        expected_revision=context.revision,
        permissions=PermissionConfiguration(rules=rules),
        edit_intent_digest=derive_intent_digest(
            "approved-object-grant",
            str(data.request_message_id),
            response.decision.value,
            *(change.rule_id for change in response.rule_changes),
        ),
    )


def _edited_rules(
    held: tuple[ObjectPermissionRule, ...],
    context: ContextMetadata,
    request: ApprovalRequest,
    response: ApprovalResponse,
) -> tuple[ObjectPermissionRule, ...]:
    """The rules a positive answer leaves of those held, if it may be given."""

    if response.decision is ApprovalDecision.ALWAYS and not request.allow_always:
        raise ContextCommandRefused("This request does not offer continuing approval")
    if response.decision is ApprovalDecision.TASK and not request.allow_task:
        raise ContextCommandRefused("This request is allowed only once")
    _require_explicit_block_edits(request, response)
    try:
        request.sandbox_entries_for(response)
        return replace_rules(
            held,
            response.rule_changes,
            writer_context_id=context.context_id,
            writer_revision=context.revision,
            goal_epoch=context.permission_goal_epoch,
            blocks=request.blocks,
        )
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error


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
    changes = {
        (change.writer_context_id, change.rule_id): change
        for change in reversed(response.rule_changes)
    }
    for change in response.rule_changes:
        block = shown.get((change.writer_context_id, change.rule_id))
        if block is None:
            raise ContextCommandRefused(
                "Permission review must name the blocking rule on this card"
            )
        if change.expected_revision < block.writer_revision:
            raise ContextCommandRefused("Permission rule revision is stale")
        if block.broader and not change.acknowledged_broader:
            raise ContextCommandRefused(
                "A broader permission change must be acknowledged"
            )
    for key, block in shown.items():
        change = changes.get(key)
        if change is None or change.level is PermissionLevel.NONE:
            raise ContextCommandRefused(
                "A grant cannot override an explicit revocation"
            )
        if not all(
            level_covers(change.level, requirement.level)
            for permission in request.permissions
            for requirement in permission.requirements
            if is_domain_authorization(requirement)
            and requirement.object == block.object
        ):
            raise ContextCommandRefused(
                "The reviewed rule still does not grant this object"
            )


def _grant_workspace(
    tx: ContextTransaction,
    data: ResolveInteraction,
    content: InteractionRequestContent,
) -> None:
    """Record a workspace answer to a leaving of the sandbox, if it adds one."""

    request, response = content.request, data.response
    if (
        not isinstance(request, ApprovalRequest)
        or not isinstance(response, ApprovalResponse)
        or response.decision is not ApprovalDecision.TASK
    ):
        return
    entries = request.sandbox_entries_for(response)
    held = tx.get(WORKSPACE_GRANTS, "singleton")
    updated = add_workspace_grants(held, entries, at=data.occurred_at)
    if updated is None:
        return
    tx.put(updated)
    _state_answer(
        tx,
        data,
        derive_message_id(
            derive_downstream_command_id(data.response_message_id, GRANT_WORKSPACE), 0
        ),
        CONTEXT_WORKSPACE_GRANTED,
        ContextWorkspaceGranted(
            context_id=data.context_id,
            goal_epoch=request.goal_epoch,
            entries=entries,
            request_message_id=data.request_message_id,
        ),
    )


def require_answer_is_current(rows: RowReader, data: ResolveInteraction) -> None:
    """Refuse an answer that cannot commit before any other Context is edited.

    An exact recorded answer is idempotent. A different answer, an expired
    goal, a closed Context or a rule edit the card did not show refuses here,
    so no ancestor is written.
    """

    context = context_of(rows)
    if data.context_id != context.context_id:
        raise ContextCommandRefused("Approval belongs to another Context")
    if context.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("Interaction Context is not open")
    existing = response_to(rows, data.request_message_id)
    if existing is not None:
        body = existing.content
        if (
            existing.message_id == data.response_message_id
            and isinstance(body, InteractionResponseContent)
            and body.response == data.response
        ):
            return
        raise ContextCommandRefused("This approval already has another answer")
    request = _require_open_card(rows, context, data).request
    response = data.response
    if (
        isinstance(request, ApprovalRequest)
        and isinstance(response, ApprovalResponse)
        and response.decision is not ApprovalDecision.DENY
    ):
        _edited_rules(rows.all(PERMISSION_RULE), context, request, response)


def _approval_content(data: AdmitPermissionApproval) -> object:
    content = data.model_dump(mode="json", exclude={"post", "notices"})
    content["post"] = post_content(data.post)
    if data.notices:
        content["notices"] = [post_content(notice) for notice in data.notices]
    return content


INTERACTION_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    ADMIT_PERMISSION_APPROVAL: row_command(
        AdmitPermissionApproval, admit_permission_approval, _approval_content
    ),
    RESOLVE_INTERACTION: row_command(ResolveInteraction, resolve_interaction),
}


__all__ = ["INTERACTION_COMMANDS", "require_answer_is_current"]
