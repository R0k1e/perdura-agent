"""Synthetic exact account and binding facts for durable envelope boundaries."""

from perdura.abi.plugin.messaging_identity import email_account_from_profile
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.primitive.identities import InstanceId, SecretBindingId, SecretName


def email_delivery_account(
    address: str = "sender@example.test",
    *,
    owner: IMProfileOwner | None = None,
) -> MessagingAccountPermissionObject:
    return email_account_from_profile(
        instance_id=InstanceId("local"),
        owner=IMProfileOwner.instance() if owner is None else owner,
        name="main",
        profile={
            "email_address": address,
            "smtp_host": "smtp.example.test",
            "smtp_port": 587,
            "smtp_security": "starttls",
            "imap_host": "imap.example.test",
            "imap_port": 993,
            "imap_security": "tls",
        },
    )


def email_delivery_credentials(
    account: MessagingAccountPermissionObject,
) -> SecretMaterializationRequest:
    return SecretMaterializationRequest(
        account=account,
        bindings=tuple(
            SecretBindingMetadata(
                name=SecretName(name),
                owner=account.owner,
                binding_identity=SecretBindingId(f"delivery-fixture-{name}"),
            )
            for name in ("email-user", "email-password")
        ),
    )
