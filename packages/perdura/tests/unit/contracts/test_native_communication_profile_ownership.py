"""Transport identity follows actual declared profile ownership."""

import pytest
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.email import (
    EmailConnection,
    EmailExecutionOwner,
    email_connection_identity,
)
from perdura.abi.plugin.im_profile import resolve_im_profile_owner
from perdura.abi.plugin.messaging_identity import email_account_from_profile
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId, OperationId, RunId
from pydantic import ValidationError

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


def test_inherited_profile_uses_its_actual_source_context():
    source = PluginConfigValueSource(
        field_name="profiles",
        entry_key="mail",
        owner_kind=OwnerScopeKind.CONTEXT,
        context_origin=ContextRevision(context_id=ContextId("ancestor"), revision=3),
    )
    assert resolve_im_profile_owner((source,), name="mail") == IMProfileOwner.context(
        ContextId("ancestor")
    )
    with pytest.raises(ValueError):
        resolve_im_profile_owner((), name="mail")
    with pytest.raises(ValueError):
        resolve_im_profile_owner((source, source), name="mail")


def test_instance_transport_owner_requires_explicit_instance_provenance():
    source = PluginConfigValueSource(
        field_name="profiles", entry_key="mail", owner_kind=OwnerScopeKind.INSTANCE
    )
    assert resolve_im_profile_owner((source,), name="mail") == IMProfileOwner.instance()
    with pytest.raises(ValueError):
        resolve_im_profile_owner(
            (source.model_copy(update={"owner_kind": OwnerScopeKind.CONTEXT}),),
            name="mail",
        )


def test_same_email_profile_name_has_distinct_owner_identity_and_cannot_be_substituted():
    first = IMProfileOwner.context(ContextId("first"))
    second = IMProfileOwner.context(ContextId("second"))
    identity = email_connection_identity(
        first,
        "mail",
        _EMAIL_EXECUTION_OWNER,
        acquisition_id=OperationId("email-acquire"),
    )
    assert identity != email_connection_identity(
        second,
        "mail",
        _EMAIL_EXECUTION_OWNER,
        acquisition_id=OperationId("email-acquire"),
    )
    connection = EmailConnection(
        execution=_EMAIL_EXECUTION_OWNER,
        connection_id=identity,
        owner=first,
        name="mail",
        email_address="first@example.test",
        acquisition_id=OperationId("email-acquire"),
        credential_selection=SecretMaterializationRequest(
            bindings=(),
            account=email_account_from_profile(
                instance_id=LOCAL_INSTANCE_ID,
                owner=first,
                name="mail",
                profile={
                    "email_address": "first@example.test",
                    "imap_host": "imap.example.test",
                    "smtp_host": "smtp.example.test",
                    "imap_port": 993,
                    "smtp_port": 465,
                    "imap_security": "tls",
                    "smtp_security": "tls",
                },
            ),
        ),
    )
    assert connection.owner == first
    with pytest.raises(ValidationError):
        EmailConnection.model_validate(
            {**connection.model_dump(mode="python"), "owner": second}
        )
