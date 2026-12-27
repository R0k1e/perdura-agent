"""A keychain that waits for a person delays one write and no other Agent.

On a real Host the store takes each value only once released. Meanwhile another
Agent is created, which needs the admission of the Instance. A value whose write
then fails, or whose caller left, is deleted while the Host runs.
"""

from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.waiting_secret_store import WaitingStore
from perdura.infra.config.paths import instance_secrets_dir
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.anyio

_SLOW = "waiting-fake-value"
_ASK = (
    'me.dashboard.request_secret("Credential", body="Give it.", fields=["credential"])'
)


async def _create(host: LaneHost, key: str) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Ask once",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return ContextId(created.unwrap().context_id)


async def _revision(host: LaneHost, context_id: ContextId) -> int:
    answer = await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    assert answer.status_code == 200, answer.text
    return answer.json()["revision"]


async def _set_secret(
    host: LaneHost, context_id: ContextId, revision: int, value: str = _SLOW
) -> httpx.Response:
    return await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/API_KEY",
        json={"expected_revision": revision, "decision": "bind", "value": value},
        headers=headers("set-secret", "set-secret"),
    )


async def _configure_plugin(
    host: LaneHost, context_id: ContextId, revision: int
) -> httpx.Response:
    return await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/telegram/config",
        json={
            "expected_revision": revision,
            "values": {
                "profiles": [
                    {
                        "enabled": False,
                        "name": "main",
                        "fields": {"token": _SLOW, "poll_timeout": "30"},
                        "secret_refs": {},
                    }
                ]
            },
            "removals": [],
        },
        headers=headers("configure", "configure"),
    )


async def _answer_card(
    host: LaneHost, context_id: ContextId, _revision: int
) -> httpx.Response:
    asked = await wait_for_context_state(
        host_server_state(host.app),
        context_id=str(context_id),
        predicate=lambda view: any(
            isinstance(message.content, InteractionRequestContent)
            for message in view.messages
        ),
        what="the card that asks for a secret",
    )
    (card,) = [
        message
        for message in asked.messages
        if isinstance(message.content, InteractionRequestContent)
    ]
    return await host.http.post(
        f"/ui-api/v1/contexts/{context_id}/channels/messages/respond-secret",
        json={
            "channel_id": str(operator_channel_id(context_id)),
            "reply_to_message_id": str(card.message_id),
            "scope": "context",
            "answers": [{"field_key": "credential", "value": _SLOW}],
        },
        headers=headers("answer", "answer"),
    )


def _values(root: Path) -> list[str]:
    """What the writes of this test stored, beside the key of the scripted model."""

    store = LocalSecretBackend(instance_secrets_dir(root) / "secrets.json")
    stored = [store.get(name) or "" for name in store.list_names()]
    return [value for value in stored if "fake-value" in value]


async def _until_deleted(root: Path) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while any(_SLOW in value for value in _values(root)):
            await anyio.sleep(0.01)


@pytest.mark.parametrize(
    "write",
    [_set_secret, _configure_plugin, _answer_card],
    ids=["secret", "plugin", "card"],
)
async def test_another_agent_is_created_while_the_store_waits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    write: Callable[[LaneHost, ContextId, int], Awaitable[httpx.Response]],
) -> None:
    turns = (execute_python_turn("Ask.", _ASK), *("Noted.",) * 8)
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context_id = await _create(host, "owner")
            revision = await _revision(host, context_id)
            store = WaitingStore(monkeypatch, _SLOW)
            answers: list[httpx.Response] = []

            async def written() -> None:
                answers.append(await write(host, context_id, revision))

            try:
                async with anyio.create_task_group() as group:
                    group.start_soon(written)
                    await store.reaches(store.asked)
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await _create(host, "other")
                    store.released.set()
            finally:
                store.released.set()
            assert answers[0].status_code == 200, answers[0].text
            assert len(_values(tmp_path)) == 1


@pytest.mark.parametrize("left", ["refused", "cancelled"])
async def test_a_value_no_commit_names_is_deleted_while_the_host_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("Noted.",) * 8):
        async with open_lane_host(tmp_path) as host:
            context_id = await _create(host, "owner")
            revision = await _revision(host, context_id)
            store = WaitingStore(monkeypatch, _SLOW)
            answers: list[httpx.Response] = []

            async def written() -> None:
                answers.append(await _set_secret(host, context_id, revision))

            try:
                async with anyio.create_task_group() as group:
                    group.start_soon(written)
                    await store.reaches(store.asked)
                    if left == "refused":
                        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                            disabled = await host.http.patch(
                                f"/ui-api/v1/contexts/{context_id}/plugins/telegram/binding",
                                json={
                                    "expected_revision": revision,
                                    "decision": "disable",
                                },
                                headers=headers("disable", "disable"),
                            )
                        assert disabled.status_code == 200, disabled.text
                    else:
                        group.cancel_scope.cancel()
                    store.released.set()
            finally:
                store.released.set()
            # The store takes the value only now, after its caller left.
            await store.reaches(store.taken)
            await _until_deleted(tmp_path)
            assert [answer.status_code for answer in answers] == (
                [409] if left == "refused" else []
            )
            again = await _set_secret(
                host, context_id, await _revision(host, context_id), "kept-fake-value"
            )
            assert again.status_code == 200, again.text
            assert _values(tmp_path) == ["kept-fake-value"]
