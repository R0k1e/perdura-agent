"""An Agent answers a mail, marks it read, files it, and lets the mailbox go."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path

import anyio
import pytest
from helpers.damaged_rows import damaged_rows
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.person_at_the_host import AgentScript, Person, member
from helpers.queued_inference import configure_local_provider, input_text
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from helpers.source_delays import tell_every_outage
from helpers.waiting_secret_store import WaitingReads, reached, restart_while_waiting
from perdura.abi.notice.message import MessageAuthority
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.communication.models import (
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.context.rows import INPUT
from perdura.kernel.execution.handle_authorities import (
    observe_communication_message_handle,
)
from perdura.kernel.inbox.lost_input_notice import INPUT_UNREADABLE
from perdura.primitive.identities import ContextId, OperationId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_WORK = """account = await comms.email.connect(name="default")
[mail] = await account.list("INBOX", 10)
await mail.reply(body="Tuesday suits me.")
await mail.mark_read()
await mail.move("Archive")
await me.dashboard.send("Filed: " + mail.subject)"""

_TAKE_MAIL = """account = await comms.email.connect(name="default")
await account.attach()
await me.dashboard.send("Attached.")"""

_ANSWER_THE_MAIL = """try:
    await me.get(message_id).reply("Only here.")
    refused = "nothing"
except Exception as error:
    refused = str(error)
account = await comms.email.connect(name="default")
mail = await account.open("INBOX", "7")
await mail.reply(body="Tuesday suits me.")
await me.dashboard.send("Refused: " + refused)"""

_LEAVE = """attached = await account.attach()
left = await account.detach()
await account.disconnect()
await me.dashboard.send(f"Left: {attached['attached']} then {left['attached']}")"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed mailbox setup; only the ports of two scripted servers are inserted.",
)
def _set_up(imap_port: int, smtp_port: int) -> str:
    return f"""await comms.email.setup.begin(
    name="default",
    scope="context",
    email_address="agent@example.test",
    imap_host="127.0.0.1",
    imap_port="{imap_port}",
    imap_security="none",
    smtp_host="127.0.0.1",
    smtp_port="{smtp_port}",
    smtp_security="none",
    username="agent@example.test",
    **{{"pass" + "word": "agent-passphrase"}})
await me.dashboard.send("Set up.")"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed code; only the id of one stored message is inserted.",
)
def _answers_by_the_mail(message_id: str) -> str:
    return f"""lost = repr(await me.history(refs=[{message_id!r}]))
assert "EmailHandle.open(folder=" in lost and "imap_uid 7;" in lost, lost
account = await comms.email.connect(name="default")
mail = await account.open("INBOX", "7")
await mail.reply(body="Please write that again.")"""


def _question() -> bytes:
    mail = EmailMessage()
    mail["From"] = "Lin <lin@example.test>"
    mail["To"] = "agent@example.test"
    mail["Subject"] = "Which day?"
    mail["Date"] = "Mon, 21 Dec 2026 09:00:00 +0000"
    mail["Message-ID"] = "<which-day@example.test>"
    mail.set_content("Does Tuesday suit you?")
    return mail.as_bytes()


async def test_a_mail_is_answered_marked_read_and_filed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    with (
        AgentScript() as script,
        ScriptedIMAPServer(idle_silent=True, mailbox={7: _question()}) as inbox,
        ScriptedSMTPServer() as outbox,
    ):
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.personal()
            script.when("Set up the mailbox", _set_up(inbox.port, outbox.port))
            await person.write(context, "Set up the mailbox")
            await person.allows(context, "Set up.", "always")

            script.when("Answer the mail", _WORK)
            await person.write(context, "Answer the mail")
            said = await person.allows(context, "Filed: ", "always")
            assert said == "Filed: Which day?"
            await outbox.until(lambda: bool(outbox.accepted_messages), what="the reply")
            [sent] = outbox.accepted_messages
            reply = sent.parsed
            assert "lin@example.test" in str(reply["To"])
            assert reply["In-Reply-To"] == "<which-day@example.test>"
            assert "Tuesday suits me." in reply.as_string()
            assert inbox.seen_uids == {7}
            assert inbox.moved_uids == [7]

            script.when("Leave the mailbox", _LEAVE)
            await person.write(context, "Leave the mailbox")
            said = await person.allows(context, "Left: ", "always")
            assert said == "Left: True then False"
            await inbox.until(
                lambda: inbox.open_connections == 0, what="the closed mailbox"
            )


async def _delivery(host: LaneHost, context: str, message_id: str) -> str:
    contexts = host_server_state(host.app).services.runtime
    seen = await host.on_loop(
        contexts.read,
        ContextId(context),
        lambda rows: observe_communication_message_handle(rows, message_id),
    )
    assert seen is not None
    return str(seen.data["delivery"])


async def test_a_reply_to_a_mail_goes_by_mail_or_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply that stays in Perdura must not look like an answer to the sender."""

    store = tmp_path / "instance"
    with (
        AgentScript() as script,
        ScriptedIMAPServer(mailbox={}, response_delay=0.05) as inbox,
        ScriptedSMTPServer() as outbox,
    ):
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.personal()
            script.when("Set up the mailbox", _set_up(inbox.port, outbox.port))
            await person.write(context, "Set up the mailbox")
            await person.allows(context, "Set up.", "always")
            script.when("Answer mail from now on", _TAKE_MAIL)
            await person.write(context, "Answer mail from now on")
            await person.allows(context, "Attached.", "always")

            script.when("Subject: Which day?", _ANSWER_THE_MAIL)
            before_mail = script.request_count
            inbox.arrives(7, _question())
            said = await person.allows(context, "Refused: ", "always")
            assert "lin@example.test" in said
            assert "nothing was sent" in said
            state = await host.read(read_test_context_state, ContextId(context))
            (mail,) = [
                item
                for item in state.messages
                if isinstance(item.content, TextMessageContent)
                and "Subject: Which day?" in item.content.text
            ]
            sender = state.endpoint(mail.sender_endpoint_id).endpoint
            assert (
                resolve_endpoint_authority(sender.descriptor)
                is MessageAuthority.EXTERNAL
            )
            assert mail.unreached_author is not None
            assert mail.unreached_author.way is not None
            assert mail.unreached_author.way in said
            prompt = next(
                text
                for payload in script.received_payloads[before_mail:]
                if str(mail.message_id) in (text := input_text(payload))
            )
            assert "Subject: Which day?" in prompt
            assert "EmailHandle.open" in prompt
            assert "message.reply(body=...)" in prompt
            assert "message.reply(body=...)" in said
            await outbox.until(lambda: bool(outbox.accepted_messages), what="the reply")
            [sent] = outbox.accepted_messages
            assert "lin@example.test" in str(sent.parsed["To"])
            assert sent.parsed["In-Reply-To"] == "<which-day@example.test>"
            assert sent.recipients == ("lin@example.test",)
            assert b"Tuesday suits me." in sent.raw
            assert "Tuesday suits me." in sent.parsed.as_string()
            texts = {
                str(member(row, "data").get("text", "")): str(row["message_id"])
                for row in await person.messages(context)
            }
            assert "Only here." not in texts
            # Lin stays a member of the conversation; this was not meant for him.
            assert await _delivery(host, context, texts[said]) == "succeeded"


async def test_a_mail_whose_row_is_damaged_is_told_to_the_agent_which_answers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing else tells whoever wrote a mail that it was lost."""

    store = tmp_path / "instance"
    with (
        AgentScript() as script,
        ScriptedIMAPServer(mailbox={}, response_delay=0.05) as inbox,
        ScriptedSMTPServer() as outbox,
    ):
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.personal()
            script.when("Set up the mailbox", _set_up(inbox.port, outbox.port))
            await person.write(context, "Set up the mailbox")
            await person.allows(context, "Set up.", "always")
            script.when("Answer mail from now on", _TAKE_MAIL)
            # The Agent works, so the mail that arrives meanwhile waits.
            script.pause_after("Answer mail from now on")
            await person.write(context, "Answer mail from now on")
            await person.allows(context, "Attached.", "always")
            inbox.arrives(7, _question())

            async def waits() -> str | None:
                state = await host.read(read_test_context_state, ContextId(context))
                return next(
                    (
                        str(entry.message_id)
                        for entry in state.open_inputs
                        if (said := state.find_message(entry.source_message_id))
                        is not None
                        and isinstance(said.content, TextMessageContent)
                        and "Subject: Which day?" in said.content.text
                    ),
                    None,
                )

            key = await person.until(waits, "the mail", context=context)
            script.when(
                INPUT_UNREADABLE,
                _answers_by_the_mail(key),
            )
            async with damaged_rows(store, context, INPUT.name, keys=(key,)):
                script.go_on()

                async def answered() -> bool | None:
                    for card in await person.cards(context):
                        await person.approve(context, card, "always")
                    return bool(outbox.accepted_messages) or None

                await person.until(answered, "the answer", context=context)
                [sent] = outbox.accepted_messages
                assert "lin@example.test" in str(sent.parsed["To"])
                assert "Please write that again." in sent.parsed.as_string()
                await person.rests(context)


def _notices(store: Path, context: str) -> list[str]:
    with closing(sqlite3.connect(context_store_path(store, ContextId(context)))) as log:
        return [
            name
            for (name,) in log.execute(
                "SELECT name FROM message_log WHERE name LIKE 'event.source_%' "
                "ORDER BY seq"
            )
        ]


async def _attach_mailbox(
    store: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: AgentScript,
    inbox: ScriptedIMAPServer,
    outbox: ScriptedSMTPServer,
) -> str:
    await configure_local_provider(store, script.port, monkeypatch)
    async with open_lane_host(store) as host:
        person = Person(host)
        context = await person.personal()
        script.when("Set up the mailbox", _set_up(inbox.port, outbox.port))
        await person.write(context, "Set up the mailbox")
        await person.allows(context, "Set up.", "always")
        script.when("Answer mail from now on", _TAKE_MAIL)
        await person.write(context, "Answer mail from now on")
        await person.allows(context, "Attached.", "always")
        await person.rests(context)
        return context


@pytest.mark.parametrize("action", ["release", "withdraw", "stop"])
async def test_a_waiting_password_delays_only_its_own_mailbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    root = tmp_path / "instance"
    with (
        AgentScript() as script,
        ScriptedIMAPServer(mailbox={}, idle_silent=True) as inbox,
        ScriptedSMTPServer() as outbox,
    ):
        await _attach_mailbox(root, monkeypatch, script, inbox, outbox)
        accepted = outbox.accepted_connections
        store = WaitingReads(monkeypatch, "agent-passphrase")
        async with restart_while_waiting(root, store) as host:
            await Person(host).get("/ui-api/v1/settings/instance")
            leases = EmailConnectionUseCases(
                host_server_state(host.app).services.runtime
            )
            (connection,) = leases.connections()
            assert outbox.accepted_connections == accepted
            assert not store.given.is_set()
            if action == "withdraw":
                (binding,) = leases.bindings(connection_id=connection.connection_id)
                await leases.remove_binding(
                    binding.binding_id, operation_id=OperationId("detach-mailbox")
                )
                await leases.remove(
                    connection.connection_id,
                    operation_id=OperationId("withdraw-mailbox"),
                )
                assert leases.connections() == ()
            if action != "stop":
                store.released.set()
                await reached(store.given)
            if action == "release":
                await inbox.until(
                    lambda: inbox.open_connections > 0, what="the mailbox to reconnect"
                )
                assert leases.connections() == (connection,)
            if action == "withdraw":
                await anyio.wait_all_tasks_blocked()
                assert outbox.accepted_connections == accepted
        await reached(store.given)
        assert outbox.accepted_connections == accepted + (action == "release")
        assert inbox.open_connections == outbox.open_connections == 0


async def test_the_end_of_an_outage_is_told_by_a_later_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    with (
        AgentScript() as script,
        ScriptedIMAPServer(mailbox={}, idle_silent=True) as inbox,
        ScriptedSMTPServer() as outbox,
    ):
        context = await _attach_mailbox(store, monkeypatch, script, inbox, outbox)

        async def told(*notices: str) -> None:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while _notices(store, context) != list(notices):
                    await anyio.sleep(0.05)

        away, back = "event.source_unavailable", "event.source_restored"
        inbox.refuse_login = True
        tell_every_outage(monkeypatch)
        for _host in range(2):
            async with open_lane_host(store):
                await told(away)
        inbox.refuse_login = False
        for _host in range(2):
            async with open_lane_host(store):
                await told(away, back)
