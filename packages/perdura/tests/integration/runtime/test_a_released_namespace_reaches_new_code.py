"""Code after the upgrade finds the namespace a released build left.

Each store was written by the released v0.1.4 Host. Its Agents kept names in
their namespace: values, helpers, modules and Handles, written by a Run that
succeeded, failed, was paused or cancelled, was stopped by the Host, or by a
delegated workspace, sometimes several Runs before the last. After the
upgrade, the first code each Agent runs finds every name the released
namespace held. A closed or archived workspace runs no code; its namespace is
still readable by the CodeRun its last Step became.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
from hashlib import sha256
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.api.http.deps import HostServerState
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"
# The scripted model ends the Inference once this code returns, so every
# request of any Agent is served the same listing.
_LISTS_NAMES = execute_python_turn(
    "List what the namespace holds.",
    "import json as _json\n"
    "await me.dashboard.send('names: ' + _json.dumps("
    "sorted(name for name in globals() if not name.startswith('_'))))\n"
    + return_expression(),
)
# What may make an Agent of a released store ask its model after the upgrade:
# the person's message or resume in this test, or work 0.1.4 left open that a
# plain restart of 0.1.4 would have gone on with: a released Run with a restart
# left goes on as the Inference it became, and Personal reads a result its
# workspace delivered.
_RELEASED_WAKES = frozenset({"context.result_delivered"})
# Every released store whose Agents kept a namespace, and one whose Agent never
# wrote one.
_SCENARIOS = (
    "card_held",
    "child_published",
    "child_unpublished",
    "children_told",
    "delegated",
    "killed_cancel",
    "namespace_kinds",
    "killed_effect",
    "killed_pause",
    "killed_last",
    "retired_subscriptions",
    "stopped_between_steps",
    "three_steps",
    "two_steps",
)


def _context_ids(scenario: str) -> tuple[ContextId, ...]:
    identities = json.loads((_RELEASED / scenario / "identities.json").read_text())
    found: list[ContextId] = []
    for value in identities.values():
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and _store(scenario, ContextId(item)).is_dir():
                found.append(ContextId(item))
    return tuple(dict.fromkeys(found))


def _store(scenario: str, context_id: ContextId) -> Path:
    segment = sha256(str(context_id).encode("utf-8")).hexdigest()
    return _RELEASED / scenario / "instance" / "contexts" / segment


def _released_names(
    scenario: str, context_id: ContextId
) -> tuple[frozenset[str], frozenset[str]] | None:
    """The names the released head kept and those it could not keep.

    None without a head. A value the released build could not keep, such as
    a closed file, was never in the generation; its name is not restored.
    """

    store = _store(scenario, context_id)
    with sqlite3.connect(f"file:{store / 'domain.db'}?immutable=1", uri=True) as db:
        rows = db.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'context.namespace_head'"
        ).fetchall()
    if not rows:
        return None
    (row,) = rows
    head = json.loads(unpack_record_payload(row[0]))
    terminal = head["generation"]["step_terminal_message_id"]
    directory = store / "namespace" / sha256(terminal.encode("utf-8")).hexdigest()
    observation = json.loads((directory / "observation.json").read_text())[
        "observation"
    ]
    unkept = frozenset(
        item["public_path"]
        for item in observation["variables"]
        if item.get("checkpoint_omission") is not None
    )
    return frozenset(
        {
            *(item["public_path"] for item in observation["variables"]),
            *(item["public_path"] for item in observation["functions"]),
            *(
                item["public_path"]
                for item in observation["handles"]
                if "." not in item["public_path"]
            ),
        }
    ) - unkept, unkept


async def _state(server: HostServerState, context_id: ContextId) -> ContextView:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        return await view_context(server.services.runtime, context_id)


def _input_name(state: ContextView, admission: InferenceAdmission) -> str:
    """What an Inference answers: the person, or the name of a notice."""

    input_id = admission.origin.input_message_id
    if any(item.message_id == input_id for item in state.messages):
        return "the person"
    for entry in state.inputs:
        if entry.message_id == input_id:
            return str(entry.frame.meta.name)
    return str(input_id)


def _listings(state: ContextView) -> list[str]:
    return [
        message.content.text
        for message in state.messages
        if isinstance(message.content, TextMessageContent)
        and message.content.text.startswith("names: ")
    ]


def _listed(state: ContextView) -> frozenset[str] | None:
    listed = _listings(state)
    if not listed:
        return None
    return frozenset(json.loads(listed[-1].removeprefix("names: ")))


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_new_code_finds_every_name_a_released_namespace_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    contexts = _context_ids(scenario)
    assert contexts
    turns = (_LISTS_NAMES,) * (2 * len(contexts))
    opened_at = time.time()
    async with scripted_inference(root, monkeypatch, turns) as inference:
        # An Agent that rests beside open work is reminded of it a little later.
        inference.answer_when("work.idle_reminded", "The item stays open.")
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            for context_id in contexts:
                held = _released_names(scenario, context_id)
                state = await _state(server, context_id)
                head = state.namespace
                if held is None:
                    assert head is None
                else:
                    # The CodeRun the last Step became owns the generation.
                    assert head is not None and head.code_run_claim_id is not None
                    read = FilesystemNamespaceGenerationStore(root).read(
                        context_id, head.owner, (head.generation,)
                    )
                    assert read is not None, context_id
                if state.record.lifecycle is not ContextLifecycle.OPEN:
                    continue
                # A released Run that goes on ends first; then the Agent is asked.
                state = await wait_for_context_state(
                    server,
                    context_id=context_id,
                    predicate=lambda current: parked(current) or current.record.paused,
                    what=f"the Agent of {context_id} to end what it did",
                )
                before = len(_listings(state))
                if state.record.paused:
                    shown = await host.http.get(
                        f"/ui-api/v1/contexts/{context_id}/state"
                    )
                    assert shown.status_code == 200, shown.text
                    resumed = await host.http.post(
                        f"/ui-api/v1/contexts/{context_id}:resume",
                        json={"expected_revision": shown.json()["control_revision"]},
                        headers=headers(f"resume-{context_id}", "resume"),
                    )
                    assert resumed.status_code == 200, resumed.text
                else:
                    await post_directed_message(
                        host, context_id, "What does your namespace hold?"
                    )
                listed = await wait_for_context_state(
                    server,
                    context_id=context_id,
                    predicate=lambda current, before=before: len(_listings(current))
                    > before
                    and parked(current),
                    what=f"the Agent of {context_id} to list its names",
                )
                names = _listed(listed)
                assert names is not None
                kept, unkept = held or (frozenset(), frozenset())
                assert kept <= names, (context_id, kept, names)
                assert not unkept & names, (context_id, unkept, names)
                if unkept:
                    # Its code is told which names were not restored, and why.
                    asked = json.dumps(inference.received_payloads)
                    assert "Names not restored, because their values" in asked
                    assert all(name in asked for name in unkept)
            for context_id in contexts:
                state = await _state(server, context_id)
                answered = [
                    _input_name(state, item)
                    for item in state.inferences
                    if item.lifecycle is not None
                    and item.lifecycle.settled_at is not None
                    and item.lifecycle.settled_at >= opened_at
                    and item.continued_from is None
                    # A released Run that went on was open in 0.1.4.
                    and item.origin.run_id is None
                ]
                woken = set(answered) - {"the person"}
                asked = (
                    answered.index("the person") if "the person" in answered else None
                )
                if "work.idle_reminded" not in answered[:asked]:
                    # The Agent rested again after its answer, beside open work.
                    woken.discard("work.idle_reminded")
                assert woken <= _RELEASED_WAKES, (context_id, woken)


async def test_a_namespace_that_could_not_be_read_once_is_upgraded_later(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "card_held" / "instance", root)
    (context_id,) = _context_ids("card_held")
    store = root / "contexts" / _store("card_held", context_id).name
    (manifest,) = (store / "namespace").glob("*/manifest.json")
    readable = manifest.rename(tmp_path / "manifest.json")
    # Opening a link to itself fails, though something is there.
    manifest.symlink_to(manifest)

    async with open_lane_host(root) as host:
        with pytest.raises(ContextRuntimeUnavailableError):
            await _state(host_server_state(host.app), context_id)
    with sqlite3.connect(f"file:{store / 'domain.db'}?mode=ro", uri=True) as db:
        (kept,) = db.execute(
            "SELECT count(*) FROM actor_state_record "
            "WHERE partition = 'context.namespace_head'"
        ).fetchone()
    assert kept == 1
    readable.replace(manifest)

    async with open_lane_host(root) as host:
        head = (await _state(host_server_state(host.app), context_id)).namespace
    assert head is not None
    assert FilesystemNamespaceGenerationStore(root).read(
        context_id, head.owner, (head.generation,)
    )
