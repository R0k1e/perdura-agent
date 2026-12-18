"""A later Run of a Context reads the namespace an earlier Run of it bound.

Each case drives the public HTTP and SDK boundary on a temporary Instance: a
first Run is executed, a directed message to the same Context admits the next
one, and what that Run's first Step started from is read back through the
recorded Step context, the Run result and the Context's own directories.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path

import anyio
import pytest
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import (
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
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
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
)
from perdura.contracts.dashboard.steps import DashboardStepFullContextView
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_environment_root,
    context_namespace_root,
    context_runtime_root,
    context_shared_root,
    context_workspace_root,
    folded_stdout_path,
)
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.runtime.retained_directory import reconcile_retained_children
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    context_namespace_generations_root,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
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

pytestmark = pytest.mark.contract_family("runtime.namespace")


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
return {'bound': True}""",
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
            assert first.status is ContextGoalStatus.RETURNED, first.error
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
    "Returning the row count.", 'report = {"rows": len(df)}\nreturn report'
)
_FAIL = execute_python_turn("Failing after binding.", 'raise RunFailed("stop here")')
_WATCH = execute_python_turn(
    "Binding the frame and waiting for a text file.",
    """del installing
import pandas
df = pandas.DataFrame({'revenue': [3, 5]})
await events.subscribe(
    source=events.source.file.watch(["*.txt"], changes=["created"]),
    action=events.action.msg(text="a text file arrived"),
)""",
)
_SUSPEND = execute_python_turn("Waiting.", "await suspend()")


def _request(task: str) -> ContextCreateRequest:
    return ContextCreateRequest(
        goal=task,
        spec=ContextCreateSpec(
            model_id=SCRIPTED_MODEL_ID,
            mcp_servers=(),
        ),
    )


async def _execute(host: LaneHost, task: str) -> ContextCompletionReport:
    created = await host.sdk.contexts.create(
        _request(task), idempotency_key=IdempotencyKey(f"context:{task}")
    )
    assert isinstance(created, Success), created
    context_id = created.unwrap().context_id
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: snapshot.record.goal_outcome is not None,
        what="the Context goal outcome",
    )
    result = await host.sdk.contexts.completion(SDKContextId(context_id))
    assert isinstance(result, Success), result
    return result.unwrap()


async def _run_ids(host: LaneHost, context_id: str) -> tuple[str, ...]:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/runs")
    assert response.status_code == 200, response.text
    return tuple(item["run_id"] for item in response.json()["items"])


async def _follow_up(
    host: LaneHost, context_id: str, text: str
) -> tuple[RunRecord, JsonObject]:
    before = frozenset(await _run_ids(host, context_id))
    original_goal = (
        host_server_state(host.app)
        .services.runtime.resident_state(ContextId(context_id))
        .record.goal_outcome
    )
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
            str(run.invocation.run_id) not in before
            and run.phase in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED}
            for run in snapshot.runs
        ),
        what="the message-admitted execution to settle",
    )
    later = next(
        run for run in settled.runs if str(run.invocation.run_id) not in before
    )
    assert later.phase is RunPhase.SUCCEEDED, (
        later.error.developer.summary if later.error is not None else None
    )
    if original_goal is not None:
        assert settled.record.goal_outcome != original_goal
    report = await host.read(
        read_written_json_object,
        ContextId(context_id),
        context="follow-up namespace report",
    )
    return later, report


async def _first_step(
    host: LaneHost, context_id: str, run_id: str
) -> DashboardStepFullContextView:
    steps = await host.http.get(f"/ui-api/v1/contexts/{context_id}/runs/{run_id}/steps")
    assert steps.status_code == 200, steps.text
    first = min(steps.json()["items"], key=lambda item: item["step_seq"])
    context = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/runs/{run_id}"
        f"/steps/{first['step_id']}/full-context"
    )
    assert context.status_code == 200, context.text
    return DashboardStepFullContextView.model_validate_json(context.content)


def _variable_names(step: DashboardStepFullContextView) -> frozenset[str]:
    return frozenset(item.public_path for item in step.live_variables or ())


def _recovery_section(
    step: DashboardStepFullContextView,
) -> AgentDataPlaneSection | None:
    sections: Sequence[AgentDataPlaneSection] = step.data_plane_sections or ()
    return next(
        (
            section
            for section in sections
            if section.kind is AgentDataPlaneSectionKind.NAMESPACE_RECOVERY
        ),
        None,
    )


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
        "failed": (install_pandas, _BIND_FRAME, _FAIL),
        "cancelled": (install_pandas, _WATCH, _SUSPEND),
    }[first_outcome]
    read_total = execute_python_turn(
        "Reading the total from the frame an earlier execution bound.",
        'report = {"total": int(df.revenue.sum())}\n' + written_report_return(),
    )
    async with scripted_inference(store_root, monkeypatch, (*first_turns, read_total)):
        async with open_lane_host(store_root) as host:
            if first_outcome == "cancelled":
                started = await host.sdk.contexts.create(
                    _request("bind then wait"),
                    idempotency_key=IdempotencyKey("run:bind-then-wait"),
                )
                assert isinstance(started, Success), started
                context_id = str(started.unwrap().context_id)
                # The Run parks twice: on its install, then on the watch
                # that holds the frame it bound.
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda snapshot: (
                        bool(snapshot.runs)
                        and snapshot.runs[-1].phase is RunPhase.WAITING
                        and len(snapshot.steps) >= 2
                    ),
                    what="the frame-holding park",
                )
                parked = host_server_state(host.app).services.runtime.resident_state(
                    ContextId(context_id)
                )
                cancelled = await host.sdk.contexts.cancel(
                    SDKContextId(context_id),
                    PublicContextControlRequest(
                        expected_revision=parked.record.control_revision
                    ),
                    idempotency_key=IdempotencyKey("context:bind-then-wait-cancel"),
                )
                assert isinstance(cancelled, Success), cancelled
                assert (
                    host_server_state(host.app)
                    .services.runtime.resident_state(ContextId(context_id))
                    .runs
                    == parked.runs
                )
            else:
                first = await _execute(host, f"bind then {first_outcome}")
                context_id = str(first.context_id)
                expected = (
                    ContextGoalStatus.RETURNED
                    if first_outcome == "returned"
                    else ContextGoalStatus.FAILED
                )
                assert first.status is expected, first.error
            later, later_report = await _follow_up(
                host, context_id, "What is the total revenue?"
            )
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert later_report == {"total": 8}
            step = await _first_step(host, context_id, str(later.invocation.run_id))
            assert "df" in _variable_names(step)
            assert _recovery_section(step) is None


_BIND_X = execute_python_turn("Binding x.", "x = 1")
_CREATE_CHILD = execute_python_turn(
    "Starting a child that reports whether it sees x.",
    """child = await agents.create("Report whether x is bound.", returns=dict)
await suspend()""",
)
_CHILD_PROBE = execute_python_turn(
    "Reporting whether x is bound.",
    """try:
    seen = x
except NameError:
    seen = None
report = {"seen": seen, "context_id": me.context.context_id}
return report""",
)
_READ_CHILD = execute_python_turn(
    "Reading the child's report.",
    "child_report = await child.result()",
)
_RETURN_CHILD = execute_python_turn(
    "Returning the child's report.",
    "return child_report",
)


@pytest.mark.anyio
async def test_a_child_context_starts_without_its_parents_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    with GoalRoutedInferenceServer(
        (_BIND_X, _CREATE_CHILD, _READ_CHILD, _RETURN_CHILD)
    ) as inference:
        child_goal = json.dumps('me.goal = "Report whether x is bound."')[1:-1]
        inference.enqueue_for(child_goal, _CHILD_PROBE)
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            parent = await _execute(host, "probe a child")
            assert parent.status is ContextGoalStatus.RETURNED, parent.error
            assert isinstance(parent.output, dict)
            child_id = parent.output["context_id"]
            assert isinstance(child_id, str)
            assert child_id != str(parent.context_id)
            assert parent.output["seen"] is None
            child = await host.sdk.contexts.result(SDKContextId(child_id))
            assert isinstance(child, Success), child
            assert child.unwrap().status is ContextGoalStatus.RETURNED
            assert child.unwrap().output == parent.output


_OPEN_HANDLES = execute_python_turn(
    "Acknowledging the request and opening a WorkItem.",
    'receipt = await me.mailbox[me.step][0].reply("on it")\nw = await work.create(goal="Track the follow-up", refs=[], done_when=["It is done."])\nawait w.cancel()\nmarker = "kept"\nreport = {"opened": True}\n'
    + written_report_return(),
)
_READ_HANDLES = execute_python_turn(
    "Reading the WorkItem an earlier Run opened.",
    'report = {"marker": marker, "work_goal": w.goal}\n' + written_report_return(),
)


@pytest.mark.anyio
async def test_a_restore_states_every_handle_it_could_not_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_RETURN_DEFINED, _OPEN_HANDLES, _READ_HANDLES),
    ):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "start the context")
            context_id = str(first.context_id)
            opening, opening_report = await _follow_up(
                host, context_id, "Please track this."
            )
            assert opening.phase is RunPhase.SUCCEEDED, opening.error
            plain = await _first_step(host, context_id, str(opening.invocation.run_id))
            assert _recovery_section(plain) is None
            later, later_report = await _follow_up(host, context_id, "How is it going?")
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert later_report == {
                "marker": "kept",
                "work_goal": "Track the follow-up",
            }
            step = await _first_step(host, context_id, str(later.invocation.run_id))
            facts = _recovery_section(step)
            assert facts is not None
            assert facts.body.strip()
            handles = {handle.public_path for handle in step.live_handles or ()}
            assert "receipt" not in handles
            assert "w" in handles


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
            assert first.status is ContextGoalStatus.RETURNED, first.error
            context_id = str(first.context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: snapshot.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="the first Run's workspace to be reclaimed",
            )
            context = ContextId(context_id)
            heads = _generation_names(context_namespace_root(store_root, context))
            assert len(heads) == 1
            (head,) = heads
            manifest = context_namespace_root(store_root, context) / head
            (manifest / "manifest.json").write_text("{}", encoding="utf-8")
            reconcile_retained_children(
                instance_cache_root(store_root) / CONTEXT_RUNTIME_CACHE_AREA,
                frozenset(),
            )
            later, later_report = await _follow_up(
                host, context_id, "Is the frame still there?"
            )
            assert later.phase is RunPhase.SUCCEEDED, later.error
            assert later_report == {"seen": False}
            step = await _first_step(host, context_id, str(later.invocation.run_id))
            facts = _recovery_section(step)
            assert facts is not None
            assert facts.body.strip()
            assert "df" not in _variable_names(step)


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
    "Returning.", 'report = {"bound": True}\nreturn report'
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
            assert first.status is ContextGoalStatus.RETURNED, first.error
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
    "Returning.", 'report = {"defined": True}\nreturn report'
)
_RETURN_DEFINED_AFTER_GOAL = execute_python_turn(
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
            assert first.status is ContextGoalStatus.RETURNED, first.error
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
            assert first.status is ContextGoalStatus.RETURNED, first.error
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


@pytest.mark.anyio
async def test_a_context_keeps_its_newest_two_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (*_BIND_STEPS, _FAIL, _BIND_STEPS[0], _RETURN_DEFINED_AFTER_GOAL, _READ_MARKER),
    ):
        async with open_lane_host(store_root) as host:
            first = await _execute(host, "five markers then fail")
            assert first.status is ContextGoalStatus.FAILED, first.error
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
            second, second_report = await _follow_up(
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
            (head,) = _generation_names(namespace_root)
            (namespace_root / head / "manifest.json").write_text("{}", encoding="utf-8")
            third, third_report = await _follow_up(
                host, str(context), "Read the marker."
            )
            assert third.phase is RunPhase.SUCCEEDED, third.error
            assert third_report == {"marker": 0}
            step = await _first_step(host, str(context), str(third.invocation.run_id))
            facts = _recovery_section(step)
            assert facts is not None
            assert facts.body.strip()


@pytest.mark.anyio
async def test_underscore_names_survive_suspend_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    turns = (
        execute_python_turn(
            "Bind temporary and durable names, then suspend.",
            "_underscored = 42\nkept_name = 7\n"
            "await events.subscribe(source=events.source.timer.after(0.01), "
            'action=events.action.msg("Continue."))\nawait suspend()',
        ),
        execute_python_turn(
            "Observe the live names after waking.",
            'report = {"temporary": _underscored, "durable": kept_name}\nreturn report',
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
