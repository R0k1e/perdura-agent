"""Current native approval commands over valid Context, Run and Step fixtures."""

from dataclasses import dataclass

from perdura.abi.notice.message import Message
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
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
    PermissionConfiguration,
    PermissionRequest,
)
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.kernel.communication.context_opening import (
    opening_communication_facts,
    operator_channel_id,
)
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.state import ContextState
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    canonical_resource_locator,
)
from perdura.primitive.identities import MessageId, OccurredAt, ResourceId

from helpers.context_definitions import context_commands
from helpers.context_execution import read_responsible
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    STEP_ID,
    project_context_batch,
    state_with_prior_run,
)


@dataclass(frozen=True)
class NativeApprovalResult:
    before: ContextState
    after: ContextState
    facts: tuple[Message, ...]
    policy_ids: tuple[MessageId, ...]


def resolve_native_approval(
    decision: ApprovalDecision,
    permissions: tuple[PermissionRequest, ...],
    *,
    blocks: tuple[AuthorizationBlock, ...] = (),
    rule_changes: tuple[ApprovalRuleChange, ...] = (),
    rules: tuple[ObjectPermissionRule, ...] = (),
    termination: ApprovalTermination | None = None,
    waits_for_decision: bool = True,
) -> NativeApprovalResult:
    """Post a canonical request, then decide and project the registered answer."""
    initial = state_with_prior_run()
    declarations = initial.record.declarations
    if rules:
        declarations = declarations.model_copy(
            update={"permissions": PermissionConfiguration(rules=rules)}
        )
    digest = ResourceDigest("a" * 64)
    seeded = initial.model_copy(
        update={
            "record": initial.record.model_copy(
                update={
                    "declarations": declarations,
                    "opened_message_id": MessageId("approval-context-opened"),
                }
            ),
            "communication": CommunicationState(),
            "resources": ResourceState(
                scope=ResourceScope.CONTEXT,
                records=(
                    ResourceRecord(
                        resource_id=ResourceId("unrelated-resource"),
                        digest=digest,
                        size=ByteCount(1),
                        media_type=MediaType("text/plain"),
                        locator=canonical_resource_locator(digest),
                    ),
                ),
            ),
        }
    )
    opened = project_context_batch(
        seeded,
        opening_communication_facts(
            responsible=read_responsible(initial),
            parent_endpoint=None,
            opening_message_id=MessageId("approval-context-opened"),
            occurred_at=OccurredAt(3),
            communication=seeded.communication,
        ),
    )
    commands = context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=5)
    )
    post_definition = next(item for item in commands if item.name == POST_MESSAGE)
    post = PostCommunicationMessage(
        channel_id=operator_channel_id(CONTEXT_ID),
        sender_endpoint_id=context_endpoint_id(CONTEXT_ID),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            request=ApprovalRequest(
                intent=InteractionIntent.APPROVAL,
                title="Approve release access",
                permissions=permissions,
                goal_epoch=opened.record.permission_goal_epoch,
                blocks=blocks,
                waits_for_decision=waits_for_decision,
            ),
        ),
        attachments=(),
        message_id=MessageId("approval-request"),
        occurred_at=OccurredAt(4),
        reply_to=None,
        origin=CommunicationOrigin(
            context_id=CONTEXT_ID, run_id=RUN_ID, step_id=STEP_ID
        ),
    )
    if not post_definition.authorizer(post, opened):
        raise ValueError("Native fixture must authorize its canonical request")
    requested = project_context_batch(opened, post_definition.decision(post, opened))
    policy_ids = tuple(
        MessageId(f"approval-policy-{index}") for index in range(len(permissions))
    )
    resolution = ResolveInteraction(
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        channel_id=operator_channel_id(CONTEXT_ID),
        sender_endpoint_id=dashboard_endpoint_id(CONTEXT_ID),
        request_message_id=post.message_id,
        response_message_id=MessageId("approval-response"),
        response=ApprovalResponse(
            intent=InteractionIntent.APPROVAL,
            decision=decision,
            rule_changes=rule_changes,
            termination=termination,
        ),
        policy_message_ids=policy_ids,
        secret_bindings=(),
        occurred_at=OccurredAt(5),
    )
    definition = next(item for item in commands if item.name == RESOLVE_INTERACTION)
    if not definition.authorizer(resolution, requested):
        raise ValueError("Native fixture must authorize its canonical answer")
    facts = definition.decision(resolution, requested)
    return NativeApprovalResult(
        before=requested,
        after=project_context_batch(requested, facts),
        facts=facts,
        policy_ids=policy_ids,
    )
