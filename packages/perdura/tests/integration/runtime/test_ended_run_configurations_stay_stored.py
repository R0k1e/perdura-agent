"""A Context opens without the configurations of its ended Inferences."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from functools import partial
from pathlib import Path

import pytest
from helpers.aging_context import CONTEXT_ID, AgingContext, open_aging_context
from helpers.context_view import view_context
from helpers.conversation_runs import converse, personal_context_id
from helpers.dashboard_queries import dashboard_queries
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.long_context_history import LongContext
from helpers.long_context_reads import LongContextStepReads, call_context
from helpers.native_aging_context import native_code_wake
from helpers.queued_inference import scripted_inference
from helpers.stored_configurations import (
    admit_later_runs_under_another_configuration,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_result_queries import ContextResultQueries
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.partitions.configuration import CONTEXT_RUN_CONFIGURATION
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import CurrentContextState
from perdura.kernel.context.unread_configuration import (
    StoredRunConfigurationInvalid,
)
from perdura.kernel.messaging.actor_current_state import ActorStateRecordKey
from perdura.kernel.run.configuration_parts import StoredRunConfiguration
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OccurredAt,
    OperationId,
)

pytestmark = pytest.mark.contract_family("runtime.storage")


def _model(number: int) -> str:
    return f"model-{number}"


async def _wake(
    context: AgingContext,
    label: str,
    *,
    code: bool,
    settings: ExecutionSettings | None = None,
) -> OperationId:
    if code:
        return await native_code_wake(context, label, settings=settings)
    return await context.failing_wake(label, settings=settings)


@pytest.fixture(params=[False, True], ids=["failed", "code"])
def code_history(request: pytest.FixtureRequest) -> bool:
    """Whether each ended Inference ran code and succeeded, or failed."""
    return bool(request.param)


async def _ended_inferences(
    root: Path, count: int, *, code: bool
) -> tuple[OperationId, ...]:
    """A store of `count` ended Inferences, each admitted under its own settings."""

    async with open_aging_context(root) as context:
        return tuple(
            [
                await _wake(
                    context,
                    f"run-{number}",
                    code=code,
                    settings=ExecutionSettings(default_model_id=_model(number)),
                )
                for number in range(count)
            ]
        )


async def _read(
    context: AgingContext, _context_id: ContextId, inference_id: OperationId
) -> ResolvedContext:
    return await context.actor.read_inference_configuration(inference_id)


async def _queries(context: AgingContext) -> ContextDashboardQueries:
    # A Dashboard query reads the complete state, as the Host's snapshot gives
    # it; its configurations stay unread until a query asks for one.
    reads = LongContextStepReads(
        LongContext(state=await context.actor.complete_state(), log={})
    )

    def clock() -> OccurredAt:
        return OccurredAt(1000)

    return dashboard_queries(
        reads,
        clock=clock,
        result_queries=ContextResultQueries(reads, clock=clock),
        read_inference_configuration=partial(_read, context),
    )


def _admission(context: AgingContext, inference_id: OperationId) -> InferenceAdmission:
    admission = context.state.code_runs.inference_admission(inference_id)
    assert admission is not None
    return admission


def _digest(context: AgingContext, inference_id: OperationId) -> str:
    return _admission(context, inference_id).configuration_ref.sha256


def _on_store(root: Path, statement: str, *values: object) -> None:
    with closing(sqlite3.connect(root / "domain.db")) as store, store:
        assert store.execute(statement, values).rowcount == 1


@pytest.mark.anyio
async def test_opening_reads_no_more_configurations_with_more_ended_inferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code_history: bool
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
        await _ended_inferences(root, count, code=code_history)
        with monkeypatch.context() as patch:
            patch.setattr(StoredRunConfiguration, "hydrate", counted)
            decoded.clear()
            async with open_aging_context(root, reopen=True) as context:
                opened[count] = len(decoded)
                assert len(context.state.code_runs.admissions) == count
                await context.actor.complete_state()
                loaded[count] = len(decoded)
    assert opened == {2: 0, 25: 0}
    assert loaded == {2: 0, 25: 0}


@pytest.mark.anyio
async def test_a_query_reads_the_configuration_of_the_one_inference_it_asks_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code_history: bool
) -> None:
    ended = await _ended_inferences(tmp_path, 6, code=code_history)
    async with open_aging_context(tmp_path, reopen=True) as context:
        decoded: list[str] = []
        hydrate = StoredRunConfiguration.hydrate

        def counted(stored: StoredRunConfiguration, part):
            decoded.append(stored.reference.sha256)
            return hydrate(stored, part)

        monkeypatch.setattr(StoredRunConfiguration, "hydrate", counted)
        asked = _digest(context, ended[2])
        detail = await (await _queries(context)).inference(
            call_context(), CONTEXT_ID, InferenceAddress(str(ended[2]))
        )
        assert detail.configuration.settings.default_model_id == _model(2)
        # A second read finds it held.
        await context.actor.read_inference_configuration(ended[2])
        assert decoded == [asked]


@pytest.mark.anyio
@pytest.mark.parametrize("lost", [1, 3], ids=("earlier", "latest"))
@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM actor_state_record WHERE partition = "
        "'context.configuration' AND record_key = ?",
        "UPDATE actor_state_record SET payload_json = '{}' WHERE partition = "
        "'context.configuration' AND record_key = ?",
    ],
    ids=("missing", "corrupt"),
)
async def test_a_lost_configuration_of_an_ended_inference_fails_only_its_own_reads(
    tmp_path: Path, damage: str, lost: int, code_history: bool
) -> None:
    ended = await _ended_inferences(tmp_path, 4, code=code_history)
    async with open_aging_context(tmp_path, reopen=True) as context:
        digest = _digest(context, ended[lost])
    _on_store(tmp_path, damage, str(CONTEXT_RUN_CONFIGURATION.key(digest)))
    # Other definitions than those it was checked under: the whole log is checked.
    _on_store(tmp_path, "UPDATE history_check SET definitions_sha256 = ?", "f" * 64)

    async with open_aging_context(tmp_path, reopen=True) as context:
        queries = await _queries(context)
        with pytest.raises(StoredRunConfigurationInvalid) as failed:
            await queries.inference(
                call_context(), CONTEXT_ID, InferenceAddress(str(ended[lost]))
            )
        assert failed.value.__cause__ is not None
        other = await queries.inference(
            call_context(), CONTEXT_ID, InferenceAddress(str(ended[0]))
        )
        assert other.configuration.settings.default_model_id == _model(0)
        # The Context goes on working: its next Inference is admitted and ends.
        later = await _wake(context, "later", code=code_history)
        lifecycle = _admission(context, later).lifecycle
        assert lifecycle is not None and lifecycle.phase is (
            InferencePhase.SUCCEEDED if code_history else InferencePhase.FAILED
        )
        if damage.startswith("DELETE"):
            # The same settings admitted again are recorded, and read by both.
            await _wake(
                context,
                "same",
                code=code_history,
                settings=ExecutionSettings(default_model_id=_model(lost)),
            )
            restored = await queries.inference(
                call_context(), CONTEXT_ID, InferenceAddress(str(ended[lost]))
            )
            assert restored.configuration.settings.default_model_id == _model(lost)


@pytest.mark.anyio
async def test_work_after_a_restart_keeps_every_stored_configuration(
    tmp_path: Path,
    code_history: bool,
) -> None:
    ended = await _ended_inferences(tmp_path, 5, code=code_history)
    async with open_aging_context(tmp_path, reopen=True) as context:
        assert isinstance(context.state, CurrentContextState)
        new = await _wake(
            context,
            "new",
            code=code_history,
            settings=ExecutionSettings(default_model_id=_model(9)),
        )
        # An earlier configuration is named again, not stored again.
        again = await _wake(
            context,
            "again",
            code=code_history,
            settings=ExecutionSettings(default_model_id=_model(1)),
        )
    with closing(sqlite3.connect(tmp_path / "domain.db")) as store:
        ordinals = [
            ordinal
            for key, ordinal in store.execute(
                "SELECT record_key, ordinal FROM actor_state_record "
                "WHERE partition = ? ORDER BY ordinal",
                (CONTEXT_RUN_CONFIGURATION.partition.value,),
            )
            if CONTEXT_RUN_CONFIGURATION.owns_key(ActorStateRecordKey(key))
        ]
    assert ordinals == list(range(6))
    async with open_aging_context(tmp_path, reopen=True) as context:
        assert [
            (
                await context.actor.read_inference_configuration(inference_id)
            ).settings.default_model_id
            for inference_id in (*ended, new, again)
        ] == [_model(number) for number in (0, 1, 2, 3, 4, 9, 1)]


async def _latest_admission(host: LaneHost, context_id: str) -> InferenceAdmission:
    runtime = host_server_state(host.app).services.runtime
    return (await view_context(runtime, context_id)).inferences[-1]


@pytest.mark.anyio
async def test_a_host_that_starts_again_leaves_the_configurations_of_ended_inferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also once it has supervised the Context and answered in it."""

    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 4):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "First")
            ended = (await _latest_admission(host, context_id)).configuration_ref.sha256
            await admit_later_runs_under_another_configuration(host)
        async with open_lane_host(root) as host:
            await converse(host, context_id, "Second")
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            with pytest.raises(StoredRunConfigurationInvalid):
                state.inference_configuration(ended)


@pytest.mark.anyio
async def test_a_context_answers_after_the_configuration_of_its_latest_inference_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next prompt compares its model with that of the Inference before it."""

    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 4):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "First")
            lost = await _latest_admission(host, context_id)
            await admit_later_runs_under_another_configuration(host)
        store = context_store_path(root, ContextId(context_id))
        with closing(sqlite3.connect(store)) as connection, connection:
            damaged = connection.execute(
                "UPDATE actor_state_record SET payload_json = '{}' WHERE partition = "
                "'context.configuration' AND record_key = ?",
                (str(CONTEXT_RUN_CONFIGURATION.key(lost.configuration_ref.sha256)),),
            )
            assert damaged.rowcount == 1
        async with open_lane_host(root) as host:
            await converse(host, context_id, "Second")
            later = await _latest_admission(host, context_id)
            assert later.origin.operation_id != lost.origin.operation_id
            assert later.lifecycle is not None
            assert later.lifecycle.phase is InferencePhase.SUCCEEDED
