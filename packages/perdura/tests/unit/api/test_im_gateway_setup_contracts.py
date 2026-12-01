from __future__ import annotations

import pytest
from helpers.runtime_registries import probe_builtin_plugin_registry
from perdura.abi.plugin.gateway_catalog import list_im_setup_contracts
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.contracts.dashboard.plugins import IMSetupRequest
from pydantic import ValidationError


def test_im_gateway_setup_requires_platform() -> None:
    with pytest.raises(ValidationError, match="platform"):
        IMSetupRequest.model_validate({"enabled": True})


def test_im_setup_contracts_include_dashboard_surfaces_not_only_sandbox_gateways() -> (
    None
):
    registry = probe_builtin_plugin_registry(frozenset({PluginSurface.IM}))

    contracts = list_im_setup_contracts(registry)

    assert "email" in tuple(contract.platform for contract in contracts)


def test_email_setup_contract_declares_the_direct_mailbox_descriptor() -> None:
    registry = probe_builtin_plugin_registry(frozenset({PluginSurface.IM}))

    email = next(
        contract
        for contract in list_im_setup_contracts(registry)
        if contract.platform == "email"
    )

    assert email.startup_supported is False
    assert "username" in {field.key for field in email.fields}
    assert "password" in {field.key for field in email.fields}
