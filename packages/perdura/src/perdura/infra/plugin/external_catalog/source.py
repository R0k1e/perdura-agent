"""Infra-facing protocol for one configured external Plugin catalog source.

`CompositeExternalPluginCatalog` fans out to every adapter that implements
this protocol. Each adapter owns a bounded subset of `PluginExternalSource`
values and is responsible for keeping its own probe within the deadline it is
given; a source that cannot finish in time is the composite's problem to
report as unavailable health, not the adapter's problem to hide behind an
exception.

`search` reads only what discovery needs. A candidate whose package is read
only at import carries `CHECKED_AT_IMPORT`, and `materialize` is the one place
its adapter reads that package and returns the READY candidate for it.
"""

from __future__ import annotations

from typing import Protocol

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalSource,
)
from perdura.app.plugin.external import (
    ExternalPluginCandidate,
    ExternalPluginCatalogSnapshot,
    ExternalPluginPackagePlan,
    ExternalPluginSearchPlan,
)
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateIdentity,
)


class ExternalPluginCatalogSource(Protocol):
    """One configured adapter contributing candidates to the composite catalog."""

    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        """Every `PluginExternalSource` value this adapter can report on.

        Used by the composite catalog to synthesize `unavailable` health
        entries for every source this adapter owns when its `search` call
        times out or raises, so a failure here never silently drops a source
        from the merged result.
        """
        ...

    @property
    def candidate_kinds(self) -> frozenset[PluginExternalCandidateKind]: ...

    async def prepare_agent_search(
        self,
        *,
        ctx: StepKernelCtx,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> ExternalPluginSearchPlan: ...

    async def prepare_agent_package(
        self,
        *,
        ctx: StepKernelCtx,
        identity: SignedExternalPluginCandidateIdentity,
        candidate_id: PluginExternalCandidateId,
    ) -> ExternalPluginPackagePlan: ...

    async def search(
        self,
        *,
        query: str | None,
        deadline: LocalDeadline,
    ) -> ExternalPluginCatalogSnapshot: ...

    async def materialize(
        self,
        candidate: ExternalPluginCandidate,
    ) -> ExternalPluginCandidate:
        """Read the package of a `CHECKED_AT_IMPORT` candidate this adapter found.

        Returns the READY candidate for exactly that package, or raises
        `ValueError`/`LookupError` when the package cannot be read or does not
        match its entry. It never mutates Catalog state.
        """
        ...


__all__ = ["ExternalPluginCatalogSource"]
