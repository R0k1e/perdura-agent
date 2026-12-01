"""What a Task holds open that its namespace does not reference.

A host-resident driver is the authority for the sessions it holds. A Task's
published namespace is the authority for what the Task references. A session
in the first that no Handle binding of the second names has no reference left,
and the Host closes it. This is the one rule for a session a Step dropped, a
session whose opening call never returned, and a session opened by a Step
whose process was lost.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.plugin.resource_driver import HeldResource
from perdura.kernel.execution.namespace_generation import NamespaceHandleBinding


def _identity_key(handle_type: str, identity: Iterable[tuple[str, object]]) -> str:
    return (
        handle_type
        + "|"
        + "|".join(
            f"{key}={value!r}"
            for key, value in sorted(identity, key=lambda item: item[0])
        )
    )


def unreferenced_resources(
    held: Iterable[HeldResource],
    bindings: Iterable[NamespaceHandleBinding],
) -> tuple[HeldResource, ...]:
    """The held sessions no binding names, in the order they were listed.

    A binding references a session only by being a Handle of that session's
    own type with that session's own identity. A Handle that merely carries the
    same identifier, such as a locator carrying its page's ids, references
    nothing.
    """

    referenced = frozenset(
        _identity_key(binding.handle_type, binding.identity) for binding in bindings
    )
    return tuple(
        resource
        for resource in held
        if _identity_key(resource.handle_type, resource.identity) not in referenced
    )


__all__ = ["unreferenced_resources"]
