"""A Context opens without the configurations of its ended Runs."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.aging_context import CONTEXT_ID, AgingContext, open_aging_context
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.long_context_history import LongContext
from helpers.long_context_reads import LongContextStepReads, call_context
from helpers.queued_inference import scripted_inference
from helpers.run_operation_services import IsolatedRuntimeMaterializer
from helpers.stored_configurations import admit_later_runs_under_another_configuration
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.run_phase import RunPhase
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.run.configuration_parts import StoredRunConfiguration
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.primitive.identities import ContextId, OccurredAt, RunId

pytestmark = pytest.mark.contract_family("runtime.storage")


def _model(number: int) -> str:
    return f"model-{number}"


async def _ended_runs(root: Path, count: int) -> tuple[RunId, ...]:
    """A store of `count` ended Runs, each admitted under its own settings."""

    async with open_aging_context(root) as context:
        return tuple(
            [
                await context.failing_wake(
                    f"run-{number}",
                    settings=ExecutionSettings(default_model_id=_model(number)),
                )
                for number in range(count)
            ]
        )


def _queries(context: AgingContext) -> ContextDashboardQueries:
    reads = LongContextStepReads(LongContext(state=context.state, log={}))

    def clock() -> OccurredAt:
        return OccurredAt(1000)

    return ContextDashboardQueries(
        reads,
        clock=clock,
        result_queries=ContextResultQueries(reads, clock=clock),
        read_run=lambda _context, run_id: context.actor.read_run(run_id),
    )


def _digest(context: AgingContext, run_id: RunId) -> str:
    return configuration_ref(context.state.run(run_id).configuration).sha256


def _on_store(root: Path, statement: str, *values: object) -> None:
    with closing(sqlite3.connect(root / "domain.db")) as store, store:
        assert store.execute(statement, values).rowcount == 1


@pytest.mark.anyio
async def test_opening_reads_no_more_configurations_with_more_ended_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decoded: list[str] = []
    hydrate = StoredRunConfiguration.hydrate

    def counted(stored: StoredRunConfiguration, part):
        decoded.append(stored.reference.sha256)
        return hydrate(stored, part)

    opened: dict[int, int] = {}
    loaded: dict[int, int] = {}
    for count in (2, 25):
        root = tmp_path / str(count)
        root.mkdir()
        await _ended_runs(root, count)
        with monkeypatch.context() as patch:
            patch.setattr(StoredRunConfiguration, "hydrate", counted)
            decoded.clear()
            async with open_aging_context(root, reopen=True) as context:
                opened[count] = len(decoded)
                assert len(context.state.runs) == count
                await context.actor.complete_state()
                loaded[count] = len(decoded)
    assert opened == {2: 0, 25: 0}
    assert loaded == {2: 0, 25: 0}


@pytest.mark.anyio
async def test_a_query_reads_the_configuration_of_the_one_run_it_asks_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = await _ended_runs(tmp_path, 6)
    async with open_aging_context(tmp_path, reopen=True) as context:
        decoded: list[str] = []
        hydrate = StoredRunConfiguration.hydrate

        def counted(stored: StoredRunConfiguration, part):
            decoded.append(stored.reference.sha256)
            return hydrate(stored, part)

        monkeypatch.setattr(StoredRunConfiguration, "hydrate", counted)
        asked = _digest(context, runs[2])
        detail = await _queries(context).run(call_context(), CONTEXT_ID, runs[2])
        assert detail.configuration.settings.default_model_id == _model(2)
        # A second read finds it held.
        await context.actor.read_run(runs[2])
        assert decoded == [asked]


@pytest.mark.anyio
@pytest.mark.parametrize("lost", [1, 3], ids=("earlier", "latest"))
@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM actor_state_record WHERE partition = "
        "'context.run_configuration' AND record_key = ?",
        "UPDATE actor_state_record SET payload_json = '{}' WHERE partition = "
        "'context.run_configuration' AND record_key = ?",
    ],
    ids=("missing", "corrupt"),
)
async def test_a_lost_configuration_of_an_ended_run_fails_only_its_own_reads(
    tmp_path: Path, damage: str, lost: int
) -> None:
    runs = await _ended_runs(tmp_path, 4)
    async with open_aging_context(tmp_path, reopen=True) as context:
        digest = _digest(context, runs[lost])
    _on_store(tmp_path, damage, str(actor_state_record_key(digest)))
    # Other definitions than those it was checked under: the whole log is checked.
    _on_store(tmp_path, "UPDATE history_check SET definitions_sha256 = ?", "f" * 64)

    async with open_aging_context(tmp_path, reopen=True) as context:
        queries = _queries(context)
        with pytest.raises(ValueError, match="configuration of an ended Run") as failed:
            await queries.run(call_context(), CONTEXT_ID, runs[lost])
        assert failed.value.__cause__ is not None
        other = await queries.run(call_context(), CONTEXT_ID, runs[0])
        assert other.configuration.settings.default_model_id == _model(0)
        # The Context goes on working: its next Run is admitted and ends.
        later = await context.failing_wake("later")
        assert context.state.run(later).phase is RunPhase.FAILED
        if damage.startswith("DELETE"):
            # The same settings admitted again are recorded, and read by both.
            await context.failing_wake(
                "same", settings=ExecutionSettings(default_model_id=_model(lost))
            )
            restored = await queries.run(call_context(), CONTEXT_ID, runs[lost])
            assert restored.configuration.settings.default_model_id == _model(lost)


@pytest.mark.anyio
async def test_work_after_a_restart_keeps_every_stored_configuration(
    tmp_path: Path,
) -> None:
    runs = await _ended_runs(tmp_path, 5)
    async with open_aging_context(tmp_path, reopen=True) as context:
        assert isinstance(context.state, CurrentContextState)
        new = await context.failing_wake(
            "new", settings=ExecutionSettings(default_model_id=_model(9))
        )
        # An earlier configuration is named again, not stored again.
        again = await context.failing_wake(
            "again", settings=ExecutionSettings(default_model_id=_model(1))
        )
    with closing(sqlite3.connect(tmp_path / "domain.db")) as store:
        ordinals = [
            row[0]
            for row in store.execute(
                "SELECT ordinal FROM actor_state_record WHERE partition = "
                "'context.run_configuration' ORDER BY ordinal"
            )
        ]
    assert ordinals == list(range(6))
    async with open_aging_context(tmp_path, reopen=True) as context:
        assert [
            (await context.actor.read_run(run)).configuration.settings.default_model_id
            for run in (*runs, new, again)
        ] == [_model(number) for number in (0, 1, 2, 3, 4, 9, 1)]


@dataclass
class _Port:
    """The reads of one running owner."""

    context: AgingContext

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return await self.context.actor.complete_state()

    async def current(self, context_id: ContextId) -> ContextState:
        return self.context.state

    def resident_state(self, context_id: ContextId) -> ContextState:
        return self.context.state


@pytest.mark.anyio
async def test_a_decision_on_an_earlier_state_finds_what_its_preparation_read(
    tmp_path: Path,
) -> None:
    """A delivery takes its state first, prepares, and then decides at once."""

    runs = await _ended_runs(tmp_path, 3)
    async with open_aging_context(tmp_path, reopen=True) as context:
        queries = ContextRuntimeQueries(
            _Port(context),
            coordinator=ContextAdmissionCoordinator(),
            defaults=ExecutionSettings(),
            materializer=IsolatedRuntimeMaterializer(),
            read_run=lambda _context, run_id: context.actor.read_run(run_id),
        )
        earlier = context.state.run(runs[0])
        await queries.run_configuration(earlier)
        decided = queries.resident_run_configuration(earlier)
        assert decided.settings.default_model_id == _model(0)


@pytest.mark.anyio
async def test_a_host_that_starts_again_leaves_the_configurations_of_ended_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also once it has supervised the Context and answered in it."""

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 4):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            ended = RunId(await converse(host, context_id, "First"))
            await admit_later_runs_under_another_configuration(host)
        async with open_lane_host(root) as host:
            await converse(host, context_id, "Second")
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert isinstance(state.run(ended).configuration, UnreadRunConfiguration)
