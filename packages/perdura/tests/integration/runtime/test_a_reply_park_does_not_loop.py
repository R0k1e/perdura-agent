"""A model that only ever replies with text and no call ends its Run.

Drives a real Run through the public HTTP boundary against a scripted
chat-completions endpoint whose every Agent turn answers the bare text "3" with
no tool call -- the shape a model that ignores ``tool_choice=required`` produced
in an evaluation run that went through more than one hundred Steps. No outside
stimulus is applied: the Run must end on its own.

The second case shrinks the retained-turn window so the ordinary ceiling asks
for a Maintenance Step (MAINT-001), whose own completion carries no call either
and therefore fails: its report must not keep the Run parked, and the rounds
between NORMAL Steps must not keep the no-progress limit from counting.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
)
from helpers.recorded_run import run_and_record
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicContextControlRequest,
)
from returns.result import Success

_TASK = (
    "NOTE: Only provide the answer without any explanations. \n"
    "Question: How many days passed between when I got my Cambodia e-visa "
    "approved and the start of my stay in Siem Reap?"
)
_REPLY = "3"
# Far above any bounded run below; reaching it is the loop.
_RESPONSE_CAP = 40
_ENDED = frozenset({RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED})


class _AlwaysThreeServer(QueuedInferenceServer):
    """Answers every Agent turn with "3" and no call, up to a hard cap."""

    def __init__(self) -> None:
        super().__init__(())
        self.served = 0

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        del request
        if self.served >= _RESPONSE_CAP:
            return None
        self.served += 1
        return _REPLY


@dataclass(frozen=True)
class _Run:
    phase: RunPhase
    served: int
    steps: tuple[tuple[int, StepMode, str | None], ...]

    def modes(self) -> tuple[StepMode, ...]:
        return tuple(mode for _, mode, _ in self.steps)

    def __str__(self) -> str:
        steps = " ".join(
            f"{index}:{mode.value}:{kind}" for index, mode, kind in self.steps
        )
        return f"phase={self.phase.value} served={self.served} steps={steps}"


async def _run_until_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: tuple[str, ...] = (),
) -> _Run:
    store_root = tmp_path / "instance"
    write_runtime_overlay(
        store_root, {"step_execution": {"max_steps_without_progress": 3}}
    )
    with _AlwaysThreeServer() as server:
        await configure_local_provider(store_root, server.port, monkeypatch)
        if settings:
            await set_instance_settings(store_root, settings)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                started = await client.contexts.create(
                    ContextCreateRequest(
                        instructions=_TASK,
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("run:reply-park-loop"),
                )
                assert isinstance(started, Success), started
                receipt = started.unwrap()
                context_id = ContextId(receipt.context_id)
                admitted = await wait_for_context_state(
                    host_server_state(app),
                    context_id=str(context_id),
                    predicate=lambda current: bool(current.runs),
                    what="the initial Context execution",
                )
                run_id = admitted.runs[0].invocation.run_id
                observed = await wait_for_context_state(
                    host_server_state(app),
                    context_id=str(context_id),
                    predicate=lambda current: current.run(run_id).phase in _ENDED
                    or server.served >= _RESPONSE_CAP,
                    what="the Run to fail or reach the provider response cap",
                    run_id=run_id,
                )
                phase = observed.run(run_id).phase
                steps = tuple(
                    (
                        int(step.seq),
                        step.mode,
                        None if step.terminal is None else step.terminal.kind.value,
                    )
                    for step in observed.steps_of(run_id)
                )
                if phase not in _ENDED:
                    # A looping Run holds the Host open; cancel it so the
                    # lifespan can shut down and the observation is reported.
                    context = await client.contexts.state(context_id)
                    assert isinstance(context, Success), context
                    await client.contexts.cancel(
                        context_id,
                        PublicContextControlRequest(
                            expected_revision=context.unwrap().control_revision
                        ),
                        idempotency_key=IdempotencyKey("cancel:reply-park-loop"),
                    )
                    observed = await wait_for_context_state(
                        host_server_state(app),
                        context_id=str(context_id),
                        predicate=lambda current: current.run(run_id).phase in _ENDED,
                        what="the cancelled Run to settle",
                        run_id=run_id,
                    )
                    phase = observed.run(run_id).phase
                    steps = tuple(
                        (
                            int(step.seq),
                            step.mode,
                            None if step.terminal is None else step.terminal.kind.value,
                        )
                        for step in observed.steps_of(run_id)
                    )
        # The capped endpoint answers 400 once exhausted; that refusal is the
        # evidence of the loop, not a server fault.
        server.exhausted_requests = 0
    return _Run(phase=phase, served=server.served, steps=steps)


@pytest.mark.anyio
async def test_a_text_only_model_fails_its_run_at_the_no_progress_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run_until_ended(tmp_path, monkeypatch)

    assert run.phase is RunPhase.FAILED, str(run)
    # The first refusal is a new observation; the next three are not.
    assert run.modes() == (StepMode.NORMAL,) * 4, str(run)


@pytest.mark.anyio
async def test_a_failed_maintenance_step_does_not_keep_the_run_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A one-turn window crosses the ordinary ceiling after the first Steps,
    # which asks for a Maintenance Step (MAINT-001) that fails like the rest.
    run = await _run_until_ended(
        tmp_path,
        monkeypatch,
        settings=(
            "--observation-window",
            "1",
            "--observation-window-ceiling",
            "1",
        ),
    )
    normal_failures = [
        index
        for index, mode, kind in run.steps
        if mode is StepMode.NORMAL and kind in {"failed", "error"}
    ]

    assert StepMode.MAINTENANCE in run.modes(), str(run)
    assert run.phase is RunPhase.FAILED, str(run)
    # The no-progress streak passes over the failed Maintenance rounds, so the
    # fourth NORMAL refusal, the third without progress, ends the Run.
    assert len(normal_failures) == 4, str(run)
    assert run.steps[-1][0] == normal_failures[-1], str(run)


@pytest.mark.anyio
async def test_a_native_text_only_answer_ends_its_inference_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    recorded = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_REPLY,),
        task="respond with a text-only answer",
    )

    assert recorded.result.error is None
    assert recorded.inference.request_count == 1
    assert recorded.state.code_runs.records == ()
    assert [note.text for note in recorded.state.code_runs.notes] == [_REPLY]


pytestmark = pytest.mark.contract_family("runtime.execution")
