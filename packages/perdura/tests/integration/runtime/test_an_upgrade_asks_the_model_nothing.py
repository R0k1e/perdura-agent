"""An upgrade by itself causes no model request, however long the former work.

A released build maintained an idle Agent by its own rule. This build does it
from a minimum length of the tail. What an Agent did before the upgrade counts
towards it only once an inference of this build has read it.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.lived_instance import PackedInstance
from helpers.queued_inference import scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_workspace_root,
)
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_records,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.section_rows import sections_head
from perdura.primitive.identities import ContextId, OccurredAt
from perdura.primitive.json import canonical_json

pytestmark = pytest.mark.anyio

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"
_MINIMUM = ExecutionConfig.model_fields["maintenance_idle_min_tail_chars"].default
_YEAR = 365 * 24 * 3600.0


def _released_with_long_work(tmp_path: Path) -> tuple[Path, ContextId]:
    """A released Agent whose Steps alone are longer than the idle minimum."""

    capture = _RELEASED / "three_steps"
    root = tmp_path / "instance"
    shutil.copytree(capture / "instance", root)
    identities = json.loads((capture / "identities.json").read_text())
    context = ContextId(identities["context_id"])
    # Git keeps no empty folder, so the capture lost the Agent's workspace.
    context_workspace_root(root, context).mkdir()
    with closing(sqlite3.connect(context_store_path(root, context))) as connection:
        for step in tuple(released_records(connection, "context.step")):
            execution = step.fields["execution"]
            assert isinstance(execution, dict)
            code = f"{execution['canonical_code']}\n# {'ledger ' * _MINIMUM}"
            # A released build stored every record as plain text.
            body = canonical_json(
                {
                    **step.fields,
                    "execution": {**execution, "canonical_code": code[:_MINIMUM]},
                }
            )
            connection.execute(
                "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
                "WHERE partition = 'context.step' AND record_key = ?",
                (body, sha256(body.encode()).hexdigest(), step.key),
            )
        connection.commit()
    return root, context


def _inferences(view: ContextView) -> int:
    return len(view.inferences)


async def test_long_former_work_starts_no_maintenance_before_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context = _released_with_long_work(tmp_path)
    async with scripted_inference(
        root, monkeypatch, ["Seen.", "Maintained."]
    ) as inference:
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await view_context(runtime, context)
            opened = await wait_for_context_state(
                server, context_id=context, predicate=parked, what="the Agent to open"
            )
            later = OccurredAt(opened.inferences[-1].admitted_at + _YEAR)
            conversations = runtime.conversations
            assert (
                await conversations.reconcile_idle_maintenance(context, later) is None
            )
            rested = await wait_for_context_state(
                server, context_id=context, predicate=parked, what="the Agent to rest"
            )
            assert _inferences(rested) == _inferences(opened)
            assert inference.request_count == 0

            await post_directed_message(host, context, "What did you do?")
            answered = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda view: _inferences(view) == _inferences(opened) + 1
                and parked(view),
                what="the Agent to answer",
            )
            assert "ledger ledger" in json.dumps(inference.received_payloads[0])
            read_at = answered.inferences[-1].admitted_at
            due_at = await conversations.reconcile_idle_maintenance(context, read_at)
            assert due_at is not None
            await conversations.reconcile_idle_maintenance(context, due_at)
            maintained = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda view: view.ask(sections_head).published_version > 0,
                what="the idle Agent to maintain what it has read",
            )
    assert maintained.inferences[-1].maintenance
    assert inference.request_count == 2


async def test_a_long_former_conversation_starts_no_maintenance_at_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packed = PackedInstance("released_long_conversations_1", tmp_path, monkeypatch)
    packed.clock.now = OccurredAt(packed.clock.now + _YEAR)
    async with (
        scripted_inference(packed.root, monkeypatch, ["Seen."]) as inference,
        packed.opened() as host,
    ):
        server = host_server_state(host.app)
        for name in ("compaction_failed_id", "compaction_then_more_id"):
            rested = await wait_for_context_state(
                server,
                context_id=ContextId(packed.ids[name]),
                predicate=parked,
                what="the Agent to open",
            )
            due = (
                await server.services.runtime.conversations.reconcile_idle_maintenance(
                    ContextId(packed.ids[name]), OccurredAt(packed.clock.now)
                )
            )
            assert due is None
            assert not rested.ask(sections_head).requests
        assert inference.request_count == 0
