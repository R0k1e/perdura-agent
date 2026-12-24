"""A Context's interaction mode is a committed statement of the Context.

Each test drives real Steps through the public Run boundary. A Run started
non-interactive states the mode on its Context, so the Host confirms a plain
confirmation as it is posted, and goes on doing so after the Host that started
the Run is gone and another has opened the same store. The two non-interactive
tests read one Run, which parks on its first Host and confirms on the next.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_contextdir_file,
)
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import (
    InferenceReadFacts,
    inference_read_facts,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChannelId as RemoteChannelId,
)
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk import (
    ContextId as RemoteContextId,
)
from returns.result import Success

# One block asks for a confirmation and reads it. Only a confirmation that was
# answered as it was posted can be read without the Run waiting for it.
_CONFIRM_AND_READ = """
confirmation = me.dashboard.request_confirmation(
    question="Proceed with the booking?",
    body="Book the selected room.",
)
answer = await confirmation
settings = await workspace.settings.read()
schema = await workspace.settings.schema()
from perdura.abi.execution.context import ExecutionContextSettingsPatch
from pydantic import ValidationError
try:
    await workspace.settings.configure(
        ExecutionContextSettingsPatch(interaction_mode="interactive"), reason="ask a person"
    )
    mode_write = {"committed": True}
except ValidationError as error:
    mode_write = {
        "code": type(error).__name__,
        "fields": [item["loc"][0] for item in error.errors()],
        "agent_write": next(field["agent_write"] for field in schema["fields"] if field["name"] == "interaction_mode"),
    }

report = {
    "answer": answer,
    "interaction_mode": settings["interaction_mode"],
    "mode_write": mode_write,
}
"""

_CONFIRM_IN_ONE_STEP = execute_python_turn(
    "Asking for a confirmation and reading it in one block.",
    _CONFIRM_AND_READ + written_report_return(),
)

_WAIT_FOR_THE_REQUESTER = "I will book the room once you say go ahead."

_ASK_AND_WAIT = execute_python_turn(
    "Asking a person for a confirmation and waiting for the answer.",
    """confirmation = me.dashboard.request_confirmation(
    question="Proceed with the booking?",
    body="Book the selected room.",
)
mode_read = (await workspace.settings.read())["interaction_mode"]
import json
from pathlib import Path
(Path(me.agentdir) / "interactive-mode.json").write_text(json.dumps(mode_read))
None""",
)


def _last(state: ContextState) -> InferenceReadFacts:
    return inference_read_facts(state)[-1]


def _ended(state: ContextState) -> bool:
    return bool(inference_read_facts(state)) and _last(state).phase in {
        RunPhase.SUCCEEDED,
        RunPhase.FAILED,
        RunPhase.CANCELLED,
    }


def _interaction_mode(state: ContextState) -> RunInteractionMode:
    """The mode the latest inference was admitted under."""

    admission = state.code_runs.admissions[-1]
    configuration = state.inference_configuration(admission.configuration_ref.sha256)
    return configuration.settings.interaction_mode


def _spec(mode: RunInteractionMode) -> ContextCreateSpec:
    return ContextCreateSpec(
        model_id="fake-model",
        mcp_servers=(),
        interaction_mode=mode.value,
    )


_OPERATOR_WRITES_THE_MODE = {
    "code": "ValidationError",
    "fields": ["interaction_mode"],
    "agent_write": {},
}


_NON_INTERACTIVE_RUN = "non-interactive-run-across-a-restart"


async def _non_interactive_run_across_a_restart(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    responses = (_WAIT_FOR_THE_REQUESTER, _CONFIRM_IN_ONE_STEP)
    async with scripted_inference(store_root, monkeypatch, responses):
        first_host = create_test_http_app(store_root)
        async with first_host.router.lifespan_context(first_host):
            transport = httpx.ASGITransport(app=first_host)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(first_host),
            ) as client:
                # The first inference ends with a reply and waits for its
                # requester's next message.
                parked = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="wait for the go-ahead, then book the room",
                        spec=_spec(RunInteractionMode.NON_INTERACTIVE),
                    ),
                    idempotency_key=IdempotencyKey("run:restart"),
                )
                assert isinstance(parked, Success), parked
                started = parked.unwrap()
                execution_state = await wait_for_context_state(
                    host_server_state(first_host),
                    context_id=started.context_id,
                    predicate=_ended,
                    what="the first inference to end",
                )
                assert _last(execution_state).phase is RunPhase.SUCCEEDED, _last(
                    execution_state
                )
        context_id = ContextId(started.context_id)

        # Another Host process opens the same store. Nothing of the first
        # Host's memory is left; the mode is what the Context's own log states.
        second_host = create_test_http_app(store_root)
        async with second_host.router.lifespan_context(second_host):
            state = host_server_state(second_host)
            transport = httpx.ASGITransport(app=second_host)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(second_host),
            ) as client:
                sent = await client.channels.send_message(
                    RemoteContextId(str(context_id)),
                    RemoteChannelId(str(started.channel_id)),
                    MessageRequest(message="Go ahead and book it."),
                    idempotency_key=IdempotencyKey("go-ahead"),
                )
                assert isinstance(sent, Success), sent
                execution_state = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: len(inference_read_facts(snapshot)) == 2
                    and _ended(snapshot),
                    what="the inference the go-ahead woke to end",
                )
                assert _last(execution_state).phase is RunPhase.SUCCEEDED, _last(
                    execution_state
                )
                result = await wait_for_context_completion(
                    client, RemoteContextId(str(context_id))
                )
                assert isinstance(result, Success), result
                run = result.unwrap()
                settled = state.services.runtime.resident_state(context_id)
                (ended,) = settled.code_runs.settled
                assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
            report = await read_written_json_object(
                store_root,
                ContextId(run.context_id),
                context="confirmation after restart",
            )
    return {
        "context_id": str(run.context_id),
        "outcome": run.status.value,
        "error": None if run.error is None else repr(run.error),
        "committed_mode": _interaction_mode(settled).value,
        "report": report,
    }


async def _non_interactive_run(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[JsonObject, dict[str, object]]:
    observation = await observed_once(
        module_temp_root,
        _NON_INTERACTIVE_RUN,
        lambda attempt_root: _non_interactive_run_across_a_restart(
            attempt_root, monkeypatch
        ),
    )
    report = observation["report"]
    assert isinstance(report, dict)
    return observation, dict(report)


def _assert_confirmed_at_mint_with_its_stated_mode(
    observation: JsonObject, report: dict[str, object]
) -> None:
    assert observation["outcome"] == RunOutcomeStatus.RETURNED.value, observation[
        "error"
    ]
    assert observation["committed_mode"] == RunInteractionMode.NON_INTERACTIVE.value
    answer = report["answer"]
    assert isinstance(answer, dict)
    assert answer["status"] == "answered"
    assert answer["confirmed"] is True
    assert report["interaction_mode"] == "non_interactive"


@pytest.mark.anyio
@pytest.mark.xdist_group(_NON_INTERACTIVE_RUN)
async def test_a_non_interactive_context_confirms_at_mint_and_states_its_mode(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation, report = await _non_interactive_run(module_temp_root, monkeypatch)

    _assert_confirmed_at_mint_with_its_stated_mode(observation, report)
    # The Run reads the mode as the Context's own statement, and no Agent writes it.
    assert report["mode_write"] == _OPERATOR_WRITES_THE_MODE


@pytest.mark.anyio
@pytest.mark.xdist_group(_NON_INTERACTIVE_RUN)
async def test_a_non_interactive_context_still_confirms_at_mint_after_a_host_restart(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation, report = await _non_interactive_run(module_temp_root, monkeypatch)

    # The confirmation was read in the block that asked for it, on the Host
    # that opened the store after the one that started the Run.
    _assert_confirmed_at_mint_with_its_stated_mode(observation, report)


@pytest.mark.anyio
async def test_an_interactive_context_waits_for_a_person_to_confirm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    responses = (_ASK_AND_WAIT, "A person is asked to confirm the booking.")
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="book the room once a person agrees",
                        spec=_spec(RunInteractionMode.INTERACTIVE),
                    ),
                    idempotency_key=IdempotencyKey("run:interactive"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                await inference.await_script_consumed()
                execution_state = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=_ended,
                    what="the inference that asked a person to end",
                )
                assert _last(execution_state).phase is RunPhase.SUCCEEDED, _last(
                    execution_state
                )
                snapshot = state.services.runtime.resident_state(
                    ContextId(started.context_id)
                )

                mode_file = await read_test_contextdir_file(
                    store_root, ContextId(started.context_id), "interactive-mode.json"
                )
                mode_read = json.loads(mode_file)
                assert mode_read == "interactive"
                assert _interaction_mode(snapshot) is RunInteractionMode.INTERACTIVE


pytestmark = pytest.mark.contract_family("runtime.context")
