"""Stable Feishu application principal and service."""

from perdura.abi.plugin.gateway import IMAccountPermissionIdentity


def feishu_permission_identity(application_id: str) -> IMAccountPermissionIdentity:
    return IMAccountPermissionIdentity(
        principal=application_id.strip(), service="https://open.feishu.cn"
    )
