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
from helpers.native_aging_context import native_code_wake
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.run_operation_services import IsolatedRuntimeMaterializer
from helpers.stored_configurations import (
    admit_later_runs_under_another_configuration,
    damage_run_configuration,
)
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


async def _wake(
    context: AgingContext,
    label: str,
    *,
    native: bool,
    settings: ExecutionSettings | None = None,
) -> RunId:
    if native:
        return await native_code_wake(context, label, settings=settings)
    return await context.failing_wake(label, settings=settings)


@pytest.fixture(params=[False, True], ids=["legacy", "native"])
def native_history(request: pytest.FixtureRequest) -> bool:
    return bool(request.param)


async def _ended_runs(root: Path, count: int, *, native: bool) -> tuple[RunId, ...]:
    """A store of `count` ended Runs, each admitted under its own settings."""

    async with open_aging_context(root) as context:
        return tuple(
            [
                await _wake(
                    context,
                    f"run-{number}",
                    native=native,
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_history: bool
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
        await _ended_runs(root, count, native=native_history)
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_history: bool
) -> None:
    runs = await _ended_runs(tmp_path, 6, native=native_history)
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
    tmp_path: Path, damage: str, lost: int, native_history: bool
) -> None:
    runs = await _ended_runs(tmp_path, 4, native=native_history)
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
        later = await _wake(context, "later", native=native_history)
        assert context.state.run(later).phase is (
            RunPhase.SUCCEEDED if native_history else RunPhase.FAILED
        )
        if damage.startswith("DELETE"):
            # The same settings admitted again are recorded, and read by both.
            await _wake(
                context,
                "same",
                native=native_history,
                settings=ExecutionSettings(default_model_id=_model(lost)),
            )
            restored = await queries.run(call_context(), CONTEXT_ID, runs[lost])
            assert restored.configuration.settings.default_model_id == _model(lost)


@pytest.mark.anyio
async def test_work_after_a_restart_keeps_every_stored_configuration(
    tmp_path: Path,
    native_history: bool,
) -> None:
    runs = await _ended_runs(tmp_path, 5, native=native_history)
    async with open_aging_context(tmp_path, reopen=True) as context:
        assert isinstance(context.state, CurrentContextState)
        new = await _wake(
            context,
            "new",
            native=native_history,
            settings=ExecutionSettings(default_model_id=_model(9)),
        )
        # An earlier configuration is named again, not stored again.
        again = await _wake(
            context,
            "again",
            native=native_history,
            settings=ExecutionSettings(default_model_id=_model(1)),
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
    native_history: bool,
) -> None:
    """A delivery takes its state first, prepares, and then decides at once."""

    runs = await _ended_runs(tmp_path, 3, native=native_history)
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


@pytest.mark.anyio
@pytest.mark.parametrize("native", ["1", "0"], ids=["code", "steps"])
async def test_a_context_answers_after_the_configuration_of_its_latest_run_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: str
) -> None:
    """The next prompt compares its model with that of the Run before it."""

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", native)
    root = tmp_path / "instance"
    answer = "Noted." if native == "1" else execute_python_turn("Noted.", "return")
    answers = [answer] * 4
    async with scripted_inference(root, monkeypatch, answers):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            lost = RunId(await converse(host, context_id, "First"))
            latest = (
                host_server_state(host.app)
                .services.runtime.resident_state(ContextId(context_id))
                .runs[-1]
            )
            assert latest.invocation.run_id == lost
            await admit_later_runs_under_another_configuration(host)
        damage_run_configuration(root, latest)
        async with open_lane_host(root) as host:
            later = RunId(await converse(host, context_id, "Second"))
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            assert state.run(later).phase is RunPhase.SUCCEEDED
