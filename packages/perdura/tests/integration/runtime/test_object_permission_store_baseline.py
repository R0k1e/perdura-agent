"""Current typed File sources and source evidence survive native persistence."""

import json
import shutil
import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.context_store import ContextStore
from helpers.instance_actor import committed_rows, open_instance_log
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionStatus,
    FileEventSource,
    TimerAtSource,
)
from perdura.abi.plugin.permission import PermissionLevel, PermissionRuleLifetime
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    read_store_generation,
    validate_existing_store,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    event_action_id,
)
from perdura.kernel.context.events.registration import cancelled_commands_program
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.generation.capture_current_message_log_fixture import (
    CONTEXT_ID,
    FILE_SUBSCRIPTION,
    TIMER_SUBSCRIPTION,
    capture_fixture,
    current_definitions,
    stored_rows,
    write_current_fixture,
)

REPOSITORY = Path(__file__).resolve().parents[5]
PERSISTED_FIXTURES = Path(__file__).parents[2] / "fixtures/persisted"
MESSAGE_LOG_FIXTURE = PERSISTED_FIXTURES / "message_log_generation_1"


def _subscriptions(rows) -> dict[str, EventSubscriptionRecord]:
    return {
        str(record.subscription.subscription_id): record
        for record in rows["subscription"]
    }


def _function(rows, record: EventSubscriptionRecord) -> EventFunctionAction:
    """The function a subscription names, from the row that holds it."""

    (action,) = (
        action
        for action in rows["event_action"]
        if event_action_id(action) == record.subscription.action
    )
    return action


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
        owner_id=LogOwnerId(CONTEXT_ID),
        existing_only=True,
    )
    try:
        restored = await stored_rows(log)
        (context,) = restored["context"]
        assert context.context_id == CONTEXT_ID
        assert "work_item" not in restored
        subscriptions = _subscriptions(restored)
        assert isinstance(
            subscriptions[FILE_SUBSCRIPTION].subscription.source,
            FileEventSource,
        )
        assert isinstance(
            subscriptions[TIMER_SUBSCRIPTION].subscription.source,
            TimerAtSource,
        )
        # Their retained message actions still hand the model a text.
        for subscription_id in (FILE_SUBSCRIPTION, TIMER_SUBSCRIPTION):
            record = subscriptions[subscription_id]
            assert "raise NeedsDecision(" in _function(restored, record).code
            assert record.status is EventSubscriptionStatus.ACTIVE
    finally:
        await log.close()


@pytest.mark.anyio
async def test_a_retained_command_still_runs_and_a_retained_program_is_cancelled(
    tmp_path,
):
    root = tmp_path / "checkpoint"
    shutil.copytree(MESSAGE_LOG_FIXTURE, root)
    context_path = context_store_root(root / "instance", CONTEXT_ID) / "domain.db"
    instance_path = root / "instance" / "_instance" / "db" / "domain.db"
    _set_retained_action(
        context_path,
        TIMER_SUBSCRIPTION,
        {"kind": "spawn", "call": {"command": ["date"]}},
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
        owner_id=LogOwnerId(CONTEXT_ID),
        existing_only=True,
    )
    try:
        restored = await stored_rows(log)
        named = await ContextStore(log, ContextId(CONTEXT_ID)).read(
            cancelled_commands_program
        )
    finally:
        await log.close()
    subscriptions = _subscriptions(restored)
    timer = subscriptions[TIMER_SUBSCRIPTION]
    assert timer.status is EventSubscriptionStatus.ACTIVE
    assert "shell.spawn(['date']" in _function(restored, timer).code
    assert subscriptions[FILE_SUBSCRIPTION].status is EventSubscriptionStatus.CANCELLED
    assert named is not None
    subscription_ids, program = named
    assert subscription_ids == (FILE_SUBSCRIPTION,)
    assert "print(1)" in program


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
        owner_id=LogOwnerId(CONTEXT_ID),
        existing_only=True,
    )
    try:
        restored = await stored_rows(log)
        assert restored == captured.rows
    finally:
        await log.close()
    subscriptions = _subscriptions(restored)
    file = subscriptions[FILE_SUBSCRIPTION].subscription
    timer = subscriptions[TIMER_SUBSCRIPTION].subscription
    assert isinstance(file.source, FileEventSource)
    assert file.filesystem_source is not None
    assert file.filesystem_source.identity.namespace is FilesystemNamespace.TASK
    assert file.filesystem_source.identity.owner_context_id == CONTEXT_ID
    assert file.filesystem_source.identity.path == "/workspace/watched"
    assert file.filesystem_source.requested_identity == file.filesystem_source.identity
    assert "inference" not in restored
    assert "code_run" not in restored
    assert file.registered_by_run_id is None
    assert isinstance(timer.source, TimerAtSource)
    assert timer.filesystem_source is None
    [rule] = restored["permission_rule"]
    assert rule.object.identity == file.filesystem_source.identity
    assert rule.level is PermissionLevel.READ
    assert rule.lifetime is PermissionRuleLifetime.CONTINUING
    assert rule.owner_context_id == CONTEXT_ID
    assert not any(
        str(tmp_path) in row.model_dump_json()
        for held in restored.values()
        for row in held
    )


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


async def _upgrade_and_open(
    instance_root: Path, *, instance_path: Path, context_path: Path
) -> None:
    await run_message_log_generation_upgrades(
        instance_root, (instance_path, context_path)
    )
    instance_log = await open_instance_log(instance_path)
    try:
        await committed_rows(instance_log)
    finally:
        await instance_log.close()
    log = await SQLiteMessageLog.open(
        context_path,
        definitions=current_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(CONTEXT_ID),
        existing_only=True,
    )
    try:
        assert "context" in await stored_rows(log)
    finally:
        await log.close()


@pytest.mark.anyio
async def test_a_store_captured_at_the_current_revision_opens_through_the_chain(
    tmp_path: Path,
) -> None:
    captured = await write_current_fixture(tmp_path / "capture")
    instance_root = tmp_path / "capture" / "instance"

    await _upgrade_and_open(
        instance_root,
        instance_path=captured.instance_path,
        context_path=captured.context_path,
    )


@pytest.mark.anyio
async def test_retained_stores_open_through_the_default_chain(tmp_path: Path) -> None:
    root = tmp_path / "copy"
    shutil.copytree(MESSAGE_LOG_FIXTURE, root)
    instance_root = root / "instance"

    await _upgrade_and_open(
        instance_root,
        instance_path=instance_message_log_path(instance_root),
        context_path=context_store_root(instance_root, CONTEXT_ID) / "domain.db",
    )


pytestmark = pytest.mark.no_dashboard_release_input
