"""An answer or a revocation cut off after its commit leaves what it committed.

The Context's row is the only authority of a grant for the task, so nothing the
Host does later, a retry, a second card or a reconsidered block, gives back what
a person took. An Allow once is held together with its recorded answer.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.context_store import CONTEXT
from helpers.conversation_rows import CONVERSATION, CONVERSATION_ROWS, PERSON
from helpers.instance_with_entries import InstanceWithEntries
from helpers.stored_cards import StoredCards, open_cards, operator_call
from helpers.stored_ingress import StoredIngress, agent_posts, open_ingress
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
)
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.app.application_boundary import MutationCallContext
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    NormalizedIngressEnvelope,
)
from perdura.app.interaction_use_cases import InteractionUseCases
from perdura.app.task_permissions import revoke_context_task_permission
from perdura.contracts.public.interaction.responses import (
    AuthorizationBlockReview,
    AuthorizationGrantChoice,
    InteractionReply,
)
from perdura.infra.runtime.execution.approval_wait import finish_posted_approvals
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.now import context_now
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    resolve_context_permissions,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.gateways import GatewayProfile, GatewayProfileId
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, MessageId, OccurredAt
from returns.result import Success

pytestmark = pytest.mark.anyio


def _folder(path: str) -> FilesystemPermissionObject:
    return FilesystemPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path=path,
        extent=FilesystemObjectExtent.DIRECTORY,
    )


def _writes(path: str) -> PermissionRequirement:
    return PermissionRequirement(object=_folder(path), level=PermissionLevel.READ_WRITE)


def _entry(path: str) -> AlwaysAllowEntry:
    return AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target=path)


_REPORTS, _OTHER = "/srv/reports", "/srv/other"
_PROFILE = GatewayProfile(
    profile_id=GatewayProfileId("telegram:main"),
    owner=IMProfileOwner.instance(),
    platform="telegram",
    connection_name="main",
)
_FIRST, _SECOND = MessageId("card"), MessageId("card-2")


class _CutCards(StoredCards):
    """A Host whose reply to the next commit is lost: the request is cancelled."""

    cut: anyio.CancelScope | None = None

    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        receipt = await super().submit(call_context, context_id, command)
        if (cut := self.cut) is not None:
            self.cut = None
            cut.cancel()
            await anyio.lowlevel.checkpoint()
        return receipt


@asynccontextmanager
async def _cards(folder: Path) -> AsyncIterator[_CutCards]:
    """An Agent asks to write two folders outside its sandbox, on two cards."""

    cards = _CutCards((await open_cards(folder)).contexts)
    for card, path in ((_FIRST, _REPORTS), (_SECOND, _OTHER)):
        await cards.asks(
            str(card),
            _asks(path),
        )
    try:
        yield cards
    finally:
        await cards.aclose()


def _use_cases(cards: StoredCards, grants: HostApprovalGrants) -> InteractionUseCases:
    return InteractionUseCases(
        cards,
        approval_grants=grants,
        always_allow=AlwaysAllowSettings(InstanceWithEntries()),
    )


def _asks(path: str) -> ApprovalRequest:
    return ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title="Write",
        permissions=(PermissionRequest(requirements=(_writes(path),), reason="Write"),),
        goal_epoch=INITIAL_PERMISSION_GOAL_EPOCH,
        always_allow=(_entry(path),),
    )


async def _answers(
    cards: StoredCards,
    grants: HostApprovalGrants,
    decision: ApprovalDecision,
    *,
    card: MessageId = _FIRST,
) -> None:
    result = await _use_cases(cards, grants).respond(
        CONTEXT,
        InteractionReply(
            channel_id=CONVERSATION,
            reply_to_message_id=card,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=decision
            ),
        ),
        call_context=operator_call(f"answer-{card}"),
    )
    assert isinstance(result, Success), result


async def _takes_back(cards: StoredCards, path: str) -> None:
    await revoke_context_task_permission(
        cards, operator_call(f"revoke-{path}"), CONTEXT, _entry(path)
    )


class _RowLineage:
    """The Context alone, with the grants its row holds at each question."""

    def __init__(self, cards: StoredCards) -> None:
        self._cards = cards

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        now = await self._cards.contexts[context_id].now()
        return ContextLineage(
            nodes=(now.record,), workspace_grants=now.workspace_grants
        )


async def _admits(cards: StoredCards, path: str) -> bool:
    decision = await ContextLivePermissions(CONTEXT, _RowLineage(cards)).resolve(
        (_writes(path),)
    )
    return decision.permits_effect


async def _a_call_admits(
    cards: StoredCards, grants: HostApprovalGrants, path: str
) -> bool:
    """Whether a later call of this Context may write there without a card."""

    with bind_approval_grants(grants, str(CONTEXT), INITIAL_PERMISSION_GOAL_EPOCH):
        return await _admits(cards, path)


async def test_a_revocation_cut_after_its_commit_ends_the_permission(
    tmp_path: Path,
) -> None:
    grants = HostApprovalGrants()
    async with _cards(tmp_path) as cards:
        await _answers(cards, grants, ApprovalDecision.TASK)
        assert await _a_call_admits(cards, grants, _REPORTS)
        with anyio.CancelScope() as cards.cut:
            await _takes_back(cards, _REPORTS)
        assert not await _a_call_admits(cards, grants, _REPORTS)


async def test_a_repeated_reconsidered_grant_gives_back_nothing_taken_since(
    tmp_path: Path,
) -> None:
    grants = HostApprovalGrants()
    async with _cards(tmp_path) as cards:
        await _answers(cards, grants, ApprovalDecision.DENY)

        async def reconsiders() -> None:
            result = await _use_cases(cards, grants).revise_recorded_block(
                CONTEXT,
                AuthorizationBlockReview(
                    channel_id=CONVERSATION,
                    request_message_id=_FIRST,
                    grant=AuthorizationGrantChoice(
                        object=_folder(_REPORTS),
                        level=PermissionLevel.READ_WRITE,
                        lifetime=PermissionRuleLifetime.TASK,
                        expected_revision=0,
                    ),
                ),
                call_context=operator_call("reconsider"),
            )
            assert isinstance(result, Success), result

        await reconsiders()
        assert await _a_call_admits(cards, grants, _REPORTS)
        await _takes_back(cards, _REPORTS)
        # The client did not read the first reply and sends the same request.
        await reconsiders()
        assert not await _a_call_admits(cards, grants, _REPORTS)


class _Rows:
    def __init__(self, cards: StoredCards) -> None:
        self._cards = cards

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._cards.contexts[context_id].store.read(question)


class _Advances:
    """The log advances the test states, and when the call waits for one."""

    def __init__(self) -> None:
        self.waits = anyio.Event()
        self._advanced = anyio.Event()

    async def receive(self) -> None:
        self.waits.set()
        await self._advanced.wait()

    async def aclose(self) -> None:
        return None

    def advance(self) -> None:
        self._advanced.set()


async def test_a_call_that_waits_on_two_cards_gives_back_nothing_taken_meanwhile(
    tmp_path: Path,
) -> None:
    grants = HostApprovalGrants()
    async with _cards(tmp_path) as cards:
        await _answers(cards, grants, ApprovalDecision.TASK)
        log = _Advances()

        async def waits() -> None:
            with bind_approval_grants(
                grants, str(CONTEXT), INITIAL_PERMISSION_GOAL_EPOCH
            ):
                await finish_posted_approvals(
                    coordinator=ContextAdmissionCoordinator(),
                    contexts=_Rows(cards),
                    context_id=CONTEXT,
                    validate_source=lambda _rows: None,
                    subscription=log,
                    message_ids=(_FIRST, _SECOND),
                    requirements=(_writes(_REPORTS), _writes(_OTHER)),
                    disclosure=PUBLIC_PERMISSION_DISCLOSURE,
                )
                # The call asks again for what it needs, and so do later ones.
                assert await _admits(cards, _OTHER)
                assert not await _admits(cards, _REPORTS)

        async with anyio.create_task_group() as calls:
            calls.start_soon(waits)
            await log.waits.wait()
            await _takes_back(cards, _REPORTS)
            await _answers(cards, grants, ApprovalDecision.TASK, card=_SECOND)
            log.advance()
        assert not await _a_call_admits(cards, grants, _REPORTS)
        assert await _a_call_admits(cards, grants, _OTHER)


async def test_a_permission_given_again_admits_although_its_answer_was_cut(
    tmp_path: Path,
) -> None:
    grants = HostApprovalGrants()
    async with _cards(tmp_path) as cards:
        await _answers(cards, grants, ApprovalDecision.TASK, card=_SECOND)
        await _takes_back(cards, _OTHER)
        assert not await _a_call_admits(cards, grants, _OTHER)
        await cards.asks(
            "card-3",
            _asks(_OTHER),
        )
        again = MessageId("card-3")
        with anyio.CancelScope() as cards.cut:
            await _answers(cards, grants, ApprovalDecision.TASK, card=again)
        await _answers(cards, grants, ApprovalDecision.TASK, card=again)
        assert await _a_call_admits(cards, grants, _OTHER)


async def test_an_allow_once_is_held_with_its_answer_although_the_request_was_cut(
    tmp_path: Path,
) -> None:
    grants = HostApprovalGrants()
    async with _cards(tmp_path) as cards:
        with anyio.CancelScope() as cards.cut:
            await _answers(cards, grants, ApprovalDecision.APPROVE)
        recorded = await cards.asking.store.read(lambda rows: response_to(rows, _FIRST))
        assert recorded is not None
        # It admits the first call that needs it and no other, also when the
        # client sends its answer again after the call took it.
        assert await _a_call_admits(cards, grants, _REPORTS)
        await _answers(cards, grants, ApprovalDecision.APPROVE)
        assert not await _a_call_admits(cards, grants, _REPORTS)


async def test_a_host_started_since_gives_no_allow_once_for_a_repeated_answer(
    tmp_path: Path,
) -> None:
    grants = HostApprovalGrants()
    async with _cards(tmp_path) as cards:
        await _answers(cards, grants, ApprovalDecision.APPROVE)
        assert await _a_call_admits(cards, grants, _REPORTS)
        restarted = HostApprovalGrants()
        await _answers(cards, restarted, ApprovalDecision.APPROVE)
        assert not await _a_call_admits(cards, restarted, _REPORTS)
        now = await cards.asking.store.read(context_now)
        assert now.workspace_grants == ()


class _CutIngress(StoredIngress):
    """An IM event whose delivery is cancelled after its next commit."""

    cut: anyio.CancelScope | None = None

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        receipt = await super().submit(context_id, command, deadline=deadline)
        if (cut := self.cut) is not None:
            self.cut = None
            cut.cancel()
            await anyio.lowlevel.checkpoint()
        return receipt


async def test_an_allow_once_pressed_in_a_chat_is_held_when_its_delivery_was_cut(
    tmp_path: Path,
) -> None:
    ingress = await open_ingress(
        tmp_path, _PROFILE, {CONTEXT: CONVERSATION_ROWS}, runtime=_CutIngress
    )
    assert isinstance(ingress, _CutIngress)
    await agent_posts(
        ingress,
        CONTEXT,
        CONVERSATION,
        str(_FIRST),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=CONTEXT,
            run_id=None,
            request=_asks(_REPORTS),
        ),
    )
    lineage = ContextLineage(nodes=((await ingress.now(CONTEXT)).record,))

    async def presses(grants: HostApprovalGrants) -> None:
        await CommunicationIngressService(
            ingress, approval_grants=grants, always_allow=None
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
                        decision=ApprovalDecision.APPROVE,
                    ),
                ),
                interaction_parent=_FIRST,
                occurred_at=OccurredAt(10.0),
            ),
            context_id=CONTEXT,
            channel_id=CONVERSATION,
        )

    def admits(grants: HostApprovalGrants) -> bool:
        with bind_approval_grants(grants, str(CONTEXT), INITIAL_PERMISSION_GOAL_EPOCH):
            return resolve_context_permissions(
                lineage,
                (_writes(_REPORTS),),
                goal_epoch=INITIAL_PERMISSION_GOAL_EPOCH,
            ).permits_effect

    grants = HostApprovalGrants()
    with anyio.CancelScope() as ingress.cut:
        await presses(grants)
    assert admits(grants)
    # The provider delivers the press again, here and after a restart.
    await presses(grants)
    assert not admits(grants)
    restarted = HostApprovalGrants()
    await presses(restarted)
    assert not admits(restarted)
    await ingress.aclose()
