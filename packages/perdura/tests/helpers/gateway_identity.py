"""A spec capability for scenarios that never resolve an account identity."""

from perdura.abi.plugin.gateway import IMProviderSpec


class NoGatewaySpecReads:
    def require_gateway_spec(self, platform: str) -> IMProviderSpec:
        raise AssertionError("This scenario must not resolve provider account metadata")

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        raise AssertionError("This scenario must not list provider metadata")
