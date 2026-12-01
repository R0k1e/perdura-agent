"""A return waits for the output of the Step that holds it.

A Step that ends its Run delivers what it printed and showed to no later
Step. So a `return` of a value the return rule admits is still not taken when
the Step has printed or shown something by the time the return is reached: the
Step fails at the return, the next Step receives that output, and a return in
a Step of its own ends the Task.

Every test here drives the real public Context API against a real instance, a
real scripted inference peer, a real sandbox subprocess and a real Context
MessageLog, and reads what the next Step was sent through the Dashboard's
exact recorded context. One Host serves the file's four Runs, one after
another; each test reads its own Run.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.http_app import (
    read_test_context_steps,
    read_test_run_step_context,
)
from helpers.queued_inference import ExecutePythonTurn, execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    observed_once,
    scripted_agent_host,
)
from perdura.abi.json import JsonObject
from perdura.sdk import ContextId

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("a-return-waits-for-its-steps-output"),
]

_OBSERVATION_KEY = "a-return-waits-for-its-steps-output"

_SHOWN_BODY = "the note this step wrote and showed"
_PRINTED_LINE = "what this step printed before returning"

_SHOW_A_FILE_THEN_RETURN_A_LITERAL = execute_python_turn(
    "Writing a note, showing it, and returning in the same block.",
    f"""from pathlib import Path

Path("note.txt").write_text({_SHOWN_BODY!r}, encoding="utf-8")
await show(path="note.txt")
return {{"note": "note.txt", "checked": True}}""",
)

_SHOW_A_VALUE_THEN_RETURN_A_LITERAL = execute_python_turn(
    "Showing a value and returning in the same block.",
    f"""await show({_SHOWN_BODY!r})
return "done\"""",
)

_PRINT_THEN_RETURN_A_LITERAL = execute_python_turn(
    "Printing and returning in the same block.",
    f"""print({_PRINTED_LINE!r})
return {{"checked": True}}""",
)

_RETURN_THE_NOTE_LITERAL = execute_python_turn(
    "Returning after reading the note.",
    """return {"note": "note.txt", "checked": True}""",
)

_RETURN_DONE = execute_python_turn(
    "Returning the settled value.",
    '''return "done"''',
)

_RETURN_CHECKED = execute_python_turn(
    "Returning after reading the output.",
    """return {"checked": True}""",
)

# Each Context's turns, in the order the shared Host runs them.
_RUNS: dict[str, tuple[ExecutePythonTurn, ...]] = {
    "show-a-file": (
        _SHOW_A_FILE_THEN_RETURN_A_LITERAL,
        _RETURN_THE_NOTE_LITERAL,
    ),
    "show-a-value": (
        _SHOW_A_VALUE_THEN_RETURN_A_LITERAL,
        _RETURN_DONE,
    ),
    "print": (_PRINT_THEN_RETURN_A_LITERAL, _RETURN_CHECKED),
    "literal-alone": (_RETURN_CHECKED,),
}


async def _context_sent_to_steps(store_root: Path, context_id: str) -> JsonObject:
    """Each Step's status, and every text the Provider was sent for its last Step."""
    steps = await read_test_context_steps(store_root, ContextId(context_id))
    context = await read_test_run_step_context(
        store_root, ContextId(context_id), steps[-1].run_id, steps[-1].step_id
    )
    return {
        "statuses": [step.status for step in steps],
        "first_error": None if steps[0].error is None else str(steps[0].error),
        "sent_to_last": "\n".join(
            message.content
            for message in context.full_context
            if isinstance(message.content, str)
        ),
    }


async def _four_runs(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    observation: JsonObject = {}
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=tuple(turn for turns in _RUNS.values() for turn in turns),
    ) as (client, inference):
        for name in _RUNS:
            before = inference.request_count
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                run = await execute_agent_program(
                    client, f"return waits for output: {name}"
                )
            observation[name] = {
                "requests": inference.request_count - before,
                "output": run.output,
                **await _context_sent_to_steps(store_root, run.context_id),
            }
    return observation


async def _run(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _four_runs(attempt_root, monkeypatch),
    )
    run = observation[name]
    assert isinstance(run, dict), name
    return run


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "output"),
    [
        ("show-a-file", {"note": "note.txt", "checked": True}),
        ("show-a-value", "done"),
    ],
    ids=["a-file", "a-value"],
)
async def test_a_show_then_a_literal_return_is_not_taken_and_the_next_step_reads_it(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    output: object,
) -> None:
    run = await _run(module_temp_root, monkeypatch, name)

    assert run["requests"] == 2
    assert run["output"] == output
    assert run["statuses"] == ["partial", "completed"]
    assert run["first_error"] is not None
    sent = run["sent_to_last"]
    assert isinstance(sent, str)
    assert _SHOWN_BODY in sent


@pytest.mark.anyio
async def test_a_print_then_a_literal_return_is_not_taken_and_the_next_step_reads_it(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run(module_temp_root, monkeypatch, "print")

    assert run["requests"] == 2
    assert run["output"] == {"checked": True}
    assert run["statuses"] == ["partial", "completed"]
    assert run["first_error"] is not None
    sent = run["sent_to_last"]
    assert isinstance(sent, str)
    assert _PRINTED_LINE in sent


@pytest.mark.anyio
async def test_a_step_that_only_returns_a_literal_ends_the_task(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run(module_temp_root, monkeypatch, "literal-alone")

    assert run["requests"] == 1
    assert run["output"] == {"checked": True}
    assert run["statuses"] == ["completed"]
