"""Read what one Context spent from every output that states usage.

A real Host answers the HTTP reads, and the CLI reads the same Instance after
the Host stopped, so a test compares the figures an operator actually sees.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

import pytest
from anyio import to_thread
from perdura import __main__ as cli_entrypoint
from perdura.contracts.config.models import ModelEntryPatch
from perdura.infra.telemetry.usage_file import resolve_usage_file_path

from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    write_scripted_models,
)

type Output = dict[str, object]


@dataclass(frozen=True)
class PricedModel(ScriptedModel):
    """A scripted model with configured prices, so its measured calls cost."""

    def entry(self, inference_port: int) -> ModelEntryPatch:
        return (
            super()
            .entry(inference_port)
            .model_copy(
                update={"input_price_per_1m": 1000.0, "output_price_per_1m": 2000.0}
            )
        )


@asynccontextmanager
async def priced_inference(
    root: Path, responses: Sequence[ScriptedTurn]
) -> AsyncIterator[QueuedInferenceServer]:
    with QueuedInferenceServer(responses) as inference:
        await write_scripted_models(root, inference.port, (PricedModel(),))
        yield inference


async def host_usage_outputs(
    host: LaneHost, context_id: str, inference_id: str
) -> dict[str, Output]:
    """Every HTTP read that states the usage of this Context."""

    context = f"/ui-api/v1/contexts/{context_id}"
    inference = f"{context}/inferences/{inference_id}"
    reads: dict[str, tuple[str, dict[str, str | float]]] = {
        "summary": (f"{context}/summary", {}),
        "receipts": (f"{context}/receipts", {}),
        "period": (
            "/ui-api/v1/receipts/period",
            {"since": 0.0, "until": 4e9, "day_starts": 0.0},
        ),
        "diagnostics": ("/ui-api/v1/diagnostics/usage", {"context_id": context_id}),
        "inference_diagnostics": (
            "/ui-api/v1/diagnostics/usage",
            {"context_id": context_id, "inference_id": inference_id},
        ),
        "observability": (f"{context}/observability", {}),
        "inference_observability": (f"{inference}/observability", {}),
        "turns": (f"{inference}/turns", {}),
        "code_runs": (f"{context}/code-runs", {}),
        "instance": ("/ui-api/v1/observability/usage", {}),
        "window": ("/ui-api/v1/observability/usage", {"since": 0.0}),
    }
    outputs: dict[str, Output] = {}
    for name, (path, params) in reads.items():
        query = [*params.items()]
        if name == "period":
            query.append(("day_starts", 4e9))
        response = await host.http.get(path, params=query)
        assert response.status_code == 200, (name, response.text)
        outputs[name] = response.json()
    return outputs


async def _cli(
    root: Path, capsys: pytest.CaptureFixture[str], *arguments: str
) -> Output:
    capsys.readouterr()
    exit_code = await to_thread.run_sync(
        cli_entrypoint.main, ["--instance", str(root), *arguments]
    )
    printed = capsys.readouterr()
    assert exit_code == 0, printed.err
    return json.loads(printed.out)


async def cli_usage_outputs(
    root: Path, context_id: str, capsys: pytest.CaptureFixture[str]
) -> dict[str, Output]:
    """What the CLI states of this Context once no Host runs."""

    archive = root.parent / "usage-export.zip"
    archive.unlink(missing_ok=True)
    await _cli(
        root,
        capsys,
        *("export", "trajectory", "--context-id", context_id),
        *("--output", str(archive)),
    )
    with ZipFile(archive) as exported:
        usage = json.loads(exported.read("canonical/usage.json"))
    lines = resolve_usage_file_path(root).read_text(encoding="utf-8").splitlines()
    return {
        "cli_instance": await _cli(root, capsys, "observe", "usage"),
        "cli_window": await _cli(root, capsys, "observe", "usage", "--since", "2h"),
        "cli_context": await _cli(
            root, capsys, "observe", "usage", "--context-id", context_id
        ),
        "cli_wakes": await _cli(
            root, capsys, "observe", "wakes", "--context-id", context_id
        ),
        "cli_observed_context": await _cli(
            root, capsys, "observe", "context", "--context-id", context_id
        ),
        "cli_maintenance": await _cli(
            root, capsys, "observe", "maintenance", "--context-id", context_id
        ),
        "cli_export": usage,
        "usage_file": [
            bucket
            for line in lines
            if (bucket := json.loads(line))["context_id"] == context_id
        ][-1],
    }


__all__ = [
    "Output",
    "PricedModel",
    "cli_usage_outputs",
    "host_usage_outputs",
    "priced_inference",
]
