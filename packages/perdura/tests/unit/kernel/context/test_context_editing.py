"""How a CodeRun's edit of its context lists lands at settlement."""

from __future__ import annotations

from pathlib import Path

from helpers.context_store import open_context_store
from perdura.abi.execution.source_version import (
    SourceRead,
    SourceVersion,
    SourceVersionKind,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.context_editing import (
    OUTSIDE_MAINTENANCE_NOTE,
    ContextView,
    apply_context_edit,
    instructions_entry,
)
from perdura.kernel.context.context_sections import (
    ENTRY_READ_LIMIT,
    ENTRY_SOURCE_LIMIT,
    ENTRY_TEXT_CHARS,
    CitedReads,
    ContextEdit,
    ContextEditEntry,
    ContextEntry,
    ContextEntryRead,
    ContextSections,
    ContextSegmentEdit,
    EditSources,
    HeldEntry,
    MaintenanceRequest,
    StagedMaintenance,
    StateOverride,
    context_entry_id,
)
from perdura.kernel.context.context_tail import discard_maintenance
from perdura.kernel.context.context_view_rows import context_view
from perdura.kernel.context.maintenance_effect import publish_maintenance
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.section_rows import write_sections
from perdura.kernel.execution.current_state_rows import overridden
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, RunId
from perdura.primitive.text import clip_list

_CONTEXT = ContextId("a_research0000")


def _appended(sections: ContextSections, entry: ContextEntry) -> ContextSections:
    """These sections with one more fact in the tail, one version later."""

    bumped, version = sections.bumped()
    return bumped.model_copy(
        update={"tail": (*bumped.tail, entry.model_copy(update={"version": version}))}
    )


def _entry(name: str, text: str, *, version: int = 0) -> ContextEntry:
    return ContextEntry(
        id=context_entry_id("test", name), kind="message", text=text, version=version
    )


_RECORD = ContextMetadata(
    context_id=_CONTEXT,
    parent_context_id=None,
    layer=AgentRole.WORKSPACE,
    title="Research",
    instructions="Read the sources and report.",
)


def _apply(
    sections: ContextSections,
    edit: ContextEdit,
    *,
    author: str,
    maintenance_run: RunId | None,
) -> tuple[ContextSections, tuple[str, ...]]:
    """Apply one edit to a Context whose current state shows nothing."""

    edited = apply_context_edit(
        sections.head,
        sections.tail,
        edit,
        shown=_with_text,
        instructions=instructions_entry(_RECORD),
        current_state=tuple,
        author=author,
        maintenance_run=maintenance_run,
    )
    return sections.model_copy(update={"head": edited.head}), edited.notes


def _with_text(entry: HeldEntry) -> ContextEntry:
    assert isinstance(entry, ContextEntry)
    return entry


async def _view(path: Path, sections: ContextSections) -> ContextView:
    """What ``me.context`` holds of a stored Context with these lists."""

    store = await open_context_store(path, context_id=_CONTEXT)
    await store.step(lambda tx: tx.put(_RECORD))
    await store.step(lambda tx: write_sections(tx, ContextSections(), sections))
    view = await store.read(context_view)
    await store.log.close()
    return view


def _tail_edit(
    version: int,
    read: tuple[ContextEntry, ...],
    entries: tuple[ContextEditEntry, ...],
) -> ContextEdit:
    return ContextEdit(
        version=version,
        tail=ContextSegmentEdit(
            base=tuple(ContextEntryRead(id=item.id, digest="") for item in read),
            entries=entries,
        ),
    )


def _applied(
    sections: ContextSections, edit: ContextEdit, author: str
) -> ContextSections:
    sections, _ = _apply(sections, edit, author=author, maintenance_run=None)
    return sections


def test_a_tail_edit_prunes_rewrites_and_adds_by_id() -> None:
    first, second, third = (
        _entry("first", "Hello"),
        _entry("second", "A long tool dump"),
        _entry("third", "Thanks"),
    )
    state = ContextSections(tail=(first, second, third))
    edit = _tail_edit(
        0,
        (first, second, third),
        (
            ContextEditEntry(id=first.id),
            ContextEditEntry(id=second.id, text="Dump: 3 rows, all valid"),
            ContextEditEntry(kind="note", text="Checked the rows."),
        ),
    )
    sections, notes = _apply(state, edit, author="m_claim", maintenance_run=None)
    assert notes
    assert sections.tail == state.tail
    sections = publish_maintenance(_staged(sections))
    assert [entry.text for entry in sections.tail] == [
        "Hello",
        "Dump: 3 rows, all valid",
        "Checked the rows.",
    ]
    assert sections.tail[2].id.startswith("e_")
    assert sections.head.version == 2


def test_an_entry_over_a_limit_is_refused_alone() -> None:
    kept, cited = _entry("kept", "Hello"), _entry("cited", "A dump")
    state = ContextSections(tail=(kept, cited))
    edit = _tail_edit(
        0,
        (kept, cited),
        (
            ContextEditEntry(id=kept.id, text="x" * (ENTRY_TEXT_CHARS + 1)),
            ContextEditEntry(
                id=cited.id,
                text="Dump: 3 rows",
                sources=tuple(f"e_{index}" for index in range(ENTRY_SOURCE_LIMIT + 1)),
            ),
            ContextEditEntry(
                kind="note",
                text="Cites too much.",
                sources=tuple(f"e_{index}" for index in range(ENTRY_SOURCE_LIMIT + 1)),
            ),
            ContextEditEntry(kind="note", text="Checked the rows."),
        ),
    )
    sections, notes = _apply(state, edit, author="m_claim", maintenance_run=None)
    assert sections.tail == state.tail
    sections = publish_maintenance(_staged(sections))
    assert [entry.text for entry in sections.tail] == [
        "Hello",
        "A dump",
        "Checked the rows.",
    ]
    (addition,) = [note for note in notes if sections.tail[-1].id in note]
    assert kept.id not in addition and cited.id not in addition


def test_maintenance_reports_only_its_own_removals_in_one_short_line() -> None:
    entries = tuple(_entry(str(i), str(i)) for i in range(12))
    state = ContextSections(tail=entries)
    waiting = _applied(
        state,
        _tail_edit(0, entries, tuple(ContextEditEntry(id=e.id) for e in entries[1:])),
        "m_first",
    )
    _, notes = _apply(
        _staged(waiting),
        _tail_edit(waiting.head.version, entries[1:], ()),
        author="m_second",
        maintenance_run=RunId("maintenance"),
    )
    (line,) = notes
    assert clip_list([entry.id for entry in entries[1:]], 5) in line
    assert entries[0].id not in line


def test_entries_appended_after_the_read_stay() -> None:
    first = _entry("first", "Hello")
    state = ContextSections(tail=(first,))
    later = _entry("later", "Arrived while the code ran")
    state = _appended(state, later)
    edit = _tail_edit(0, (first,), ())
    state = _applied(state, edit, "m_claim")
    assert state.tail == (first, later.model_copy(update={"version": 1}))
    assert [entry.id for entry in publish_maintenance(_staged(state)).tail] == [
        later.id
    ]


def test_concurrent_edits_of_one_entry_keep_the_first_settlement() -> None:
    entry = _entry("shared", "Original")
    state = ContextSections(tail=(entry,))
    first = _tail_edit(0, (entry,), (ContextEditEntry(id=entry.id, text="First"),))
    second = _tail_edit(0, (entry,), (ContextEditEntry(id=entry.id, text="Second"),))
    state = _applied(state, first, "m_first")
    sections, notes = _apply(state, second, author="m_second", maintenance_run=None)
    assert sections.tail == (entry,)
    assert [item.text for item in publish_maintenance(_staged(sections)).tail] == [
        "First"
    ]
    assert any("changed by other code after you read it" in note for note in notes)

    removal = _tail_edit(0, (entry,), ())
    sections, notes = _apply(state, removal, author="m_third", maintenance_run=None)
    assert sections.tail == (entry,)
    assert [item.text for item in publish_maintenance(_staged(sections)).tail] == [
        "First"
    ]
    assert any("was not removed" in note for note in notes)


async def test_standing_and_history_change_only_in_maintenance(tmp_path: Path) -> None:
    fact = ContextEntry(id=context_entry_id("test", "fact"), kind="fact", text="Old")
    state = ContextSections(standing=(fact,))
    view = await _view(tmp_path / "domain.db", state)
    edit = ContextEdit(
        version=0,
        standing=ContextSegmentEdit(
            base=tuple(
                ContextEntryRead(id=item.id, digest="") for item in view.standing
            ),
            entries=(
                ContextEditEntry(id=view.standing[0].id),
                ContextEditEntry(id=fact.id, text="New"),
            ),
        ),
        history=ContextSegmentEdit(entries=(ContextEditEntry(text="It happened"),)),
    )
    sections, notes = _apply(state, edit, author="m_claim", maintenance_run=None)
    assert sections.standing == (fact,)
    assert sections.history == ()
    assert OUTSIDE_MAINTENANCE_NOTE in notes


async def test_the_instructions_are_restored_when_deleted(tmp_path: Path) -> None:
    state = ContextSections()
    head = instructions_entry(_RECORD)
    assert (await _view(tmp_path / "before.db", state)).standing == (head,)
    edit = ContextEdit(
        version=0,
        standing=ContextSegmentEdit(
            base=(ContextEntryRead(id=head.id, digest=""),), entries=()
        ),
    )
    edited, notes = _apply(state, edit, author="m_claim", maintenance_run=None)
    assert any(note.startswith(f"Restored {head.id}") for note in notes)
    assert (await _view(tmp_path / "after.db", edited)).standing == (head,)


def test_a_hidden_state_entry_returns_when_its_fact_changes() -> None:
    shown = ContextEntry(id="inbox:r_1", kind="inbox", text="Queued: weather")
    hide = StateOverride(id=shown.id, digest=shown.digest(), text=None, version=1)
    assert overridden((shown,), (hide,)) == ()
    changed = shown.model_copy(update={"text": "Queued: weather, retried"})
    assert overridden((changed,), (hide,)) == (changed,)
    rewrite = hide.model_copy(update={"text": "Weather question waits"})
    (rewritten,) = overridden((shown,), (rewrite,))
    assert rewritten.text == "Weather question waits"


def _staged(sections: ContextSections) -> ContextSections:
    return sections.model_copy(
        update={
            "head": sections.head.model_copy(
                update={
                    "maintenance": StagedMaintenance(
                        run_id=RunId("maintenance"),
                        requests=(),
                        frozen_version=sections.head.version,
                        frozen_tail=tuple(entry.id for entry in sections.tail),
                        standing=sections.standing,
                        history=sections.history,
                        tail=sections.tail
                        if sections.head.pending is None
                        else tuple(_with_text(e) for e in sections.head.pending),
                    )
                }
            )
        }
    )


def test_maintenance_publishes_at_once_and_keeps_later_messages() -> None:
    absorbed, unread = _entry("absorbed", "Old chat"), _entry("unread", "Unread")
    sections = _staged(ContextSections(tail=(absorbed, unread)))
    staged = sections.head.maintenance
    assert staged is not None
    fact = ContextEntry(id=context_entry_id("test", "fact"), kind="fact", text="Key")
    sections = sections.model_copy(
        update={
            "head": sections.head.model_copy(
                update={
                    "maintenance": staged.model_copy(
                        update={"standing": (fact,), "tail": (unread,)}
                    )
                }
            )
        }
    )
    arrived = _entry("arrived", "Sent during Maintenance")
    sections = _appended(sections, arrived)
    assert sections.standing == ()

    published = publish_maintenance(sections)
    assert published.standing == (fact,)
    assert [entry.id for entry in published.tail] == [unread.id, arrived.id]
    assert published.head.maintenance is None
    assert published.head.published_version == published.head.version


def test_maintenance_cannot_remove_an_entry_that_arrived_after_the_freeze() -> None:
    """Even an edit that names the later entry leaves it in the tail."""

    absorbed = _entry("absorbed", "Old chat")
    arrived = _entry("arrived", "Sent during Maintenance")
    state = _appended(_staged(ContextSections(tail=(absorbed,))), arrived)
    live = state.tail
    sections, _ = _apply(
        state,
        _tail_edit(state.head.version, live, ()),
        author="m_claim",
        maintenance_run=RunId("maintenance"),
    )
    assert sections.tail == live
    published = publish_maintenance(sections)
    assert published.tail == (live[1],)
    assert published.tail[0].text == "Sent during Maintenance"


def test_a_failed_request_waits_for_idle_and_a_budget_one_asks_again() -> None:
    asked, budget = (
        MaintenanceRequest(
            request_id=MessageId(name), reason=reason, at=OccurredAt(1), urgent=True
        )
        for name, reason in (
            ("m_asked", "tidy up"),
            ("m_budget", "context budget: 3 tail entries did not fit"),
        )
    )
    sections = ContextSections().requested(asked).requested(budget)
    assert sections.head.requests == (asked, budget)
    sections = _staged(sections)
    staged = sections.head.maintenance
    assert staged is not None
    head = sections.head.model_copy(
        update={
            "requests": (),
            "maintenance": staged.model_copy(update={"requests": (asked, budget)}),
        }
    )
    discarded = discard_maintenance(sections.model_copy(update={"head": head}))
    assert [(item.reason, item.urgent) for item in discarded.head.requests] == [
        ("tidy up", False)
    ]
    assert discarded.requested(budget).head.requests[-1] == budget


def test_failed_maintenance_keeps_the_previous_revision() -> None:
    kept = _entry("kept", "Old chat")
    sections = _staged(ContextSections(tail=(kept,)))
    discarded = discard_maintenance(sections)
    assert discarded.tail == (kept,)
    assert discarded.standing == ()
    assert discarded.head.maintenance is None


def test_a_maintenance_request_is_recorded_once() -> None:
    request = MaintenanceRequest(
        request_id=MessageId("m_request"), reason="milestone", at=OccurredAt(1)
    )
    sections = ContextSections().requested(request).requested(request)
    assert sections.head.requests == (request,)


def test_an_entry_resting_on_too_many_sources_says_some_are_not_held() -> None:
    reads = tuple(
        SourceRead(
            source=f"/work/{index}.txt",
            version=SourceVersion(kind=SourceVersionKind.DIGEST, value=str(index)),
        )
        for index in range(ENTRY_READ_LIMIT + 10)
    )
    links = EditSources(cited=(CitedReads(reference="r_scan", reads=reads),))

    held = links.reads_for((), ("r_scan",))

    assert len(held) == ENTRY_READ_LIMIT
    assert held[0].version is None
    assert held[1:] == reads[-(ENTRY_READ_LIMIT - 1) :]
    assert links.reads_for(reads[:2], None) == reads[:2]
