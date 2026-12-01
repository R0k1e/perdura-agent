"""Apply fixture configuration through the actual native Instance writer."""

from perdura.kernel.instance.settings import (
    build_instance_settings_changed_message,
    decide_instance_settings_change,
    reduce_instance_settings_changed,
)
from perdura.kernel.instance.settings_models import (
    ChangeInstanceSettings,
    InstanceSettingsPatch,
    InstanceSettingsState,
)
from perdura.primitive.identities import MessageId, OccurredAt


def published_instance_settings(patch: InstanceSettingsPatch) -> InstanceSettingsState:
    before = InstanceSettingsState()
    command = ChangeInstanceSettings(
        patch=patch,
        message_id=MessageId("published-fixture-settings"),
        occurred_at=OccurredAt(1),
        caused_by=None,
    )
    payload = decide_instance_settings_change(command, before)
    message = build_instance_settings_changed_message(command, payload)
    return reduce_instance_settings_changed(before, payload, message_id=message.meta.id)
