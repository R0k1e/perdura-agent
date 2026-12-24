"""An Agent whose work was done in Steps goes on with it in native inferences.

Each test copies a store the released v0.1.4 wrote while it worked in Steps,
stopped in one state, and opens it on the CodeRun path with a scripted
endpoint that keeps what it receives. The stores are kept in
`released_step_work_1`.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    post_directed_message,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.json import is_string_object_dict
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_LONG = (
    "from pathlib import Path\n"
    "with (Path(me.agentdir) / 'mark').open('a') as mark:\n"
    "    mark.write('x')\n"
    "import asyncio\n"
    "await asyncio.sleep(900)"
)
_EFFECT = (
    "from pathlib import Path\n"
    "mark = Path(me.agentdir) / 'mark'\n"
    "ran = shell.external(['/bin/sh', '-c', f'printf x >> \"{mark}\"; sleep 900'], "
    "justification='Mark the ledger.')\n"
    "print((await ran)['stdout'])"
)
_CUTS = {
    "python": _LONG,
    "effect": _EFFECT,
    "pause": _LONG,
    "cancel": _LONG,
    "last": _LONG,
}
_RETAINED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"


def _request_text(payload: object) -> str:
    """The whole text of one received model request, in prompt order."""

    assert is_string_object_dict(payload)
    messages = payload["messages"]
    assert isinstance(messages, list)
    parts: list[str] = []
    for message in messages:
        assert is_string_object_dict(message)
        content = message.get("content")
        if isinstance(content, list):
            parts.extend(
                str(block.get("text", ""))
                for block in content
                if is_string_object_dict(block)
            )
        else:
            parts.append(str(content or ""))
    return "\n".join(parts)


def _external_calls(state: ContextState) -> list[OperationRecord]:
    return [
        operation
        for operation in state.operations.operations
        if operation.request.tool_name == "shell.external"
    ]


async def _control(
    host: LaneHost, context_id: str, action: str, *, revision: int
) -> None:
    answer = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}:{action}",
        json={"expected_revision": revision},
        headers=headers(action, action),
    )
    assert answer.status_code == 200, answer.text


def _retained(store: Path, scenario: str) -> dict[str, object]:
    """Copy one retained Step-era store here and return what its capture noted."""

    retained = _RETAINED / scenario
    shutil.copytree(retained / "instance", store)
    for context in (store / "contexts").iterdir():
        # The fixture's empty owned directories have no tracked files.
        for name in ("workspace", "shared", "resources"):
            (context / name).mkdir(exist_ok=True)
    facts = json.loads((retained / "identities.json").read_text())
    assert is_string_object_dict(facts)
    return facts


def _context_of(store: Path, scenario: str) -> str:
    return str(_retained(store, scenario)["context_id"])


def _marks(store: Path) -> str:
    return "".join(path.read_text() for path in store.rglob("mark"))


async def _reached(
    host: LaneHost,
    context_id: str,
    predicate: Callable[[ContextState], bool],
    what: str,
) -> ContextState:
    """The complete state once `predicate` holds, opening the Context if needed."""

    context = ContextId(context_id)
    runtime = host_server_state(host.app).services.runtime
    # The Step of a retained store began long before this Host, so the shared
    # wait's bound on an executing Step does not apply; the whole wait has the
    # observation budget.
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await runtime.snapshot(context)
    subscription = runtime.subscribe(context)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not predicate(runtime.resident_state(context)):
                await subscription.receive()
    except TimeoutError as timeout:
        raise AssertionError(f"Context never reached {what}") from timeout
    finally:
        await subscription.aclose()
    return await runtime.snapshot(context)


def _answered(state: ContextState) -> bool:
    """No Inference is open, and no code waits to run.

    An old Run with a restart left goes on as the Inference it became, as a
    restart of the release went on with it; only a later message admits
    another.
    """

    code = state.code_runs
    return (
        bool(code.admissions)
        and code.active_inference() is None
        and not code.pending
        and all(
            item.lifecycle is not None
            and item.lifecycle.phase is not InferencePhase.QUEUED
            for item in code.admissions
        )
    )


def _stopped_run(state: ContextState) -> InferenceAdmission:
    """The one Inference the old Run became, failed by the stop."""

    run = state.code_runs.admissions[0]
    assert run.origin.run_id is not None
    assert run.lifecycle is not None
    assert run.lifecycle.phase is InferencePhase.FAILED
    return run


def _run_that_went_on(state: ContextState) -> InferenceAdmission:
    """The one Inference the old Run became, which went on and answered."""

    run = state.code_runs.admissions[0]
    assert run.origin.run_id is not None
    assert run.lifecycle is not None
    assert run.lifecycle.phase is InferencePhase.SUCCEEDED
    return run


def _code_of(state: ContextState, run: InferenceAdmission) -> list[str]:
    """The CodeRuns the Steps of the old Run became."""

    return [
        str(record.code_run_id)
        for record in state.code_runs.records
        if record.inference_id == run.origin.operation_id
    ]


async def _settled(host: LaneHost, context_id: str) -> ContextState:
    return await _reached(host, context_id, _answered, "the Agent to answer natively")


def _last(inference: QueuedInferenceServer) -> str:
    return _request_text(inference.received_payloads[-1])


async def test_the_first_native_request_holds_the_work_done_in_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # Three Steps added up, failed to open the ledger and reported.
    context_id = _context_of(store, "three_steps")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 4) as inference:
        async with open_lane_host(store) as host:
            await converse(host, context_id, "What did you just do?")
        first = _last(inference)
        async with open_lane_host(store) as host:
            await converse(host, context_id, "And before that?")
        second = _last(inference)
    order = [
        first.index(part)
        for part in (
            "Add up the ledger.",
            "total = 6 * 7",
            "the total is 42",
            "raise ValueError",
            "ValueError: the ledger is locked",
            "Reported.",
            "What did you just do?",
        )
    ]
    assert order == sorted(order)
    for text in (first, second):
        assert text.count("total = 6 * 7") == 1
        assert text.count("the total is 42") == 1


async def test_a_first_request_the_host_stops_leaves_the_old_work_in_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # Two Steps added up and reported.
    context_id = _context_of(store, "two_steps")
    async with scripted_inference(store, monkeypatch, ("Never read.",)) as inference:
        inference.hold_first_response()
        async with open_lane_host(store) as host:
            await post_directed_message(host, context_id, "What did you just do?")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.received_payloads:
                    await anyio.sleep(0.01)
        stopped = _request_text(inference.received_payloads[0])
        inference.release_first_response()
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 4) as inference:
        async with open_lane_host(store) as host:
            await _settled(host, context_id)
        asked_again = _request_text(inference.received_payloads[0])
    for text in (stopped, asked_again):
        assert text.count("total = 6 * 7") == 1
        assert text.count("the total is 42") == 1


async def test_a_call_awaiting_approval_ends_without_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The Host was killed while a command outside the sandbox awaited approval.
    context_id = _context_of(store, "awaiting_approval")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
            # The Task went on once, without the call it waited on.
            assert len(inference.received_payloads) == 1
            await converse(host, context_id, "Where are you?")
        request = _last(inference)
    _run_that_went_on(state)
    (external,) = _external_calls(state)
    assert external.outcome is OperationOutcome.CANCELLED
    assert "Mark the ledger." in request
    assert _marks(store) == ""


async def test_a_run_past_its_last_recovery_fails_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The Host was killed while a Step's code ran; no recovery is left to it.
    context_id = _context_of(store, "killed_last")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            failed = await _settled(host, context_id)
            assert len(failed.code_runs.admissions) == 1
            _stopped_run(failed)
            assert not inference.received_payloads
            await converse(host, context_id, "Where are you?")
        request = _last(inference)
    assert "await asyncio.sleep(900)" in request
    assert _marks(store) == "x"


@pytest.mark.parametrize("cut", ["python", "effect"])
async def test_interrupted_code_is_answered_without_running_again(
    cut: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The Host was killed while a Step's code ran.
    context_id = _context_of(store, f"killed_{cut}")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            stopped = await _settled(host, context_id)
            # The Task went on once and read that its code was interrupted.
            assert len(inference.received_payloads) == 1
            await converse(host, context_id, "Where are you?")
            state = await _settled(host, context_id)
        request = _last(inference)
    run = _run_that_went_on(stopped)
    assert len(_code_of(state, run)) == 1
    assert len(inference.received_payloads) == 2
    assert _marks(store) == "x"
    assert "Add up the ledger." in request
    assert _CUTS[cut].splitlines()[-1] in request
    if cut == "effect":
        assert OperationOutcome.OUTCOME_UNKNOWN in {
            operation.outcome for operation in _external_calls(state)
        }


async def test_a_run_between_two_steps_is_answered_from_its_own_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The Host stopped while a Step ran; the Step finished its first part as
    # the Host stopped, so its Run ended between two Steps.
    context_id = _context_of(store, "stopped_between_steps")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            stopped = await _settled(host, context_id)
            await converse(host, context_id, "Where are you?")
        # The Task went on once from its own input, then answered the message.
        request, _ = map(_request_text, inference.received_payloads)
    assert len(_code_of(stopped, _run_that_went_on(stopped))) == 1
    assert "Add up the ledger." in request
    assert "the first part is done" in request


async def test_a_step_whose_model_never_answered_is_answered_natively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The Host stopped while the model of a Step had not answered.
    context_id = _context_of(store, "model_never_answered")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            stopped = await _settled(host, context_id)
            # The Task went on and asked its model again.
            assert len(inference.received_payloads) == 1
            await converse(host, context_id, "Where are you?")
        assert "Add up the ledger." in _last(inference)
    assert len(_code_of(stopped, _run_that_went_on(stopped))) == 1


@pytest.mark.parametrize(
    ("control", "ended"),
    [("pause", InferencePhase.PAUSED), ("cancel", InferencePhase.CANCELLED)],
)
async def test_a_controlled_run_ends_as_it_was_asked_to(
    control: str,
    ended: InferencePhase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = tmp_path / "instance"
    # The Host was killed after the control reached a Step's running code.
    context_id = _context_of(store, f"killed_{control}")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            stopped = await _settled(host, context_id)
            run = stopped.code_runs.admissions[0]
            assert run.lifecycle is not None
            assert run.lifecycle.phase is ended
            assert not inference.received_payloads
            if control == "pause":
                await _control(host, context_id, "resume", revision=1)
            await converse(host, context_id, "Where are you?")
            state = await _settled(host, context_id)
        request = _last(inference)
    # The old Run keeps the end it was asked for; a native Inference answered
    # the later message.
    assert state.code_runs.admissions[0] == run
    answer = state.code_runs.admissions[-1]
    assert answer.lifecycle is not None
    assert answer.lifecycle.phase is InferencePhase.SUCCEEDED
    # No code ran for the old Run after the Host reopened.
    assert _code_of(state, run) == _code_of(stopped, run)
    assert "await asyncio.sleep(900)" in request
    assert _marks(store) == "x"
