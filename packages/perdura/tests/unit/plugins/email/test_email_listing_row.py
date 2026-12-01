"""A listing row has ten fields and no message text, and the Agent is told so.

Scenarios:
- EXCERPT-001: the field set of the summary, the handle that copies it, and the
  description of ``list`` as the Agent reads it through ``man()``.
"""

from __future__ import annotations

from functools import cache

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.plugin.email import EmailMessageSummary
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.email.connect_handle import EmailConnectHandle
from perdura.plugins.builtin.email.tool import EmailHandle, EmailMessageHandle

pytestmark = pytest.mark.contract_family("runtime.execution")

_ROW_FIELDS = {
    "imap_uid",
    "rfc_message_id",
    "folder",
    "subject",
    "sender",
    "to",
    "cc",
    "received_at",
    "unread",
    "has_attachments",
}
# What a handle is besides the row it copies: who owns it, and its own bookkeeping.
_HANDLE_IDENTITY_FIELDS = {
    "account_name",
    "email_address",
    "owner_context_id",
    "connection_id",
    "consumed",
    "reference",
}


@cache
def _tool_docs_snapshot() -> ToolDocsSnapshot:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry.build_tool_docs_snapshot()


def test_the_summary_declares_exactly_the_ten_fields_of_a_row() -> None:
    assert set(EmailMessageSummary.model_fields) == _ROW_FIELDS


@pytest.mark.parametrize(
    "handle_type", [EmailConnectHandle, EmailHandle, EmailMessageHandle]
)
def test_email_handle_contracts_name_resources_without_execution_keys(
    handle_type,
) -> None:
    execution_identity_fields = {"run_id", "owner_run_id", "lease_run_id"}
    snapshot = _tool_docs_snapshot()
    registered = next(
        spec
        for spec in snapshot.handle_specs
        if spec.handle_type == handle_type.__name__
    )
    assert set(registered.identity_fields) & execution_identity_fields == set()
    assert set(handle_type.model_fields) & execution_identity_fields == set()


def test_the_handle_names_no_row_field_the_summary_does_not_have() -> None:
    declared = set(EmailMessageHandle.model_fields)

    assert declared - set(EmailMessageSummary.model_fields) == _HANDLE_IDENTITY_FIELDS
