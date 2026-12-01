"""Verified durable prefixes preserve public Run measurements across providers."""

import json
from dataclasses import replace
from hashlib import sha256

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.long_context_reads import LongContextObservabilityReads
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.diagnostics.persisted_run_projection import (
    LocalRunProjectionPersistence,
)
from perdura.infra.persistence.message_log.projection import (
    ProjectionBasis,
    ProjectionRecord,
)
from perdura.kernel.context.current_state import plan_initial_context_state
from perdura.primitive.identities import LogPosition, MessageId, RunId

RUN = RunId("run-0")


class Instance:
    entry = None

    async def read_run_projection(self, context_id, run_id):
        return self.entry

    async def write_run_projection(self, entry, run_ids):
        self.entry = entry


class Contexts:
    def __init__(self, reads):
        self.reads = reads
        self.anchor = MessageId("watermark")
        self.position_mismatch = False

    async def projection_basis(self, context_id, position):
        if self.position_mismatch:
            return None
        plan = plan_initial_context_state(
            self.reads.fixture.state.model_copy(update={"log_position": LogPosition(0)})
        )
        return ProjectionBasis(
            owner_id=plan.owner_id,
            position=position,
            message_id=self.anchor,
            records=tuple(
                ProjectionRecord(
                    partition=delta.partition,
                    key=row.record_key,
                    ordinal=row.ordinal,
                    digest=row.payload_sha256,
                )
                for delta in plan.partition_deltas
                for row in delta.upserts
            ),
        )

    async def projection_anchor(self, context_id, position):
        return self.anchor


def setup():
    fixture = long_context(runs=1, steps_per_run=3, messages_per_run=0)
    state = fixture.state.model_copy(
        update={
            "record": fixture.state.record.model_copy(
                update={"provisioning_message_id": MessageId("provisioning")}
            ),
            "log_position": LogPosition(100),
        }
    )
    reads = LongContextObservabilityReads(replace(fixture, state=state))
    instance = Instance()
    contexts = Contexts(reads)
    persistence = LocalRunProjectionPersistence(instance, contexts)
    return reads, instance, contexts, persistence


@pytest.mark.anyio
async def test_restart_reuses_rows_and_reconciles_canonical_delta():
    reads, instance, contexts, persistence = setup()
    initial = await ObservabilityQueryProvider(
        reads, persistence=persistence
    ).run_series(LONG_CONTEXT_ID, RUN)
    reads.prompts.clear()
    restarted = ObservabilityQueryProvider(reads, persistence=persistence)
    assert await restarted.run_series(LONG_CONTEXT_ID, RUN) == initial
    assert reads.prompts == []
    # A new owner lifetime has no process-local change coverage. The durable
    # manifest must find a changed execution contribution anyway.
    state = reads.fixture.state
    last = state.steps[-1]
    changed = last.model_copy(
        update={
            "execution": state.steps[0].execution.model_copy(
                update={"execution_ms": 4321.0}
            )
        }
    )
    reads.fixture = replace(
        reads.fixture,
        state=state.model_copy(
            update={
                "steps": (*state.steps[:-1], changed),
                "log_position": LogPosition(101),
            }
        ),
    )
    contexts.anchor = MessageId("next-watermark")
    original_anchor = contexts.projection_anchor

    async def prefix(context_id, position):
        return (
            MessageId("watermark")
            if position == 100
            else await original_anchor(context_id, position)
        )

    contexts.projection_anchor = prefix
    derived = await ObservabilityQueryProvider(
        reads, persistence=persistence
    ).run_series(LONG_CONTEXT_ID, RUN)
    assert len(reads.prompts) <= 2
    oracle = await ObservabilityQueryProvider(reads).run_series(LONG_CONTEXT_ID, RUN)
    assert derived == oracle
    assert derived != initial


@pytest.mark.anyio
async def test_a_log_advance_during_the_read_still_reuses_the_stored_rows():
    reads, instance, contexts, persistence = setup()
    initial = await ObservabilityQueryProvider(
        reads, persistence=persistence
    ).run_series(LONG_CONTEXT_ID, RUN)
    reads.prompts.clear()
    # A commit lands between the read and its basis capture once, as when
    # a Context closes right after its Run settled.
    original_basis = contexts.projection_basis
    moved = [True]

    async def advanced_once(context_id, position):
        if moved.pop() if moved else False:
            return None
        return await original_basis(context_id, position)

    contexts.projection_basis = advanced_once
    restarted = ObservabilityQueryProvider(reads, persistence=persistence)
    assert await restarted.run_series(LONG_CONTEXT_ID, RUN) == initial
    assert reads.prompts == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "damage",
    ("digest", "format", "incarnation", "prefix", "future", "shape", "position_race"),
)
async def test_unverifiable_entry_rebuilds_instead_of_reusing(damage):
    reads, instance, contexts, persistence = setup()
    initial = await ObservabilityQueryProvider(
        reads, persistence=persistence
    ).run_series(LONG_CONTEXT_ID, RUN)
    stored = instance.entry
    if damage == "prefix":
        contexts.anchor = MessageId("other-history")
    elif damage == "position_race":
        contexts.position_mismatch = True
    elif damage == "digest":
        instance.entry = stored.model_copy(update={"payload_sha256": "0" * 64})
    else:
        payload = json.loads(stored.payload_json)
        if damage == "format":
            payload["format_id"] = "another-format"
        elif damage == "incarnation":
            payload["incarnation"] = "other-owner"
        elif damage == "future":
            payload["basis"]["position"] += 1
        elif damage == "shape":
            payload["rows"] = payload["rows"][:-1]
        encoded = json.dumps(payload)
        instance.entry = stored.model_copy(
            update={
                "payload_json": encoded,
                "payload_sha256": sha256(encoded.encode()).hexdigest(),
            }
        )
    reads.prompts.clear()
    recovered = await ObservabilityQueryProvider(
        reads, persistence=persistence
    ).run_series(LONG_CONTEXT_ID, RUN)
    assert recovered == initial
    assert len(reads.prompts) == 3
    if damage != "position_race":
        reads.prompts.clear()
        assert (
            await ObservabilityQueryProvider(reads, persistence=persistence).run_series(
                LONG_CONTEXT_ID, RUN
            )
            == initial
        )
        assert reads.prompts == []
