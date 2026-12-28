"""A later execution of a Context reads the namespace an earlier one bound.

Each case drives the public HTTP and SDK boundary on a temporary Instance: a
first execution runs, a directed message to the same Context admits the next
one, and what that execution started from is read back through the requests
the model was sent, the CodeRun settlements and the Context's own directories.
A new Host restores the namespace from its latest readable commit, and the
first CodeRun on it is told what could not be restored.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcome, RunOutcomeStatus, run_outcome
from helpers.context_view import InferenceReadFacts
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.historical_step_text import folded_stdout_path
from helpers.host_context_observation import (
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.package_cache import LocalDistributionWheels, install_wheels_and_wait_turn
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_environment_root,
    context_namespace_root,
    context_runtime_root,
    context_shared_root,
    context_workspace_root,
)
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.runtime.retained_directory import reconcile_retained_children
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    context_namespace_generations_root,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicContextControlRequest,
)
from perdura.sdk import (
    ContextId as SDKContextId,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


@pytest.mark.anyio
async def test_reducer_bearing_values_are_restored_only_in_the_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    bind = execute_python_turn(
        "Bind a value with executable reconstruction.",
        """import os
import sys
# Read back as proof the later Run is a fresh process; PIDs cannot show that
# inside the sandbox's private PID namespace.
sys.namespace_binder_marker = True
class Reduction:
    def __reduce__(self):
        return (eval, ("{'decoded_pid': __import__('os').getpid()}",))
value = Reduction()
bound_pid = os.getpid()
{'bound': True}  # perdura-test: report returned""",
    )
    read = execute_python_turn(
        "Read the value restored from the previous Run.",
        "report = {'value': value, 'pid': os.getpid(), 'bound_pid': bound_pid, "
        "'fresh_process': not hasattr(__import__('sys'), 'namespace_binder_marker')}\n"
        + written_report_return(),
    )
    async with scripted_inference(store_root, monkeypatch, (bind, read)):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "bind a reducer")
            assert first.status is RunOutcomeStatus.RETURNED, first.error
        async with open_lane_host(store_root) as host:
            later, output = await _follow_up(
                host, str(first.context_id), "Read the value."
            )
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert isinstance(output, dict)
            assert output["value"] == {"decoded_pid": output["pid"]}
            assert output["pid"] != os.getpid()
            assert output["fresh_process"] is True


# An Agent environment starts empty: the first Run installs pandas from local
# wheels before it binds the frame, and drops the install Handle so the later
# Run restores only the frame.
_BIND_FRAME = execute_python_turn(
    "Binding the revenue frame.",
    "del installing\nimport pandas\ndf = pandas.DataFrame({'revenue': [3, 5]})",
)
_RETURN_ROWS = execute_python_turn(
    "Returning the row count.",
    'report = {"rows": len(df)}\nreport  # perdura-test: report returned',
)
_FAIL = execute_python_turn("Failing after binding.", 'raise ValueError("stop here")')
_SLEEP_CODE = "import asyncio\nawait asyncio.sleep(3600)"
_SLEEP = execute_python_turn("Waiting for a long time.", _SLEEP_CODE)


def _request(task: str) -> ContextCreateRequest:
    return ContextCreateRequest(
        instructions=task,
        spec=ContextCreateSpec(
            model_id=SCRIPTED_MODEL_ID,
            mcp_servers=(),
        ),
    )


async def _execute(host: LaneHost, task: str) -> RunOutcome:
    created = await host.sdk.contexts.create(
        _request(task), idempotency_key=IdempotencyKey(f"context:{task}")
    )
    assert isinstance(created, Success), created
    return await _outcome(host, str(created.unwrap().context_id))


async def _outcome(host: LaneHost, context_id: str) -> RunOutcome:
    ended = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: run_outcome(snapshot).status
        is not RunOutcomeStatus.PENDING,
        what="the Context's Run to end",
    )
    return run_outcome(ended)


async def _run_ids(host: LaneHost, context_id: str) -> tuple[str, ...]:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
    assert response.status_code == 200, response.text
    return tuple(item["inference_id"] for item in response.json()["items"])


async def _say(host: LaneHost, context_id: str, text: str) -> InferenceReadFacts:
    before = frozenset(await _run_ids(host, context_id))
    channel = operator_channel_id(ContextId(context_id))
    posted = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/{channel}/messages",
        json={"message": text},
        headers=headers(text, text),
    )
    assert posted.status_code == 200, posted.text
    settled = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: any(
            str(fact.inference_id) not in before and fact.phase in SETTLED_PHASES
            for fact in snapshot.inference_facts
        ),
        what="the message-admitted execution to settle",
    )
    later = next(
        fact for fact in settled.inference_facts if str(fact.inference_id) not in before
    )
    assert later.phase is RunPhase.SUCCEEDED, (
        later.error.developer.summary if later.error is not None else None
    )
    return later


async def _follow_up(
    host: LaneHost, context_id: str, text: str
) -> tuple[InferenceReadFacts, JsonObject]:
    later = await _say(host, context_id, text)
    report = await host.read(
        read_written_json_object,
        ContextId(context_id),
        context="follow-up namespace report",
    )
    return later, report


async def _settled_since(
    host: LaneHost, context_id: str, before: int
) -> tuple[CodeRunSettlement, ...]:
    """The CodeRun settlements committed after the first `before` ones."""

    state = await host.read(read_test_context_state, ContextId(context_id))
    return tuple(state.code_run_ends[before:])


async def _settled_count(host: LaneHost, context_id: str) -> int:
    state = await host.read(read_test_context_state, ContextId(context_id))
    return len(state.code_run_ends)


def _restore_notes(settled: tuple[CodeRunSettlement, ...]) -> tuple[str, ...]:
    """What the first CodeRun on a restored namespace was told."""

    assert settled, "no CodeRun settled after the restore"
    return settled[0].context_notes


def _opening_request(payloads: Sequence[object], text: str) -> str:
    """The first request that carried `text`, as JSON."""

    for payload in payloads:
        rendered = json.dumps(payload)
        if text in rendered:
            return rendered
    raise AssertionError(f"no request carried {text!r}")


def _corrupt_manifest(generation: Path) -> None:
    """Make one generation's manifest unreadable without touching another's.

    A generation hard-links the files it shares with the one it continued, so
    the corrupt manifest is a new file rather than the shared one rewritten.
    """

    manifest = generation / "manifest.json"
    manifest.unlink()
    manifest.write_text("{}", encoding="utf-8")


def _generation_names(root: Path) -> frozenset[str]:
    if not root.is_dir():
        return frozenset()
    return frozenset(
        child.name
        for child in root.iterdir()
        if child.is_dir() and not child.name.startswith(".")
    )


@pytest.mark.anyio
@pytest.mark.environment_install
@pytest.mark.parametrize("first_outcome", ["returned", "failed", "cancelled"])
async def test_a_later_run_reads_what_an_earlier_run_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_distribution_wheels: LocalDistributionWheels,
    first_outcome: str,
) -> None:
    store_root = tmp_path / "instance"
    install_pandas = install_wheels_and_wait_turn(
        local_distribution_wheels.closure("pandas")
    )
    first_turns: tuple[ScriptedTurn, ...] = {
        "returned": (install_pandas, _BIND_FRAME, _RETURN_ROWS),
        "failed": (install_pandas, _BIND_FRAME, _FAIL, "The code failed."),
        # The cancelled code's settlement wakes the model once more.
        "cancelled": (install_pandas, _BIND_FRAME, _SLEEP, "Stopped."),
    }[first_outcome]
    read_total = execute_python_turn(
        "Reading the total from the frame an earlier execution bound.",
        'report = {"total": int(df.revenue.sum())}\n' + written_report_return(),
    )
    async with scripted_inference(
        store_root, monkeypatch, (*first_turns, read_total)
    ) as inference:
        async with open_lane_host(store_root) as host:
            started = await host.sdk.contexts.create(
                _request(f"bind then {first_outcome}"),
                idempotency_key=IdempotencyKey(f"run:bind-then-{first_outcome}"),
            )
            assert isinstance(started, Success), started
            context_id = str(started.unwrap().context_id)
            if first_outcome == "cancelled":
                # The frame is bound; the code after it is still running.
                running = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda snapshot: (
                        len(snapshot.code_run_ends) >= 2 and bool(snapshot.running_code)
                    ),
                    what="the sleeping CodeRun after the bound frame",
                )
                cancelled = await host.sdk.contexts.cancel(
                    SDKContextId(context_id),
                    PublicContextControlRequest(
                        expected_revision=running.record.control_revision
                    ),
                    idempotency_key=IdempotencyKey("context:bind-then-wait-cancel"),
                )
                assert isinstance(cancelled, Success), cancelled
                # A message posted before the woken inference ends could be
                # taken for its input.
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda snapshot: (
                        [fact.phase for fact in snapshot.inference_facts]
                        == [RunPhase.CANCELLED, RunPhase.SUCCEEDED]
                    ),
                    what="the inference that the cancelled code's end woke",
                )
            else:
                await _outcome(host, context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: not snapshot.running_code,
                what="every CodeRun of the first execution to settle",
            )
            before = await _settled_count(host, context_id)
            later, later_report = await _follow_up(
                host, context_id, "What is the total revenue?"
            )
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert later_report == {"total": 8}
            opening = _opening_request(
                inference.received_payloads, "What is the total revenue?"
            )
            assert "[var:df]" in opening, opening[-2000:]
            assert _restore_notes(await _settled_since(host, context_id, before)) == ()


_BIND_X = execute_python_turn("Binding x.", "x = 1")
_CREATE_CHILD = execute_python_turn(
    "Starting a child that reports whether it sees x.",
    """child = await agents.create("Report whether x is bound.")
{"child_id": str(child.context_id)}""",
)
_CHILD_PROBE = execute_python_turn(
    "Reporting whether x is bound.",
    """try:
    seen = x
except NameError:
    seen = None
{"seen": seen, "context_id": me.context_id}""",
)


@pytest.mark.anyio
async def test_a_child_context_starts_without_its_parents_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    # Each Context's turns are routed by its instructions: the parent and its
    # child ask at the same time.
    parent_route = "probe a child"
    child_route = "Report whether x is bound."
    with GoalRoutedInferenceServer() as inference:
        for turn in (_BIND_X, _CREATE_CHILD, "The child is started."):
            inference.enqueue_for(parent_route, turn)
        for turn in (_CHILD_PROBE, "Reported."):
            inference.enqueue_for(child_route, turn)
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            parent = await _execute(host, "probe a child")
            assert parent.status is RunOutcomeStatus.RETURNED, parent.error
            assert isinstance(parent.output, dict), parent.output
            child_id = parent.output["child_id"]
            assert isinstance(child_id, str)
            assert child_id != str(parent.context_id)
            child = await _outcome(host, child_id)
            assert child.status is RunOutcomeStatus.RETURNED, child.error
            assert child.output == {"seen": None, "context_id": child_id}


# A generator cannot be saved with the namespace, so a restore cannot bind it.
_OPEN_HANDLES = execute_python_turn(
    "Opening a WorkItem and a generator.",
    'pending = (n for n in range(3))\nw = await work.create(goal="Track the follow-up", refs=[], done_when=["It is done."])\nawait w.cancel()\nmarker = "kept"\n{"opened": True}  # perdura-test: report returned',
)
_READ_HANDLES = execute_python_turn(
    "Reading the WorkItem an earlier execution opened.",
    'report = {"marker": marker, "work_goal": w.goal, "pending": "pending" in globals()}\n'
    + written_report_return(),
)


@pytest.mark.anyio
async def test_a_restore_states_every_name_it_could_not_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_OPEN_HANDLES, _READ_HANDLES)
    ) as inference:
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "open a WorkItem")
            assert first.status is RunOutcomeStatus.RETURNED, first.error
            context_id = str(first.context_id)
        # A new Host restores the namespace from its latest commit.
        before_restart = inference.request_count
        async with open_lane_host(store_root) as host:
            before = await _settled_count(host, context_id)
            later, later_report = await _follow_up(host, context_id, "How is it going?")
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert later_report == {
                "marker": "kept",
                "work_goal": "Track the follow-up",
                "pending": False,
            }
            notes = _restore_notes(await _settled_since(host, context_id, before))
            first_request = inference.received_payloads[before_restart]
            assert isinstance(first_request, dict)
            messages = first_request["messages"]
            assert isinstance(messages, list)
            text = "\n".join(str(item["content"]) for item in messages)
            losses = text.partition("[Namespace Recovery]")[2].partition("\n[")[0]
            assert "pending" in losses
            assert "marker" not in losses
            assert any("pending" in note for note in notes), notes
            assert not any("marker" in note for note in notes), notes


@pytest.mark.anyio
async def test_an_unreadable_head_starts_empty_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    probe = execute_python_turn(
        "Reporting what is bound.",
        'try:\n    seen = df\nexcept NameError:\n    seen = None\nreport = {"seen": seen is not None}\n'
        + written_report_return(),
    )
    bind = execute_python_turn("Binding a small value.", "df = [3, 5]")
    async with scripted_inference(store_root, monkeypatch, (bind, _RETURN_ROWS, probe)):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "bind and return")
            assert first.status is RunOutcomeStatus.RETURNED, first.error
            context_id = str(first.context_id)
        context = ContextId(context_id)
        heads = _generation_names(context_namespace_root(store_root, context))
        assert len(heads) == 1
        (head,) = heads
        manifest = context_namespace_root(store_root, context) / head
        _corrupt_manifest(manifest)
        reconcile_retained_children(
            instance_cache_root(store_root) / CONTEXT_RUNTIME_CACHE_AREA,
            frozenset(),
        )
        async with open_lane_host(store_root) as host:
            before = await _settled_count(host, context_id)
            later, later_report = await _follow_up(
                host, context_id, "Is the frame still there?"
            )
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert later_report == {"seen": False}
            notes = _restore_notes(await _settled_since(host, context_id, before))
            assert any("empty" in note for note in notes), notes


def _environment_receipt(store_root: Path, context: ContextId) -> Path:
    environment = context_environment_root(store_root, context)
    return environment.parent / f".{environment.name}-birth.json"


@pytest.mark.anyio
async def test_the_code_on_a_replaced_environment_is_told_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    first_turn = execute_python_turn("Binding a value.", "df = [3, 5]")
    read = execute_python_turn(
        "Reading the value.", 'report = {"seen": df}\n' + written_report_return()
    )
    async with scripted_inference(
        store_root, monkeypatch, (first_turn, _RETURN_ROWS, read)
    ):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "bind and return")
            assert first.status is RunOutcomeStatus.RETURNED, first.error
            context_id = str(first.context_id)
        _environment_receipt(store_root, ContextId(context_id)).unlink()
        async with open_lane_host(store_root) as host:
            before = await _settled_count(host, context_id)
            _, report = await _follow_up(host, context_id, "What is the value?")
            assert report == {"seen": [3, 5]}
            notes = _restore_notes(await _settled_since(host, context_id, before))
            assert any("may be missing" in note for note in notes), notes


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("unread", "told"),
    [
        ("the namespace", "The saved namespace could not be read"),
        ("the environment", "Its Python environment is there and could not be read"),
    ],
)
async def test_what_cannot_be_read_now_is_kept_and_used_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unread: str, told: str
) -> None:
    store_root = tmp_path / "instance"
    bind_older = execute_python_turn("Binding a first value.", "df = [0]")
    bind = execute_python_turn("Binding the value.", "df = [3, 5]")
    read = execute_python_turn(
        "Reading the value.",
        'report = {"seen": df}\n' + written_report_return(),
    )
    async with scripted_inference(
        store_root,
        monkeypatch,
        (bind_older, bind, _RETURN_ROWS, read, read),
    ) as inference:
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "bind and return")
            assert first.status is RunOutcomeStatus.RETURNED, first.error
            context_id = str(first.context_id)
        root = context_namespace_root(store_root, ContextId(context_id))
        (head,) = _generation_names(root)
        manifest = (
            root / head / "manifest.json"
            if unread == "the namespace"
            else _environment_receipt(store_root, ContextId(context_id))
        )
        aside = tmp_path / "aside.json"
        manifest.rename(aside)
        manifest.symlink_to(manifest)
        async with open_lane_host(store_root) as host:
            before = await _settled_count(host, context_id)
            asked = inference.request_count
            await _say(host, context_id, "What is the value?")
            # The model has heard of the failure and said so.
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: (
                    inference.request_count == asked + 2
                    and all(
                        fact.phase in SETTLED_PHASES
                        for fact in snapshot.inference_facts
                    )
                ),
                what="the answer to the code that could not start",
            )
            (failed,) = await _settled_since(host, context_id, before)
            assert failed.outcome is CodeRunOutcome.INTERRUPTED
            assert told in json.dumps(inference.received_payloads)
            assert _generation_names(root) == {head}
            manifest.unlink()
            aside.rename(manifest)
            _, report = await _follow_up(host, context_id, "And now?")
            assert report == {"seen": [3, 5]}


_WRITE_MODULE = execute_python_turn(
    "Writing a module and binding an instance of its class.",
    """import sys
from pathlib import Path
(Path(me.workspace) / "helpers_row.py").write_text("class Row:\\n    value = 7\\n")
sys.path.insert(0, str(me.workspace))
import helpers_row
r = helpers_row.Row()
first_workspace = str(me.workspace)""",
)
_RETURN_MODULE = execute_python_turn(
    "Returning.", 'report = {"bound": True}\nreport  # perdura-test: report returned'
)
_READ_MODULE = execute_python_turn(
    "Reading the instance whose class an earlier Run wrote.",
    'report = {"value": r.value, "same": first_workspace == str(me.workspace)}\n'
    + written_report_return(),
)


@pytest.mark.anyio
async def test_the_workspace_and_its_modules_belong_to_the_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_WRITE_MODULE, _RETURN_MODULE, _READ_MODULE)
    ):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "write a module")
            assert first.status is RunOutcomeStatus.RETURNED, first.error
            context_id = str(first.context_id)
            module = (
                context_workspace_root(store_root, ContextId(context_id))
                / "helpers_row.py"
            )
            assert module.is_file()
            later, later_report = await _follow_up(
                host, context_id, "What is the row value?"
            )
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert later_report == {"value": 7, "same": True}


_DEFINE_TOTAL = execute_python_turn(
    "Defining a function.",
    "def total(frame):\n    return sum(frame)\n",
)
_RETURN_DEFINED = execute_python_turn(
    "Returning.", 'report = {"defined": True}\nreport  # perdura-test: report returned'
)
_RETURN_DEFINED_AFTER_FAILURE = execute_python_turn(
    "Finishing the later execution.",
    'report = {"defined": True}\n' + written_report_return(),
)
_INSPECT_TOTAL = execute_python_turn(
    "Inspecting the function an earlier Run defined.",
    'shown = await man("total")',
)
_RETURN_SHOWN = execute_python_turn(
    "Returning what man showed.",
    'report = {"source": str(shown)}\n' + written_report_return(),
)


@pytest.mark.anyio
async def test_a_carried_function_shows_its_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_DEFINE_TOTAL, _RETURN_DEFINED, _INSPECT_TOTAL, _RETURN_SHOWN),
    ):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "define a function")
            assert first.status is RunOutcomeStatus.RETURNED, first.error
            context_id = str(first.context_id)
            later, later_report = await _follow_up(host, context_id, "Show me total.")
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert isinstance(later_report, dict)
            assert "def total(frame):" in str(later_report["source"])


_PRINT_AND_BIND = execute_python_turn(
    "Printing and binding a value.",
    'print("kept output")\nvalue = 41',
)
_READ_VALUE = execute_python_turn(
    "Reading the value.",
    'report = {"value": value + 1}\n' + written_report_return(),
)


@pytest.mark.anyio
async def test_removing_the_cache_root_loses_no_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_PRINT_AND_BIND, _RETURN_DEFINED, _READ_VALUE),
    ):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "print and bind")
            assert first.status is RunOutcomeStatus.RETURNED, first.error
        context = ContextId(str(first.context_id))
        stdout = folded_stdout_path(context_shared_root(store_root, context), 0)
        recorded_stdout = stdout.read_bytes() if stdout.exists() else None
        environment = context_environment_root(store_root, context)
        assert (environment / ".venv").is_dir()
        assert context_runtime_root(store_root, context).is_relative_to(
            instance_cache_root(store_root)
        )
        reconcile_retained_children(instance_cache_root(store_root), frozenset())
        async with open_lane_host(store_root) as host:
            later, later_report = await _follow_up(
                host, str(context), "What is the value plus one?"
            )
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert later_report == {"value": 42}
        assert (environment / ".venv").is_dir()
        if recorded_stdout is not None:
            assert stdout.read_bytes() == recorded_stdout


_READ_MARKER = execute_python_turn(
    "Reading the marker.",
    'report = {"marker": marker}\n' + written_report_return(),
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds only one namespace scalar assignment; the interpolated integer is the fixed generation-test index, with no installer or process invocation.",
)
def _bind_marker_step(index: int) -> ExecutePythonTurn:
    return execute_python_turn(f"Binding marker {index}.", f"marker = {index}")


_BIND_STEPS = tuple(_bind_marker_step(index) for index in range(5))
_KILL_PROCESS = execute_python_turn(
    "Ending the process.",
    "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)",
)


@pytest.mark.anyio
async def test_a_context_keeps_its_newest_two_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            *_BIND_STEPS,
            _RETURN_DEFINED,
            _BIND_STEPS[0],
            _RETURN_DEFINED_AFTER_FAILURE,
            _KILL_PROCESS,
            _READ_MARKER,
        ),
    ):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "bind five markers")
            assert first.status is RunOutcomeStatus.RETURNED, first.error
            context = ContextId(str(first.context_id))
            namespace_root = context_namespace_root(store_root, context)
            cache = context_namespace_generations_root(store_root, context)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not (
                    len(_generation_names(namespace_root)) == 1
                    and len(_generation_names(cache)) == 1
                ):
                    await anyio.sleep(0.05)
            first_demoted = _generation_names(cache)
            second, _second_report = await _follow_up(
                host, str(context), "Bind once more."
            )
            assert second.phase is RunPhase.SUCCEEDED, second.error
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not (
                    len(_generation_names(namespace_root)) == 1
                    and len(_generation_names(cache)) == 1
                    and _generation_names(cache) != first_demoted
                ):
                    await anyio.sleep(0.05)
            # With the head unreadable, the process that replaces a dead one
            # restores the generation before it.
            (head,) = _generation_names(namespace_root)
            _corrupt_manifest(namespace_root / head)
            before = await _settled_count(host, str(context))
            third, third_report = await _follow_up(
                host, str(context), "Read the marker."
            )
            assert third.phase is RunPhase.SUCCEEDED, third.error
            assert third_report == {"marker": 0}
            settled = await _settled_since(host, str(context), before)
            notes = tuple(note for item in settled for note in item.context_notes)
            assert any("could not be read" in note for note in notes), notes


@pytest.mark.anyio
async def test_underscore_names_survive_later_code_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    turns = (
        execute_python_turn(
            "Bind temporary and durable names.",
            "_underscored = 42\nkept_name = 7",
        ),
        execute_python_turn(
            "Observe the live names after waking.",
            'report = {"temporary": _underscored, "durable": kept_name}\nreport  # perdura-test: report returned',
        ),
        execute_python_turn(
            "Observe the names after recovery.",
            'report = {"temporary": _underscored, "durable": kept_name}\n'
            + written_report_return(),
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "Observe underscore name lifetime")
            assert first.output == {"temporary": 42, "durable": 7}, first.error
        async with open_lane_host(store_root) as host:
            _later, report = await _follow_up(
                host, str(first.context_id), "Read the recovered names."
            )
            assert report == {"temporary": 42, "durable": 7}
