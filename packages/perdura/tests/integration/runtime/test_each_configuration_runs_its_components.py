"""Each ablation configuration runs a Task and shows the model only what it holds.

A Host at each configuration, with an observation window of three, runs the
same scripted Task: the first Step prints a marker computed at run time, three
more Steps follow, a fifth reads the first Step back through the history
search where the configuration offers one, and the sixth returns. The
requests the model received are then read for structure: whether the first
Step's result left the window, whether a projected namespace inventory
appears, whether the history search and work lifecycle are callable, and
whether the search returned the evicted original. A configuration whose window summarizes what a
jump evicts asks for a Compression Step first; the server answers it outside
the script.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from helpers.http_sdk_lane_app import open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from perdura.abi.notice.agent_context import TranscriptPresentation
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_GOAL = "Run the scripted Steps, then return the string 'done'."
_MARKER = "evicted-marker"
_WINDOW = ("--observation-window", "3", "--observation-window-ceiling", "3")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Every fixed provider program prints, binds or searches literals and returns a literal; none launches a process or acquires dependencies.",
)
def _turns(policy: AblationPolicy) -> tuple[ExecutePythonTurn, ...]:
    # The marker is computed so the code that prints it does not contain it.
    read_back = (
        'hits = await me.context.search("marker", plane="observation")\n'
        'assert any("evicted-marker" in excerpt for hit in hits for excerpt in hit["observation"])\n'
        "print(hits)\n"
        if policy.past_is_retrievable
        else (
            'misses = await me.context.search("marker", plane="observation")\n'
            'assert not any("evicted-marker" in excerpt for hit in misses for excerpt in hit["observation"])\n'
            'kept = await me.context.search("four", plane="observation")\n'
            'assert any("four" in excerpt for hit in kept for excerpt in hit["observation"])\n'
        )
    )
    check_search = 'assert hasattr(me.context, "search")\n'
    check_work = (
        'assert "work" in globals()\n'
        if policy.commitment_authority
        else 'assert "work" not in globals()\n'
    )
    return (
        execute_python_turn("Step one.", 'print("evicted" + "-marker")\n'),
        execute_python_turn("Step two.", "y = 41\n"),
        execute_python_turn("Step three.", 'print("three")\n'),
        execute_python_turn("Step four.", 'print("four")\n'),
        execute_python_turn("Step five.", read_back),
        execute_python_turn(
            "Check the admitted surfaces and return.",
            check_search + check_work + 'return "done"\n',
        ),
    )


_SUMMARY = "compressed_code_history = 'Steps printed markers and numbers.'"


class _SummarizingInference(QueuedInferenceServer):
    """Answers every Compression Step with one short summary."""

    def __init__(self, responses: tuple[ExecutePythonTurn, ...]) -> None:
        super().__init__(responses)
        self.compression_requests = 0

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        messages = (
            request.payload.get("messages")
            if isinstance(request.payload, dict)
            else None
        )
        if (
            isinstance(messages, list)
            and messages
            and "source_step_range" in json.dumps(messages[-1])
        ):
            self.compression_requests += 1
            return ExecutePythonTurn(summary="", code=_SUMMARY)
        return None


def _messages(payload: object) -> list[dict[str, object]]:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    return [message for message in messages if isinstance(message, dict)]


def _text(message: dict[str, object]) -> str:
    return str(message.get("content"))


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(AblationLevel), ids=str)
async def test_a_configuration_shows_only_the_components_it_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    policy = AblationPolicy(level=level)
    root = tmp_path / level.value
    root.mkdir(parents=True)
    instance_config_path(root).write_text(
        yaml.safe_dump({"runtime": {"ablation": {"level": level.value}}}),
        encoding="utf-8",
    )
    with _SummarizingInference(_turns(policy)) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        await set_instance_settings(root, _WINDOW)
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal=_GOAL,
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey(f"components-{level.value}"),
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

    # Without retrieval a bounded window keeps a summary of what it evicts.
    assert (inference.compression_requests > 0) is (
        policy.context_bounded and not policy.past_is_retrievable
    )
    requests = [_messages(payload) for payload in inference.received_payloads]
    last = requests[-1]
    every_turn = [
        _text(message)
        for request in requests
        for message in request
        if message["role"] != "system"
    ]

    # Π: the first Step's own result leaves a bounded window and stays in an
    # unbounded one.
    first_result_kept = any(
        "[Result] Step=0" in _text(message)
        for message in last
        if message["role"] == "tool"
    )
    assert first_result_kept is not policy.context_bounded
    # N: the inventory appears only where bindings outlive their Step and the
    # run still projects that inventory. An ordinary transcript keeps the
    # namespace and withholds the inventory.
    projects_bindings = policy.namespace_persistence and (
        policy.transcript_presentation is TranscriptPresentation.STATE_PROJECTING
    )
    assert any("[Variables]" in text for text in every_turn) is projects_bindings
