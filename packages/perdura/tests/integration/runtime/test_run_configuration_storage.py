"""The Run configuration is shared across committed admissions and recovery."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from hashlib import sha256
from itertools import pairwise
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.runtime_context import runtime_context
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.run_idle_reason import RunIdleReason
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.aggregate_reduction import reduce_context_work
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_context_state_commit,
    plan_initial_context_state,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.messages import (
    RUN_ADMITTED,
    RunAdmitted,
    reduce_context_message,
)
from perdura.kernel.context.models import ContextPluginConfiguration, ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import WORK_CREATED
from perdura.kernel.context.work.models import WorkCreated
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkItemDefinition
from perdura.kernel.execution.execution_identity import derive_run_idle_message_id
from perdura.kernel.execution.models import (
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.actor_current_state import (
    ActorStateOwnerId,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.json_codec import canonical_model_json
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.run.commands import RunContinue, RunWait
from perdura.kernel.run.messages import (
    RUN_IDLE,
    RUN_PAUSE_REQUESTED,
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunChanged,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.reducer import reduce_run_message
from perdura.kernel.run.step_storage import encode_step_observations
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)

pytestmark = pytest.mark.contract_family("runtime.storage")
_CONTEXT = ContextId("configuration-history")
_OWNER = ActorStateOwnerId(str(_CONTEXT))
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("run-configuration-test"),
)


def _definitions():
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, _ = compose_effective_message_definition_registry(registry)
    return definitions


def _initial() -> ContextState:
    return bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_CONTEXT,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Frozen Run configuration",
                instructions="Preserve exact admitted authority",
            )
        )
    )


def _admission(state: ContextState, number: int) -> Message:
    lineage = ContextLineage(nodes=(state.record,))
    configuration = resolve_context(
        lineage,
        defaults=ExecutionSettings(default_model_id="second-model")
        if number == 10
        else ExecutionSettings(),
    )
    admitted = admit_run(
        state,
        RunInvocation(
            context_id=_CONTEXT,
            run_id=RunId(f"run-{number}"),
            operation_id=OperationId(f"wake-{number}"),
        ),
        lineage,
        configuration=configuration,
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    return Message(
        meta=MessageMeta(
            id=MessageId(f"admitted-{number}"),
            name=RUN_ADMITTED,
            source=_SOURCE,
            at=OccurredAt(number * 4 + 1),
        ),
        data=RunAdmitted(run=admitted.runs[-1]),
    )


def _start(number: int) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(f"started-{number}"),
            name=RUN_STARTED,
            source=_SOURCE,
            at=OccurredAt(number * 4 + 2),
        ),
        data=RunStarted(run_id=RunId(f"run-{number}")),
    )


def _fold(state: ContextState, fact: Message) -> ContextState:
    if fact.meta.name == RUN_ADMITTED:
        reduced = reduce_context_message(state, fact)
    elif fact.meta.name == WORK_CREATED:
        reduced = reduce_context_work(state, fact)
    else:
        reduced = reduce_run_message(state, fact)
    if not isinstance(reduced, ContextState):
        raise TypeError("Run facts must preserve Context ownership")
    return reduced.model_copy(
        update={"log_position": LogPosition(state.log_position + 1)}
    )


async def _commit(
    log: SQLiteMessageLog, state: ContextState, fact: Message
) -> ContextState:
    reduced = _fold(state, fact)
    await log.commit_batch(
        command_id=CommandId(str(fact.meta.id)),
        command_name=CommandName(str(fact.meta.name)),
        command_fingerprint=CommandFingerprint(
            sha256(str(fact.meta.id).encode()).hexdigest()
        ),
        messages=(fact,),
        state_plan=plan_context_state_commit(
            state, reduced, resulting_position=reduced.log_position, owner_id=_OWNER
        ),
    )
    return reduced


@pytest.mark.anyio
async def test_ten_unchanged_admissions_reference_one_exact_configuration(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    initial = _initial()
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=_OWNER,
        initial_plan=plan_initial_context_state(initial),
    )
    state = initial
    try:
        for number in range(11):
            state = await _commit(log, state, _admission(state, number))
            state = await _commit(log, state, _start(number))
            waiting = state.runs[-1].model_copy(update={"phase": RunPhase.WAITING})
            state = await _commit(
                log,
                state,
                Message(
                    meta=MessageMeta(
                        id=MessageId(f"waiting-{number}"),
                        name=RUN_PAUSE_REQUESTED,
                        source=_SOURCE,
                        at=OccurredAt(number * 4 + 3),
                    ),
                    data=RunChanged(run=waiting),
                ),
            )
        raw = await log.read_history(after=LogPosition(0), limit=100)
        admissions = [
            row.data for row in raw.records if row.message_name == RUN_ADMITTED
        ]
        starts = [row.data for row in raw.records if row.message_name == RUN_STARTED]
        refs = [row["run"]["configuration_ref"] for row in admissions]
        assert len(refs) == 11
        assert refs[:10] == [refs[0]] * 10
        assert refs[10] != refs[0]
        assert starts == [{"run_id": f"run-{number}"} for number in range(11)]
        persisted = await log.read_complete_state()
        assert (
            len(persisted.record_keys(ActorStatePartition.CONTEXT_RUN_CONFIGURATION))
            == 2
        )
    finally:
        await log.close()

    reopened = await SQLiteMessageLog.open(
        path,
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=_OWNER,
        existing_only=True,
    )
    try:
        folded = initial
        async for _, _, fact in reopened.iter_after(LogPosition(0)):
            folded = _fold(folded, fact)
        assert (
            folded
            == state
            == assemble_context_state(await reopened.read_complete_state())
        )
    finally:
        await reopened.close()


def _changed(state: ContextState, number: int) -> ContextState:
    """The Context after one more settings change: a new title each time."""

    configured = ContextPluginConfiguration(
        name=PluginName("ledger"),
        config=ValidatedPluginConfig(
            content_digest=PluginContentDigest("a" * 64),
            values={f"account-{item}": "settled every month" for item in range(60)},
        ),
        configuration_message_id=MessageId("configured"),
    )
    return state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "revision": number,
                    "title": f"Title {number}",
                    "declarations": state.record.declarations.model_copy(
                        update={"plugin_configurations": (configured,)}
                    ),
                }
            )
        }
    )


def _stored_bytes(path: Path) -> int:
    """The bytes the configurations of a store take."""

    with closing(sqlite3.connect(path)) as store:
        return sum(
            len(unpack_record_payload(payload).encode())
            for (payload,) in store.execute(
                "SELECT payload_json FROM actor_state_record "
                "WHERE partition LIKE 'context.run_configuration%'"
            )
        )


def _store_whole(path: Path, configuration: ResolvedContext) -> None:
    """Keep one configuration as stores did before its parts were shared."""

    body = canonical_model_json(configuration)
    with closing(sqlite3.connect(path)) as store, store:
        changed = store.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
            "WHERE partition = 'context.run_configuration' AND ordinal = 0",
            (body, sha256(body.encode()).hexdigest()),
        )
        assert changed.rowcount == 1


def _whole_size(state: ContextState) -> int:
    return len(canonical_model_json(state.runs[-1].configuration).encode())


@pytest.mark.anyio
@pytest.mark.parametrize("first_is_whole", (False, True), ids=("new", "old-body"))
async def test_a_settings_change_stores_only_what_changed(
    tmp_path: Path, first_is_whole: bool
) -> None:
    path = tmp_path / "domain.db"
    initial = _initial()
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=_OWNER,
        initial_plan=plan_initial_context_state(initial),
    )
    state = initial
    stored: list[int] = []
    try:
        for number in range(6):
            state = _changed(state, number)
            state = await _commit(log, state, _admission(state, number))
            stored.append(_stored_bytes(path))
    finally:
        await log.close()
    whole = _whole_size(state)
    for before, after in pairwise(stored):
        assert after - before < whole / 3
    if first_is_whole:
        _store_whole(path, state.runs[0].configuration)
    kept = _stored_bytes(path)

    reopened = await SQLiteMessageLog.open(
        path,
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=_OWNER,
        existing_only=True,
    )
    try:
        materialized = await reopened.read_complete_state()
        restored = assemble_context_state(materialized)
        assert [run.configuration for run in restored.runs] == [
            run.configuration for run in state.runs
        ]
        assert [run.configuration.lineage[0].revision for run in restored.runs] == list(
            range(6)
        )
        history = [fact async for _, _, fact in reopened.iter_after(LogPosition(0))]
        assert [
            fact.data.run.configuration
            for fact in history
            if isinstance(fact.data, RunAdmitted)
        ] == [run.configuration for run in state.runs]
        # What is stored stays as it is, whichever way it was written.
        unchanged = _changed(restored, 5)
        again = await _commit(reopened, unchanged, _admission(unchanged, 6))
        assert _stored_bytes(path) == kept
        assert again.run_configurations() == restored.run_configurations()
    finally:
        await reopened.close()


def _writer_at_cut(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        initial = _initial()
        log = await SQLiteMessageLog.create_exclusive(
            root / "domain.db",
            definitions=_definitions(),
            scope=MessageScope.CONTEXT,
            owner_id=_OWNER,
            initial_plan=plan_initial_context_state(initial),
        )
        original = aiosqlite.Connection.commit

        async def stop_at_commit(sqlite: aiosqlite.Connection) -> None:
            if cut.endswith("before"):
                hold_host_at_cut(connection, b"before")
            await original(sqlite)
            hold_host_at_cut(connection, b"after")

        state = initial
        step_id = StepId("working-step")
        run_id = RunId("run-0")
        if cut.startswith(("start", "work", "exit", "delta")):
            state = await _commit(log, state, _admission(state, 0))
        if cut.startswith(("work", "exit", "delta")):
            state = await _commit(log, state, _start(0))

            state = await _commit(
                log,
                state,
                Message(
                    meta=MessageMeta(
                        id=MessageId("began-work"),
                        name=STEP_STARTED,
                        at=OccurredAt(3),
                        source=_SOURCE,
                    ),
                    data=StepStarted(
                        step=StepProjection(
                            context_id=_CONTEXT,
                            run_id=run_id,
                            step_id=step_id,
                            seq=StepSeq(0),
                            attempt=1,
                            started_message_id=MessageId("began-work"),
                            started_at=OccurredAt(3),
                            inbox_message_ids=(),
                        )
                    ),
                ),
            )
        if cut.startswith(("exit", "delta")):
            output = StepOutput(value=None)
            fact = Message(
                meta=MessageMeta(
                    id=MessageId("step-exit"),
                    name=STEP_EXIT_RECORDED,
                    at=OccurredAt(4),
                    source=_SOURCE,
                ),
                data=StepExitRecorded(
                    context_id=_CONTEXT,
                    run_id=run_id,
                    step_id=step_id,
                    attempt=1,
                    terminal=StepTerminal(
                        kind=StepTerminalKind.COMPLETED, output=output, error=None
                    ),
                    execution=StepExecutionRecord(
                        canonical_code="pass",
                        execution_ms=1,
                        runtime_context=runtime_context(
                            context_id=_CONTEXT, run_id=run_id, step_id=step_id
                        ),
                        execution_result=output,
                        text_output=StepTextOutput(),
                        namespace_observation=StepNamespaceObservation(
                            variables=(),
                            functions=(),
                            handles=(),
                            variable_memory_total_bytes=0,
                        ),
                    ),
                    transition=RunWait(message_ids=()),
                    phase=RunPhase.WAITING,
                    first_reachable=("NestedHandle",),
                    idle=RunIdleReason.WAITING,
                ),
            )
            if cut.startswith("delta"):
                first = fact.data
                assert isinstance(first, StepExitRecorded)
                assert first.execution is not None
                continued = fact.model_copy(
                    update={
                        "data": first.model_copy(
                            update={
                                "transition": RunContinue(),
                                "phase": RunPhase.RUNNING,
                                "idle": None,
                            }
                        )
                    }
                )
                state = await _commit(log, state, continued)
                second_id = StepId("next-step")
                second_started = MessageId("next-started")
                state = await _commit(
                    log,
                    state,
                    Message(
                        meta=MessageMeta(
                            id=second_started,
                            name=STEP_STARTED,
                            at=OccurredAt(5),
                            source=_SOURCE,
                        ),
                        data=StepStarted(
                            step=StepProjection(
                                context_id=_CONTEXT,
                                run_id=run_id,
                                step_id=second_id,
                                seq=StepSeq(1),
                                attempt=1,
                                started_message_id=second_started,
                                started_at=OccurredAt(5),
                                inbox_message_ids=(),
                            )
                        ),
                    ),
                )
                execution = first.execution.model_copy(
                    update={
                        "runtime_context": runtime_context(
                            step_index=1,
                            context_id=_CONTEXT,
                            run_id=run_id,
                            step_id=second_id,
                        )
                    }
                )
                compact = encode_step_observations(
                    execution, (fact.meta.id, first.execution)
                )
                assert compact.observation_wires is not None
                fact = fact.model_copy(
                    update={
                        "meta": fact.meta.model_copy(
                            update={"id": MessageId("next-exit"), "at": OccurredAt(6)}
                        ),
                        "data": first.model_copy(
                            update={
                                "step_id": second_id,
                                "execution": compact,
                                "first_reachable": (),
                            }
                        ),
                    }
                )
        elif cut.startswith("work"):
            fact = Message(
                meta=MessageMeta(
                    id=MessageId("created-work"),
                    name=WORK_CREATED,
                    at=OccurredAt(4),
                    source=_SOURCE,
                ),
                data=WorkCreated(
                    work_item=WorkItemDefinition(
                        work_item_id=WorkItemId("actual-work"),
                        context_id=_CONTEXT,
                        created_by_run_id=run_id,
                        created_from_step_id=step_id,
                        goal="Attributed Work",
                        origin=WorkItemOrigin.AGENT,
                    ),
                    initial_refs=(),
                ),
            )
        else:
            fact = _start(0) if cut.startswith("start") else _admission(state, 0)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(aiosqlite.Connection, "commit", stop_at_commit)
            await _commit(log, state, fact)

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cut", "phase"),
    [
        ("admission-before", None),
        ("admission-after", RunPhase.QUEUED),
        ("start-before", RunPhase.QUEUED),
        ("start-after", RunPhase.RUNNING),
    ],
)
async def test_run_configuration_and_start_survive_exactly_the_committed_prefix(
    tmp_path: Path, cut: str, phase: RunPhase | None
) -> None:
    assert await kill_host_at_cut(_writer_at_cut, tmp_path, cut) in {
        b"before",
        b"after",
    }
    reopened = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=_OWNER,
        existing_only=True,
    )
    try:
        persisted = await reopened.read_complete_state()
        state = assemble_context_state(persisted)
        folded = _initial()
        async for _, _, fact in reopened.iter_after(LogPosition(0)):
            folded = _fold(folded, fact)
        assert folded == state
        if phase is None:
            assert not state.runs
        else:
            assert run_by_id(state, RunId("run-0")).phase is phase
            if phase is RunPhase.RUNNING:
                assert run_by_id(state, RunId("run-0")).attempt == 1
        assert len(state.run_configurations()) == int(phase is not None)
    finally:
        await reopened.close()


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["work-before", "work-after"])
async def test_work_commit_and_step_attribution_survive_the_same_crash_cut(
    tmp_path: Path, cut: str
) -> None:
    assert await kill_host_at_cut(_writer_at_cut, tmp_path, cut) in {
        b"before",
        b"after",
    }
    reopened = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=_OWNER,
        existing_only=True,
    )
    try:
        state = assemble_context_state(await reopened.read_complete_state())
        step = state.step(StepId("working-step"))
        assert step.terminal is None
        assert step.work_item_ids == tuple(
            item.work_item_id for item in state.work.items
        )
        assert bool(step.work_item_ids) is (cut == "work-after")
        folded = _initial()
        async for _, _, fact in reopened.iter_after(LogPosition(0)):
            folded = _fold(folded, fact)
        assert folded == state
    finally:
        await reopened.close()


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["exit-before", "exit-after"])
async def test_step_exit_publishes_idle_and_reachability_at_one_crash_cut(
    tmp_path: Path,
    cut: str,
) -> None:
    await kill_host_at_cut(_writer_at_cut, tmp_path, cut)
    reopened = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=_OWNER,
        existing_only=True,
    )
    try:
        state = assemble_context_state(await reopened.read_complete_state())
        expected = cut == "exit-after"
        assert (state.step(StepId("working-step")).terminal is not None) is expected
        assert run_by_id(state, RunId("run-0")).observed_handle_types == (
            ("NestedHandle",) if expected else ()
        )
        locator = derive_run_idle_message_id(MessageId("step-exit"))
        named = await reopened.read_by_name(RUN_IDLE, after=LogPosition(0), limit=10)
        idle = await reopened.get(locator)
        taken_together = await reopened.get_many((locator, MessageId("step-exit")))
        assert named == ((idle,) if idle is not None else ())
        assert (idle is not None) is expected
        assert taken_together.get(locator) == idle
        raw = await reopened.read_history(after=LogPosition(0), limit=10)
        assert len(raw.records) == (4 if expected else 3)
        assert raw.records[-1].message_name == (
            STEP_EXIT_RECORDED if expected else STEP_STARTED
        )
    finally:
        await reopened.close()


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["delta-before", "delta-after"])
async def test_a_killed_step_delta_keeps_the_exact_committed_capture(
    tmp_path: Path,
    cut: str,
) -> None:
    await kill_host_at_cut(_writer_at_cut, tmp_path, cut)
    reopened = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=_OWNER,
        existing_only=True,
    )
    try:
        state = assemble_context_state(await reopened.read_complete_state())
        expected = cut == "delta-after"
        second = state.step(StepId("next-step"))
        fact = await reopened.get(MessageId("next-exit"))
        assert (second.execution is not None) is expected
        assert (fact is not None) is expected
        if fact is not None:
            assert isinstance(fact[2].data, StepExitRecorded)
            assert fact[2].data.execution == second.execution
        assert state.step(StepId("working-step")).execution is not None
        folded = _initial()
        async for _, _, message in reopened.iter_after(LogPosition(0)):
            folded = _fold(folded, message)
        assert folded == state
    finally:
        await reopened.close()
