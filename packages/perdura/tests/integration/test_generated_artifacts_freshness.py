"""The shipped SDK preserves canonical enum identity and wire values."""

from enum import Enum
from typing import Literal, get_args, get_origin

import pytest
from perdura.abi.plugin.events import FileEventSource
from perdura.abi.plugin.interaction_protocol import (
    CollectSecretRequest,
    InteractionIntent,
    SecretField,
)
from perdura.sdk import OwnerScopeKind as SdkOwnerScopeKind
from perdura.sdk._generated import models as sdk_models
from pydantic import BaseModel, ValidationError


@pytest.mark.parametrize(
    "source",
    (
        FileEventSource(paths=("watched.txt",)),
        CollectSecretRequest(
            intent=InteractionIntent.COLLECT_SECRET,
            title="Credential",
            body="Provide a credential",
            fields=(SecretField(key="token", label="Token"),),
        ),
    ),
)
def test_sdk_preserves_canonical_literal_enum_identity_and_wire_values(
    source: BaseModel,
) -> None:
    sdk_model = getattr(sdk_models, type(source).__name__)
    wire = source.model_dump(mode="json")
    projected = sdk_model.model_validate(wire)
    assert projected.model_dump(mode="json") == wire
    if isinstance(source, CollectSecretRequest):
        assert projected.proposed_scope is SdkOwnerScopeKind.CONTEXT
    for name, field in type(source).model_fields.items():
        if get_origin(field.annotation) is not Literal:
            continue
        (source_member,) = get_args(field.annotation)
        assert isinstance(source_member, Enum)
        (sdk_member,) = get_args(sdk_model.model_fields[name].annotation)
        sdk_enum = getattr(sdk_models, type(source_member).__name__)
        assert sdk_member is sdk_enum[source_member.name]
        assert sdk_member.value == source_member.value
        assert getattr(projected, name) is sdk_member
        invalid_wire = {**wire, name: "invalid-contract-value"}
        with pytest.raises(ValidationError):
            sdk_model.model_validate(invalid_wire)


pytestmark = pytest.mark.contract_family("public.api")
