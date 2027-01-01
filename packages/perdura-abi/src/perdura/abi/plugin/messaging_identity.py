"""Canonical IM identity projection from admitted provider configuration."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.plugin.credential_admission import (
    MessagingCredentialAdmission,
    authenticated_setup_proof_holds,
)
from perdura.abi.plugin.email_credentials import MICROSOFT_SIGN_IN_KIND
from perdura.abi.plugin.gateway import IMOperationPort, gateway_profile_id
from perdura.abi.plugin.im_profile import (
    IMPluginConfig,
    IMPluginProfileConfig,
    resolve_im_profile,
    resolve_im_profile_owner,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.runtime_settings import ScopedToolRuntimeConfigServicePort
from perdura.primitive.email_identity import canonical_email_mailbox
from perdura.primitive.identities import ContextId, InstanceId, SecretRevision
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from perdura.abi.execution.context import StepKernelCtx
    from perdura.abi.plugin.email import EmailOperationContext


@runtime_checkable
class _CredentialAdmissionSource(Protocol):
    @property
    def credential_admissions(self) -> tuple[MessagingCredentialAdmission, ...]: ...


def _setup_admission_matches(
    admissions: tuple[MessagingCredentialAdmission, ...],
    account: MessagingAccountPermissionObject,
    profile: IMPluginProfileConfig | None,
    owner_context_id: str,
    current_revisions: Mapping[str, SecretRevision],
) -> bool:
    """True only when one admission still proves this exact profile and account.

    ``current_revisions`` are the Context's actual secret bindings by name; an
    admission is never judged against its own recorded revisions.
    """

    return any(
        authenticated_setup_proof_holds(
            account=account,
            profile=profile,
            admission=admission,
            owner_context_id=owner_context_id,
            current_revisions=current_revisions,
        )
        for admission in admissions
    )


async def read_im_profiles(
    ctx: StepKernelCtx,
    platform: str,
) -> tuple[ScopedToolRuntimeConfigServicePort, IMPluginConfig]:
    service = await ctx.resolve_runtime_config(platform)
    if not isinstance(service, ScopedToolRuntimeConfigServicePort):
        raise TypeError("IM identity requires scoped runtime configuration")
    return service, IMPluginConfig.model_validate(
        service.read_plugin_config_payload(platform)
    )


async def resolve_im_account(
    ctx: StepKernelCtx,
    *,
    platform: str,
    name: str,
) -> MessagingAccountPermissionObject:
    """Resolve identity metadata; callers authorize before reading account data."""
    service, config = await read_im_profiles(ctx, platform)
    matches = tuple(
        profile
        for profile in config.profiles
        if profile.name == name and profile.enabled
    )
    if len(matches) != 1:
        raise ValueError("IM authority requires one enabled canonical profile")
    owner = resolve_im_profile_owner(
        service.read_plugin_config_value_sources(), name=name
    )
    identity = matches[0].account_identity
    if identity is None:
        raise PermissionError(
            "IM account authorization requires its public authenticated identity"
        )
    return MessagingAccountPermissionObject(
        instance_id=ctx.instance_id,
        owner=owner,
        platform=platform,
        profile_name=name,
        account_identity=identity.principal,
        service_identity=identity.service,
    )


class EmailServiceIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    smtp_host: str | None = Field(default=None, min_length=1)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_security: str | None = None
    imap_host: str = Field(min_length=1)
    imap_port: int = Field(ge=1, le=65535)
    imap_security: str


def email_service_identity(profile: Mapping[str, object]) -> EmailServiceIdentity:
    imap_host = str(profile.get("imap_host") or "").strip().lower()
    imap_port = int(str(profile.get("imap_port") or "0"))
    imap_security = str(profile.get("imap_security") or "tls").lower()
    # Retain the service identity recorded by existing profile admissions.
    if profile.get("sign_in_kind") == MICROSOFT_SIGN_IN_KIND and not profile.get(
        "smtp_host"
    ):
        return EmailServiceIdentity(
            imap_host=imap_host, imap_port=imap_port, imap_security=imap_security
        )
    return EmailServiceIdentity(
        smtp_host=str(profile.get("smtp_host") or "").strip().lower(),
        smtp_port=int(str(profile.get("smtp_port") or "0")),
        smtp_security=str(profile.get("smtp_security") or "starttls").lower(),
        imap_host=imap_host,
        imap_port=imap_port,
        imap_security=imap_security,
    )


def email_account_from_profile(
    *,
    instance_id: InstanceId,
    owner: IMProfileOwner,
    name: str,
    profile: Mapping[str, object],
) -> MessagingAccountPermissionObject:
    """Project the configured mailbox and service."""
    canonical_address = canonical_email_mailbox(str(profile.get("email_address") or ""))
    endpoint = email_service_identity(profile)
    return MessagingAccountPermissionObject(
        instance_id=instance_id,
        owner=owner,
        platform="email",
        profile_name=name,
        account_identity=canonical_address,
        service_identity=endpoint.model_dump_json(),
    )


def resolve_email_account(
    *,
    instance_id: InstanceId,
    context: EmailOperationContext,
    name: str,
    email_address: str,
) -> MessagingAccountPermissionObject:
    profile = resolve_im_profile(
        context.config.read_plugin_config_payload("email"),
        name,
        platform="email",
        context="email.permission_identity",
    )
    account = email_account_from_profile(
        instance_id=instance_id, owner=context.owner, name=name, profile=profile
    )
    if account.account_identity != canonical_email_mailbox(email_address):
        raise ValueError("Email connection differs from its current account profile")
    return account


async def owns_setup_counterpart(
    ctx: StepKernelCtx, account: MessagingAccountPermissionObject, counterpart_id: str
) -> bool:
    """Prove one exact setup person's conversation from current owner metadata."""
    if not _has_setup_person(account, ctx.context_id):
        return False
    service, config = await read_im_profiles(ctx, account.platform)

    def revisions() -> Mapping[str, SecretRevision]:
        return require_run_owned_operations(ctx).context_secret_revisions()

    def setup_person(
        candidate: MessagingAccountPermissionObject, conversation_id: str
    ) -> str | None:
        return require_run_owned_operations(
            ctx
        ).messaging.setup_person_for_conversation(candidate, conversation_id)

    return setup_counterpart_is_owned(
        account,
        counterpart_id,
        owner_context_id=ctx.context_id,
        service=service,
        config=config,
        current_revisions=revisions,
        setup_person_for_conversation=setup_person,
    )


def _has_setup_person(
    account: MessagingAccountPermissionObject, owner_context_id: ContextId
) -> bool:
    return (
        account.owner == IMProfileOwner.context(owner_context_id)
        and account.platform != "email"
    )


def setup_counterpart_is_owned(
    account: MessagingAccountPermissionObject,
    counterpart_id: str,
    *,
    owner_context_id: ContextId,
    service: ScopedToolRuntimeConfigServicePort,
    config: IMPluginConfig,
    current_revisions: Callable[[], Mapping[str, SecretRevision]],
    setup_person_for_conversation: Callable[
        [MessagingAccountPermissionObject, str], str | None
    ],
) -> bool:
    """Whether the Context that set this account up owns this conversation.

    ``current_revisions`` reads the Context's actual secret bindings by name.
    """

    if not _has_setup_person(account, owner_context_id):
        return False
    if not isinstance(service, _CredentialAdmissionSource):
        return False
    profile = next(
        (
            item
            for item in config.profiles
            if item.name == account.profile_name and item.enabled
        ),
        None,
    )
    admitted = tuple(
        item for item in service.credential_admissions if item.account == account
    )
    if not admitted:
        return False
    if not _setup_admission_matches(
        admitted,
        account,
        profile,
        str(owner_context_id),
        current_revisions(),
    ):
        return False
    principal = next(
        (
            profile.setup_principal
            for profile in config.profiles
            if profile.name == account.profile_name and profile.enabled
        ),
        "",
    )
    if not principal:
        return False
    if principal == counterpart_id:
        return True
    return setup_person_for_conversation(account, counterpart_id) == principal


class BoundAccountSource(Protocol):
    """What names the connected account of one profile."""

    @property
    def instance_id(self) -> InstanceId: ...

    @property
    def im_operations(self) -> IMOperationPort: ...


def resolve_bound_im_account(
    ctx: BoundAccountSource, *, owner: IMProfileOwner, platform: str, name: str
) -> MessagingAccountPermissionObject:
    identity = ctx.im_operations.bound_account_permission_identity(
        profile_id=gateway_profile_id(owner, platform, name), owner=owner
    )
    return MessagingAccountPermissionObject(
        instance_id=ctx.instance_id,
        owner=owner,
        platform=platform,
        profile_name=name,
        account_identity=identity.principal,
        service_identity=identity.service,
    )
