"""A native Agent searches the exact records its Context kept across upgrade."""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.anyio
async def test_native_search_reads_retained_steps_code_runs_and_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn(
                "Keep the first record.",
                "shared_history_marker = 'legacy'\n"
                "await me.mailbox[me.step][0].reply('Kept the first record')\n"
                "return",
            ),
            code_tool_turn(
                "Keep the second record.",
                "shared_history_marker = 'native-code-marker'\n"
                "print('native-observation-marker')\n"
                "shared_history_marker",
            ),
            code_tool_turn(
                "Read the exact records by query and source identity.",
                "agent = me.get(me.context_id)\n"
                "hits = await agent.search('SHARED_HISTORY_MARKER', plane='code')\n"
                "assert len(hits) == 2, hits\n"
                "assert hits[0]['step'] == 0, hits\n"
                "assert 'native-code-marker' in hits[1]['code'], hits\n"
                "assert (await agent.search('shared_history_marker', plane='code', limit=1)) == hits[:1]\n"
                "observations = await agent.search('native-observation-marker', plane='observation')\n"
                "assert len(observations) == 1, observations\n"
                "assert observations[0]['code_run_id'] == hits[1]['code_run_id']\n"
                "assert 'native-observation-marker' in str(observations[0]['observation'])\n"
                "mail = await agent.search('native-message-marker', plane='mailbox', limit=1)\n"
                "assert len(mail) == 1, mail\n"
                "refs = await me.history(refs=[mail[0]['message_id'], hits[1]['code_run_id'], hits[0]['code_run_id']])\n"
                "assert refs['items'][0]['message']['content']['text'] == 'native-message-marker'\n"
                "assert refs['items'][1]['code'] == hits[1]['code']\n"
                "assert refs['items'][2]['code_run_id'] == hits[0]['code_run_id']\n"
                "page = await me.history(limit=1)\n"
                "assert page['items'][0]['code_run_id'] == hits[1]['code_run_id']\n"
                "older = await me.history(limit=1, before=page['next_before'])\n"
                "assert older['items'][0]['code_run_id'] == hits[0]['code_run_id']\n"
                "mail[0]['message_id']",
            ),
            "The records are readable.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Keep the first record")

        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        async with open_lane_host(tmp_path) as host:
            message_id = await post_directed_message(
                host, context, "native-message-marker"
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2,
                what="native history search and its source read",
            )
            recorded, searched = state.code_runs.settled
            assert recorded.outcome is CodeRunOutcome.SUCCEEDED, recorded.traceback
            assert searched.outcome is CodeRunOutcome.SUCCEEDED, searched.traceback
            assert searched.value_excerpt == repr(message_id)
