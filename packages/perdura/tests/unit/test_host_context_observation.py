"""A wait on a running Host ends when the Context says so, or says why not."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from helpers import host_context_observation as observation
from helpers.context_store import CONTEXT
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_run_phase
from helpers.lived_context import LivedContext, open_lived_context
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import ContextId

# Long enough for a wait to have returned if it were going to.
_NO_RETURN_SECONDS = 1.0


class _Subscription:
    """Says nothing by itself, as when a predicate reads the provider as well."""

    def __init__(self) -> None:
        self.closed = False
        self.receiving = False

    async def receive(self) -> None:
        self.receiving = True
        await anyio.sleep_forever()

    async def aclose(self) -> None:
        self.closed = True


class _Runtime:
    """The runtime of a Host over the real rows of its Contexts."""

    def __init__(self, contexts: dict[ContextId, LivedContext]) -> None:
        self.contexts = contexts
        self.failed: set[ContextId] = set()
        self.subscription = _Subscription()
        self.state = SimpleNamespace(
            contexts=SimpleNamespace(
                entries=tuple(
                    SimpleNamespace(
                        phase=ContextProvisioningPhase.READY,
                        intent=SimpleNamespace(context_id=context_id),
                    )
                    for context_id in contexts
                )
            )
        )

    def require_available(self, context_id: ContextId) -> None:
        if context_id in self.failed:
            raise ContextRuntimeUnavailableError(context_id)

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.contexts[context_id].store.read(question)

    def subscribe(self, context_id: ContextId) -> _Subscription:
        assert context_id in self.contexts
        return self.subscription


def _host(runtime: _Runtime) -> SimpleNamespace:
    return SimpleNamespace(services=SimpleNamespace(runtime=runtime))


@asynccontextmanager
async def _contexts(tmp_path: Path, *names: ContextId) -> AsyncIterator[_Runtime]:
    opened: dict[ContextId, LivedContext] = {}
    try:
        for name in names:
            opened[name] = await open_lived_context(
                tmp_path / f"{name}.db", context_id=name
            )
        yield _Runtime(opened)
    finally:
        for context in opened.values():
            await context.close()


async def _ended(context: LivedContext) -> str:
    """One inference that answered; its public address."""

    inference = await context.answers(await context.hears("Hello."))
    await context.concludes(inference, "Hello.")
    return str(inference.origin.operation_id)


def test_observation_backstop_is_three_hundred_seconds() -> None:
    assert RUNTIME_OBSERVATION_BUDGET_SECONDS == 300.0


@pytest.mark.anyio
async def test_a_wait_fails_at_once_when_the_inference_has_ended_otherwise(
    tmp_path: Path,
) -> None:
    async with _contexts(tmp_path, CONTEXT) as runtime:
        address = await _ended(runtime.contexts[CONTEXT])
        with pytest.raises(
            AssertionError, match="Inference settled before reaching failed"
        ):
            await wait_for_run_phase(
                _host(runtime),
                context_id=str(CONTEXT),
                run_id=address,
                phase=RunPhase.FAILED,
            )
        assert not runtime.subscription.receiving
        assert runtime.subscription.closed


@pytest.mark.anyio
async def test_a_wait_returns_when_the_phase_is_already_recorded(
    tmp_path: Path,
) -> None:
    async with _contexts(tmp_path, CONTEXT) as runtime:
        await wait_for_run_phase(
            _host(runtime),
            context_id=str(CONTEXT),
            run_id=await _ended(runtime.contexts[CONTEXT]),
            phase=RunPhase.SUCCEEDED,
        )
        assert not runtime.subscription.receiving
        assert runtime.subscription.closed


@pytest.mark.anyio
async def test_a_wait_that_runs_out_says_what_it_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(observation, "RUNTIME_OBSERVATION_BUDGET_SECONDS", 0.0)
    async with _contexts(tmp_path, CONTEXT) as runtime:
        await _ended(runtime.contexts[CONTEXT])
        with pytest.raises(AssertionError, match="never reached a second inference"):
            await observation.wait_for_context_state(
                _host(runtime),
                context_id=str(CONTEXT),
                predicate=lambda view: len(view.inference_facts) == 2,
                what="a second inference",
            )
        assert runtime.subscription.closed


@pytest.mark.anyio
async def test_a_wait_ends_when_the_owner_of_the_context_failed(tmp_path: Path) -> None:
    async with _contexts(tmp_path, CONTEXT) as runtime:
        runtime.failed.add(CONTEXT)
        with pytest.raises(ContextRuntimeUnavailableError):
            await observation.wait_for_context_state(
                _host(runtime),
                context_id=str(CONTEXT),
                predicate=lambda _view: False,
                what="anything",
            )
        assert runtime.subscription.closed


@pytest.mark.anyio
async def test_a_recheck_waits_for_every_context_that_can_act(tmp_path: Path) -> None:
    other = ContextId("other")
    async with _contexts(tmp_path, CONTEXT, other) as runtime:
        working = await runtime.contexts[other].answers(
            await runtime.contexts[other].hears("Work.")
        )

        def seen_on_a_recheck(_view: ContextView) -> bool:
            return runtime.subscription.receiving

        async def wait() -> ContextView:
            return await observation.wait_for_context_state(
                _host(runtime),
                context_id=str(CONTEXT),
                predicate=seen_on_a_recheck,
                what="the provider to be asked",
            )

        with anyio.move_on_after(_NO_RETURN_SECONDS) as busy:
            await wait()
        assert busy.cancelled_caught

        # Nothing follows for a Context whose owner failed.
        runtime.failed.add(other)
        await wait()
        runtime.failed.clear()

        await runtime.contexts[other].concludes(working, "Done.")
        await wait()
