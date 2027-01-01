"""What a published Maintenance revision is measured to have changed."""

from perdura.kernel.context.context_sections import (
    ContextEntry,
    ContextSections,
    ContextSectionsHead,
    ContextSegment,
    StagedMaintenance,
    StoredContextEntry,
)
from perdura.kernel.context.maintenance_effect import (
    measure_maintenance,
    retained_steps,
)
from perdura.kernel.context.rows import SECTIONS
from perdura.primitive.identities import OperationId


def _entry(identity: str, text: str, *sources: str) -> ContextEntry:
    return ContextEntry(id=identity, kind="fact", text=text, sources=sources)


def test_only_what_the_revision_removed_or_rewrote_is_folded() -> None:
    kept = _entry("kept", "Invoices are CSV.", "m_shared")
    absorbed = _entry("absorbed", "x" * 300, "m_old", "m_shared")
    rewritten = _entry("rewritten", "y" * 300, "c_code")
    sections = ContextSections(
        head=ContextSectionsHead(
            version=1,
            maintenance=StagedMaintenance(
                inference_id=OperationId("maintenance"),
                frozen_version=1,
                frozen_tail=("absorbed", "rewritten"),
                standing=(kept,),
                history=(_entry("summary", "Short.", "m_old", "c_code"),),
                tail=(rewritten.model_copy(update={"text": "z", "version": 2}),),
            ),
        ),
        standing=(kept,),
        tail=(absorbed, rewritten),
    )

    effect = measure_maintenance(sections)

    assert effect.folded_entries == 2
    # What an unchanged entry still names was not folded away.
    assert effect.folded_refs == ("m_old", "c_code")
    assert effect.folded_ref_count == 2
    assert effect.before_tokens == (17 + 300 + 300) // 3
    assert effect.after_tokens == (17 + 6 + 1) // 3


def test_a_head_of_a_development_build_reads_without_its_count_of_steps() -> None:
    head = SECTIONS.decode("singleton", '{"version":3,"seeded":true,"carried_steps":9}')

    assert head == ContextSectionsHead(version=3, seeded=True)


def test_large_steps_keep_the_newest_complete_suffix() -> None:
    tail = tuple(
        StoredContextEntry(
            segment=ContextSegment.TAIL,
            order=i,
            entry=ContextEntry(id=str(i), kind="code", text="x" * 30_000, version=i),
        )
        for i in range(1, 11)
    )
    head = ContextSectionsHead(steps=tuple(range(1, 11)), half_budget=95_000)
    assert retained_steps(head, tail) == (8, 9, 10)
    assert retained_steps(head.model_copy(update={"half_budget": 1}), tail) == (10,)
