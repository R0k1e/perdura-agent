"""A fact committed before its wait is read at the registering Step's exit.

Identity-addressed waits name one reply or one operation. Each public Context
below waits on a fact that already exists, suspends, and either resumes into
a Step that reads the value or stays WAITING with that registration held.
The six NON_INTERACTIVE Contexts share one Host: they start one after another,
each in its own Context, and each test reads its own Context's facets.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_contextdir_file,
)
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.api.http.deps import HostServerState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkWaitRegistration
from perdura.kernel.run.inbox_lane import next_step_wake_message_ids, pending_lane_from
from perdura.primitive.identities import ContextId, RunId
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
    RunInteractionMode,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from returns.result import Success

_CONFIRMATION_CEL = (
    'message.meta.name == "communication.message_posted"'
    ' && message.gist.content.kind == "interaction_response"'
    ' && message.gist.content.response.intent == "confirmation"'
    " && message.gist.content.response.confirmed == true"
)

_WAIT_FOR_CONFIRMATION = execute_python_turn(
    "Asking for a confirmation and waiting on that request.",
    """confirmation = await me.dashboard.request_confirmation(
    title="Proceed with the booking?",
    body="Book the selected room.",
)
await scenario_work.wait(confirmation)
await suspend()""",
)

_READ_CONFIRMATION = execute_python_turn(
    "Reading the confirmation the previous Step waited on.",
    """answer = await confirmation.get()
await scenario_work.complete()
report = {"confirmed": answer["confirmed"]}
"""
    + written_report_return(),
)

_WAIT_FOR_FINISHED_COMMAND = execute_python_turn(
    "Reading a finished command, then waiting on it.",
    """session = await shell.new_session()
finished = await session.spawn(["bash", "-c", "printf ready"])
before = await finished.get()
import json
from pathlib import Path
(Path(me.agentdir) / "command-before-wait.json").write_text(
    json.dumps({"stdout": before["stdout"]}),
    encoding="utf-8",
)
await scenario_work.wait(finished)
await suspend()""",
)

_READ_FINISHED_COMMAND = execute_python_turn(
    "Reading the command the previous Step waited on.",
    """again = await finished.get()
await session.close()
await scenario_work.complete()
report = {"stdout": again["stdout"]}
"""
    + written_report_return(),
)

_WAIT_ON_A_DIFFERENT_MESSAGE = execute_python_turn(
    "Reading a confirmation, then waiting on a different message.",
    """confirmation = await me.dashboard.request_confirmation(
    title="Proceed with the booking?",
    body="Book the selected room.",
)
answer = await confirmation.get()
import json
from pathlib import Path
(Path(me.agentdir) / "known-confirmation.json").write_text(
    json.dumps({"confirmed": answer["confirmed"]}),
    encoding="utf-8",
)
note = await me.dashboard.send(text="a note nobody answers")
await scenario_work.wait(note)
await suspend()""",
)

_WAIT_ON_AN_ANCIENT_CONDITION = execute_python_turn(
    "Reading a confirmation, then waiting on a condition over that reply.",
    f"""confirmation = await me.dashboard.request_confirmation(
    title="Proceed with the booking?",
    body="Book the selected room.",
)
answer = await confirmation.get()
import json
from pathlib import Path
(Path(me.agentdir) / "known-confirmation.json").write_text(
    json.dumps({{"confirmed": answer["confirmed"]}}),
    encoding="utf-8",
)
await scenario_work.wait(
    confirmation,
    cel_condition={_CONFIRMATION_CEL!r},
)
await suspend()""",
)

_REFUSE_AN_UNCONSTRAINED_WAIT = execute_python_turn(
    "Reading a confirmation and registering a wait with no target.",
    """confirmation = await me.dashboard.request_confirmation(
    title="Proceed with the booking?",
    body="Book the selected room.",
)
answer = await confirmation.get()
try:
    await scenario_work.wait()
    registered = True
    error_type = None
except Exception as error:
    registered = False
    error_type = "ValueError" if isinstance(error, ValueError) else type(error).__name__
await scenario_work.complete()
report = {
    "confirmed": answer["confirmed"],
    "registered": registered,
    "error_type": error_type,
}
"""
    + written_report_return(),
)

# Registers no wait, so it opens no WorkItem and takes its one Step alone.
_CALL_CHOOSE_ONE = execute_python_turn(
    "Calling request_choice and recording how the call returned.",
    """try:
    await me.dashboard.request_choice(
        title="Pick a room",
        body="One room is free.",
        question="Which room?",
        options=[{"value": "north", "label": "North"}],
    )
    error_type = None
except AttributeError:
    error_type = "AttributeError"
report = {"error_type": error_type}
"""
    + written_report_return(),
)


def _spec(mode: RunInteractionMode) -> ContextCreateSpec:
    return ContextCreateSpec(
        model_id="fake-model",
        mcp_servers=(),
        interaction_mode=mode.value,
    )


# Each scenario: its Steps, its task, and whether its Run finishes (True) or
# stays WAITING with its registration held (False). They run in this order.
_SCENARIOS: dict[str, tuple[tuple[ExecutePythonTurn, ...], str, bool]] = {
    "confirmation": (
        grounded_programs(_WAIT_FOR_CONFIRMATION, _READ_CONFIRMATION),
        "confirm the booking without a person to ask",
        True,
    ),
    "terminal-operation": (
        grounded_programs(_WAIT_FOR_FINISHED_COMMAND, _READ_FINISHED_COMMAND),
        "read a finished command after waiting on it",
        True,
    ),
    "different-message": (
        grounded_programs(_WAIT_ON_A_DIFFERENT_MESSAGE),
        "wait for a note that has no reply",
        False,
    ),
    "unconstrained-wait": (
        grounded_programs(_REFUSE_AN_UNCONSTRAINED_WAIT),
        "read a confirmation without an open wait",
        True,
    ),
    "ancient-cel": (
        grounded_programs(_WAIT_ON_AN_ANCIENT_CONDITION),
        "wait on a condition over a reply that is already posted",
        False,
    ),
    "choose-one": (
        (_CALL_CHOOSE_ONE,),
        "offer a choice with nobody present",
        True,
    ),
}


async def _finished_run(
    state: HostServerState,
    client: Client,
    started: ContextCreated,
) -> ContextCompletionReport:
    result = await wait_for_context_completion(client, SdkContextId(started.context_id))
    if not isinstance(result, Success):
        snapshot = await state.services.runtime.snapshot(ContextId(started.context_id))
        raise AssertionError(
            (
                result,
                describe_context_progress(snapshot),
                [
                    (str(item.request.name), item.phase.value, repr(item.error))
                    for item in snapshot.operations.operations
                ],
                [repr(step.terminal) for step in snapshot.steps],
            )
        )
    return result.unwrap()


def _held_waits(snapshot: ContextState, run_id: RunId) -> list[WorkWaitRegistration]:
    return [
        item.active_wait
        for item in snapshot.work.items
        if item.active_wait is not None and item.active_wait.run_id == run_id
    ]


async def _private_json(
    store_root: Path, context_id: ContextId, name: str
) -> JsonObject:
    written = await read_test_contextdir_file(store_root, context_id, name)
    return validate_json_object_projection(
        json.loads(written.decode("utf-8")), location="committed-fact private report"
    )


async def _finished_facets(
    store_root: Path,
    state: HostServerState,
    client: Client,
    started: ContextCreated,
    scenario: str,
) -> JsonObject:
    run = await _finished_run(state, client, started)
    context_id = ContextId(run.context_id)
    facets: JsonObject = {
        "status": run.status.value,
        "error": None if run.error is None else repr(run.error),
        "report": await read_written_json_object(
            store_root, context_id, context=scenario
        ),
    }
    if scenario == "terminal-operation":
        facets["before"] = await _private_json(
            store_root, context_id, "command-before-wait.json"
        )
    return facets


async def _waiting_facets(
    store_root: Path, state: HostServerState, started: ContextCreated
) -> JsonObject:
    context_id = ContextId(started.context_id)
    snapshot = await wait_for_context_state(
        state,
        context_id=started.context_id,
        predicate=lambda current: bool(current.runs)
        and current.runs[-1].phase is RunPhase.WAITING,
        what="Context parks with its committed-fact wait",
    )
    run_id = snapshot.runs[-1].invocation.run_id
    run = snapshot.run(run_id)
    lane = pending_lane_from(
        state.services.runtime.contexts.artifacts_for(context_id).message_definitions
    )
    return {
        "phase": run.phase.value,
        "has_wait_reason": run.wait_reason is not None,
        "next_wake": [
            str(item)
            for item in next_step_wake_message_ids(
                snapshot,
                run,
                lane,
                state.services.runtime.contexts.artifacts_for(
                    context_id
                ).message_definitions,
            )
        ],
        "held_waits": len(_held_waits(snapshot, run_id)),
        "known_confirmation": await _private_json(
            store_root, context_id, "known-confirmation.json"
        ),
    }


async def _scenarios_observation(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    turns = tuple(turn for programs, _, _ in _SCENARIOS.values() for turn in programs)
    observation: JsonObject = {}
    async with scripted_inference(store_root, monkeypatch, turns):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                for scenario, (_, task, finishes) in _SCENARIOS.items():
                    started_result = await client.contexts.create(
                        ContextCreateRequest(
                            goal=task, spec=_spec(RunInteractionMode.NON_INTERACTIVE)
                        ),
                        idempotency_key=IdempotencyKey(f"run:{scenario}"),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    observation[scenario] = (
                        await _finished_facets(
                            store_root, state, client, started, scenario
                        )
                        if finishes
                        else await _waiting_facets(store_root, state, started)
                    )
    return observation


async def _scenario(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        "committed-fact-waits",
        lambda attempt_root: _scenarios_observation(attempt_root, monkeypatch),
    )
    facets = observation[scenario]
    assert isinstance(facets, dict)
    return facets


def _assert_succeeded(facets: JsonObject) -> JsonObject:
    assert facets["status"] == ContextGoalStatus.RETURNED.value, facets["error"]
    report = facets["report"]
    assert isinstance(report, dict)
    return report


def _assert_stays_waiting(facets: JsonObject) -> None:
    assert facets["phase"] == RunPhase.WAITING.value
    assert facets["has_wait_reason"] is True
    assert facets["next_wake"] == []
    assert facets["held_waits"] == 1
    assert facets["known_confirmation"] == {"confirmed": True}


@pytest.mark.anyio
async def test_a_non_interactive_confirmation_wait_resumes_and_reads_confirmed(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facets = await _scenario(module_temp_root, monkeypatch, "confirmation")
    assert _assert_succeeded(facets)["confirmed"] is True


@pytest.mark.anyio
async def test_an_already_terminal_operation_wait_resumes_and_reads_its_value(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facets = await _scenario(module_temp_root, monkeypatch, "terminal-operation")
    report = _assert_succeeded(facets)
    assert facets["before"] == {"stdout": "ready"}
    assert report["stdout"] == "ready"


@pytest.mark.anyio
async def test_a_different_message_stays_waiting(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _assert_stays_waiting(
        await _scenario(module_temp_root, monkeypatch, "different-message")
    )


@pytest.mark.anyio
async def test_an_unconstrained_wait_is_refused_and_reads_the_confirmation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facets = await _scenario(module_temp_root, monkeypatch, "unconstrained-wait")
    report = _assert_succeeded(facets)
    assert report["confirmed"] is True
    assert report["registered"] is False
    assert report["error_type"] == "ValueError"


@pytest.mark.anyio
async def test_an_ancient_cel_match_stays_waiting(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _assert_stays_waiting(await _scenario(module_temp_root, monkeypatch, "ancient-cel"))


@pytest.mark.anyio
async def test_request_choice_is_not_filled_under_non_interactive(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facets = await _scenario(module_temp_root, monkeypatch, "choose-one")
    assert _assert_succeeded(facets)["error_type"] == "AttributeError"


pytestmark = [
    pytest.mark.contract_family("runtime.mailbox"),
    pytest.mark.xdist_group("committed-fact-waits"),
]
