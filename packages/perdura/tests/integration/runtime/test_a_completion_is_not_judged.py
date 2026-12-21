"""Completing a WorkItem is a state transition that asks nobody.

Every test here drives a real Task through the real public tool boundary --
``work.create(..., done_when=<claim>)``, ``.start()``, ``.complete()`` --
over the full production stack (real HTTP host, real sandbox subprocess,
scripted inference server), not a hand-called host internal.

The scripted inference server is what makes "no model judgement" observable:
it serves exactly one response per Agent turn and counts every request it
received. A completion that asked a model anything would consume a turn that
no Agent inference asked for, so ``inference.request_count`` equal to the number of
scripted Agent turns is the assertion that nothing else ran.

Both tests read one CodeRun, whose working block completes two WorkItems in
the block that did their work and then refuses legacy arguments to a third one's
``complete()``. The Context's committed completions are counted per WorkItem.

Replaces ``test_work_check_run.py``, whose whole subject -- the tool-free
Judge, its three completion modes and its recorded verdict -- no longer
exists.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path

import httpx
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    NATIVE_REPORT_RETURN_REPLY,
    ExecutePythonTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.json import JsonObject
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("a-completion-is-not-judged"),
]

_OBSERVATION_KEY = "a-completion-is-not-judged"

# Two WorkItems that do the work, check it, and complete in the same block.
# This is the shape the instruction now teaches: nothing forces `complete()`
# into a later block than the code it closes.
_COMPLETE_IN_THE_WORKING_BLOCK = """claimed = await work.create(
    "ship the report",
    refs=[observation],
    done_when=["the report lists one row per catalogue entry"],
)
await claimed.start()
rows = [{"entry": name} for name in ("alpha", "beta", "gamma")]
assert len(rows) == 3
claimed_result = await claimed.complete()

plain = await work.create(
    "record the run",
    refs=[observation],
    done_when=["the run is recorded"],
)
await plain.start()
plain_result = await plain.complete()

claimed_state = await claimed.state()
plain_state = await plain.state()

asks_nobody = {
    "claimed_result": claimed_result,
    "plain_result": plain_result,
    "claimed_view": claimed_state,
    "plain_view": plain_state,
    "claimed_done_when": claimed_state.get("done_when"),
}
"""

# The native complete() takes result, files and title as keywords. The retired
# evidence keyword and a bare positional are still refused before an Operation.
_COMPLETE_WITH_AN_ARGUMENT = """item = await work.create(
    "ship the report",
    refs=[observation],
    done_when=["the report lists one row per catalogue entry"],
)
await item.start()

keyword_error = ""
try:
    await item.complete(evidence=[observation])
except TypeError as error:
    keyword_error = type(error).__name__

positional_error = ""
try:
    await item.complete([observation])
except TypeError as error:
    positional_error = type(error).__name__

phase_after_refusals = item.phase
completed = await item.complete()

no_parameters = {
    "keyword_error": keyword_error,
    "positional_error": positional_error,
    "phase_after_refusals": phase_after_refusals,
    "phase_after_completion": completed["phase"],
}
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Interpolate only the repr-quoted opening Message ID into the fixed WorkItem program.",
)
def _complete_three_work_items(opening_id: str) -> ExecutePythonTurn:
    return code_tool_turn(
        "Do the work, check it, complete the WorkItems, and try invalid arguments.",
        f"observation = {opening_id!r}\n"
        + _COMPLETE_IN_THE_WORKING_BLOCK
        + "\n"
        + _COMPLETE_WITH_AN_ARGUMENT
        + 'report = {"asks_nobody": asks_nobody, "no_parameters": no_parameters}\n'
        + written_report_return(),
    )


class _OpeningWorkServer(QueuedInferenceServer):
    """Bind the first model turn to the opening Message while it is held."""

    def __init__(self) -> None:
        super().__init__(("Opening Message pending.",))
        self.opening_id: str | None = None
        self.hold_first_response()

    def _select_response(self) -> ScriptedTurn:
        placeholder = super()._select_response()
        assert placeholder == "Opening Message pending."
        assert self.opening_id is not None
        return _complete_three_work_items(self.opening_id)


def _committed_work_facts(
    instance_root: Path, context_id: str
) -> tuple[tuple[str, str], ...]:
    """Each committed Work fact's name and WorkItem, in commit order."""
    connection = sqlite3.connect(
        str(context_store_path(instance_root, RuntimeContextId(context_id)))
    )
    try:
        rows = connection.execute(
            "SELECT name, data_json FROM message_log WHERE name LIKE 'work.%' "
            "ORDER BY seq"
        ).fetchall()
    finally:
        connection.close()
    return tuple(
        (str(name), _work_item_of(json.loads(decode_payload_bytes(data))))
        for name, data in rows
    )


def _work_item_of(data: dict[str, object]) -> str:
    """The WorkItem a Work fact is about; a creation carries the whole item."""
    item = data.get("work_item")
    if isinstance(item, dict):
        return str(item["work_item_id"])
    return str(data["work_item_id"])


async def _completions(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    """Drive the working block through a native CodeRun over the real stack.

    The server outlives the client on purpose, so a read that quietly drove a
    turn would move the request count.
    """
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root.mkdir(parents=True, exist_ok=True)
    instance = root / "instance"
    with _OpeningWorkServer() as inference:
        await configure_local_provider(instance, inference.port, monkeypatch)
        app = create_test_http_app(instance)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="complete WorkItems and refuse an argument to one",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:a-completion-is-not-judged"),
                )
                assert isinstance(created, Success), created
                context_id = RuntimeContextId(created.unwrap().context_id)
                server = host_server_state(app)
                opened = await wait_for_context_state(
                    server,
                    context_id=str(context_id),
                    predicate=lambda state: state.record.opened_message_id is not None,
                    what="the committed opening Message",
                )
                opening_id = str(opened.record.opened_message_id)
                inference.opening_id = opening_id
                inference.release_first_response()
                settled_state = await wait_for_context_state(
                    server,
                    context_id=str(context_id),
                    predicate=lambda state: any(
                        note.text == NATIVE_REPORT_RETURN_REPLY
                        for note in state.code_runs.notes
                    ),
                    what="the WorkItem completion CodeRun and its inference to settle",
                )
                (settled,) = settled_state.code_runs.settled
                assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
                assert all(
                    [str(ref.message_id) for ref in item.refs] == [opening_id]
                    for item in settled_state.work.items
                )
                output = await read_written_json_object(
                    instance,
                    context_id,
                    context="work completion report",
                )
        requests = inference.request_count
    return {
        "report": output,
        "requests": requests,
        "work_facts": [
            [name, item]
            for name, item in _committed_work_facts(instance, str(context_id))
        ],
    }


async def _observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[JsonObject, list[tuple[str, str]], int]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _completions(attempt_root, monkeypatch),
    )
    report = observation["report"]
    facts = observation["work_facts"]
    requests = observation["requests"]
    assert isinstance(report, dict)
    assert isinstance(facts, list)
    assert isinstance(requests, int)
    pairs = [(str(fact[0]), str(fact[1])) for fact in facts if isinstance(fact, list)]
    return report, pairs, requests


def _completions_per_item(facts: list[tuple[str, str]]) -> Counter[str]:
    return Counter(item for name, item in facts if name == "work.completed")


def _created_items(facts: list[tuple[str, str]]) -> list[str]:
    return [item for name, item in facts if name == "work.created"]


@pytest.mark.anyio
async def test_completing_a_work_item_returns_its_state_and_asks_nobody(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The transition returns the item state and current subscriptions.

    Both WorkItems -- one with a one-element done_when list and one with a
    different list -- complete in the same block that did their work, and the
    two results extend the same item-only `state()` projection with the current
    subscription observation.
    """

    report, facts, requests = await _observation(module_temp_root, monkeypatch)
    output = report["asks_nobody"]
    assert isinstance(output, dict)

    # The one CodeRun has one model request and a normal closing response to
    # its report. Completing any WorkItem must ask nobody in between.
    assert requests == 2

    claimed_result = output["claimed_result"]
    plain_result = output["plain_result"]
    assert isinstance(claimed_result, dict)
    assert isinstance(plain_result, dict)

    assert claimed_result["phase"] == "completed"
    assert plain_result["phase"] == "completed"

    claimed_view = output["claimed_view"]
    plain_view = output["plain_view"]
    assert isinstance(claimed_view, dict)
    assert isinstance(plain_view, dict)
    assert "active_subscriptions" not in claimed_view
    assert "active_subscriptions" not in plain_view
    assert claimed_view == {
        "reference": "present",
        **{
            key: value
            for key, value in claimed_result.items()
            if key != "active_subscriptions"
        },
    }
    assert claimed_result["active_subscriptions"] == []
    assert plain_view == {
        "reference": "present",
        **{
            key: value
            for key, value in plain_result.items()
            if key != "active_subscriptions"
        },
    }
    assert plain_result["active_subscriptions"] == []
    # Both items use the same projection vocabulary.
    assert set(plain_result) <= set(claimed_result)

    claimed_item, plain_item, _argument_item = _created_items(facts)
    completions = _completions_per_item(facts)
    assert completions[claimed_item] == 1
    assert completions[plain_item] == 1
    # Every Work fact this Job holds is one the WorkItem lifecycle mints.
    work_facts = frozenset(name for name, _ in facts)
    assert work_facts == {"work.created", "work.started", "work.completed"}


@pytest.mark.anyio
async def test_complete_refuses_retired_evidence_and_positional_arguments(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COMPLETE-002: an argument is refused by the call's own contract."""

    report, facts, _requests = await _observation(module_temp_root, monkeypatch)
    output = report["no_parameters"]
    assert isinstance(output, dict)
    keyword_error = output["keyword_error"]
    positional_error = output["positional_error"]
    assert isinstance(keyword_error, str)
    assert isinstance(positional_error, str)
    assert keyword_error == "TypeError"
    assert positional_error == "TypeError"

    # The refused calls left the WorkItem where it was, and the argument-free
    # call afterwards completed it.
    assert output["phase_after_refusals"] == "active"
    assert output["phase_after_completion"] == "completed"

    # A refused call never reached the kernel: the Job holds exactly the one
    # completion the argument-free call made.
    *_, argument_item = _created_items(facts)
    assert _completions_per_item(facts)[argument_item] == 1
