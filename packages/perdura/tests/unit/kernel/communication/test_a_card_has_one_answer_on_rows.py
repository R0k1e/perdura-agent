"""A card is asked once, answered once, and its answer allows what it says."""

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    channel_rows,
    code_call,
    post,
    running_code,
    state_facts,
)
from helpers.event_rows import register
from helpers.row_commands import commit, refuse
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.events import SubscriptionId, TimerEverySource
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    CollectSecretRequest,
    CollectSecretResponse,
    InteractionIntent,
    SecretField,
    SecretReferenceAnswer,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    RuntimeResourcePermissionObject,
)
from perdura.kernel.communication.card_queries import (
    allowed_once_for_call,
    approval_answer,
    approval_still_applies,
    code_waits_on_card,
    covered_by_a_standing_grant,
    denied_card,
    unspent_approval,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    RESOLVE_INTERACTION,
    AdmitPermissionApproval,
    InteractionSecretBinding,
    ResolveInteraction,
)
from perdura.kernel.communication.interaction_rows import INTERACTION_COMMANDS
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.operation_source import (
    CodeRunCancelled,
    DetachedCallCannotAsk,
)
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    INPUT,
    MESSAGE,
    OPERATION,
    PERMISSION_RULE,
    SECRET_BINDING,
    WORKSPACE_GRANTS,
    context_of,
)
from perdura.kernel.execution.current_state_rows import unanswered_cards
from perdura.primitive.identities import (
    ChannelId,
    MessageId,
    OccurredAt,
    OperationId,
    SecretBindingId,
    SecretName,
    SecretRevision,
)

_CALL = OperationId("call-a")
_ELSEWHERE = ChannelId("elsewhere")
_FOLDER = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/data")


def _object(name: str) -> PermissionRequirement:
    return PermissionRequirement(
        object=RuntimeResourcePermissionObject(
            instance_id="instance",
            context_id=CONTEXT,
            resource_kind="report",
            resource_identity=name,
        ),
        level=PermissionLevel.READ,
    )


def _asked(
    *names: str,
    waits: bool = True,
    goal_epoch: int = 1,
    in_flight: OperationId | None = None,
    entries: tuple[AlwaysAllowEntry, ...] = (),
) -> InteractionRequestContent:
    return InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=CONTEXT,
        run_id=None,
        request=ApprovalRequest(
            intent=InteractionIntent.APPROVAL,
            permissions=(
                PermissionRequest(
                    requirements=tuple(_object(name) for name in names),
                    reason="Read the report",
                ),
            ),
            goal_epoch=goal_epoch,
            always_allow=entries,
            waits_for_decision=waits,
        ),
        in_flight_operation_id=in_flight,
    )


def _card(name: str, content: InteractionRequestContent) -> PostCommunicationMessage:
    return post(name, sender=AGENT, content=content, code_run_id="run-a")


def _admit(
    name: str,
    content: InteractionRequestContent,
    *,
    call: OperationId = _CALL,
) -> AdmitPermissionApproval:
    return AdmitPermissionApproval(
        context_id=CONTEXT,
        post=_card(name, content),
        operation_id=call,
        authorization_message_id=MessageId(f"{name}:noted"),
    )


def _answer(
    card: str,
    decision: ApprovalDecision,
    *,
    name: str = "answer",
    policy: tuple[str, ...] = ("policy",),
) -> ResolveInteraction:
    return ResolveInteraction(
        context_id=CONTEXT,
        run_id=None,
        channel_id=CONVERSATION,
        sender_endpoint_id=PERSON,
        request_message_id=MessageId(card),
        response_message_id=MessageId(name),
        response=ApprovalResponse(intent=InteractionIntent.APPROVAL, decision=decision),
        policy_message_ids=tuple(MessageId(item) for item in policy),
        secret_bindings=(),
        occurred_at=OccurredAt(3.0),
    )


async def _store(tmp_path, *calls: str) -> ContextStore:
    """A Context whose code `a` made these calls, none of which has started."""

    names = calls or ("call-a",)
    store = await open_context_store(
        tmp_path / "domain.db",
        *CONVERSATION_ROWS,
        *running_code("a"),
        *(
            code_call(
                "a", "report.read", {}, phase=OperationPhase.REQUEST_COMMITTED
            ).model_copy(
                update={
                    "operation_id": OperationId(call),
                    "request_message_id": MessageId(f"{call}:requested"),
                }
            )
            for call in names
        ),
    )
    await state_facts(store, *(f"{call}:requested" for call in names))
    return store


async def _ask(store: ContextStore, name: str, data: AdmitPermissionApproval):
    return await commit(
        store, INTERACTION_COMMANDS, ADMIT_PERMISSION_APPROVAL, data, command_id=name
    )


async def _resolve(store: ContextStore, data: ResolveInteraction):
    return await commit(
        store,
        INTERACTION_COMMANDS,
        RESOLVE_INTERACTION,
        data,
        command_id=str(data.response_message_id),
    )


async def _refuse_answer(store: ContextStore, data, match: str, error=None) -> None:
    await refuse(
        store,
        INTERACTION_COMMANDS,
        RESOLVE_INTERACTION,
        data,
        error=error or ContextCommandRefused,
        match=match,
    )


async def _goal(store: ContextStore) -> int:
    return (await store.read(context_of)).permission_goal_epoch


async def test_a_call_waits_on_one_card_and_asks_only_what_is_new(tmp_path) -> None:
    store = await _store(tmp_path, "call-a", "call-b")
    goal = await _goal(store)
    facts = await _ask(store, "first", _admit("card-1", _asked("x", goal_epoch=goal)))
    # The Dashboard shows the stored card, so nothing is sent to it.
    assert facts == ("communication.message_posted", "syscall.authorization_noted")
    # Asked again with one more object, the same call asks only for that one.
    await _ask(store, "again", _admit("card-2", _asked("x", "y", goal_epoch=goal)))
    call = await store.read(lambda rows: rows.get(OPERATION, "call-a"))
    assert call is not None
    assert call.authorization is not None
    assert call.authorization.request_message_ids == ("card-1", "card-2")
    second = await store.read(lambda rows: rows.get(MESSAGE, "card-2"))
    assert second is not None
    assert isinstance(second.content, InteractionRequestContent)
    assert isinstance(second.content.request, ApprovalRequest)
    assert second.content.request.permissions[0].requirements == (_object("y"),)
    # Allow once is one call's, so another call gets a card of its own.
    await _ask(
        store,
        "other",
        _admit("card-3", _asked("x", goal_epoch=goal), call=OperationId("call-b")),
    )
    other = await store.read(lambda rows: rows.get(OPERATION, "call-b"))
    assert other is not None
    assert other.authorization is not None
    assert other.authorization.request_message_ids == ("card-3",)
    await store.log.close()


async def test_a_card_is_refused_when_its_call_cannot_ask(tmp_path) -> None:
    store = await _store(tmp_path)
    goal = await _goal(store)

    async def refused(data, match, error=ContextCommandRefused) -> None:
        await refuse(
            store,
            INTERACTION_COMMANDS,
            ADMIT_PERMISSION_APPROVAL,
            data,
            error=error,
            match=match,
        )

    current = _asked("x", goal_epoch=goal)
    await refused(
        _admit("old", _asked("x", goal_epoch=goal + 1)),
        "requires one current requirement vector",
    )
    await refused(
        _admit("nobody", current, call=OperationId("absent")),
        "requires the live call of running code",
    )
    await refused(
        _admit("no-note", current).model_copy(
            update={"authorization_message_id": None}
        ),
        "requires its note identity",
    )

    async def edit_code(**change) -> None:
        submission = await store.read(lambda rows: rows.get(CODE_RUN, "run-a"))
        assert submission is not None
        await store.step(lambda tx: tx.put(submission.model_copy(update=change)))

    await edit_code(cancel_reason="stop")
    await refused(_admit("stopped", current), "was cancelled", CodeRunCancelled)
    await edit_code(cancel_reason=None)
    await store.step(lambda tx: tx.put(tx.context.model_copy(update={"paused": True})))
    await refused(_admit("paused", current), "unavailable goal")
    assert issubclass(DetachedCallCannotAsk, ContextCommandRefused)
    await store.log.close()


async def test_a_notice_belongs_to_a_new_card_and_never_asks(tmp_path) -> None:
    store = await _store(tmp_path)
    await store.step(lambda tx: tx.put(*channel_rows(_ELSEWHERE, AGENT, PERSON)))
    asked = _asked("x", goal_epoch=await _goal(store))

    def telling(card: str, notice: PostCommunicationMessage) -> AdmitPermissionApproval:
        return _admit(card, asked).model_copy(update={"notices": (notice,)})

    def says(name: str, **change) -> PostCommunicationMessage:
        return post(
            name,
            sender=change.pop("sender", AGENT),
            channel_id=change.pop("channel_id", _ELSEWHERE),
            code_run_id="run-a",
            **change,
        )

    for wrong in (
        says("asks", content=asked),
        says("same chat", channel_id=CONVERSATION),
        says("another author", sender=PERSON),
    ):
        with pytest.raises(ContextCommandRefused):
            await _ask(store, "refused", telling("card", wrong))
    assert await store.read(lambda rows: rows.all(MESSAGE)) == ()

    await _ask(store, "first", telling("card", says("told")))
    # The card is there already: nobody is told of it a second time.
    await refuse(
        store,
        INTERACTION_COMMANDS,
        ADMIT_PERMISSION_APPROVAL,
        telling("card-2", says("told again")),
        error=ContextCommandRefused,
        match="changes nothing",
    )
    held = await store.read(lambda rows: rows.all(MESSAGE))
    assert {(message.message_id, message.channel_id) for message in held} == {
        ("card", CONVERSATION),
        ("told", _ELSEWHERE),
    }
    await store.log.close()


async def test_an_answer_reaches_its_call_and_allows_it_once(tmp_path) -> None:
    store = await _store(tmp_path)
    goal = await _goal(store)
    await _ask(
        store,
        "ask",
        _admit("card", _asked("x", goal_epoch=goal, entries=(_FOLDER,))),
    )
    once = _answer("card", ApprovalDecision.APPROVE)
    await _refuse_answer(
        store,
        once.model_copy(update={"sender_endpoint_id": AGENT}),
        "registered IM membership",
    )
    assert await _resolve(store, once) == ("communication.message_posted",)
    entry = await store.read(lambda rows: rows.get(INPUT, "answer"))
    assert entry is not None
    assert entry.claimed_by is not None
    assert (entry.claimed_by.kind, entry.claimed_by.consumer_id) == (
        InputClaimKind.CODE,
        "call-a",
    )
    # Allow once is the call's own: no rule, and nothing for another call.
    assert not await store.read(lambda rows: rows.all(PERMISSION_RULE))
    assert await store.read(lambda rows: allowed_once_for_call(rows, _CALL)) == (
        _FOLDER,
    )
    assert await store.read(lambda rows: code_waits_on_card(rows, MessageId("card")))
    assert (
        await store.read(
            lambda rows: unspent_approval(rows, context_of(rows), _object("x"))
        )
        is None
    )
    await _refuse_answer(
        store,
        _answer("card", ApprovalDecision.DENY, name="second"),
        "already resolved",
    )
    await store.log.close()


async def test_a_paused_agent_takes_an_allowing_answer_only_after_it_resumes(
    tmp_path,
) -> None:
    store = await _store(tmp_path)
    goal = await _goal(store)
    await _ask(store, "ask", _admit("card", _asked("x", goal_epoch=goal)))
    card = await store.read(lambda rows: rows.get(MESSAGE, "card"))

    async def pause(paused: bool) -> None:
        await store.step(
            lambda tx: tx.put(tx.context.model_copy(update={"paused": paused}))
        )

    await pause(True)
    await _refuse_answer(
        store, _answer("card", ApprovalDecision.APPROVE), "no longer current"
    )
    # It stays on the page: the pause ends, the question does not.
    assert await store.read(unanswered_cards) == (card,)
    await pause(False)
    await _resolve(store, _answer("card", ApprovalDecision.APPROVE))
    assert await store.read(unanswered_cards) == ()
    await store.log.close()


async def test_an_approval_code_asked_for_is_unspent_until_a_call_uses_it(
    tmp_path,
) -> None:
    store = await _store(tmp_path)
    goal = await _goal(store)
    await _ask(store, "ask", _admit("card", _asked("x", waits=False, goal_epoch=goal)))
    await _resolve(store, _answer("card", ApprovalDecision.APPROVE))
    unspent = await store.read(
        lambda rows: unspent_approval(rows, context_of(rows), _object("x"))
    )
    assert unspent == "card"
    await store.log.close()


@pytest.mark.parametrize(
    ("decision", "lifetime"),
    [
        (ApprovalDecision.TASK, PermissionRuleLifetime.TASK),
        (ApprovalDecision.ALWAYS, PermissionRuleLifetime.CONTINUING),
    ],
)
async def test_a_lasting_answer_becomes_a_rule_in_the_same_commit(
    tmp_path, decision, lifetime
) -> None:
    store = await _store(tmp_path, "call-a", "call-b")
    goal = await _goal(store)
    for card, call in (("card", "call-a"), ("other", "call-b")):
        await _ask(
            store,
            card,
            _admit(
                card,
                _asked("x", goal_epoch=goal, entries=(_FOLDER,)),
                call=OperationId(call),
            ),
        )
    before = await store.read(context_of)
    await _refuse_answer(
        store, _answer("card", decision, policy=()), "requires its policy fact"
    )
    facts = await _resolve(store, _answer("card", decision))
    task = decision is ApprovalDecision.TASK
    assert facts == (
        "communication.message_posted",
        "context.permissions_changed",
        *(("context.workspace_granted",) if task else ()),
    )
    after = await store.read(context_of)
    assert after.revision == before.revision + 1
    (rule,) = await store.read(lambda rows: rows.all(PERMISSION_RULE))
    assert (rule.object, rule.lifetime) == (_object("x").object, lifetime)
    grants = await store.read(lambda rows: rows.get(WORKSPACE_GRANTS, "singleton"))
    assert (grants is not None and grants.entries == (_FOLDER,)) is task
    # A task answer covers the other call's open card. An answer for good
    # covers it only while Settings hold its entry.
    for settings, covered in (((), task), ((_FOLDER,), True)):
        assert (
            await store.read(
                lambda rows, settings=settings: covered_by_a_standing_grant(
                    rows, context_of(rows), MessageId("other"), settings
                )
            )
            is covered
        )
    await store.log.close()


async def test_a_refusal_changes_no_rule_and_is_remembered(tmp_path) -> None:
    store = await _store(tmp_path)
    goal = await _goal(store)
    await _ask(store, "ask", _admit("card", _asked("x", goal_epoch=goal)))
    assert await _resolve(store, _answer("card", ApprovalDecision.DENY)) == (
        "communication.message_posted",
    )
    assert not await store.read(lambda rows: rows.all(PERMISSION_RULE))
    answer = await store.read(lambda rows: approval_answer(rows, MessageId("card")))
    assert answer is not None
    assert answer.decision is ApprovalDecision.DENY
    denied = await store.read(
        lambda rows: denied_card(
            rows, _object("x"), goal_epoch=goal, stands=lambda _posted: True
        )
    )
    assert denied is not None
    assert denied.message_id == "card"
    await store.log.close()


async def test_a_card_nobody_waits_on_any_more_is_not_allowed(tmp_path) -> None:
    store = await _store(tmp_path)
    goal = await _goal(store)
    await _ask(store, "ask", _admit("card", _asked("x", goal_epoch=goal)))
    call = await store.read(lambda rows: rows.get(OPERATION, "call-a"))
    card = await store.read(lambda rows: rows.get(MESSAGE, "card"))
    assert call is not None
    assert card is not None
    assert isinstance(card.content, InteractionRequestContent)
    content = card.content

    async def applies() -> bool:
        return await store.read(
            lambda rows: approval_still_applies(
                rows, context_of(rows), content, MessageId("card")
            )
        )

    assert await applies()
    assert await store.read(unanswered_cards) == (card,)
    ended = call.model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.CANCELLED,
            "terminal_message_id": MessageId("call-a:ended"),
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

    def end(tx) -> None:
        tx.put(ended)
        tx.delete(tx.get(CODE_RUN, "run-a"), tx.get(CODE_RUN_CLAIM, "claim-a"))

    await store.step(end)
    assert not await applies()
    assert await store.read(unanswered_cards) == ()
    await _refuse_answer(
        store,
        _answer("card", ApprovalDecision.APPROVE),
        "call that asked for this approval has ended",
    )
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"permission_goal_epoch": goal + 1})
        )
    )
    await _refuse_answer(
        store,
        _answer("card", ApprovalDecision.TASK),
        "belongs to an expired task goal",
    )
    # A refusal is always recorded: it grants nothing.
    await _resolve(store, _answer("card", ApprovalDecision.DENY))
    await store.log.close()


async def test_collected_secrets_are_bound_with_the_answer(tmp_path) -> None:
    store = await _store(tmp_path)
    request = InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=CONTEXT,
        run_id=None,
        request=CollectSecretRequest(
            intent=InteractionIntent.COLLECT_SECRET,
            title="Token",
            body="",
            fields=(SecretField(key="token", label="Token"),),
        ),
    )
    await commit(
        store, MESSAGE_COMMANDS, POST_MESSAGE, _card("card", request), command_id="ask"
    )
    binding = InteractionSecretBinding(
        name=SecretName("token"),
        revision=SecretRevision("r1"),
        binding_identity=SecretBindingId("a" * 64),
    )
    response = CollectSecretResponse(
        intent=InteractionIntent.COLLECT_SECRET,
        answers=(
            SecretReferenceAnswer(
                field_key="token",
                secret_name="token",  # pragma: allowlist secret
                secret_revision="r1",  # pragma: allowlist secret
            ),
        ),
        scope=OwnerScopeKind.CONTEXT,
    )
    answer = _answer("card", ApprovalDecision.APPROVE).model_copy(
        update={"response": response, "secret_bindings": (binding,)}
    )
    await _refuse_answer(
        store,
        answer.model_copy(update={"secret_bindings": ()}),
        "do not match request fields",
        ContextCommandRefused,
    )
    revision = (await store.read(context_of)).revision
    assert await _resolve(store, answer) == (
        "communication.message_posted",
        "context.secret_changed",
    )
    (bound,) = await store.read(lambda rows: rows.all(SECRET_BINDING))
    assert (bound.name, bound.revision) == ("token", "r1")
    assert (await store.read(context_of)).revision == revision + 1
    await store.log.close()


async def test_refused_subscription_firings_while_card_waits_raise_one_card(
    tmp_path,
) -> None:
    store = await _store(tmp_path)
    sub_one = await register(
        store, "sub-1", TimerEverySource(seconds=10.0, max_fires=5)
    )
    sub_two = await register(
        store, "sub-2", TimerEverySource(seconds=10.0, max_fires=5)
    )
    goal = await _goal(store)

    def sub_admit(
        name: str, subscription_id: SubscriptionId, *, epoch: int = goal
    ) -> AdmitPermissionApproval:
        content = InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=CONTEXT,
            run_id=None,
            subscription_id=subscription_id,
            request=ApprovalRequest(
                intent=InteractionIntent.APPROVAL,
                permissions=(
                    PermissionRequest(
                        requirements=(_object("outside-note"),),
                        reason="Write the scheduled note",
                    ),
                ),
                goal_epoch=epoch,
                always_allow=(_FOLDER,),
                waits_for_decision=True,
            ),
        )
        return AdmitPermissionApproval(
            context_id=CONTEXT,
            post=post(name, sender=AGENT, content=content),
            operation_id=None,
            authorization_message_id=None,
        )

    assert await _ask(store, "fire-1", sub_admit("card-1", sub_one)) == (
        "communication.message_posted",
    )
    # A second refused firing of the same subscription while its card waits
    # reuses the open card instead of posting a second one.
    await refuse(
        store,
        INTERACTION_COMMANDS,
        ADMIT_PERMISSION_APPROVAL,
        sub_admit("card-2", sub_one),
        error=ContextCommandRefused,
        match="changes nothing",
    )
    # Another subscription raises its own card.
    assert await _ask(store, "other-sub", sub_admit("card-3", sub_two)) == (
        "communication.message_posted",
    )
    cards = await store.read(unanswered_cards)
    assert [card.message_id for card in cards] == ["card-1", "card-3"]
    await store.log.close()
