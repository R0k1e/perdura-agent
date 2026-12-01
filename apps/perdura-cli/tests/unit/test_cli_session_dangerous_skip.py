from __future__ import annotations

import io
import json
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import anyio
from perdura.app.application_boundary import MutationCallContext
from perdura.cli.session_adapter import run_session_command
from perdura.cli.session_protocol import (
    SessionFinishInput,
    SessionRequestId,
    SessionStartInput,
)
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.contracts.public.context_creation import ContextCreated
from pydantic import BaseModel
from returns.result import Result, Success


def _spec(sandbox: str | None) -> dict[str, object]:
    spec: dict[str, object] = {"model_id": "test-model", "mcp_servers": []}
    if sandbox is not None:
        spec["sandbox"] = sandbox
    return spec


class _RecordingContextsPort:
    def __init__(self) -> None:
        self.received_call_context: MutationCallContext | None = None

    async def create(
        self,
        call_context: MutationCallContext,
        request: object,
        *,
        im_profile: object | None = None,
    ) -> Result[ContextCreated, object]:
        del request, im_profile
        self.received_call_context = call_context
        return Success(
            ContextCreated(
                channel_id="channel-1",
                message_cursor=MessageLogCursor("ml1.MA"),
                context_id="ctx-1",
            )
        )


class _RecordingRemoteContexts:
    def __init__(self) -> None:
        self.created: list[object] = []

    async def create(self, request, *, idempotency_key):
        del idempotency_key
        self.created.append(request)
        return Success(
            ContextCreated(
                channel_id="channel-1",
                message_cursor=MessageLogCursor("ml1.MA"),
                context_id="ctx-1",
            )
        )

    async def completion(self, context_id, *, wait_for_result=False):
        del context_id, wait_for_result
        return Success(Completion())


class _SleepingChannels:
    async def open_stream(self, *args, **kwargs):
        del args, kwargs

        async def events():
            await anyio.sleep_forever()
            if False:
                yield None

        return Success(events())


class Completion(BaseModel):
    context_id: str = "ctx-1"
    status: str = "returned"


class _RecordingRemoteClient:
    def __init__(self) -> None:
        self.contexts = _RecordingRemoteContexts()
        self.channels = _SleepingChannels()


async def _start_session(spec, *, monkeypatch, root, local=None, remote=None):
    class Contexts:
        async def scheduling(self, *args, **kwargs):
            return Success(SimpleNamespace(control_revision=0))

        async def control(self, *args, **kwargs):
            return Success(None)

    class Factory:
        @asynccontextmanager
        async def open(self, **kwargs):
            yield SimpleNamespace(
                context_creation=local,
                channels=_SleepingChannels(),
                contexts=Contexts(),
                context_completion=SimpleNamespace(
                    observe=lambda *args, **kwargs: _completion()
                ),
            )

        @asynccontextmanager
        async def connect(self, *args, **kwargs):
            yield remote

    line = SessionStartInput(
        request_id=SessionRequestId("idem"), task="calculate", spec=spec
    ).model_dump_json()
    if local is not None or remote is not None:
        line += (
            "\n"
            + SessionFinishInput(
                request_id=SessionRequestId("finish"), context_id="ctx-1"
            ).model_dump_json()
        )
    monkeypatch.setattr(sys, "stdin", io.StringIO(line + "\n"))
    return await run_session_command(
        "http://fixture.invalid" if remote is not None else None,
        application_factory=Factory(),
        store_root=root,
        instance_explicit=False,
        backend_server_state=SimpleNamespace(),
        remote_client_factory=Factory(),
    )


async def _completion(*args, **kwargs):
    del args, kwargs
    return Success(Completion())


async def test_local_full_access_starts_with_no_capability(
    monkeypatch,
    tmp_path,
    capsys,
) -> None:
    """full-access does not grant a capability and does not select
    non-interactive. It is not an all-object grant."""

    runs_port = _RecordingContextsPort()
    result = await _start_session(
        _spec("full-access"),
        monkeypatch=monkeypatch,
        root=tmp_path,
        local=runs_port,
    )
    assert result == 0
    outputs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [output["kind"] for output in outputs] == [
        "session.started",
        "session.finished",
    ]
    assert all(output["context_id"] == "ctx-1" for output in outputs)
    assert runs_port.received_call_context is not None
    assert runs_port.received_call_context.call.capabilities == frozenset()


async def test_local_non_dangerous_mode_grants_no_capability(
    monkeypatch, tmp_path
) -> None:
    runs_port = _RecordingContextsPort()
    result = await _start_session(
        _spec(None), monkeypatch=monkeypatch, root=tmp_path, local=runs_port
    )
    assert result == 0
    assert runs_port.received_call_context is not None
    assert runs_port.received_call_context.call.capabilities == frozenset()


async def test_remote_full_access_reaches_the_network_call(
    monkeypatch,
    tmp_path,
    capsys,
) -> None:
    """full-access is not rejected before the network call."""

    remote = _RecordingRemoteClient()
    result = await _start_session(
        _spec("full-access"),
        monkeypatch=monkeypatch,
        root=tmp_path,
        remote=remote,
    )
    assert result == 0
    outputs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [output["kind"] for output in outputs] == [
        "session.started",
        "session.finished",
    ]
    assert len(remote.contexts.created) == 1
    posted = remote.contexts.created[0].model_dump(mode="json")
    assert posted["spec"]["sandbox"] == "full-access"
    assert posted["spec"]["approval"] is None
    assert posted["spec"]["interaction_mode"] == "interactive"
