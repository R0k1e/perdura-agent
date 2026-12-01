"""Host bindings reach open WorkItems across fresh minus_n interpreters.

Completion scenarios use the real scripted Host, immutable resource reads and
Dashboard version history. Every Host has an isolated home and instance.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest
import yaml
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
)
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.ablation import AblationLevel
from perdura.kernel.context.observation import context_read_observation
from perdura.kernel.execution.models import StepTerminalKind
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_GOAL = "Record the WorkItems and finish them."
_RETURN = execute_python_turn("Returning.", "return 'done'")


def _printed(payload: object, key: str) -> str:
    """The value of one `key=value` line a Step printed, as the model saw it."""

    found = re.findall(rf"{key}=\[([A-Za-z0-9:_/.,-]*)\]", str(payload))
    assert found, f"no {key}= line reached the model"
    return found[-1]


async def _run_scripted_task(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    level: AblationLevel,
    turns: tuple[ExecutePythonTurn, ...],
    expected_contents: tuple[str, ...] | None = None,
    expected_titles: tuple[str, ...] | None = None,
) -> list[object]:
    root.mkdir(parents=True)
    instance_config_path(root).write_text(
        yaml.safe_dump({"runtime": {"ablation": {"level": level.value}}}),
        encoding="utf-8",
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal=_GOAL,
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey(f"work-open-{level.value}"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            response = await host.http.get(
                f"/api/v1/contexts/{context_id}/completion",
                params={"wait_for_result": True},
            )
            assert response.status_code == 200, response.text
            report = response.json()
            assert report["status"] == "returned", report
            assert report["output"] == "done"
            assert inference.request_count == len(turns)
            snapshot = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert len(snapshot.steps) == len(turns)
            assert all(
                step.terminal is not None
                and step.terminal.kind is StepTerminalKind.COMPLETED
                for step in snapshot.steps
            ), tuple(step.terminal for step in snapshot.steps)
            if expected_contents is not None:
                observed = await context_read_observation(
                    snapshot, host_server_state(host.app).services.runtime
                )
                assert (observed.latest_result is None) == (not expected_contents)
                if observed.latest_result is not None:
                    assert observed.latest_result.ref.version == len(expected_contents)
                results = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/results"
                )
                assert results.status_code == 200, results.text
                items = results.json()["items"]
                assert len(items) == int(bool(expected_contents))
                if expected_contents:
                    result = items[0]
                    assert result["version"] == len(expected_contents)
                    detail = await host.http.get(
                        f"/ui-api/v1/contexts/{context_id}/results/{result['result_id']}"
                    )
                    assert detail.status_code == 200, detail.text
                    versions = detail.json()["versions"]
                    if expected_titles is not None:
                        assert (
                            tuple(version["title"] for version in versions)
                            == expected_titles
                        )
                    assert [version["version"] for version in versions] == list(
                        range(1, len(expected_contents) + 1)
                    )
                    assert len({version["work_item_id"] for version in versions}) == 1
                    for version, content in zip(
                        versions, expected_contents, strict=True
                    ):
                        resource_id = version["resources"][0]["resource_id"]
                        frozen = await host.http.get(
                            f"/ui-api/v1/contexts/{context_id}/resources/{resource_id}"
                        )
                        assert frozen.status_code == 200, frozen.text
                        assert frozen.text == content
            destination = os.environ.get("PERDURA_WORKITEM_PROMPT_OUTPUT")
            if destination is not None:
                Path(destination).write_text(
                    json.dumps(
                        inference.received_payloads, ensure_ascii=False, indent=2
                    ),
                    encoding="utf-8",
                )
            return list(inference.received_payloads)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The provider program uses the host-bound WorkItem, print and return only.",
)
@pytest.mark.anyio
async def test_minus_n_host_binding_reaches_open_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "Record a commitment.",
            "prior = await work.create('Write the summary', "
            "done_when='The summary exists.')\n"
            "print(f'created=[{prior.work_item_id}]')\n"
            "await man('work')\nawait man(prior)",
        ),
        execute_python_turn(
            "Finish through the fresh host binding.",
            "print(f'seen=[{write_the_summary.work_item_id}/{write_the_summary.phase}]')\n"
            "await write_the_summary.start()\n"
            "await write_the_summary.complete()\n"
            "print(f'finished=[{write_the_summary.phase}]')",
        ),
        _RETURN,
    )
    payloads = await _run_scripted_task(
        tmp_path / "host-binding",
        monkeypatch,
        level=AblationLevel.MINUS_N,
        turns=turns,
    )
    created = _printed(payloads[1], "created")
    assert _printed(payloads[2], "seen") == f"{created}/ready"
    assert _printed(payloads[2], "finished") == "completed"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider writes files and drives WorkItem completion without launching processes.",
)
@pytest.mark.anyio
async def test_completion_snapshots_each_reopened_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "Deliver the first version.",
            "report = await work.create('Write a report', done_when='The report exists.')\n"
            "await report.start()\n"
            "path = me.agentdir / 'report.md'\n"
            "path.write_text('First conclusion')\n"
            "await report.complete(files=[str(path)])\n"
            "print('version=[' + str(report.result['version']) + ']')\n"
            "path.write_text('Unpublished edits')",
        ),
        execute_python_turn(
            "Reopen and deliver another version.",
            "await report.start()\n"
            "await report.update(done_when='The report is revised.')\n"
            "path.write_text('Second conclusion')\n"
            "await report.complete(files=[str(path)], title='Revised report')\n"
            "print('version=[' + str(report.result['version']) + ']')\n"
            "path.write_text('Later edits')",
        ),
        execute_python_turn(
            "Cancel later work while retaining its published versions.",
            "await report.start()\nawait report.cancel()",
        ),
        _RETURN,
    )
    payloads = await _run_scripted_task(
        tmp_path / "versions",
        monkeypatch,
        level=AblationLevel.FULL,
        turns=turns,
        expected_contents=("First conclusion", "Second conclusion"),
        expected_titles=("Write a report", "Revised report"),
    )
    assert _printed(payloads[1], "version") == "1"
    assert _printed(payloads[2], "version") == "2"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider writes a draft and completes without files; no process is launched.",
)
@pytest.mark.anyio
async def test_a_draft_and_completion_without_files_record_no_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _run_scripted_task(
        tmp_path / "no-result",
        monkeypatch,
        level=AblationLevel.FULL,
        expected_contents=(),
        turns=(
            execute_python_turn(
                "Record work and write a draft.",
                "draft = await work.create('Draft notes', done_when='The notes exist.')\n"
                "await draft.start()\n"
                "(me.agentdir / 'notes.md').write_text('Ordinary draft')",
            ),
            execute_python_turn(
                "Complete with no deliverable.", "await draft.complete()"
            ),
            _RETURN,
        ),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program writes a test file and exercises WorkItem refusals without launching processes.",
)
@pytest.mark.anyio
async def test_refused_completion_does_not_record_a_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = """item = await work.create('Check refusals', done_when='The checks finished.')
path = me.agentdir / 'refusal.md'
path.write_text('A file is not a result by itself')
refused = 0
try:
    await item.complete(files=[str(path)])
except OperationFailed:
    refused += 1
await item.start()
try:
    await item.complete(files=[str(me.agentdir / 'missing.md')])
except OperationFailed:
    refused += 1
await item.wait(timeout=86400)
try:
    await item.complete(files=[str(path)])
except OperationFailed:
    refused += 1
await item.withdraw()
await item.complete()
try:
    await item.complete(files=[str(path)])
except OperationFailed:
    refused += 1
try:
    await item.update(goal='Change a completed commitment')
except OperationFailed:
    refused += 1
await item.start()
await item.cancel()
try:
    await item.start()
except OperationFailed:
    refused += 1
try:
    await item.complete(files=[str(path)])
except OperationFailed:
    refused += 1
print('refused=[' + str(refused) + ']')
"""
    payloads = await _run_scripted_task(
        tmp_path / "refusals",
        monkeypatch,
        level=AblationLevel.FULL,
        expected_contents=(),
        turns=(
            execute_python_turn("Exercise completion refusals.", code),
            _RETURN,
        ),
    )
    assert _printed(payloads[1], "refused") == "7"
