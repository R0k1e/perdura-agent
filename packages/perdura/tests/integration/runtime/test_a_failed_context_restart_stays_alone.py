"""A Context whose owner cannot restart stops alone; the Host keeps working.

One Workspace runs code while its store starts refusing commits. The code
ends, its result cannot be committed, and the Context's execution fails. Its
restart cannot open the Context again. Only that Context becomes unavailable
with its cause; the Host stays up and the Personal Context still answers.
"""

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_workspace_root,
)
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_WAIT_FOR_RELEASE = (
    "import asyncio\n"
    "from pathlib import Path\n"
    "while not Path('release').exists():\n"
    "    await asyncio.sleep(0.05)\n"
    "'released'"
)


async def _row(host: LaneHost, context_id: str) -> dict[str, object]:
    directory = await host.http.get("/ui-api/v1/workspaces")
    assert directory.status_code == 200, directory.text
    (row,) = (
        item for item in directory.json()["items"] if item["context_id"] == context_id
    )
    return row


async def test_a_context_whose_restart_fails_stops_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    turns = [code_tool_turn("Wait.", _WAIT_FOR_RELEASE), *(["Noted."] * 4)]
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            personal = await personal_context_id(host)
            await post_directed_message(host, workspace, "Wait for the release")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace,
                predicate=lambda state: bool(state.code_runs.running),
                what="the code to run",
            )
            with sqlite_transaction(
                context_store_path(root, ContextId(workspace))
            ) as connection:
                connection.execute(
                    "CREATE TRIGGER reject_actor_state_root BEFORE UPDATE ON "
                    "actor_state_root BEGIN SELECT RAISE(ABORT, "
                    "'injected owner commit failure'); END"
                )
            # The code ends; its result has no owner that can commit it.
            (context_workspace_root(root, ContextId(workspace)) / "release").touch()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while (await _row(host, workspace))["availability"] != "unavailable":
                    await anyio.sleep(0.1)
            # Past the restart delay the Host is still serving.
            await anyio.sleep(2)
            assert host.liveness.alive, host.liveness.failure

            await converse(host, personal, "Still there?")
            row = await _row(host, workspace)
            assert row["availability"] == "unavailable"
            assert row["unavailable_cause"] == "owner_failed"
            refused = await host.http.get(f"/ui-api/v1/contexts/{workspace}")
            assert refused.status_code == 503, refused.text
            assert refused.json()["detail"]["detail"]["cause"] == "owner_failed"
            assert host.liveness.alive, host.liveness.failure
