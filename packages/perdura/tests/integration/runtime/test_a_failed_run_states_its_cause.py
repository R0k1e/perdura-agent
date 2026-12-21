"""A failed run states its cause to the Dashboard and to the Host log.

The Dashboard progress view carried only the run's recorded failure text, so a
person was shown either nothing or the runtime's diagnostic sentence, and the
Host log had no record of the failure at all. The run summary now carries the
cause derived from the recorded failure origin, and the run loop logs the
failure once, with the run's identity, when it sees the run settle as failed.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING
from zipfile import ZipFile

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from loguru import logger
from perdura.abi.execution.run_phase import RunPhase
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

if TYPE_CHECKING:
    from loguru import Message

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_REASON = "the export folder does not exist"

_AGENT_REPORTS_FAILURE = execute_python_turn(
    "The folder is not there.",
    f"""raise RunFailed("{_REASON}")""",
)


@contextmanager
def _logged_run_failures() -> Iterator[list[tuple[str, object, dict[str, object]]]]:
    records: list[tuple[str, object, dict[str, object]]] = []

    def record(message: Message) -> None:
        failure = message.record["extra"].get("run_failure")
        if isinstance(failure, dict):
            records.append(
                (
                    message.record["level"].name,
                    message.record["extra"].get("run_id"),
                    failure,
                )
            )

    sink_id = logger.add(record, level="INFO")
    try:
        yield records
    finally:
        logger.remove(sink_id)


async def test_a_failed_run_states_its_cause_and_is_logged_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    with _logged_run_failures() as logged:
        async with scripted_inference(
            store_root, monkeypatch, (_AGENT_REPORTS_FAILURE,)
        ):
            async with open_lane_host(store_root) as host:
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Summarise the exports",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("a-failed-run-states-its-cause"),
                )
                assert isinstance(created, Success), created
                context_id = created.unwrap().context_id
                failed = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda snapshot: any(
                        run.phase is RunPhase.FAILED for run in snapshot.runs
                    ),
                    what="the run to settle as failed",
                )
                (failed_run,) = (
                    run for run in failed.runs if run.phase is RunPhase.FAILED
                )
                run_id = str(failed_run.invocation.run_id)
                progress = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/progress"
                )
                assert progress.status_code == 200, progress.text
                (summary,) = (
                    run
                    for run in progress.json()["inferences"]
                    if run["inference_id"] == run_id
                )
                assert summary["phase"] == "failed"
                assert summary["failure_cause"] == "agent_reported"
                assert summary["failure"] == _REASON
                diagnosis = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/inferences/{run_id}/diagnosis"
                )
                assert diagnosis.status_code == 200, diagnosis.text
                assert diagnosis.headers["content-type"] == "application/zip"
                with ZipFile(BytesIO(diagnosis.content)) as archive:
                    assert _REASON.encode() in archive.read("messages.jsonl")
            first_lifetime = list(logged)
            async with open_lane_host(store_root) as reopened:
                await wait_for_context_state(
                    host_server_state(reopened.app),
                    context_id=context_id,
                    predicate=lambda snapshot: any(
                        run.phase is RunPhase.FAILED for run in snapshot.runs
                    ),
                    what="the failed run after Host restart",
                )
    assert [(level, logged_run) for level, logged_run, _ in first_lifetime] == [
        ("WARNING", run_id)
    ]
    assert first_lifetime[0][2]["origin"] == "agent_claimed"
    assert logged == first_lifetime


async def test_a_failed_model_request_is_stated_as_the_cause_of_its_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(tmp_path, monkeypatch, (400,)):
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            await post_directed_message(host, context_id, "Summarise the exports")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: any(
                    run.phase is RunPhase.FAILED for run in state.runs
                ),
                what="the Inference to fail",
            )
            listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
            assert listed.status_code == 200, listed.text
            (failed,) = (
                run for run in listed.json()["items"] if run["phase"] == "failed"
            )
            assert failed["failure_cause"] == "model_request_failed"
            assert failed["model_failure"]["status"] == 400
