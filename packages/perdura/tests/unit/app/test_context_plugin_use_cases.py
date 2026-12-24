"""Context Plugin application contracts over canonical commands and secret backend."""

import pytest
from fastapi import FastAPI, Request
from helpers.context_execution import read_responsible
from helpers.context_plugin_services import _call, _harness
from httpx import ASGITransport, AsyncClient
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.plugin.configuration import (
    PluginConfigEntryRemoval,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import IMProviderSpec, IMSetupField, IMSetupMode
from perdura.abi.plugin.security import OpaqueSecretRef, secret_placeholder
from perdura.api.http.dashboard.context_plugins import router
from perdura.api.http.deps import get_application_services
from perdura.app.application_boundary import NotFoundBoundaryError
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginBindingDecision,
    ContextPluginBindingRequest,
    ContextPluginConfigPatchRequest,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.plugin_commands import ConfigureContextPlugin
from perdura.kernel.context.resolution import (
    ContextLineage,
    resolve_context,
)
from perdura.kernel.run.models import RunInvocation
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OperationId,
    PluginName,
    PluginVersion,
    PrincipalId,
    RunId,
)
from returns.result import Failure, Success


@pytest.mark.anyio
async def test_context_configuration_reads_exact_origin_and_commits_credentials_atomically(
    tmp_path,
):
    service, runtime, backend, materializer = _harness(tmp_path)
    read = await service.read(_call().call, ContextId("leaf"), PluginName("sample"))
    assert isinstance(read, Success)
    view = read.unwrap()
    assert view.config.local_values == {}
    assert view.config.values["region"] == "parent-region"
    assert view.config.inherited_sources[0].context_origin == view.lineage[0]
    request = ContextPluginConfigPatchRequest(
        expected_revision=0,
        values={"region": "local-region", "token": "new-credential"},
    )
    changed = await service.patch(
        _call("configure"), ContextId("leaf"), PluginName("sample"), request
    )
    assert isinstance(changed, Success), changed
    assert changed.unwrap().revision == 1
    assert changed.unwrap().config.values["region"] == "local-region"
    assert len(runtime.commands) == 1
    edit = runtime.commands[0].data
    assert isinstance(edit, ConfigureContextPlugin)
    assert len(edit.secret_changes) == 1
    binding = runtime.states[ContextId("leaf")].record.declarations.secret_bindings[0]
    assert binding == edit.secret_changes[0].binding
    replay = await service.patch(
        _call("configure"), ContextId("leaf"), PluginName("sample"), request
    )
    assert isinstance(replay, Success), replay
    assert len(runtime.commands) == 1
    stale = await service.patch(
        _call("stale"), ContextId("leaf"), PluginName("sample"), request
    )
    assert isinstance(stale, Failure)
    assert runtime.states[ContextId("leaf")].record.revision == 1
    assert materializer.prepared


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "version"),
    (("missing", "1.0.0"), ("sample", "9.0.0")),
    ids=("missing-name", "missing-version"),
)
async def test_binding_an_absent_exact_package_preserves_context_and_commands(
    tmp_path, name, version
):
    service, runtime, backend, materializer = _harness(tmp_path)
    context_id = ContextId("leaf")
    before = runtime.states[context_id].record
    before_commands = tuple(runtime.commands)

    result = await service.binding(
        _call("bind-absent-package"),
        context_id,
        PluginName(name),
        ContextPluginBindingRequest(
            expected_revision=before.revision,
            decision=ContextPluginBindingDecision.BIND,
            version=PluginVersion(version),
        ),
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), NotFoundBoundaryError)
    assert runtime.states[context_id].record == before
    assert runtime.states[context_id].record.revision == before.revision
    assert tuple(runtime.commands) == before_commands


@pytest.mark.anyio
async def test_disable_and_release_recover_the_real_parent_pin(tmp_path):
    service, runtime, backend, materializer = _harness(tmp_path)
    disabled = await service.binding(
        _call("disable"),
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginBindingRequest(
            expected_revision=0, decision=ContextPluginBindingDecision.DISABLE
        ),
    )
    assert isinstance(disabled, Success), disabled
    assert disabled.unwrap().bindings[0].disabled
    released = await service.binding(
        _call("release"),
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginBindingRequest(
            expected_revision=1, decision=ContextPluginBindingDecision.RELEASE
        ),
    )
    assert isinstance(released, Success), released
    selection = released.unwrap().bindings[0]
    assert selection.binding == runtime.binding
    assert selection.origin.context_id == "parent"
    assert selection.local_binding is None


@pytest.mark.anyio
async def test_removal_masks_only_the_declared_inherited_entry(tmp_path):
    service, runtime, backend, materializer = _harness(tmp_path)
    result = await service.patch(
        _call("remove"),
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=0,
            values={"entries": [{"name": "local", "url": "https://local.invalid"}]},
            removals=(
                PluginConfigEntryRemoval(field_name="entries", entry_key="inherited"),
            ),
        ),
    )
    assert isinstance(result, Success), result
    assert result.unwrap().config.values["entries"] == [
        {"name": "local", "url": "https://local.invalid"}
    ]
    assert result.unwrap().config.values["region"] == "parent-region"
    assert runtime.states[ContextId("parent")].record.revision == 3


@pytest.mark.anyio
async def test_unresolved_secret_reference_is_refused_before_context_commit(tmp_path):
    service, runtime, backend, materializer = _harness(tmp_path)
    result = await service.patch(
        _call("missing-secret"),
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=0, values={"region": secret_placeholder("missing")}
        ),
    )
    assert isinstance(result, Failure)
    assert runtime.commands == []
    assert runtime.states[ContextId("leaf")].record.revision == 0
    assert runtime.states[ContextId("leaf")].record.declarations.secret_bindings == ()


@pytest.mark.anyio
async def test_same_mutation_identity_cannot_replace_committed_configuration(tmp_path):
    service, runtime, backend, materializer = _harness(tmp_path)
    first = await service.patch(
        _call("same"),
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=0, values={"region": "first"}
        ),
    )
    assert isinstance(first, Success)
    second = await service.patch(
        _call("same"),
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=0, values={"region": "replacement"}
        ),
    )
    assert isinstance(second, Failure)
    assert len(runtime.commands) == 1
    current = await service.read(_call().call, ContextId("leaf"), PluginName("sample"))
    assert isinstance(current, Success)
    assert current.unwrap().config.values["region"] == "first"


@pytest.mark.anyio
async def test_operator_authority_is_checked_before_config_read_or_write(tmp_path):
    service, runtime, backend, materializer = _harness(tmp_path)
    call = _call().model_copy(
        update={
            "call": _call().call.model_copy(
                update={"principal_id": PrincipalId("foreign")}
            )
        }
    )
    read = await service.read(call.call, ContextId("leaf"), PluginName("sample"))
    write = await service.patch(
        call,
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=0, values={"region": "forbidden"}
        ),
    )
    assert isinstance(read, Failure)
    assert isinstance(write, Failure)
    assert runtime.commands == []


@pytest.mark.anyio
async def test_context_plugin_http_routes_preserve_revision_and_atomic_credentials(
    tmp_path,
):
    service, runtime, backend, materializer = _harness(tmp_path)

    class Services:
        context_plugins = service

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def authenticated_operator(request: Request, call_next):
        request.state.principal_id = "operator"
        return await call_next(request)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Request-ID": "http-request"},
    ) as client:
        read = await client.get("/ui-api/v1/contexts/leaf/plugins/sample/config")
        assert read.status_code == 200, read.text
        assert read.json()["config"]["inherited_sources"][0]["context_origin"] == {
            "context_id": "parent",
            "revision": 3,
        }
        body = {
            "expected_revision": 0,
            "values": {"region": "http", "token": "credential"},
            "removals": [],
        }
        changed = await client.patch(
            "/ui-api/v1/contexts/leaf/plugins/sample/config",
            json=body,
            headers={"Idempotency-Key": "http-change"},
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["revision"] == 1
        assert changed.json()["context_id"] == "leaf"
        assert changed.json()["inference_id"] is None
        assert len(runtime.commands) == 1
        replay = await client.patch(
            "/ui-api/v1/contexts/leaf/plugins/sample/config",
            json=body,
            headers={"Idempotency-Key": "http-change"},
        )
        assert replay.status_code == 200, replay.text
        assert len(runtime.commands) == 1
        stale = await client.patch(
            "/ui-api/v1/contexts/leaf/plugins/sample/config",
            json=body,
            headers={"Idempotency-Key": "stale"},
        )
        assert stale.status_code == 409, stale.text


@pytest.mark.anyio
async def test_run_document_retains_frozen_plugin_values_and_exact_lineage(tmp_path):
    service, runtime, backend, materializer = _harness(tmp_path)
    leaf = ContextId("leaf")
    parent = ContextId("parent")
    run_id = RunId("frozen")
    runtime.states[leaf] = admit_run(
        runtime.states[leaf],
        RunInvocation(
            context_id=leaf,
            run_id=run_id,
            operation_id=OperationId("invoke"),
        ),
        ContextLineage(
            nodes=(runtime.states[parent].record, runtime.states[leaf].record)
        ),
        configuration=resolve_context(
            ContextLineage(
                nodes=(runtime.states[parent].record, runtime.states[leaf].record)
            )
        ),
        responsible=read_responsible(runtime.states[leaf]),
        system_recovery_ceiling=3,
    )
    changed = await service.patch(
        _call("parent-edit"),
        parent,
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=3, values={"region": "new-parent"}
        ),
    )
    assert isinstance(changed, Success), changed
    parent_state = runtime.states[parent]
    runtime.states[parent] = parent_state.model_copy(
        update={
            "record": parent_state.record.model_copy(
                update={"lifecycle": ContextLifecycle.CLOSING}
            )
        }
    )
    live = await service.read(_call().call, leaf, PluginName("sample"))
    frozen = await service.read(
        _call().call, leaf, PluginName("sample"), InferenceAddress(str(run_id))
    )
    assert isinstance(live, Success)
    assert isinstance(frozen, Success), frozen
    assert live.unwrap().config.values["region"] == "new-parent"
    assert live.unwrap().config.read_only
    assert frozen.unwrap().config.values["region"] == "parent-region"
    assert frozen.unwrap().config.read_only
    assert frozen.unwrap().inference_id == InferenceAddress(str(run_id))
    assert frozen.unwrap().lineage[0].revision == 3
    listing = await service.list(_call().call, leaf, InferenceAddress(str(run_id)))
    assert isinstance(listing, Success)
    assert listing.unwrap().read_only
    assert listing.unwrap().bindings[0].origin.revision == 3


@pytest.mark.anyio
async def test_a_retry_after_an_interrupted_deletion_keeps_the_committed_credentials(
    tmp_path, monkeypatch
):
    service, runtime, backend, materializer = _harness(tmp_path)
    original = SettingsUseCases.finalize_secret_batch
    attempts = []

    async def unavailable_once(self, prepared, *, before, after):
        attempts.append(prepared)
        if len(attempts) == 1:
            raise OSError("Secret store temporarily unavailable")
        await original(self, prepared, before=before, after=after)

    monkeypatch.setattr(SettingsUseCases, "finalize_secret_batch", unavailable_once)
    body = ContextPluginConfigPatchRequest(
        expected_revision=0, values={"token": "credential"}
    )
    first = await service.patch(
        _call("retry-finalize"), ContextId("leaf"), PluginName("sample"), body
    )
    assert isinstance(first, Failure)
    assert runtime.states[ContextId("leaf")].record.revision == 1
    assert len(runtime.commands) == 1
    bindings = runtime.states[ContextId("leaf")].record.declarations.secret_bindings
    second = await service.patch(
        _call("retry-finalize"), ContextId("leaf"), PluginName("sample"), body
    )
    assert isinstance(second, Success), second
    assert len(runtime.commands) == 1
    assert (
        runtime.states[ContextId("leaf")].record.declarations.secret_bindings
        == bindings
    )
    assert attempts[0] == attempts[1]


@pytest.mark.anyio
async def test_agent_secret_arguments_share_atomic_plugin_secret_preparation(tmp_path):
    service, runtime, backend, materializer = _harness(tmp_path, agent=True)
    caller = ContextCaller(
        context_id=ContextId("leaf"),
        run_id=RunId("agent"),
        operation_id=OperationId("configure"),
    )
    request = ContextPluginConfigPatchRequest(
        expected_revision=0, values={"region": "agent-region"}
    )
    first = await service.configure_agent(
        caller,
        ContextId("leaf"),
        PluginName("sample"),
        request,
        idempotency_key=IdempotencyKey("agent-configure"),
        secret_inputs={"token": "credential"},
    )
    assert first.revision == 1
    edit = runtime.commands[0].data
    assert isinstance(edit, ConfigureContextPlugin)
    assert len(edit.secret_changes) == 1
    secret = edit.secret_changes[0]
    assert edit.configuration.config.values["token"] == OpaqueSecretRef(
        name=str(secret.name)
    ).model_dump(mode="json")
    assert runtime.states[ContextId("leaf")].record.declarations.secret_bindings == (
        secret.binding,
    )
    repeated = await service.configure_agent(
        caller,
        ContextId("leaf"),
        PluginName("sample"),
        request,
        idempotency_key=IdempotencyKey("agent-configure"),
        secret_inputs={"token": "credential"},
    )
    assert repeated.revision == first.revision
    assert len(runtime.commands) == 1
    with pytest.raises(ValueError, match="Command identity was reused"):
        await service.configure_agent(
            caller,
            ContextId("leaf"),
            PluginName("sample"),
            request,
            idempotency_key=IdempotencyKey("agent-configure"),
            secret_inputs={"token": "changed-credential"},
        )
    assert len(runtime.commands) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("owner", ("parent", "leaf"))
@pytest.mark.parametrize(
    "lifecycle",
    (ContextLifecycle.CLOSING, ContextLifecycle.CLOSED),
)
async def test_plugin_list_and_configuration_share_live_lineage_read_only_state(
    tmp_path, owner, lifecycle
):
    service, runtime, _backend, _materializer = _harness(tmp_path)
    leaf = ContextId("leaf")
    before = (await service.read(_call().call, leaf, PluginName("sample"))).unwrap()
    assert before.config.read_only is False
    state = runtime.states[ContextId(owner)]
    runtime.states[ContextId(owner)] = state.model_copy(
        update={"record": state.record.model_copy(update={"lifecycle": lifecycle})}
    )
    document = (await service.read(_call().call, leaf, PluginName("sample"))).unwrap()
    listing = (await service.list(_call().call, leaf)).unwrap()
    assert document.config.read_only
    assert listing.read_only
    assert document.config.values == before.config.values
    assert document.lineage == before.lineage
    assert runtime.commands == []


@pytest.mark.anyio
async def test_agent_binding_response_and_retry_retain_actual_read_only_projection(
    tmp_path,
):
    service, runtime, _backend, _materializer = _harness(tmp_path, agent=True)
    caller = ContextCaller(
        context_id=ContextId("leaf"),
        run_id=RunId("agent"),
        operation_id=OperationId("configure"),
    )
    request = ContextPluginBindingRequest(
        expected_revision=0, decision=ContextPluginBindingDecision.DISABLE
    )
    first = await service.binding_agent(
        caller,
        ContextId("leaf"),
        PluginName("sample"),
        request,
        idempotency_key=IdempotencyKey("agent-binding"),
    )
    repeated = await service.binding_agent(
        caller,
        ContextId("leaf"),
        PluginName("sample"),
        request,
        idempotency_key=IdempotencyKey("agent-binding"),
    )
    assert first.read_only is False
    assert first.bindings[0].disabled
    assert repeated == first
    assert len(runtime.commands) == 1


@pytest.mark.anyio
async def test_agent_profile_configuration_with_foreign_refs_does_not_read_values(
    tmp_path, monkeypatch
):
    spec = IMProviderSpec(
        platform="sample",
        connect_tool_name="connect",
        connect_description="Connect",
        connect_signature="connect()",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=5, max_attempts=1, backoff_seconds=()
        ),
        setup_mode=IMSetupMode.CREDENTIAL,
        setup_fields=(
            IMSetupField(key="token", label="Token", required=True, secret=True),
        ),
    )

    class Specs:
        def require_gateway_spec(self, platform):
            if platform != "sample":
                raise ValueError("Unknown isolated provider")
            return spec

        def list_gateway_specs(self):
            return (spec,)

    service, runtime, backend, materializer = _harness(tmp_path, agent=True)
    materializer.providers = {PluginName("sample"): IMPluginConfigProvider(Specs())}
    parent = runtime.states[ContextId("parent")]
    created = await service.patch(
        _call("parent-profile"),
        ContextId("parent"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=parent.record.revision,
            values={
                "profiles": [
                    {
                        "name": "source",
                        "enabled": True,
                        "fields": {"token": "test-only-parent-credential"},
                    }
                ]
            },
        ),
    )
    assert isinstance(created, Success), created
    secret_name = str(
        runtime.states[ContextId("parent")].record.declarations.secret_bindings[0].name
    )

    def refuse_plaintext(binding, revision):
        raise AssertionError(
            "Configuration metadata attempted a plaintext backend read"
        )

    monkeypatch.setattr(backend, "resolve", refuse_plaintext)
    leaf = runtime.states[ContextId("leaf")]
    configured = await service.configure_agent(
        ContextCaller(
            context_id=ContextId("leaf"),
            run_id=RunId("agent"),
            operation_id=OperationId("configure"),
        ),
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=leaf.record.revision,
            values={
                "profiles": [
                    {
                        "name": "borrowed",
                        "enabled": True,
                        "fields": {},
                        "secret_refs": {"token": {"name": secret_name}},
                    }
                ]
            },
        ),
        idempotency_key=IdempotencyKey("agent-foreign-profile"),
    )
    profile = configured.config.local_values["profiles"][0]
    assert profile["secret_refs"]["token"]["name"] == secret_name
    assert profile["account_identity"] is None


@pytest.mark.anyio
async def test_disabling_an_unknown_name_leaves_the_context_unchanged(tmp_path):
    service, runtime, _backend, _materializer = _harness(tmp_path)
    before = runtime.states[ContextId("leaf")].record
    result = await service.binding(
        _call("disable-unknown"),
        ContextId("leaf"),
        PluginName("missing"),
        ContextPluginBindingRequest(
            expected_revision=0, decision=ContextPluginBindingDecision.DISABLE
        ),
    )
    assert isinstance(result, Failure)
    assert isinstance(result.failure(), NotFoundBoundaryError)
    assert runtime.states[ContextId("leaf")].record == before
    assert runtime.commands == []
