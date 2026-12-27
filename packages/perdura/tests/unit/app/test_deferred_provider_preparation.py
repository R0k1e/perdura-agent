"""An acquired provider serves warm requests without another worker dispatch."""

from __future__ import annotations

import pytest
from perdura.abi.plugin.declarations import PluginKernelRegistrarDocument
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.abi.tool.handle_status import SessionState
from perdura.app.plugin_host import deferred_bindings
from perdura.app.plugin_host.deferred_bindings import (
    DeferredLLMService,
    DeferredResourceRegistrar,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import ContextId
from returns.result import Success


class _Provider:
    def __init__(self) -> None:
        self.deadlines: list[object] = []

    async def complete(self, messages, **kwargs):
        self.deadlines.append(kwargs["deadline"])
        return Success(
            ModelCompletion(content="ready", finish_reason="stop", usage=UsageMetrics())
        )


@pytest.mark.anyio
async def test_an_acquired_provider_needs_no_more_worker_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider()
    service = DeferredLLMService(lambda: provider, secret_reads=tuple)
    await service.prepare()

    async def forbidden(*args, **kwargs):
        raise AssertionError("an acquired provider scheduled another worker")

    monkeypatch.setattr(deferred_bindings, "off_the_event_loop", forbidden)
    deadline = create_local_deadline(30.0)
    for _ in range(2):
        await service.prepare()
        result = await service.complete(
            [{"role": "user", "content": "hi"}],
            deadline=deadline,
            stream_idle_timeout_seconds=30.0,
            model_name="prepared",
        )
        assert result.unwrap().content == "ready"
    assert provider.deadlines == [deadline, deadline]
    assert all(observed is deadline for observed in provider.deadlines)


@pytest.mark.anyio
async def test_failed_provider_preparation_can_be_retried() -> None:
    provider = _Provider()
    attempts = 0

    def create():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("first preparation failed")
        return provider

    service = DeferredLLMService(create, secret_reads=tuple)
    with pytest.raises(ValueError, match="first preparation failed"):
        await service.prepare()
    await service.prepare()
    await service.prepare()
    assert attempts == 2


def test_a_replaced_cold_runtime_reports_old_sessions_closed_without_loading() -> None:
    class ColdRuntime:
        acquired = None

        def get(self):
            raise AssertionError("A session-state read acquired a new runtime")

    registrar = DeferredResourceRegistrar(
        PluginKernelRegistrarDocument(
            factory=PluginCallableReference(module="runtime", attribute="create"),
            held_handle_types=frozenset({"MCPHandle"}),
            resource_type="mcp",
        ),
        ColdRuntime(),  # type: ignore[arg-type] -- exercise the public cold-runtime seam.
    )
    identity = {"server_name": "example", "session_id": "old-session"}
    assert not registrar.holds(identity, context_id=ContextId("owner"))
    assert (
        registrar.recorded_end(identity, context_id=ContextId("owner"))
        is SessionState.CLOSED
    )
    assert registrar.acquired_registrar is None
