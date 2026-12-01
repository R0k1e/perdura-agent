"""A trajectory archive gives every Step's prompt back from one line per Step.

A real multi-Step Context is exported through `run_trajectory_export`, and every
Step's snapshot is rebuilt from the ZIP's two prompt members alone. Each must
equal what `assemble_recorded_prompt` returns over the same Context store
(TET-A-SNAPSHOT-IS-ITS-FRONT-THE-LINES-BEFORE-IT-AND-ITS-LINE).
"""

from __future__ import annotations

import functools
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import anyio
import pytest
from helpers.context_completion import wait_for_context_result
from helpers.http_app import open_test_http_client, read_test_context_state
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.trajectory_prompt_members import (
    PROMPT_DEFINITIONS_MEMBER,
    STEP_PROMPTS_MEMBER,
    prompt_definitions,
    reconstructed_snapshots,
    step_prompt_lines,
)
from perdura.cli.composition import trajectory
from perdura.infra.config.paths import build_instance_paths
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
from perdura.primitive.identities import StepId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("cli.public")

_TURNS = (
    execute_python_turn(
        "Counting the first batch.",
        """first = sum(range(10))
print(f"first batch: {first}")""",
    ),
    execute_python_turn(
        "Counting the second batch.",
        """second = first + sum(range(10, 20))
print(f"second batch: {second}")""",
    ),
    execute_python_turn(
        "Returning the total.",
        """return {"total": second}""",
    ),
)


@pytest.mark.anyio
async def test_every_step_snapshot_is_rebuilt_from_the_archive_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, _TURNS) as inference:
        async with open_test_http_client(store_root) as client:
            created = await client.contexts.create(
                ContextCreateRequest(
                    goal="add two batches of numbers",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("context:each-turn-once"),
            )
            assert isinstance(created, Success), created
            context = created.unwrap()
            result = await wait_for_context_result(
                client, ContextId(context.context_id)
            )
            state = await read_test_context_state(store_root, context.context_id)
        assert isinstance(result, Success), result
        assert inference.request_count == len(_TURNS)
    goal = result.unwrap()
    assert goal.status is ContextGoalStatus.RETURNED, goal.error

    output = tmp_path / "trajectory.zip"
    # The export is a synchronous CLI composition that runs its own event loop.
    exit_code = await anyio.to_thread.run_sync(
        functools.partial(
            trajectory.run_trajectory_export,
            paths=build_instance_paths(
                repo_root=store_root.parent,
                instance_dir=store_root,
            ),
            context_id=str(context.context_id),
            output=output,
        )
    )
    assert exit_code == 0
    with ZipFile(output) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}

    exported_result = json.loads(files["canonical/result.json"])
    assert exported_result["status"] == goal.status.value
    assert exported_result["output"] == {"total": 190}

    own_steps = state.steps
    assert len(own_steps) == len(_TURNS)

    lines = step_prompt_lines(files)
    assert [line["step_id"] for line in lines] == [
        str(step.step_id) for step in own_steps
    ]
    assert {line["snapshot_source"] for line in lines} == {"state"}
    assert set(prompt_definitions(files)) == {
        line["definition_digest"] for line in lines
    }

    reconstructed = reconstructed_snapshots(files)
    assembled = {
        str(step.step_id): prompt.model_dump(mode="json")
        for step in own_steps
        for prompt in (assemble_recorded_prompt(StepId(step.step_id), state),)
        if prompt is not None
    }
    assert set(assembled) == {str(step.step_id) for step in own_steps}
    assert reconstructed == assembled
    assert [
        len(reconstructed[str(step.step_id)]["retained_turns"]) for step in own_steps
    ] == list(range(len(_TURNS)))

    manifest = json.loads(files["manifest.json"])
    listed = {row["path"]: row for row in manifest["files"]}
    assert set(listed) == set(files) - {"manifest.json"}
    for member in (STEP_PROMPTS_MEMBER, PROMPT_DEFINITIONS_MEMBER):
        assert listed[member]["byte_size"] == len(files[member])
        assert listed[member]["sha256"] == hashlib.sha256(files[member]).hexdigest()
    assert listed[STEP_PROMPTS_MEMBER]["record_count"] == len(lines)

    exported_identity_keys = {
        "run_id",
        "execution_id",
        "source_run_id",
        "created_by_run_id",
        "owner_run_id",
        "control_execution_id",
    }

    def identity_paths(value: object) -> list[str]:
        if isinstance(value, dict):
            return [
                key
                for key in value
                if isinstance(key, str) and key in exported_identity_keys
            ] + [key for item in value.values() for key in identity_paths(item)]
        if isinstance(value, list):
            return [key for item in value for key in identity_paths(item)]
        return []

    for name, content in files.items():
        for line in content.splitlines():
            assert identity_paths(json.loads(line)) == [], name
