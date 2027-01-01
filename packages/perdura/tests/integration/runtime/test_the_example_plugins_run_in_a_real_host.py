"""The example Plugins work when a Host runs them as an author's packages."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, first_turn_ends, run_steps
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.syscall import OperationOutcome
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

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


_OWN_MESSAGE = """

class ExampleNoted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    text: str

def reduce_noted(state: BaseModel, message: object) -> BaseModel:
    raise RuntimeError("the runtime called the reducer of a package")

def message_definitions(*, scope):
    from perdura.abi.notice.message_definition import MessageDefinition
    from perdura.abi.notice.message_name import parse_message_name
    from perdura.primitive.identities import SchemaVersion

    return (
        MessageDefinition(
            name=parse_message_name("plugin.example_tool.noted"),
            scope=scope,
            payload=ExampleNoted,
            schema_version=SchemaVersion(1),
            reducer=reduce_noted,
        ),
    )

class NotedPresentation:
    def __call__(self, message, context):
        raise RuntimeError("the runtime called the presentation of a package")

PRESENTER = NotedPresentation()

def message_presentations():
    from perdura.abi.notice.message_name import parse_message_name
    from perdura.abi.notice.message_transform import (
        MessagePresentation,
        MessagePresentationRegistration,
    )
    from perdura.abi.notice.message_visibility import (
        FixedLane,
        MessageVisibility,
        OwnRunAudience,
        WakeNever,
    )

    return (
        MessagePresentationRegistration(
            target=parse_message_name("plugin.example_tool.noted"),
            presentation=MessagePresentation(projector=PRESENTER),
            visibility=MessageVisibility(
                audience=OwnRunAudience(field="text"),
                wake=WakeNever(),
                lane=FixedLane(),
            ),
        ),
    )
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Calls the example status Tool, which reads configuration.",
)
def _show_the_status():
    return execute_python_turn("Show the status.", "print(await example_status())")


async def test_a_package_with_a_message_of_its_own_installs_and_its_results_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "example_tool"
    shutil.copytree(_EXAMPLES / "example_tool", package)
    source = package / "dev.perdura" / "plugin.py"
    source.write_text(source.read_text() + _OWN_MESSAGE)
    manifest = json.loads((package / "plugin.json").read_text())
    manifest["extensions"]["dev.perdura"]["definitions"] = [
        {"name": "plugin.example_tool.noted", "schema_version": 1}
    ]
    (package / "plugin.json").write_text(json.dumps(manifest))
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(
            store_root, monkeypatch, (_show_the_status(), "Done.")
        ) as inference,
        open_lane_host(store_root) as host,
    ):
        inference.note_alone("opening")
        created = (
            await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Try the example.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID, mcp_servers=[], plugins=[package]
                    ),
                ),
                idempotency_key=IdempotencyKey("own-reducer"),
            )
        ).unwrap()
        context_id = str(created.context_id)
        run_id = await converse(host, context_id, "Go on.")
        [shown] = await run_steps(host, context_id, run_id)
    told = json.loads(inference.received_payloads[-1]["messages"][-1]["content"])
    assert told["outcome"] == "succeeded", told
    assert "{'configured': False}" in json.dumps(told), told
    call, operation = sorted(
        (item for item in shown.tool_calls if item.name == "example_status"),
        key=lambda item: not item.tool_call,
    )
    assert call.tool_call and not operation.tool_call
    assert operation.parent_operation_id == call.operation_id
    for item in (call, operation):
        assert item.outcome == OperationOutcome.SUCCEEDED
        assert item.result_excerpt == '{"configured":false}'
