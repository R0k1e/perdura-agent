"""Apply fixture configuration through the actual native Instance Command."""

from perdura.kernel.instance.settings_models import (
    ChangeInstanceSettings,
    InstanceSettingsPatch,
    InstanceSettingsState,
)
from perdura.primitive.identities import MessageId, OccurredAt

from helpers.instance_rows import after_commands, instance_rows


def published_instance_settings(patch: InstanceSettingsPatch) -> InstanceSettingsState:
    before = InstanceSettingsState()
    command = ChangeInstanceSettings(
        patch=patch,
        message_id=MessageId("published-fixture-settings"),
        occurred_at=OccurredAt(1),
        caused_by=None,
    )
    return after_commands(instance_rows(settings=before), command).settings
