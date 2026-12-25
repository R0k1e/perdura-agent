"""The hundredth turn of an Inference costs what its tenth did.

Code that edits an entry renews the versions the entry rests on with what its
Inference read. That and the record of a rejected answer look at the turns
before, which one long Inference has many of.
"""

from pathlib import Path

import pytest
from helpers.lived_context import SOURCE, LivedContext, open_lived_context
from helpers.sqlite_work import SQLiteWorkMeter, install_sqlite_work_meter
from perdura.abi.execution.source_version import (
    SourceRead,
    SourceVersion,
    SourceVersionKind,
)
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.kernel.context.code_run_definitions import (
    RECORD_INFERENCE_REQUEST,
    InferenceRequestRecorded,
    RecordInferenceRequest,
)
from perdura.kernel.context.code_run_state import CodeRunClaim, InferenceAdmission
from perdura.kernel.context.context_sections import (
    ContextEdit,
    ContextEditEntry,
    ContextEntry,
    ContextEntryRead,
    ContextSegmentEdit,
)
from perdura.kernel.context.section_rows import read_sections, sections_head
from perdura.kernel.execution.models import text_sha256
from perdura.primitive.identities import MessageId, OccurredAt

_FILE = "/work/a.txt"
PER_ENTRY = 50
"""Steps to read one entry of the list twice, and to look for its row."""
PER_SETTLED_ENTRY = 20
"""Steps to read one entry as it is stored, once."""


def _version(name: str) -> SourceRead:
    return SourceRead(
        source=_FILE, version=SourceVersion(kind=SourceVersionKind.DIGEST, value=name)
    )


async def _reads(context: LivedContext, claim: CodeRunClaim, name: str) -> str:
    call = await context.calls(claim, "vfs.read_text", {"path": _FILE})
    await context.returns(call, "text", sources=(_version(name),))
    return str(call.operation_id)


async def _note(context: LivedContext) -> ContextEntry:
    tail = (await context.store.read(read_sections)).tail
    return next(entry for entry in tail if (entry.text or "").startswith("noted"))


async def _edits(context: LivedContext, claim: CodeRunClaim, text: str) -> None:
    await context.ends(claim, edit=await _rewritten(context, text))


async def _rewritten(context: LivedContext, text: str) -> ContextEdit:
    """The whole list as code read it, in which it rewrote the note."""

    head, tail = await context.store.read(
        lambda rows: (sections_head(rows), read_sections(rows).tail)
    )
    noted = (await _note(context)).id
    return ContextEdit(
        version=head.version,
        tail=ContextSegmentEdit(
            base=tuple(
                ContextEntryRead(id=entry.id, digest=text_sha256(entry.text))
                for entry in tail
            ),
            entries=tuple(
                ContextEditEntry(id=entry.id, text=text)
                if entry.id == noted
                else ContextEditEntry(id=entry.id)
                for entry in tail
            ),
        ),
    )


async def _turns(
    context: LivedContext, inference: InferenceAdmission, first: int, last: int
) -> None:
    for turn in range(first, last):
        claim = await context.runs(f"turn-{turn}", inference, turn=turn)
        await _reads(context, claim, f"v{turn}")
        await _edits(context, claim, f"noted {turn}")


async def _long_inference(context: LivedContext) -> InferenceAdmission:
    """An Inference whose first turn noted what it read."""

    inference = await context.answers(await context.hears("a long task"))
    claim = await context.runs("turn-0", inference, turn=0)
    read = await _reads(context, claim, "v0")
    head = await context.store.read(sections_head)
    first = ContextEditEntry(kind="note", text="noted first", sources=(read,))
    await context.ends(
        claim,
        edit=ContextEdit(
            version=head.version, tail=ContextSegmentEdit(entries=(first,))
        ),
    )
    assert (await _note(context)).reads == (_version("v0"),)
    return inference


async def _rejected(
    context: LivedContext, inference: InferenceAdmission, turn: int
) -> None:
    """The model answers with something that cannot run."""

    await context.happens(
        RECORD_INFERENCE_REQUEST,
        RecordInferenceRequest(
            request=InferenceRequestRecorded(
                context_id=context.store.context_id,
                inference_origin=inference.origin,
                inference_turn=turn,
                requested_at=OccurredAt(context.time),
                provider_completion=ModelCompletion(
                    usage=UsageMetrics(), finish_reason="stop"
                ).model_dump(mode="json"),
                problem="nothing to run",
            ),
            message_id=MessageId(f"rejected-{turn}"),
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )


async def _costs(
    context: LivedContext,
    meter: SQLiteWorkMeter,
    inference: InferenceAdmission,
    turn: int,
) -> tuple[int, int, int, int]:
    """The list's length, and the steps of an edit, its settlement and a rejected answer."""

    claim = await context.runs(f"turn-{turn}", inference, turn=turn)
    listed = len((await context.store.read(read_sections)).tail)
    meter.reset()
    edit = await _rewritten(context, f"noted {turn}")
    read = meter.steps
    await context.ends(claim, edit=edit)
    edited = meter.steps
    meter.reset()
    await _rejected(context, inference, turn + 1)
    return listed, edited, edited - read, meter.steps


async def test_a_turn_reads_no_turn_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meter = install_sqlite_work_meter(monkeypatch)
    context = await open_lived_context(tmp_path / "context.db")
    inference = await _long_inference(context)
    await _turns(context, inference, 1, 10)
    listed, edit, settled, rejected = await _costs(context, meter, inference, 10)
    await _turns(context, inference, 12, 100)
    later, late_edit, late_settled, late_rejected = await _costs(
        context, meter, inference, 100
    )

    # The version its last code read, though this code read nothing.
    assert (await _note(context)).reads == (_version("v99"),)
    assert late_rejected < rejected * 1.2
    # The code sends its whole list, and each entry of it costs a little.
    assert late_edit - edit < PER_ENTRY * (later - listed)
    # Its settlement reads the text of no entry that the code left as it was.
    assert late_settled - settled < PER_SETTLED_ENTRY * (later - listed)
    await context.close()


async def test_an_entry_rests_on_what_its_own_inference_read(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    inference = await _long_inference(context)
    await _turns(context, inference, 1, 20)
    # Code of nobody reads the file later than this Inference did.
    beside = await context.runs("beside")
    await _reads(context, beside, "newer")
    await context.ends(beside)

    claim = await context.runs("turn-20", inference, turn=20)
    await _edits(context, claim, "noted again")

    assert (await _note(context)).reads == (_version("v19"),)
    await context.concludes(inference, turn=21)

    # An Inference that never read the file leaves the entry as it was.
    after = await context.answers(await context.hears("another task"))
    claim = await context.runs("after-0", after, turn=0)
    await _edits(context, claim, "noted later")
    assert (await _note(context)).reads == (_version("v19"),)
    await context.close()
