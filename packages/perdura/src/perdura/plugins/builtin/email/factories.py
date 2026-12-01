"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.plugins.builtin.email.connect_driver import EmailConnectDriver
from perdura.plugins.builtin.email.execution_provider import EmailExecutionProvider
from perdura.plugins.builtin.email.microsoft_setup import build_email_gateway


def build_email_execution_provider(ctx: PluginRuntimeContext) -> EmailExecutionProvider:
    del ctx
    return EmailExecutionProvider()


def build_email_connect_driver(ctx: PluginRuntimeContext) -> EmailConnectDriver:
    del ctx
    return EmailConnectDriver()


def build_gateway(ctx: PluginRuntimeContext) -> IMProviderSpec:
    return build_email_gateway(ctx.egress)
