"""One shell invocation is cancelled, observed and recorded on its own.

Each scenario is one Agent Step run through the Public HTTP run API with
scripted inference, a real sandbox and a real bash. The three scenarios are
three Runs on one Host, each in its own Context, observed once and read by one
test each. A wait inside a Step is a short command read with ``get()`` in a
second session, because a Step does not sleep.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
)
from helpers.recorded_run import run_and_record
from helpers.shell_runtime_authority import preauthorize_host_execution
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_field,
    observed_once,
    owned_context_permissions,
    read_written_json_object,
)
from perdura.abi.json import JsonObject
from perdura.primitive.identities import ContextId
from perdura.sdk import Client


@pytest.mark.anyio
async def test_session_commands_inherit_the_shell_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = """session = await shell.new_session()
await session.spawn(["true"])
await session.spawn(["true"], timeout=90)
await session.spawn(["true"], timeout=None)
await session.close()"""
    run = await run_and_record(
        tmp_path,
        monkeypatch,
        (code_tool_turn("Run three commands", program), "Done."),
        task="Run three commands",
    )
    assert [
        call.limit_seconds
        for call in run.state.operations
        if call.request.name == "shell.spawn"
    ] == [30, 90, None]


_CANCEL_PROGRAM = execute_python_turn(
    "Cancel an external invocation and keep using its own session.",
    """session = await shell.new_session()
exported = session.spawn(["export", "KEPT=session-value"])
await exported
running = session.spawn(["sleep", "30"], timeout=None)
queued = session.spawn(["bash", "-c", "printf '%s' \\"$KEPT\\""])
cancel_status = await running.cancel()
try:
    queued_stdout = (await queued)["stdout"]
except BaseException as exc:
    queued_stdout = f"raised {type(exc).__name__}"
try:
    after = session.spawn(["bash", "-c", "printf after"])
    after_stdout = (await after)["stdout"]
except BaseException as exc:
    after_stdout = f"raised {type(exc).__name__}"
try:
    await running
    running_read = "returned"
except BaseException as exc:
    running_read = type(exc).__name__
session_after_cancel = str((await session.state())["session"])
closed = []
for opened in (session,):
    try:
        closed.append((await opened.close())["status"])
    except BaseException as exc:
        closed.append(f"raised {type(exc).__name__}")
observation_report = {
    "cancel_status": cancel_status["status"],
    "running_read": running_read,
    "queued_stdout": queued_stdout,
    "after_stdout": after_stdout,
    "session_after_cancel": session_after_cancel,
    "closed": closed,
}
"""
    + written_report_return("observation_report"),
)

_BUILTIN_CANCEL_PROGRAM = execute_python_turn(
    "Observe cancellation and timeout of a builtin in its own session.",
    """clock = await shell.new_session()
builtin_session = await shell.new_session()
script = builtin_session.spawn(
    ["bash", "-c", "mkfifo started-builtin release-builtin; printf 'printf ready > started-builtin\\\\nread -r release < release-builtin\\\\nexport FROM_SCRIPT=kept\\\\n' > slow.sh"]
)
await script
builtin = builtin_session.spawn(["source", "slow.sh"], timeout=None)
started = clock.spawn(["bash", "-c", "cat started-builtin"])
await started
try:
    builtin_observation = await builtin.observe()
except BaseException as exc:
    builtin_observation = {"status": f"raised {type(exc).__name__}"}
try:
    await builtin.cancel()
    builtin_cancel = "returned"
except BaseException as exc:
    builtin_cancel = type(exc).__name__
released = clock.spawn(["bash", "-c", "printf 'release\\\\n' > release-builtin"])
await released
await builtin
cleared = builtin_session.spawn(["unset", "FROM_SCRIPT"])
await cleared
builtin = builtin_session.spawn(["source", "slow.sh"], timeout=1)
started = clock.spawn(["bash", "-c", "cat started-builtin"])
await started
behind = builtin_session.spawn(["bash", "-c", "printf '%s' \\"$FROM_SCRIPT\\""])
try:
    await builtin
    builtin_exit = "returned"
    builtin_still_running = None
except BaseException as exc:
    builtin_exit = type(exc).__name__
    details = getattr(getattr(exc, "error", None), "details", None)
    builtin_still_running = (
        details.get("still_running") if isinstance(details, dict) else None
    )
released = clock.spawn(["bash", "-c", "printf 'release\\\\n' > release-builtin"])
await released
try:
    behind_stdout = (await behind)["stdout"]
except BaseException as exc:
    behind_stdout = f"raised {type(exc).__name__}"
session_after_builtin = str((await builtin_session.state())["session"])
closed = []
for opened in (builtin_session, clock):
    try:
        closed.append((await opened.close())["status"])
    except BaseException as exc:
        closed.append(f"raised {type(exc).__name__}")
observation_report = {
    "builtin_status": builtin_observation["status"],
    "builtin_running_as": builtin_observation.get("running_as"),
    "builtin_cancel": builtin_cancel,
    "builtin_exit": builtin_exit,
    "builtin_still_running": builtin_still_running,
    "behind_stdout": behind_stdout,
    "session_after_builtin": session_after_builtin,
    "closed": closed,
}
"""
    + written_report_return("observation_report"),
)

_OUTPUT_PROGRAM = execute_python_turn(
    "Read one invocation's output while it runs and after it ends.",
    """session = await shell.new_session()
clock = await shell.new_session()
prepared = session.spawn(["mkfifo", "mixed-started", "mixed-release", "external-started", "external-release"])
await prepared
mixed = session.spawn([
    "bash", "-c",
    "echo o1; sleep 0.3; echo e1 >&2; sleep 0.3; echo o2; sleep 0.3; echo e2 >&2; printf ready > mixed-started; read -r release < mixed-release",
])
started = clock.spawn(["bash", "-c", "cat mixed-started"])
await started
try:
    live = await mixed.observe()
    live_history = await mixed.history()
finally:
    released = clock.spawn(["bash", "-c", "printf 'release\\\\n' > mixed-release"])
    await released
mixed_result = await mixed
settled = await mixed.observe()
history = await mixed.history()
long_line = session.spawn(
    ["bash", "-c", "head -c 70000 /dev/zero | tr '\\\\0' x; echo; echo tail"]
)
long_result = await long_line
long_lines = long_result["stdout"].split("\\n")
external = shell.external(
    ["bash", "-c", "echo out; echo err >&2; printf ready > external-started; read -r release < external-release"],
    cwd=str(me.workspace),
    justification="Run this exact host command to read its output while it runs.",
    timeout=None,
)
started = clock.spawn(["bash", "-c", "cat external-started"])
await started
try:
    external_live = await external.observe()
except BaseException as exc:
    external_live = {
        "status": f"raised {type(exc).__name__}",
        "stdout_tail": "",
        "stderr_tail": "",
    }
try:
    external_history = await external.history()
finally:
    external_cancel = await external.cancel()
try:
    await external
    external_read = "returned"
except BaseException as exc:
    external_read = type(exc).__name__
await session.close()
await clock.close()
times = [record["timestamp"] for record in history]
observation_report = {
    "settled_status": settled["status"],
    "settled_stdout": settled["stdout_tail"],
    "settled_stderr": settled["stderr_tail"],
    "live_status": live["status"],
    "live_stdout": live["stdout_tail"],
    "live_stderr": live["stderr_tail"],
    "live_history": [[r["stream"], r["text"]] for r in live_history],
    "stdout": mixed_result["stdout"],
    "stderr": mixed_result["stderr"],
    "history": [[r["stream"], r["text"]] for r in history],
    "sequences": [r["sequence"] for r in history],
    "times_never_go_back": times == sorted(times),
    "times_span_the_run": bool(times) and times[-1] - times[0] >= 0.5,
    "long_line_chars": len(long_lines[0]),
    "long_line_is_the_output": set(long_lines[0]) == {"x"},
    "after_long_line": long_lines[1:],
    "result_keys": sorted(long_result),
    "external_status": external_live["status"],
    "external_stdout": external_live["stdout_tail"],
    "external_stderr": external_live["stderr_tail"],
    "external_history": sorted([r["stream"], r["text"]] for r in external_history),
    "external_cancel": external_cancel["status"],
    "external_read": external_read,
}
"""
    + written_report_return("observation_report"),
)

_SESSION_SHELL_SPEAKS_PROGRAM = execute_python_turn(
    "Run an ordinary command in a session whose own bash writes to stderr.",
    """session = await shell.new_session()
speaks = session.spawn([
    "trap",
    "echo 'bash: child setpgid (4242 to 4242): Operation not permitted' >&2",
    "DEBUG",
])
try:
    await speaks
except BaseException:
    pass
ordinary = session.spawn(["bash", "-c", "echo out; echo err >&2"])
try:
    ordinary_result = await ordinary
    observation_report = {
        "read": "returned",
        "exit_code": ordinary_result["exit_code"],
        "stdout": ordinary_result["stdout"],
        "stderr": ordinary_result["stderr"],
    }
except BaseException as exc:
    observation_report = {"read": type(exc).__name__}
refused = session.spawn(["cat", "/home/perdura-unreachable/secret"])
try:
    await refused
    observation_report["refused_read"] = "returned"
except BaseException as exc:
    observation_report["refused_read"] = type(exc).__name__
await session.close()
"""
    + written_report_return("observation_report"),
)

_OUTCOME_PROGRAM = execute_python_turn(
    "Read a command that exits 1 and one that runs past its timeout.",
    """session = await shell.new_session()
exits_one = session.spawn(["bash", "-c", "printf partial; exit 1"])
exit_result = await exits_one
exit_observed = await exits_one.observe()
outlives = session.spawn(["sleep", "30"], timeout=1)
try:
    await outlives
    outlives_read = "returned"
except BaseException as exc:
    outlives_read = type(exc).__name__
outlives_observed = await outlives.observe()
observation_report = {
    "exit_code": exit_result["exit_code"],
    "exit_observed": {
        key: exit_observed[key] for key in ("status", "outcome", "exit_code")
    },
    "outlives_read": outlives_read,
    "outlives_observed": {
        key: outlives_observed[key] for key in ("status", "outcome")
    },
}
await session.close()
"""
    + written_report_return("observation_report"),
)

_SHELL_INVOCATION_SCENARIOS = {
    "cancel": (_CANCEL_PROGRAM, "cancel one external shell invocation"),
    "builtin_cancel": (_BUILTIN_CANCEL_PROGRAM, "cancel a session builtin"),
    "output": (_OUTPUT_PROGRAM, "read shell output while it runs"),
    "ordinary": (_SESSION_SHELL_SPEAKS_PROGRAM, "run an ordinary shell command"),
    "outcome": (_OUTCOME_PROGRAM, "read how two shell commands ended"),
}


async def _shell_invocation_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    """Each scenario's report, from one Run each on one Host."""

    store_root = module_temp_root / "shell-invocation" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    # Each program answers the Agent opened with its task. Code may outlive its
    # window on a slow machine, and its Agent then asks again at any later time.
    with QueuedInferenceServer(()) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with (
                Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client,
                httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard,
            ):
                reports: JsonObject = {}
                for scenario, (program, task) in _SHELL_INVOCATION_SCENARIOS.items():
                    if scenario == "output":
                        await preauthorize_host_execution(dashboard)
                    if scenario == "ordinary":
                        program = replace(
                            program,
                            code=program.code.replace(
                                "/home/perdura-unreachable/secret",
                                str(store_root / "_instance" / "db" / "domain.db"),
                            ),
                        )
                    inference.answer_when(task, program)
                    run = await execute_agent_program(
                        client,
                        task,
                        permissions=owned_context_permissions(),
                        inference=inference,
                    )
                    reports[scenario] = await read_written_json_object(
                        store_root,
                        ContextId(run.context_id),
                        context=f"shell {scenario} report",
                    )
                # These independent sessions have no shared Context authority or
                # state. Combine their observations only for the public report.
                external = json_field(reports, "cancel", context="external cancel")
                builtin = json_field(
                    reports, "builtin_cancel", context="builtin cancel"
                )
                external_closed = external["closed"]
                builtin_closed = builtin["closed"]
                assert isinstance(external_closed, list)
                assert isinstance(builtin_closed, list)
                reports["cancel"] = {
                    **external,
                    **builtin,
                    "closed": [*external_closed, *builtin_closed],
                }
                return reports


async def _observed_report(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> JsonObject:
    reports = await observed_once(
        module_temp_root,
        "shell-invocation",
        lambda attempt_root: _shell_invocation_observation(attempt_root, monkeypatch),
    )
    return json_field(reports, scenario, context="shell invocation scenarios")


@pytest.mark.xdist_group("shell-invocation")
@pytest.mark.anyio
async def test_cancelling_one_invocation_leaves_its_session_and_its_queue(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_report(module_temp_root, monkeypatch, "cancel")

    assert report == {
        "cancel_status": "cancelled",
        "running_read": "OperationCancelled",
        "queued_stdout": "session-value",
        "after_stdout": "after",
        "session_after_cancel": "open",
        "builtin_status": "pending",
        "builtin_running_as": "session_shell",
        "builtin_cancel": "OperationFailed",
        "builtin_exit": "OperationTimedOut",
        "builtin_still_running": True,
        "behind_stdout": "kept",
        "session_after_builtin": "open",
        "closed": ["closed", "closed", "closed"],
    }


@pytest.mark.xdist_group("shell-invocation")
@pytest.mark.anyio
async def test_output_is_read_in_arrival_order_while_it_runs_and_whole_afterwards(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_report(module_temp_root, monkeypatch, "output")

    interleaved = [
        ["stdout", "o1"],
        ["stderr", "e1"],
        ["stdout", "o2"],
        ["stderr", "e2"],
    ]
    assert report == {
        "settled_status": "completed",
        "settled_stdout": "o1\no2",
        "settled_stderr": "e1\ne2",
        "live_status": "pending",
        "live_stdout": "o1\no2",
        "live_stderr": "e1\ne2",
        "live_history": interleaved,
        "stdout": "o1\no2",
        "stderr": "e1\ne2",
        "history": interleaved,
        "sequences": [0, 1, 2, 3],
        "times_never_go_back": True,
        "times_span_the_run": True,
        "long_line_chars": 70000,
        "long_line_is_the_output": True,
        "after_long_line": ["tail"],
        "result_keys": ["exit_code", "stderr", "stdout"],
        "external_status": "pending",
        "external_stdout": "out\n",
        "external_stderr": "err\n",
        "external_history": [["stderr", "err"], ["stdout", "out"]],
        "external_cancel": "cancelled",
        "external_read": "OperationCancelled",
    }


@pytest.mark.xdist_group("shell-invocation")
@pytest.mark.anyio
async def test_an_ordinary_command_is_not_read_as_a_boundary_refusal(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the session's bash says for itself is not a command's refusal.

    Under load the bash that runs a session writes `child setpgid ...
    Operation not permitted` on its own descriptor 2 when it forks a command.
    The DEBUG trap writes that line at every such point, every time.
    """

    report = await _observed_report(module_temp_root, monkeypatch, "ordinary")

    assert report == {
        "read": "returned",
        "exit_code": 0,
        "stdout": "out",
        "stderr": "err",
        "refused_read": "ShellBoundaryDenied",
    }


@pytest.mark.xdist_group("shell-invocation")
@pytest.mark.anyio
async def test_a_settled_invocation_states_its_recorded_outcome(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-zero exit is a succeeded result; a timeout is a timed-out outcome.

    observe() of a settled call states the outcome the Operation recorded,
    through the same mapping as the [Handles] row and get().
    """

    report = await _observed_report(module_temp_root, monkeypatch, "outcome")

    assert report == {
        "exit_code": 1,
        "exit_observed": {
            "status": "completed",
            "outcome": "succeeded",
            "exit_code": 1,
        },
        "outlives_read": "OperationTimedOut",
        "outlives_observed": {"status": "cancelled", "outcome": "timed_out"},
    }
