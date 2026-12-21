"""Native CodeRuns record the names each submission read."""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.namespace")]


async def test_each_sequential_code_run_records_its_own_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Bind.", 'inventory = {"bolts": 3}'),
            "Bound.",
            code_tool_turn("Read.", 'count = inventory["bolts"]'),
            "Read.",
            code_tool_turn("Work separately.", "unrelated = 1"),
            "Done.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            observed = []
            for number, prompt in enumerate(("Bind", "Read", "Unrelated"), start=1):
                await converse(host, context, prompt)
                state = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state, number=number: len(state.code_runs.settled)
                    >= number
                    and state.code_runs.namespace_view is not None
                    and state.code_runs.namespace_view.claim_id
                    == state.code_runs.settled[number - 1].claim.claim_id,
                    what=f"namespace view for CodeRun {number}",
                )
                view = state.code_runs.namespace_view
                assert view is not None
                observed.append("inventory" in view.observed().read_public_paths)
            assert observed == [False, True, False]
