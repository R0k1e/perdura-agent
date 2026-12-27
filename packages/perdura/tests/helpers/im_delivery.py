"""Explicit synthetic SDK account identity for delivery boundary fixtures."""

from perdura.abi.plugin.gateway import GatewayProfileId, IMAccountPermissionIdentity
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.kernel.communication.messages import PreparedAccountDeliveryBinding
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId


def connected_for_delivery(
    context_id: ContextId, profile_id: GatewayProfileId, owner: IMProfileOwner
) -> bool:
    """These provider doubles are connected before the first send."""
    return False


def prepared_im_delivery_binding(
    *,
    owner: IMProfileOwner,
    platform: str,
    name: str,
    identity: IMAccountPermissionIdentity,
) -> PreparedAccountDeliveryBinding:
    return PreparedAccountDeliveryBinding(
        account=MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=owner,
            platform=platform,
            profile_name=name,
            account_identity=identity.principal,
            service_identity=identity.service,
        )
    )


def require_fixture_im_account(
    account: object,
    identity: IMAccountPermissionIdentity,
) -> None:
    if not isinstance(account, MessagingAccountPermissionObject):
        raise AssertionError("The synthetic SDK requires a prepared account")
    assert account.account_identity == identity.principal
    assert account.service_identity == identity.service
