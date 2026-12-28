"""A native Agent searches the exact records its Context kept across upgrade."""

from pathlib import Path
from time import time

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_store import ContextStore
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunStatus,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunOrigin,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
)
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
)

_ARCHIVED_STEP = CodeRunId("archived-search-step")
_ARCHIVED_CODE = (
    "shared_history_marker = 'legacy'\n"
    "await me.mailbox[me.step][0].reply('Kept the first record')\n"
    "return"
)


async def _keep_released_step(root: Path, context_id: ContextId) -> None:
    """Write the rows the upgrade keeps of one Step of a released build."""

    at = OccurredAt(time())
    ended = MessageId("archived-search-step-exit")
    claim = CodeRunClaim(
        code_run_id=_ARCHIVED_STEP,
        context_id=context_id,
        claim_id=MessageId("archived-search-step-started"),
    )
    log = await SQLiteMessageLog.open(
        context_store_path(root, context_id),
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(context_id)),
        existing_only=True,
    )
    try:
        await ContextStore(log, context_id).step(
            lambda tx: tx.put(
                CodeRunRecord(
                    seq=0,
                    code_run_id=_ARCHIVED_STEP,
                    submitted_message_id=claim.claim_id,
                    submitted_at=at,
                    origin=CodeRunOrigin.INFERENCE,
                    claim_id=claim.claim_id,
                    started_at=at,
                    settled_message_id=ended,
                    settled_at=at,
                ),
                CodeRunSettlement(
                    claim=claim,
                    outcome=CodeRunOutcome.SUCCEEDED,
                    wakes=False,
                ),
                ArchivedCodeRun(
                    code_run_id=_ARCHIVED_STEP,
                    status=ArchivedCodeRunStatus.SUCCEEDED,
                    code=_ARCHIVED_CODE,
                ),
            )
        )
    finally:
        await log.close()


@pytest.mark.anyio
async def test_native_search_reads_retained_steps_code_runs_and_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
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
                "assert hits[0]['code_run_id'] == 'archived-search-step', hits\n"
                "assert hits[0]['step'] == 0, hits\n"
                "archived = await agent.history(step_seq=0)\n"
                "assert archived['n'] == 1, archived\n"
                "assert archived['items'][0]['code'] == hits[0]['code'], archived\n"
                "assert 'step' not in hits[1], hits\n"
                "assert \"'legacy'\" in hits[0]['code'], hits\n"
                "assert 'native-code-marker' in hits[1]['code'], hits\n"
                "assert (await agent.search('shared_history_marker', plane='code', limit=1)) == hits[:1]\n"
                "observations = await agent.search('native-observation-marker', plane='results')\n"
                "assert len(observations) == 1, observations\n"
                "assert observations[0]['code_run_id'] == hits[1]['code_run_id']\n"
                "assert 'native-observation-marker' in str(observations[0]['results'])\n"
                "mail = await agent.search('native-message-marker', plane='messages', limit=1)\n"
                "assert len(mail) == 1, mail\n"
                "refs = await me.history(refs=[mail[0]['message_id'], hits[1]['code_run_id'], hits[0]['code_run_id']])\n"
                "assert refs['items'][0]['message']['content']['text'] == 'native-message-marker'\n"
                "assert refs['items'][1]['code'] == hits[1]['code']\n"
                "assert refs['items'][2]['ref'] == hits[0]['code_run_id']\n"
                "assert refs['items'][2]['code'] == hits[0]['code']\n"
                "page = await me.history(limit=1)\n"
                "assert page['items'][0]['code_run_id'] == hits[1]['code_run_id']\n"
                "older = await me.history(limit=1, before=page['next_before'])\n"
                "assert older['items'][0]['code_run_id'] == hits[0]['code_run_id']\n"
                "mail[0]['message_id']",
            ),
            "The records are readable.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
        await _keep_released_step(tmp_path, ContextId(context))

        async with open_lane_host(tmp_path) as host:
            message_id = await post_directed_message(
                host, context, "native-message-marker"
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_run_ends) == 3
                and snapshot.inference_facts[-1].phase is RunPhase.SUCCEEDED,
                what="native history search and its source read",
            )
            kept, recorded, searched = state.code_run_ends
            assert kept.claim.code_run_id == "archived-search-step"
            assert recorded.outcome is CodeRunOutcome.SUCCEEDED, recorded.traceback
            assert searched.outcome is CodeRunOutcome.SUCCEEDED, searched.traceback
            assert searched.value_excerpt == repr(message_id)
            assert len(state.code_run_ends) == 3
            assert inference.request_count == 3
            assert inference.exhausted_requests == 0
