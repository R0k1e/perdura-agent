"""What fails because the Host stops is work the next Host takes up.

Each case holds a turn, or the start of its code, until the ordinary stop of
the Host has begun. One thing it needs then refuses, as a resource does that the
stop has closed.
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Never

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.provider_stream_liveness import (
    provider_stop_marked,
    wait_for_provider_stop,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.bootstrap import context_inference_facts
from perdura.bootstrap.context_inference import ContextCodeInferenceExecutor
from perdura.infra.coderun.code_residency import ContextCodeRuntimeFactory
from perdura.infra.runtime.execution.memory_filesystem import HostMemoryResource
from perdura.infra.runtime.execution.memory_runtimes import (
    AuthorizedMemoryRuntime,
    MemoryRuntimes,
)
from perdura.infra.runtime.inference.registry import LLMRegistry
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.execution.sandbox_errors import SandboxCrashError

pytestmark = pytest.mark.anyio

_ENDED = "This resource has ended"


def _refuse_once_stopping(
    patch: pytest.MonkeyPatch, owner: object, name: str, error: type[Exception]
) -> None:
    real: Callable[..., Any] = getattr(owner, name)

    def refusing(*args: Any, **options: Any) -> Any:  # noqa: ANN401 - passed on
        if provider_stop_marked():
            raise error(_ENDED)
        return real(*args, **options)

    patch.setattr(owner, name, refusing)


def _hold_until_stopping(
    patch: pytest.MonkeyPatch, owner: type, name: str
) -> anyio.Event:
    """Hold each call of this method until the Host stops; set once one is held."""

    held = anyio.Event()
    real: Callable[..., Any] = getattr(owner, name)

    async def holding(*args: Any, **options: Any) -> Any:  # noqa: ANN401 - passed on
        held.set()
        await wait_for_provider_stop(math.inf)
        return await real(*args, **options)

    patch.setattr(owner, name, holding)
    return held


def _close_memory(patch: pytest.MonkeyPatch) -> None:
    """Close the memory as the stop does, between its binding and its use."""

    used = HostMemoryResource.require_current

    def require_current(resource: HostMemoryResource) -> None:
        if provider_stop_marked():
            resource.close()
        used(resource)

    patch.setattr(HostMemoryResource, "require_current", require_current)


_TAKEN: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "memory": _close_memory,
    "memory binding": lambda patch: _refuse_once_stopping(
        patch, MemoryRuntimes, "native_binding", ValueError
    ),
    "permissions": lambda patch: _refuse_once_stopping(
        patch, ContextRuntimeQueries, "runtime_file_policy", PermissionError
    ),
    "files": lambda patch: _refuse_once_stopping(
        patch, context_inference_facts, "materialize_attachments", OSError
    ),
    "provider": lambda patch: _refuse_once_stopping(
        patch, LLMRegistry, "get", RuntimeError
    ),
}


async def _answered(host: LaneHost, context: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda state: (
            bool(state.inferences)
            and state.active_inference is None
            and not state.open_code_runs
        ),
        what="the Agent to rest",
    )


async def _stop_while_held(
    root: Path, patched: pytest.MonkeyPatch, held: anyio.Event
) -> str:
    async with open_lane_host(root) as host:
        context = await personal_context_id(host)
        await post_directed_message(host, context, "Are you there?")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await held.wait()
    return context


@pytest.mark.parametrize("taken", _TAKEN)
async def test_the_next_host_answers_what_the_stop_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taken: str
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ("I am here.",)) as inference:
        with monkeypatch.context() as patched:
            _TAKEN[taken](patched)
            held = _hold_until_stopping(
                patched, ContextCodeInferenceExecutor, "__call__"
            )
            context = await _stop_while_held(root, patched, held)
        assert inference.request_count == 0
        async with open_lane_host(root) as host:
            (answer,) = (await _answered(host, context)).inferences
            assert answer.lifecycle is not None
            assert answer.lifecycle.phase is InferencePhase.SUCCEEDED
        assert inference.request_count == 1


@pytest.mark.parametrize(
    ("count", "nested", "mixed"),
    [(1, False, False), (2, False, False), (2, True, False), (2, True, True)],
)
async def test_stop_during_recall_distinguishes_an_independent_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    nested: bool,
    mixed: bool,
) -> None:
    root = tmp_path / "instance"
    entered = anyio.Event()
    calls = 0

    async def search(
        runtime: AuthorizedMemoryRuntime, query: str, **options: object
    ) -> Never:
        async def read(number: int) -> None:
            nonlocal calls
            calls += 1
            if calls == count:
                entered.set()
            with anyio.CancelScope(shield=True):
                await wait_for_provider_stop(math.inf)
                if mixed and number == 0:
                    raise ValueError("The search index is invalid")
                runtime.resource.close()
                runtime.resource.require_current()

        async def recall() -> None:
            async with anyio.create_task_group() as group:
                for number in range(count):
                    group.start_soon(read, number)

        if nested:
            async with anyio.create_task_group() as group:
                group.start_soon(recall)
        else:
            await recall()
        raise AssertionError("The recall should have failed")

    async with scripted_inference(root, monkeypatch, ("I am here.",)) as inference:
        with monkeypatch.context() as patched:
            patched.setattr(AuthorizedMemoryRuntime, "search", search)
            context = await _stop_while_held(root, patched, entered)
        assert calls == count
        async with open_lane_host(root) as host:
            (answer,) = (await _answered(host, context)).inferences
            assert answer.lifecycle is not None
            if mixed:
                assert answer.lifecycle.phase is InferencePhase.FAILED
                assert answer.lifecycle.failure is not None
                assert "ExceptionGroup" in answer.lifecycle.failure.developer.summary
                assert (
                    "The search index is invalid"
                    in answer.lifecycle.failure.developer.summary
                )
            else:
                assert answer.lifecycle.phase is InferencePhase.SUCCEEDED
        assert inference.request_count == (0 if mixed else 1)


@pytest.mark.parametrize(
    ("stopping", "closed"), [(True, True), (False, True), (True, False)]
)
async def test_only_a_resource_lost_to_shutdown_leaves_the_turn_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopping: bool, closed: bool
) -> None:
    root = tmp_path / "instance"
    entered = anyio.Event()

    async def refuse(
        runtime: AuthorizedMemoryRuntime, query: str, **options: object
    ) -> Never:
        entered.set()
        with anyio.CancelScope(shield=True):
            if stopping:
                await wait_for_provider_stop(math.inf)
            runtime.resource.close()
            if closed:
                runtime.resource.require_current()
            raise PermissionError("This context cannot read the file")

    async with scripted_inference(root, monkeypatch, ("I am here.",)) as inference:
        with monkeypatch.context() as patched:
            patched.setattr(AuthorizedMemoryRuntime, "search", refuse)
            if stopping:
                context = await _stop_while_held(root, patched, entered)
            else:
                async with open_lane_host(root) as host:
                    context = await personal_context_id(host)
                    await post_directed_message(host, context, "Are you there?")
                    await _answered(host, context)
                    assert entered.is_set()
        async with open_lane_host(root) as host:
            (answer,) = (await _answered(host, context)).inferences
            assert answer.lifecycle is not None
            if stopping and closed:
                assert answer.lifecycle.phase is InferencePhase.SUCCEEDED
                assert inference.request_count == 1
            else:
                assert answer.lifecycle.phase is InferencePhase.FAILED
                assert answer.lifecycle.failure is not None
                reason = "resource has ended" if closed else "cannot read the file"
                assert reason in answer.lifecycle.failure.developer.summary
                assert inference.request_count == 0


async def test_an_independent_sandbox_failure_during_shutdown_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    entered = anyio.Event()

    @asynccontextmanager
    async def fail_boot(*args: object, **kwargs: object) -> AsyncIterator[object]:
        entered.set()
        with anyio.CancelScope(shield=True):
            await wait_for_provider_stop(math.inf)
            raise SandboxCrashError("The child exited", returncode=7)
        yield

    async with scripted_inference(
        root, monkeypatch, (code_tool_turn("Say it.", "print('it ran')"), "It did not.")
    ) as inference:
        with monkeypatch.context() as patched:
            patched.setattr(ContextCodeRuntimeFactory, "__call__", fail_boot)
            context = await _stop_while_held(root, patched, entered)
        async with open_lane_host(root) as host:
            state = await _answered(host, context)
            (ended,) = state.code_run_ends
            assert ended.outcome is CodeRunOutcome.INTERRUPTED
            assert not ended.stopped_by_host
            assert "could not start" in ended.detail
            assert "could not start" in json.dumps(inference.received_payloads[-1])
            (answer,) = state.inferences
            assert answer.lifecycle is not None
            assert answer.lifecycle.phase is InferencePhase.SUCCEEDED


async def test_the_next_host_answers_a_turn_whose_configuration_the_stop_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ("I am here.",)) as inference:
        with monkeypatch.context() as patched:
            _refuse_once_stopping(
                patched, ContextRuntimeQueries, "prepare_configuration", ValueError
            )
            held = _hold_until_stopping(
                patched, ContextRuntimeQueries, "inference_execution"
            )
            context = await _stop_while_held(root, patched, held)
        async with open_lane_host(root) as host:
            (answer,) = (await _answered(host, context)).inferences
            assert answer.lifecycle is not None
            assert answer.lifecycle.phase is InferencePhase.SUCCEEDED
        assert inference.request_count == 1


async def test_a_turn_that_failed_before_the_stop_stays_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ("Never asked.",)) as inference:
        with monkeypatch.context() as patched:

            async def refused(*_args: object, **_options: object) -> None:
                raise PermissionError(_ENDED)

            patched.setattr(MemoryRuntimes, "native_binding", refused)
            async with open_lane_host(root) as host:
                context = await personal_context_id(host)
                await post_directed_message(host, context, "Are you there?")
                await _answered(host, context)
        async with open_lane_host(root) as host:
            (failed,) = (await _answered(host, context)).inferences
            assert failed.lifecycle is not None
            assert failed.lifecycle.phase is InferencePhase.FAILED
        assert inference.request_count == 0


@pytest.mark.parametrize("taken", ["sandbox", "permissions"])
async def test_code_whose_start_the_stop_cut_is_told_as_stopped_by_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taken: str
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root, monkeypatch, (code_tool_turn("Say it.", "print('it ran')"), "It did not.")
    ) as inference:
        with monkeypatch.context() as patched:
            real = ContextCodeRuntimeFactory.__call__
            held = anyio.Event()

            def opening(*args: Any, **options: Any) -> Any:  # noqa: ANN401 - passed on
                return _Opening(real(*args, **options), held, taken == "sandbox")

            patched.setattr(ContextCodeRuntimeFactory, "__call__", opening)
            if taken == "permissions":
                _refuse_once_stopping(
                    patched, ContextRuntimeQueries, "runtime_file_policy", OSError
                )
            context = await _stop_while_held(root, patched, held)
        async with open_lane_host(root) as host:
            state = await _answered(host, context)
            (stopped,) = state.code_run_ends
            assert stopped.outcome is CodeRunOutcome.INTERRUPTED
            assert stopped.stopped_by_host
            assert "The Host stopped before this code started" in json.dumps(
                inference.received_payloads[-1]
            )


class _Opening:
    """The start of a code process, held until the Host stops."""

    def __init__(self, real: Any, held: anyio.Event, refuse: bool) -> None:  # noqa: ANN401
        self._real, self._held, self._refuse = real, held, refuse

    async def __aenter__(self) -> object:
        self._held.set()
        await wait_for_provider_stop(math.inf)
        if self._refuse:
            raise OSError(_ENDED)
        return await self._real.__aenter__()

    async def __aexit__(self, *error: object) -> object:
        return await self._real.__aexit__(*error)
