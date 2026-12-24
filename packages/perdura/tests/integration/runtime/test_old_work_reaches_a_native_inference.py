"""An Agent whose work was done in Steps goes on with it in native inferences.

Each test copies a store a Host wrote while it worked in Steps, stopped in one
state, and opens it on the CodeRun path with a scripted endpoint that keeps
what it receives. The stores are retained in `step_era_work_1`, written by the
Step runtime at the commit its provenance names.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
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
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.json import is_string_object_dict
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.released_upgrade.retired import stored_under
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.partitions.section import (
    CONTEXT_SECTION_ENTRY,
    CONTEXT_SECTIONS_HEAD,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import original_invocation
from perdura.kernel.messaging.actor_current_state import digest_partition_rows
from perdura.kernel.run.final_failure import awaits_system_recovery
from perdura.kernel.run.models import SETTLED_RUN_PHASES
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
_RETAINED = Path(__file__).parents[2] / "fixtures/persisted/step_era_work_1"
_OPEN = frozenset({RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING})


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


def _forget_sections(store: Path, context_id: str) -> None:
    """Leave the store as a release without context sections wrote it."""

    partitions = (
        stored_under(CONTEXT_SECTIONS_HEAD),
        stored_under(CONTEXT_SECTION_ENTRY),
    )
    with sqlite3.connect(context_store_path(store, ContextId(context_id))) as database:
        database.execute(
            "DELETE FROM actor_state_record WHERE partition IN (?, ?)", partitions
        )
        database.execute(
            "DELETE FROM actor_state_partition WHERE partition IN (?, ?)", partitions
        )
        database.execute(
            "UPDATE actor_state_root SET root_sha256 = ?",
            (
                digest_partition_rows(
                    tuple(
                        database.execute(
                            "SELECT partition, record_count, last_changed_position "
                            "FROM actor_state_partition ORDER BY partition"
                        )
                    )
                ),
            ),
        )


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
    """The old work ended for good, or the latest native Inference has ended.

    A native Inference is no Run: the Step-era Run keeps the phase it ended in.
    """

    if any(run.phase in _OPEN for run in state.runs):
        return False
    code = state.code_runs
    if code.admissions:
        lifecycle = code.admissions[-1].lifecycle
        return (
            code.active_inference() is None
            and not code.pending
            and lifecycle is not None
            and lifecycle.phase is not InferencePhase.QUEUED
        )
    latest = state.runs[-1]
    return latest.phase in SETTLED_RUN_PHASES - {
        RunPhase.PAUSED
    } and not awaits_system_recovery(latest)


def _answer_of_the_failed_run(state: ContextState) -> InferenceAdmission:
    """The one native Inference that answered the Step-era Run that failed."""

    (failed,) = state.runs
    assert failed.phase is RunPhase.FAILED
    (answer,) = state.code_runs.admissions
    assert answer.lifecycle is not None
    assert answer.lifecycle.phase is InferencePhase.SUCCEEDED
    # It answers what the Run was started for.
    assert (
        answer.origin.input_message_id
        == original_invocation(state, failed).input_message_id
    )
    return answer


async def _settled(host: LaneHost, context_id: str) -> ContextState:
    return await _reached(host, context_id, _answered, "the Agent to answer natively")


def _last(inference: QueuedInferenceServer) -> str:
    return _request_text(inference.received_payloads[-1])


@pytest.mark.parametrize("sections", ["absent", "kept"])
async def test_the_first_native_request_holds_the_work_done_in_steps(
    sections: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # Three Steps added up, failed to open the ledger and reported.
    context_id = _context_of(store, "three_steps")
    if sections == "absent":
        _forget_sections(store, context_id)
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


async def test_old_work_joins_what_an_agent_already_wrote_natively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # A native inference kept a note before two Steps added up and reported;
    # the capture noted the tail that inference left.
    facts = _retained(store, "native_then_steps")
    context_id = str(facts["context_id"])
    native_tail = facts["native_tail"]
    assert isinstance(native_tail, list)
    earlier = [tuple(entry) for entry in native_tail]
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 4) as inference:
        async with open_lane_host(store) as host:
            await converse(host, context_id, "What did you just do?")
            after = await _reached(host, context_id, lambda _: True, "its state")
        request = _last(inference)
    now = [(entry.id, entry.text) for entry in after.context_sections.tail]
    assert [entry for entry in now if entry in earlier] == earlier
    parts = (
        "The ledger is blue.",
        "total = 6 * 7",
        "the total is 42",
        "Reported.",
        "What did you just do?",
    )
    places = [request.rindex(part) for part in parts]
    assert places == sorted(places)


async def test_a_call_awaiting_approval_ends_without_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The Host was killed while a command outside the sandbox awaited approval.
    context_id = _context_of(store, "awaiting_approval")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
        (request,) = map(_request_text, inference.received_payloads)
    (external,) = _external_calls(state)
    assert external.outcome is OperationOutcome.CANCELLED
    assert "shell.external: not started" in request
    assert _marks(store) == ""


async def test_a_run_past_its_last_recovery_fails_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The Host was killed while a Step's code ran; no recovery is left to it.
    context_id = _context_of(store, "killed_last")
    write_runtime_overlay(store, {"execution": {"max_system_recovery_restarts": 0}})
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            failed = await _settled(host, context_id)
            assert [run.phase for run in failed.runs] == [RunPhase.FAILED]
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
            state = await _settled(host, context_id)
        request = _last(inference)
    _answer_of_the_failed_run(state)
    assert len(state.runs[0].step_ids) == 1
    assert len(inference.received_payloads) == 1
    assert _marks(store) == "x"
    assert "Add up the ledger." in request
    assert _CUTS[cut].splitlines()[-1] in request
    if cut == "effect":
        assert OperationOutcome.OUTCOME_UNKNOWN in {
            operation.outcome for operation in _external_calls(state)
        }
        assert "shell.external: outcome_unknown" in request


async def test_a_run_between_two_steps_is_answered_from_its_own_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The Host stopped while a Step ran; the Step finished its first part as
    # the Host stopped, so its Run ended between two Steps.
    context_id = _context_of(store, "stopped_between_steps")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
        (request,) = map(_request_text, inference.received_payloads)
    _answer_of_the_failed_run(state)
    assert len(state.steps) == 1
    assert "Add up the ledger." in request
    assert request.count("the first part is done") == 2
    # Its own input is what is answered, not the report of its last Step.
    posted = state.communication.all_messages()[0].message_id
    assert str(posted) in request.rpartition("[Input]")[2]


async def test_a_step_whose_model_never_answered_is_answered_natively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # The Host stopped while the model of a Step had not answered.
    context_id = _context_of(store, "model_never_answered")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
        assert "Add up the ledger." in _last(inference)
    _answer_of_the_failed_run(state)
    assert len(state.runs[0].step_ids) == 1


@pytest.mark.parametrize(
    ("control", "ended"),
    [("pause", RunPhase.PAUSED), ("cancel", RunPhase.CANCELLED)],
)
async def test_a_controlled_run_ends_as_it_was_asked_to(
    control: str,
    ended: RunPhase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = tmp_path / "instance"
    # The Host was killed after the control reached a Step's running code.
    context_id = _context_of(store, f"killed_{control}")
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            stopped = await _reached(
                host,
                context_id,
                lambda state: state.runs[0].phase not in _OPEN,
                "the controlled Run to end",
            )
            assert stopped.runs[0].phase is ended
            assert not inference.received_payloads
            if control == "pause":
                await _control(host, context_id, "resume", revision=1)
            await converse(host, context_id, "Where are you?")
            state = await _settled(host, context_id)
        request = _last(inference)
    # The Step-era Run keeps the end it was asked for; a native Inference
    # answered the later message.
    assert [run.phase for run in state.runs] == [ended]
    answer = state.code_runs.admissions[-1]
    assert answer.lifecycle is not None
    assert answer.lifecycle.phase is InferencePhase.SUCCEEDED
    assert len(state.runs[0].step_ids) == 1
    assert "await asyncio.sleep(900)" in request
    assert _marks(store) == "x"
