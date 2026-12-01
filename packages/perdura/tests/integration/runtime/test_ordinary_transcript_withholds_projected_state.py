"""An ordinary transcript keeps namespace values until the model prints them.

The value is produced by the runtime (`secrets.token_hex`) and written to the
Context directory. It is not a literal in the source. The next captured
Provider request is the disclosure check. A later Step prints it, and the
request after that print is the visibility check. Section kinds come from the
recorded prompt assembly.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from helpers.conversation_runs import post_directed_message
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_parked
from helpers.host_state import host_server_state
from helpers.http_app import read_test_contextdir_file
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
)
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.ablation import AblationLevel
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.transcript_presentation import section_kind_value
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_BIND_NEEDLE = "secrets.token_hex(16)"
_PRINT_NEEDLE = "print(reveal())"
_HELD_FILE = "held-token.txt"
_CHILD_FILE = "child-token.txt"
_CHILD_GOAL = "Report the child marker only."
_WORK_GOAL = "Track the held value"

_BIND_VALUE = (
    "import secrets\n"
    "from pathlib import Path\n"
    "held = secrets.token_hex(16)\n"
    f'Path(me.agentdir, "{_HELD_FILE}").write_text(held)\n'
    "def reveal():\n"
    "    return held\n"
)
_OPEN_WORK = (
    f'item = await work.create("{_WORK_GOAL}", done_when="the value stays bound")\n'
    "await item.start()\n"
)
_REUSE = "again = reveal()\nsame = again == held\n"
_PRINT = "print(reveal())\n"
_RETURN_MATCH = 'return {"matched": same}\n'


def _configure(root: Path, level: AblationLevel) -> None:
    root.mkdir(parents=True, exist_ok=True)
    instance_config_path(root).write_text(
        yaml.safe_dump({"runtime": {"ablation": {"level": level.value}}}),
        encoding="utf-8",
    )


async def _create(host: LaneHost, key: str, goal: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal=goal,
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _completion(host: LaneHost, context_id: str) -> dict[str, object]:
    response = await host.http.get(
        f"/api/v1/contexts/{context_id}/completion",
        params={"wait_for_result": True},
    )
    assert response.status_code == 200, response.text
    report = response.json()
    assert isinstance(report, dict)
    return report


def _payload_text(payload: object) -> str:
    return json.dumps(payload)


def _require_token(raw: bytes, *, source: str) -> str:
    token = raw.decode("utf-8")
    assert len(token) == 32, token
    assert all(character in "0123456789abcdef" for character in token), token
    assert token not in source
    return token


def _resident(host: LaneHost, context_id: str) -> ContextState:
    return host_server_state(host.app).services.runtime.resident_state(
        ContextId(context_id)
    )


def _sections(prompt: AgentPromptSnapshot) -> tuple[AgentDataPlaneSection, ...]:
    found: list[AgentDataPlaneSection] = []
    if prompt.context_prefix is not None:
        found.extend(prompt.context_prefix.sections)
    if prompt.current_state is not None:
        found.extend(prompt.current_state.sections)
        found.extend(prompt.current_state.full_sections)
    for turn in prompt.retained_turns:
        if turn.definition is not None:
            found.extend(turn.definition.sections)
        if turn.state is not None:
            found.extend(turn.state.sections)
    return tuple(found)


def _segment_text(prompt: AgentPromptSnapshot) -> str:
    parts = [section.body for section in _sections(prompt)]
    for turn in prompt.retained_turns:
        if turn.state is not None:
            parts.append(turn.state.rendered_text)
    return "\n".join(parts)


# Directory kinds this runtime projects for the values these programs create.
# Namespace recovery is required feedback and is not one of them.
_DIRECTORY_KINDS = frozenset(
    {
        AgentDataPlaneSectionKind.FUNCTIONS.value,
        AgentDataPlaneSectionKind.HANDLES.value,
        AgentDataPlaneSectionKind.VARIABLES.value,
        AgentDataPlaneSectionKind.INDEX.value,
        AgentDataPlaneSectionKind.MEMORY_INDEX.value,
        AgentDataPlaneSectionKind.CODE_HISTORY.value,
        AgentDataPlaneSectionKind.SUBSCRIPTIONS.value,
    }
)


def _directory_kind(kind: AgentDataPlaneSectionKind | str) -> bool:
    value = section_kind_value(kind)
    if value.endswith("_changes"):
        value = value[: -len("_changes")]
    return value in _DIRECTORY_KINDS


def _automatic_kinds(prompt: AgentPromptSnapshot) -> set[str]:
    return {
        section_kind_value(section.kind)
        for section in _sections(prompt)
        if _directory_kind(section.kind)
    }


def _state_wrapper(text: str) -> bool:
    return "[State @ Step" in text or "[State Changes @ Step" in text


def _assembled(state: ContextState) -> tuple[AgentPromptSnapshot, ...]:
    prompts: list[AgentPromptSnapshot] = []
    for step in state.steps:
        if state.step_prompts.get(step.step_id) is None:
            continue
        prompt = assemble_recorded_prompt(step.step_id, state)
        if prompt is not None:
            prompts.append(prompt)
    return tuple(prompts)


def _prompt_after(state: ContextState, needle: str) -> AgentPromptSnapshot:
    producer = next(
        (
            step
            for step in state.steps
            if step.execution is not None and needle in step.execution.canonical_code
        ),
        None,
    )
    assert producer is not None
    follower = next(
        (
            step
            for step in state.steps
            if int(step.seq) > int(producer.seq)
            and state.step_prompts.get(step.step_id) is not None
        ),
        None,
    )
    assert follower is not None
    prompt = assemble_recorded_prompt(follower.step_id, state)
    assert prompt is not None
    return prompt


def _held_excerpt(prompt: AgentPromptSnapshot) -> str | None:
    observation = prompt.namespace_observation
    if observation is None:
        return None
    for variable in observation.variables:
        if variable.public_path == "held":
            return variable.bounded_value_excerpt
    return None


def _index_containing(payloads: list[object], needle: str) -> int:
    for index, payload in enumerate(payloads):
        if needle in _payload_text(payload):
            return index
    raise AssertionError(f"no provider request contained {needle!r}")


def _assert_withheld_until_printed(
    level: AblationLevel,
    payloads: list[object],
    state: ContextState,
    token: str,
    *,
    bind_needle: str = _BIND_NEEDLE,
) -> None:
    """The request after the binding omits the value until a later print."""

    bind_at = _index_containing(payloads, bind_needle)
    printed_at = _index_containing(payloads, _PRINT_NEEDLE)
    assert bind_at < printed_at
    for payload in payloads[:bind_at]:
        assert token not in _payload_text(payload)
    disclosed = level is AblationLevel.FULL
    for payload in payloads[bind_at:printed_at]:
        assert (token in _payload_text(payload)) is disclosed
    assert token in _payload_text(payloads[printed_at])

    prompt = _prompt_after(state, bind_needle)
    excerpt = _held_excerpt(prompt)
    assert excerpt is not None and token in excerpt
    kinds = _automatic_kinds(prompt)
    if disclosed:
        assert AgentDataPlaneSectionKind.VARIABLES.value in kinds
        assert token in _segment_text(prompt)
        assert _state_wrapper(_segment_text(prompt))
    else:
        assert kinds == set()
        assert token not in _segment_text(prompt)
        for later in _assembled(state):
            later_text = _segment_text(later)
            assert token not in later_text
            assert not _state_wrapper(later_text)
        for payload in payloads:
            request = _payload_text(payload)
            assert "[State @ Step" not in request
            assert "[State Changes @ Step" not in request


def _persist_turns() -> tuple[ExecutePythonTurn, ...]:
    return (
        execute_python_turn(
            "Binding a held value, a function, and a WorkItem.",
            _BIND_VALUE + _OPEN_WORK,
        ),
        execute_python_turn("Reusing the held value without printing it.", _REUSE),
        execute_python_turn(
            "Printing the held value and closing the WorkItem.",
            _PRINT + 'phase = (await item.state())["phase"]\nawait item.complete()\n',
        ),
        execute_python_turn(
            "Returning whether the held value was reused.",
            'return {"matched": same, "phase": phase}\n',
        ),
    )


def _park_turns() -> tuple[ExecutePythonTurn, ...]:
    return (
        execute_python_turn(
            "Binding a held value and waiting for the command.",
            _BIND_VALUE
            + _OPEN_WORK
            + "session = await shell.new_session()\n"
            + "job = await session.spawn("
            + '["bash", "-lc", "sleep 0.3; printf workbench"], timeout=None)\n'
            + "await item.wait(job)\n"
            + 'print("seen-history")\n'
            + "await suspend()\n",
        ),
        execute_python_turn(
            "Reading history and the command, then printing the held value.",
            "history = await me.context.history(limit=5)\n"
            'phase = (await item.state())["phase"]\n'
            "result = await job.get()\n"
            'observed = result["stdout"]\n'
            'note = "seen-history" in str(history)\n'
            + _REUSE
            + _PRINT
            + "await session.close()\n"
            + "await item.complete()\n",
        ),
        execute_python_turn(
            "Returning the history and command facts.",
            "return {\n"
            '    "note": note,\n'
            '    "phase": phase,\n'
            '    "stdout": observed,\n'
            '    "matched": same,\n'
            "}\n",
        ),
    )


def _recover_turns() -> tuple[ExecutePythonTurn, ...]:
    return (
        execute_python_turn(
            "Binding a held value and parking.",
            _BIND_VALUE + "await suspend()\n",
        ),
        execute_python_turn("Reusing the held value after recovery.", _REUSE),
        execute_python_turn("Printing the held value.", _PRINT),
        execute_python_turn(
            "Returning whether the held value survived.",
            _RETURN_MATCH,
        ),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason=(
        "The fixed programs write one runtime-generated token, define a "
        "function, open and complete one WorkItem, and return a bool."
    ),
)
@pytest.mark.anyio
@pytest.mark.parametrize("level", [AblationLevel.FULL, AblationLevel.MINUS_PI], ids=str)
async def test_a_held_value_is_projected_only_while_state_is_projected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    root = tmp_path / level.value
    _configure(root, level)
    async with scripted_inference(root, monkeypatch, _persist_turns()) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create(host, f"held-{level.value}", "Reuse the value.")
            report = await _completion(host, context_id)
            token = _require_token(
                await read_test_contextdir_file(
                    root, ContextId(context_id), _HELD_FILE
                ),
                source=_BIND_VALUE,
            )
            state = _resident(host, context_id)
    assert report["status"] == "returned", report
    output = report["output"]
    assert isinstance(output, dict)
    assert output["matched"] is True
    assert output["phase"] == "active"
    assert inference.exhausted_requests == 0
    assert any(item.goal == _WORK_GOAL for item in state.work.items)
    _assert_withheld_until_printed(level, inference.received_payloads, state, token)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason=(
        "The fixed bash program sleeps 0.3 seconds and prints one word; "
        "the Step also writes a runtime-generated token and reads history."
    ),
)
@pytest.mark.anyio
async def test_registered_completion_wakes_without_projecting_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "wake"
    _configure(root, AblationLevel.MINUS_PI)
    async with scripted_inference(root, monkeypatch, _park_turns()) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create(host, "wake-held", "Wait for the command.")
            report = await _completion(host, context_id)
            token = _require_token(
                await read_test_contextdir_file(
                    root, ContextId(context_id), _HELD_FILE
                ),
                source=_BIND_VALUE,
            )
            state = _resident(host, context_id)
    assert report["status"] == "returned", report
    output = report["output"]
    assert isinstance(output, dict)
    assert output["matched"] is True
    assert output["note"] is True
    assert output["phase"] == "active"
    assert output["stdout"] == "workbench"
    assert inference.exhausted_requests == 0
    _assert_withheld_until_printed(
        AblationLevel.MINUS_PI, inference.received_payloads, state, token
    )


def _child_turns() -> tuple[ExecutePythonTurn, ...]:
    bind = execute_python_turn(
        "Binding the child's own held value.",
        "import secrets\n"
        "from pathlib import Path\n"
        "held = secrets.token_hex(16)\n"
        f'Path(me.agentdir, "{_CHILD_FILE}").write_text(held)\n',
    )
    done = execute_python_turn(
        "Returning the child marker.",
        'return {"marker": "child-ready", "context_id": me.context.context_id}\n',
    )
    return (bind, done)


def _parent_child_turns() -> tuple[ExecutePythonTurn, ...]:
    return (
        execute_python_turn("Binding a held value.", _BIND_VALUE),
        execute_python_turn(
            "Starting a child and parking.",
            f'child = await agents.create("{_CHILD_GOAL}", returns=dict)\n'
            "await suspend()\n",
        ),
        execute_python_turn(
            "Reading the child marker and reusing the held value.",
            "child_report = await child.result()\n"
            + _REUSE
            + 'marker = child_report["marker"]\n'
            + 'child_id = child_report["context_id"]\n',
        ),
        execute_python_turn("Printing the held value.", _PRINT),
        execute_python_turn(
            "Returning the child marker and the reuse fact.",
            'return {"matched": same, "marker": marker, "child_id": child_id}\n',
        ),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason=(
        "The fixed programs write runtime-generated tokens and start one "
        "child Context that returns a marker."
    ),
)
@pytest.mark.anyio
async def test_a_child_context_runs_without_either_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "child"
    _configure(root, AblationLevel.MINUS_PI)
    child_bind, child_done = _child_turns()
    with GoalRoutedInferenceServer(_parent_child_turns()) as inference:
        inference.enqueue_for(_CHILD_GOAL, child_bind)
        inference.enqueue_for(_CHILD_GOAL, child_done)
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            context_id = await _create(host, "child-held", "Ask the child.")
            report = await _completion(host, context_id)
            parent_token = _require_token(
                await read_test_contextdir_file(
                    root, ContextId(context_id), _HELD_FILE
                ),
                source=_BIND_VALUE,
            )
            output = report["output"]
            assert isinstance(output, dict)
            child_id = output["child_id"]
            assert isinstance(child_id, str)
            child_token = _require_token(
                await read_test_contextdir_file(root, ContextId(child_id), _CHILD_FILE),
                source=child_bind.code,
            )
            parent_state = _resident(host, context_id)
            child_state = _resident(host, child_id)
    assert report["status"] == "returned", report
    assert output["matched"] is True
    assert output["marker"] == "child-ready"
    assert inference.exhausted_requests == 0
    assert parent_token not in _payload_text(
        inference.received_payloads[
            _index_containing(inference.received_payloads, _CHILD_FILE)
        ]
    )
    _assert_withheld_until_printed(
        AblationLevel.MINUS_PI,
        inference.received_payloads,
        parent_state,
        parent_token,
    )
    child_at = _index_containing(inference.received_payloads, _CHILD_FILE)
    assert child_token not in _payload_text(inference.received_payloads[child_at])
    child_prompt = _prompt_after(child_state, _CHILD_FILE)
    child_excerpt = _held_excerpt(child_prompt)
    assert child_excerpt is not None and child_token in child_excerpt
    assert _automatic_kinds(child_prompt) == set()
    assert not _state_wrapper(_segment_text(child_prompt))
    assert child_token not in _segment_text(child_prompt)
    assert parent_token not in _segment_text(child_prompt)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program writes one runtime-generated token and parks.",
)
@pytest.mark.anyio
async def test_recovery_restores_the_value_without_projecting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "recover"
    _configure(root, AblationLevel.MINUS_PI)
    async with scripted_inference(root, monkeypatch, _recover_turns()) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create(host, "recover-held", "Park, then continue.")
            await wait_for_parked(host_server_state(host.app), context_id=context_id)
            token = _require_token(
                await read_test_contextdir_file(
                    root, ContextId(context_id), _HELD_FILE
                ),
                source=_BIND_VALUE,
            )
        async with open_lane_host(root) as reopened:
            await post_directed_message(reopened, context_id, "Continue.")
            report = await _completion(reopened, context_id)
            state = _resident(reopened, context_id)
    assert report["status"] == "returned", report
    output = report["output"]
    assert isinstance(output, dict)
    assert output["matched"] is True
    assert inference.exhausted_requests == 0
    _assert_withheld_until_printed(
        AblationLevel.MINUS_PI, inference.received_payloads, state, token
    )
