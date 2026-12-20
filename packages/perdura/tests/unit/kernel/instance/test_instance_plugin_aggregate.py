from __future__ import annotations

import pytest
from perdura.abi.plugin.manifest import PluginDependency, PluginManifest
from perdura.abi.plugin.resource import (
    MediaType,
    ResourceDigest,
)
from perdura.kernel.instance.plugin_commands import (
    AdmitInstancePlugin,
    BindInstancePlugin,
    ConfigureInstancePlugin,
    RemoveInstancePlugin,
    SelectInstancePlugin,
    UnbindInstancePlugin,
    decide_admit_instance_plugin,
    decide_bind_instance_plugin,
    decide_configure_instance_plugin,
    decide_remove_instance_plugin,
    decide_select_instance_plugin,
    decide_unbind_instance_plugin,
)
from perdura.kernel.instance.plugin_messages import (
    RetainedPluginConfiguration,
    reduce_instance_plugin_message,
)
from perdura.kernel.instance.plugins import (
    InstancePluginSelectionSlot,
    InstancePluginState,
    validate_plugin_namespace_segment,
)
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
)


def _manifest(
    name: str = "memory",
    version: str = "1.0.0",
    dependencies: tuple[PluginDependency, ...] = (),
) -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": PluginName(name),
            "version": PluginVersion(version),
            "description": f"{name} plugin.",
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "plugin_dependencies": dependencies,
                }
            },
        }
    )


def _admit(
    state: InstancePluginState,
    *,
    name: str = "memory",
    version: str = "1.0.0",
    digest: str = "a",
    dependencies: tuple[PluginDependency, ...] = (),
    admitted_for: ContextId | None = None,
) -> InstancePluginState:
    resource_digest = ResourceDigest(digest * 64)
    command = AdmitInstancePlugin(
        name=PluginName(name),
        version=PluginVersion(version),
        content_digest=PluginContentDigest(digest * 64),
        package=ResourceRecord(
            resource_id=ResourceId(f"package-{name}-{version}"),
            digest=resource_digest,
            size=ByteCount(1),
            media_type=MediaType("application/zip"),
            locator=canonical_resource_locator(resource_digest),
        ),
        manifest=_manifest(name, version, dependencies),
        message_id=MessageId(f"admitted-{name}-{version}"),
        resource_message_id=MessageId(f"resource-{name}-{version}"),
        occurred_at=OccurredAt(1.0),
        admitted_for=admitted_for,
    )
    message = decide_admit_instance_plugin(
        command, state, package_integrity_verified=True
    )[1]
    return reduce_instance_plugin_message(state, message)


def test_admitted_for_records_context_scoped_catalog_ownership() -> None:
    context_id = ContextId("context-1")
    state = _admit(InstancePluginState(), admitted_for=context_id)
    package = state.package(PluginName("memory"), PluginVersion("1.0.0"))

    assert package is not None
    assert package.admitted_for == context_id


def test_admitted_for_none_is_instance_wide() -> None:
    state = _admit(InstancePluginState(), admitted_for=None)
    package = state.package(PluginName("memory"), PluginVersion("1.0.0"))

    assert package is not None
    assert package.admitted_for is None


def test_plugin_namespace_segment_accepts_canonical_hyphenated_plugin_names() -> None:
    validate_plugin_namespace_segment(PluginName("claude-code-provider"))

    with pytest.raises(ValueError, match="namespace segment"):
        validate_plugin_namespace_segment(PluginName("provider.name"))


def test_catalog_admission_is_idempotent_and_exact_versions_are_immutable() -> None:
    state = _admit(InstancePluginState())
    package = state.package(PluginName("memory"), PluginVersion("1.0.0"))

    assert package is not None
    command = AdmitInstancePlugin(
        name=package.name,
        version=package.version,
        content_digest=package.content_digest,
        package=ResourceRecord(
            resource_id=package.package_id,
            digest=ResourceDigest("a" * 64),
            size=ByteCount(1),
            media_type=MediaType("application/zip"),
            locator=canonical_resource_locator(ResourceDigest("a" * 64)),
        ),
        manifest=package.manifest,
        message_id=MessageId("duplicate-admission"),
        resource_message_id=MessageId("duplicate-resource"),
        occurred_at=OccurredAt(2.0),
        admitted_for=None,
    )
    assert (
        decide_admit_instance_plugin(command, state, package_integrity_verified=True)
        == ()
    )
    with pytest.raises(ValueError, match="immutable version conflict"):
        decide_admit_instance_plugin(
            command.model_copy(
                update={"content_digest": PluginContentDigest("b" * 64)}
            ),
            state,
            package_integrity_verified=True,
        )


def test_binding_pins_exact_bytes_and_configuration_uses_same_digest() -> None:
    admitted = _admit(InstancePluginState())
    bind = BindInstancePlugin(
        name=PluginName("memory"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        message_id=MessageId("bound-memory"),
        occurred_at=OccurredAt(2.0),
    )
    bound = reduce_instance_plugin_message(
        admitted, decide_bind_instance_plugin(bind, admitted)[0]
    )
    configure = ConfigureInstancePlugin(
        name=PluginName("memory"),
        config=ValidatedPluginConfig(
            content_digest=PluginContentDigest("a" * 64), values={"model": "exact"}
        ),
        message_id=MessageId("configured-memory"),
        occurred_at=OccurredAt(3.0),
    )
    configured = reduce_instance_plugin_message(
        bound, decide_configure_instance_plugin(configure, bound)[0]
    )
    select = SelectInstancePlugin(
        slot=InstancePluginSelectionSlot.MEMORY,
        name=PluginName("memory"),
        message_id=MessageId("selected-memory"),
        occurred_at=OccurredAt(4.0),
    )
    selected = reduce_instance_plugin_message(
        configured, decide_select_instance_plugin(select, configured)[0]
    )

    assert selected.binding(PluginName("memory")) is not None
    assert selected.config_for(PluginName("memory")) == configure.config
    with pytest.raises(ValueError, match="remains selected"):
        decide_unbind_instance_plugin(
            UnbindInstancePlugin(
                name=PluginName("memory"),
                message_id=MessageId("unbound-memory"),
                occurred_at=OccurredAt(5.0),
            ),
            selected,
        )


def test_remove_rejects_bindings_and_installed_dependents() -> None:
    admitted = _admit(InstancePluginState())
    with_dependent = _admit(
        admitted,
        name="notes",
        digest="b",
        dependencies=(PluginDependency(name="memory", version=PluginVersion("1.0.0")),),
    )
    remove = RemoveInstancePlugin(
        name=PluginName("memory"),
        version=PluginVersion("1.0.0"),
        message_id=MessageId("removed-memory"),
        resource_message_id=MessageId("removed-memory-resource"),
        occurred_at=OccurredAt(3.0),
    )

    with pytest.raises(ValueError, match="dependents"):
        decide_remove_instance_plugin(remove, with_dependent)


def _configured_memory(state: InstancePluginState) -> InstancePluginState:
    """`memory` bound to content `a` and configured for it."""

    state = reduce_instance_plugin_message(
        state, decide_bind_instance_plugin(_bind("a"), state)[0]
    )
    configure = ConfigureInstancePlugin(
        name=PluginName("memory"),
        config=ValidatedPluginConfig(
            content_digest=PluginContentDigest("a" * 64), values={"model": "exact"}
        ),
        message_id=MessageId("configured-memory"),
        occurred_at=OccurredAt(3.0),
    )
    return reduce_instance_plugin_message(
        state, decide_configure_instance_plugin(configure, state)[0]
    )


def _bind(
    digest: str,
    version: str = "1.0.0",
    configuration: RetainedPluginConfiguration | None = None,
) -> BindInstancePlugin:
    return BindInstancePlugin(
        name=PluginName("memory"),
        version=PluginVersion(version),
        content_digest=PluginContentDigest(digest * 64),
        message_id=MessageId(f"bound-{digest}"),
        occurred_at=OccurredAt(2.0),
        configuration=configuration,
    )


def test_a_builtin_replacement_keeps_its_configuration_and_the_fact_that_set_it() -> (
    None
):
    before = _configured_memory(InstancePluginState())
    bind = _bind("b", configuration=RetainedPluginConfiguration())
    after = reduce_instance_plugin_message(
        before, decide_bind_instance_plugin(bind, before)[0]
    )

    (saved,) = before.configurations
    (kept,) = after.configurations
    assert kept.config.content_digest == PluginContentDigest("b" * 64)
    assert kept.config.values == saved.config.values
    assert kept.configuration_message_id == saved.configuration_message_id


def test_a_refused_configuration_is_in_effect_nowhere_until_it_is_accepted() -> None:
    before = _configured_memory(InstancePluginState())
    refuse = _bind("b", configuration=RetainedPluginConfiguration(refusal="no model"))
    refused = reduce_instance_plugin_message(
        before, decide_bind_instance_plugin(refuse, before)[0]
    )

    assert refused.config_for(PluginName("memory")) is None
    record = refused.refused_configuration(PluginName("memory"))
    assert record is not None
    assert (record.refusal, dict(record.config.values)) == (
        "no model",
        {"model": "exact"},
    )

    accept = _bind("c", configuration=RetainedPluginConfiguration())
    accepted = reduce_instance_plugin_message(
        refused, decide_bind_instance_plugin(accept, refused)[0]
    )
    restored = accepted.config_for(PluginName("memory"))
    assert restored is not None
    assert dict(restored.values) == {"model": "exact"}
    assert accepted.refused_configuration(PluginName("memory")) is None


def test_an_installed_package_hands_no_configuration_to_other_content() -> None:
    state = _configured_memory(_admit(InstancePluginState()))
    state = _admit(state, version="1.1.0", digest="b")

    with pytest.raises(ValueError, match="one Builtin"):
        decide_bind_instance_plugin(
            _bind("b", "1.1.0", RetainedPluginConfiguration()), state
        )
    after = reduce_instance_plugin_message(
        state, decide_bind_instance_plugin(_bind("b", "1.1.0"), state)[0]
    )
    assert after.stored_configuration(PluginName("memory")) is None
