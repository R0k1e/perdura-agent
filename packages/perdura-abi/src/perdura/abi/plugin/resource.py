"""Resource value types crossing the Plugin ABI."""

from typing import Annotated, NewType

from pydantic import StringConstraints

ResourceDigest = NewType(
    "ResourceDigest",
    Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")],
)
MediaType = NewType(
    "MediaType",
    Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            pattern=r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$",
        ),
    ],
)


__all__ = ["MediaType", "ResourceDigest"]
