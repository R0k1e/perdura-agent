"""What stood in attention in a released store stands there after the upgrade.

A released build listed a Step that ended in an error nothing recovered, or its
failed calls. The work the upgrade itself ends, of a Host that was stopped,
asked nobody for anything and is not listed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.observability import AttentionKind
from perdura.infra.diagnostics.attention import build_attention_view
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_partitions,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_state_partitions import CONTEXT_STATE_PARTITIONS
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_RELEASED = Path(__file__).parents[3] / "fixtures/persisted/released_step_work_1"
# The stores of a Host that was stopped while a Run was open.
_STOPPED = (
    "awaiting_approval",
    "child_published",
    "child_unpublished",
    "killed_effect",
    "killed_last",
    "killed_python",
    "model_never_answered",
    "stopped_between_steps",
    "work_fact_before_receipt",
)


class _Stores:
    def __init__(self, states: tuple[ContextState, ...]) -> None:
        self._states = {state.record.context_id: state for state in states}

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self._states)

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self._states[context_id]

    async def current(self, context_id: ContextId) -> ContextState:
        return self._states[context_id].current_view()


async def _upgraded(tmp_path: Path, scenario: str) -> tuple[ContextState, ...]:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    stores = tuple(sorted((root / "contexts").glob("*/domain.db")))
    await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *stores)
    )
    return tuple(
        assemble_context_state(
            read_current_state_partitions(
                store, scope=MessageScope.CONTEXT, partitions=CONTEXT_STATE_PARTITIONS
            )
        )
        for store in stores
    )


@pytest.mark.parametrize("scenario", _STOPPED)
async def test_a_run_the_upgrade_ended_asks_nobody(
    tmp_path: Path, scenario: str
) -> None:
    states = await _upgraded(tmp_path, scenario)
    ended = [
        item.lifecycle.phase
        for state in states
        for item in state.code_runs.admissions
        if item.lifecycle is not None
    ]
    assert InferencePhase.FAILED in ended

    assert not await build_attention_view(
        _Stores(states), host_runtime_id=None, diagnostics=(), limit=50
    )


async def test_a_released_failure_nothing_recovered_still_stands(
    tmp_path: Path,
) -> None:
    """The failed Step of `three_steps`, as if the Host had ended after it."""

    (state,) = await _upgraded(tmp_path, "three_steps")
    view = _Stores((state,))
    assert not await build_attention_view(
        view, host_runtime_id=None, diagnostics=(), limit=50
    )

    records = state.code_runs.records[:2]
    (admission,) = state.code_runs.admissions
    assert admission.lifecycle is not None
    cut = state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={
                    "records": records,
                    "admissions": (
                        admission.model_copy(
                            update={
                                "lifecycle": admission.lifecycle.model_copy(
                                    update={"phase": InferencePhase.PAUSED}
                                )
                            }
                        ),
                    ),
                }
            )
        }
    )
    (group,) = await build_attention_view(
        _Stores((cut,)), host_runtime_id=None, diagnostics=(), limit=50
    )
    assert group.kind is AttentionKind.CODE_RUN_ERROR
    assert "the ledger is locked" in group.summary
    assert group.latest_code_run_id == records[1].code_run_id
