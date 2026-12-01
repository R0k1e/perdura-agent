"""Find and fill the secret references a call carries, where its contract allows.

A tool contract declares the argument positions that accept a secret
(``SecretInput``). This module reads a call's arguments against that
declaration: a reference outside it refuses the call, a reference inside it is
filled by the one resolver under the declared sink. The Host's boundary owns
the permission step between the two.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import quote

from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.security import (
    SECRET_PLACEHOLDER_PATTERN,
    SecretBindingMetadata,
    SecretInjectionError,
    SecretMask,
    SecretResolverPort,
    referenced_secret_names,
    secret_mask,
)
from perdura.primitive.json import JsonValue
from perdura.primitive.secret_input import (
    SecretEncoding,
    SecretInput,
    covering_secret_input,
)


@dataclass(frozen=True, repr=False)
class SecretLeaf:
    """One reference-bearing position of a call and the sink that fills it."""

    path: tuple[str, ...]
    value: JsonValue
    sink: str
    encode: SecretEncoding | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return referenced_secret_names(self.value)


@dataclass(frozen=True, repr=False)
class ResolvedSecretArguments:
    """A call's arguments with every declared reference filled.

    It holds plaintext, so it lives only in the memory of the call that uses it.
    """

    arguments: JsonObject = field(repr=False)
    credentials: tuple[str, ...] = field(repr=False)
    mask: SecretMask = field(repr=False)
    bindings: tuple[SecretBindingMetadata, ...] = ()
    """The exact bindings the references selected, which carry no value."""


def _is_reference_object(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"kind", "name"}
        and bool(referenced_secret_names(value))
    )


def declared_secret_leaves(
    arguments: JsonObject, inputs: Sequence[SecretInput]
) -> tuple[SecretLeaf, ...]:
    """The references in ``arguments``, every one inside a declared position.

    Raises ``SecretInjectionError`` naming the positions (never the values)
    that carry a reference the contract does not declare, so nothing is
    resolved and the call does not run.
    """

    leaves: list[SecretLeaf] = []
    undeclared: list[str] = []

    def visit(node: JsonValue, path: tuple[str, ...]) -> None:
        if isinstance(node, str):
            if SECRET_PLACEHOLDER_PATTERN.search(node) is None:
                return
        elif _is_reference_object(node):
            pass
        elif isinstance(node, dict):
            for key, child in node.items():
                if SECRET_PLACEHOLDER_PATTERN.search(key) is not None:
                    undeclared.append(".".join((*path, "<key>")))
                visit(child, (*path, key))
            return
        elif isinstance(node, list):
            for index, child in enumerate(node):
                visit(child, (*path, str(index)))
            return
        else:
            return
        declared = covering_secret_input(inputs, path)
        if declared is None:
            undeclared.append(".".join(path) or "<call>")
            return
        if not declared.reference_only:
            leaves.append(
                SecretLeaf(
                    path=path, value=node, sink=declared.sink, encode=declared.encode
                )
            )

    visit(arguments, ())
    if undeclared:
        raise SecretInjectionError(
            "SecretInjectionError: a secret reference was passed in "
            f"{', '.join(sorted(set(undeclared)))}, which does not accept one, so "
            "nothing was resolved and the call did not run. Pass the reference "
            "only in a parameter this call declares as secret."
        )
    return tuple(leaves)


def leaves_secret_names(leaves: Sequence[SecretLeaf]) -> tuple[str, ...]:
    """The distinct secret names the leaves reference, in first-seen order."""

    return tuple(dict.fromkeys(name for leaf in leaves for name in leaf.names))


_ENCODERS = {SecretEncoding.URL_COMPONENT: lambda value: quote(value, safe="")}


def fill_secret_leaves(
    arguments: JsonObject,
    leaves: Sequence[SecretLeaf],
    resolver: SecretResolverPort,
    bindings: tuple[SecretBindingMetadata, ...] = (),
) -> ResolvedSecretArguments:
    """Fill each declared leaf with ``resolver`` under its sink."""

    filled = copy.deepcopy(arguments)
    credentials: dict[str, None] = {}
    for leaf in leaves:
        substituted = resolver.resolve_allowed(
            leaf.value,
            sink=leaf.sink,
            encode=_ENCODERS[leaf.encode] if leaf.encode else None,
        )
        credentials.update(dict.fromkeys(substituted.credentials))
        _set_at(filled, leaf.path, substituted.value)
    return ResolvedSecretArguments(
        arguments=validate_json_object_projection(
            filled, location="secret boundary resolved arguments"
        ),
        credentials=tuple(credentials),
        mask=secret_mask(credentials),
        bindings=bindings,
    )


_BOUNDARY: ContextVar[ResolvedSecretArguments | None] = ContextVar(
    "secret_boundary_resolved", default=None
)


@contextmanager
def bound_secret_arguments(resolved: ResolvedSecretArguments | None) -> Iterator[None]:
    """Hand the filled copy of a call to the provider running inside the boundary.

    The provider still receives the call as recorded, with its references, so
    what it prepares, records and returns holds the reference. It reads the
    filled copy only at the point that needs the value.
    """

    token = _BOUNDARY.set(resolved)
    try:
        yield
    finally:
        _BOUNDARY.reset(token)


def filled_arguments() -> JsonObject | None:
    """This call's arguments with every declared secret filled, or None.

    None when the call carried no reference, so the provider uses the arguments
    it was given.
    """

    resolved = _BOUNDARY.get()
    return None if resolved is None else resolved.arguments


def boundary_bindings() -> tuple[SecretBindingMetadata, ...]:
    """The exact bindings this call's references selected, for a grant to bind."""

    resolved = _BOUNDARY.get()
    return () if resolved is None else resolved.bindings


def boundary_credentials() -> tuple[str, ...]:
    """The values the boundary filled into this call, for the provider's masks.

    A provider that returns a result later, or derives another form of a value,
    builds its own mask from these. Empty when the call carried no reference.
    """

    resolved = _BOUNDARY.get()
    return () if resolved is None else resolved.credentials


def _set_at(root: JsonObject, path: tuple[str, ...], value: JsonValue) -> None:
    if not path:
        raise ValueError("A secret reference cannot replace the whole call")
    node: JsonValue = root
    for segment in path[:-1]:
        if isinstance(node, list):
            node = node[int(segment)]
        elif isinstance(node, dict):
            node = node[segment]
        else:
            raise TypeError(
                "A secret reference position is not inside an object or list"
            )
    if isinstance(node, list):
        node[int(path[-1])] = value
    elif isinstance(node, dict):
        node[path[-1]] = value
    else:
        raise TypeError("A secret reference position is not inside an object or list")


__all__ = [
    "ResolvedSecretArguments",
    "SecretLeaf",
    "bound_secret_arguments",
    "boundary_bindings",
    "boundary_credentials",
    "declared_secret_leaves",
    "fill_secret_leaves",
    "filled_arguments",
    "leaves_secret_names",
]
