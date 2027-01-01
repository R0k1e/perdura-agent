"""Released CodeRun operations match the calls the released build ran."""

from pathlib import Path

import pytest
from helpers.histories_on_rows import DiagnosticReads, open_upgraded
from perdura.app.code_run_facts import code_run_fact
from perdura.app.code_run_views import stated_operations
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.kernel.context.rows import CODE_RUN_RECORD

pytestmark = pytest.mark.anyio

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"


async def _recorded_and_observed_calls(
    scenario: str, tmp_path: Path
) -> dict[str, tuple[list[tuple[str, str | None]], dict[str, tuple[int, int, float]]]]:
    upgraded = await open_upgraded(
        _RELEASED / scenario / "instance", tmp_path / scenario
    )
    try:
        provider = ObservabilityQueryProvider(
            DiagnosticReads(*upgraded.stores.values())
        )
        by_context: dict[
            str, tuple[list[tuple[str, str | None]], dict[str, tuple[int, int, float]]]
        ] = {}
        for context_id in upgraded.context_ids():
            ops = await upgraded.read(
                context_id,
                lambda rows: [
                    (op.name, None if op.outcome is None else op.outcome.value)
                    for record in sorted(
                        rows.all(CODE_RUN_RECORD), key=lambda item: item.seq
                    )
                    for op in stated_operations(rows, code_run_fact(rows, record))
                ],
            )
            obs = await provider.context_summary(context_id)
            stats = {
                entry.name: (
                    entry.call_count,
                    entry.failed_count,
                    entry.total_duration_ms,
                )
                for entry in obs.operations.by_name
            }
            by_context[str(context_id)] = (ops, stats)
        return by_context
    finally:
        await upgraded.close()


async def test_released_code_runs_hide_internal_syscalls_and_keep_recorded_calls(
    tmp_path: Path,
) -> None:
    three_steps = await _recorded_and_observed_calls("three_steps", tmp_path)
    (ops, stats) = next(iter(three_steps.values()))
    assert ops == [("user_channel.send", "succeeded")]
    assert set(stats) == {"user_channel.send"}
    assert stats["user_channel.send"][:2] == (1, 0)

    delegated = await _recorded_and_observed_calls("delegated", tmp_path)
    personal_ops, personal_stats = max(
        delegated.values(), key=lambda pair: len(pair[0])
    )
    assert [name for name, _ in personal_ops] == ["workspace.open", "agents.result"]
    assert set(personal_stats) == {"workspace.open", "agents.result"}
    # Keep the recorded call duration (~118ms), not the child workspace's 1.87s life.
    assert personal_stats["workspace.open"][2] < 500.0

    children_told = await _recorded_and_observed_calls("children_told", tmp_path)
    by_names = {
        tuple(name for name, _ in ops): stats for ops, stats in children_told.values()
    }
    assert ("workspace.open", "workspace.open", "workspace.open") in by_names
    parent_stats = by_names[("workspace.open", "workspace.open", "workspace.open")]
    assert parent_stats["workspace.open"][:2] == (3, 0)
    assert parent_stats["workspace.open"][2] < 1000.0
    assert ("work.create", "work.item.start", "work.item.complete") in by_names


async def test_interrupted_released_steps_deduplicate_tool_outcomes_without_internal_syscalls(
    tmp_path: Path,
) -> None:
    interrupted = await _recorded_and_observed_calls(
        "work_fact_before_receipt", tmp_path
    )
    ops, stats = max(interrupted.values(), key=lambda pair: len(pair[0]))
    assert [name for name, _ in ops] == [
        "work.create",
        "work.item.start",
        "work.item.complete",
    ]
    assert {name: count for name, (count, _, _) in stats.items()} == {
        "work.create": 1,
        "work.item.start": 1,
        "work.item.complete": 1,
    }

    approval = await _recorded_and_observed_calls("awaiting_approval", tmp_path)
    approval_ops, approval_stats = max(approval.values(), key=lambda pair: len(pair[0]))
    assert [name for name, _ in approval_ops] == ["shell.external"]
    assert set(approval_stats) == {"shell.external"}
