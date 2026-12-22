"""A native CodeRun starts with each Provider's sandbox environment.

A Provider may declare a mutator for the environment of the sandbox its SDK is
imported in. LiteLLM declares one that keeps its import offline and quiet. A
CodeRun's resident process is launched with the mutators of every Provider its
Context resolves, so Agent code that imports the SDK sees the same values.
"""

from __future__ import annotations

from ast import literal_eval
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.sdk_environment import (
    LITELLM_CONSOLE_LEVEL_CRITICAL,
    LITELLM_CONSOLE_LEVEL_ENV,
    LITELLM_MODE_ENV,
    LITELLM_MODE_PRODUCTION,
    LOCAL_MODEL_COST_MAP_ENV,
    LOCAL_MODEL_COST_MAP_VALUE,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.namespace")]

_NAMES = (LOCAL_MODEL_COST_MAP_ENV, LITELLM_MODE_ENV, LITELLM_CONSOLE_LEVEL_ENV)

_READ_THE_ENVIRONMENT = execute_python_turn(
    "Reading the Provider sandbox environment.",
    """import os
{
    name: os.environ.get(name)
    for name in ("LITELLM_LOCAL_MODEL_COST_MAP", "LITELLM_MODE", "LITELLM_LOG")
}""",
)

_DONE = "The Provider sandbox environment was read."


async def test_native_code_sees_the_litellm_sandbox_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)
    turns = (_READ_THE_ENVIRONMENT, _DONE)
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "Read the Provider sandbox environment.",
                    "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
                },
                headers=headers("provider-sandbox-env", "provider-sandbox-env"),
            )
            assert created.status_code == 200, created.text
            context_id = str(created.json()["context_id"])
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: any(
                    note.text == _DONE for note in snapshot.code_runs.notes
                ),
                what="the inference to read the Provider sandbox environment",
            )

    (code_run,) = state.code_runs.settled
    assert code_run.outcome is CodeRunOutcome.SUCCEEDED, code_run.traceback
    assert code_run.value_excerpt is not None
    assert literal_eval(code_run.value_excerpt) == {
        LOCAL_MODEL_COST_MAP_ENV: LOCAL_MODEL_COST_MAP_VALUE,
        LITELLM_MODE_ENV: LITELLM_MODE_PRODUCTION,
        LITELLM_CONSOLE_LEVEL_ENV: LITELLM_CONSOLE_LEVEL_CRITICAL,
    }
