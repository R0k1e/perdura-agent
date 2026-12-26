"""A reply to someone it does not reach says so where the Agent reads it."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import SCRIPTED_MODEL_ID, configure_local_provider
from perdura.api.http.deps import HostServerState
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.rows import MESSAGE
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_RELEASED = (
    Path(__file__).parents[2]
    / "fixtures/persisted/released_messages_1/mail_and_imported_history"
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed code; only the id of one stored message is inserted.",
)
def _reply_to(message_id: str) -> str:
    return f"""answer = await me.get({message_id!r}).reply("Tuesday.")
answer"""


async def test_a_reply_to_an_imported_speaker_is_posted_and_said_to_reach_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            created = await person.change(
                "POST",
                "/api/v1/contexts",
                {
                    "instructions": "Help.",
                    "spec": {
                        "model_id": SCRIPTED_MODEL_ID,
                        "mcp_servers": [],
                        "initial_channel_history": [
                            {"role": "user", "content": "Which day suits you?"}
                        ],
                    },
                },
            )
            context = str(created["context_id"])
            asked = next(
                str(row["message_id"])
                for row in await person.messages(context)
                if "Which day" in json.dumps(row)
            )
            script.when(asked, _reply_to(asked))
            await person.write(context, f"Answer {asked}")
            assert await person.told(context, "Tuesday.") == "Tuesday."
            await person.rests(context)
            read = json.dumps(script.received_payloads[-1])
            assert "failed: Imported User of the imported conversation" in read


async def _messages(
    state: HostServerState, context_id: ContextId
) -> tuple[PostedCommunicationMessage, ...]:
    return await state.services.runtime.read(context_id, lambda rows: rows.all(MESSAGE))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed code; only the ids of two stored messages are inserted.",
)
def _reply_to_each(mail_id: str, asked_id: str) -> str:
    return f"""try:
    await me.get({mail_id!r}).reply("Only here.")
    refused = "nothing"
except Exception as error:
    refused = str(error)
answer = await me.get({asked_id!r}).reply("Tuesday.")
await me.dashboard.send("Refused: " + refused)
answer"""


async def test_a_reply_to_a_message_v0_1_4_took_in_says_so_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", store)
    stored = json.loads((_RELEASED / "identities.json").read_text())
    context, messages = stored["context_id"], stored["messages"]
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            script.when(
                "Answer both",
                _reply_to_each(
                    messages["Email in INBOX, imap_uid 7; body not fetched."],
                    messages["Which day suits you?"],
                ),
            )
            await person.write(context, "Answer both")
            said = await person.told(context, "Refused: ")
            assert "lin@example.test" in said
            assert "message.reply(body=...)" in said
            await person.rests(context)
            read = json.dumps(script.received_payloads[-1])
            assert "failed: Imported User of the imported conversation" in read
            held = await host.on_loop(
                _messages, host_server_state(host.app), ContextId(context)
            )
            texts = [getattr(message.content, "text", "") for message in held]
            assert "Tuesday." in texts
            assert "Only here." not in texts
        async with open_lane_host(store) as host:
            assert (
                await host.on_loop(
                    _messages, host_server_state(host.app), ContextId(context)
                )
                == held
            )
