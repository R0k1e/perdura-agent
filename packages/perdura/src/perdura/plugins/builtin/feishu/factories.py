"""Runtime construction for the Feishu gateway declaration."""

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.plugins.builtin.feishu.provider import build_provider_spec


def build_gateway(ctx: PluginRuntimeContext) -> IMProviderSpec:
    return build_provider_spec(ctx.egress, ctx.implementations)
