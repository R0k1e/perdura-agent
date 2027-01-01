"""Generic plugin backend-port contracts."""

from __future__ import annotations

from collections.abc import Awaitable
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Protocol, runtime_checkable

from perdura.abi.json import JsonObject
from perdura.abi.plugin.gateway import IMIngressMechanism
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginInstanceKey
from perdura.primitive.identities import (
    CapabilityToken,
    ContextId,
    InferenceAddress,
    MessageId,
    RunId,
)
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    SkipValidation,
    field_validator,
    model_validator,
)

_HOST_BRIDGE_TOKEN_AUTH = "_".join(("host", "bridge", "token"))


class PluginPortScope(StrEnum):
    INSTANCE = "instance"
    CONTEXT = "context"


class PluginPortActivationPolicy(StrEnum):
    REQUIRED = "required"
    SYSTEM = "system"


class PluginPortAuth(StrEnum):
    HOST_BRIDGE_TOKEN = _HOST_BRIDGE_TOKEN_AUTH
    ACCESS = "access"
    INTERNAL = "internal"


def validate_ui_port_references(
    *,
    name: str,
    requires_host_bridge: str,
    requested_ports: tuple[str, ...],
    declared_ports: tuple[PluginPort, ...],
) -> None:
    """Validate the frontend references against one plugin port inventory."""
    declared_names = frozenset(port.name for port in declared_ports)
    bridge_names = frozenset(
        port.name
        for port in declared_ports
        if port.auth_mode is PluginPortAuth.HOST_BRIDGE_TOKEN
    )
    requested_names = frozenset(requested_ports)
    unknown_names = tuple(sorted(requested_names - declared_names))
    missing_names = (
        tuple(sorted(bridge_names - requested_names)) if requires_host_bridge else ()
    )
    if not unknown_names and not missing_names:
        return
    raise ValueError(
        "plugin UI port contract failed "
        f"name={name!r} "
        f"requires_host_bridge={requires_host_bridge!r} "
        f"missing_ui_ports={missing_names!r} unknown_ui_ports={unknown_names!r} "
        f"declared_ports={tuple(sorted(declared_names))!r} "
        f"requested_ports={tuple(sorted(requested_names))!r}; "
        "declare every HOST_BRIDGE_TOKEN port and only declared ports in ui.ports"
    )


class PluginPort(BaseModel):
    """One declared plugin backend port consumed by a frontend or host."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    input_schema_ref: str
    output_schema_ref: str
    auth_mode: PluginPortAuth
    scope: PluginPortScope = PluginPortScope.INSTANCE
    activation_policy: PluginPortActivationPolicy = PluginPortActivationPolicy.REQUIRED
    description: str = ""
    im_ingress_mechanisms: tuple[IMIngressMechanism, ...] = ()
    im_inbound_supported: bool = False
    im_outbound_supported: bool = False
    im_attachment_supported: bool = False
    im_reply_addressable: bool = False

    @field_validator("name", "input_schema_ref", "output_schema_ref", "description")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _validate_port(self) -> PluginPort:
        if not self.name:
            raise ValueError("PluginPort.name must be non-empty")
        if not self.input_schema_ref:
            raise ValueError("PluginPort.input_schema_ref must be non-empty")
        if not self.output_schema_ref:
            raise ValueError("PluginPort.output_schema_ref must be non-empty")
        return self


class PluginPortContext(BaseModel):
    """Typed input with the invoking Context's app data directory, when scoped."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_key: PluginInstanceKey
    port_name: str
    context_id: ContextId | None
    inference_id: InferenceAddress | None = Field(
        validation_alias=AliasChoices("inference_id", "run_id")
    )
    request: JsonObject
    data_dir: Path | None = None

    @model_validator(mode="after")
    def _validate_target(self) -> PluginPortContext:
        _validate_port_target(self.instance_key, self.context_id, self.inference_id)
        return self

    @field_validator("port_name")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Plugin Port request scope fields must be non-empty")
        return normalized

    @property
    def run_id(self) -> RunId | None:
        """v0.1.4 compatibility view; Runs are retired so current hosts pass None unless scoped."""
        return None if self.inference_id is None else RunId(str(self.inference_id))


@runtime_checkable
class PluginPortHandler(Protocol):
    """Execute one Plugin-owned operation without Host mutation authority."""

    def invoke(self, context: PluginPortContext) -> Awaitable[BaseModel]: ...


class PluginPortProvider(BaseModel):
    """One declared port binding to its typed Plugin-owned handler."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    port_name: str
    provider: SkipValidation[PluginPortHandler]
    timeout_ms: int = Field(gt=0)

    @field_validator("port_name")
    @classmethod
    def _validate_port_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("PluginPortProvider.port_name must be non-empty")
        return normalized

    @model_validator(mode="after")
    def _validate_provider(self) -> PluginPortProvider:
        if not isinstance(self.provider, PluginPortHandler):
            raise ValueError(
                "PluginPortProvider.provider must implement typed invoke(context)"
            )
        return self


class PluginPortBinding(BaseModel):
    """Typed HTTP capability binding for one activated plugin instance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    binding_id: CapabilityToken
    instance_key: PluginInstanceKey
    activation_message_id: MessageId
    context_id: ContextId | None
    inference_id: InferenceAddress | None = Field(
        validation_alias=AliasChoices("inference_id", "run_id")
    )

    @model_validator(mode="after")
    def _validate_target(self) -> PluginPortBinding:
        _validate_port_target(self.instance_key, self.context_id, self.inference_id)
        return self

    @field_validator("binding_id")
    @classmethod
    def _validate_binding_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("PluginPortBinding text fields must be non-empty")
        return normalized

    @property
    def run_id(self) -> RunId | None:
        """v0.1.4 compatibility view; Runs are retired so current hosts pass None unless scoped."""
        return None if self.inference_id is None else RunId(str(self.inference_id))

    @classmethod
    def create(
        cls,
        *,
        instance_key: PluginInstanceKey,
        activation_message_id: MessageId,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None = None,
        run_id: RunId | None = None,
    ) -> PluginPortBinding:
        if inference_id is not None and run_id is not None:
            raise ValueError("Pass either inference_id or run_id, not both")
        target_id = (
            inference_id
            if inference_id is not None
            else (None if run_id is None else InferenceAddress(str(run_id)))
        )
        material = ":".join(
            (
                instance_key.registry_key,
                str(activation_message_id),
                "" if context_id is None else str(context_id),
                "" if target_id is None else str(target_id),
            )
        )
        binding_id = CapabilityToken(
            f"plugin-{sha256(material.encode('utf-8')).hexdigest()}"
        )
        return cls(
            binding_id=binding_id,
            instance_key=instance_key,
            activation_message_id=activation_message_id,
            context_id=context_id,
            inference_id=target_id,
        )


def _validate_port_target(
    instance_key: PluginInstanceKey,
    context_id: ContextId | None,
    inference_id: InferenceAddress | None,
) -> None:
    if inference_id is not None and context_id is None:
        raise ValueError("Plugin Inference target requires its Context")
    if instance_key.owner_kind is OwnerScopeKind.CONTEXT and context_id is None:
        raise ValueError("Context Plugin requires an exact Context target")
    if instance_key.owner_kind not in (OwnerScopeKind.INSTANCE, OwnerScopeKind.CONTEXT):
        raise ValueError("Plugin ports require an Instance or Context owner")


__all__ = [
    "PluginPort",
    "PluginPortActivationPolicy",
    "PluginPortAuth",
    "PluginPortBinding",
    "PluginPortContext",
    "PluginPortHandler",
    "PluginPortProvider",
    "PluginPortScope",
    "validate_ui_port_references",
]
