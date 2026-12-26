"""An allowing answer from a chat edits the ancestor rules its card showed.

The person must own the asking Agent's side of the chat, the card must still be
current, and one answer edits each ancestor once, however often it arrives.
"""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.conversation_rows import (
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    code_call,
    endpoint_row,
    im_endpoint,
)
from helpers.stored_ingress import StoredIngress, agent_posts, open_ingress
from perdura.abi.execution.syscall import (
    DeveloperDiagnostic,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.gateway import InboundEventRefused
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalRuleChange,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    MessagingAccountPermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    NormalizedIngressEnvelope,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.context.models import (
    INITIAL_PERMISSION_GOAL_EPOCH,
    ContextLifecycle,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.rows import PERMISSION_RULE
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_PERMISSIONS,
    ChangeContextPermissions,
)
from perdura.kernel.instance.gateways import GatewayProfile, GatewayProfileId
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)

_FIRST = ContextId("ancestor-a")
_SECOND = ContextId("ancestor-b")
_PROFILE = GatewayProfile(
    profile_id=GatewayProfileId("telegram:main"),
    owner=IMProfileOwner.instance(),
    platform="telegram",
    connection_name="main",
)


def _account(writer: ContextId) -> MessagingAccountPermissionObject:
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(writer),
        platform="example",
        profile_name="main",
        account_identity="acct",
        service_identity="https://example.test",
    )


def _rule(writer: ContextId, level: PermissionLevel) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=f"rule-of-{writer}",
        object=_account(writer),
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=writer,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _card(*writers: ContextId) -> InteractionRequestContent:
    return InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=CONTEXT,
        run_id=None,
        in_flight_operation_id=OperationId("call-a"),
        request=ApprovalRequest(
            intent=InteractionIntent.APPROVAL,
            title="Allow the account",
            goal_epoch=INITIAL_PERMISSION_GOAL_EPOCH,
            permissions=(
                PermissionRequest(
                    requirements=tuple(
                        PermissionRequirement(
                            object=_account(writer), level=PermissionLevel.READ
                        )
                        for writer in writers
                    ),
                    reason="Read the named account",
                ),
            ),
            blocks=tuple(
                AuthorizationBlock(
                    rule_id=f"rule-of-{writer}",
                    writer_context_id=writer,
                    writer_revision=0,
                    object=_account(writer),
                    level=PermissionLevel.NONE,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                    broader=True,
                    requesting_context_id=CONTEXT,
                )
                for writer in writers
            ),
        ),
    )


async def _asked(
    folder: Path,
    *writers: ContextId,
    held: PermissionLevel = PermissionLevel.NONE,
    runtime: type[StoredIngress] = StoredIngress,
) -> StoredIngress:
    """An Agent whose code waits on a card that names a rule of each writer."""

    ingress = await open_ingress(
        folder,
        _PROFILE,
        {
            CONTEXT: (*CONVERSATION_ROWS, code_call("a", "account.read", {})),
            **{writer: (_rule(writer, held),) for writer in writers},
        },
        runtime=runtime,
    )
    await agent_posts(ingress, CONTEXT, CONVERSATION, "card", content=_card(*writers))
    return ingress


async def _allow(ingress: StoredIngress, *writers: ContextId) -> None:
    await CommunicationIngressService(
        ingress,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest_bound(
        NormalizedIngressEnvelope(
            profile=_PROFILE,
            unreached_author=None,
            endpoint_id=PERSON,
            idempotency_key=IdempotencyKey("one-press"),
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=ApprovalDecision.ALWAYS,
                    rule_changes=tuple(
                        ApprovalRuleChange(
                            rule_id=f"rule-of-{writer}",
                            writer_context_id=writer,
                            expected_revision=0,
                            level=PermissionLevel.READ,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                            acknowledged_broader=True,
                        )
                        for writer in writers
                    ),
                ),
            ),
            interaction_parent=MessageId("card"),
            occurred_at=OccurredAt(10.0),
        ),
        context_id=CONTEXT,
        channel_id=CONVERSATION,
    )


async def _held(ingress: StoredIngress, writer: ContextId) -> tuple[int, str]:
    """The revision of this ancestor and the level its one rule has."""

    def question(rows):
        (rule,) = rows.all(PERMISSION_RULE)
        return rows.context.revision, rule.level

    return await ingress.contexts[writer].read(question)


def _edits(ingress: StoredIngress) -> list[tuple[ContextId, int]]:
    return [
        (
            context_id,
            ChangeContextPermissions.model_validate(command.data).expected_revision,
        )
        for context_id, command in ingress.submitted
        if command.name == CHANGE_CONTEXT_PERMISSIONS
    ]


async def test_an_owners_answer_edits_the_ancestor_once(tmp_path: Path) -> None:
    ingress = await _asked(tmp_path, _FIRST)

    await _allow(ingress, _FIRST)
    await _allow(ingress, _FIRST)

    assert _edits(ingress) == [(_FIRST, 0)]
    assert await _held(ingress, _FIRST) == (1, PermissionLevel.READ)
    await ingress.aclose()


async def test_an_answer_from_a_chat_of_another_agent_edits_nothing(
    tmp_path: Path,
) -> None:
    chat = im_endpoint(PERSON, "dashboard", "default", str(CONTEXT))
    foreign = chat.model_copy(
        update={
            "descriptor": chat.descriptor.model_copy(
                update={"owner_context_id": ContextId("someone-else")}
            )
        }
    )
    ingress = await _asked(tmp_path, _FIRST)
    await ingress.contexts[CONTEXT].store.step(lambda tx: tx.put(endpoint_row(foreign)))

    with pytest.raises(InboundEventRefused, match="owner"):
        await _allow(ingress, _FIRST)

    assert ingress.submitted == []
    assert await _held(ingress, _FIRST) == (0, PermissionLevel.NONE)
    await ingress.aclose()


async def test_a_rule_that_already_allows_is_still_edited_by_this_answer(
    tmp_path: Path,
) -> None:
    """The level alone does not prove that this answer was applied."""

    ingress = await _asked(tmp_path, _FIRST, held=PermissionLevel.READ)

    await _allow(ingress, _FIRST)

    assert _edits(ingress) == [(_FIRST, 0)]
    assert await _held(ingress, _FIRST) == (1, PermissionLevel.READ)
    await ingress.aclose()


async def test_an_answer_after_the_call_ended_edits_nothing(tmp_path: Path) -> None:
    ingress = await _asked(tmp_path, _FIRST)
    ended = code_call("a", "account.read", {}).model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.CANCELLED,
            "terminal_message_id": MessageId("card"),
            "terminal_at": OccurredAt(2.5),
            "error": SyscallError(
                category=SyscallErrorCategory.VALIDATION,
                code=SyscallErrorCode("cancelled"),
                developer=DeveloperDiagnostic(summary="cancelled"),
                agent_sentence="cancelled",
                details={},
            ),
        }
    )
    await ingress.contexts[CONTEXT].store.step(lambda tx: tx.put(ended))

    with pytest.raises(InboundEventRefused, match="asked for this approval has ended"):
        await _allow(ingress, _FIRST)

    assert ingress.submitted == []
    assert await _held(ingress, _FIRST) == (0, PermissionLevel.NONE)
    await ingress.aclose()


async def test_an_answer_to_a_closed_agent_edits_nothing(tmp_path: Path) -> None:
    ingress = await _asked(tmp_path, _FIRST)
    await ingress.contexts[CONTEXT].store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )

    with pytest.raises(InboundEventRefused, match="is not open"):
        await _allow(ingress, _FIRST)

    assert ingress.submitted == []
    assert await _held(ingress, _FIRST) == (0, PermissionLevel.NONE)
    await ingress.aclose()


async def test_an_answer_to_a_paused_agent_edits_nothing_until_it_resumes(
    tmp_path: Path,
) -> None:
    ingress = await _asked(tmp_path, _FIRST)
    store = ingress.contexts[CONTEXT].store

    await store.step(lambda tx: tx.put(tx.context.model_copy(update={"paused": True})))
    with pytest.raises(InboundEventRefused, match="no longer current"):
        await _allow(ingress, _FIRST)
    assert ingress.submitted == []
    assert await _held(ingress, _FIRST) == (0, PermissionLevel.NONE)

    await store.step(lambda tx: tx.put(tx.context.model_copy(update={"paused": False})))
    await _allow(ingress, _FIRST)
    assert _edits(ingress) == [(_FIRST, 0)]
    assert await _held(ingress, _FIRST) == (1, PermissionLevel.READ)
    await ingress.aclose()


class _Interrupted(StoredIngress):
    """The Host stops before it edits the second ancestor, once."""

    stopped = False

    async def submit(self, context_id, command, *, deadline):
        if context_id == _SECOND and not self.stopped:
            self.stopped = True
            raise RuntimeError("interrupted")
        return await super().submit(context_id, command, deadline=deadline)


async def test_an_interrupted_answer_finishes_the_remaining_ancestor_once(
    tmp_path: Path,
) -> None:
    ingress = await _asked(tmp_path, _FIRST, _SECOND, runtime=_Interrupted)

    with pytest.raises(RuntimeError, match="interrupted"):
        await _allow(ingress, _FIRST, _SECOND)
    assert _edits(ingress) == [(_FIRST, 0)]
    assert await _held(ingress, _SECOND) == (0, PermissionLevel.NONE)

    await _allow(ingress, _FIRST, _SECOND)
    await _allow(ingress, _FIRST, _SECOND)

    assert _edits(ingress) == [(_FIRST, 0), (_SECOND, 0)]
    assert await _held(ingress, _FIRST) == (1, PermissionLevel.READ)
    assert await _held(ingress, _SECOND) == (1, PermissionLevel.READ)
    await ingress.aclose()
