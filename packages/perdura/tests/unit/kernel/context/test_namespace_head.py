"""The Context's namespace is what the code that ended last left behind."""

from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.kernel.context.code_run_state import CodeRunClaim, CodeRunOutcome
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT, NAMESPACE
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationCommit,
    NamespaceGenerationRef,
    NamespaceLineageEntry,
    NamespaceManifestChecksum,
)
from perdura.primitive.identities import MessageId


async def _head(context: LivedContext) -> NamespaceLineageEntry | None:
    return await context.store.read(lambda rows: rows.get(NAMESPACE, "singleton"))


def _left_by(claim: CodeRunClaim, manifest: str) -> NamespaceLineageEntry:
    return NamespaceLineageEntry(
        code_run_claim_id=claim.claim_id,
        generation=NamespaceGenerationRef(
            step_terminal_message_id=MessageId(f"{claim.code_run_id}:settled"),
            manifest_sha256=NamespaceManifestChecksum(manifest * 64),
        ),
    )


async def _saves(
    context: LivedContext,
    claim: CodeRunClaim,
    manifest: str,
    *,
    outcome: CodeRunOutcome = CodeRunOutcome.SUCCEEDED,
) -> None:
    """The code ends and its names are saved over what the namespace held."""

    await context.ends(
        claim,
        outcome=outcome,
        namespace_commit=NamespaceGenerationCommit(
            generation=_left_by(claim, manifest).generation,
            predecessor=await _head(context),
        ),
    )


@pytest.mark.parametrize("outcome", [CodeRunOutcome.SUCCEEDED, CodeRunOutcome.FAILED])
async def test_code_that_saves_its_names_moves_the_head(
    tmp_path: Path, outcome: CodeRunOutcome
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    inference = await context.answers(await context.hears("Set both names."))
    first = await context.runs("first", inference)
    assert await _head(context) is None
    await _saves(context, first, "a")
    assert await _head(context) == _left_by(first, "a")

    second = await context.runs("second", inference, turn=1)
    await _saves(context, second, "b", outcome=outcome)

    assert await _head(context) == _left_by(second, "b")
    settled = await context.store.read(
        lambda rows: rows.get(CODE_RUN_SETTLEMENT, "second")
    )
    assert settled is not None and settled.outcome is outcome
    # What it replaced stays named, so an older save can still be found.
    assert settled.namespace_commit is not None
    assert settled.namespace_commit.predecessor == _left_by(first, "a")
    await context.close()


async def test_code_that_saves_nothing_leaves_the_head(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    inference = await context.answers(await context.hears("Set a name."))
    first = await context.runs("first", inference)
    await _saves(context, first, "a")

    await context.ends(await context.runs("second", inference, turn=1))
    await context.concludes(inference, turn=2)

    assert await _head(context) == _left_by(first, "a")
    # The next work starts from the same names.
    later = await context.answers(await context.hears("Go on."))
    await _saves(context, await context.runs("third", later), "c")
    head = await _head(context)
    assert head is not None and head.generation.manifest_sha256 == "c" * 64
    await context.close()
