"""Capabilities a call's admission grants once and carries to its inner layers.

A filesystem effect is admitted at one boundary: the grant entry point resolves
the permissions and verifies the route once, and returns a ``VerifiedRoute``.
Inner layers take it as a required argument and never walk the route or resolve
permissions themselves, so a layer cannot be called with a bare target.
A later re-check is a new boundary crossing that mints a new capability.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum

from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    PermissionDeniedError,
    PermissionRequirement,
)

_MINT = object()


class RefusalKind(StrEnum):
    """Why a grant was not given; the closed set of reasons an Agent can read."""

    NEEDS_APPROVAL = "needs_approval"
    DENIED = "denied"
    SOURCE_NOT_LIVE = "source_not_live"
    OBJECT_REVOKED = "object_revoked"
    RESOURCE_CLOSED = "resource_closed"
    OUT_OF_SCOPE = "out_of_scope"


_REFUSAL_SENTENCES: dict[RefusalKind, str] = {
    RefusalKind.NEEDS_APPROVAL: "This needs the operator's approval first.",
    RefusalKind.DENIED: "This is not permitted.",
    RefusalKind.SOURCE_NOT_LIVE: "The call's source is no longer live.",
    RefusalKind.OBJECT_REVOKED: "This object's permission was revoked.",
    RefusalKind.RESOURCE_CLOSED: "This resource is closed.",
    RefusalKind.OUT_OF_SCOPE: "This is outside what the call may reach.",
}


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """What a caller turns into an approval card when a grant needs approval."""

    requirements: tuple[PermissionRequirement, ...]
    ownership: tuple[PermissionRequirement, ...]
    refusal_aliases: FilesystemRefusalAliases
    observation: RouteObservation


@dataclass(frozen=True, slots=True)
class Refusal:
    """A refused grant. ``sentence`` is the one Agent-visible statement of it."""

    kind: RefusalKind
    detail: str = ""
    approval: ApprovalRequest | None = None
    denial: PermissionDeniedError | None = None
    error: PermissionError | None = None

    @property
    def sentence(self) -> str:
        return self.detail or _REFUSAL_SENTENCES[self.kind]


@dataclass(frozen=True, slots=True)
class RouteObservation:
    """What one verification of a route found, with no authority attached."""

    canonical_path: str
    identity: FilesystemIdentity
    requested_identity: FilesystemIdentity
    alias_identities: tuple[FilesystemIdentity, ...]
    is_directory: bool


class AdmissionLease:
    """Whether the admission that granted a capability is still in force."""

    __slots__ = ("_open",)

    def __init__(self) -> None:
        self._open = True

    @property
    def open(self) -> bool:
        return self._open

    def end(self) -> None:
        self._open = False


class VerifiedRoute:
    """One route, verified at its admission boundary under one permission revision.

    Opaque and immutable: only the grant entry point constructs it, through
    ``mint_verified_route``. ``require_for`` is the only check an inner layer
    performs, and it is a constant-time identity comparison, not a walk.
    """

    __slots__ = ("_lease", "_source", "observation", "requirement", "revision")

    _lease: AdmissionLease
    _source: object
    observation: RouteObservation
    requirement: PermissionRequirement
    revision: object

    def __init__(
        self,
        mint: object,
        source: object,
        observation: RouteObservation,
        requirement: PermissionRequirement,
        revision: object,
        lease: AdmissionLease,
    ) -> None:
        if mint is not _MINT:
            raise TypeError("A VerifiedRoute is granted only by its admission")
        object.__setattr__(self, "_source", source)
        object.__setattr__(self, "observation", observation)
        object.__setattr__(self, "requirement", requirement)
        object.__setattr__(self, "revision", revision)
        object.__setattr__(self, "_lease", lease)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("A VerifiedRoute is immutable")

    @property
    def identity(self) -> FilesystemIdentity:
        return self.observation.identity

    @property
    def requested_identity(self) -> FilesystemIdentity:
        return self.observation.requested_identity

    @property
    def alias_identities(self) -> tuple[FilesystemIdentity, ...]:
        return self.observation.alias_identities

    @property
    def canonical_path(self) -> str:
        return self.observation.canonical_path

    def require_for(self, source: object) -> None:
        """Refuse a capability granted for another target or an ended admission."""
        if self._source is not source:
            raise PermissionError("Verified route belongs to another filesystem target")
        if not self._lease.open:
            raise PermissionError("Verified route admission has ended")


def mint_verified_route(
    source: object,
    observation: RouteObservation,
    requirement: PermissionRequirement,
    revision: object,
    lease: AdmissionLease,
) -> VerifiedRoute:
    """Called only by the grant entry point once it has verified and resolved."""
    return VerifiedRoute(_MINT, source, observation, requirement, revision, lease)


@dataclass(frozen=True, slots=True)
class ResolvedAuthority:
    """The permission set one admission resolved, with the revision it read."""

    requirements: tuple[PermissionRequirement, ...]
    revision: object


@dataclass(frozen=True, slots=True)
class FilesystemGrant:
    """A granted filesystem effect: its verified route and resolved authority."""

    route: VerifiedRoute
    authority: ResolvedAuthority
    lease: AdmissionLease


@dataclass(frozen=True, slots=True)
class FilesystemAdmission:
    """What one admission of a target resolved, for the effect that will run it.

    The requirement and its refusal aliases are what the effect asks the
    operator for; the target is admitted again, as a new boundary, when it runs.
    """

    requirement: PermissionRequirement
    refusal_aliases: tuple[FilesystemPermissionObject, ...]
    observation: RouteObservation


class HeldGrant:
    """One held resource, proven open and held by the calling Context once.

    Opaque and immutable: only ``grant_held_resource`` constructs it. A driver
    that took the grant at its call boundary passes it inward and never reads
    its session table or owner map again; ``require_for`` is the constant-time
    identity comparison a later boundary uses to prove the resource is the same
    object that was granted.
    """

    __slots__ = ("_resource", "context_id")

    _resource: object
    context_id: str

    def __init__(self, mint: object, context_id: str, resource: object) -> None:
        if mint is not _MINT:
            raise TypeError("A HeldGrant is granted only by its admission")
        object.__setattr__(self, "context_id", context_id)
        object.__setattr__(self, "_resource", resource)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("A HeldGrant is immutable")

    @property
    def resource(self) -> object:
        return self._resource

    def require_for(self, resource: object) -> None:
        """Refuse a grant for another resource object (a replaced session)."""
        if self._resource is not resource:
            raise PermissionError("Held grant belongs to another resource")


def mint_held_grant(context_id: str, resource: object) -> HeldGrant:
    """Called only by the held-resource grant entry point."""
    return HeldGrant(_MINT, context_id, resource)


class GrantedObject:
    """Account, counterpart, MCP server, channel or browser objects granted once.

    Opaque and immutable: only the object grant entry point constructs it, through
    ``mint_granted_object``, after resolving the requirements once under one
    permission revision. An inner layer that acts on an object takes it as a
    required argument and asks only ``require_covers``, a constant-time membership
    comparison, instead of resolving permissions again.
    """

    __slots__ = ("_lease", "requirements", "revision")

    _lease: AdmissionLease
    requirements: tuple[PermissionRequirement, ...]
    revision: object

    def __init__(
        self,
        mint: object,
        requirements: tuple[PermissionRequirement, ...],
        revision: object,
        lease: AdmissionLease,
    ) -> None:
        if mint is not _MINT:
            raise TypeError("A GrantedObject is granted only by its admission")
        object.__setattr__(self, "requirements", requirements)
        object.__setattr__(self, "revision", revision)
        object.__setattr__(self, "_lease", lease)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("A GrantedObject is immutable")

    @property
    def live(self) -> bool:
        return self._lease.open

    def require_covers(self, requirements: tuple[PermissionRequirement, ...]) -> None:
        """Refuse an object or level the admission did not grant, or an ended one."""
        if not self._lease.open:
            raise PermissionError("Granted object admission has ended")
        if any(requirement not in self.requirements for requirement in requirements):
            raise PermissionError("Granted object differs from the requested object")

    def end(self) -> None:
        self._lease.end()


def mint_granted_object(
    requirements: tuple[PermissionRequirement, ...],
    revision: object,
    lease: AdmissionLease,
) -> GrantedObject:
    """Called only by the object grant entry point once it has resolved."""
    return GrantedObject(_MINT, requirements, revision, lease)


_ADMITTED: ContextVar[GrantedObject | None] = ContextVar(
    "admitted_object", default=None
)


@contextmanager
def admitted_scope(granted: GrantedObject | None) -> Iterator[None]:
    """Carry the objects a prepared effect was admitted with into its provider.

    The dispatcher opens the scope around the provider's invocation, so the
    provider takes the one grant of its admission and does not resolve again.
    """
    token = _ADMITTED.set(granted)
    try:
        yield
    finally:
        _ADMITTED.reset(token)


def admitted_object(
    requirements: tuple[PermissionRequirement, ...],
) -> GrantedObject | None:
    """The admission's grant when it is live and covers exactly these objects.

    None means the call was not admitted for these requirements (a restore or
    another provider entry); the caller then crosses its own named boundary.
    """
    granted = _ADMITTED.get()
    if granted is None or not granted.live:
        return None
    if any(requirement not in granted.requirements for requirement in requirements):
        return None
    return granted
