"""Stateless verify-then-reresolve external Plugin candidate resolution.

`search` signs each candidate's opaque id with the exact identity, revision,
and digest observed at that moment. `resolve` never trusts a cached search
result: it decodes and verifies the signature and expiry, then re-runs a live
composite search and accepts the candidate only if the freshly observed
identity still matches. A candidate whose package is read only at import is
then materialized by the adapter that found it, and the READY result is what
resolve returns. Two callers resolving concurrently share no mutable state,
so neither can invalidate the other's candidates.
"""

from __future__ import annotations

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalCandidateStatus,
    PluginExternalSource,
)
from perdura.app.plugin.external import (
    ExternalPluginCandidate,
    ExternalPluginCatalogSnapshot,
    ExternalPluginPackagePlan,
    ExternalPluginSearchPlan,
)
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateAuthority,
    SignedExternalPluginCandidateIdentity,
)
from perdura.infra.plugin.external_catalog.composite import (
    CompositeExternalPluginCatalog,
    LiveExternalCandidate,
)
from perdura.infra.plugin.external_catalog.preparation import (
    AcquisitionOwner,
    PreparedSourceSearch,
)


class SignedExternalPluginCatalog:
    """Composes a source fan-out with signed, live-reresolved candidate ids."""

    def __init__(
        self,
        composite: CompositeExternalPluginCatalog,
        signer: SignedExternalPluginCandidateAuthority,
    ) -> None:
        self._composite = composite
        self._signer = signer

    async def prepare_agent_search(
        self,
        *,
        ctx: StepKernelCtx,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> ExternalPluginSearchPlan:
        plan = await self._composite.prepare_agent_search(
            ctx=ctx, query=query, source=source
        )

        async def search(current: StepKernelCtx) -> ExternalPluginCatalogSnapshot:
            result = await plan.search(current)
            return ExternalPluginCatalogSnapshot(
                sources=result.sources,
                candidates=tuple(
                    self._sign(candidate) for candidate in result.candidates
                ),
            )

        return PreparedSourceSearch(
            owner=AcquisitionOwner.from_context(ctx),
            requirements=plan.requirements,
            refusal_aliases=plan.refusal_aliases,
            execute=search,
            release=plan.close,
        )

    async def prepare_agent_package(
        self,
        *,
        ctx: StepKernelCtx,
        candidate_id: PluginExternalCandidateId,
    ) -> ExternalPluginPackagePlan:
        identity = self._signer.verify(candidate_id)
        if identity is None:
            raise LookupError(
                "External Plugin candidate is expired or has an invalid signature"
            )
        return await self._composite.prepare_agent_package(
            ctx=ctx, identity=identity, candidate_id=candidate_id
        )

    async def search(self, *, partial: bool = False) -> ExternalPluginCatalogSnapshot:
        result = await self._composite.search(partial=partial)
        return ExternalPluginCatalogSnapshot(
            sources=result.sources,
            candidates=tuple(self._sign(candidate) for candidate in result.candidates),
        )

    async def resolve(
        self,
        candidate_ids: tuple[PluginExternalCandidateId, ...],
    ) -> tuple[ExternalPluginCandidate, ...]:
        if len(candidate_ids) != len(frozenset(candidate_ids)):
            raise ValueError(
                "External Plugin import selection contains duplicate candidate IDs; "
                f"candidate_ids={candidate_ids!r}"
            )
        resolved: list[ExternalPluginCandidate] = []
        for candidate_id in candidate_ids:
            resolved.append(await self._resolve_one(candidate_id))
        return tuple(resolved)

    async def _resolve_one(
        self,
        candidate_id: PluginExternalCandidateId,
    ) -> ExternalPluginCandidate:
        identity = self._signer.verify(candidate_id)
        if identity is None:
            raise LookupError(
                "External Plugin candidate is expired or has an invalid signature; "
                f"candidate_id={candidate_id!r}"
            )
        live = await self._composite.live_candidates()
        match = _find_matching(live, identity)
        if match is None:
            raise LookupError(
                "External Plugin candidate is no longer available from its source; "
                f"candidate_id={candidate_id!r}"
            )
        _require_same_revision(candidate_id, match.candidate, identity)
        materialized = (
            await match.adapter.materialize(match.candidate)
            if match.candidate.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT
            else match.candidate
        )
        _require_same_digest(candidate_id, materialized, identity)
        return materialized.model_copy(update={"candidate_id": candidate_id})

    def _sign(self, candidate: ExternalPluginCandidate) -> ExternalPluginCandidate:
        token = self._signer.issue(
            SignedExternalPluginCandidateIdentity(
                source=candidate.source,
                kind=candidate.kind,
                name=candidate.name,
                version=candidate.version,
                revision=candidate.revision,
                content_digest=candidate.content_digest,
            )
        )
        return candidate.model_copy(update={"candidate_id": token})


def _find_matching(
    live: tuple[LiveExternalCandidate, ...],
    identity: SignedExternalPluginCandidateIdentity,
) -> LiveExternalCandidate | None:
    for entry in live:
        candidate = entry.candidate
        if (
            candidate.source is identity.source
            and candidate.kind is identity.kind
            and candidate.name == identity.name
            and candidate.version == identity.version
        ):
            return entry
    return None


def _require_same_revision(
    candidate_id: PluginExternalCandidateId,
    match: ExternalPluginCandidate,
    identity: SignedExternalPluginCandidateIdentity,
) -> None:
    # Names only which identity dimension moved; never the Host-local
    # revision value or a token payload, per the adversarial refusal contract.
    if match.revision != identity.revision:
        raise ValueError(
            "External Plugin candidate changed source identity after search; "
            f"candidate_id={candidate_id!r} dimension='revision'"
        )


def _require_same_digest(
    candidate_id: PluginExternalCandidateId,
    materialized: ExternalPluginCandidate,
    identity: SignedExternalPluginCandidateIdentity,
) -> None:
    # A candidate searched without reading its package signed no digest; its
    # materialized package is the first one observed.
    if (
        identity.content_digest is not None
        and materialized.content_digest != identity.content_digest
    ):
        raise ValueError(
            "External Plugin candidate changed after search; "
            f"candidate_id={candidate_id!r} dimension='content_digest'"
        )


__all__ = ["SignedExternalPluginCatalog"]
