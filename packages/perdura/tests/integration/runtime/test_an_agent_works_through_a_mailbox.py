"""An Agent answers a mail, marks it read, files it, and lets the mailbox go."""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_WORK = """account = await comms.email.connect(name="default")
[mail] = await account.list("INBOX", 10)
await mail.reply(body="Tuesday suits me.")
await mail.mark_read()
await mail.move("Archive")
await me.dashboard.send("Filed: " + mail.subject)"""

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
