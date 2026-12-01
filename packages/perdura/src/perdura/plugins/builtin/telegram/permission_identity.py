"""Stable Telegram principal and service, shared by intent and live adapter."""

from perdura.abi.plugin.gateway import IMAccountPermissionIdentity

TELEGRAM_SERVICE_ORIGIN = "https://api.telegram.org"


def telegram_permission_identity(credential: str) -> IMAccountPermissionIdentity:
    principal, separator, _ = credential.partition(":")
    if not separator or not principal.isascii() or not principal.isdigit():
        raise ValueError(
            "Telegram profile does not contain a valid public bot identity"
        )
    return IMAccountPermissionIdentity(
        principal=principal, service=TELEGRAM_SERVICE_ORIGIN
    )
