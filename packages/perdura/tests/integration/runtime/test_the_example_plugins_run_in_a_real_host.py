"""The example Plugins work when a Host runs them as an author's packages."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, first_turn_ends
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]

_EXAMPLES = Path(__file__).resolve().parents[5] / "examples" / "plugins"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Calls the example Plugins, whose code reads configuration and starts nothing.",
)
def _use_the_examples():
    return execute_python_turn(
        "Call every Tool of the two examples.",
        """session = await example_connect("reports")
assert session.connection_name == "reports"
await session.close()
assert await example_status() == {"configured": False}
assert await config_state() == {
    "api_key_configured": False, "region_configured": False
}""",
    )


async def test_every_call_of_the_example_plugins_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(
            store_root, monkeypatch, ("Ready.", _use_the_examples(), "Done.")
        ) as inference,
        open_lane_host(store_root) as host,
    ):
        created = (
            await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Try the examples.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                        plugins=[
                            _EXAMPLES / "example_tool",
                            _EXAMPLES / "example_config",
                        ],
                    ),
                ),
                idempotency_key=IdempotencyKey("examples"),
            )
        ).unwrap()
        await first_turn_ends(host, str(created.context_id))
        await converse(host, str(created.context_id), "Go on.")
    # What the model reads as the result of its code.
    told = json.loads(inference.received_payloads[2]["messages"][-1]["content"])
    assert told["outcome"] == "succeeded", told
