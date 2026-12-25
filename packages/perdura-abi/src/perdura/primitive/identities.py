"""Opaque cross-layer identities with no runtime owner dependency."""

from __future__ import annotations

import re
from typing import Annotated, NewType

from perdura.primitive.endpoint_identity import require_canonical_endpoint_text
from pydantic import BeforeValidator, Field, StringConstraints

_NonEmptyText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
]
_OpaqueIdentity = Annotated[str, StringConstraints(min_length=1)]
_PositiveVersion = Annotated[int, Field(ge=1)]
_NonNegativePosition = Annotated[int, Field(ge=0)]
_FiniteOccurredAt = Annotated[float, Field(ge=0, allow_inf_nan=False)]
_NonNegativeStepSeq = Annotated[int, Field(ge=0)]


_PLUGIN_NAME_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?$")
_SEMVER_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\."
    r"(0|[1-9][0-9]*)\."
    r"(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


def _canonical_plugin_name(value: object) -> str:
    """Return Agent Plugins identifier text, or raise naming the received value."""

    if not isinstance(value, str):
        raise ValueError(
            "PluginName requires Agent Plugins identifier text; "
            f"received_type={type(value).__qualname__}"
        )
    if not _PLUGIN_NAME_PATTERN.fullmatch(value):
        raise ValueError(
            "PluginName requires 1-64 lowercase alphanumeric characters, dots, "
            "or hyphens with alphanumeric boundaries and no repeated separators; "
            f"received={value!r}"
        )
    if "--" in value or ".." in value:
        raise ValueError(
            f"PluginName forbids repeated hyphen or dot separators; received={value!r}"
        )
    return value


def _canonical_plugin_version(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(
            "PluginVersion requires SemVer text; "
            f"received_type={type(value).__qualname__}"
        )
    if not _SEMVER_PATTERN.fullmatch(value):
        raise ValueError(
            "PluginVersion requires canonical SemVer (major.minor.patch with "
            "optional prerelease and build metadata); "
            f"received={value!r}"
        )
    return value


_CanonicalPluginVersion = Annotated[str, BeforeValidator(_canonical_plugin_version)]
_ContentDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


_CanonicalEndpointId = Annotated[str, BeforeValidator(require_canonical_endpoint_text)]
_CanonicalPluginName = Annotated[str, BeforeValidator(_canonical_plugin_name)]

CommandId = NewType("CommandId", _NonEmptyText)
MessageId = NewType("MessageId", _NonEmptyText)
TaskId = NewType("TaskId", str)
ModelId = NewType("ModelId", str)
LogPosition = NewType("LogPosition", _NonNegativePosition)
InstanceId = NewType("InstanceId", _NonEmptyText)
SecretRevision = NewType("SecretRevision", str)
ContextId = NewType("ContextId", _OpaqueIdentity)
RunId = NewType("RunId", _OpaqueIdentity)
# Read address of an actual native Inference or a retained historical execution.
InferenceAddress = NewType("InferenceAddress", _OpaqueIdentity)
StepId = NewType("StepId", _NonEmptyText)
StepSeq = NewType("StepSeq", _NonNegativeStepSeq)
WorkItemId = NewType("WorkItemId", _NonEmptyText)
ChannelId = NewType("ChannelId", _NonEmptyText)
EndpointId = NewType("EndpointId", _CanonicalEndpointId)
EmailConnectionId = NewType("EmailConnectionId", _NonEmptyText)
DeliveryId = NewType("DeliveryId", _NonEmptyText)
OperationId = NewType("OperationId", _NonEmptyText)
ScheduleId = NewType("ScheduleId", _NonEmptyText)
ResourceId = NewType("ResourceId", _NonEmptyText)
ExportId = NewType("ExportId", _NonEmptyText)
RequestId = NewType("RequestId", _NonEmptyText)
PrincipalId = NewType("PrincipalId", _NonEmptyText)
CapabilityToken = NewType("CapabilityToken", _NonEmptyText)
SecretName = NewType("SecretName", _NonEmptyText)
SecretBindingId = NewType("SecretBindingId", _NonEmptyText)
PluginName = NewType("PluginName", _CanonicalPluginName)
PluginVersion = NewType("PluginVersion", _CanonicalPluginVersion)
PluginContentDigest = NewType("PluginContentDigest", _ContentDigest)
CommandName = NewType("CommandName", _NonEmptyText)
RuntimeComponentId = NewType("RuntimeComponentId", _NonEmptyText)
BackendConnectionId = NewType("BackendConnectionId", _NonEmptyText)
ConfigSectionId = NewType("ConfigSectionId", _NonEmptyText)
DashboardDescriptorId = NewType("DashboardDescriptorId", _NonEmptyText)
HealthCheckId = NewType("HealthCheckId", _NonEmptyText)
TimelineGroupId = NewType("TimelineGroupId", _NonEmptyText)
SchemaVersion = NewType("SchemaVersion", _PositiveVersion)
OccurredAt = NewType("OccurredAt", _FiniteOccurredAt)


def normalized_model_id(value: object) -> ModelId | None:
    """Return the canonical non-empty model identifier, when one is present."""
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized:
        return None
    return ModelId(normalized)


def require_model_id(value: object, *, field_name: str) -> ModelId:
    """Return a required canonical model identifier or reject the boundary value."""
    normalized = normalized_model_id(value)
    if normalized is None:
        raise ValueError(f"{field_name} must be a non-empty model id")
    return normalized


__all__ = [
    "BackendConnectionId",
    "CapabilityToken",
    "ChannelId",
    "CommandId",
    "CommandName",
    "ConfigSectionId",
    "ContextId",
    "DashboardDescriptorId",
    "DeliveryId",
    "EmailConnectionId",
    "EndpointId",
    "ExportId",
    "HealthCheckId",
    "InferenceAddress",
    "InstanceId",
    "LogPosition",
    "MessageId",
    "ModelId",
    "OccurredAt",
    "OperationId",
    "PluginContentDigest",
    "PluginName",
    "PluginVersion",
    "PrincipalId",
    "RequestId",
    "ResourceId",
    "RunId",
    "RuntimeComponentId",
    "ScheduleId",
    "SchemaVersion",
    "SecretName",
    "SecretRevision",
    "StepId",
    "StepSeq",
    "TaskId",
    "TimelineGroupId",
    "WorkItemId",
    "normalized_model_id",
    "require_model_id",
]

SubscriptionId = NewType("SubscriptionId", _NonEmptyText)
