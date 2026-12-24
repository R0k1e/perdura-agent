"""A Host killed at a commit of its Agent's work goes on from what was committed.

The four commits that carry a piece of code are cut on both sides: the
Inference is admitted, its code is submitted, claimed and settled. The store
then holds the whole Command or nothing of it, and the next start brings the
same code to one end. Values of the code are kept only if it settled.
"""

import asyncio
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import pytest
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.sqlite_transaction import sqlite_transaction
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    SETTLE_CODE_RUN,
    SUBMIT_CODE_RUN,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.definitions import ADMIT_CONVERSATION_INFERENCE
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import CommandName, ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_COUNTS = code_tool_turn("Count.", "kept = 6 * 7\nprint('counted', kept)")
_COMMANDS = {
    "admission": ADMIT_CONVERSATION_INFERENCE,
    "submission": SUBMIT_CODE_RUN,
    "claim": CLAIM_CODE_RUN,
    "settlement": SETTLE_CODE_RUN,
}
_SIDES = ("before", "after")
# From the committed claim to the settlement the code may have had effects.
_MAY_HAVE_RUN = {("claim", "after"), ("settlement", "before")}


def _host_until_commit(root: Path, connection: Connection, cut: str) -> None:
    step, side = cut.split(":")
    command = _COMMANDS[step]

    async def run() -> None:
        commit = aiosqlite.Connection.commit

        async def commit_at_cut(database: aiosqlite.Connection) -> None:
            reached = bool(
                await database.execute_fetchall(
                    "SELECT 1 FROM sqlite_schema WHERE name = 'message_log'"
                )
            ) and bool(
                await database.execute_fetchall(
                    "SELECT 1 FROM message_log WHERE command_name = ? LIMIT 1",
                    (str(command),),
                )
            )
            if not reached:
                await commit(database)
                return
            identity = str(asked[0]).encode()
            if side == "before":
                hold_host_at_cut(connection, identity)
            await commit(database)
            hold_host_at_cut(connection, identity)

        async with open_lane_host(root) as host:
            asked = [await personal_context_id(host)]
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
                await post_directed_message(host, asked[0], "Count for me")
                await asyncio.Event().wait()

    asyncio.run(run())


def _committed(root: Path, context_id: ContextId, command: CommandName) -> int:
    """How often a Command stands in the log, whose head its state has reached."""

    with sqlite_transaction(context_store_path(root, context_id)) as database:
        ((head,),) = database.execute("SELECT MAX(seq) FROM message_log").fetchall()
        ((position,),) = database.execute(
            "SELECT position FROM actor_state_root"
        ).fetchall()
        ((count,),) = database.execute(
            "SELECT COUNT(DISTINCT command_id) FROM message_log WHERE command_name = ?",
            (str(command),),
        ).fetchall()
    assert position == head
    return count


def _at_rest(state: ContextState) -> bool:
    return (
        bool(state.code_runs.settled)
        and state.code_runs.active_inference() is None
        and not state.code_runs.pending
        and not state.code_runs.running
    )


@pytest.mark.parametrize("side", _SIDES)
@pytest.mark.parametrize("step", _COMMANDS)
async def test_a_killed_commit_is_whole_or_absent_and_the_code_ends_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, side: str
) -> None:
    root = tmp_path / "instance"
    # An answer whose code was not committed is asked for again.
    asked_again = (_COUNTS,) if (step, side) == ("submission", "before") else ()
    async with scripted_inference(
        root, monkeypatch, (*asked_again, _COUNTS, "Done.", "Nothing more.")
    ):
        context_id = ContextId(
            (
                await kill_host_at_cut(_host_until_commit, root, f"{step}:{side}")
            ).decode()
        )
        assert _committed(root, context_id, _COMMANDS[step]) == int(side == "after")
        async with open_lane_host(root) as host:
            services = host_server_state(host.app)
            await wait_for_context_state(
                services,
                context_id=context_id,
                predicate=_at_rest,
                what="the code of the killed Host to end",
            )
            last = await post_directed_message(host, context_id, "And now?")
            await wait_for_context_state(
                services,
                context_id=context_id,
                predicate=lambda state: _at_rest(state) and answered(state, last),
                what="the next message to be answered",
            )
            state = await services.services.runtime.snapshot(context_id)

    (code,) = state.code_runs.settled
    assert len(state.code_runs.records) == 1
    interrupted = (step, side) in _MAY_HAVE_RUN
    assert code.outcome is (
        CodeRunOutcome.INTERRUPTED if interrupted else CodeRunOutcome.SUCCEEDED
    ), code
    # The namespace moved with the settlement, never without it.
    assert (state.namespace_head is None) is interrupted
    assert all(
        item.lifecycle is not None and item.lifecycle.phase is InferencePhase.SUCCEEDED
        for item in state.code_runs.admissions
    )
