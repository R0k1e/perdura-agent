"""A trajectory archive's result is the public result of the same Context.

A real Context ends on a Host, once by returning and once because its provider
refuses every request. Each archive's `canonical/result.json` equals what
`contexts.result` returns for it, and the manifest calls each one complete.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from zipfile import ZipFile

import anyio
import pytest
from helpers.context_completion import wait_for_context_result
from helpers.http_app import open_test_http_client
from helpers.queued_inference import (
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from perdura.cli.composition import trajectory
from perdura.infra.config.paths import build_instance_paths
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("cli.public")

_PROVIDER_REJECTS_THE_REQUEST = 401


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("turn", "status"),
    (
        (
            execute_python_turn("Returning the answer.", 'return {"answer": 42}'),
            ContextGoalStatus.RETURNED,
        ),
        (_PROVIDER_REJECTS_THE_REQUEST, ContextGoalStatus.FAILED),
    ),
    ids=("returned", "provider-fault"),
)
async def test_the_archived_result_equals_the_public_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    turn: ScriptedTurn,
    status: ContextGoalStatus,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (turn,)):
        async with open_test_http_client(store_root) as client:
            created = await client.contexts.create(
                ContextCreateRequest(
                    goal="return the answer",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("context:export-equals-result"),
            )
            assert isinstance(created, Success), created
            raw_context_id = str(created.unwrap().context_id)
            context_id = ContextId(raw_context_id)
            waited = await wait_for_context_result(client, context_id)
            assert isinstance(waited, Success), waited
            assert waited.unwrap().status is status, waited
            public = await client.contexts.result(context_id)
            assert isinstance(public, Success), public

    output = tmp_path / "trajectory.zip"
    exit_code = await anyio.to_thread.run_sync(
        functools.partial(
            trajectory.run_trajectory_export,
            paths=build_instance_paths(
                repo_root=store_root.parent, instance_dir=store_root
            ),
            context_id=raw_context_id,
            output=output,
        )
    )
    assert exit_code == 0
    with ZipFile(output) as archive:
        archived = json.loads(archive.read("canonical/result.json"))
        manifest = json.loads(archive.read("manifest.json"))
    assert archived == public.unwrap().model_dump(mode="json")
    assert manifest["complete"] is True
