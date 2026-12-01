"""The actual selected model and credential binding, without secret values."""

import json

from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import ServicePermissionObject
from perdura.abi.plugin.provider import ProviderModelMetadata
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.primitive.identities import InstanceId, MessageId
from pydantic import BaseModel, ConfigDict, Field


class SelectedProviderModelMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str = Field(min_length=1)
    definition_message_id: MessageId = Field(min_length=1)
    owner: IMProfileOwner
    configuration: ProviderModelMetadata
    api_key_binding: SecretBindingMetadata | None = None


def selected_model_service_object(
    instance_id: InstanceId, model: SelectedProviderModelMetadata
) -> ServicePermissionObject:
    """Identify the actual native model definition without copying its settings."""
    return ServicePermissionObject(
        instance_id=instance_id,
        owner=model.owner,
        service_identity=json.dumps(
            ("model_configuration", model.model_id), separators=(",", ":")
        ),
        endpoint_identity=f"model-definition:{model.definition_message_id}",
    )
