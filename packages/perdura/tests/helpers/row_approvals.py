"""One approval card asked by running code and answered, on stored rows."""

from dataclasses import dataclass
from pathlib import Path

from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalRuleChange,
    ApprovalTermination,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    ObjectPermissionRule,
    PermissionRequest,
)
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.interaction_rows import INTERACTION_COMMANDS
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.rows import MESSAGE, context_record
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.primitive.identities import MessageId, OccurredAt, ResourceId
from pydantic import BaseModel

from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    post,
    running_code,
)

_UNTOUCHED = ("code_run", "code_run_claim", "code_run_record", "resource")


@dataclass(frozen=True)
class AskedApproval:
    store: ContextStore
    answer: ResolveInteraction


@dataclass(frozen=True)
class ResolvedApproval:
    """The Context just before the person answered and just after."""

    before: ContextRecord
    record: ContextRecord
    messages: tuple[PostedCommunicationMessage, ...]
    fact_names: tuple[str, ...]
    untouched_before: dict[str, tuple[BaseModel, ...]]
    untouched: dict[str, tuple[BaseModel, ...]]


async def ask_approval(
    folder: Path,
    decision: ApprovalDecision,
    permissions: tuple[PermissionRequest, ...],
    *,
    blocks: tuple[AuthorizationBlock, ...] = (),
    rule_changes: tuple[ApprovalRuleChange, ...] = (),
    rules: tuple[ObjectPermissionRule, ...] = (),
    termination: ApprovalTermination | None = None,
) -> AskedApproval:
    """Post the card of running code and state the answer not yet given."""

    digest = ResourceDigest("a" * 64)
    store = await open_context_store(
        folder / "approval.db",
        *CONVERSATION_ROWS,
        *running_code("a"),
        ResourceRecord(
            resource_id=ResourceId("unrelated-resource"),
            digest=digest,
            size=ByteCount(1),
            media_type=MediaType("text/plain"),
            locator=canonical_resource_locator(digest),
        ),
        *rules,
    )
    goal = (await store.read(context_record)).permission_goal_epoch
    await store.run(
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post(
            "approval-request",
            sender=AGENT,
            content=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=CONTEXT,
                run_id=None,
                request=ApprovalRequest(
                    intent=InteractionIntent.APPROVAL,
                    title="Approve release access",
                    permissions=permissions,
                    goal_epoch=goal,
                    blocks=blocks,
                    waits_for_decision=True,
                ),
            ),
        ),
        command_id="approval-request",
    )
    return AskedApproval(
        store,
        ResolveInteraction(
            context_id=CONTEXT,
            run_id=None,
            channel_id=CONVERSATION,
            sender_endpoint_id=PERSON,
            request_message_id=MessageId("approval-request"),
            response_message_id=MessageId("approval-response"),
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL,
                decision=decision,
                rule_changes=rule_changes,
                termination=termination,
            ),
            policy_message_ids=tuple(
                MessageId(f"approval-policy-{index}")
                for index in range(len(permissions))
            ),
            secret_bindings=(),
            occurred_at=OccurredAt(5),
        ),
    )


async def resolve_approval(
    folder: Path,
    decision: ApprovalDecision,
    permissions: tuple[PermissionRequest, ...],
    **asked: object,
) -> ResolvedApproval:
    folder.mkdir(exist_ok=True)
    approval = await ask_approval(folder, decision, permissions, **asked)
    store = approval.store

    async def untouched() -> dict[str, tuple[BaseModel, ...]]:
        rows = await store.everything()
        return {name: rows.get(name, ()) for name in _UNTOUCHED}

    try:
        before = await store.read(context_record)
        held = await untouched()
        committed = await store.run(
            INTERACTION_COMMANDS,
            RESOLVE_INTERACTION,
            approval.answer,
            command_id="approval-response",
        )
        assert committed.transaction is not None
        return ResolvedApproval(
            before=before,
            record=await store.read(context_record),
            messages=await store.read(lambda rows: rows.all(MESSAGE)),
            fact_names=tuple(
                str(fact.meta.name) for fact in committed.transaction.facts
            ),
            untouched_before=held,
            untouched=await untouched(),
        )
    finally:
        await store.log.close()
