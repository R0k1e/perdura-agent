"""Real Bridge authentication and dispatch must retain the granted owner scope."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from helpers.instance_state import build_empty_instance_state
from perdura.abi.observability import UsageSummaryView, UsageView
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginInstanceKey,
)
from perdura.abi.plugin.port import (
    PluginPort,
    PluginPortActivationPolicy,
    PluginPortAuth,
    PluginPortContext,
    PluginPortProvider,
    PluginPortScope,
)
from perdura.api.http.bridge.plugin_ports import router
from perdura.api.http.dashboard.observability import router as operator_router
from perdura.api.http.deps import get_application_services, get_plugin_port_use_cases
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.app.plugin_port_use_cases import PluginPortUseCases
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.persistence.fs.path_guard import resolve_confined_dashboard_asset
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.kernel.execution.usage import ModelPrices
from perdura.primitive.identities import (
    PrincipalId,
)
from pydantic import BaseModel, ConfigDict

pytestmark = pytest.mark.contract_family("public.api")


class _Reads:
    def __init__(self):
        self.requested_owners = []
        self.spans = ()

    async def usage(self, *, context_id, inference_id):
        self.requested_owners.append((context_id, inference_id))
        return UsageView(summary=UsageSummaryView())

    async def now(self, context_id):
        raise AssertionError("This query does not read an execution series")

    async def recorded_prompt(self, *, context_id, operation, state):
        raise AssertionError("This query does not read a prompt")

    def model_identity(self, model_id):
        raise AssertionError("This query does not resolve a model")

    async def system_stats(self):
        raise AssertionError("A Context grant does not expose system statistics")

    async def model_prices(self):
        return ModelPrices()

    async def attention(self, *, context_id, inference_id, limit):
        raise AssertionError("This query does not read attention")

    async def traces(self, *, context_id, inference_id, limit):
        raise AssertionError("This query does not read traces")

    async def trace_detail(self, trace_id):
        return self.spans

    async def inference_spans(self, *, context_id, inference_id):
        raise AssertionError("This query does not read spans")

    async def diagnostics(self, *, context_id, inference_id):
        raise AssertionError("This query does not read diagnostics")

    async def inference_diagnostics(
        self, *, context_id, inference_ids, native_inferences=()
    ):
        raise AssertionError("This query does not read Run diagnostics")


class _SystemPortResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_id: str
    context_id: str | None
    inference_id: str | None


class _SystemPortProvider:
    def __init__(self) -> None:
        self.contexts: list[PluginPortContext] = []

    async def invoke(self, context: PluginPortContext) -> BaseModel:
        self.contexts.append(context)
        return _SystemPortResult(
            owner_id=context.instance_key.owner_id,
            context_id=None if context.context_id is None else str(context.context_id),
            inference_id=None
            if context.inference_id is None
            else str(context.inference_id),
        )


def test_instance_system_bridge_call_has_no_synthetic_work_identity():
    plugin = "system-inspector"
    key = PluginInstanceKey(
        owner_kind=OwnerScopeKind.INSTANCE,
        owner_id="system",
        name=plugin,
        plugin_version="1.0.0",
    )
    provider = _SystemPortProvider()
    port = PluginPort(
        name="inspector.read",
        input_schema_ref="ReadRequest",
        output_schema_ref="ReadResult",
        auth_mode=PluginPortAuth.HOST_BRIDGE_TOKEN,
        scope=PluginPortScope.INSTANCE,
        activation_policy=PluginPortActivationPolicy.SYSTEM,
    )
    port_provider = PluginPortProvider(
        port_name=port.name,
        provider=provider,
        timeout_ms=1000,
    )

    class Registry:
        def resolve_plugin_port_binding(self, binding_id):
            return None

        def resolve_system_plugin_instance(self, plugin_name):
            return key if plugin_name == plugin else None

        def resolve_plugin_port(self, owner, port_name):
            return port if owner == plugin and port_name == port.name else None

        def resolve_plugin_port_provider(self, owner, port_name):
            return port_provider if owner == plugin and port_name == port.name else None

    class Runtime:
        state = build_empty_instance_state()

        def runtime_for(self, configuration):
            raise AssertionError("Instance dispatch does not resolve Context runtime")

        async def require_context_access(self, context_id):
            raise AssertionError("Instance dispatch does not request Context access")

        async def plugin_configuration(self, context_id, inference_id):
            raise AssertionError(
                "Instance dispatch does not read Context configuration"
            )

    grants = SignedPluginAssetGrantAuthority.create()
    token = grants.issue(plugin_name=plugin)
    ports = PluginPortUseCases(
        Registry(),
        grants,
        Runtime(),
        resolve_confined_dashboard_asset,
        lambda context, name: Path("/instance") / context / "apps" / name,
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_plugin_port_use_cases] = lambda: ports

    with TestClient(app) as client:
        response = client.post(
            f"/bridge/v1/plugin-ports/{token}/{port.name}",
            headers={"X-Request-ID": "instance-system-plugin"},
            json={},
        )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "owner_id": "system",
        "context_id": None,
        "inference_id": None,
    }
    (invocation,) = provider.contexts
    assert invocation.instance_key == key
    assert invocation.context_id is None
    assert invocation.inference_id is None


@pytest.mark.parametrize("authenticated", (False, True))
def test_operator_diagnostics_use_the_dashboard_ingress(authenticated):
    reads = _Reads()

    class Services:
        diagnostics = DiagnosticsQueries(ObservabilityQueryProvider(reads))

    app = FastAPI()
    app.include_router(operator_router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def ingress(request, call_next):
        if authenticated:
            request.state.principal_id = PrincipalId("local:operator")
            request.state.capabilities = frozenset()
        return await call_next(request)

    with TestClient(app) as client:
        response = client.get(
            "/ui-api/v1/diagnostics/usage",
            headers={"X-Request-ID": "operator-diagnostics"},
        )
    assert response.status_code == (200 if authenticated else 401)
    assert reads.requested_owners == ([(None, None)] if authenticated else [])
