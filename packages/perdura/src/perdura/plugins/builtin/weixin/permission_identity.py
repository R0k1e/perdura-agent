"""Stable Weixin principal and API/media service endpoints."""

from perdura.abi.plugin.gateway import IMAccountPermissionIdentity
from pydantic import BaseModel, ConfigDict


def normalize_https_base_url(url: str) -> str:
    stripped_url = url.strip().rstrip("/")
    if not stripped_url or stripped_url.startswith(("http://", "https://")):
        return stripped_url
    return f"https://{stripped_url}"


class WeixinPermissionService(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    api: str
    media: str


def weixin_permission_identity(
    account_id: str, base_url: str, cdn_base_url: str
) -> IMAccountPermissionIdentity:
    service = WeixinPermissionService(
        api=normalize_https_base_url(base_url),
        media=normalize_https_base_url(cdn_base_url),
    )
    return IMAccountPermissionIdentity(
        principal=account_id.strip(), service=service.model_dump_json()
    )
