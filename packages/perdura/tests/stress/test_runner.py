from __future__ import annotations

import json
from pathlib import Path

import pytest

from .runner import StressConfig, StressObservation, run_stress


class PublicHttpConsumer:
    async def execute(self, iteration: int) -> StressObservation:
        return StressObservation(
            context_id=f"context-{iteration}",
            run_id=f"run-{iteration}",
            duration_seconds=0.01,
            resource_metrics={"requests": 1.0},
        )


@pytest.mark.asyncio
async def test_stress_runner_writes_versioned_report_for_public_http_consumer(
    tmp_path: Path,
) -> None:
    report = await run_stress(
        PublicHttpConsumer(),
        StressConfig(mode="http", scenario="job-list", iterations=2),
    )
    output = report.write(tmp_path / "stress-report.json")

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["mode"] == "http"
    assert payload["operation_count"] == 2
    assert payload["slo_failures"] == []
    assert payload["context_ids"] == ["context-0", "context-1"]


@pytest.mark.asyncio
async def test_stress_runner_reports_each_failed_operation_without_private_runtime_access() -> (
    None
):
    class FailingSdkConsumer:
        async def execute(self, iteration: int) -> StressObservation:
            if iteration == 1:
                raise RuntimeError("remote failure")
            return StressObservation(run_id=f"run-{iteration}")

    report = await run_stress(
        FailingSdkConsumer(),
        StressConfig(mode="sdk", scenario="task-status", iterations=3),
    )

    assert report.operation_count == 2
    assert report.slo_failures == ("iteration_1:RuntimeError",)
