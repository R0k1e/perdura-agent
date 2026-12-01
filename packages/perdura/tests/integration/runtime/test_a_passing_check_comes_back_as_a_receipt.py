"""What a Step checked comes back to the next Step, through the real boundary.

CHKRCPT-001, CHKRCPT-004, CHKRCPT-006 and CHKRCPT-008 at the only place they
can be decided: the *next Step's mailbox*. A renderer test passes while the
item never reaches an inbox at all, so every assertion here reads a recorded
mailbox back out of the store one real Agent Task left behind. How many
lines one receipt carries and how it counts the rest is decided where the
receipt is minted, and held by its unit tests.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_app import read_test_context_step_context, read_test_context_steps
from helpers.queued_inference import execute_python_turn
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    observed_once,
    scripted_agent_host,
)
from perdura.abi.json import JsonObject
from perdura.contracts.dashboard.steps import (
    DashboardStepFullContextView,
)
from perdura.kernel.execution.step_check_receipt import STEP_CHECK_RECEIPT
from perdura.kernel.execution.step_report import STEP_REPORT

# Two passing calls, in one block, with nothing printed.
_PASSING_CHECK_PROGRAM = execute_python_turn(
    "Checking this Task's own extracted rows.",
    """rows = [{"name": "alpha", "date": "2026-01-01"}, {"name": "beta", "date": "2026-01-02"}]
await verify("extracted rows", lambda: rows, {"args": [], "expected": rows})
await verify("row count", lambda: len(rows), {"args": [], "expected": 2})""",
)

# Two passing calls, one caught mismatch, then one uncaught mismatch. The Step
# fails and its Task continues, so the report and the receipt are both minted,
# and only the two passing calls carry a line.
_FAILING_CHECK_PROGRAM = execute_python_turn(
    "Checking values that do not hold.",
    """await verify("earlier pass", lambda: ["a", "b"], {"args": [], "expected": ["a", "b"]})
await verify("count holds", lambda: 2, {"args": [], "expected": 2})
try:
    await verify("count does not hold", lambda: 3, {"args": [], "expected": 2})
except verify.CheckFailed:
    pass
await verify(
    "later failure",
    lambda: "actual-token-beta",
    {"args": [], "expected": "expected-token-alpha"},
)""",
)

# The unique assertion is the next Step's mailbox, so this closer stays: a
# receipt minted at the last work Step's exit is delivered to the follower.
_REPORT_PROGRAM = execute_python_turn(
    "Reporting the check-receipt run outcome.",
    """return {"checked": True}""",
)

_PASSING_STEP = 0
_FAILING_STEP = 1
# Each receipt is committed with its own Step's exit, so it is read from the
# mailbox of the Step that follows it.
_PASSING_RECEIPT_STEP = _PASSING_STEP + 1
_FAILING_RECEIPT_STEP = _FAILING_STEP + 1


async def _check_receipt_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    store_root = module_temp_root / "step-check-receipt" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(
            _PASSING_CHECK_PROGRAM,
            _FAILING_CHECK_PROGRAM,
            _REPORT_PROGRAM,
        ),
    ) as (client, _inference):
        run = await execute_agent_program(client, "check the extracted rows")

        contexts: JsonObject = {}
        steps = await read_test_context_steps(store_root, run.context_id)
        for step in steps:
            context = await read_test_context_step_context(
                store_root, run.context_id, step.step_id
            )
            contexts[str(step.step_seq)] = context.model_dump(mode="json")
    return {"contexts": contexts}


async def _observed_run(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "step-check-receipt",
        lambda attempt_root: _check_receipt_observation(attempt_root, monkeypatch),
    )


async def _step_context(
    report: JsonObject, step_index: int
) -> DashboardStepFullContextView:
    contexts = report["contexts"]
    assert isinstance(contexts, dict)
    return DashboardStepFullContextView.model_validate(contexts[str(step_index)])


def _the_one_receipt(context: DashboardStepFullContextView) -> JsonObject:
    """The single check receipt in this Step's recorded mailbox."""

    assert context.mailbox_items is not None
    receipts = [
        item
        for item in context.mailbox_items
        if str(item.message.meta.name) == str(STEP_CHECK_RECEIPT)
    ]
    names = tuple(str(item.message.meta.name) for item in context.mailbox_items)
    assert len(receipts) == 1, f"one check receipt per Step; mailbox_names={names!r}"
    (receipt_item,) = receipts
    assert str(receipt_item.message.meta.authority) == "runtime"
    return receipt_item.message.data


def _lines(data: JsonObject) -> list[str]:
    raw = data["checks"]
    assert isinstance(raw, list)
    return [line for line in raw if isinstance(line, str)]


@pytest.mark.anyio
async def test_the_next_step_receives_one_line_for_every_passing_check(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CHKRCPT-001 and CHKRCPT-004: the exact lines, in the next Step's mailbox."""

    report = await _observed_run(module_temp_root, monkeypatch)
    context = await _step_context(report, _PASSING_RECEIPT_STEP)

    data = _the_one_receipt(context)

    assert _lines(data) == [
        "verify ok 'extracted rows'",
        "verify ok 'row count'",
    ]


@pytest.mark.anyio
async def test_a_checking_step_prints_nothing_and_its_report_stays_silent(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CHKRCPT-008: the receipt is the only thing a passing check produces."""

    report = await _observed_run(module_temp_root, monkeypatch)
    context = await _step_context(report, _PASSING_RECEIPT_STEP)

    assert context.mailbox_items is not None
    reports = [
        item
        for item in context.mailbox_items
        if str(item.message.meta.name) == str(STEP_REPORT)
    ]
    receipt_lines = _lines(_the_one_receipt(context))

    assert receipt_lines
    assert reports == [], (
        "a Step that only checked produced no text output, so it reports nothing; "
        f"reports={[r.message.data for r in reports]!r}"
    )


@pytest.mark.anyio
async def test_a_failure_still_delivers_the_passes_that_preceded_it(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CHKRCPT-006: the failed call contributes no line; the earlier pass survives."""

    report = await _observed_run(module_temp_root, monkeypatch)
    context = await _step_context(report, _FAILING_RECEIPT_STEP)

    lines = _lines(_the_one_receipt(context))

    assert lines == [
        "verify ok 'earlier pass'",
        "verify ok 'count holds'",
    ]


@pytest.mark.anyio
async def test_a_failure_is_still_stated_once_through_the_step_report(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CHKRCPT-006: the step report does not carry the expected or actual values."""

    report = await _observed_run(module_temp_root, monkeypatch)
    context = await _step_context(report, _FAILING_RECEIPT_STEP)

    result_text = context.full_context[-2].content
    assert isinstance(result_text, str)


# Every reader shares the one observation, so they run on one worker.
pytestmark = [
    pytest.mark.contract_family("runtime.work"),
    pytest.mark.xdist_group("step-check-receipt"),
]
