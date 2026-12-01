"""A submitted credential is accepted, then persisted before it can be committed.

Every secret-capable surface takes plaintext — that is what `SecretArg` says, and
a normalizer that refused it would overturn the contract one layer down. What is
forbidden is persisting the value. The gateway editor used to do neither: it
dropped a submitted credential silently, so an operator's input disappeared
without a word and the connection stayed unconfigured.
"""

from __future__ import annotations

import pytest
from perdura.abi.plugin.configuration import PluginConfigCredentialReference
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMCapability,
    IMMediaKind,
    IMProviderSpec,
    IMSetupField,
    IMSetupMode,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.security import (
    SECRET_PLACEHOLDER_PREFIX,
    OpaqueSecretRef,
    contains_secret_placeholder,
    secret_placeholder,
)
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider

_PLAINTEXT = "supplied-inline"


def _spec() -> IMProviderSpec:
    return IMProviderSpec(
        delivery_policy=DeliveryPolicy(
            timeout_seconds=30.0, max_attempts=3, backoff_seconds=(2.0, 5.0)
        ),
        platform="email",
        connect_tool_name="connect",
        connect_description="x",
        connect_signature="connect(name: str)",
        capabilities=frozenset({IMCapability.OUTBOUND_SEND}),
        supported_media=frozenset({IMMediaKind.FILE}),
        setup_hint="x",
        setup_mode=IMSetupMode.IMAP_SMTP,
        setup_fields=(
            IMSetupField(key="imap_host", label="IMAP host", required=True),
            IMSetupField(key="password", label="Password", required=True, secret=True),
        ),
        user_instructions=("a",),
        agent_actions=("b",),
    )


class _SpecSource:
    def require_gateway_spec(self, platform: str) -> IMProviderSpec:
        del platform
        return _spec()


def _provider() -> IMPluginConfigProvider:
    return IMPluginConfigProvider(plugin_registry=_SpecSource())


def _manifest() -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "email",
            "version": "1.0.0",
            "description": "d",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )


def _submission_with_inline_credential() -> dict[str, object]:
    return {
        "profiles": [
            {
                "enabled": True,
                "name": "main",
                "fields": {"imap_host": "127.0.0.1", "password": _PLAINTEXT},
                "secret_refs": {},
            }
        ]
    }


def test_a_submitted_credential_is_lifted_out_rather_than_dropped() -> None:
    normalization = _provider().normalize(
        manifest=_manifest(), values=_submission_with_inline_credential()
    )

    assert [
        (item.entry_name, item.field_name, item.plaintext)
        for item in normalization.credentials
    ] == [("main", "password", _PLAINTEXT)]

    profile = normalization.payload["profiles"][0]
    assert profile["fields"] == {"imap_host": "127.0.0.1"}
    assert profile["secret_refs"] == {}
    assert _PLAINTEXT not in str(normalization.payload)


def test_a_submission_missing_a_required_field_is_refused() -> None:
    """Dropping the input silently was the old defect; storing it half is another.

    A connection with no credential at all — neither inline nor by reference —
    is not a connection this store can hold, so normalization says so instead of
    shaping a record that reads back as unusable.
    """

    with pytest.raises(ValueError) as failure:
        _provider().normalize(
            manifest=_manifest(),
            values={
                "profiles": [
                    {
                        "enabled": True,
                        "name": "main",
                        "fields": {"imap_host": "127.0.0.1"},
                        "secret_refs": {},
                    }
                ]
            },
        )

    message = str(failure.value)
    assert "missing=['password']" in message
    assert "name='main'" in message


def test_the_package_names_a_persisted_credential_inside_its_own_entry() -> None:
    """A flat placement would put the reference where no reader looks for it."""

    normalization = _provider().normalize(
        manifest=_manifest(), values=_submission_with_inline_credential()
    )

    named = _provider().apply_credential_references(
        payload=normalization.payload,
        references=(
            PluginConfigCredentialReference(
                field_name="password",
                entry_name="main",
                secret_name="plugin.email.task.task-1.main.password",  # pragma: allowlist secret
            ),
        ),
    )

    profile = named["profiles"][0]
    assert profile["secret_refs"] == {
        "password": OpaqueSecretRef(
            name="plugin.email.task.task-1.main.password"
        ).model_dump(mode="json")
    }
    assert profile["fields"] == {"imap_host": "127.0.0.1"}
    assert _PLAINTEXT not in str(named)


def test_a_reference_for_another_entry_leaves_this_one_alone() -> None:
    normalization = _provider().normalize(
        manifest=_manifest(),
        values={
            "profiles": [
                {
                    "enabled": True,
                    "name": "main",
                    "fields": {"imap_host": "a", "password": _PLAINTEXT},
                    "secret_refs": {},
                },
                {
                    "enabled": True,
                    "name": "archive",
                    "fields": {"imap_host": "b", "password": _PLAINTEXT},
                    "secret_refs": {},
                },
            ]
        },
    )

    named = _provider().apply_credential_references(
        payload=normalization.payload,
        references=(
            PluginConfigCredentialReference(
                field_name="password",
                entry_name="archive",
                secret_name="archive-secret",  # pragma: allowlist secret
            ),
        ),
    )

    named_profiles = named["profiles"]
    assert isinstance(named_profiles, list)
    by_name = {profile["name"]: profile for profile in named_profiles}
    assert by_name["main"]["secret_refs"] == {}
    assert set(by_name["archive"]["secret_refs"]) == {"password"}


def test_a_supplied_reference_survives_normalization() -> None:
    """An Agent that stored the value itself already holds the reference."""

    stored = OpaqueSecretRef(name="mail-password").model_dump(mode="json")
    normalization = _provider().normalize(
        manifest=_manifest(),
        values={
            "profiles": [
                {
                    "enabled": True,
                    "name": "main",
                    "fields": {"imap_host": "127.0.0.1"},
                    "secret_refs": {"password": stored},
                }
            ]
        },
    )

    assert normalization.credentials == ()
    assert normalization.payload["profiles"][0]["secret_refs"] == {"password": stored}


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_credential_is_not_mistaken_for_a_submission(blank: str) -> None:
    """An untouched credential field is blank; it must not overwrite the stored one."""

    stored = OpaqueSecretRef(name="mail-password").model_dump(mode="json")
    normalization = _provider().normalize(
        manifest=_manifest(),
        values={
            "profiles": [
                {
                    "enabled": True,
                    "name": "main",
                    "fields": {"imap_host": "127.0.0.1", "password": blank},
                    "secret_refs": {"password": stored},
                }
            ]
        },
    )

    assert normalization.credentials == ()
    assert normalization.payload["profiles"][0]["secret_refs"] == {"password": stored}


def test_the_placeholder_form_is_a_sink_guard_not_a_committed_value() -> None:
    """The string spelling survives for one purpose: spotting a leaked reference.

    It used to be what a committed configuration value carried, which is why the
    reader that resolves owner-scoped secrets could not recognize one.
    """

    normalization = _provider().normalize(
        manifest=_manifest(), values=_submission_with_inline_credential()
    )
    named = _provider().apply_credential_references(
        payload=normalization.payload,
        references=(
            PluginConfigCredentialReference(
                field_name="password",
                entry_name="main",
                secret_name="mail-password",  # pragma: allowlist secret
            ),
        ),
    )

    assert SECRET_PLACEHOLDER_PREFIX not in str(named)
    # The guard that keeps a reference out of a shell sink still recognizes one.
    assert contains_secret_placeholder(secret_placeholder("mail-password"))
    assert not contains_secret_placeholder(named)
