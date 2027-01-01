"""Typed Resource aggregate error domain."""

from perdura.primitive.identities import ResourceId


class ResourceError(ValueError):
    pass


class ResourceNotRegistered(ResourceError):
    def __init__(
        self,
        *,
        resource_id: ResourceId,
        scope: str,
        location: str = "ResourceState.require",
        context: str = "",
    ) -> None:
        context_suffix = f" {context}" if context else ""
        super().__init__(
            f"{location}: Resource is not registered in the owning scope; "
            f"resource_id={resource_id!r} scope={scope!r}{context_suffix}"
        )


class ResourceAccessDenied(ResourceError):
    def __init__(self, *, scope: str, reason: str) -> None:
        super().__init__(
            f"Resource write access is denied; scope={scope!r} reason={reason!r}"
        )


class ResourceCorrupt(ResourceError):
    pass


class ResourceContentLost(ResourceCorrupt):
    """The file of saved content is gone."""

    def __init__(self, locator: str) -> None:
        super().__init__(
            f"The saved content is lost: its file is gone; locator={locator!r}"
        )


__all__ = [
    "ResourceAccessDenied",
    "ResourceContentLost",
    "ResourceCorrupt",
    "ResourceError",
    "ResourceNotRegistered",
]
