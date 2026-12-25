"""Current typed File sources and source evidence survive native persistence."""

import json
import shutil
import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.events import (
    EventSubscriptionStatus,
    FileEventSource,
    TimerAtSource,
)
from perdura.abi.plugin.permission import PermissionLevel, PermissionRuleLifetime
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.generation_upgrade import (
    default_generation_migrator_chain,
)
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    read_store_generation,
    readonly_uri,
    validate_existing_store,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.context.events.registration import cancelled_commands_program
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId

from tools.perdura_development.scripts.generation.capture_current_message_log_fixture import (
    CONTEXT_ID,
    FILE_SUBSCRIPTION,
    TIMER_SUBSCRIPTION,
    capture_fixture,
    current_definitions,
    write_current_fixture,
)

REPOSITORY = Path(__file__).resolve().parents[5]
PERSISTED_FIXTURES = Path(__file__).parents[2] / "fixtures/persisted"
MESSAGE_LOG_FIXTURE = PERSISTED_FIXTURES / "message_log_generation_1"


@pytest.mark.anyio
async def test_retained_checkpoint_reopens_with_current_typed_state(tmp_path):
    root = tmp_path / "checkpoint"
    shutil.copytree(MESSAGE_LOG_FIXTURE, root)
    context_path = context_store_root(root / "instance", CONTEXT_ID) / "domain.db"
    instance_path = root / "instance" / "_instance" / "db" / "domain.db"
    assert read_store_generation(context_path) == 1
    await run_message_log_generation_upgrades(
        root / "instance", (instance_path, context_path)
    )
    assert read_store_generation(context_path) == CURRENT_MESSAGE_LOG_GENERATION
    log = await SQLiteMessageLog.open(
        context_path,
        definitions=current_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(CONTEXT_ID),
        existing_only=True,
    )
    try:
        restored = assemble_context_state(await log.read_complete_state())
        assert restored.record.context_id == CONTEXT_ID
        assert restored.work.items == ()
        assert isinstance(
            restored.events.require(FILE_SUBSCRIPTION).subscription.source,
            FileEventSource,
        )
        assert isinstance(
            restored.events.require(TIMER_SUBSCRIPTION).subscription.source,
            TimerAtSource,
        )
        # Their retained message actions still hand the model a text.
        for subscription_id in (FILE_SUBSCRIPTION, TIMER_SUBSCRIPTION):
            record = restored.events.require(subscription_id)
            assert record.subscription.action is not None
            assert "raise NeedsDecision(" in record.subscription.action.code
            assert record.status is EventSubscriptionStatus.ACTIVE
    finally:
        await log.close()


@pytest.mark.anyio
async def test_retained_spawn_and_program_actions_reopen_cancelled(tmp_path):
    root = tmp_path / "checkpoint"
    shutil.copytree(MESSAGE_LOG_FIXTURE, root)
    context_path = context_store_root(root / "instance", CONTEXT_ID) / "domain.db"
    instance_path = root / "instance" / "_instance" / "db" / "domain.db"
    _set_retained_action(
        context_path,
        TIMER_SUBSCRIPTION,
        {"kind": "spawn", "call": {"command": "date"}},
    )
    _set_retained_action(
        context_path,
        FILE_SUBSCRIPTION,
        {"kind": "code", "name": "on_change", "program": "print(1)"},
    )
    await run_message_log_generation_upgrades(
        root / "instance", (instance_path, context_path)
    )
    log = await SQLiteMessageLog.open(
        context_path,
        definitions=current_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(CONTEXT_ID),
        existing_only=True,
    )
    try:
        restored = assemble_context_state(await log.read_complete_state())
    finally:
        await log.close()
    for subscription_id in (FILE_SUBSCRIPTION, TIMER_SUBSCRIPTION):
        record = restored.events.require(subscription_id)
        assert record.status is EventSubscriptionStatus.CANCELLED
    named = cancelled_commands_program(restored.events)
    assert named is not None
    subscription_ids, program = named
    assert set(subscription_ids) == {FILE_SUBSCRIPTION, TIMER_SUBSCRIPTION}
    assert "print(1)" in program


@pytest.mark.anyio
async def test_a_packed_revision_three_store_retires_its_program_action(tmp_path):
    root = tmp_path / "checkpoint"
    shutil.copytree(MESSAGE_LOG_FIXTURE, root)
    context_path = context_store_root(root / "instance", CONTEXT_ID) / "domain.db"
    instance_path = root / "instance" / "_instance" / "db" / "domain.db"
    # A program long enough that revision 3 stores its subscription packed.
    _set_retained_action(
        context_path,
        FILE_SUBSCRIPTION,
        {"kind": "code", "name": "on_change", "program": "print(1)\n" * 200},
    )
    # Bring both stores to revision 3 with the registered steps before it, as
    # a build at revision 3 would have left them.
    for database in (instance_path, context_path):
        for step in default_generation_migrator_chain().steps:
            if step.to_generation <= 3:
                connection = sqlite3.connect(database)
                try:
                    step.upgrade(connection, database)
                    connection.commit()
                finally:
                    connection.close()
    assert read_store_generation(context_path) == 3
    with sqlite3.connect(context_path) as connection:
        (stored,) = connection.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'context.event_subscription' AND record_key = ?",
            (FILE_SUBSCRIPTION,),
        ).fetchone()
    connection.close()
    assert isinstance(stored, bytes)
    assert json.loads(unpack_record_payload(stored))["subscription"]["action"]

    await run_message_log_generation_upgrades(
        root / "instance", (instance_path, context_path)
    )

    assert read_store_generation(context_path) == CURRENT_MESSAGE_LOG_GENERATION
    with sqlite3.connect(context_path) as connection:
        (stored, digest) = connection.execute(
            "SELECT payload_json, payload_sha256 FROM actor_state_record "
            "WHERE partition = 'context.subscription' AND record_key = ?",
            (f"subscription\0{FILE_SUBSCRIPTION}",),
        ).fetchone()
    connection.close()
    text = unpack_record_payload(stored)
    assert sha256(text.encode("utf-8")).hexdigest() == digest
    log = await SQLiteMessageLog.open(
        context_path,
        definitions=current_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(CONTEXT_ID),
        existing_only=True,
    )
    try:
        restored = assemble_context_state(await log.read_complete_state())
    finally:
        await log.close()
    record = restored.events.require(FILE_SUBSCRIPTION)
    assert record.subscription.action is not None
    assert record.subscription.action.code.count("print(1)") == 200
    assert record.status is EventSubscriptionStatus.CANCELLED


def _set_retained_action(path: Path, subscription_id: str, action: dict) -> None:
    """Give a retained subscription an action shape an older build wrote."""

    with sqlite3.connect(path) as connection:
        (payload_json,) = connection.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'context.event_subscription' AND record_key = ?",
            (subscription_id,),
        ).fetchone()
        record = json.loads(payload_json)
        record["subscription"]["action"] = action
        payload = json.dumps(record, sort_keys=True, separators=(",", ":"))
        connection.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
            "WHERE partition = 'context.event_subscription' AND record_key = ?",
            (payload, sha256(payload.encode()).hexdigest(), subscription_id),
        )
    connection.close()


@pytest.mark.anyio
async def test_current_writer_roundtrip_and_reopen_keep_file_timer_and_actual_canonical_rules(
    tmp_path,
):
    captured = await write_current_fixture(tmp_path / "capture")
    assert captured.generation == CURRENT_MESSAGE_LOG_GENERATION
    assert (
        validate_existing_store(captured.context_path) == CURRENT_MESSAGE_LOG_GENERATION
    )
    assert (
        validate_existing_store(captured.instance_path)
        == CURRENT_MESSAGE_LOG_GENERATION
    )
    log = await SQLiteMessageLog.open(
        captured.context_path,
        definitions=current_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(CONTEXT_ID),
        existing_only=True,
    )
    try:
        restored = assemble_context_state(await log.read_complete_state())
        assert restored == captured.state
    finally:
        await log.close()
    file = restored.events.require(FILE_SUBSCRIPTION).subscription
    timer = restored.events.require(TIMER_SUBSCRIPTION).subscription
    assert isinstance(file.source, FileEventSource)
    assert file.filesystem_source is not None
    assert file.filesystem_source.identity.namespace is FilesystemNamespace.TASK
    assert file.filesystem_source.identity.owner_context_id == CONTEXT_ID
    assert file.filesystem_source.identity.path == "/workspace/watched"
    assert file.filesystem_source.requested_identity == file.filesystem_source.identity
    assert file.registered_by_run_id in {run.invocation.run_id for run in restored.runs}
    assert isinstance(timer.source, TimerAtSource)
    assert timer.filesystem_source is None
    [rule] = restored.record.declarations.permissions.rules
    assert rule.object.identity == file.filesystem_source.identity
    assert rule.level is PermissionLevel.READ
    assert rule.lifetime is PermissionRuleLifetime.CONTINUING
    assert rule.owner_context_id == CONTEXT_ID
    assert str(tmp_path) not in restored.model_dump_json()


@pytest.mark.anyio
async def test_preview_uses_real_source_digest_without_claiming_a_producer_commit(
    tmp_path,
):
    output = tmp_path / "preview"
    captured = await capture_fixture(output, repository=REPOSITORY, preview=True)
    preview = json.loads((output / "preview.json").read_text(encoding="utf-8"))
    assert preview["status"] == "preview"
    assert preview["generation"] == CURRENT_MESSAGE_LOG_GENERATION
    assert "producer_commit" not in preview
    assert not (output / "provenance.json").exists()
    assert captured.context_path.is_file()
    for artifact in preview["artifacts"]:
        assert (
            sha256((output / artifact["path"]).read_bytes()).hexdigest()
            == artifact["sha256"]
        )


@pytest.mark.anyio
async def test_formal_capture_refuses_unverified_source_commit_before_writing_anything(
    tmp_path,
):
    output = tmp_path / "unverified"
    with pytest.raises(ValueError):
        await capture_fixture(output, repository=REPOSITORY, producer_commit="0" * 40)
    assert not output.exists()


async def _upgrade_and_open(instance_root: Path, stores: tuple[Path, ...]) -> None:
    assert stores
    await run_message_log_generation_upgrades(instance_root, stores)
    for store in stores:
        with sqlite3.connect(readonly_uri(store), uri=True) as connection:
            scope, owner = connection.execute(
                "SELECT scope, owner_id FROM actor_state_root"
            ).fetchone()
        log = await SQLiteMessageLog.open(
            store,
            definitions=current_definitions(),
            scope=MessageScope(scope),
            owner_id=ActorStateOwnerId(owner),
            existing_only=True,
        )
        try:
            state = await log.read_complete_state()
            if MessageScope(scope) is MessageScope.CONTEXT:
                assemble_context_state(state)
        finally:
            await log.close()


@pytest.mark.anyio
async def test_a_store_captured_at_the_current_revision_opens_through_the_chain(
    tmp_path: Path,
) -> None:
    captured = await write_current_fixture(tmp_path / "capture")
    instance_root = tmp_path / "capture" / "instance"

    await _upgrade_and_open(
        instance_root, (captured.instance_path, captured.context_path)
    )


@pytest.mark.anyio
async def test_retained_stores_open_through_the_default_chain(tmp_path: Path) -> None:
    root = tmp_path / "copy"
    shutil.copytree(MESSAGE_LOG_FIXTURE, root)
    instance_root = root / "instance"
    stores = tuple(sorted(instance_root.rglob("domain.db")))
    assert len(stores) == 2

    await _upgrade_and_open(instance_root, stores)


pytestmark = [
    pytest.mark.contract_family("runtime.storage"),
    pytest.mark.no_dashboard_release_input,
]
