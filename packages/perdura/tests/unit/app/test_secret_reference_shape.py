"""A stored secret has one representation in any configuration value.

Four spellings used to coexist — this model, a separate MCP model discriminating
on a different value, a placeholder string, and a bare name inside a gateway
profile — and the extractor that decides which secrets an owner-scoped
configuration needs recognized exactly one of them. Every other consumer
received an empty map and then used the unresolved reference as the credential.
"""

from __future__ import annotations

import pytest
from perdura.abi.plugin.runtime_settings import MCPServerConfig, MCPTextValue
from perdura.abi.plugin.security import ConfigValueKind, OpaqueSecretRef
from perdura.app.plugin_host.runtime_config_binding import opaque_secret_names
from pydantic import ValidationError


def test_one_vocabulary_discriminates_a_configuration_value() -> None:
    assert ConfigValueKind.TEXT.value == "text"
    assert OpaqueSecretRef(name="x").kind is ConfigValueKind.OPAQUE_SECRET_REF


def test_an_mcp_env_entry_is_text_or_a_reference() -> None:
    config = MCPServerConfig.model_validate(
        {
            "name": "search",
            "command": "run",
            "args": [],
            "env": {
                "MODE": {"kind": "text", "value": "restored"},
                "API_KEY": {"kind": "opaque_secret_ref", "name": "release_api_key"},
            },
        }
    )

    assert isinstance(config.env["MODE"], MCPTextValue)
    assert isinstance(config.env["API_KEY"], OpaqueSecretRef)


def test_the_removed_spelling_is_rejected_rather_than_reinterpreted() -> None:
    with pytest.raises(ValidationError):
        MCPServerConfig.model_validate(
            {
                "name": "search",
                "command": "run",
                "args": [],
                "env": {"API_KEY": {"kind": "opaque_ref", "name": "release_api_key"}},
            }
        )


def test_a_reference_name_is_never_empty() -> None:
    with pytest.raises(ValidationError):
        OpaqueSecretRef(name="")


def test_one_extractor_finds_references_wherever_they_appear() -> None:
    """An MCP env entry and a gateway profile field answer to the same reader."""

    payload = {
        "servers": [
            {
                "name": "search",
                "env": {
                    "API_KEY": OpaqueSecretRef(name="mcp-key").model_dump(mode="json")
                },
            }
        ],
        "profiles": [
            {
                "name": "main",
                "fields": {"email_address": "agent@example.test"},
                "secret_refs": {
                    "password": OpaqueSecretRef(name="mail-password").model_dump(
                        mode="json"
                    )
                },
            }
        ],
    }

    assert sorted(opaque_secret_names(payload)) == ["mail-password", "mcp-key"]


def test_a_plain_string_is_never_mistaken_for_a_reference() -> None:
    assert opaque_secret_names({"password": "${perdura.secret:x}"}) == frozenset()
    assert opaque_secret_names({"password": "mail-password"}) == frozenset()
