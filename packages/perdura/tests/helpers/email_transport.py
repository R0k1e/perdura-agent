"""Explicit fixture credentials and actual held File admission for TLS contracts."""

from collections.abc import Mapping
from pathlib import Path
from shutil import copyfile

from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.email import (
    MaterializedEmailTransport,
    PreparedEmailCertificate,
    PreparedEmailTransport,
)
from perdura.abi.plugin.email_credentials import prepare_email_credentials
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_account_from_profile,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.infra.runtime.gateway.email_operation_port import (
    StandardEmailAdapterFactory,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import SecretBindingId

from helpers.plugin_acquisition_context import context as acquisition_context


async def configured_email_adapter(
    factory: StandardEmailAdapterFactory,
    *,
    profile: Mapping[str, object],
    secrets: Mapping[str, str],
    root: Path,
    refuse_ca: bool = False,
):
    owner = IMProfileOwner.instance()
    account = email_account_from_profile(
        instance_id=LOCAL_INSTANCE_ID,
        owner=owner,
        name=str(profile.get("name") or "main"),
        profile=profile,
    )
    bindings = {
        name: SecretBindingMetadata(
            name=name,
            owner=owner,
            binding_identity=SecretBindingId(f"tls-fixture-{name}"),
        )
        for name in secrets
    }
    selection = PreparedEmailTransport(
        account=account,
        email_address=account.account_identity,
        service=EmailServiceIdentity.model_validate_json(account.service_identity),
        ca_cert_path=str(profile.get("ca_cert_path") or ""),
        credentials=prepare_email_credentials(profile, bindings),
    )
    resolver = SecretResolver(secrets.get, binding_metadata=bindings.get)
    home = None
    if refuse_ca:
        home = root.parent / "fixture-home"
        protected_ca = home / ".ssh" / "ca.pem"
        protected_ca.parent.mkdir(parents=True)
        copyfile(selection.ca_cert_path, protected_ca)
        selection = selection.model_copy(update={"ca_cert_path": str(protected_ca)})
    async with acquisition_context(
        root,
        home=home,
        approval=ApprovalPolicy.NEVER if refuse_ca else ApprovalPolicy.ON_REQUEST,
    ) as (ctx, current):
        certificate = None
        if selection.ca_cert_path:
            target = await ctx.prepare_host_resource_target(
                selection.ca_cert_path, required_access=FileAccess.READ_ONLY
            )
            certificate = PreparedEmailCertificate(
                selection.ca_cert_path, target, target.observe_route()
            )
        try:
            data = None
            if certificate is not None:
                if not refuse_ca:
                    current.grant(certificate.requirement)
                async with ctx.admit_filesystem_route(
                    certificate.source, required_access=FileAccess.READ_ONLY
                ) as route:
                    data = certificate.capture(route)
            created = factory.create(
                transport=MaterializedEmailTransport(
                    selection,
                    resolver,
                    certificate.selection if certificate is not None else None,
                    data,
                )
            )
            return created.adapter, tuple(
                str(binding.name) for binding in selection.credentials.bindings
            )
        finally:
            if certificate is not None:
                certificate.source.close()
