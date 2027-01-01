from __future__ import annotations

import pytest
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginInstanceKey
from perdura.abi.plugin.port import (
    PluginPortBinding,
    PluginPortContext,
    PluginPortProvider,
)
from perdura.primitive.identities import ContextId, InferenceAddress, MessageId
from pydantic import BaseModel, ConfigDict, ValidationError


class _Request(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: str


class _Result(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: str


class _Provider:
    async def invoke(self, context: PluginPortContext) -> BaseModel:
        request = _Request.model_validate(context.request)
        return _Result(value=request.value)


def _context_data() -> dict[str, object]:
    return {
        "instance_key": PluginInstanceKey(
            name="weather",
            plugin_version="1.0.0",
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id="research",
        ),
        "port_name": "weather.query",
        "context_id": "research",
        "run_id": "run-1",
        "request": {"value": "today"},
    }


def test_port_context_exposes_no_host_mutation_capability() -> None:
    context = PluginPortContext.model_validate(_context_data())

    assert context.inference_id == InferenceAddress("run-1")
    assert context.model_dump()["inference_id"] == "run-1"
    assert "run_id" not in context.model_dump()
    assert context.request == {"value": "today"}
    assert not hasattr(context, "kernel")
    assert not hasattr(context, "actor")
    assert not hasattr(context, "message_log")
    assert not hasattr(context, "checkpoint_dir")
    assert not hasattr(context, "submit")
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PluginPortContext.model_validate({**_context_data(), "ui_id": "weather"})
    with pytest.raises(ValidationError):
        PluginPortContext.model_validate(
            {**_context_data(), "kernel": object(), "checkpoint_dir": "/tmp/job"}
        )


def test_port_provider_requires_one_typed_invoke_protocol() -> None:
    provider = PluginPortProvider(
        port_name="weather.lookup",
        provider=_Provider(),
        timeout_ms=100,
    )

    assert isinstance(provider.provider, _Provider)
    with pytest.raises(ValidationError, match="invoke"):
        PluginPortProvider(
            port_name="weather.lookup",
            provider=object(),
            timeout_ms=100,
        )


def test_port_binding_fixes_native_target_and_activation_identity() -> None:
    key = PluginInstanceKey(
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="research",
        name="weather",
        plugin_version="1.0.0",
    )
    binding = PluginPortBinding.create(
        instance_key=key,
        activation_message_id=MessageId("bound"),
        context_id=ContextId("research"),
        inference_id=InferenceAddress("run-1"),
    )
    assert binding.context_id == ContextId("research")
    assert binding.inference_id == InferenceAddress("run-1")
    old_binding = binding.model_dump()
    old_binding["run_id"] = old_binding.pop("inference_id")
    assert PluginPortBinding.model_validate(old_binding) == binding
    assert "run_id" not in binding.model_dump()
    other = PluginPortBinding.create(
        instance_key=key,
        activation_message_id=MessageId("bound-again"),
        context_id=ContextId("research"),
        inference_id=InferenceAddress("run-1"),
    )
    assert binding.binding_id != other.binding_id
    with pytest.raises(ValueError, match="Context"):
        PluginPortBinding.create(
            instance_key=key,
            activation_message_id=MessageId("bound"),
            context_id=None,
            inference_id=InferenceAddress("run-1"),
        )


def test_instance_port_context_has_no_fabricated_work_identity() -> None:
    context = PluginPortContext(
        instance_key=PluginInstanceKey(
            owner_kind=OwnerScopeKind.INSTANCE,
            owner_id="instance",
            name="settings",
            plugin_version="1.0.0",
        ),
        context_id=None,
        inference_id=None,
        port_name="settings.read",
        request={},
    )
    assert context.context_id is None
    assert context.inference_id is None
