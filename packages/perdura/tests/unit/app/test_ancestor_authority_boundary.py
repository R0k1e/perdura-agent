"""An allowing answer from the Dashboard edits the ancestor rules its card showed.

The person must be the operator, the card must still be current, and one answer
edits each ancestor once, however often it is sent.
"""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE
from helpers.conversation_rows import CONVERSATION
from helpers.instance_with_entries import InstanceWithEntries
from helpers.stored_cards import StoredCards, open_cards, operator_call
from perdura.abi.context import ContextLifecycle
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
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.app.interaction_use_cases import InteractionUseCases
from perdura.contracts.public.interaction.responses import InteractionReply
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import PERMISSION_RULE
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_PERMISSIONS,
    ChangeContextPermissions,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)
from returns.result import Failure, Success

pytestmark = pytest.mark.anyio

_FIRST = ContextId("ancestor-a")
_SECOND = ContextId("ancestor-b")
_RULE = "blocking-rule"


def _account(writer: ContextId, profile: str = "main"):
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(writer),
        platform="example",
        profile_name=profile,
        account_identity="acct",
        service_identity="https://example.test",
    )


def _rule(
    writer: ContextId,
    level: PermissionLevel = PermissionLevel.NONE,
    profile: str = "main",
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=_RULE,
        object=_account(writer, profile),
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=writer,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _request(*writers: ContextId, goal: int) -> ApprovalRequest:
    return ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title="Allow the account",
        goal_epoch=goal,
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
                rule_id=_RULE,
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
    )


async def _asked(
    folder: Path,
    *writers: ContextId,
    held: PermissionLevel = PermissionLevel.NONE,
    profile: str = "main",
    goal: int = INITIAL_PERMISSION_GOAL_EPOCH,
) -> StoredCards:
    """Code waits on a card that names one rule of each writer."""

    cards = await open_cards(
        folder, others={writer: (_rule(writer, held, profile),) for writer in writers}
    )
    await cards.asks("card", _request(*writers, goal=goal), call=OperationId("call-a"))
    return cards


async def _allow(
    cards: StoredCards, *writers: ContextId, revision: int = 0, operator: bool = True
):
    return await InteractionUseCases(
        cards,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(InstanceWithEntries()),
    ).respond(
        CONTEXT,
        InteractionReply(
            channel_id=CONVERSATION,
            reply_to_message_id=MessageId("card"),
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL,
                decision=ApprovalDecision.ALWAYS,
                rule_changes=tuple(
                    ApprovalRuleChange(
                        rule_id=_RULE,
                        writer_context_id=writer,
                        expected_revision=revision,
                        level=PermissionLevel.READ,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                        acknowledged_broader=True,
                    )
                    for writer in writers
                ),
            ),
        ),
        call_context=operator_call("one-press", operator=operator),
    )


async def _held(cards: StoredCards, writer: ContextId) -> tuple[int, PermissionLevel]:
    """The revision of this ancestor and the level its one rule has."""

    def question(rows: ContextRows) -> tuple[int, PermissionLevel]:
        (rule,) = rows.all(PERMISSION_RULE)
        return rows.context.revision, rule.level

    return await cards.contexts[writer].store.read(question)


async def _revision(cards: StoredCards, writer: ContextId, revision: int) -> None:
    await cards.contexts[writer].store.step(
        lambda tx: tx.put(tx.context.model_copy(update={"revision": revision}))
    )


def _edits(cards: StoredCards) -> list[tuple[ContextId, int]]:
    return [
        (
            context_id,
            ChangeContextPermissions.model_validate(command.data).expected_revision,
        )
        for context_id, command in cards.submitted
        if command.name == CHANGE_CONTEXT_PERMISSIONS
    ]


async def _refused(cards: StoredCards, result, kind: str, message: str) -> None:
    """Nothing is written: neither the answer nor an ancestor."""

    assert isinstance(result, Failure)
    assert result.failure().kind.value == kind
    assert message in result.failure().problem.message
    assert cards.submitted == []
    await cards.aclose()


async def test_one_answer_edits_the_ancestor_once(tmp_path: Path) -> None:
    cards = await _asked(tmp_path, _FIRST)

    first = await _allow(cards, _FIRST)
    second = await _allow(cards, _FIRST)

    assert isinstance(first, Success), first
    assert isinstance(second, Success), second
    assert first.unwrap().message_id == second.unwrap().message_id
    assert _edits(cards) == [(_FIRST, 0)]
    assert await _held(cards, _FIRST) == (1, PermissionLevel.READ)
    await cards.aclose()


async def test_only_the_operator_edits_an_ancestor(tmp_path: Path) -> None:
    cards = await _asked(tmp_path, _FIRST)
    result = await _allow(cards, _FIRST, operator=False)
    await _refused(cards, result, "forbidden", "")


async def test_a_rule_that_already_allows_is_still_edited_by_this_answer(
    tmp_path: Path,
) -> None:
    """The level alone does not prove that this answer was applied."""

    cards = await _asked(tmp_path, _FIRST, held=PermissionLevel.READ)

    assert isinstance(await _allow(cards, _FIRST), Success)
    assert _edits(cards) == [(_FIRST, 0)]
    assert await _held(cards, _FIRST) == (1, PermissionLevel.READ)
    await cards.aclose()


async def test_a_rule_id_names_the_rule_of_its_own_writer(tmp_path: Path) -> None:
    cards = await _asked(tmp_path, _FIRST, _SECOND)

    assert isinstance(await _allow(cards, _FIRST, _SECOND), Success)
    assert _edits(cards) == [(_FIRST, 0), (_SECOND, 0)]
    for writer in (_FIRST, _SECOND):
        assert await _held(cards, writer) == (1, PermissionLevel.READ)
    await cards.aclose()


async def test_a_rule_for_another_object_is_not_edited(tmp_path: Path) -> None:
    cards = await _asked(tmp_path, _FIRST, profile="moved")
    result = await _allow(cards, _FIRST)
    await _refused(cards, result, "conflict", "no longer matches")


async def test_a_changed_ancestor_needs_an_answer_that_saw_it(tmp_path: Path) -> None:
    cards = await _asked(tmp_path, _FIRST)
    await _revision(cards, _FIRST, 4)

    stale = await _allow(cards, _FIRST)
    assert isinstance(stale, Failure)
    assert stale.failure().kind.value == "conflict"
    assert "stale" in stale.failure().problem.message
    assert cards.submitted == []

    assert isinstance(await _allow(cards, _FIRST, revision=4), Success)
    assert _edits(cards) == [(_FIRST, 4)]
    assert await _held(cards, _FIRST) == (5, PermissionLevel.READ)
    await cards.aclose()


async def test_an_answer_for_another_goal_edits_nothing(tmp_path: Path) -> None:
    cards = await _asked(tmp_path, _FIRST, goal=INITIAL_PERMISSION_GOAL_EPOCH + 1)
    result = await _allow(cards, _FIRST)
    await _refused(cards, result, "conflict", "expired")


async def test_an_answer_after_the_call_ended_edits_nothing(tmp_path: Path) -> None:
    cards = await _asked(tmp_path, _FIRST)
    await cards.call_ends("a")
    result = await _allow(cards, _FIRST)
    await _refused(cards, result, "conflict", "asked for this approval has ended")


async def test_an_answer_to_a_closed_agent_edits_nothing(tmp_path: Path) -> None:
    cards = await _asked(tmp_path, _FIRST)
    await cards.asking.store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    result = await _allow(cards, _FIRST)
    await _refused(cards, result, "forbidden", "")


async def test_an_interrupted_answer_finishes_the_remaining_ancestor_once(
    tmp_path: Path,
) -> None:
    cards = await _asked(tmp_path, _FIRST, _SECOND)
    cards.stops_before = _SECOND

    assert isinstance(await _allow(cards, _FIRST, _SECOND), Failure)
    assert _edits(cards) == [(_FIRST, 0)]
    assert await _held(cards, _SECOND) == (0, PermissionLevel.NONE)

    for _ in range(2):
        assert isinstance(await _allow(cards, _FIRST, _SECOND), Success)
    assert _edits(cards) == [(_FIRST, 0), (_SECOND, 0)]
    assert await _held(cards, _FIRST) == (1, PermissionLevel.READ)
    assert await _held(cards, _SECOND) == (1, PermissionLevel.READ)
    await cards.aclose()


async def test_an_applied_answer_is_repeated_after_its_call_ended(
    tmp_path: Path,
) -> None:
    cards = await _asked(tmp_path, _FIRST)
    first = await _allow(cards, _FIRST)
    assert isinstance(first, Success)
    await cards.call_ends("a")

    repeated = await _allow(cards, _FIRST)

    assert isinstance(repeated, Success), repeated
    assert repeated.unwrap().message_id == first.unwrap().message_id
    assert _edits(cards) == [(_FIRST, 0)]
    await cards.aclose()


async def test_an_interrupted_answer_is_not_finished_after_its_call_ended(
    tmp_path: Path,
) -> None:
    cards = await _asked(tmp_path, _FIRST, _SECOND)
    cards.stops_before = _SECOND
    assert isinstance(await _allow(cards, _FIRST, _SECOND), Failure)
    await cards.call_ends("a")

    repeated = await _allow(cards, _FIRST, _SECOND)

    assert isinstance(repeated, Failure)
    assert _edits(cards) == [(_FIRST, 0)]
    assert await _held(cards, _SECOND) == (0, PermissionLevel.NONE)
    await cards.aclose()


async def test_a_repeated_answer_does_not_undo_a_later_revocation(
    tmp_path: Path,
) -> None:
    cards = await _asked(tmp_path, _FIRST)
    assert isinstance(await _allow(cards, _FIRST), Success)
    revokes = CommandId("operator-revokes")
    await cards.contexts[_FIRST].submit(
        Command(
            command_id=revokes,
            name=CHANGE_CONTEXT_PERMISSIONS,
            data=ChangeContextPermissions(
                context_id=_FIRST,
                edit_intent_digest=None,
                expected_revision=1,
                permissions=PermissionConfiguration(rules=(_rule(_FIRST),)),
                message_id=MessageId("revoked"),
                occurred_at=OccurredAt(30.0),
                source=SOURCE,
            ),
        )
    )

    assert isinstance(await _allow(cards, _FIRST), Success)
    assert _edits(cards) == [(_FIRST, 0)]
    assert await _held(cards, _FIRST) == (2, PermissionLevel.NONE)
    await cards.aclose()
