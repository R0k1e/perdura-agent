"""A Context opens without the configurations of its ended Inferences."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path

import anyio
import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_store import CONTEXT, ContextStore
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.dashboard_queries import dashboard_queries
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.lived_context import LivedContext, open_lived_context
from helpers.long_context_reads import call_context
from helpers.queued_inference import scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.stored_configurations import (
    admit_later_runs_under_another_configuration,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_result_queries import ContextResultQueries
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.rows import CONFIGURATION, INFERENCE
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.run.configuration_parts import StoredRunConfiguration
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OccurredAt,
    OperationId,
)

pytestmark = pytest.mark.contract_family("runtime.storage")

_FAILED = RunFailure(
    category=ErrorCategory.SANDBOX_FAILED,
    developer=DeveloperDiagnostic(summary="wake failed"),
    agent_sentence="This Agent did not complete.",
    exit_code=1,
)


def _model(number: int) -> str:
    return f"model-{number}"


def _settings(number: int) -> ExecutionSettings:
    return ExecutionSettings(default_model_id=_model(number))


async def _wake(
    context: LivedContext,
    label: str,
    *,
    code: bool,
    settings: ExecutionSettings | None = None,
) -> OperationId:
    """A message wakes an Inference, which runs code and ends or fails."""

    wake = await context.hears(label)
    inference = await context.goes_on(wake, settings=settings)
    if code:
        claim = await context.runs(f"{label}-code", inference)
        await context.ends(claim)
        await context.concludes(inference, turn=1)
    else:
        await context.fails(inference, _FAILED)
    return inference.origin.operation_id


@pytest.fixture(params=[False, True], ids=["failed", "code"])
def code_history(request: pytest.FixtureRequest) -> bool:
    """Whether each ended Inference ran code and succeeded, or failed."""
    return bool(request.param)


async def _ended_inferences(
    root: Path, count: int, *, code: bool
) -> tuple[OperationId, ...]:
    """A store of `count` ended Inferences, each admitted under its own settings."""

    context = await open_lived_context(root / "context.db")
    try:
        return tuple(
            [
                await _wake(
                    context, f"run-{number}", code=code, settings=_settings(number)
                )
                for number in range(count)
            ]
        )
    finally:
        await context.close()


@asynccontextmanager
async def _reopened(root: Path) -> AsyncIterator[LivedContext]:
    """The Context as a Host that starts again finds it."""

    log = await SQLiteMessageLog.open(
        root / "context.db",
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(CONTEXT)),
    )
    context = LivedContext(ContextStore(log, CONTEXT))
    # Its Commands and Messages are named after those already there.
    context._sent = await context.read(lambda rows: int(rows.position))
    context.time = float(context._sent)
    try:
        yield context
    finally:
        await context.close()


class _Reads:
    """The store, asked as a Dashboard query asks it."""

    def __init__(self, context: LivedContext) -> None:
        self._context = context

    async def read(self, _call: object, context_id: ContextId, question):
        assert context_id == CONTEXT
        return await self._context.read(question)


def _queries(context: LivedContext) -> ContextDashboardQueries:
    reads = _Reads(context)

    def clock() -> OccurredAt:
        return OccurredAt(1000)

    return dashboard_queries(
        reads, clock=clock, result_queries=ContextResultQueries(reads, clock=clock)
    )


async def _detail(context: LivedContext, inference_id: OperationId):
    return await _queries(context).inference(
        call_context(), CONTEXT, InferenceAddress(str(inference_id))
    )


async def _admission(
    context: LivedContext, inference_id: OperationId
) -> InferenceAdmission:
    admission = await context.read(lambda rows: rows.get(INFERENCE, inference_id))
    assert admission is not None
    return admission


async def _digest(context: LivedContext, inference_id: OperationId) -> str:
    return (await _admission(context, inference_id)).configuration_ref.sha256


def _on_store(store: Path, statement: str, *values: object) -> None:
    with closing(sqlite3.connect(store)) as connection, connection:
        assert connection.execute(statement, values).rowcount == 1


def _count_decodes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    decoded: list[str] = []
    hydrate = StoredRunConfiguration.hydrate

    def counted(stored: StoredRunConfiguration, part):
        decoded.append(stored.reference.sha256)
        return hydrate(stored, part)

    monkeypatch.setattr(StoredRunConfiguration, "hydrate", counted)
    return decoded


@pytest.mark.anyio
async def test_opening_reads_no_more_configurations_with_more_ended_inferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code_history: bool
) -> None:
    opened: dict[int, int] = {}
    for count in (2, 25):
        root = tmp_path / str(count)
        root.mkdir()
        await _ended_inferences(root, count, code=code_history)
        with monkeypatch.context() as patch:
            decoded = _count_decodes(patch)
            async with _reopened(root) as context:
                admissions = await context.read(lambda rows: rows.all(INFERENCE))
                assert len(admissions) == count
                opened[count] = len(decoded)
    assert opened == {2: 0, 25: 0}


@pytest.mark.anyio
async def test_a_query_reads_the_configuration_of_the_one_inference_it_asks_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code_history: bool
) -> None:
    ended = await _ended_inferences(tmp_path, 6, code=code_history)
    async with _reopened(tmp_path) as context:
        asked = await _digest(context, ended[2])
        decoded = _count_decodes(monkeypatch)
        detail = await _detail(context, ended[2])
        assert detail.configuration.settings.default_model_id == _model(2)
        assert decoded == [asked]


@pytest.mark.anyio
@pytest.mark.parametrize("lost", [1, 3], ids=("earlier", "latest"))
@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM object WHERE kind = 'configuration' AND key = ?",
        "UPDATE object SET body = CAST('{}' AS BLOB) WHERE kind = 'configuration' AND key = ?",
    ],
    ids=("missing", "corrupt"),
)
async def test_a_lost_configuration_of_an_ended_inference_fails_only_its_own_reads(
    tmp_path: Path, damage: str, lost: int, code_history: bool
) -> None:
    ended = await _ended_inferences(tmp_path, 4, code=code_history)
    async with _reopened(tmp_path) as context:
        digest = await _digest(context, ended[lost])
    _on_store(tmp_path / "context.db", damage, digest)

    async with _reopened(tmp_path) as context:
        with pytest.raises((ValueError, StoredRowInvalid), match=digest):
            await _detail(context, ended[lost])
        other = await _detail(context, ended[0])
        assert other.configuration.settings.default_model_id == _model(0)
        # The Context goes on working: its next Inference is admitted and ends.
        later = await _wake(context, "later", code=code_history)
        lifecycle = (await _admission(context, later)).lifecycle
        assert lifecycle is not None and lifecycle.phase is (
            InferencePhase.SUCCEEDED if code_history else InferencePhase.FAILED
        )
        if damage.startswith("DELETE"):
            # The same settings admitted again are recorded, and read by both.
            await _wake(context, "same", code=code_history, settings=_settings(lost))
            restored = await _detail(context, ended[lost])
            assert restored.configuration.settings.default_model_id == _model(lost)


@pytest.mark.anyio
async def test_work_after_a_restart_keeps_every_stored_configuration(
    tmp_path: Path,
    code_history: bool,
) -> None:
    ended = await _ended_inferences(tmp_path, 5, code=code_history)
    async with _reopened(tmp_path) as context:
        new = await _wake(context, "new", code=code_history, settings=_settings(9))
        # An earlier configuration is named again, not stored again.
        again = await _wake(context, "again", code=code_history, settings=_settings(1))
    async with _reopened(tmp_path) as context:
        kept = await context.read(lambda rows: rows.all(CONFIGURATION))
        assert len(kept) == 6
        assert [
            (await _detail(context, item)).configuration.settings.default_model_id
            for item in (*ended, new, again)
        ] == [_model(number) for number in (0, 1, 2, 3, 4, 9, 1)]


async def _latest_admission(host: LaneHost, context_id: str) -> InferenceAdmission:
    """Read the Inference rows alone, which a damaged configuration leaves."""

    runtime = host_server_state(host.app).services.runtime
    admitted = await runtime.read(
        ContextId(context_id), lambda rows: rows.all(INFERENCE)
    )
    return admitted[-1]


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
                "UPDATE object SET body = CAST('{}' AS BLOB) "
                "WHERE kind = 'configuration' AND key = ?",
                (lost.configuration_ref.sha256,),
            )
            assert damaged.rowcount == 1
        async with open_lane_host(root) as host:
            await post_directed_message(host, context_id, "Second")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while True:
                    later = await _latest_admission(host, context_id)
                    if (
                        later.origin.operation_id != lost.origin.operation_id
                        and later.lifecycle is not None
                        and later.lifecycle.phase is not InferencePhase.QUEUED
                    ):
                        break
                    await anyio.sleep(0.05)
            assert later.origin.operation_id != lost.origin.operation_id
            assert later.lifecycle is not None
            assert later.lifecycle.phase is InferencePhase.SUCCEEDED
