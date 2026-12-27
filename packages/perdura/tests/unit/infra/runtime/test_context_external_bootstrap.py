"""External preparation traverses actual declarations, providers, files and secrets."""

import pytest
from helpers.context_plugin_services import _call
from helpers.context_view import view_context
from helpers.external_context_bootstrap import (
    bootstrap_harness,
)
from helpers.stored_secret import stored_secret
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_creation import ContextCreationIMProfile
from perdura.abi.plugin.runtime_settings import MCPServerConfig, MCPSettingsView
from perdura.app.application_boundary import (
    ForbiddenBoundaryError,
    ValidationBoundaryError,
)
from perdura.app.plugin_host.runtime_config_binding import (
    effective_context_plugin_configuration,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.primitive.identities import ContextId, ModelId, PluginName
from returns.result import Failure, Success


def _request(**updates):
    return ContextCreateRequest(
        instructions="Execute",
        spec=ContextCreateSpec(
            model_id=ModelId("model"),
            **{"mcp_servers": (), **updates},
        ),
    )


@pytest.mark.anyio
async def test_selected_mcp_empty_servers_and_false_override_inheritance_and_replay(
    tmp_path,
):
    bootstrap, runtime, backend, registry = bootstrap_harness(
        tmp_path,
        inherited_servers=(
            {"name": "inherited", "command": "node", "args": ["server.js"]},
        ),
    )
    call = _call("empty-mcp")
    result = await bootstrap.prepare(
        call, _request(), ContextId("leaf"), im_profile=None
    )
    assert isinstance(result, Success), result
    configuration = await runtime.configuration_for(runtime.states[ContextId("leaf")])
    effective = effective_context_plugin_configuration(
        configuration,
        PluginName("tool-mcp"),
        inheritance_units=registry.plugin_config_inheritance_units(
            PluginName("tool-mcp")
        ),
    )
    assert effective.config is not None
    assert MCPSettingsView.model_validate(effective.config.values).servers == ()
    assert (
        MCPSettingsView.model_validate(effective.config.values).mcp_eager_activation
        is False
    )
    first_commands = tuple(runtime.commands)
    replay = await bootstrap.prepare(
        call, _request(), ContextId("leaf"), im_profile=None
    )
    assert isinstance(replay, Success), replay
    assert tuple(runtime.commands) == first_commands
    assert (
        runtime.states[ContextId("parent")]
        .record.declarations.plugin_configurations[0]
        .config.values["servers"]
    )


@pytest.mark.anyio
@pytest.mark.parametrize("eager", [False, True])
async def test_missing_mcp_pin_never_selects_a_package_implicitly(tmp_path, eager):
    bootstrap, runtime, backend, registry = bootstrap_harness(tmp_path, selected=())
    result = await bootstrap.prepare(
        _call(),
        _request(mcp_eager_activation=eager),
        ContextId("leaf"),
        im_profile=None,
    )
    if eager:
        assert isinstance(result, Failure)
        assert isinstance(result.failure(), ValidationBoundaryError)
    else:
        assert result == Success(())
    assert runtime.commands == []
    assert runtime.instance_submissions == []


@pytest.mark.anyio
async def test_im_plaintext_uses_real_normalizer_secret_backend_and_replays_original_revision(
    tmp_path,
):
    bootstrap, runtime, backend, registry = bootstrap_harness(tmp_path)
    profile = ContextCreationIMProfile(
        platform="telegram", name="local", fields={"token": "bootstrap-token"}
    )
    call = _call("im")
    first = await bootstrap.prepare(
        call, _request(), ContextId("leaf"), im_profile=profile
    )
    assert isinstance(first, Success), first
    state = runtime.states[ContextId("leaf")]
    configured = next(
        item
        for item in state.record.declarations.plugin_configurations
        if item.name == "telegram"
    )
    _value_to_redact_1 = "bootstrap-token"
    assert _value_to_redact_1 not in configured.model_dump_json()
    _value_to_redact_2 = "bootstrap-token"
    kept = await view_context(runtime.contexts, ContextId("leaf"))
    assert "telegram" in repr(kept)
    assert _value_to_redact_2 not in repr(kept)
    secrets = state.record.declarations.secret_bindings
    assert len(secrets) == 1
    assert (
        await stored_secret(
            backend,
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id="leaf",
                name=secrets[0].name,
            ),
            secrets[0].revision,
        )
    ) == "bootstrap-token"
    count = len(runtime.commands)
    repeated = await bootstrap.prepare(
        call, _request(), ContextId("leaf"), im_profile=profile
    )
    assert isinstance(repeated, Success), repeated
    assert len(runtime.commands) == count
    assert runtime.states[ContextId("parent")].record.declarations.secret_bindings == ()


@pytest.mark.anyio
async def test_im_invalid_profile_refuses_before_its_configuration_is_committed(
    tmp_path,
):
    bootstrap, runtime, backend, registry = bootstrap_harness(
        tmp_path, selected=("telegram",)
    )
    result = await bootstrap.prepare(
        _call(),
        _request(),
        ContextId("leaf"),
        im_profile=ContextCreationIMProfile(platform="telegram", fields={}),
    )
    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ValidationBoundaryError)
    assert runtime.commands == []


@pytest.mark.anyio
async def test_bootstrap_requires_real_operator_before_effects(tmp_path):
    bootstrap, runtime, backend, registry = bootstrap_harness(tmp_path)
    call = _call().model_copy(
        update={"call": _call().call.model_copy(update={"principal_id": None})}
    )
    result = await bootstrap.prepare(
        call, _request(), ContextId("leaf"), im_profile=None
    )
    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ForbiddenBoundaryError)
    assert runtime.commands == []


@pytest.mark.anyio
async def test_unknown_eager_skill_refuses_without_starting_a_run(tmp_path):
    bootstrap, runtime, backend, registry = bootstrap_harness(tmp_path, selected=())
    result = await bootstrap.prepare(
        _call(),
        _request(skill_eager_activation=("missing",)),
        ContextId("leaf"),
        im_profile=None,
    )
    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ValidationBoundaryError)
    assert not (await view_context(runtime.contexts, "leaf")).inferences


@pytest.mark.anyio
async def test_declared_package_is_exactly_admitted_bound_and_selected_for_eager_skill(
    tmp_path,
):
    bootstrap, runtime, backend, registry = bootstrap_harness(tmp_path, selected=())
    skill = tmp_path / "declared-review"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review the result.\n---\nReview the result.\n"
    )
    request = _request(plugins=(skill,), skill_eager_activation=("review",))
    call = _call("declared")
    first = await bootstrap.prepare(call, request, ContextId("leaf"), im_profile=None)
    assert isinstance(first, Success), first
    (selected,) = first.unwrap()
    (binding,) = runtime.states[ContextId("leaf")].record.declarations.plugin_bindings
    assert (binding.name, binding.version, binding.content_digest) == (
        selected.plugin_name,
        selected.plugin_version,
        selected.content_digest,
    )
    assert selected.origin.context_id == ContextId("leaf")
    assert len(runtime.state.plugins.packages) == 1
    assert (
        await runtime.instance_resource_service().read(
            runtime.state.plugins.packages[0].package_id
        )
        == selected.content
    )
    before = (tuple(runtime.commands), tuple(runtime.instance_submissions))
    replay = await bootstrap.prepare(call, request, ContextId("leaf"), im_profile=None)
    assert isinstance(replay, Success), replay
    assert (tuple(runtime.commands), tuple(runtime.instance_submissions)) == before


@pytest.mark.anyio
async def test_explicit_mcp_servers_replace_the_complete_inherited_server_set(tmp_path):
    bootstrap, runtime, backend, registry = bootstrap_harness(
        tmp_path,
        inherited_servers=(
            {"name": "inherited", "command": "node", "args": ["server.js"]},
        ),
    )
    server = MCPServerConfig(name="requested", command="node", args=("requested.js",))
    result = await bootstrap.prepare(
        _call(),
        _request(mcp_servers=(server,), mcp_eager_activation=True),
        ContextId("leaf"),
        im_profile=None,
    )
    assert isinstance(result, Success), result
    configuration = await runtime.configuration_for(runtime.states[ContextId("leaf")])
    effective = effective_context_plugin_configuration(
        configuration,
        PluginName("tool-mcp"),
        inheritance_units=registry.plugin_config_inheritance_units(
            PluginName("tool-mcp")
        ),
    )
    assert effective.config is not None
    settings = MCPSettingsView.model_validate(effective.config.values)
    assert tuple(item.name for item in settings.servers) == ("requested",)
    assert settings.mcp_eager_activation is True


@pytest.mark.anyio
async def test_nonempty_mcp_configuration_and_im_profile_require_actual_pins(tmp_path):
    bootstrap, runtime, backend, registry = bootstrap_harness(tmp_path, selected=())
    result = await bootstrap.prepare(
        _call(),
        _request(mcp_servers=(MCPServerConfig(name="server", command="node"),)),
        ContextId("leaf"),
        im_profile=None,
    )
    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ValidationBoundaryError)
    im_result = await bootstrap.prepare(
        _call(),
        _request(),
        ContextId("leaf"),
        im_profile=ContextCreationIMProfile(
            platform="telegram", fields={"token": "not-admitted"}
        ),
    )
    assert isinstance(im_result, Failure)
    assert isinstance(im_result.failure(), ValidationBoundaryError)
    assert runtime.commands == []
    assert runtime.instance_submissions == []


@pytest.mark.anyio
async def test_closed_context_refuses_bootstrap_before_package_admission(tmp_path):
    bootstrap, runtime, backend, registry = bootstrap_harness(tmp_path, selected=())
    runtime.rewrite(ContextId("leaf"), lifecycle=ContextLifecycle.CLOSED)
    skill = tmp_path / "not-admitted"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review.\n---\nReview.\n"
    )
    result = await bootstrap.prepare(
        _call(), _request(plugins=(skill,)), ContextId("leaf"), im_profile=None
    )
    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ForbiddenBoundaryError)
    assert runtime.commands == []
    assert runtime.instance_submissions == []
