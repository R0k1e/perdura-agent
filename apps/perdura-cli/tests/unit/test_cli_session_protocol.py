"""Context session routing, authoritative state reads and transport cleanup."""

from __future__ import annotations

import json
import signal
from types import SimpleNamespace

import anyio
import perdura.cli.commands.session as session_commands
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.cli.session_adapter import run_session_adapter
from perdura.cli.session_client import SessionClient
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.contracts.public.channels.commands import MessageReceipt
from perdura.contracts.public.channels.views import ChannelEvent
from perdura.contracts.public.context_completion import (
    ContextCompletionView,
    ContextStop,
)
from perdura.contracts.public.context_creation import ContextCreated
from perdura.primitive.identities import ChannelId, ContextId, LogPosition
from perdura.sdk.errors import (
    RemoteProblem,
    RemoteProblemKind,
    UnavailableTransportFailure,
)
from returns.result import Failure, Success


def _line(kind, context_id="ctx-1", **fields):
    return json.dumps(
        {"kind": kind, "request_id": kind, "context_id": context_id, **fields}
    )


def _start(index=1, **spec):
    return json.dumps(
        {
            "kind": "session.start",
            "request_id": f"start-{index}",
            "task": "Complete the benchmark",
            "spec": {"model_id": "test-model", "mcp_servers": [], **spec},
        }
    )


def _completion(context_id="ctx-1", stop=ContextStop.COMPLETED):
    return ContextCompletionView(context_id=ContextId(context_id), stop=stop)


class _Contexts:
    def __init__(self):
        self.started = anyio.Event()
        self.completion_requested = anyio.Event()
        self.release_completion = None
        (
            self.profiles,
            self.specs,
            self.cancelled,
            self.completion_calls,
            self.attach_calls,
        ) = [], [], [], [], []
        self.count = 0
        self.conflict_first = self.cancel_failure = False

    async def start(self, task, spec, *, im_profile=None, idempotency_key):
        self.count += 1
        self.specs.append(spec)
        self.profiles.append(im_profile)
        self.started.set()
        return Success(
            ContextCreated(
                context_id=f"ctx-{self.count}",
                channel_id="channel-1",
                message_cursor="ml1.MA",
            )
        )

    async def attach(self, context_id):
        self.attach_calls.append(context_id)
        if context_id == "ctx-missing":
            return Failure(
                RemoteProblem(
                    code=RemoteProblemKind.NOT_FOUND,
                    message="Context unavailable",
                    request_id="attach-missing",
                )
            )
        return Success(
            ContextCreated(
                context_id=context_id, channel_id="channel-1", message_cursor="ml1.MA"
            )
        )

    async def completion(self, context_id, *, wait, until_question, message_id):
        assert wait
        self.completion_calls.append(context_id)
        self.completion_requested.set()
        if self.conflict_first and len(self.completion_calls) == 1:
            return Failure(
                RemoteProblem(
                    code=RemoteProblemKind.CONFLICT,
                    message="State unavailable",
                    request_id="state-conflict",
                )
            )
        if self.release_completion is not None:
            await self.release_completion.wait()
        return Success(
            _completion(
                context_id,
                ContextStop.CANCELLED
                if context_id in self.cancelled
                else ContextStop.COMPLETED,
            )
        )

    async def cancel(self, context_id, *, idempotency_key):
        self.cancelled.append(context_id)
        if self.cancel_failure:
            return Failure(
                UnavailableTransportFailure(
                    message="Cancellation unavailable", request_id="cancel-unavailable"
                )
            )
        return Success(object())


class _Channels:
    def __init__(self):
        self.opened, self.all_opened = anyio.Event(), anyio.Event()
        self.sent, self.cursors = [], []
        self.failure = None
        self.close_count = 0

    async def send_message(self, context_id, channel_id, message, *, idempotency_key):
        self.sent.append((context_id, channel_id, message))
        return Success(MessageReceipt(message_id=f"message-{context_id}"))

    async def open_stream(self, context_id, channel_id, *, after_cursor):
        self.cursors.append(after_cursor)
        self.opened.set()
        if len(self.cursors) == 2:
            self.all_opened.set()
        if self.failure == "open":
            return Failure(
                UnavailableTransportFailure(
                    message="Stream unavailable", request_id="stream-unavailable"
                )
            )

        async def events():
            try:
                if self.failure == "all":
                    await self.all_opened.wait()
                    if context_id == "ctx-1":
                        return
                if self.failure == "raise":
                    raise ValueError("unexpected field phase_ix")
                yield ChannelEvent.model_validate(
                    {
                        "kind": "message",
                        "cursor": "ml1.MQ",
                        "data": {
                            "message_id": "message-agent",
                            "channel": channel_id,
                            "meta": {
                                "name": "communication.message_posted",
                                "origin": None,
                                "sender_endpoint_id": "context:ctx-1",
                                "sender_name": "Agent",
                                "sender_is_user": False,
                                "sender_identity": {
                                    "endpoint_id": "context:ctx-1",
                                    "endpoint_kind": "context",
                                    "display_name": "Agent",
                                    "avatar_label": "AG",
                                },
                            },
                            "data": {"kind": "text", "text": "ready"},
                            "created_at": 1,
                        },
                    }
                )
                await anyio.sleep_forever()
            finally:
                self.close_count += 1

        return Success(events())


@pytest.fixture
def client():
    contexts, channels = _Contexts(), _Channels()
    return SimpleNamespace(
        contexts=contexts,
        channels=channels,
        start=contexts.start,
        attach=contexts.attach,
        completion=contexts.completion,
        until_stopped=SessionClient.until_stopped.__get__(contexts),
        cancel=contexts.cancel,
        send_message=channels.send_message,
        open_stream=channels.open_stream,
    )


async def _run(client, lines, *, signals=False, output=None):
    output = [] if output is None else output

    async def write(line):
        output.append(json.loads(line))

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        code = await run_session_adapter(
            client=client, input_lines=lines, write_line=write, watch_signals=signals
        )
    assert [row["protocol_seq"] for row in output] == list(range(1, len(output) + 1))
    assert all("run_id" not in row and "execution_cursor" not in row for row in output)
    return code, output


async def test_routes_one_context_and_serializes_stdout(client):
    async def lines():
        yield _start()
        await client.channels.opened.wait()
        yield _line("message.send", message="continue")
        yield _line("session.finish")

    code, rows = await _run(client, lines())
    assert code == 0
    assert rows[0]["request_id"] == "start-1"
    assert rows[0]["cursor"] == "ml1.MA"
    assert (
        rows[0]["kind"] == "session.started" and rows[-1]["kind"] == "session.finished"
    )
    assert {row["kind"] for row in rows} == {
        "session.started",
        "message.received",
        "message.accepted",
        "session.finished",
    }
    assert client.channels.sent == [("ctx-1", "channel-1", "continue")]
    assert rows[-1]["result"] == _completion().model_dump(mode="json")
    assert rows[-1]["request_id"] == "session.finish"
    accepted = next(row for row in rows if row["kind"] == "message.accepted")
    assert accepted["request_id"] == "message.send"
    assert client.channels.close_count == 1
    assert client.contexts.cancelled == []


@pytest.mark.parametrize("sandbox", [None, "full-access"])
@pytest.mark.parametrize("interaction_mode", ["interactive", "non_interactive"])
async def test_modes_need_only_context_and_channel_capabilities(
    client, sandbox, interaction_mode
):
    spec = {"interaction_mode": interaction_mode}
    if sandbox is not None:
        spec["sandbox"] = sandbox

    async def lines():
        yield _start(**spec)
        yield _line("session.finish")

    assert (await _run(client, lines()))[0] == 0


async def test_generic_profile_is_outside_creation_spec(client):
    profile = {
        "platform": "feishu",
        "name": "work",
        "descriptor_path": "./profile.json",
    }

    async def lines():
        start = json.loads(_start())
        start["im_profile"] = profile
        yield json.dumps(start)
        yield _line("session.finish")

    assert (await _run(client, lines()))[0] == 0
    assert client.contexts.profiles[0].model_dump(mode="json") == profile
    assert "im_profile" not in client.contexts.specs[0]


@pytest.mark.parametrize(
    "declared,expected", [(None, True), (False, False), (True, True)]
)
async def test_mcp_eager_activation_default(client, declared, expected):
    async def lines():
        yield _start(**({} if declared is None else {"mcp_eager_activation": declared}))
        yield _line("session.finish")

    assert (await _run(client, lines()))[0] == 0
    assert client.contexts.specs[0]["mcp_eager_activation"] is expected


async def test_deleted_confirmation_field_refused_before_start(client):
    async def lines():
        yield _start(confirm_dangerous_skip=True)

    code, rows = await _run(client, lines())
    assert code == 0 and rows[0]["code"] == "malformed_input"
    assert client.contexts.count == 0


async def test_premature_eof_cancels_once(client):
    async def lines():
        yield _start()
        await client.channels.opened.wait()

    assert (await _run(client, lines()))[0] == 1
    assert client.contexts.cancelled == ["ctx-1"]


async def test_malformed_input_emits_one_line_and_continues(client):
    async def lines():
        yield "{bad JSON"
        yield _start()
        yield _line("session.finish")

    code, rows = await _run(client, lines())
    assert code == 0 and rows[0]["code"] == "malformed_input"
    assert rows[-1]["kind"] == "session.finished"


async def test_concurrent_contexts_route_exact_messages_and_cancellation(client):
    async def lines():
        yield _start(1)
        yield _start(2)
        for i in (1, 2):
            yield _line("message.send", f"ctx-{i}", message=f"message {i}")
        for i in (1, 2):
            yield _line("session.cancel", f"ctx-{i}")

    code, rows = await _run(client, lines())
    assert code == 0
    assert client.channels.sent == [
        (f"ctx-{i}", "channel-1", f"message {i}") for i in (1, 2)
    ]
    assert client.contexts.cancelled == ["ctx-1", "ctx-2"]
    assert [row["context_id"] for row in rows if row["kind"] == "message.accepted"] == [
        "ctx-1",
        "ctx-2",
    ]


async def test_finish_conflict_allows_explicit_cancel(client):
    client.contexts.conflict_first = True

    async def lines():
        yield _start()
        yield _line("session.finish")
        yield _line("session.cancel")

    code, rows = await _run(client, lines())
    assert code == 0 and rows[-1]["kind"] == "session.cancelled"
    assert (
        next(row for row in rows if row["kind"] == "error")["binding_state"] == "active"
    )
    assert client.contexts.cancelled == ["ctx-1"]


@pytest.mark.parametrize("kind", ["session.finish", "session.cancel"])
async def test_the_completion_read_is_awaited_before_finished_or_cancelled_output(
    client, kind
):
    client.contexts.release_completion = anyio.Event()
    rows = []

    async def lines():
        yield _start()
        yield _line(kind)

    async def release():
        await client.contexts.completion_requested.wait()
        assert not any(
            row["kind"] in {"session.finished", "session.cancelled"} for row in rows
        )
        assert client.contexts.cancelled == (
            ["ctx-1"] if kind == "session.cancel" else []
        )
        client.contexts.release_completion.set()

    async with anyio.create_task_group() as group:
        group.start_soon(release)
        code, rows = await _run(client, lines(), output=rows)
    assert code == 0 and client.contexts.completion_calls == ["ctx-1"]
    assert rows[-1]["result"]["stop"] == (
        "completed" if kind == "session.finish" else "cancelled"
    )
    assert rows[-1]["kind"] == (
        "session.finished" if kind == "session.finish" else "session.cancelled"
    )


@pytest.mark.parametrize("failure", ["all", "open", "raise"])
@pytest.mark.parametrize("cleanup_failure", [False, True])
async def test_stream_failure_cleans_up_once_and_preserves_error(
    client, failure, cleanup_failure
):
    client.channels.failure = failure
    client.contexts.cancel_failure = cleanup_failure

    async def lines():
        yield _start()
        if failure == "all":
            yield _start(2)
        await anyio.sleep_forever()

    code, rows = await _run(client, lines())
    assert code == 1
    assert sorted(client.contexts.cancelled) == (
        ["ctx-1", "ctx-2"] if failure == "all" else ["ctx-1"]
    )
    errors = [row for row in rows if row["kind"] == "error"]
    assert [row["code"] for row in errors].count("transport_loss") == 1
    assert len(errors) == (2 if failure == "all" and cleanup_failure else 1)
    assert errors[0]["code"] == "transport_loss"
    if failure == "raise":
        assert (
            "error_type=ValueError" in errors[0]["message"]
            and "phase_ix" in errors[0]["message"]
        )


async def test_explicit_cancel_failure_is_not_retried(client):
    client.contexts.cancel_failure = True

    async def lines():
        yield _start()
        yield _line("session.cancel")

    code, rows = await _run(client, lines())
    assert code == 1 and client.contexts.cancelled == ["ctx-1"]
    assert rows[-1]["binding_state"] == "failed"


async def test_signal_cancels_active_context_once(client, monkeypatch):
    class Receiver:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        async def __aiter__(self):
            await client.contexts.started.wait()
            yield signal.Signals.SIGTERM

    monkeypatch.setattr(
        session_commands.anyio, "open_signal_receiver", lambda *_signals: Receiver()
    )

    async def lines():
        yield _start()
        await anyio.sleep_forever()

    assert (await _run(client, lines(), signals=True))[0] == 1
    assert client.contexts.cancelled == ["ctx-1"]


@pytest.mark.parametrize("send", [False, True])
async def test_attach_can_send_and_finish_without_an_execution_stream(client, send):
    async def lines():
        yield _line("session.attach")
        await client.channels.opened.wait()
        if send:
            yield _line("message.send", message="continue")
        yield _line("session.finish")

    code, rows = await _run(client, lines())
    assert (
        code == 0
        and rows[0]["kind"] == "session.attached"
        and rows[-1]["kind"] == "session.finished"
    )
    assert client.contexts.count == 0 and client.contexts.attach_calls == ["ctx-1"]
    assert client.contexts.cancelled == []


async def test_attach_explicit_channel_cursor_overrides_current_cursor(client):
    cursor = encode_message_log_cursor(
        LogPosition(1), context_id=ContextId("ctx-1"), channel_id=ChannelId("channel-1")
    )

    async def lines():
        yield _line("session.attach", after_cursor=cursor)
        await client.channels.opened.wait()
        yield _line("session.finish")

    code, rows = await _run(client, lines())
    assert (
        code == 0
        and rows[0]["cursor"] == cursor
        and client.channels.cursors == [cursor]
    )


async def test_unknown_context_attach_returns_typed_failure(client):
    async def lines():
        yield _line("session.attach", "ctx-missing")

    code, rows = await _run(client, lines())
    assert (
        code == 0
        and rows[0]["kind"] == "error"
        and rows[0]["context_id"] == "ctx-missing"
    )
    assert "not_found" in rows[0]["message"] and client.contexts.cancelled == []


async def test_attach_already_bound_context_returns_invalid_state(client):
    async def lines():
        yield _start()
        yield _line("session.attach")
        yield _line("session.finish")

    code, rows = await _run(client, lines())
    assert (
        code == 0
        and next(row for row in rows if row["kind"] == "error")["code"]
        == "invalid_state"
    )
    assert client.contexts.attach_calls == []


async def test_foreign_channel_cursor_is_rejected_before_binding_or_cancel(client):
    cursor = encode_message_log_cursor(
        LogPosition(1), context_id=ContextId("other"), channel_id=ChannelId("channel-1")
    )

    async def lines():
        yield _line("session.attach", after_cursor=cursor)

    code, rows = await _run(client, lines())
    assert code == 0 and rows[0]["code"] == "malformed_input"
    assert client.contexts.attach_calls == client.contexts.cancelled == []
