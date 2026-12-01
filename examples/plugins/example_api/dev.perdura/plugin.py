from __future__ import annotations

from perdura.abi.plugin.context import PluginContext, PluginRuntimeContext
from perdura.abi.plugin.declaration_document import (
    PluginPortProviderDocument,
    PluginPortSurfaceDocument,
)
from perdura.abi.plugin.gateway import IMIngressMechanism
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.port import (
    PluginPort,
    PluginPortAuth,
    PluginPortContext,
    PluginPortHandler,
)
from pydantic import BaseModel, ConfigDict


class ExampleSurfaceResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    received: dict[str, object]


class ExampleSurfaceProvider:
    async def invoke(self, context: PluginPortContext) -> BaseModel:
        return ExampleSurfaceResult(status="ok", received=dict(context.request))


def build_port(ctx: PluginRuntimeContext) -> PluginPortHandler:
    del ctx
    return ExampleSurfaceProvider()


def register(ctx: PluginContext) -> None:
    # Declares one host-facing backend port. The host exposes the endpoint and
    # routes requests to the provider handler; the plugin does not install a
    # second tool tree for this capability.
    ctx.declare_port_surface(
        PluginPortSurfaceDocument(
            ports=(
                PluginPort(
                    name="example.surface",
                    input_schema_ref="example.schemas.SurfacePayload",
                    output_schema_ref="example.schemas.SurfaceResult",
                    auth_mode=PluginPortAuth.HOST_BRIDGE_TOKEN,
                    description="Example host-facing plugin API.",
                    im_ingress_mechanisms=(IMIngressMechanism.WEBHOOK,),
                    im_inbound_supported=True,
                ),
            ),
            providers=(
                PluginPortProviderDocument(
                    port_name="example.surface",
                    factory=PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_port"
                    ),
                    timeout_ms=1_000,
                ),
            ),
        )
    )
