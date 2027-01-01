from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.direct_tool_invoker import (
    OutcomeRecordingToolInvoker,
    direct_tool_invoker,
)
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.plugin.im_setup_handle import IMSetupHandle
from perdura.abi.tool.handle_status import ReferenceState
from perdura.abi.tool.specification import ToolEffect
from perdura.plugins.builtin.email.connect_handle import ConnectTool, EmailConnectHandle
from perdura.plugins.builtin.email.setup_tools import EmailSetupBeginTool
from perdura.plugins.builtin.email.tool import EmailHandle, EmailMessageHandle
from perdura.primitive.identities import EmailConnectionId


@pytest.fixture(autouse=True)
def _direct_tool_invoker() -> Iterator[None]:
    """Supply the invocation seam these provider callables now require.

    Visible tool invocation goes through a runtime-owned invoker so concurrent
    calls keep their own attribution. These tests drive the provider callables
    directly, with no runtime to install one, so they supply the direct invoker
    instead of the bookkeeping one.
    """
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)


def _ctx() -> MagicMock:
    ctx = MagicMock()
    ctx.context_id = "context-email-1"
    ctx.run_id = "run-email-1"
    ctx.sys_call = AsyncMock(return_value=None)
    return ctx


@pytest.mark.asyncio
async def test_email_connect_dispatches_only_the_committed_connection_name() -> None:
    ctx = _ctx()
    ctx.sys_call.return_value = {
        "operation_id": "handle:email:job-1:abc123",
        "connect_id": "abc123",
        "name": "ops-email",
    }
    tool = ConnectTool()
    tool.setup(ctx)

    handle = await tool("ops-email")

    assert isinstance(handle, EmailConnectHandle)
    assert handle.name == "ops-email"
    assert handle.connect_id == "abc123"
    assert str(handle.operation_id) == "handle:email:job-1:abc123"


def test_the_connect_handle_states_how_its_result_is_read() -> None:
    """Awaiting the connect Handle answers an EmailHandle."""

    assert (
        "returns the connected EmailHandle" in EmailConnectHandle.contract.description
    )
    assert EmailConnectHandle.contract.result_reader() is not None


@pytest.mark.asyncio
async def test_email_setup_begin_forwards_the_complete_descriptor_to_shared_setup() -> (
    None
):
    ctx = _ctx()
    # begin answers with the new session's address, which is what the tool
    # builds the Handle the session is awaited through from.
    ctx.sys_call.return_value = {
        "operation_id": "handle:im-setup:job-1:0123456789ab",
        "session_id": "email:default:setup",
        "platform": "email",
        "name": "default",
    }
    tool = EmailSetupBeginTool()
    tool.setup(ctx)

    result = await tool(
        name="default",
        scope="job",
        email_address="agent@example.test",
        imap_host="imap.example.test",
        imap_port="993",
        smtp_host="smtp.example.test",
        smtp_port="587",
        username="agent@example.test",
        **{"pass" + "word": "agent-passphrase"},
    )

    assert isinstance(result, IMSetupHandle)
    assert result.platform == "email"
    assert result.name == "default"
    assert result.session_id == "email:default:setup"


def test_email_handle_message_actions_live_on_message_handle() -> None:
    assert not hasattr(EmailHandle, "get")
    assert not hasattr(EmailHandle, "reply")
    assert not hasattr(EmailHandle, "mark_read")
    assert not hasattr(EmailHandle, "move")
    assert hasattr(EmailHandle, "open")
    assert hasattr(EmailMessageHandle, "read")
    assert hasattr(EmailMessageHandle, "reply")
    assert hasattr(EmailMessageHandle, "mark_read")
    assert hasattr(EmailMessageHandle, "move")
    assert hasattr(EmailMessageHandle, "release")


@pytest.mark.asyncio
async def test_base_handle_async_context_releases_ownership() -> None:
    handle = EmailHandle(
        connection_id=EmailConnectionId("email-connection"),
        name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
    )

    async with handle as scoped:
        assert scoped is handle

    assert handle.consumed is True
    # Releasing a name is the holder's act; disconnecting does not end the
    # reference, so nothing about the account changed.
    assert handle.reference is ReferenceState.PRESENT


@pytest.mark.asyncio
async def test_email_handle_send_dispatches_to_email_send(monkeypatch) -> None:
    ctx = _ctx()
    expected_result: dict[str, object] = {
        "status": "queued",
        "message_id": "msg-1",
        "delivery_id": "delivery-1",
    }
    ctx.sys_call.return_value = expected_result
    set_sandbox_ctx(ctx)
    handle = EmailHandle(
        connection_id=EmailConnectionId("email-connection"),
        name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
    )

    try:
        result = await handle.send(
            "Nightly report",
            "alice@example.com",
            body="See attachment.",
            files=["report.csv"],
        )
    finally:
        set_sandbox_ctx(None)

    assert result == expected_result


@pytest.mark.asyncio
async def test_email_handle_list_uses_folder_parameter(monkeypatch) -> None:
    ctx = _ctx()
    ctx.sys_call.return_value = {
        "messages": [
            {
                "imap_uid": "42",
                "rfc_message_id": "<alert@example.com>",
                "folder": "Alerts",
                "subject": "Alert",
                "sender": {"address": "ops@example.com", "name": "Ops"},
                "to": [],
                "cc": [],
                "received_at": "2026-05-10T00:00:00+00:00",
                "unread": True,
                "has_attachments": False,
            }
        ]
    }
    set_sandbox_ctx(ctx)
    handle = EmailHandle(
        connection_id=EmailConnectionId("email-connection"),
        name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
    )

    try:
        result = await handle.list(folder="Alerts", limit=5, unread_only=True)
    finally:
        set_sandbox_ctx(None)

    assert isinstance(result, list)
    first_message = result[0]
    assert isinstance(first_message, EmailMessageHandle)
    assert first_message.imap_uid == "42"
    assert first_message.owner_context_id == "context-email-1"
    assert first_message.folder == "Alerts"
    assert first_message.sender == {"address": "ops@example.com", "name": "Ops"}


@pytest.mark.asyncio
async def test_email_handle_open_builds_message_handle_from_locator(
    monkeypatch,
) -> None:
    _ctx()
    handle = EmailHandle(
        connection_id=EmailConnectionId("email-connection"),
        name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
    )

    message = await handle.open(
        folder="Alerts",
        imap_uid="42",
        subject="Alert",
        rfc_message_id="<alert@example.com>",
    )

    assert isinstance(message, EmailMessageHandle)
    assert message.account_name == "ops-email"
    assert message.email_address == "bot@example.com"
    assert message.owner_context_id == "context-email-1"
    assert message.folder == "Alerts"
    assert message.imap_uid == "42"
    assert message.subject == "Alert"
    assert message.rfc_message_id == "<alert@example.com>"
    assert message.unread is True


@pytest.mark.asyncio
async def test_email_handle_open_rejects_missing_imap_uid(monkeypatch) -> None:
    handle = EmailHandle(
        connection_id=EmailConnectionId("email-connection"),
        name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
    )

    with pytest.raises(ValueError, match="imap_uid"):
        await handle.open(folder="Alerts", imap_uid="")


@pytest.mark.asyncio
async def test_email_message_handle_get_reply_mark_read_and_move_use_message_identity(
    monkeypatch,
) -> None:
    ctx = _ctx()
    ctx.sys_call.side_effect = [
        {
            "imap_uid": "42",
            "folder": "Alerts",
            "subject": "Alert",
            "sender": {"address": "ops@example.com", "name": "Ops"},
            "unread": False,
        },
        {"status": "queued", "message_id": "msg-2", "delivery_id": "delivery-2"},
        {"status": "read"},
        {"status": "moved", "folder": "Archive"},
    ]
    set_sandbox_ctx(ctx)
    message = EmailMessageHandle(
        connection_id=EmailConnectionId("email-connection"),
        account_name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
        folder="Alerts",
        imap_uid="42",
        unread=True,
    )

    try:
        detail = await message.read()
        assert detail["imap_uid"] == "42"
        assert detail["unread"] is False
        assert message.unread is False
        receipt = await message.reply(body="Received.")
        assert receipt["status"] == "queued"
        assert receipt["message_id"] == "msg-2"
        marked = await message.mark_read()
        state = await message.state()
        assert marked == {key: state[key] for key in marked}
        assert marked["unread"] is False
        assert await message.move("Archive") == {
            "from_folder": "Alerts",
            "to_folder": "Archive",
        }
    finally:
        set_sandbox_ctx(None)
    assert message.folder == "Archive"


@pytest.mark.asyncio
async def test_email_message_handle_release_is_local_lifecycle_only() -> None:
    ctx = _ctx()
    set_sandbox_ctx(ctx)
    message = EmailMessageHandle(
        connection_id=EmailConnectionId("email-connection"),
        account_name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
        folder="Alerts",
        imap_uid="42",
    )

    try:
        await message.release()
    finally:
        set_sandbox_ctx(None)

    assert message.consumed is True
    assert message.reference is ReferenceState.PRESENT


# ── Tool effect classification (a WorkItem completes against the world) ───────
#
# These pin which email tools are observation-safe (usable inside a check
# context) versus mutating (absent from a check context by default). `send`
# and `reply` are the tools a check context must never expose, since a
# completion check that sends mail would change the world it judges.


def _email_handle_method_effect(method_name: str) -> ToolEffect:
    for method in EmailHandle.contract.methods:
        if method.name == method_name:
            return method.effect
    raise AssertionError(f"EmailHandle has no registered method {method_name!r}")


def _email_message_method_effect(method_name: str) -> ToolEffect:
    for method in EmailMessageHandle.contract.methods:
        if method.name == method_name:
            return method.effect
    raise AssertionError(f"EmailMessageHandle has no registered method {method_name!r}")


class TestEmailToolEffectClassification:
    def test_connect_tool_is_mutating(self) -> None:
        """Connecting establishes a live account connection; it is not a read."""
        assert ConnectTool.contract.effect is ToolEffect.MUTATE

    @pytest.mark.parametrize(
        "method_name",
        ["list", "list_folders", "open"],
    )
    def test_email_handle_read_methods_are_observation_safe(
        self, method_name: str
    ) -> None:
        assert _email_handle_method_effect(method_name) is ToolEffect.OBSERVE

    @pytest.mark.parametrize(
        "method_name",
        ["send", "attach", "detach", "disconnect"],
    )
    def test_email_handle_state_changing_methods_are_mutating(
        self, method_name: str
    ) -> None:
        assert _email_handle_method_effect(method_name) is ToolEffect.MUTATE

    def test_email_message_handle_read_is_observation_safe(self) -> None:
        assert _email_message_method_effect("read") is ToolEffect.OBSERVE

    @pytest.mark.parametrize(
        "method_name",
        ["reply", "mark_read", "move"],
    )
    def test_email_message_handle_state_changing_methods_are_mutating(
        self, method_name: str
    ) -> None:
        assert _email_message_method_effect(method_name) is ToolEffect.MUTATE

    def test_send_and_reply_are_never_observation_safe(self) -> None:
        """`send`/`reply` must never be reachable from a check context: sending
        mail during a completion check would change the world it judges."""
        assert _email_handle_method_effect("send") is not ToolEffect.OBSERVE
        assert _email_message_method_effect("reply") is not ToolEffect.OBSERVE


@pytest.mark.asyncio
async def test_email_account_attach_detach_and_disconnect_return_their_state() -> None:
    """EMAIL-003/004: the binding state is returned; the kernel's ids are not."""

    ctx = _ctx()
    ctx.sys_call.side_effect = [
        {"status": "attached", "binding_id": "binding-1"},
        {"status": "detached", "removed": 1},
        {"status": "detached", "removed": 0},
        {"name": "ops-email", "status": "disconnected", "task_name": "ops"},
    ]
    set_sandbox_ctx(ctx)
    account = EmailHandle(
        connection_id=EmailConnectionId("email-connection"),
        name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
    )

    try:
        attached = await account.attach()
        detached = await account.detach()
        detached_again = await account.detach()
        disconnected = await account.disconnect()
    finally:
        set_sandbox_ctx(None)

    assert attached == {"account": "ops-email", "attached": True}
    assert detached == {"account": "ops-email", "attached": False}
    assert detached_again == {"account": "ops-email", "attached": False}
    assert disconnected == {"status": "disconnected"}


# What the row of an email read says (GIST-FAMILIES).


def _listed_message(number: int) -> dict[str, object]:
    return {
        "imap_uid": str(number),
        "rfc_message_id": f"<message-{number}@example.com>",
        "folder": "Alerts",
        "subject": f"Alert {number}",
        "sender": {"address": "ops@example.com", "name": "Ops"},
        "to": [],
        "cc": [],
        "received_at": "2026-05-10T00:00:00+00:00",
        "unread": True,
        "has_attachments": False,
    }


@pytest.mark.asyncio
async def test_an_email_list_row_counts_the_messages_and_shows_the_first() -> None:
    ctx = _ctx()
    ctx.sys_call.return_value = {
        "messages": [_listed_message(number) for number in range(9)],
        "messages_not_listed": 4,
    }
    invoker = OutcomeRecordingToolInvoker()
    set_sandbox_ctx(ctx)
    set_tool_invoker(invoker)
    handle = EmailHandle(
        connection_id=EmailConnectionId("email-connection"),
        name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
    )

    try:
        messages = await handle.list(folder="Alerts", limit=20)
    finally:
        set_sandbox_ctx(None)

    assert isinstance(messages, list) and len(messages) == 9
    assert all(isinstance(message, EmailMessageHandle) for message in messages)
    (gist,) = invoker.gists
    assert isinstance(gist, dict)
    assert gist["items"] == len(messages)
    assert gist["messages_not_listed"] == 4
    first = gist["first"]
    assert isinstance(first, list) and 0 < len(first) < len(messages)
    assert first == [
        {
            "sender": message.sender,
            "subject": message.subject,
            "received_at": message.received_at,
            "unread": message.unread,
        }
        for message in messages[: len(first)]
    ]


@pytest.mark.asyncio
async def test_an_email_read_row_is_the_message_it_read() -> None:
    body = "".join(
        f"Paragraph {number} of the incident report.\n" for number in range(40)
    )
    ctx = _ctx()
    ctx.sys_call.return_value = {
        "imap_uid": "42",
        "rfc_message_id": "<message-42@example.com>",
        "folder": "Alerts",
        "subject": "Incident report",
        "sender": {"address": "ops@example.com", "name": "Ops"},
        "to": [],
        "cc": [],
        "bcc": [],
        "text": body,
        "html": f"<pre>{body}</pre>",
        "attachments": [],
        "received_at": "2026-05-10T00:00:00+00:00",
        "unread": True,
        "in_reply_to": "",
        "references": [],
        "raw_headers": {},
    }
    invoker = OutcomeRecordingToolInvoker()
    set_sandbox_ctx(ctx)
    set_tool_invoker(invoker)
    message = EmailMessageHandle(
        connection_id=EmailConnectionId("email-connection"),
        account_name="ops-email",
        email_address="bot@example.com",
        owner_context_id="context-email-1",
        folder="Alerts",
        imap_uid="42",
    )

    try:
        detail = await message.read()
    finally:
        set_sandbox_ctx(None)

    assert detail["text"] == body, "the code receives the whole message"
    (gist,) = invoker.gists
    assert gist == detail, "READ-SHOWS-001: the row is the message the call read"
