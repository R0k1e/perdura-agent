"""A person connects Telegram or WeChat and does everything there from then on.

The Host, its sandbox and the vendor's own client run; the vendor answers at
its own address on this machine. The person sets the account up on the Plugins
page, writes on the phone and reads the Agent's answers there.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.damaged_rows import damaged_rows
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.person_at_the_host import AgentScript, Json, Person
from helpers.queued_inference import (
    configure_local_provider,
    input_text,
)
from helpers.scripted_chat_vendors import Phone, TelegramPhone, WeChatPhone
from helpers.scripted_vendors import ScriptedVendors
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import (
    HostOperation,
    HostOperationRequest,
)
from perdura.abi.plugin.gateway import IMIngressMechanism, gateway_profile_id
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.webhook import WebhookEndpointId, WebhookSecretRef
from perdura.infra.runtime.execution.run_owned_operations import RunOwnedOperations
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    EffectiveIMOperationPort,
)
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.transport.gateway.webhook.ingress import (
    ConfiguredWebhookIngressAuthenticator,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.rows import INPUT
from perdura.kernel.inbox.lost_input_notice import INPUT_UNREADABLE
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import ChangeAlwaysAllow
from perdura.kernel.instance.webhook_delivery_commands import WebhookAuthKind
from perdura.kernel.instance.webhooks import (
    RECEIVE_WEBHOOK_DELIVERY,
    REGISTER_WEBHOOK_ENDPOINT,
    ReceiveWebhookDelivery,
    RegisterWebhookEndpoint,
    WebhookEndpointConfig,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    SecretBindingId,
    SecretName,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_GREETING = "You can write to me here."

_WORK_IN_THE_CHAT = """from pathlib import Path

message = me.get(message_id)
page = await message.messages()
[mine] = [row for row in page["messages"] if row["message_id"] == message_id]
[file] = mine["attachments"]
Path("answer.txt").write_text(Path(file["path"]).read_text().upper())
await message.reply("Here it is.", files=["answer.txt"])
choice = await message.request_choice(
    "Which color?",
    options=[{"value": "red", "label": "Red"}, {"value": "blue", "label": "Blue"}],
)
await message.reply(f"Chosen: {choice['value']}")
sure = await message.request_confirmation("Go ahead?", body="The wall turns blue.")
await message.reply(f"Confirmed: {sure['confirmed']}")
for word in ("one", "two"):
    try:
        ran = await shell.external(["/bin/echo", word], justification=f"Say {word}.")
        await message.reply(f"It said {ran['stdout'].strip()}.")
    except (OperationFailed, PermissionError):
        await message.reply(f"I did not say {word}.")"""

_SAY_IT_TWICE = """message = me.get(message_id)
said = []
for _ in range(2):
    ran = await shell.external(["/bin/echo", "word"], justification="Say it.")
    said.append(ran["stdout"].strip())
await message.reply(f"It said {' '.join(said)}.")"""

_SAY_IT_TWICE_AT_ONCE = """import asyncio

message = me.get(message_id)
ran = await asyncio.gather(
    *(
        shell.external(["/bin/echo", "word"], justification="Say it.")
        for _ in range(2)
    )
)
await message.reply(f"It said {' '.join(end['stdout'].strip() for end in ran)}.")"""

_LONG_VALUE = "the-value-of-an-option-fills-the-button-42"

_CHOOSE_THERE = f"""message = me.get(message_id)
choice = await message.request_choice(
    "Which color?",
    options=[
        {{"value": "red", "label": "Red"}},
        {{"value": {_LONG_VALUE!r}, "label": "Blue"}},
    ],
)
await message.reply("Chosen: " + choice["value"])"""

_SAY_ONE = """message = me.get(message_id)
ran = await shell.external(["/bin/echo", "one"], justification="Say one.")"""

_SAY_TWO = """ran = await shell.external(["/bin/echo", "two"], justification="Say two.")
await message.reply(f"It said {ran['stdout'].strip()}.")"""

_SAY_TWO_THERE = """message = me.get(message_id)
ran = await shell.external(["/bin/echo", "two"], justification="Say two.")
await message.reply(f"It said {ran['stdout'].strip()}.")"""

_RUN_AND_ASK = """message = me.get(message_id)
ran = await shell.external(["/bin/echo", "one"], justification="Say one.")
await message.reply(f"It said {ran['stdout'].strip()}. Red or blue?")"""

_SEND_TOGETHER = """import asyncio

message = me.get(message_id)
sends = [
    message.reply(f"Line {number}", files=["absent.txt"] if number == 4 else None)
    for number in range(1, 8)
]
ends = await asyncio.gather(
    *sends, me.dashboard.send("Beside the chat"), return_exceptions=True
)
refused = [number for number, end in enumerate(ends, 1) if isinstance(end, Exception)]
await me.dashboard.send(f"Refused: {refused}")"""

_SEND_BOTH = """import asyncio

message = me.get(message_id)
await asyncio.gather(message.reply("Asks first"), message.reply("Goes ahead"))"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed program over one configured account; only the platform name and a fixed body are inserted.",
)
def _with_the_account(platform: str, body: str) -> str:
    return (
        "[profile] = [p for p in await comms.list_configured()"
        f" if p.platform == {platform!r}]\n{body}"
    )


_ACTIVATE = f"""[session] = await profile.sessions()
await profile.activate_for_context(chat_id=session.session_id, greeting={_GREETING!r})"""


@dataclass(frozen=True)
class _Chat:
    person: Person
    script: AgentScript
    vendors: ScriptedVendors
    context: str

    async def setup(
        self, platform: str, fields: Json, *, owner: Json | None = None
    ) -> Json:
        """Start the setup of an account on the Plugins page."""

        return await self.person.change(
            "POST",
            f"/ui-api/v1/plugins/{platform}/im/sessions",
            {
                "platform": platform,
                "name": "main",
                "owner": owner or {"scope": "context", "owner_id": self.context},
                "fields": fields,
            },
        )

    async def tests_account(self, platform: str, token: str) -> tuple[object, str]:
        """Test an account before it is saved: the verdict and its first words."""

        tested = await self.person.change(
            "POST",
            f"/ui-api/v1/plugins/{platform}/im/test",
            {
                "platform": platform,
                "name": "main",
                "enabled": True,
                "fields": {"token": token},
            },
        )
        return tested["ok"], str(tested["message"]).partition(";")[0]

    async def ask(self, text: str, program: str, *, background: bool = False) -> None:
        """Write to the Agent on the Dashboard; it answers with `program`."""

        self.script.when(text, program, background=background)
        await self.person.write(self.context, text)

    async def holds(self, text: str) -> None:
        """Wait until the Agent has this message among those it will read."""

        async def held() -> bool | None:
            state = await self.person.host.read(
                read_test_context_state, ContextId(self.context)
            )
            for item in state.inputs:
                posted = state.find_message(item.source_message_id)
                if (
                    posted is not None
                    and isinstance(posted.content, TextMessageContent)
                    and posted.content.text == text
                ):
                    return True
            return None

        await self.person.until(held, f"the message {text!r}", context=self.context)

    async def texts(self) -> list[str]:
        """The texts of this Agent's rows, in the order they were posted."""

        state = await self.person.host.read(
            read_test_context_state, ContextId(self.context)
        )
        return [
            message.content.text
            for message in state.messages
            if isinstance(message.content, TextMessageContent)
        ]

    async def posted(self, text: str) -> None:
        """Wait until the Agent has posted this message."""

        async def there() -> bool | None:
            return text in await self.texts() or None

        await self.person.until(there, f"the message {text!r}", context=self.context)

    async def read_what_came_first(self) -> None:
        async def read() -> bool | None:
            state = await self.person.host.read(
                read_test_context_state, ContextId(self.context)
            )
            waiting = {item.source_message_id for item in state.open_inputs}
            return (
                any(
                    isinstance(message.content, TextMessageContent)
                    and message.content.text == "Hello bot"
                    and message.message_id not in waiting
                    for message in state.messages
                )
                or None
            )

        await self.person.until(read, "the first message read", context=self.context)

    async def activate(self, platform: str, phone: Phone) -> None:
        """Let the Agent use the chat that wrote for good, and end that work."""

        await self.ask(f"Use my {platform}", _with_the_account(platform, _ACTIVATE))

        async def greeted() -> bool | None:
            for card in await self.person.cards(self.context):
                await self.person.approve(self.context, card, "always")
            return any(row["text"] == _GREETING for row in phone.received) or None

        await self.person.until(greeted, "the greeting", context=self.context)
        # What the person wrote first arrives after the greeting. Unread, it
        # would share the next work with the chat.
        await self.read_what_came_first()
        await self.person.rests(self.context)


async def _controls(chat: _Chat, action: str) -> None:
    now = await chat.person.view(f"/api/v1/contexts/{chat.context}/state")
    await chat.person.change(
        "POST",
        f"/api/v1/contexts/{chat.context}:{action}",
        {"expected_revision": now["control_revision"]},
    )


@asynccontextmanager
async def _chat(
    root: Path, monkeypatch: pytest.MonkeyPatch, phone: Phone
) -> AsyncIterator[_Chat]:
    store = root / "instance"
    with (
        ScriptedVendors(root / "vendors", {phone.host: phone.answer}) as vendors,
        AgentScript() as script,
    ):
        await configure_local_provider(store, script.port, monkeypatch)
        vendors.route(monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.personal()
            phone.belongs_to(person, context)
            yield _Chat(person, script, vendors, context)


async def test_a_telegram_chat_carries_files_questions_and_approvals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        assert await chat.tests_account("telegram", phone.token) == (
            True,
            "Telegram bot token valid (@perdura_test_bot)",
        )
        refused, reason = await chat.tests_account("telegram", "123456:wrong")
        assert not refused
        assert "Unauthorized" in reason
        connected = await chat.setup("telegram", {"token": phone.token})
        assert connected["state"] == "completed", connected
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)

        phone.refuse_next_send()
        chat.script.when("Shout this", _WORK_IN_THE_CHAT)
        phone.writes("Shout this", file=("notes.txt", b"three open points"))
        sent = await phone.reads(lambda item: "file" in item, "a file")
        carried = sent["file"]
        assert isinstance(carried, bytes)
        assert b"Here it is." in carried
        assert b"THREE OPEN POINTS" in carried

        phone.presses(await phone.reads_text("Which color?"), "Blue")
        await phone.reads_text("Chosen: blue")
        phone.presses(await phone.reads_text("Go ahead?\nThe wall turns blue."), "Yes")
        await phone.reads_text("Confirmed: True")

        first = await phone.reads_text("Say one.")
        assert "/bin/echo one" in str(first["text"])
        phone.presses(first, "Allow once")
        await phone.reads_text("It said one.")
        phone.presses(await phone.reads_text("Say two."), "Deny")
        await phone.reads_text("I did not say two.")

        assert not chat.vendors.refused


async def test_what_code_sends_together_arrives_in_the_order_of_its_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither a slower preparation nor a repeated attempt changes the order."""

    beside_is_posted = anyio.Event()
    prepare = RunOwnedOperations.prepare_host_operation

    async def first_call_slowest(
        self: RunOwnedOperations,
        operation: HostOperation,
        arguments: HostOperationRequest,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        text = str(isinstance(arguments, dict) and arguments.get("text"))
        effect = await prepare(self, operation, arguments, ctx)
        if text.startswith("Line "):
            # Another Channel does not wait for these sends.
            await beside_is_posted.wait()
            await anyio.sleep((7 - int(text.removeprefix("Line "))) * 0.1)
        return effect

    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        connected = await chat.setup("telegram", {"token": phone.token})
        assert connected["state"] == "completed", connected
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)
        monkeypatch.setattr(
            RunOwnedOperations, "prepare_host_operation", first_call_slowest
        )

        phone.refuse_next_send()
        chat.script.when("Count", _SEND_TOGETHER)
        phone.writes("Count")
        await chat.posted("Beside the chat")
        beside_is_posted.set()
        await phone.reads_text("Line 7")
        await chat.posted("Refused: [4]")

        lines = [f"Line {number}" for number in (1, 2, 3, 5, 6, 7)]
        assert [
            row["text"] for row in phone.received if "Line" in str(row["text"])
        ] == lines
        assert [text for text in await chat.texts() if text.startswith("Line")] == lines


async def test_a_send_that_waits_for_the_person_holds_back_no_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare = RunOwnedOperations.prepare_host_operation

    async def first_needs_the_person(
        self: RunOwnedOperations,
        operation: HostOperation,
        arguments: HostOperationRequest,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        effect = await prepare(self, operation, arguments, ctx)
        if not isinstance(arguments, dict) or arguments.get("text") != "Asks first":
            return effect
        assert isinstance(effect, PreparedEffect)
        outside = ExecutionEnvironmentPermissionObject(
            instance_id=ctx.instance_id,
            context_id=ContextId(str(ctx.context_id)),
            boundary=ExecutionEnvironmentBoundary.HOST,
            principal_identity="1000",
            argv=("/bin/echo", "first"),
            cwd="/",
        )
        return replace(
            effect,
            requirements=(
                *effect.requirements,
                PermissionRequirement(object=outside, level=PermissionLevel.READ_WRITE),
            ),
        )

    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        connected = await chat.setup("telegram", {"token": phone.token})
        assert connected["state"] == "completed", connected
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)

        # The first card of a chat adds its reader, which refuses a prepared send.
        chat.script.when(
            "Ask me", "await me.get(message_id).request_confirmation('Ready?')"
        )
        phone.writes("Ask me")
        phone.presses(await phone.reads_text("Ready?"), "Yes")
        await chat.person.rests(chat.context)
        monkeypatch.setattr(
            RunOwnedOperations, "prepare_host_operation", first_needs_the_person
        )
        chat.script.when("Send both", _SEND_BOTH)
        phone.writes("Send both")
        await phone.reads_text("Goes ahead")
        shown = [str(row["text"]) for row in phone.received]
        assert "Asks first" not in shown

        phone.presses(await phone.reads_text("/bin/echo first"), "Allow once")
        await phone.reads(lambda row: row["text"] == "Asks first", "the first send")


async def test_an_approval_that_dashboard_work_may_share_waits_on_the_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Agent reads the message together with the end of the Dashboard's work.

    People in the chat cannot answer for the Dashboard, so they are told where
    the approval waits.
    """

    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)

        # The Agent has been told that its code waits, and says nothing yet.
        chat.script.pause_after("Say one here")
        await chat.ask("Say one here", _SAY_ONE, background=True)
        [card] = await chat.person.asked(chat.context)

        async def told() -> bool | None:
            # Only a request made after the program ran shows the program.
            return (
                any(
                    'justification="Say one."' in str(payload).replace("\\", "")
                    for payload in chat.script.received_payloads
                )
                or None
            )

        await chat.person.until(told, "the request after the program")
        await chat.person.approve(chat.context, card)

        async def ended() -> bool | None:
            runs = await chat.person.code_runs(chat.context)
            return all(run["status"] == "succeeded" for run in runs) or None

        await chat.person.until(ended, "the end of that work", context=chat.context)
        chat.script.when("Say it there", _SAY_TWO_THERE)
        phone.writes("Say it there")
        await chat.holds("Say it there")
        chat.script.go_on()
        notice = await phone.reads_text("Review this request on its Dashboard card")
        assert "reply_markup" not in notice
        assert "/bin/echo" not in str(notice["text"])
        [card] = await chat.person.asked(chat.context)
        assert str(card["message_id"]) in str(notice["text"])
        assert not [row for row in phone.received if "reply_markup" in row]
        await chat.person.approve(chat.context, card)
        await phone.reads_text("It said two.")


async def test_every_approval_of_one_request_reaches_the_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Agent goes on with what its code brought back and asks once more."""

    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)

        chat.script.when("Say both", _SAY_ONE, background=True)
        chat.script.when("code_run_settled", _SAY_TWO)
        phone.writes("Say both")
        card = await phone.reads_text("Say one.")
        # The inference ends while its code waits for the person.
        await chat.person.rests(chat.context)
        phone.presses(card, "Allow once")
        phone.presses(await phone.reads_text("Say two."), "Allow once")
        await phone.reads_text("It said two.")


async def test_an_approval_goes_to_its_chat_while_the_account_reconnects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send itself decides whether the account can be used, and says if not."""

    def reconnecting(_self: object, **_account: object) -> None:
        raise PermissionError("The exact connected IM account identity is unavailable")

    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)

        monkeypatch.setattr(
            EffectiveIMOperationPort,
            "bound_account_permission_identity",
            reconnecting,
        )
        chat.script.when("Say one", _SAY_ONE)
        phone.writes("Say one")
        phone.presses(await phone.reads_text("Say one."), "Allow once")
        await chat.person.rests(chat.context)


async def test_an_answer_for_good_in_the_chat_is_asked_for_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when the entry takes long to reach Settings."""

    save = InstanceLifecycle.submit_instance

    async def save_late(self: InstanceLifecycle, command: Command) -> AppendReceipt:
        if isinstance(command.data, ChangeAlwaysAllow):
            await anyio.sleep(1)
        return await save(self, command)

    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)

        monkeypatch.setattr(InstanceLifecycle, "submit_instance", save_late)
        chat.script.when("Say it twice", _SAY_IT_TWICE)
        phone.writes("Say it twice")
        phone.presses(await phone.reads_text("Say it."), "Always allow")
        await phone.reads_text("It said word word.")
        asked = [row for row in phone.received if "reply_markup" in row]
        assert len(asked) == 1, asked
        assert not chat.vendors.refused


@pytest.mark.parametrize(
    ("program", "card", "button", "answer"),
    [
        (_SAY_IT_TWICE, "Say it.", "Always allow", "It said word word."),
        (_CHOOSE_THERE, "Which color?", "Blue", f"Chosen: {_LONG_VALUE}"),
    ],
    ids=["always-allow", "a-choice"],
)
async def test_a_press_before_its_card_is_recorded_is_taken(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    program: str,
    card: str,
    button: str,
    answer: str,
) -> None:
    """Telegram shows a card before it tells the Host that it is there."""

    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)
        chat.script.when("Go on", program)
        with phone.withholding_receipts():
            phone.writes("Go on")
            phone.presses(await phone.reads_text(card), button)
            await phone.handed_over()
        await phone.reads_text(answer)
        assert len([row for row in phone.received if "reply_markup" in row]) == 1


async def test_a_reply_to_a_message_still_being_sent_keeps_what_it_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)
        chat.script.when("Say one", 'await me.get(message_id).reply("One.")')
        with phone.withholding_receipts():
            phone.writes("Say one")
            phone.writes("I mean this one", answers=await phone.reads_text("One."))
            phone.writes("And this comes after it")
            # Nothing on this connection waits for the send.
            await phone.handed_over()
            assert "I mean this one" not in await chat.texts()
        await chat.posted("And this comes after it")
        texts = await chat.texts()
        assert texts.index("I mean this one") < texts.index("And this comes after it")
        state = await chat.person.host.read(
            read_test_context_state, ContextId(chat.context)
        )
        ids = {
            message.content.text: message
            for message in state.messages
            if isinstance(message.content, TextMessageContent)
        }
        assert ids["I mean this one"].reply_to == ids["One."].message_id


def _host_until_told_to_die(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        async with open_lane_host(root):
            while not Path(cut).exists():
                await anyio.sleep(0.05)
            hold_host_at_cut(connection, b"")

    anyio.run(run)


async def test_one_answer_for_good_also_ends_the_wait_of_a_call_that_asks_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two calls wait with a card each when the entry reaches Settings."""

    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)
        chat.script.when("Say it twice", _SAY_IT_TWICE_AT_ONCE)
        phone.writes("Say it twice")

        async def both() -> list[Json] | None:
            cards = await chat.person.cards(chat.context)
            return cards if len(cards) == 2 else None

        await chat.person.until(both, "a card of each call", context=chat.context)
        phone.presses(await phone.reads_text("Say it."), "Always allow")
        await phone.reads_text("It said word word.")


@pytest.mark.parametrize("answers", ["a button", "a reply"])
async def test_an_answer_to_a_message_whose_receipt_died_with_the_host_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: str
) -> None:
    """Telegram showed the message, and the Host died before it recorded that."""

    phone = TelegramPhone()
    store = tmp_path / "instance"
    die = tmp_path / "die"
    with (
        ScriptedVendors(tmp_path / "vendors", {phone.host: phone.answer}) as vendors,
        AgentScript() as script,
    ):
        await configure_local_provider(store, script.port, monkeypatch)
        vendors.route(monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.personal()
            phone.belongs_to(person, context)
            chat = _Chat(person, script, vendors, context)
            await chat.setup("telegram", {"token": phone.token})
            phone.writes("Hello bot")
            await chat.activate("telegram", phone)
        script.when("Go on", _SAY_IT_TWICE)
        script.when("Say one", 'await me.get(message_id).reply("One.")')
        said, shown = (
            ("Go on", "Say it.") if answers == "a button" else ("Say one", "One.")
        )

        async def there() -> Json | None:
            return next(
                (row for row in phone.received if shown in str(row["text"])), None
            )

        with phone.withholding_receipts():
            async with anyio.create_task_group() as killing:
                killing.start_soon(
                    kill_host_at_cut, _host_until_told_to_die, store, str(die)
                )
                phone.writes(said)
                message = await person.until(there, "the message on the phone")
                if answers == "a reply":
                    phone.writes("I mean this one", answers=message)
                    await phone.handed_over()
                die.touch()
        if answers == "a button":
            phone.presses(message, "Always allow")
        async with open_lane_host(store) as host:
            person = Person(host)
            phone.belongs_to(person, context)
            if answers == "a button":
                # The code ended with its Host; the call it had asked for ran.
                async def ran() -> bool | None:
                    return (
                        any(
                            _allowed_command_ran(run)
                            for run in await person.code_runs(context)
                        )
                        or None
                    )

                await person.until(ran, "the allowed command to run")
                assert not [
                    row for row in phone.received if "not taken" in str(row["text"])
                ]
            else:
                chat = _Chat(person, script, vendors, context)
                await chat.posted("I mean this one")
                assert (await chat.texts()).count("I mean this one") == 1


def _allowed_command_ran(run: Json) -> bool:
    calls = run["calls"]
    assert isinstance(calls, list), run
    return any(call[:2] == ("shell.external", "succeeded") for call in calls)


def _with_a_button(card: Json, label: str, callback_data: str) -> Json:
    button = {"text": label, "callback_data": callback_data}
    return {**card, "reply_markup": {"inline_keyboard": [[button]]}}


async def test_a_press_that_has_no_effect_is_answered_in_the_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)
        chat.script.when("Go on", _CHOOSE_THERE)
        phone.writes("Go on")
        card = await phone.reads_text("Which color?")
        # A card of an earlier release names only the value it answers with.
        phone.presses(_with_a_button(card, "Red", "choice|cmVk"), "Red")
        await phone.reads_text("Chosen: red")

        # The chat is told once, however often the answered card is pressed.
        for _ in range(3):
            phone.presses(card, "Blue")
        await phone.reads_text("This request already has an answer.")
        phone.presses(_with_a_button(card, "Red", "option|0|m_forged"), "Red")
        told = await phone.reads_text("this card is no longer in use")
        assert "color" not in str(told["text"])
        await phone.handed_over()
        await chat.person.rests(chat.context)
        assert len([row for row in phone.received if "answer" in str(row["text"])]) == 2


async def test_the_agent_reads_that_a_message_of_the_chat_was_lost_and_can_say_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the Agent can tell a person in a chat app that their message was lost."""

    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)
        await _controls(chat, "pause")
        phone.writes("The lost one")
        await chat.holds("The lost one")
        state = await chat.person.host.read(
            read_test_context_state, ContextId(chat.context)
        )
        (lost,) = state.open_inputs
        key = str(lost.message_id)
        chat.script.when(
            INPUT_UNREADABLE,
            f"await me.get({key!r}).reply('Please write that again.')",
        )
        async with damaged_rows(
            tmp_path / "instance", chat.context, INPUT.name, keys=(key,)
        ):
            await _controls(chat, "resume")
            await phone.reads_text("Please write that again.")
            asked = chat.script.asked()
            assert f"message {key} of channel {lost.channel_id} cannot be read" in asked
            await chat.person.rests(chat.context)
        assert not [
            row
            for row in phone.received
            if "cannot be read" in str(row["text"]) or "damaged" in str(row["text"])
        ]


async def test_a_wechat_chat_carries_questions_and_keeps_its_reply_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = WeChatPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        person = chat.person
        started = await chat.setup("weixin", {})
        path = f"/ui-api/v1/plugins/weixin/im/sessions/{started['session_id']}"

        async def reaches(state: str) -> Json:
            async def read() -> Json | None:
                view = await person.view(path)
                return view if view["state"] == state else None

            return await person.until(read, f"the sign-in to be {state}")

        phone.lets_expire(str((await reaches("waiting_for_scan"))["qr_content"]))
        await reaches("expired")
        await person.change("POST", f"{path}/refresh")
        phone.scans(str((await reaches("waiting_for_scan"))["qr_content"]))
        await reaches("completed")
        phone.writes("Hello bot")
        await chat.activate("weixin", phone)

        # WeChat has no buttons: the chat names the request, the person
        # answers it on the Dashboard and the work goes on in the chat.
        chat.script.when("Paint the wall", _RUN_AND_ASK)
        token = phone.writes("Paint the wall")
        [card] = await person.asked(chat.context)
        await phone.reads(
            lambda item: "/bin/echo one" in str(item["text"]), "the command"
        )
        await person.approve(chat.context, card)
        question = await phone.reads_text("It said one. Red or blue?")
        assert question["context_token"] == token

        chat.script.when(
            "Make it blue", "await me.get(message_id).reply('Painting it blue.')"
        )
        token = phone.writes("Make it blue")
        answer = await phone.reads_text("Painting it blue.")
        assert answer["context_token"] == token
        assert not phone.unauthorized
        assert not chat.vendors.refused


async def test_the_agent_leaves_a_telegram_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)
        await chat.ask(
            "Leave this chat",
            _with_the_account(
                "telegram",
                """[session] = await profile.sessions()
left = await session.detach()
[session] = await profile.sessions()
await me.dashboard.send(f"Left: {left['attached']}, {session.status}")""",
            ),
        )
        left = await chat.person.told(chat.context, "Left: ")
        assert left == "Left: False, discovered"


async def _comes_by_webhook(host: LaneHost, update: Json) -> None:
    """Commit one delivery of the live Telegram account, as its endpoint does."""

    entry = host_server_state(host.app).webhook_authenticator
    assert isinstance(entry, ConfiguredWebhookIngressAuthenticator)
    assert entry.im_accounts is not None
    owner = IMProfileOwner.instance()
    profile_id = gateway_profile_id(owner, "telegram", "main")
    identity = entry.im_accounts.bound_account_permission_identity(
        profile_id=profile_id, owner=owner
    )
    secret = SecretBindingMetadata(
        name=SecretName("TELEGRAM_WEBHOOK"),
        owner=owner,
        binding_identity=SecretBindingId("scripted-binding"),
    )
    config = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("telegram-updates"),
        provider="telegram",
        public_base_url="https://perdura.test",
        enabled_mechanisms=(IMIngressMechanism.WEBHOOK,),
        auth_kind=WebhookAuthKind.TELEGRAM_CREDENTIAL,
        credential_ref=WebhookSecretRef(str(secret.name)),
        credential_binding=secret,
        profile_id=profile_id,
        im_account=MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=owner,
            platform="telegram",
            profile_name="main",
            account_identity=identity.principal,
            service_identity=identity.service,
        ),
    )
    now = OccurredAt(time.time())
    await entry.runtime.submit_instance(
        Command(
            command_id=CommandId("register-telegram-updates"),
            name=REGISTER_WEBHOOK_ENDPOINT,
            data=RegisterWebhookEndpoint(
                config=config,
                message_id=MessageId("telegram-updates-registered"),
                occurred_at=now,
            ),
        )
    )
    source = entry.snapshot_im_source(config).unwrap()
    await entry.runtime.submit_instance(
        Command(
            command_id=CommandId("receive-telegram-update"),
            name=RECEIVE_WEBHOOK_DELIVERY,
            data=ReceiveWebhookDelivery(
                endpoint_id=config.endpoint_id,
                delivery_id=None,
                event_name="callback_query",
                payload=update,
                headers=(),
                im_source=source,
                message_id=MessageId("telegram-update-received"),
                occurred_at=now,
            ),
        )
    )


async def test_a_refused_press_that_came_by_webhook_is_told_in_the_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup(
            "telegram",
            {"token": phone.token},
            owner=IMProfileOwner.instance().model_dump(mode="json"),
        )
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)
        host = chat.person.host
        await host.on_loop(
            _comes_by_webhook,
            host,
            {
                "callback_query": {
                    "id": "press-by-webhook",
                    "from": {"id": int(phone.chat_id), "first_name": "Ada"},
                    "message": {
                        "message_id": 7,
                        "chat": {"id": int(phone.chat_id), "type": "private"},
                    },
                    "data": "option|0|m_forged",
                }
            },
        )
        await phone.reads_text("this card is no longer in use")


async def test_telegram_task_survives_maintenance_midway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = TelegramPhone()
    async with _chat(tmp_path, monkeypatch, phone) as chat:
        await chat.setup("telegram", {"token": phone.token})
        phone.writes("Hello bot")
        await chat.activate("telegram", phone)
        await chat.person.change(
            "PATCH",
            "/ui-api/v1/settings/instance",
            {"execution": {"observation_window_ceiling": 10}},
        )
        task = "Inspect the red tiles"
        for i in range(11):
            chat.script.when(task, f"print({i})")
        phone.writes(task)

        async def continued():
            return next(
                (
                    payload
                    for payload in chat.script.received_payloads
                    if "You were working on" in input_text(payload)
                ),
                None,
            )

        payload = await chat.person.until(
            continued, "work to continue", context=chat.context
        )
        assert str(payload["messages"]).count(task) == 1
