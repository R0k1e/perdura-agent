"""Bounded Public HTTP/Remote SDK stress runner and CI report format."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, Protocol

StressMode = Literal["http", "sdk"]


@dataclass(frozen=True)
class StressConfig:
    mode: StressMode
    scenario: str
    iterations: int = 1
    budget_seconds: float = 30.0


@dataclass(frozen=True)
class StressObservation:
    context_id: str | None = None
    run_id: str | None = None
    duration_seconds: float = 0.0
    resource_metrics: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class StressReport:
    schema_version: int
    mode: StressMode
    scenario: str
    operation_count: int
    slo_failures: tuple[str, ...]
    resource_metrics: dict[str, float]
    context_ids: tuple[str, ...]
    run_ids: tuple[str, ...]

    def write(self, output: Path) -> Path:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(asdict(self), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return output


class PublicConsumer(Protocol):
    async def execute(self, iteration: int) -> StressObservation: ...


async def run_stress(consumer: PublicConsumer, config: StressConfig) -> StressReport:
    """Run a bounded scenario through only a Public HTTP or Remote SDK consumer."""

    if config.iterations < 1:
        raise ValueError("iterations must be positive")
    if config.budget_seconds <= 0:
        raise ValueError("budget_seconds must be positive")
    started = time.monotonic()
    observations: list[StressObservation] = []
    failures: list[str] = []
    for iteration in range(config.iterations):
        if time.monotonic() - started >= config.budget_seconds:
            failures.append("budget_exceeded")
            break
        try:
            observations.append(await consumer.execute(iteration))
        except (
            Exception
        ) as exc:  # report every operation failure, then stop at the bound
            failures.append(f"iteration_{iteration}:{type(exc).__name__}")
    metrics: dict[str, float] = {}
    for observation in observations:
        for key, value in observation.resource_metrics.items():
            metrics[key] = metrics.get(key, 0.0) + value
    return StressReport(
        schema_version=1,
        mode=config.mode,
        scenario=config.scenario,
        operation_count=len(observations),
        slo_failures=tuple(failures),
        resource_metrics=metrics,
        context_ids=tuple(
            item.context_id for item in observations if item.context_id is not None
        ),
        run_ids=tuple(item.run_id for item in observations if item.run_id is not None),
    )
