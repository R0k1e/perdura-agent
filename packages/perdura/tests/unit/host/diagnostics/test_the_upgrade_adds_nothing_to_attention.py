"""What stood in attention in a released store stands there after the upgrade.

A released build listed a Step that ended in an error nothing recovered, or its
failed calls. The work the upgrade itself ends, of a Host that was stopped,
asked nobody for anything and is not listed.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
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
_SCENARIOS = tuple(sorted(item.name for item in _RELEASED.iterdir() if item.is_dir()))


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


# The Steps no later Step of their unfinished Run recovered.
_OUTSTANDING = """
WITH step AS (
    SELECT payload_json AS body, payload_json ->> '$.run_id' AS run,
           payload_json ->> '$.seq' AS seq,
           payload_json ->> '$.terminal.kind' AS ended
    FROM actor_state_record WHERE partition = 'context.step'
)
SELECT body ->> '$.terminal.error.developer.summary',
       (SELECT json_group_array(call.value ->> '$.name')
        FROM json_each(body, '$.execution.tool_calls') AS call
        WHERE call.value ->> '$.error' IS NOT NULL)
FROM step
WHERE ended IS NOT NULL
  AND EXISTS (
    SELECT 1 FROM actor_state_record WHERE partition = 'context.execution'
    AND payload_json ->> '$.invocation.run_id' = run
    AND payload_json ->> '$.phase' <> 'succeeded')
  AND NOT EXISTS (
    SELECT 1 FROM step AS later
    WHERE later.run = step.run AND later.seq >= step.seq
    AND later.ended = 'completed')
"""


def _stood_before(root: Path) -> set[str]:
    """What the released build listed: a Step's failed calls, or else its error."""

    listed: set[str] = set()
    for store in sorted((root / "contexts").glob("*/domain.db")):
        with closing(
            sqlite3.connect(f"file:{store}?immutable=1", uri=True)
        ) as connection:
            for error, calls in connection.execute(_OUTSTANDING):
                listed.update(json.loads(calls) or ([error] if error else []))
    return listed


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_the_same_failures_stand_before_and_after(
    tmp_path: Path, scenario: str
) -> None:
    before = _stood_before(_RELEASED / scenario / "instance")
    view = await build_attention_view(
        _Stores(await _upgraded(tmp_path, scenario)),
        host_runtime_id=None,
        diagnostics=(),
        limit=50,
    )
    assert {group.subject for group in view} == before


async def test_a_run_the_upgrade_ended_asks_nobody(tmp_path: Path) -> None:
    (state,) = await _upgraded(tmp_path, "killed_last")
    (admission,) = state.code_runs.admissions
    assert admission.lifecycle is not None
    assert admission.lifecycle.phase is InferencePhase.FAILED

    assert not await build_attention_view(
        _Stores((state,)), host_runtime_id=None, diagnostics=(), limit=50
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
