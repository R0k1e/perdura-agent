"""A Host stop during a provider retry leaves the work for the next start.

An acceptance run stopped the Host while a recurring workspace's inference
waited to ask a model provider that answered HTTP 503 again. The stop was
recorded as the inference's failure, named as an unreachable provider, and the
workspace held every later firing until Try again. The stop now leaves the
inference open: the next start continues the same inference once the provider
answers, and the timer keeps firing. Nothing fails and no ERROR is logged. The
stop is not reported as an inference failure. An inference that does exhaust
its retries against a 503 records the provider as unavailable.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from time import time
from typing import TYPE_CHECKING

import anyio
import pytest
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    ProviderRefusal,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import EventSubscriptionOrigin
from perdura.abi.plugin.provider import ProviderErrorCategory, ProviderErrorCode
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import MessageId, OccurredAt
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

if TYPE_CHECKING:
    from loguru import Message

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
]

_OVERLOADED = ProviderRefusal(
    status=503,
    body={"error": {"message": "The model is overloaded.", "type": "overloaded"}},
)
_PARK = execute_python_turn("Wait for the next tick.", PARK_PROGRAM)


async def _create(host: LaneHost, goal: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=goal,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(goal.replace(" ", "-")),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _read(host: LaneHost, path: str) -> dict[str, object]:
    response = await host.http.get(path)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload, dict)
    return payload


async def _progress(host: LaneHost, context_id: str) -> dict[str, object]:
    return await _read(host, f"/ui-api/v1/contexts/{context_id}/progress")


async def _listed(host: LaneHost, context_id: str) -> dict[str, object]:
    directory = await _read(host, "/ui-api/v1/workspaces?include_home=true")
    items = directory["items"]
    assert isinstance(items, list)
    (item,) = (entry for entry in items if entry["context_id"] == context_id)
    return item


def _tick(state: ContextState) -> EventSubscriptionRecord:
    (record,) = (
        record
        for record in state.events.subscriptions
        if record.subscription.origin is EventSubscriptionOrigin.AGENT
    )
    return record


def _reading(state: ContextState, firing: MessageId) -> InferenceAdmission | None:
    """The inference that took the firing as its input."""

    return next(
        (
            admission
            for admission in state.code_runs.admissions
            if admission.origin.input_message_id == firing
        ),
        None,
    )


def _completed_with(state: ContextState, firing: MessageId) -> bool:
    """The firing's inference ran its code and ended, and nothing runs since."""

    admission = _reading(state, firing)
    return (
        admission is not None
        and admission.lifecycle is not None
        and admission.lifecycle.phase.value == RunPhase.SUCCEEDED.value
        and any(
            record.inference_id == admission.origin.operation_id
            and record.settled_message_id is not None
            for record in state.code_runs.records
        )
        and parked(state)
    )


@contextmanager
def _logged_errors() -> Iterator[list[tuple[str, str]]]:
    """Every ERROR or worse the Host runtime logs while the block runs.

    A provider Plugin logs each refused model request on its own; those are
    the scripted provider's answers, not the Host's.
    """

    records: list[tuple[str, str]] = []

    def record(message: Message) -> None:
        name = message.record["name"] or ""
        if name.startswith("perdura."):
            records.append((name, message.record["function"]))

    sink_id = logger.add(record, level="ERROR")
    try:
        yield records
    finally:
        logger.remove(sink_id)


async def _assert_nothing_failed(host: LaneHost, context_id: str) -> None:
    progress = await _progress(host, context_id)
    assert progress["attention_inference_id"] is None
    runs = progress["inferences"]
    assert isinstance(runs, list)
    assert all(run["phase"] != RunPhase.FAILED.value for run in runs)
    assert all(run.get("failure_cause") is None for run in runs)
    listed = await _listed(host, context_id)
    assert listed["failed_inference_count"] == 0
    attention = await _read(host, "/ui-api/v1/attention")
    assert attention["failed_inferences"] == []


async def test_a_stop_during_a_provider_retry_resumes_the_run_and_keeps_the_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "stopped-retry"
    # The schedule clock is held and moved one due instant at a time; the
    # Host scheduler still owns every firing and its admission.
    now = OccurredAt(time())
    changed = anyio.Event()

    async def wait_until(_clock: SystemScheduleClock, _due_at: OccurredAt) -> None:
        nonlocal changed
        await changed.wait()
        changed = anyio.Event()

    monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
    monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _runtime: now)
    published: list[RuntimeDiagnosticDraft] = []
    original_publish = BindableRuntimeDiagnosticSink.publish

    def publish(
        self: BindableRuntimeDiagnosticSink, diagnostic: RuntimeDiagnosticDraft
    ) -> None:
        published.append(diagnostic)
        original_publish(self, diagnostic)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", publish)

    async def fire_next(host: LaneHost, context_id: str) -> None:
        nonlocal now
        progress = await _progress(host, context_id)
        conditions = progress["continuation_conditions"]
        assert isinstance(conditions, list)
        (condition,) = (
            item for item in conditions if item["source"]["kind"] == "timer"
        )
        assert condition["next_fire_at"] is not None
        now = OccurredAt(condition["next_fire_at"])
        changed.set()

    register = execute_python_turn(
        "Tick every hour and park.",
        "await events.subscribe(\n"
        "    source=events.source.timer.every(3600.0, max_fires=10),\n"
        ")\n" + PARK_PROGRAM,
    )
    # The first firing's request is refused as overloaded; the wait before the
    # next attempt is long enough for the Host to stop inside it. The provider
    # answers every request after the restart.
    async with scripted_inference(
        root, monkeypatch, (register, _OVERLOADED, _PARK, _PARK)
    ):
        await _stop_during_retry_and_restart(root, fire_next, published)


async def _stop_during_retry_and_restart(
    root: Path,
    fire_next: Callable[[LaneHost, str], Awaitable[None]],
    published: list[RuntimeDiagnosticDraft],
) -> None:
    with _logged_errors() as errors:
        await set_instance_settings(
            root,
            (
                "--retry",
                json.dumps({"max_attempts": 5, "wait_min": 50.0, "wait_max": 50.0}),
            ),
        )
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            context_id = await _create(host, "Tick every hour")
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: bool(state.events.subscriptions)
                and parked(state),
                what="the registering inference to park with its timer",
            )
            await fire_next(host, context_id)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while True:
                    progress = await _progress(host, context_id)
                    if progress.get("provider_retry") is not None:
                        break
                    await anyio.sleep(0.05)
            # Home and the Work sidebar read the directory; it states the same
            # retry the workspace header states.
            assert (await _listed(host, context_id))["provider_retry"] == progress[
                "provider_retry"
            ]
            retrying = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: (
                    (firing := _tick(state).last_fired_message_id) is not None
                    and (active := state.code_runs.active_inference()) is not None
                    and active == _reading(state, firing)
                ),
                what="the first firing's inference to wait on its provider",
            )
            first_firing = _tick(retrying).last_fired_message_id
            assert first_firing is not None
            waiting = retrying.code_runs.active_inference()
            assert waiting is not None
            # No model call answered, so nothing of the firing's code began.
            assert not retrying.code_runs.turns_for_inference(
                waiting.origin.operation_id
            )
            # The provider's refusal was logged; from here on only the stop
            # and the restart act, and neither is an error.
            errors_before_stop = len(errors)
        # The Host stopped inside the retry's wait. The refused attempt was a
        # retry; the stop that ended the request is no inference failure.
        stopped_request = [
            diagnostic.code
            for diagnostic in published
            if diagnostic.operation_id == waiting.origin.operation_id
        ]
        assert RuntimeDiagnosticCode.INFERENCE_RETRY in stopped_request
        assert RuntimeDiagnosticCode.INFERENCE_FAILED not in stopped_request

        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            resumed = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: _completed_with(state, first_firing),
                what="the interrupted firing's work to complete after the restart",
            )
            # The interrupted inference itself continued: it read the firing,
            # ran its code and ended, and no inference failed or awaits a
            # replacement.
            continued = _reading(resumed, first_firing)
            assert continued is not None
            assert continued.origin.operation_id == waiting.origin.operation_id
            assert not any(
                admission.continued_from == waiting.origin.operation_id
                for admission in resumed.code_runs.admissions
            )
            assert all(
                fact.phase is not RunPhase.FAILED
                for fact in inference_read_facts(resumed)
            )
            await _assert_nothing_failed(host, context_id)
            assert errors[errors_before_stop:] == []

            await fire_next(host, context_id)
            fired = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: _tick(state).fire_count == 2,
                what="the second firing to arrive",
            )
            second_firing = _tick(fired).last_fired_message_id
            assert second_firing is not None
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: _completed_with(state, second_firing),
                what="the second firing to run without Try again",
            )
            await _assert_nothing_failed(host, context_id)
            assert errors[errors_before_stop:] == []


async def test_a_provider_answering_503_until_retries_run_out_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "unavailable"
    async with scripted_inference(root, monkeypatch, (_OVERLOADED, _OVERLOADED)):
        await set_instance_settings(
            root,
            (
                "--retry",
                json.dumps({"max_attempts": 2, "wait_min": 0.0, "wait_max": 0.0}),
            ),
        )
        async with open_lane_host(root) as host:
            context_id = await _create(host, "Work while the provider is overloaded")
            failed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(facts := inference_read_facts(state))
                and facts[-1].phase is RunPhase.FAILED,
                what="the inference to fail once its retries run out",
            )
            error = inference_read_facts(failed)[-1].error
            assert error is not None
            assert error.model_failure is not None
            assert error.model_failure.code is ProviderErrorCode.UNAVAILABLE
            assert error.model_failure.category is ProviderErrorCategory.CAPACITY
            assert error.model_failure.attempts == 2
            assert error.model_failure.status == 503
            progress = await _progress(host, context_id)
            runs = progress["inferences"]
            assert isinstance(runs, list)
            assert runs[0]["failure_cause"] == "model_request_failed"
            model_failure = runs[0]["model_failure"]
            assert isinstance(model_failure, dict)
            assert model_failure["code"] == ProviderErrorCode.UNAVAILABLE.value
