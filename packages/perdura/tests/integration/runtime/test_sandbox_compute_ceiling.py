"""Compute ceilings on the sandbox process, observed end to end.

Every test here drives the public run API against a real instance, a real
inference peer, and a real sandbox subprocess. The ceilings are OS resource
limits installed inside that subprocess, so nothing about them is observable
through a stand-in: the assertions read what the running sandbox reports about
itself, what the Step failure says, and what the persisted boot record carries.
"""

from __future__ import annotations

import json
import platform
import resource
from pathlib import Path

import pytest
import yaml
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import (
    open_test_http_client,
    read_test_context_state,
    read_test_context_step_detail,
    read_test_context_steps,
)
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.context import ContextExecutionStatus
from perdura.infra.config.paths import instance_config_path
from perdura.infra.diagnostics.diagnostic_bundle_sandbox import (
    collect_diagnostic_bundle_sandbox,
)
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.primitive.identities import ContextId as OwnerContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_ADDRESS_SPACE_CEILING_MB = 1024
_ADDRESS_SPACE_CEILING_BYTES = _ADDRESS_SPACE_CEILING_MB * 1024 * 1024
_CPU_CEILING_SECONDS = 4
_CPU_CEILING_HARD_SECONDS = _CPU_CEILING_SECONDS + 1
# What `getrlimit` reports for a resource with no ceiling, asked of the platform
# rather than written down: Linux says -1 and macOS says 2**63-1, so the literal
# asserted the platform instead of the absence of a limit.
_UNLIMITED = resource.RLIM_INFINITY

_CEILING_REPORT_BODY = """import resource
address_space_soft, address_space_hard = resource.getrlimit(resource.RLIMIT_AS)
cpu_soft, cpu_hard = resource.getrlimit(resource.RLIMIT_CPU)
report = {
    "address_space_soft": address_space_soft,
    "address_space_hard": address_space_hard,
    "cpu_soft": cpu_soft,
    "cpu_hard": cpu_hard,
}
""" + written_report_return()

# Reserving more address space than the ceiling other tests configure. The Step
# only completes where no address-space ceiling was installed.
_RESERVE_PAST_CEILING_PRELUDE = f"""import mmap
reservation = mmap.mmap(-1, {4 * _ADDRESS_SPACE_CEILING_BYTES})
reservation.close()
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only numeric resource ceilings are interpolated into the fixed limit-observation program; it creates no environment.",
)
def _report_ceilings_steps(prelude: str):
    """The Step that reads the ceilings in force and prints them."""

    return (
        execute_python_turn(
            "Reading the ceilings in force.",
            f"{prelude}{_CEILING_REPORT_BODY}",
        ),
    )


_REPORT_CEILINGS_STEPS = _report_ceilings_steps("")
_RESERVE_THEN_REPORT_CEILINGS_STEPS = _report_ceilings_steps(
    _RESERVE_PAST_CEILING_PRELUDE
)

# Neither ceiling-exhausting block returns. What each scenario observes is the
# Step's own terminal error, and the allocation or the spin loop below is what
# produces it; a return is its own block now, and a block that must die inside
# its own body cannot also be the block that returns.
_EXCEED_ADDRESS_SPACE_CODE = execute_python_turn(
    "Allocating past the address-space ceiling.",
    """oversized = bytearray(6 * 1024 * 1024 * 1024)""",
)

_BURN_CPU_CODE = execute_python_turn(
    "Burning CPU past the ceiling.",
    """import time
wall_deadline = time.time() + 120.0
spins = 0
while time.time() < wall_deadline:
    spins += 1""",
)


def _write_security_overlay(store_root: Path, **security: object) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump({"runtime": {"security": dict(security)}}, sort_keys=True),
        encoding="utf-8",
    )


async def _run(client: Client, task: str):
    result = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    result = await wait_for_context_completion(
        client, SdkContextId(result.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


async def _boot_record_ceilings(
    store_root: Path,
    context_id: str,
) -> object:
    state = await read_test_context_state(store_root, OwnerContextId(context_id))
    observed = state.steps[-1]
    collected = collect_diagnostic_bundle_sandbox(
        store_root=store_root,
        context_id=context_id,
        run_id=str(observed.run_id),
        attempt=observed.attempt,
    )
    {warning.code for warning in collected.warnings}
    payloads = [
        payload for payload in collected.files if payload.relative_path == "boot_state"
    ]
    assert len(payloads) == 1, [payload.relative_path for payload in collected.files]
    boot_record = json.loads(payloads[0].content.decode("utf-8"))
    assert isinstance(boot_record, dict), boot_record
    return boot_record["compute_ceilings"]


@pytest.mark.anyio
@pytest.mark.skipif(
    platform.system() == "Darwin",
    reason=(
        "Darwin never installs the address-space ceiling, so it "
        "cannot be exceeded or attributed there -- this scenario does not "
        "apply on that platform."
    ),
)
async def test_address_space_ceiling_names_itself_and_the_task_keeps_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    responses = (_EXCEED_ADDRESS_SPACE_CODE, *_REPORT_CEILINGS_STEPS)
    async with scripted_inference(store_root, monkeypatch, responses):
        _write_security_overlay(
            store_root,
            rlimit_as_mb=float(_ADDRESS_SPACE_CEILING_MB),
            rlimit_cpu_seconds=0,
        )

        async with open_test_http_client(store_root) as client:
            result = await _run(client, "exceed the sandbox address-space ceiling")

            # The Task survived the exhausted Step: its next Steps ran in a sandbox that
            # still holds the address-space ceiling and no CPU ceiling at all.
            assert (
                context_execution_status(result.state) is ContextExecutionStatus.IDLE
            ), result.error
            assert await read_written_json_object(
                store_root,
                ContextId(result.context_id),
                context="address-space ceilings",
            ) == {
                "address_space_soft": _ADDRESS_SPACE_CEILING_BYTES,
                "address_space_hard": _ADDRESS_SPACE_CEILING_BYTES,
                "cpu_soft": _UNLIMITED,
                "cpu_hard": _UNLIMITED,
            }

            steps = await read_test_context_steps(
                store_root, ContextId(result.context_id)
            )
            assert tuple(step.status for step in steps) == ("failed", "succeeded")
            failed_detail = await read_test_context_step_detail(
                store_root,
                ContextId(result.context_id),
                steps[0].step_id,
            )
            assert failed_detail.error is not None
            summary = failed_detail.error.summary
            assert "MemoryError" in summary
            assert "rlimit_as_mb" in summary
            assert f"configured_value={float(_ADDRESS_SPACE_CEILING_MB)}" in summary

            assert await _boot_record_ceilings(store_root, result.context_id) == {
                "rlimit_as_mb": float(_ADDRESS_SPACE_CEILING_MB),
                "rlimit_cpu_seconds": 0,
            }


@pytest.mark.anyio
async def test_cpu_ceiling_is_the_reported_cause_and_the_instance_keeps_serving(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    responses = (_BURN_CPU_CODE, *_RESERVE_THEN_REPORT_CEILINGS_STEPS)
    async with scripted_inference(store_root, monkeypatch, responses):
        _write_security_overlay(
            store_root,
            rlimit_as_mb=0.0,
            rlimit_cpu_seconds=_CPU_CEILING_SECONDS,
        )

        async with open_test_http_client(store_root) as client:
            exhausted = await _run(client, "exceed the sandbox CPU ceiling")
            recovered = await _run(client, "work normally after a ceiling failure")

            # The CPU ceiling was reached first; the Step never reached step_timeout.
            assert exhausted.error is not None
            assert exhausted.failure_origin is RunFailureClaimOrigin.SYSTEM_LIMIT, (
                exhausted.output
            )
            assert exhausted.error is not None
            assert "rlimit_cpu_seconds" in exhausted.error
            assert f"configured_value={_CPU_CEILING_SECONDS}" in exhausted.error

            steps = await read_test_context_steps(
                store_root, ContextId(exhausted.context_id)
            )
            assert tuple(step.status for step in steps) == ("failed",)
            errored_detail = await read_test_context_step_detail(
                store_root,
                ContextId(exhausted.context_id),
                steps[0].step_id,
            )
            assert errored_detail.error is not None
            assert "rlimit_cpu_seconds" in errored_detail.error.summary

            assert await _boot_record_ceilings(store_root, exhausted.context_id) == {
                "rlimit_as_mb": 0.0,
                "rlimit_cpu_seconds": _CPU_CEILING_SECONDS,
            }

            # Only the offending Task's own sandbox died. The next Task runs normally in
            # a sandbox that boots fresh with the same ceilings in force, and reserves
            # more address space than the opted-out ceiling would have allowed.
            assert (
                context_execution_status(recovered.state) is ContextExecutionStatus.IDLE
            ), recovered.error
            assert await read_written_json_object(
                store_root,
                ContextId(recovered.context_id),
                context="recovered CPU ceilings",
            ) == {
                "address_space_soft": _UNLIMITED,
                "address_space_hard": _UNLIMITED,
                "cpu_soft": _CPU_CEILING_SECONDS,
                "cpu_hard": _CPU_CEILING_HARD_SECONDS,
            }


@pytest.mark.anyio
async def test_shipped_defaults_install_no_address_space_ceiling_and_keep_the_cpu_ceiling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shipped = SecurityConfig()
    assert shipped.rlimit_as_mb == 0.0

    store_root = tmp_path / "instance"
    responses = _REPORT_CEILINGS_STEPS
    async with scripted_inference(store_root, monkeypatch, responses):
        async with open_test_http_client(store_root) as client:
            result = await _run(client, "run one ordinary Step at shipped defaults")

            assert (
                context_execution_status(result.state) is ContextExecutionStatus.IDLE
            ), result.error
            assert await read_written_json_object(
                store_root,
                ContextId(result.context_id),
                context="shipped-default ceilings",
            ) == {
                "address_space_soft": _UNLIMITED,
                "address_space_hard": _UNLIMITED,
                "cpu_soft": shipped.rlimit_cpu_seconds,
                "cpu_hard": shipped.rlimit_cpu_seconds + 1,
            }

            assert await _boot_record_ceilings(store_root, result.context_id) == {
                "rlimit_as_mb": 0.0,
                "rlimit_cpu_seconds": shipped.rlimit_cpu_seconds,
            }


pytestmark = pytest.mark.contract_family("runtime.sandbox")
