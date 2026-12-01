"""MSGLOG-MIGR-001: the direct fix for the reported incident.

Host startup previously raised `MessageLogDecodeFailed` decoding a stored
`instance.settings_changed` row because `InstanceModelSettings.provider` was
renamed to `protocol` (`5e4bef61a`) with no matching message-log migration
step. This exercises the real public boundary the incident hit -- the
production `build_instance_message_definitions()` registry through
`SQLiteMessageLog`'s actual append/commit/reopen/decode path, not a
unit-level shortcut -- and asserts a freshly created Instance store that has
changed its `instance.settings_changed` model settings at least once opens
and decodes cleanly.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.instance.settings_models import (
    INSTANCE_SETTINGS_CHANGED_NAME,
    InstanceModelSettings,
    InstanceSettingsChanged,
    InstanceSettingsPatch,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)

from packages.perdura.tests.helpers.message_log import commit_messages

_OWNER_ID = ActorStateOwnerId("local")


def _resolver() -> EffectiveMessageDefinitionRegistry:
    """The real production instance Message registry, not a synthetic one."""

    resolver, _installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    return resolver


def _settings_changed_message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("settings-changed-1"),
            name=INSTANCE_SETTINGS_CHANGED_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:instance"),
            ),
            at=OccurredAt(1.0),
        ),
        data=InstanceSettingsChanged(
            patch=InstanceSettingsPatch(
                models=(
                    InstanceModelSettings(
                        model_id="model-1",
                        model_name="Example Model",
                        # The exact field the reported incident's rename
                        # touched (5e4bef61a: provider -> protocol).
                        protocol="anthropic",
                        api_base="https://example.invalid",
                    ),
                )
            )
        ),
    )


@pytest.mark.anyio
async def test_a_fresh_instance_store_with_a_model_settings_change_reopens_cleanly(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "domain.db"
    message = _settings_changed_message()

    writer = await SQLiteMessageLog.open(
        db_path,
        definitions=_resolver(),
        scope=MessageScope.INSTANCE,
        owner_id=_OWNER_ID,
    )
    await commit_messages(
        writer,
        command_id=CommandId("command-settings-changed"),
        command_fingerprint=CommandFingerprint("b" * 64),
        expected_position=LogPosition(0),
        messages=(message,),
    )
    await writer.close()

    # The exact failure mode of the reported incident: opening a store whose
    # history includes a committed instance.settings_changed row must not
    # raise MessageLogDecodeFailed.
    reopened = await SQLiteMessageLog.open(
        db_path,
        definitions=_resolver(),
        scope=MessageScope.INSTANCE,
        owner_id=_OWNER_ID,
    )
    stored = await reopened.get(MessageId("settings-changed-1"))
    await reopened.close()

    assert stored is not None
    position, schema_version, decoded = stored
    assert position == LogPosition(1)
    assert schema_version == SchemaVersion(1)
    assert decoded.data == message.data
    assert isinstance(decoded.data, InstanceSettingsChanged)
    assert decoded.data.patch.models is not None
    assert decoded.data.patch.models[0].protocol == "anthropic"
