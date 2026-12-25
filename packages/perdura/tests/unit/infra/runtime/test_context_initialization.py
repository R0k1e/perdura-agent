"""Personal Context provisioning stores identity and exact builtin bindings."""

from functools import partial

import pytest
from helpers.instance_rows import instance_rows, with_views
from helpers.published_model import published_model
from perdura.abi.plugin.ownership import PluginBinding
from perdura.infra.runtime.context_initialization import (
    personal_context_intent,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
)
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.instance.setup import InstanceSetupState
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from perdura.primitive.setup_phase import SetupPhase


def configured_state() -> InstanceRows:
    model = published_model(model_id="chosen", model_name="model", provider="openai")
    return instance_rows(
        settings=model.settings.model_copy(update={"default_model_id": "chosen"}),
        setup=InstanceSetupState(phase=SetupPhase.COMPLETE),
    )


def test_seed_keeps_instance_defaults_out_of_context_and_reuses_existing_intent() -> (
    None
):
    state = configured_state()
    intent = personal_context_intent(
        state=state,
        context_id=ContextId("root"),
        operation_id=OperationId("create"),
        builtin_packages=frozenset(),
    )
    assert intent.initial_responsible.driver.model_id is None
    assert intent.initial_declarations.settings.model_dump(exclude_none=True) == {}
    changed = with_views(
        state,
        contexts=ContextDirectory(
            personal_context_id=intent.context_id,
            entries=(
                ContextDirectoryEntry(
                    intent=intent, provisioning_message_id=MessageId("provision")
                ),
            ),
        ),
        setup=InstanceSetupState(),
    )
    recovered = personal_context_intent(
        state=changed,
        context_id=ContextId("other"),
        operation_id=OperationId("other"),
        builtin_packages=frozenset(),
    )
    assert recovered is intent


def test_unfinished_setup_provisions_without_declaring_a_model_or_completing_setup() -> (
    None
):
    state = with_views(configured_state(), setup=InstanceSetupState())
    intent = personal_context_intent(
        state=state,
        context_id=ContextId("root"),
        operation_id=OperationId("create"),
        builtin_packages=frozenset(),
    )
    assert intent.initial_responsible.driver.model_id is None
    assert intent.initial_declarations.settings.default_model_id is None
    assert state.setup.phase is SetupPhase.NOT_STARTED


def test_seed_refuses_builtin_identity_without_exact_reconciled_binding() -> None:
    with pytest.raises(ValueError):
        personal_context_intent(
            state=configured_state(),
            context_id=ContextId("root"),
            operation_id=OperationId("create"),
            builtin_packages=frozenset(
                {
                    (
                        PluginName("tool-context"),
                        PluginVersion("1.0.0"),
                        PluginContentDigest("0" * 64),
                    )
                }
            ),
        )


@pytest.mark.parametrize("mismatch", [None, "version", "digest"])
def test_seed_uses_exact_builtin_binding_without_external_catalog_admission(
    mismatch: str | None,
) -> None:
    name = PluginName("tool-context")
    version = PluginVersion("1.0.0")
    digest = PluginContentDigest("0" * 64)
    binding = PluginBinding(
        name=name,
        version=PluginVersion("2.0.0") if mismatch == "version" else version,
        content_digest=PluginContentDigest("1" * 64)
        if mismatch == "digest"
        else digest,
        binding_message_id=MessageId("bound-builtin"),
    )
    state = with_views(
        configured_state(), plugins=InstancePluginState(bindings=(binding,))
    )
    assert state.plugins.packages == ()
    provision = partial(
        personal_context_intent,
        state=state,
        context_id=ContextId("root"),
        operation_id=OperationId("create"),
        builtin_packages=frozenset({(name, version, digest)}),
    )
    if mismatch is not None:
        with pytest.raises(ValueError):
            provision()
        return
    intent = provision()
    (pin,) = intent.initial_declarations.plugin_bindings
    assert (pin.name, pin.version, pin.content_digest) == (name, version, digest)
    assert pin.binding_message_id != binding.binding_message_id
