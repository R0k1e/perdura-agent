"""A card is offered while the person sees it, nobody answered and it can still act."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CHAT,
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    agent_endpoint,
    channel_rows,
    code_call,
    endpoint_row,
    im_endpoint,
    post,
    running_code,
    state_facts,
)
from helpers.row_commands import commit
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    EndpointProjection,
)
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.interaction_rows import INTERACTION_COMMANDS
from perdura.kernel.communication.message_rows import write_post
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.communication.pending_requests import (
    answerable,
    dashboard_endpoints,
    open_requests,
    responsible_endpoint,
)
from perdura.primitive.identities import ChannelId, ContextId, MessageId, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_ELSEWHERE = ChannelId("elsewhere")
_CHILD = ContextId("child")


def _content(
    *, context_id: ContextId = CONTEXT, waits: bool = True
) -> InteractionRequestContent:
    return InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=context_id,
        run_id=None,
        request=ApprovalRequest(
            intent=InteractionIntent.APPROVAL,
            permissions=(
                PermissionRequest(
                    requirements=(
                        PermissionRequirement(
                            object=RuntimeResourcePermissionObject(
                                instance_id="instance",
                                context_id=context_id,
                                resource_kind="report",
                                resource_identity="a",
                            ),
                            level=PermissionLevel.READ,
                        ),
                    ),
                    reason="Read the report",
                ),
            ),
            goal_epoch=0,
            waits_for_decision=waits,
        ),
    )


def _joined(
    endpoint: CommunicationEndpoint,
) -> tuple[EndpointProjection, ChannelMembership]:
    return endpoint_row(endpoint), ChannelMembership(
        channel_id=CONVERSATION, endpoint_id=endpoint.endpoint_id
    )


async def _store(tmp_path: Path) -> ContextStore:
    person = im_endpoint(
        dashboard_endpoint_id(_CHILD), "dashboard", "default", str(_CHILD)
    )
    store = await open_context_store(
        tmp_path / "domain.db",
        *CONVERSATION_ROWS,
        endpoint_row(im_endpoint(CHAT, "slack", "team", "room")),
        *channel_rows(_ELSEWHERE, AGENT, CHAT),
        *_joined(agent_endpoint(_CHILD)),
        *_joined(
            person.model_copy(
                update={
                    "descriptor": person.descriptor.model_copy(
                        update={"owner_context_id": _CHILD}
                    )
                }
            )
        ),
        *running_code("a"),
        code_call("a", "report.read", {}, phase=OperationPhase.REQUEST_COMMITTED),
    )
    await state_facts(store, "call-a:requested")
    return store


async def _show(store: ContextStore, name: str, content, **fields: object) -> None:
    card = post(
        name,
        **{"sender": AGENT, "content": content, "code_run_id": "run-a"} | fields,
    )
    # What a post sends to an outside chat is not what is asked here.
    await store.step(lambda tx: write_post(tx, card, sends=False))


async def _open(store: ContextStore) -> list[str]:
    return [str(card.message_id) for card in await store.read(open_requests)]


async def _answerable(store: ContextStore) -> set[str]:
    return {
        str(card)
        for card in await store.read(lambda rows: answerable(rows, open_requests(rows)))
    }


async def test_a_card_is_open_until_the_person_answers_it(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    await _show(store, "first", _content())
    await _show(store, "second", _content())
    await _show(store, "explained", _content(waits=False))
    await _show(store, "unseen", _content(), channel_id=_ELSEWHERE)
    assert await store.read(dashboard_endpoints) == {PERSON}
    assert await _open(store) == ["first", "second"]
    await commit(
        store,
        INTERACTION_COMMANDS,
        RESOLVE_INTERACTION,
        ResolveInteraction(
            context_id=CONTEXT,
            run_id=None,
            channel_id=CONVERSATION,
            sender_endpoint_id=PERSON,
            request_message_id=MessageId("first"),
            response_message_id=MessageId("answer"),
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.DENY
            ),
            policy_message_ids=(MessageId("policy"),),
            secret_bindings=(),
            occurred_at=OccurredAt(3.0),
        ),
        command_id="answer",
    )
    assert await _open(store) == ["second"]
    await store.log.close()


async def test_a_card_of_an_earlier_goal_is_open_and_not_answerable(
    tmp_path: Path,
) -> None:
    store = await _store(tmp_path)
    await _show(store, "card", _content())
    await _show(
        store,
        "child",
        _content(context_id=_CHILD),
        sender=context_endpoint_id(_CHILD),
        code_run_id=None,
    )
    assert await _open(store) == ["card", "child"]
    # A card shown here for a child is for the child's own rows to judge.
    assert await _answerable(store) == {"card"}
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSING})
        )
    )
    assert await _answerable(store) == set()
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.OPEN})
        )
    )
    await store.step(
        lambda tx: tx.put(tx.context.model_copy(update={"permission_goal_epoch": 1}))
    )
    assert await _open(store) == ["card", "child"]
    assert await _answerable(store) == set()
    await store.log.close()


async def test_a_context_names_the_endpoint_that_answers_for_it(
    tmp_path: Path,
) -> None:
    store = await _store(tmp_path)
    with pytest.raises(ValueError, match="no responsible endpoint"):
        await store.read(responsible_endpoint)
    for held, refusal in ((PERSON, "not a Context endpoint"), (AGENT, None)):
        await store.step(
            lambda tx, held=held: tx.put(
                tx.context.model_copy(update={"responsible_endpoint_id": held})
            )
        )
        if refusal is None:
            assert (await store.read(responsible_endpoint)).context_id == CONTEXT
        else:
            with pytest.raises(ValueError, match=refusal):
                await store.read(responsible_endpoint)
    await store.log.close()
