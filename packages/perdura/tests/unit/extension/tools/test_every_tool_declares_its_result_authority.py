"""Every Agent-callable contract states the standing of what its call returns.

A tool-result row resolves to the authority its tool declares, so a contract
with no declaration would have nothing true to resolve to. The builtin
registry is walked whole: every top-level tool and every Handle method.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.specification import ToolSpec
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from pydantic import ValidationError

_RECORD_AUTHORITIES = frozenset({MessageAuthority.RUNTIME, MessageAuthority.EXTERNAL})


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry


def test_every_registered_tool_declares_a_record_authority() -> None:
    declared = {
        spec.qualified_name: spec.result_authority
        for spec in _registry().iter_tool_specs()
    }

    assert declared
    assert set(declared.values()) <= _RECORD_AUTHORITIES


def test_every_registered_handle_method_declares_a_record_authority() -> None:
    declared = {
        f"{handle.handle_type}.{method.name}": method.result_authority
        for handle in _registry().list_handle_specs()
        for method in handle.methods
    }

    assert declared
    assert set(declared.values()) <= _RECORD_AUTHORITIES


def test_a_contract_without_a_result_authority_is_refused() -> None:
    spec = next(iter(_registry().iter_tool_specs()))
    payload = spec.model_dump(mode="python")
    del payload["result_authority"]

    with pytest.raises(ValidationError):
        ToolSpec.model_validate(payload)


@pytest.mark.parametrize("authority", [MessageAuthority.USER, MessageAuthority.AGENT])
def test_a_contract_cannot_declare_the_requester_or_an_agent(
    authority: MessageAuthority,
) -> None:
    spec = next(iter(_registry().iter_tool_specs()))
    payload = {**spec.model_dump(mode="python"), "result_authority": authority}

    with pytest.raises(ValidationError):
        ToolSpec.model_validate(payload)
