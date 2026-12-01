"""Instance Plugin Catalog facts owned by the Instance aggregate."""

from __future__ import annotations

from typing import Annotated

from perdura.abi.notice.message import (
    INTERNAL_REVALIDATION_CONTEXT,
    ExternalProtocolData,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)


class PluginCatalogPackage(BaseModel):
    """One immutable package admitted into the Instance Catalog."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    package_id: ResourceId
    manifest: PluginManifest
    admission_message_id: MessageId
    # Retained admission provenance for current and historical records. The
    # shared Catalog no longer derives visibility or binding authority from it.
    admitted_for: ContextId | None

    @model_validator(mode="after")
    def _validate_manifest_identity(self) -> PluginCatalogPackage:
        if self.manifest.name != self.name or self.manifest.version != self.version:
            raise ValueError(
                "PluginCatalogPackage manifest identity mismatch; "
                f"package_name={self.name!r} package_version={self.version!r} "
                f"manifest_name={self.manifest.name!r} "
                f"manifest_version={self.manifest.version!r}"
            )
        return self


class RefusedPluginCatalogPackage(BaseModel):
    """A stored Catalog package whose manifest the running build rejects.

    Its record keeps the manifest exactly as it was admitted. Nothing reads a
    field of it: the package is listed with the validation reason and can only
    be removed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    package_id: ResourceId
    manifest: Annotated[JsonValue, ExternalProtocolData(protocol="plugin.manifest")]
    admission_message_id: MessageId
    admitted_for: ContextId | None

    @property
    def refusal(self) -> str:
        """Why the running build rejects the stored manifest."""

        return manifest_refusal(self.manifest) or "manifest identity mismatch"


def manifest_refusal(manifest: JsonValue) -> str | None:
    """The running manifest model's reason for rejecting one stored manifest."""

    try:
        PluginManifest.model_validate(manifest, context=INTERNAL_REVALIDATION_CONTEXT)
    except ValidationError as error:
        return "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors(include_url=False)
        )
    return None


# Both forms share one persisted shape: a record whose manifest validates is a
# usable package, any other is held refused instead of refusing the store.
StoredPluginCatalogPackage = Annotated[
    PluginCatalogPackage | RefusedPluginCatalogPackage,
    Field(union_mode="left_to_right"),
]


__all__ = [
    "PluginCatalogPackage",
    "RefusedPluginCatalogPackage",
    "StoredPluginCatalogPackage",
    "manifest_refusal",
]
