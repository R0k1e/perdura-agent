"""Current SQLite admission refuses other revisions without rewriting bytes."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import open_test_http_client, read_test_context_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.instance_actor import committed_rows
from helpers.instance_rows import views
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    scripted_inference,
)
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_root,
)
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreGenerationRejected,
    InstanceWrittenByDevelopmentBuild,
    inspect_instance_store_generation,
)
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.instance.store_layout import instance_resources_root
from perdura.infra.persistence.instance.store_readiness import (
    hold_validated_instance_store,
)
from perdura.infra.persistence.message_log import generation_upgrade, schema
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_on,
)
from perdura.infra.persistence.message_log.generation_materialization import (
    materialize_current_message_log,
)
from perdura.infra.persistence.message_log.generation_upgrade import (
    MESSAGE_LOG_MIGRATION_BASELINE,
    GenerationMigrator,
    build_generation_migrator_chain,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    PERSISTENCE_FORMAT_ID,
    validate_existing_store,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.instance_lock import InstanceLockHolder
from perdura.infra.runtime.process_scratch import ProcessScratch
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import LegacyRuntimeStateDetected
from perdura.primitive.identities import ContextId, LogPosition
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


def _definitions():
    registry = MessageDefinitionRegistry()
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    return definitions


def _write_revisioned_placeholder(path: Path, *, revision: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite_transaction(path) as connection:
        connection.execute("CREATE TABLE legacy_payload (value TEXT)")
        connection.execute("INSERT INTO legacy_payload VALUES ('preserve-me')")
        connection.execute(f"PRAGMA application_id = {PERSISTENCE_FORMAT_ID}")
        connection.execute(f"PRAGMA user_version = {revision}")


def _user_version(path: Path) -> int:
    with sqlite_transaction(path) as connection:
        row = connection.execute("PRAGMA user_version").fetchone()
    if row is None:
        raise AssertionError(f"user_version missing; path={path}")
    return int(row[0])


@pytest.mark.anyio
async def test_fresh_store_is_already_at_the_release_revision(tmp_path: Path) -> None:
    instance_root = tmp_path / "instance"
    store = instance_root / "_instance" / "db" / "domain.db"
    message_log = await SQLiteMessageLog.open(
        store,
        definitions=_definitions(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    await message_log.close()

    report = await inspect_instance_store_generation(instance_root)

    assert report.instance_log_path == store
    validate_existing_store(store)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "revision",
    (MESSAGE_LOG_MIGRATION_BASELINE - 1, CURRENT_MESSAGE_LOG_GENERATION + 1),
)
async def test_a_revision_other_than_the_release_is_refused_without_a_source_write(
    tmp_path: Path,
    revision: int,
) -> None:
    instance_root = tmp_path / "instance"
    store = instance_root / "_instance" / "db" / "domain.db"
    _write_revisioned_placeholder(store, revision=revision)
    before = store.read_bytes()

    with pytest.raises(InstanceStoreGenerationRejected):
        await inspect_instance_store_generation(instance_root)

    assert store.read_bytes() == before
    assert _user_version(store) == revision


@pytest.mark.anyio
@pytest.mark.parametrize("revision", tuple(range(2, CURRENT_MESSAGE_LOG_GENERATION)))
async def test_a_store_a_development_build_left_is_refused_with_how_to_upgrade(
    tmp_path: Path,
    revision: int,
) -> None:
    instance_root = tmp_path / "instance"
    store = instance_root / "_instance" / "db" / "domain.db"
    _write_revisioned_placeholder(store, revision=revision)
    before = store.read_bytes()

    with pytest.raises(InstanceWrittenByDevelopmentBuild) as refused:
        await inspect_instance_store_generation(instance_root)
    with pytest.raises(InstanceWrittenByDevelopmentBuild):
        await run_message_log_generation_upgrades(instance_root, (store,))

    assert "released Perdura version" in str(refused.value)
    assert store.read_bytes() == before
    assert _user_version(store) == revision


pytestmark = [
    pytest.mark.contract_family("runtime.storage"),
    pytest.mark.no_dashboard_release_input,
]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The scripted provider only completes an inference; the test reads back what the real current Host committed. Dynamic inputs are isolated fixture paths.",
)
@pytest.mark.anyio
async def test_frozen_current_context_is_admitted_and_survives_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "instance"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    turn = "Retain this idle Context for restart."
    async with scripted_inference(root, monkeypatch, (turn,)) as inference:
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Retain the current Context conversation shape",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("current-store-restart"),
            )
            assert isinstance(created, Success), created
            owner = ContextId(created.unwrap().context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(owner),
                predicate=lambda state: any(
                    note.text == turn for note in state.code_runs.notes
                ),
                what="the current Host retaining a completed inference",
            )
        assert inference.request_count == 1
    before = {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }
    await inspect_instance_store_generation(root)
    created_context_id = None
    for path in sorted(root.rglob("domain.db")):
        scope = (
            MessageScope.INSTANCE
            if path == root / "_instance/db/domain.db"
            else MessageScope.CONTEXT
        )
        with sqlite3.connect(
            f"file:{path}?mode=ro&immutable=1", uri=True
        ) as connection:
            if scope is MessageScope.INSTANCE:
                stored = InstanceRows.read(
                    SQLiteRows(connection, LogPosition(0)),
                    LogPosition(0),
                    host_timezone=None,
                )
            else:
                materialization = read_current_state_on(
                    connection, path=path, scope=scope
                )
        if scope is MessageScope.INSTANCE:
            resources = stored.resources.records
            registered_ids = {record.resource_id for record in resources}
            assert all(
                package.package_id in registered_ids
                for package in stored.plugins.packages
            )
            content = ContentAddressedResourceStore(instance_resources_root(root))
        else:
            state = assemble_context_state(materialization)
            resources = state.resources.records
            content = ContentAddressedResourceStore(
                context_resources_root(root, state.record.context_id)
            )
            if (
                state.record.instructions
                == "Retain the current Context conversation shape"
            ):
                created_context_id = state.record.context_id
                assert [note.text for note in state.code_runs.notes] == [turn]
                assert not state.code_runs.pending
        assert all(content.verify(record) for record in resources)
    assert created_context_id is not None
    assert {path: (root / path).read_bytes() for path in before} == before

    async with open_test_http_client(root) as client:
        del client
        retained = await read_test_context_state(root, created_context_id)
    assert retained.record.instructions == (
        "Retain the current Context conversation shape"
    )
    assert [note.text for note in retained.code_runs.notes] == [turn]
    assert not retained.code_runs.pending


@pytest.mark.anyio
async def test_runner_applies_a_registered_adjacent_step_and_preserves_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "instance"
    store = root / "_instance/db/domain.db"
    log = await SQLiteMessageLog.open(
        store,
        definitions=_definitions(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    original_state = views(await committed_rows(log))
    await log.close()
    source = CURRENT_MESSAGE_LOG_GENERATION
    target = source + 1

    def upgrade(connection: sqlite3.Connection) -> None:
        connection.execute(f"PRAGMA user_version = {target}")

    chain = build_generation_migrator_chain(
        (
            GenerationMigrator(
                from_generation=source, to_generation=target, upgrade=upgrade
            ),
        ),
        baseline=source,
        current=target,
    )
    _target_structure(monkeypatch, target)
    report = await run_message_log_generation_upgrades(root, (store,), chain=chain)
    assert tuple(
        (item.relative_path, item.from_generation, item.to_generation)
        for item in report.upgrades
    ) == ((store.relative_to(root), source, target),)
    schema.validate_store_at_generation(store, target)
    with sqlite_transaction(store) as connection:
        connection.execute(f"PRAGMA user_version = {source}")
    reopened = await SQLiteMessageLog.open(
        store,
        definitions=_definitions(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    try:
        assert views(await committed_rows(reopened)) == original_state
    finally:
        await reopened.close()


@pytest.mark.anyio
async def test_runner_refuses_unknown_revision_before_upgrading_any_store(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    store = root / "_instance/db/domain.db"
    _write_revisioned_placeholder(store, revision=CURRENT_MESSAGE_LOG_GENERATION + 1)
    before = store.read_bytes()
    with pytest.raises(InstanceStoreGenerationRejected):
        await run_message_log_generation_upgrades(root, (store,))
    assert store.read_bytes() == before


@pytest.mark.anyio
async def test_readiness_upgrades_both_instance_and_context_stores(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "instance"
    context_id = ContextId("fresh-context")
    instance = await SQLiteMessageLog.open(
        root / "_instance/db/domain.db",
        definitions=_definitions(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    await instance.close()
    context = await SQLiteMessageLog.create_exclusive(
        context_store_root(root, context_id) / "domain.db",
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(context_id),
        initial_plan=plan_initial_context_state(
            ContextState(
                record=ContextRecord(
                    context_id=context_id,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    instructions="Fresh store",
                ),
            )
        ),
    )
    await context.close()
    source = CURRENT_MESSAGE_LOG_GENERATION
    target = source + 1

    def upgrade(connection: sqlite3.Connection) -> None:
        connection.execute(f"PRAGMA user_version = {target}")

    step = GenerationMigrator(
        from_generation=source, to_generation=target, upgrade=upgrade
    )
    monkeypatch.setattr(generation_upgrade, "CURRENT_MESSAGE_LOG_GENERATION", target)
    chain = build_generation_migrator_chain((step,), baseline=source, current=target)
    monkeypatch.setattr(
        generation_upgrade,
        "build_generation_migrator_chain",
        lambda *args, **kwargs: chain,
    )
    monkeypatch.setattr(schema, "CURRENT_MESSAGE_LOG_GENERATION", target)
    _target_structure(monkeypatch, target, schema.CURRENT_EXPECTED_TABLES)
    holder = InstanceLockHolder(
        pid=os.getpid(), started_at=0, runtime_id="test-upgrade"
    )
    async with hold_validated_instance_store(
        instance_root=root, holder=holder
    ) as inspection:
        paths = (
            inspection.instance_log_path,
            *(path / "domain.db" for path in inspection.context_roots),
        )
        assert len(paths) == 1 + len(tuple(root.glob("contexts/*/domain.db")))
        assert {_user_version(path) for path in paths} == {target}
        for path in paths:
            schema.validate_store_at_generation(path, target)


@pytest.mark.anyio
async def test_retained_read_upgrades_a_leased_copy_and_keeps_source_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = tmp_path / "instance/_instance/db/domain.db"
    log = await SQLiteMessageLog.open(
        store,
        definitions=_definitions(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    await log.close()
    before = store.read_bytes()
    source = CURRENT_MESSAGE_LOG_GENERATION
    target = source + 1

    def upgrade(connection: sqlite3.Connection) -> None:
        connection.execute(f"PRAGMA user_version = {target}")

    chain = build_generation_migrator_chain(
        (
            GenerationMigrator(
                from_generation=source, to_generation=target, upgrade=upgrade
            ),
        ),
        baseline=source,
        current=target,
    )
    _target_structure(monkeypatch, target)
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    lease = materialize_current_message_log(
        store, scratch=ProcessScratch(scratch_root), chain=chain
    )
    with lease.acquire() as current:
        assert current != store
        schema.validate_store_at_generation(current, target)
        lease.retire()
        assert current.is_file()
    assert current.exists() is False
    assert store.read_bytes() == before
    with pytest.raises(RuntimeError, match="retired"):
        with lease.acquire():
            pass


@pytest.mark.anyio
async def test_runner_never_publishes_an_invalid_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "instance"
    store = root / "_instance/db/domain.db"
    log = await SQLiteMessageLog.open(
        store,
        definitions=_definitions(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    await log.close()
    before = store.read_bytes()
    source = CURRENT_MESSAGE_LOG_GENERATION
    target = source + 1

    def break_structure(connection: sqlite3.Connection) -> None:
        connection.execute("DROP TABLE object_lookup")
        connection.execute(f"PRAGMA user_version = {target}")

    chain = build_generation_migrator_chain(
        (
            GenerationMigrator(
                from_generation=source, to_generation=target, upgrade=break_structure
            ),
        ),
        baseline=source,
        current=target,
    )
    _target_structure(monkeypatch, target)
    with pytest.raises(LegacyRuntimeStateDetected):
        await run_message_log_generation_upgrades(root, (store,), chain=chain)
    assert store.read_bytes() == before
    validate_existing_store(store)


def _target_structure(
    monkeypatch: pytest.MonkeyPatch,
    target: int,
    expected: tuple[str, ...] = schema.ROW_TABLES,
) -> None:
    tables = schema.generation_tables

    def resolve(generation: int) -> tuple[str, ...]:
        if generation == target:
            return expected
        return tables(generation)

    monkeypatch.setattr(schema, "generation_tables", resolve)
