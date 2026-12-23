"""The configuration of an ended Run that its Context has not read.

A Context opens with the configurations its current work uses. The others stay
stored, and a Run that names one holds this value in its place. It has the
identity of the stored configuration, so records and comparisons work without
the body. A read of any field refuses with `RunConfigurationNotRead`, and the
owner of the Context then reads that one configuration.
"""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, ClassVar, Self

from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.kernel.context.resolution import ResolvedContext, addressed_body
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.json import canonical_json
from pydantic import model_serializer

if TYPE_CHECKING:
    from perdura.kernel.run.models import RunRecord

_BODIES: DerivedIndex[ResolvedContext, tuple[str, int]] = DerivedIndex()


class RunConfigurationNotRead(RuntimeError):
    """Work needs the configuration of an ended Run that is still only stored."""

    def __init__(self, digest: str) -> None:
        self.digest = digest
        super().__init__(f"The stored Run configuration {digest} has not been read")


class StoredRunConfigurationInvalid(ValueError):
    """The stored configuration of an ended Run is absent or does not read."""


class UnreadRunConfiguration(ResolvedContext):
    is_read: ClassVar[bool] = False

    sha256: str
    # Absent for a configuration no Run names any more.
    size: int | None = None
    # A read found that the store holds none that reads.
    lost: bool = False

    @classmethod
    def named(cls, digest: str, size: int | None = None, *, lost: bool = False) -> Self:
        return cls.model_construct(sha256=digest, size=size, lost=lost)

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, ResolvedContext)
            and configuration_identity(other)[0] == self.sha256
        )

    def __hash__(self) -> int:
        raise RunConfigurationNotRead(self.sha256)

    @model_serializer
    def _refuse_serialization(self) -> dict[str, object]:
        raise RunConfigurationNotRead(self.sha256)


def _unread(name: str) -> property:
    def refuse(configuration: UnreadRunConfiguration) -> object:
        raise RunConfigurationNotRead(configuration.sha256)

    return property(refuse, doc=f"`{name}` of the stored configuration.")


# Assigned after the class is built: pydantic would otherwise read these as
# field overrides.
for _name in ResolvedContext.model_fields:
    setattr(UnreadRunConfiguration, _name, _unread(_name))


def configuration_identity(configuration: ResolvedContext) -> tuple[str, int | None]:
    """The digest and size of the canonical body, read or not."""

    if isinstance(configuration, UnreadRunConfiguration):
        return configuration.sha256, configuration.size

    def compute() -> tuple[str, int]:
        body = canonical_json(addressed_body(configuration)).encode("utf-8")
        return sha256(body).hexdigest(), len(body)

    return _BODIES.of(configuration, compute)


def configuration_digest(configuration: ResolvedContext) -> str:
    return configuration_identity(configuration)[0]


__all__ = [
    "RunConfigurationNotRead",
    "StoredRunConfigurationInvalid",
    "UnreadRunConfiguration",
    "configuration_digest",
    "configuration_identity",
    "run_interaction_mode",
]


def run_interaction_mode(run: RunRecord) -> RunInteractionMode | None:
    """The mode a Run's Inferences are admitted under.

    A Run that states none is interactive, as its admission records; a Run
    whose configuration was not read states nothing that can be proven.
    """

    if isinstance(run.configuration, UnreadRunConfiguration):
        return None
    return run.configuration.settings.interaction_mode or RunInteractionMode.INTERACTIVE
