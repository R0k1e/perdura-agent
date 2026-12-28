"""An upgraded Agent knows what it handed over, and hears of what is still open.

In `released_handed_work_1` an Agent gave work to three helpers: `ledger` ended
before the release summed up the conversation, `freight` was given before the
summary and ended after it, and `customs` was still open when the Host stopped:
its helper had suspended, as `freight` had, until the Agent writes to it.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import converse
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.lived_instance import PackedInstance
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ScriptedModel,
    code_tool_turn,
    write_scripted_models,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.api.http.deps import HostServerState
from perdura.kernel.context.delegation import DELEGATION_SETTLED, DelegationSettled
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.context.work.records import WorkPhase, WorkWait, WorkWaitKind
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_PAPERS = "two papers are missing"


async def _instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inference: DelegatedWorkInference
) -> PackedInstance:
    packed = PackedInstance("released_handed_work_1", tmp_path, monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    await write_scripted_models(
        packed.root, inference.port, (ScriptedModel(context_window=200_000),)
    )
    return packed


async def _opened(server: HostServerState, context_id: ContextId) -> None:
    # An upgraded store opens its Contexts when something asks for one.
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await view_context(server.services.runtime, context_id)


def _told(state: ContextView) -> list[DelegationSettled]:
    return [
        DelegationSettled.model_validate(entry.body)
        for entry in state.inputs_named(DELEGATION_SETTLED)
    ]


async def test_each_hand_off_is_there_with_its_helper_result_order_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DelegatedWorkInference("Three.", *["Read."] * 3, tasks={}) as inference:
        packed = await _instance(tmp_path, monkeypatch, inference)
        delegator = ContextId(packed.ids["delegator_id"])
        async with packed.opened() as host:
            server = host_server_state(host.app)
            await converse(host, str(delegator), "What did you hand over?")
            state = await wait_for_context_state(
                server, context_id=delegator, predicate=parked, what="the answer"
            )
            (summary,) = state.ask(read_sections).history
            inference.load(
                (
                    code_tool_turn(
                        "Read what the summary stands for.",
                        f"for page in await me.history(refs={list(summary.sources)!r}):\n"
                        "    print(page)\n"
                        "print(await ledger.state())\nprint(await freight.state())\n"
                        "print(got_ledger, '|', got_freight)",
                    ),
                    *["Read."] * 3,
                )
            )
            await converse(host, str(delegator), "And how did it begin?")
            await wait_for_context_state(
                server, context_id=delegator, predicate=parked, what="the sources"
            )
    first = json.dumps(inference.received_payloads[0], ensure_ascii=False)
    for name, task, status in (
        ("ledger", "count the open invoices", "returned"),
        ("freight", "compare the freight quotes", "returned"),
        ("customs", "check the customs papers", "pending"),
    ):
        line = first[first.index(f"[handle:{name}] {name}: AgentHandle") :]
        line = line[: line.index("\\n")]
        assert f"HELPER-{name}: {task}" in line
        assert f"status={status}" in line
    in_order = [
        first.index(said)
        for said in (
            f"[{summary.id} ",
            "[Current state]",
            "got_freight: str = 'the second carrier is cheapest'",
            "got_ledger: str = 'forty-two invoices are open'",
            "Heard ledger: forty-two invoices are open",
            "Heard freight: the second carrier is cheapest",
            "What did you hand over?",
        )
    ]
    assert in_order == sorted(in_order)
    read = json.dumps(inference.received_payloads[-1], ensure_ascii=False)
    assert "HELPER-ledger: count the open invoices" in read
    assert "forty-two invoices are open | the second carrier is cheapest" in read


async def test_the_open_hand_off_goes_on_and_reports_once_across_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DelegatedWorkInference(
        *["Noted."] * 10,
        tasks={"Finish now.": f"await item.complete(result={_PAPERS!r})"},
    ) as inference:
        inference.answer_when(
            "Let the customs helper finish.",
            code_tool_turn("Ask it.", "await customs.send('Finish now.')"),
        )
        packed = await _instance(tmp_path, monkeypatch, inference)
        delegator = ContextId(packed.ids["delegator_id"])
        customs = ContextId(packed.ids["customs_id"])
        async with packed.opened() as host:
            server = host_server_state(host.app)
            (item,) = (await view_context(server.services.runtime, customs)).work_items
            creator = await view_context(server.services.runtime, delegator)
            assert [
                mine.waiting_for for mine in creator.work_items if mine.waiting_for
            ] == [
                WorkWait(kind=WorkWaitKind.WORK_ITEM, target_id=str(item.work_item_id))
            ]
            inference.answer_when(
                "work.delegation_settled",
                code_tool_turn(
                    "Read what came back.",
                    f"print(await me.get({str(item.work_item_id)!r}))\n"
                    "await item_customs.complete()",
                ),
            )
            await converse(host, str(delegator), "Let the customs helper finish.")
            ended = await wait_for_context_state(
                server,
                context_id=customs,
                predicate=lambda state: not state.open_work,
                what="the helper to end its work",
            )
        async with packed.opened() as host:
            server = host_server_state(host.app)
            await _opened(server, delegator)
            told = await wait_for_context_state(
                server,
                context_id=delegator,
                predicate=lambda state: not state.open_work and parked(state),
                what="the Agent to hear of it",
            )
        asked = inference.request_count
        async with packed.opened() as host:
            server = host_server_state(host.app)
            for context in (customs, delegator):
                await _opened(server, context)
            again = await wait_for_context_state(
                server, context_id=delegator, predicate=parked, what="rest"
            )
        assert inference.request_count == asked
    assert [(done.work_item_id, done.phase) for done in ended.work_items] == [
        (item.work_item_id, WorkPhase.COMPLETED)
    ]
    (settled,) = _told(told)
    assert settled.receiver_context_id == customs
    assert settled.work_item_id == item.work_item_id
    assert settled.outcome.phase is WorkPhase.COMPLETED
    assert _told(again) == [settled]
    heard = [
        payload
        for payload in map(json.dumps, inference.received_payloads)
        if f"Context {delegator}," in payload and _PAPERS in payload
    ]
    assert heard, "No request showed the Agent what came back"
