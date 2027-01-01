"""How one owner's Plugin configuration combines with the scopes above it."""

import pytest
from helpers.builtin_plugins import builtin_registry
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.configuration import (
    PluginConfigCredentialField,
    PluginConfigEntryRemoval,
    PluginConfigInheritanceUnit,
)
from perdura.abi.plugin.gateway_catalog import get_im_setup_contract
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.runtime_config_binding import (
    DisclosedConfigValue,
    disclose_config_value,
    effective_context_plugin_configuration,
    project_context_im_profiles,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.plugin_configuration import (
    PluginConfigurationLayer,
    ValidatedPluginConfig,
    resolve_plugin_configuration,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)

_PROFILES = (PluginConfigInheritanceUnit(field_name="profiles", identity_key="name"),)


def _origin(index):
    names = ("ancestor", "middle", "leaf")
    return ContextRevision(
        context_id=ContextId(names[index] if index < len(names) else f"depth-{index}"),
        revision=index,
    )


def _resolve_layers(*layers, inheritance_units):
    return resolve_plugin_configuration(
        tuple(
            PluginConfigurationLayer(origin=_origin(index), config=config)
            for index, config in enumerate(layers)
            if config is not None
        ),
        inheritance_units=inheritance_units,
    )


def _config(
    marker: str,
    *,
    values: dict[str, object],
    removals: tuple[PluginConfigEntryRemoval, ...] = (),
) -> ValidatedPluginConfig:
    return ValidatedPluginConfig(
        content_digest=PluginContentDigest(marker * 64),
        values=values,
        removals=removals,
    )


def _profiles(*names: str) -> dict[str, object]:
    return {
        "profiles": [
            {"name": name, "fields": {"host": f"{name}.example"}} for name in names
        ]
    }


def _removal(entry_key: str) -> PluginConfigEntryRemoval:
    return PluginConfigEntryRemoval(field_name="profiles", entry_key=entry_key)


def _names(config: ValidatedPluginConfig | None) -> tuple[str, ...]:
    if config is None:
        raise ValueError("Expected an effective configuration")
    entries = config.values["profiles"]
    return tuple(entry["name"] for entry in entries)


def test_descendant_values_merge_through_the_context_chain() -> None:
    instance = _config("a", values={"ancestor": 1, "shared": "ancestor"})
    job = _config("b", values={"middle": 2, "shared": "middle"})
    task = _config("c", values={"leaf": 3})

    job_effective = _resolve_layers(instance, job, None, inheritance_units=()).config
    task_effective = _resolve_layers(instance, job, task, inheritance_units=()).config

    if job_effective is None or task_effective is None:
        raise ValueError("Expected effective scoped configurations")
    assert job_effective.values == {"ancestor": 1, "middle": 2, "shared": "middle"}
    assert task_effective.values == {
        "ancestor": 1,
        "middle": 2,
        "shared": "middle",
        "leaf": 3,
    }


def test_resolution_preserves_the_owner_of_each_surviving_field() -> None:
    instance = _config("a", values={"endpoint": "ancestor", "region": "global"})
    job = _config("b", values={"endpoint": "middle"})
    task = _config("c", values={"timeout": 30})

    resolved = _resolve_layers(instance, job, task, inheritance_units=())

    if resolved.config is None:
        raise ValueError("Expected effective Task configuration")
    assert resolved.config.values == {
        "endpoint": "middle",
        "region": "global",
        "timeout": 30,
    }
    assert {
        (source.field_name, source.entry_key): source.origin.context_id
        for source in resolved.value_sources
    } == {
        ("endpoint", None): "middle",
        ("region", None): "ancestor",
        ("timeout", None): "leaf",
    }


def test_a_declared_unit_merges_entries_by_identity() -> None:
    """A Task naming one connection must not hide the operator's others."""

    instance = _config("a", values=_profiles("main", "archive"))
    task = _config(
        "c",
        values={"profiles": [{"name": "main", "fields": {"host": "task.example"}}]},
    )

    effective = _resolve_layers(
        instance,
        None,
        task,
        inheritance_units=_PROFILES,
    ).config
    assert effective is not None

    by_name = {entry["name"]: entry for entry in effective.values["profiles"]}
    assert set(by_name) == {"main", "archive"}
    assert by_name["main"]["fields"]["host"] == "task.example"
    assert by_name["archive"]["fields"]["host"] == "archive.example"


def test_a_declared_unit_reports_the_owner_of_each_entry() -> None:
    """Origin is answered at the granularity the field merges at."""

    instance = _config("a", values=_profiles("main", "archive"))
    task = _config("c", values=_profiles("main", "local"))

    resolved = _resolve_layers(
        instance,
        None,
        task,
        inheritance_units=_PROFILES,
    )

    assert {
        (source.field_name, source.entry_key): source.origin.context_id
        for source in resolved.value_sources
    } == {
        ("profiles", "archive"): "ancestor",
        ("profiles", "local"): "leaf",
        ("profiles", "main"): "leaf",
    }


def test_every_effective_value_carries_exactly_one_source() -> None:
    """Totality: nothing applies here without a scope answering for it."""

    instance = _config("a", values={**_profiles("main", "archive"), "region": "global"})
    job = _config("b", values={"endpoint": "middle"})
    task = _config("c", values=_profiles("local"), removals=(_removal("archive"),))

    resolved = _resolve_layers(
        instance,
        job,
        task,
        inheritance_units=_PROFILES,
    )

    assert resolved.config is not None
    addressed = frozenset(
        (source.field_name, source.entry_key) for source in resolved.value_sources
    )
    rendered = frozenset(
        (field_name, None)
        if field_name != "profiles"
        else (field_name, str(entry["name"]))
        for field_name, value in resolved.config.values.items()
        for entry in (value if field_name == "profiles" else (None,))
    )
    assert addressed == rendered


def test_a_removed_entry_stops_being_answered_for() -> None:
    job = _config("b", values=_profiles("main", "backup"))
    task = _config("c", values={}, removals=(_removal("main"),))

    resolved = _resolve_layers(None, job, task, inheritance_units=_PROFILES)

    assert {
        (source.field_name, source.entry_key) for source in resolved.value_sources
    } == {("profiles", "backup")}


def test_an_undeclared_field_is_still_replaced_wholesale() -> None:
    instance = _config("a", values=_profiles("main", "archive"))
    task = _config("c", values={"profiles": [{"name": "main"}]})

    effective = _resolve_layers(instance, None, task, inheritance_units=()).config
    assert effective is not None
    assert effective.values["profiles"] == [{"name": "main"}]


def test_a_shape_without_the_identity_key_is_refused() -> None:
    """A declared unit that cannot be addressed can neither merge nor be sourced.

    Replacing it wholesale would answer the merge one way and the origin
    another, which is the pair of answers the declaration exists to prevent.
    """

    instance = _config("a", values={"profiles": ["main", "archive"]})
    task = _config("c", values={"profiles": ["main"]})

    with pytest.raises(ValueError):
        _resolve_layers(
            instance,
            None,
            task,
            inheritance_units=_PROFILES,
        )


def test_removing_one_inherited_entry_leaves_its_siblings_inherited() -> None:
    job = _config("b", values=_profiles("main", "backup"))
    task = _config("c", values={}, removals=(_removal("main"),))

    job_effective = _resolve_layers(None, job, None, inheritance_units=_PROFILES).config
    task_effective = _resolve_layers(
        None, job, task, inheritance_units=_PROFILES
    ).config

    assert _names(job_effective) == ("main", "backup")
    assert _names(task_effective) == ("backup",)


def test_a_removal_carries_down_the_chain_without_restatement() -> None:
    instance = _config("a", values=_profiles("main", "backup"))
    job = _config("b", values={}, removals=(_removal("main"),))
    task = _config("c", values={})

    effective = _resolve_layers(instance, job, task, inheritance_units=_PROFILES).config

    assert _names(effective) == ("backup",)


def test_a_scope_that_removed_an_entry_is_not_a_scope_that_never_inherited_it() -> None:
    """Absence means inherited, so the record has to say the removal happened."""

    removed = _config("c", values={}, removals=(_removal("main"),))
    never_inherited = _config("c", values={})

    assert removed.removals == (
        PluginConfigEntryRemoval(field_name="profiles", entry_key="main"),
    )
    assert never_inherited.removals == ()
    assert removed != never_inherited


def test_a_removal_naming_an_undeclared_field_is_refused() -> None:
    task = _config(
        "c",
        values={},
        removals=(PluginConfigEntryRemoval(field_name="servers", entry_key="main"),),
    )

    with pytest.raises(ValueError, match="declared as an inheritance unit"):
        _resolve_layers(None, None, task, inheritance_units=_PROFILES)


def test_one_scope_cannot_state_the_same_removal_twice() -> None:
    with pytest.raises(ValueError, match="at most once"):
        _config("c", values={}, removals=(_removal("main"), _removal("main")))


@given(
    inherited=st.lists(
        st.sampled_from(("main", "backup", "archive")),
        unique=True,
        min_size=1,
    ),
    removed=st.lists(
        st.sampled_from(("main", "backup", "archive")),
        unique=True,
    ),
)
def test_a_removal_only_ever_subtracts_from_what_was_inherited(
    inherited: list[str],
    removed: list[str],
) -> None:
    job = _config("b", values=_profiles(*inherited))
    task = _config(
        "c",
        values={},
        removals=tuple(_removal(name) for name in removed),
    )

    effective = _resolve_layers(None, job, task, inheritance_units=_PROFILES).config

    assert set(_names(effective)) == set(inherited) - set(removed)


def test_a_context_config_is_inherited_without_leaking_its_sibling_override():
    name = PluginName("tool-mcp")
    digest = PluginContentDigest("a" * 64)
    parent = ContextRecord(
        context_id=ContextId("parent"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        declarations=ContextDeclarations(
            plugin_bindings=(
                PluginBinding(
                    name=name,
                    version=PluginVersion("1.0.0"),
                    content_digest=digest,
                    binding_message_id=MessageId("bound"),
                ),
            ),
            plugin_configurations=(
                ContextPluginConfiguration(
                    name=name,
                    config=ValidatedPluginConfig(
                        content_digest=digest, values=_profiles("main", "archive")
                    ),
                    configuration_message_id=MessageId("parent-config"),
                ),
            ),
        ),
    )

    def child(identity, names, removals=()):
        return ContextRecord(
            context_id=ContextId(identity),
            parent_context_id=parent.context_id,
            layer=AgentRole.WORKSPACE,
            title=identity,
            instructions="",
            declarations=ContextDeclarations(
                plugin_configurations=(
                    ContextPluginConfiguration(
                        name=name,
                        config=ValidatedPluginConfig(
                            content_digest=digest,
                            values=_profiles(*names),
                            removals=removals,
                        ),
                        configuration_message_id=MessageId(identity),
                    ),
                )
            ),
        )

    first = resolve_context(
        ContextLineage(
            nodes=(parent, child("first", ("local",), (_removal("archive"),)))
        )
    )
    sibling = resolve_context(ContextLineage(nodes=(parent, child("sibling", ()))))
    assert _names(
        effective_context_plugin_configuration(
            first, name, inheritance_units=_PROFILES
        ).config
    ) == ("local", "main")
    assert _names(
        effective_context_plugin_configuration(
            sibling, name, inheritance_units=_PROFILES
        ).config
    ) == ("archive", "main")


_SECRET_REFERENCE = {"kind": "opaque_secret_ref", "name": "service.api_key"}
_CREDENTIALS = (
    PluginConfigCredentialField(field_name="password"),
    PluginConfigCredentialField(field_name="servers", member="env"),
    PluginConfigCredentialField(field_name="servers", member="fields.token"),
)


def _disclosed(field_name: str, value: object) -> DisclosedConfigValue:
    return disclose_config_value(field_name, value, credential_fields=_CREDENTIALS)


def test_a_value_that_is_no_secret_material_is_given_whole() -> None:
    disclosed = _disclosed("endpoint", {"url": "https://example.test", "retries": 3})

    assert disclosed == DisclosedConfigValue(
        value={"url": "https://example.test", "retries": 3},
        withheld=False,
        withheld_members=(),
    )


def test_unbound_gateway_plugins_do_not_block_context_transport_projection() -> None:
    record = ContextRecord(
        context_id=ContextId("personal"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Personal Context",
        instructions="",
        opened_message_id=MessageId("opened"),
    )
    configuration = resolve_context(ContextLineage(nodes=(record,)))

    assert (
        project_context_im_profiles(
            configuration,
            registry=builtin_registry(),
            secret_backend=object(),
        )
        == ()
    )


@pytest.mark.parametrize(
    ("field_name", "value"),
    (
        # Stored as a secret reference, declared or not.
        ("api_key", _SECRET_REFERENCE),
        # Declared credential-bearing as a whole, whatever it holds.
        ("password", "plain-password"),
    ),
)
def test_a_secret_backed_or_declared_value_is_withheld_whole(
    field_name: str, value: object
) -> None:
    assert _disclosed(field_name, value) == DisclosedConfigValue(
        value=None, withheld=True, withheld_members=()
    )


def test_a_declared_member_and_a_nested_reference_leave_the_rest_given() -> None:
    disclosed = _disclosed(
        "servers",
        {
            "name": "release-notes",
            "url": "https://mcp.example.test",
            "env": {"TOKEN": "plain-token"},
            "fields": {"token": "plain-token", "region": "eu"},
            "headers": {"Authorization": _SECRET_REFERENCE, "Accept": "text/plain"},
        },
    )

    assert disclosed.withheld is False
    assert disclosed.value == {
        "name": "release-notes",
        "url": "https://mcp.example.test",
        "fields": {"region": "eu"},
        "headers": {"Accept": "text/plain"},
    }
    assert set(disclosed.withheld_members) == {
        "env",
        "fields.token",
        "headers.Authorization",
    }


@pytest.mark.parametrize("stating_layer", (0, 1, 2))
def test_a_secret_backed_field_is_withheld_whichever_scope_states_it(
    stating_layer: int,
) -> None:
    layers: list[ValidatedPluginConfig | None] = [None, None, None]
    layers[stating_layer] = _config(
        "a", values={"api_key": _SECRET_REFERENCE, "region": "eu"}
    )

    resolved = _resolve_layers(*layers, inheritance_units=())

    assert resolved.config is not None
    values = resolved.config.values
    assert isinstance(values, dict)
    given = {
        source.field_name: _disclosed(source.field_name, values[source.field_name])
        for source in resolved.value_sources
    }
    assert given["region"].value == "eu"
    assert given["api_key"] == DisclosedConfigValue(
        value=None, withheld=True, withheld_members=()
    )
    # The scope is stated for the withheld value as for the given one.
    assert {source.origin for source in resolved.value_sources} == {
        _origin(stating_layer)
    }


def _declared(plugin_name: str) -> set[tuple[str, str | None]]:
    return {
        (declared.field_name, declared.member)
        for declared in builtin_registry().plugin_config_credential_fields(plugin_name)
    }


def test_the_mcp_provider_declares_what_a_server_is_launched_with_and_given() -> None:
    assert _declared("tool-mcp") >= {
        ("servers", member) for member in ("command", "args", "env", "headers")
    }


@pytest.mark.parametrize("platform", ("email", "telegram", "feishu", "weixin"))
def test_an_im_provider_declares_every_field_its_setup_contract_marks_secret(
    platform: str,
) -> None:
    registry = builtin_registry()
    secret_keys = {
        field.key
        for field in get_im_setup_contract(registry, platform).fields
        if field.secret
    }

    assert _declared(platform) >= {
        ("profiles", f"fields.{key}") for key in secret_keys
    } | {("profiles", "secret_refs")}


def test_native_context_configuration_uses_only_the_exact_selected_package():
    name = PluginName("mail")
    digest = PluginContentDigest("b" * 64)
    binding = PluginBinding(
        name=name,
        version=PluginVersion("2.0.0"),
        content_digest=digest,
        binding_message_id=MessageId("bound"),
    )
    parent = ContextRecord(
        context_id=ContextId("parent"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        declarations=ContextDeclarations(
            plugin_configurations=(
                ContextPluginConfiguration(
                    name=name,
                    config=ValidatedPluginConfig(
                        content_digest=PluginContentDigest("a" * 64),
                        values={"old": True},
                    ),
                    configuration_message_id=MessageId("old"),
                ),
            )
        ),
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=parent.context_id,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
        revision=4,
        declarations=ContextDeclarations(
            plugin_bindings=(binding,),
            plugin_configurations=(
                ContextPluginConfiguration(
                    name=name,
                    config=ValidatedPluginConfig(
                        content_digest=digest, values={"region": "eu"}
                    ),
                    configuration_message_id=MessageId("current"),
                ),
            ),
        ),
    )
    frozen = resolve_context(ContextLineage(nodes=(parent, child)))
    effective = effective_context_plugin_configuration(
        frozen, name, inheritance_units=()
    )
    assert effective.config.values == {"region": "eu"}
    assert effective.value_sources[0].origin == ContextRevision(
        context_id=child.context_id, revision=4
    )
