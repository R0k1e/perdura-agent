"""Stamp messaging provenance at native configuration writers without values reads."""

from collections.abc import Mapping
from dataclasses import dataclass, field

from perdura.abi.plugin.credential_admission import (
    MessagingCredentialAdmission,
    MessagingCredentialAdmissionOrigin,
    MessagingCredentialFieldBinding,
    VerifiedMessagingCredentialRevision,
)
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.messaging_identity import email_account_from_profile
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.primitive.identities import InstanceId, SecretRevision


@dataclass(frozen=True, repr=False)
class VerifiedMessagingProfile:
    """Transient evidence carried only by the successful provider finalizer."""

    platform: str
    profile_name: str
    owner: IMProfileOwner
    account_identity: str
    service_identity: str
    verified_fields: tuple[tuple[str, str], ...] = field(repr=False)
    authenticated_credential_fields: tuple[str, ...]


def require_verified_profile_source(
    proof: VerifiedMessagingProfile | None,
    *,
    platform: str,
    owner: IMProfileOwner,
    configuration: IMPluginConfig,
) -> None:
    """Compare the exact authenticated input before credential lifting."""
    if proof is None:
        return
    profiles = tuple(p for p in configuration.profiles if p.name == proof.profile_name)
    if (
        proof.platform != platform
        or proof.owner != owner
        or len(profiles) != 1
        or tuple(sorted(profiles[0].fields.items())) != proof.verified_fields
        or profiles[0].account_identity is None
        or profiles[0].account_identity.principal != proof.account_identity
        or profiles[0].account_identity.service != proof.service_identity
        or not proof.authenticated_credential_fields
        or not set(proof.authenticated_credential_fields).issubset(profiles[0].fields)
    ):
        raise PermissionError("Authenticated messaging input changed before admission")


def messaging_credential_admissions(
    *,
    instance_id: InstanceId,
    platform: str,
    owner: IMProfileOwner,
    current: IMPluginConfig,
    original: IMPluginConfig,
    original_admissions: tuple[MessagingCredentialAdmission, ...],
    bindings: Mapping[str, tuple[SecretBindingMetadata, SecretRevision]],
    operator: bool,
    authenticated_profile: VerifiedMessagingProfile | None,
) -> tuple[MessagingCredentialAdmission, ...]:
    """Retain exact original facts or stamp the actual Host writer's new bundle."""
    retained: list[MessagingCredentialAdmission] = []
    for profile in current.profiles:
        identity = profile.account_identity
        if platform == "email":
            account = email_account_from_profile(
                instance_id=instance_id,
                owner=owner,
                name=profile.name,
                profile={**profile.fields, **profile.secret_refs},
            )
        elif identity is None:
            continue
        else:
            account = MessagingAccountPermissionObject(
                instance_id=instance_id,
                owner=owner,
                platform=platform,
                profile_name=profile.name,
                account_identity=identity.principal,
                service_identity=identity.service,
            )
        credentials: list[MessagingCredentialFieldBinding] = []
        revisions: list[VerifiedMessagingCredentialRevision] = []
        for field_name, reference in sorted(profile.secret_refs.items()):
            selected = bindings.get(str(reference.name))
            if selected is None:
                raise ValueError("Messaging credential has no actual binding metadata")
            metadata, revision = selected
            credentials.append(
                MessagingCredentialFieldBinding(field_name=field_name, binding=metadata)
            )
            revisions.append(
                VerifiedMessagingCredentialRevision(
                    field_name=field_name, revision=revision
                )
            )
        exact_original = next((p for p in original.profiles if p == profile), None)
        previous = next(
            (
                admission
                for admission in original_admissions
                if exact_original is not None
                and admission.account == account
                and admission.credentials == tuple(credentials)
            ),
            None,
        )
        proof = authenticated_profile
        if proof is not None and proof.profile_name == profile.name:
            if (
                proof.platform != platform
                or proof.owner != owner
                or proof.account_identity != account.account_identity
                or proof.service_identity != account.service_identity
                or not set(proof.authenticated_credential_fields).issubset(
                    profile.secret_refs
                )
            ):
                raise PermissionError("Authenticated messaging account changed")
            retained.append(
                MessagingCredentialAdmission(
                    account=account,
                    origin=MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP,
                    credentials=tuple(credentials),
                    authenticated_credential_fields=proof.authenticated_credential_fields,
                    verified_revisions=tuple(
                        revision
                        for revision in revisions
                        if revision.field_name in proof.authenticated_credential_fields
                    ),
                )
            )
        elif previous is not None:
            # Keep the original authentication revision evidence, even if stale.
            retained.append(previous)
        elif operator:
            retained.append(
                MessagingCredentialAdmission(
                    account=account,
                    origin=MessagingCredentialAdmissionOrigin.OPERATOR_WRITER,
                    credentials=tuple(credentials),
                )
            )
    return tuple(retained)
