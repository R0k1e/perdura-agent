"""The person at the Dashboard answers a card, once, and it allows what it says."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.config_service import build_test_config_service
from helpers.context_store import CONTEXT
from helpers.conversation_rows import CONVERSATION, PERSON
from helpers.instance_with_entries import InstanceWithEntries
from helpers.stored_cards import StoredCards, open_cards, operator_call
from helpers.stored_secret import stored_secret
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalRuleChange,
    ChoiceOption,
    ChooseManyRequest,
    ChooseManyResponse,
    ChooseOneRequest,
    ChooseOneResponse,
    CollectInputRequest,
    CollectInputResponse,
    CollectSecretRequest,
    CollectSecretResponse,
    ConfirmationRequest,
    ConfirmationResponse,
    InputAnswer,
    InputField,
    InteractionIntent,
    InteractionRequest,
    InteractionResponse,
    SecretField,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionObject,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    RuntimeResourcePermissionObject,
)
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.interactions import router as interactions_router
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.app.interaction_use_cases import (
    InteractionUseCases,
    SecretInteractionUseCases,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.public.interaction.responses import (
    AuthorizationBlockReview,
    AuthorizationGrantChoice,
    InteractionReply,
    PlaintextSecretAnswer,
    SecretInteractionReply,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.now import context_now
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.rows import (
    MEMBERSHIP,
    MESSAGE,
    PERMISSION_RULE,
    READ_CURSOR,
)
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OperationId,
    RunId,
)
from returns.result import Failure, Success

pytestmark = pytest.mark.anyio

_CARD = MessageId("card")
_CONFIRM = ConfirmationRequest(
    intent=InteractionIntent.CONFIRMATION, title="Confirm", body="Review"
)
_CONFIRMED = ConfirmationResponse(intent=InteractionIntent.CONFIRMATION, confirmed=True)
_FOLDER = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/reports")


@asynccontextmanager
async def _asked(
    folder: Path,
    request: InteractionRequest = _CONFIRM,
    *rows: ObjectPermissionRule,
    call: OperationId | None = None,
) -> AsyncIterator[StoredCards]:
    cards = await open_cards(folder, *rows)
    await cards.asks("card", request, call=call)
    try:
        yield cards
    finally:
        await cards.aclose()


def _reply(
    response: InteractionResponse = _CONFIRMED, *, card: MessageId = _CARD
) -> InteractionReply:
    return InteractionReply(
        channel_id=CONVERSATION, reply_to_message_id=card, response=response
    )


async def _answers(
    cards: StoredCards,
    reply: InteractionReply,
    *,
    key: str = "answer",
    grants: HostApprovalGrants | None = None,
):
    return await InteractionUseCases(
        cards,
        approval_grants=grants or HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(InstanceWithEntries()),
    ).respond(CONTEXT, reply, call_context=operator_call(key))


async def _recorded(cards: StoredCards) -> InteractionResponseContent | None:
    answer = await cards.asking.store.read(lambda rows: response_to(rows, _CARD))
    if answer is None:
        return None
    assert isinstance(answer.content, InteractionResponseContent)
    return answer.content


async def _refused(cards: StoredCards, result: object, kind: str) -> None:
    assert isinstance(result, Failure), result
    assert result.failure().kind.value == kind
    assert cards.submitted == []
    assert await _recorded(cards) is None


async def test_an_answer_is_recorded_and_reads_its_card(tmp_path: Path) -> None:
    async with _asked(tmp_path) as cards:
        result = await _answers(cards, _reply())
        assert isinstance(result, Success), result
        receipt = result.unwrap()
        assert (receipt.context_id, receipt.run_id, receipt.decision) == (
            CONTEXT,
            None,
            "confirmed",
        )
        answer = await cards.asking.store.read(lambda rows: response_to(rows, _CARD))
        assert answer is not None
        assert (answer.message_id, answer.reply_to) == (receipt.message_id, _CARD)
        cursor = await cards.asking.store.read(
            lambda rows: rows.get(READ_CURSOR, str(CONVERSATION), str(PERSON))
        )
        assert cursor is not None and cursor.through_message_id == _CARD

        # A card takes one answer; another one is refused.
        again = await _answers(cards, _reply(), key="another")
        assert isinstance(again, Failure)
        assert again.failure().kind.value == "conflict"


async def test_an_answer_names_a_card_of_this_context(tmp_path: Path) -> None:
    async with _asked(tmp_path) as cards:
        await _refused(
            cards,
            await _answers(cards, _reply(card=MessageId("another-card"))),
            "not_found",
        )

        def moves(tx) -> None:
            posted = tx.get(MESSAGE, str(_CARD))
            foreign = posted.content.model_copy(
                update={"context_id": ContextId("foreign")}
            )
            tx.put(posted.model_copy(update={"content": foreign}))

        await cards.asking.store.step(moves)
        await _refused(cards, await _answers(cards, _reply()), "not_found")


async def test_an_answer_of_another_kind_is_refused(tmp_path: Path) -> None:
    async with _asked(tmp_path) as cards:
        approves = ApprovalResponse(
            intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
        )
        result = await _answers(cards, _reply(approves))
        assert isinstance(result, Failure)
        assert cards.submitted == []


async def test_only_a_member_of_the_channel_answers(tmp_path: Path) -> None:
    async with _asked(tmp_path) as cards:

        def leaves(tx) -> None:
            tx.delete(tx.get(MEMBERSHIP, str(CONVERSATION), str(PERSON)))

        await cards.asking.store.step(leaves)
        await _refused(cards, await _answers(cards, _reply()), "forbidden")


async def test_a_closed_agent_takes_no_answer(tmp_path: Path) -> None:
    async with _asked(tmp_path) as cards:
        await cards.asking.store.step(
            lambda tx: tx.put(
                tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
            )
        )
        await _refused(cards, await _answers(cards, _reply()), "forbidden")


def _object(name: str = "report") -> PermissionObject:
    return RuntimeResourcePermissionObject(
        instance_id=InstanceId("local"),
        context_id=CONTEXT,
        resource_kind="report",
        resource_identity=name,
    )


def _approval(
    asked: PermissionObject,
    *,
    entries: tuple[AlwaysAllowEntry, ...] = (),
    blocks: tuple[AuthorizationBlock, ...] = (),
) -> ApprovalRequest:
    return ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title="Permission",
        goal_epoch=INITIAL_PERMISSION_GOAL_EPOCH,
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=asked, level=PermissionLevel.READ_WRITE
                    ),
                ),
                reason="Send the report",
            ),
        ),
        always_allow=entries,
        blocks=blocks,
    )


def _decides(decision: ApprovalDecision, comment: str = "") -> ApprovalResponse:
    return ApprovalResponse(
        intent=InteractionIntent.APPROVAL, decision=decision, comment=comment
    )


async def test_a_card_of_a_released_run_takes_an_answer_but_allows_nothing(
    tmp_path: Path,
) -> None:
    released = RunId("released")

    def of_a_run(tx) -> None:
        posted = tx.get(MESSAGE, str(_CARD))
        content = posted.content.model_copy(update={"run_id": released})
        tx.put(posted.model_copy(update={"content": content}))

    async with _asked(tmp_path) as cards:
        await cards.asking.store.step(of_a_run)
        result = await _answers(cards, _reply())
        assert isinstance(result, Success), result
        assert result.unwrap().run_id == released
    (tmp_path / "approval").mkdir()
    async with _asked(tmp_path / "approval", _approval(_object())) as cards:
        await cards.asking.store.step(of_a_run)
        allows = await _answers(cards, _reply(_decides(ApprovalDecision.TASK)))
        await _refused(cards, allows, "conflict")


_REPORTS = FilesystemPermissionObject(
    instance_id=InstanceId("local"),
    namespace=FilesystemNamespace.HOST,
    owner_context_id=None,
    path="/srv/reports",
    extent=FilesystemObjectExtent.DIRECTORY,
)


@pytest.mark.parametrize(
    ("decision", "call", "kept", "once"),
    [
        (ApprovalDecision.TASK, OperationId("call-a"), True, False),
        (ApprovalDecision.APPROVE, None, False, True),
        # Once is the waiting call's own; it reads its card and not the Host.
        (ApprovalDecision.APPROVE, OperationId("call-a"), False, False),
        (ApprovalDecision.DENY, None, False, False),
    ],
)
async def test_a_sandbox_leaving_is_kept_for_the_task_or_once_and_is_no_rule(
    tmp_path: Path,
    decision: ApprovalDecision,
    call: OperationId | None,
    kept: bool,
    once: bool,
) -> None:
    grants = HostApprovalGrants()
    async with _asked(
        tmp_path, _approval(_REPORTS, entries=(_FOLDER,)), call=call
    ) as cards:
        result = await _answers(cards, _reply(_decides(decision)), grants=grants)
        assert isinstance(result, Success), result
        assert (
            await cards.asking.store.read(lambda rows: rows.all(PERMISSION_RULE)) == ()
        )
        goal = (str(CONTEXT), INITIAL_PERMISSION_GOAL_EPOCH)
        now = await cards.asking.store.read(context_now)
        assert now.workspace_grants == ((_FOLDER,) if kept else ())
        assert grants.unspent_once(*goal) == (
            ((str(_CARD), (_FOLDER,)),) if once else ()
        )


def _http(cards: StoredCards) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(interactions_router)

    class Services:
        interactions = InteractionUseCases(
            cards,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(InstanceWithEntries()),
        )

    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def operator(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native.test"
    )


_OPTIONS = (
    ChoiceOption(value="first", label="First"),
    ChoiceOption(value="second", label="Second"),
)


@pytest.mark.parametrize(
    ("request_", "response", "summary"),
    [
        (_CONFIRM, _CONFIRMED, {"decision": "confirmed"}),
        (
            _CONFIRM,
            ConfirmationResponse(
                intent=InteractionIntent.CONFIRMATION,
                confirmed=False,
                comment="Private operator comment",
            ),
            {"decision": "cancelled"},
        ),
        (
            _approval(_object()),
            _decides(ApprovalDecision.APPROVE, "Private operator comment"),
            {"decision": "approve"},
        ),
        (
            CollectInputRequest(
                intent=InteractionIntent.COLLECT_INPUT,
                title="Input",
                body="Provide input",
                fields=(
                    InputField(key="topic", label="Topic"),
                    InputField(key="details", label="Details"),
                ),
            ),
            CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(
                    InputAnswer(field_key="topic", value="Private operator answer"),
                    InputAnswer(field_key="details", value="Details"),
                ),
                comment="Private operator comment",
            ),
            {"name": "topic", "count": 2},
        ),
        (
            ChooseOneRequest(
                intent=InteractionIntent.CHOOSE_ONE,
                title="One",
                body="Choose",
                question="Which?",
                options=_OPTIONS,
            ),
            ChooseOneResponse(
                intent=InteractionIntent.CHOOSE_ONE, selected_value="second"
            ),
            {"selected_value": "second", "count": 1},
        ),
        (
            ChooseManyRequest(
                intent=InteractionIntent.CHOOSE_MANY,
                title="Many",
                body="Choose",
                question="Which?",
                options=_OPTIONS,
            ),
            ChooseManyResponse(
                intent=InteractionIntent.CHOOSE_MANY,
                selected_values=("second", "first"),
            ),
            {"selected_value": "second", "count": 2},
        ),
    ],
    ids=["confirmed", "cancelled", "approval", "input", "one", "many"],
)
async def test_a_reply_over_http_is_summed_up_without_its_private_text(
    tmp_path: Path,
    request_: InteractionRequest,
    response: InteractionResponse,
    summary: dict[str, object],
) -> None:
    async with _asked(tmp_path, request_) as cards, _http(cards) as client:
        answered = await client.post(
            f"/api/v1/contexts/{CONTEXT}/channels/messages/respond",
            headers={"Idempotency-Key": "summary", "X-Request-ID": "summary"},
            json=_reply(response).model_dump(mode="json"),
        )
        assert answered.status_code == 200, answered.text
        payload = answered.json()
        empty = {"name": None, "decision": None, "selected_value": None, "count": None}
        assert {key: payload[key] for key in empty} == {**empty, **summary}
        assert payload["context_id"] == CONTEXT
        assert "Private operator" not in answered.text
        recorded = await _recorded(cards)
        assert recorded is not None and recorded.response == response


_SECRETS = CollectSecretRequest(
    intent=InteractionIntent.COLLECT_SECRET,
    title="Credentials",
    body="Provide credentials",
    fields=(
        SecretField(key="username", label="Username"),
        SecretField(key="password", label="Password"),
    ),
)


def _settings(folder: Path) -> tuple[SettingsUseCases, SecretOperationBackend]:
    backend = SecretOperationBackend(LocalSecretBackend(folder / "secrets.json"))
    config = build_test_config_service(folder, secret_backend=backend)
    return SettingsUseCases(backend, config), backend


async def _tells(
    cards: StoredCards,
    settings: SettingsUseCases,
    *answers: PlaintextSecretAnswer,
    rejected: bool = False,
):
    return await SecretInteractionUseCases(cards, settings).respond(
        CONTEXT,
        SecretInteractionReply(
            channel_id=CONVERSATION,
            reply_to_message_id=_CARD,
            scope=None if rejected else OwnerScopeKind.CONTEXT,
            answers=answers,
            rejected=rejected,
        ),
        call_context=operator_call("secrets"),
    )


async def test_a_secret_answer_binds_the_context_and_records_no_value(
    tmp_path: Path,
) -> None:
    settings, backend = _settings(tmp_path)
    async with _asked(tmp_path, _SECRETS) as cards:
        result = await _tells(
            cards,
            settings,
            PlaintextSecretAnswer(field_key="password", value="plaintext-password"),
            PlaintextSecretAnswer(field_key="username", value="plaintext-username"),
        )
        assert isinstance(result, Success), result
        assert (result.unwrap().name, result.unwrap().count) == ("username", 2)
        recorded = await _recorded(cards)
        assert recorded is not None
        response = recorded.response
        assert isinstance(response, CollectSecretResponse)
        assert response.scope is OwnerScopeKind.CONTEXT
        bound = {
            str(item.name): item.revision
            for item in (await cards.asking.now()).record.declarations.secret_bindings
        }
        assert {
            answer.field_key: answer.secret_revision for answer in response.answers
        } == {name: str(revision) for name, revision in bound.items()}
        for name in ("username", "password"):
            for kind, owner, value in (
                (SecretBindingOwnerKind.CONTEXT, str(CONTEXT), f"plaintext-{name}"),
                (SecretBindingOwnerKind.CONTEXT, "foreign", None),
                (SecretBindingOwnerKind.INSTANCE, "local", None),
            ):
                key = SecretBindingKey(owner_kind=kind, owner_id=owner, name=name)
                assert (await stored_secret(backend, key, bound[name])) == value
        stated = repr(await cards.asking.store.everything()) + "".join(
            command.model_dump_json() for _, command in cards.submitted
        )
        assert "plaintext-" not in stated + result.unwrap().model_dump_json()


async def test_a_refused_secret_answer_keeps_no_value(tmp_path: Path) -> None:
    settings, _backend = _settings(tmp_path)
    async with _asked(tmp_path, _SECRETS) as cards:
        partial = await _tells(
            cards,
            settings,
            PlaintextSecretAnswer(field_key="username", value="plaintext-username"),
        )
        await _refused(cards, partial, "validation")

        rejected = await _tells(cards, settings, rejected=True)
        assert isinstance(rejected, Success), rejected
        recorded = await _recorded(cards)
        assert recorded is not None
        response = recorded.response
        assert isinstance(response, CollectSecretResponse)
        assert response.rejected and response.answers == ()
        assert not (tmp_path / "secrets.json").exists()


async def _reviews(cards: StoredCards, **chosen: object):
    return await InteractionUseCases(
        cards,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(InstanceWithEntries()),
    ).revise_recorded_block(
        CONTEXT,
        AuthorizationBlockReview.model_validate(
            {
                "channel_id": CONVERSATION,
                "request_message_id": _CARD,
                **chosen,
            }
        ),
        call_context=operator_call("review"),
    )


async def _rules(cards: StoredCards) -> dict[PermissionObject, PermissionLevel]:
    held = await cards.asking.store.read(lambda rows: rows.all(PERMISSION_RULE))
    return {rule.object: rule.level for rule in held}


async def test_a_denied_card_can_still_change_the_rule_it_showed(
    tmp_path: Path,
) -> None:
    rule = ObjectPermissionRule(
        id="blocking",
        object=_object(),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    block = AuthorizationBlock(
        rule_id=rule.id,
        writer_context_id=CONTEXT,
        writer_revision=0,
        object=rule.object,
        level=rule.level,
        lifetime=rule.lifetime,
        broader=False,
        requesting_context_id=CONTEXT,
    )
    change = ApprovalRuleChange(
        rule_id=rule.id,
        writer_context_id=CONTEXT,
        expected_revision=0,
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        acknowledged_broader=True,
    )
    async with _asked(tmp_path, _approval(_object(), blocks=(block,)), rule) as cards:
        early = await _reviews(cards, change=change)
        await _refused(cards, early, "conflict")

        assert isinstance(
            await _answers(cards, _reply(_decides(ApprovalDecision.DENY))), Success
        )
        result = await _reviews(cards, change=change)
        assert isinstance(result, Success), result
        assert (result.unwrap().rule_id, result.unwrap().revision) == ("blocking", 1)
        assert await _rules(cards) == {_object(): PermissionLevel.READ_WRITE}


async def test_a_denied_object_can_be_granted_for_later(tmp_path: Path) -> None:
    async with _asked(tmp_path, _approval(_object())) as cards:
        assert isinstance(
            await _answers(cards, _reply(_decides(ApprovalDecision.DENY))), Success
        )

        def grant(name: str) -> AuthorizationGrantChoice:
            return AuthorizationGrantChoice(
                object=_object(name),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                expected_revision=0,
            )

        other = await _reviews(cards, grant=grant("another-report"))
        assert isinstance(other, Failure)
        assert await _rules(cards) == {}

        result = await _reviews(cards, grant=grant("report"))
        assert isinstance(result, Success), result
        assert result.unwrap().revision == 1
        assert await _rules(cards) == {_object(): PermissionLevel.READ_WRITE}
