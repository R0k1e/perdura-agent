"""Publish fixture model definitions through the native settings Command."""

from dataclasses import dataclass

from perdura.abi.notice.message import Message
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.kernel.instance.settings_models import (
    ChangeInstanceSettings,
    InstanceModelSettings,
    InstanceSettingsPatch,
    InstanceSettingsState,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import CommandId, OccurredAt

from helpers.instance_rows import instance_rows, run_command


@dataclass(frozen=True)
class PublishedModel:
    message: Message
    settings: InstanceSettingsState
    selected: SelectedProviderModelMetadata


def published_model(*, model_id: str, model_name: str, provider: str) -> PublishedModel:
    command_id = CommandId(f"fixture-model-definition:{model_id}:{provider}")
    before = InstanceSettingsState()
    change = ChangeInstanceSettings(
        patch=InstanceSettingsPatch(
            models=(
                InstanceModelSettings(
                    model_id=model_id,
                    model_name=model_name,
                    protocol=provider,
                ),
            )
        ),
        message_id=derive_message_id(command_id, 0),
        occurred_at=OccurredAt(1),
        caused_by=None,
    )
    rows, (message,) = run_command(instance_rows(settings=before), change)
    after = rows.settings
    selected = selected_provider_model_metadata(after, model_id)
    if selected is None:
        raise AssertionError("The native model definition was not published")
    assert selected.definition_message_id == message.meta.id
    return PublishedModel(message, after, selected)
