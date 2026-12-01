"""Folded Step stdout lives as an Agent-visible file under me.agentdir.

A Step that prints more than the display bound leaves the whole body at
`me.agentdir/stdout/{step_index}.txt`. The folded display names `whole at`
that place. The Agent recovers it with `show(path=...)` or pathlib. A short
print writes no such file. One Run prints long, recovers the file, then
prints short.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.http_app import (
    read_test_context_state,
    read_test_context_step_detail,
    read_test_context_steps,
    read_test_contextdir_file,
)
from helpers.queued_inference import execute_python_turn, written_report_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    observed_once,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.json import JsonObject
from perdura.infra.runtime.execution.step_text_output import folded_stdout_agent_place
from perdura.primitive.identities import ContextId
from perdura.primitive.text import (
    OBSERVATION_TEXT_CHAR_LIMIT,
    RecoveryKind,
    read_omission,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.shell"),
    pytest.mark.xdist_group("folded-stdout-lives-under-taskdir"),
]

_OBSERVATION_KEY = "folded-stdout-lives-under-taskdir"

_PRINTED_TEXT = "HEAD" + ("x" * (OBSERVATION_TEXT_CHAR_LIMIT - 7)) + "TAIL"
_LONG_BODY = _PRINTED_TEXT + "\n"
_PRINT_LONG = execute_python_turn(
    "Printing more than the display bound.",
    f"print({_PRINTED_TEXT!r})",
)
_RECOVER_LONG = execute_python_turn(
    "Reading the folded stdout file.",
    """path = me.agentdir / "stdout" / "0.txt"
shown = await show(path=str(path))
report = {
    "pathlib": path.read_text(encoding="utf-8"),
    "shown_total": shown["total"],
}
""",
)
_PRINT_SHORT = execute_python_turn(
    "Printing a short line.",
    """print("ok")
""",
)

_LONG_PRINT_STEP = 0
_SHORT_PRINT_STEP = 2
_REPORT_STEP = 3


def _omission_of(display: str):
    for line in display.splitlines():
        parsed = read_omission(line)
        if parsed is not None:
            return parsed
    raise AssertionError("display held no omission mark")


async def _printed(store_root: Path, context_id: ContextId, step) -> JsonObject:
    """What one print Step left: its stdout file, display and recorded body."""
    try:
        stored = await read_test_contextdir_file(
            store_root, context_id, f"stdout/{step.step_seq}.txt"
        )
        stdout_file: JsonObject = {"status": 200, "body": stored.decode("utf-8")}
    except httpx.HTTPStatusError as error:
        stdout_file = {"status": error.response.status_code, "body": None}
    detail = await read_test_context_step_detail(store_root, context_id, step.step_id)
    state = await read_test_context_state(store_root, context_id)
    recorded = state.step(step.step_id)
    return {
        "step_seq": int(step.step_seq),
        "stdout_file": stdout_file,
        "display": None if detail.text_output is None else detail.text_output.text,
        "recorded_in_run": recorded.run_id == step.run_id,
        "executed": recorded.execution is not None,
        "body_ref_recorded": recorded.execution is not None
        and recorded.execution.text_output.body_ref is not None,
    }


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This owning scenario submits only fixed long/short print and stdout-file report programs; dynamic values are observation text and temporary paths.",
)
async def _long_then_short(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    responses = (_PRINT_LONG, _RECOVER_LONG, _PRINT_SHORT, written_report_turn())
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=responses,
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(
                client,
                "print over the display bound, then a short line",
                permissions=owned_context_permissions(),
            )
        context_id = ContextId(run.context_id)
        steps = await read_test_context_steps(store_root, context_id)
        report = await read_written_json_object(
            store_root,
            context_id,
            context="folded-stdout recover",
            step_index=_REPORT_STEP,
        )
        return {
            "requests": inference.request_count,
            "long": await _printed(store_root, context_id, steps[0]),
            "short": await _printed(store_root, context_id, steps[_SHORT_PRINT_STEP]),
            "report": report,
        }


async def _observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _long_then_short(attempt_root, monkeypatch),
    )
    assert observation["requests"] == 4
    return observation


def _step(observation: JsonObject, name: str) -> dict[str, object]:
    step = observation[name]
    assert isinstance(step, dict), name
    return dict(step)


@pytest.mark.anyio
async def test_a_long_print_leaves_the_file_and_the_agent_reads_the_whole(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _observation(module_temp_root, monkeypatch)
    long = _step(observation, "long")

    assert long["step_seq"] == _LONG_PRINT_STEP
    assert long["stdout_file"] == {"status": 200, "body": _LONG_BODY}
    display = long["display"]
    assert isinstance(display, str)
    omission = _omission_of(display)
    assert omission.recovery is RecoveryKind.PLACE
    assert omission.target == folded_stdout_agent_place(_LONG_PRINT_STEP)
    assert long["recorded_in_run"] is True
    assert long["executed"] is True
    assert long["body_ref_recorded"] is True
    report = observation["report"]
    assert isinstance(report, dict)
    assert report["pathlib"] == _LONG_BODY
    assert report["shown_total"] == len(_LONG_BODY)


@pytest.mark.anyio
async def test_a_short_print_writes_no_stdout_file(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _observation(module_temp_root, monkeypatch)
    short = _step(observation, "short")

    assert short["step_seq"] == _SHORT_PRINT_STEP
    stdout_file = short["stdout_file"]
    assert isinstance(stdout_file, dict)
    assert stdout_file["status"] == 404
    assert short["recorded_in_run"] is True
    assert short["executed"] is True
    assert short["body_ref_recorded"] is False
    display = short["display"]
    assert isinstance(display, str)
    assert all(read_omission(line) is None for line in display.splitlines())
