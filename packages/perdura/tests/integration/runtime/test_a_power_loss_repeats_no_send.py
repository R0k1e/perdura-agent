"""A power loss repeats no reply Telegram took and loses no Message it handed over.

What was on the drive when the power failed is all the next Host finds.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.power_loss import Drive
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_chat_vendors import TelegramPhone
from helpers.scripted_vendors import ScriptedVendors, VendorReply, VendorRequest
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.kernel.context.rows import INPUT, OPERATION
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_ACTIVATE = """[profile] = [
    p for p in await comms.list_configured() if p.platform == "telegram"
]
[session] = await profile.sessions()
await profile.activate_for_context(chat_id=session.session_id, greeting="Hello.")"""
_REPLY = 'await me.get(message_id).reply("The answer.")'


@dataclass(frozen=True)
class _Host:
    person: Person
    context: ContextId

    async def sends(self) -> tuple[NativeOperationRecord, ...]:
        runtime = host_server_state(self.person.host.app).services.runtime
        held = await runtime.read(self.context, lambda rows: rows.all(OPERATION))
        return tuple(row for row in held if row.delivery is not None)

    async def ended_send(
        self, earlier: Collection[NativeOperationRecord]
    ) -> NativeOperationRecord:
        """The one send that is not among the earlier ones, once it has ended.

        It ends in the background, so an Agent at rest does not show it.
        """

        before = {row.operation_id for row in earlier}

        async def ended() -> NativeOperationRecord | None:
            new = [row for row in await self.sends() if row.operation_id not in before]
            assert len(new) <= 1, new
            return next(
                (row for row in new if row.phase is OperationPhase.SETTLED), None
            )

        return await self.person.until(
            ended, "the end of the send", context=str(self.context)
        )

    async def inputs(self) -> int:
        runtime = host_server_state(self.person.host.app).services.runtime
        return len(await runtime.read(self.context, lambda rows: rows.all(INPUT)))


@asynccontextmanager
async def _host(root: Path) -> AsyncIterator[_Host]:
    async with open_lane_host(root) as host:
        person = Person(host)
        yield _Host(person, ContextId(await person.personal()))


async def _connect(host: _Host, phone: TelegramPhone, script: AgentScript) -> None:
    """Let the Agent use the chat for good, and end that work."""

    person, context = host.person, str(host.context)
    connected = await person.change(
        "POST",
        "/ui-api/v1/plugins/telegram/im/sessions",
        {
            "platform": "telegram",
            "name": "main",
            "owner": {"scope": "context", "owner_id": context},
            "fields": {"token": phone.token},
        },
    )
    assert connected["state"] == "completed", connected
    phone.writes("Hello bot")
    script.when("Use my telegram", _ACTIVATE)
    await person.write(context, "Use my telegram")

    async def greeted() -> bool | None:
        for card in await person.cards(context):
            await person.approve(context, card, "always")
        return any(row["text"] == "Hello." for row in phone.received) or None

    await person.until(greeted, "the greeting", context=context)
    await person.rests(context)


async def test_a_reply_telegram_took_is_unknown_and_not_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, phone = tmp_path / "instance", TelegramPhone()
    drive = Drive(root, tmp_path / "drive")

    def answer(request: VendorRequest) -> VendorReply:
        if b"The answer." in request.body:
            drive.fail()
        return phone.answer(request)

    with (
        ScriptedVendors(tmp_path / "vendors", {phone.host: answer}) as vendors,
        AgentScript() as script,
    ):
        await configure_local_provider(root, script.port, monkeypatch)
        vendors.route(monkeypatch)
        async with _host(root) as host:
            context = str(host.context)
            phone.belongs_to(host.person, context)
            await _connect(host, phone, script)
            earlier = await host.sends()

            drive.attach(monkeypatch)
            script.when("Answer me", _REPLY)
            phone.writes("Answer me")
            await phone.reads_text("The answer.")
            sent = await host.ended_send(earlier)
            # The Host knew that it arrived. The drive does not.
            assert sent.outcome is OperationOutcome.SUCCEEDED
        drive.restore()

        async with _host(root) as host:
            phone.belongs_to(host.person, context)
            after = await host.ended_send(earlier)
            assert after.operation_id == sent.operation_id
            assert after.outcome is OperationOutcome.OUTCOME_UNKNOWN
            await host.person.rests(context)
    assert [row["text"] for row in phone.received].count("The answer.") == 1


async def test_a_message_telegram_no_longer_keeps_is_still_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telegram forgets a Message once the Host has confirmed it."""

    root, phone = tmp_path / "instance", TelegramPhone()
    drive = Drive(root, tmp_path / "drive")
    confirmed = asyncio.Event()
    loop = asyncio.get_running_loop()
    armed = False

    def answer(request: VendorRequest) -> VendorReply:
        if armed and phone.is_told_of_arrival(request):
            drive.fail()
            loop.call_soon_threadsafe(confirmed.set)
        return phone.answer(request)

    with (
        ScriptedVendors(tmp_path / "vendors", {phone.host: answer}) as vendors,
        AgentScript() as script,
    ):
        await configure_local_provider(root, script.port, monkeypatch)
        vendors.route(monkeypatch)
        async with _host(root) as host:
            phone.belongs_to(host.person, str(host.context))
            await _connect(host, phone, script)
            before = await host.inputs()
            drive.attach(monkeypatch)
            phone.writes("Remember the milk")
            armed = True
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await confirmed.wait()
        drive.restore()

        async with _host(root) as host:
            assert await host.inputs() == before + 1
