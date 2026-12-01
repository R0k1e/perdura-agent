"""Host-authored admission of an exact messaging credential bundle."""

from collections.abc import Mapping
from enum import StrEnum
from typing import Self

from perdura.abi.plugin.email_credentials import (
    MICROSOFT_SIGN_IN_FIELD,
    MICROSOFT_SIGN_IN_KIND,
)
from perdura.abi.plugin.im_profile import IMPluginProfileConfig
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.primitive.identities import SecretRevision
from pydantic import BaseModel, ConfigDict, Field, model_validator


class MessagingCredentialAdmissionOrigin(StrEnum):
    OPERATOR_WRITER = "operator_writer"
    AUTHENTICATED_SETUP = "authenticated_setup"


class MessagingCredentialFieldBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str = Field(min_length=1)
    binding: SecretBindingMetadata


class VerifiedMessagingCredentialRevision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    field_name: str = Field(min_length=1)
    revision: SecretRevision


class MessagingCredentialAdmission(BaseModel):
    """A native configuration record's provenance, never Agent input."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account: MessagingAccountPermissionObject
    origin: MessagingCredentialAdmissionOrigin
    credentials: tuple[MessagingCredentialFieldBinding, ...]
    authenticated_credential_fields: tuple[str, ...] = ()
    # Value revisions invalidate authentication evidence, not permission identity.
    verified_revisions: tuple[VerifiedMessagingCredentialRevision, ...] | None = None

    @property
    def is_account_setup_proof(self) -> bool:
        return (
            self.origin is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
            and bool(self.authenticated_credential_fields)
            and (
                self.account.platform != "email"
                or self.authenticated_credential_fields == (MICROSOFT_SIGN_IN_FIELD,)
            )
        )

    @model_validator(mode="after")
    def require_exact_credential_fields(self) -> Self:
        fields = tuple(item.field_name for item in self.credentials)
        if len(fields) != len(set(fields)):
            raise ValueError("Messaging admission repeats a credential field")
        if self.verified_revisions is not None:
            verified = tuple(item.field_name for item in self.verified_revisions)
            if len(verified) != len(set(verified)) or not set(verified).issubset(
                fields
            ):
                raise ValueError(
                    "Authentication evidence must name selected credential fields"
                )
            authenticated = self.authenticated_credential_fields
            if len(authenticated) != len(set(authenticated)) or not set(
                authenticated
            ).issubset(verified):
                raise ValueError(
                    "Authenticated credential fields require exact revision evidence"
                )
        elif self.authenticated_credential_fields:
            raise ValueError(
                "Authenticated credential fields have no revision evidence"
            )
        if (
            self.origin is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
            and self.verified_revisions is None
        ):
            raise ValueError("Authenticated setup requires binding revision evidence")
        if (
            self.origin is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
            and not self.authenticated_credential_fields
        ):
            raise ValueError(
                "Authenticated setup must identify its actual credential fields"
            )
        return self


def authenticated_setup_proof_holds(
    *,
    account: MessagingAccountPermissionObject,
    profile: IMPluginProfileConfig | None,
    admission: MessagingCredentialAdmission | None,
    owner_context_id: str,
    current_revisions: Mapping[str, SecretRevision],
) -> bool:
    """Whether this exact profile, admission, and revision still prove the account.

    A selected admission, an operator-written configuration, credential bytes,
    or a profile name are not proof. The enabled profile's public identity and
    service must be the account, its credential references must be the admitted
    fields, and those bindings must still be the verified revisions owned by
    this Context.
    """

    identity = None if profile is None else profile.account_identity
    if (
        profile is None
        or not profile.enabled
        or profile.name != account.profile_name
        or identity is None
        or identity.principal != account.account_identity
        or identity.service != account.service_identity
        or account.owner.scope is not OwnerScopeKind.CONTEXT
        or account.owner.owner_id != owner_context_id
        or admission is None
        or not admission.is_account_setup_proof
        or admission.account != account
        or (
            account.platform == "email"
            and profile.fields.get("sign_in_kind") != MICROSOFT_SIGN_IN_KIND
        )
    ):
        return False
    credentials = {item.field_name: item.binding for item in admission.credentials}
    verified = {
        item.field_name: item.revision for item in admission.verified_revisions or ()
    }
    for field_name in admission.authenticated_credential_fields:
        binding = credentials.get(field_name)
        expected = verified.get(field_name)
        reference = profile.secret_refs.get(field_name)
        if binding is None or expected is None or reference is None:
            return False
        if str(reference.name) != str(binding.name):
            return False
        if (
            binding.owner.scope is not OwnerScopeKind.CONTEXT
            or binding.owner.owner_id != owner_context_id
        ):
            return False
        if current_revisions.get(str(binding.name)) != expected:
            return False
    return True
