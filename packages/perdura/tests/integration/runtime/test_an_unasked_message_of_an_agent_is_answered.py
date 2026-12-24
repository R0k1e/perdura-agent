"""A message another Agent sends on its own initiative reaches one inference."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.state import ContextState

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_NEWS = "The ledger changed overnight"
_DELEGATES = (
    "helper = await agents.create('Keep numbers')\n"
    "item = await helper.delegate('count-' + 'the-ledger')\n"
    "await item"
)


def _answering(state: ContextState) -> list[InferenceAdmission]:
    told = {
        message.message_id
        for message in state.communication.all_messages()
        if _NEWS in message.content.model_dump_json()
    }
    return [
        admission
        for admission in state.code_runs.admissions
        if admission.origin.input_message_id in told
        or told.intersection(admission.additional_input_ids)
    ]


def _phase(admission: InferenceAdmission) -> InferencePhase:
    return (
        InferencePhase.QUEUED
        if admission.lifecycle is None
        else admission.lifecycle.phase
    )


def _parent_inputs(inference: DelegatedWorkInference) -> list[str]:
    """The inputs that are the child's own message, as the provider got them."""

    inputs = (
        str(payload["messages"][-1]["content"]).rpartition("[Input]")[2]
        for payload in inference.received_payloads
    )
    return [text for text in inputs if _NEWS in text]


@pytest.mark.parametrize("while_answering", [False, True], ids=["idle", "answering"])
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The child's program waits for a repr-quoted path of this test.",
)
async def test_the_parent_answers_its_child_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, while_answering: bool
) -> None:
    root = tmp_path / "instance"
    release = str(tmp_path / "release")
    waits = f"""import asyncio
import re
from pathlib import Path
while not Path({release!r}).exists():
    await asyncio.sleep(0.05)
"""
    child = f"{waits}await me.parent.send({_NEWS!r})"
    with DelegatedWorkInference(
        *("Noted.",) * 6,
        tasks={
            "count-the-ledger": f"{child}\nawait item.complete(result='counted')"
            if while_answering
            else f"await item.complete(result='counted')\n{child}"
        },
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_when(
            "Count the ledger", execute_python_turn("Hand it over.", _DELEGATES)
        )
        async with open_lane_host(root) as host:
            context_id = await permitted_workspace_context(host)
            if while_answering:
                Path(release).touch()
            await converse(host, context_id, "Count the ledger")
            Path(release).touch()

            def told(state: ContextState) -> bool:
                return any(
                    _phase(admission)
                    in {InferencePhase.SUCCEEDED, InferencePhase.FAILED}
                    for admission in _answering(state)
                )

            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=told,
                what="the parent to take its child's message",
            )
    assert [
        admission.lifecycle.failure
        for admission in state.code_runs.admissions
        if admission.lifecycle is not None and admission.lifecycle.failure
    ] == []
    assert [_phase(admission) for admission in _answering(state)] == [
        InferencePhase.SUCCEEDED
    ]
    assert len(_parent_inputs(inference)) == 1
    # What was said stays in the context of the requests after it.
    (kept,) = (entry for entry in state.context_sections.tail if _NEWS in entry.text)
    # The child is named by its Context id, which me.get resolves.
    assert re.search(r" from a_[a-z0-9]+ ", kept.text), kept.text
