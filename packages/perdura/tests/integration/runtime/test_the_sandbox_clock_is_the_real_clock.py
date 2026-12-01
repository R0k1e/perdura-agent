"""The sandbox clock is the real clock.

The Step is Agent code run by a real Task in a real sandbox through the public
Run API, and the observation is the JSON line that Step prints.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import open_test_http_client
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

_MEASURE_ELAPSED_TIME = execute_python_turn(
    "Measuring how long a piece of work takes.",
    """import time
import datetime as datetime_mod

def import_asyncio():
    import asyncio


def from_asyncio():
    from asyncio import gather


def import_asyncio_submodule():
    import asyncio.tasks


def from_asyncio_submodule():
    from asyncio.tasks import Task


def import_private_asyncio():
    import _asyncio


def import_sleep():
    from time import sleep


def call_sleep():
    time.sleep(0)


refused = []
for check in (
    import_asyncio, from_asyncio, import_asyncio_submodule,
    from_asyncio_submodule, import_private_asyncio, import_sleep, call_sleep,
):
    try:
        check()
    except AttributeError:
        refused.append(True)
    else:
        refused.append(False)

try:
    asyncio
except NameError:
    prebound = False
else:
    prebound = True

# unittest.mock imports and uses the real asyncio through library builtins.
from unittest.mock import AsyncMock
library_result = await AsyncMock(return_value=7)()
try:
    raise HandleNotReady("pending")
except HandleNotReady:
    caught_not_ready = True
failure_reason = RunFailed("not possible").reason
report = {
    "refused": refused,
    "prebound": prebound,
    "library_result": library_result,
    "caught_not_ready": caught_not_ready,
    "interaction_error": issubclass(InteractionDeliveryFailed, Exception),
    "operation_error": issubclass(OperationFailed, Exception),
    "failure_reason": failure_reason,
    "monotonic": time.monotonic(),
    "perf_counter": time.perf_counter(),
    "time": time.time(),
    "time_ns": time.time_ns(),
    "now": datetime_mod.datetime.now(datetime_mod.timezone.utc).timestamp(),
    "utcnow": datetime_mod.datetime.utcnow().replace(tzinfo=datetime_mod.timezone.utc).timestamp(),
}
"""
    + written_report_return(),
)


def _host_clocks() -> dict[str, float | int]:
    wall = datetime.now(UTC).timestamp()
    return {
        "monotonic": time.monotonic(),
        "perf_counter": time.perf_counter(),
        "time": time.time(),
        "time_ns": time.time_ns(),
        "now": wall,
        "utcnow": wall,
    }


@pytest.mark.anyio
async def test_a_step_measures_real_elapsed_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_MEASURE_ELAPSED_TIME,)):
        async with open_test_http_client(store_root) as client:
            lower = _host_clocks()
            created_result = await client.contexts.create(
                ContextCreateRequest(
                    goal="measure elapsed time",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("run:measure-elapsed-time"),
            )
            assert isinstance(created_result, Success), created_result
            result = await wait_for_context_completion(
                client, SDKContextId(created_result.unwrap().context_id)
            )

            assert isinstance(result, Success), result

            run = result.unwrap()

            assert run.status is ContextGoalStatus.RETURNED, run.error

            upper = _host_clocks()
            readings = await read_written_json_object(
                store_root,
                ContextId(run.context_id),
                context="elapsed time",
            )

            assert readings.pop("refused") == [True] * 7
            assert readings.pop("prebound") is False
            assert readings.pop("library_result") == 7
            assert readings.pop("caught_not_ready") is True
            assert readings.pop("interaction_error") is True
            assert readings.pop("operation_error") is True
            assert readings.pop("failure_reason") == "not possible"
            assert readings.keys() == lower.keys()
            for reader, value in readings.items():
                assert lower[reader] <= value <= upper[reader], (reader, value)


pytestmark = pytest.mark.contract_family("runtime.sandbox")
