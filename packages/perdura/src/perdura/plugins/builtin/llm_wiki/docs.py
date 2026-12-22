"""Prose documentation for the wiki module exposed by the llm_wiki plugin.

Signatures are rendered from the registered tool/handle contracts by
``perdura.abi.tool.catalog``; this file carries only prose.
"""

from __future__ import annotations

from perdura.abi.plugin.memory_records import (
    MEMORY_SEARCH_EXCERPT_CHARS,
    MemoryActorEvent,
    MemoryRecord,
    MemorySource,
    MemoryUsageWindow,
)
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.plugins.builtin.llm_wiki.models import READ_CORE_MEMBERS, WikiSearchHit
from perdura.primitive.text import CELL_MARK


def get_module_docs() -> ModuleDocs:
    return ModuleDocs(
        prompt_summary="Markdown memory: read a known document, search by content, or write a new document.",
        info_doc=(
            "Memory documents have names ending in .md inside their store; rooted links stay inside that store. Organize them by subject. Each directory's index.md lists its documents and subdirectories. An insight is a durable assertion; a diary records what happened. Record exact values and sources rather than retelling the work. Settings remain settings."
        ),
    )


def get_module_taught_passages() -> tuple[TaughtPassage, ...]:
    return ()


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return named public memory shapes."""
    memory_source = shape_doc_from_model(
        MemorySource,
        name="MemorySourceDict",
        summary=(
            "One provenance entry stating what a document was derived from. "
            "resource names either an artifact a reader can follow -- a URL, "
            "a path beginning with / within the document's memory store, or a "
            "path relative to the document -- or a message as message:<id>, "
            "which nothing resolves."
        ),
        descriptions={
            "resource": "What this entry points at. The only required member.",
            "id": (
                "The label a markdown footnote in the body cites to "
                "attribute one claim to this entry."
            ),
            "title": "Human-readable name of what this entry points at.",
            "author": "Who authored the referenced material.",
            "usage_count": (
                "How often the referenced material was used over the "
                "document's usage_window."
            ),
            "last_modified": "ISO 8601 instant the material last changed.",
            "usage_window": (
                "The range this entry's usage_count is counted over, "
                "when it differs from the document's usage_window."
            ),
        },
        type_text={
            "resource": "str",
            "id": "str",
            "title": "str",
            "author": "str",
            "usage_count": "int",
            "last_modified": "str",
            "usage_window": "MemoryUsageWindowDict",
        },
    )
    memory_actor_event = shape_doc_from_model(
        MemoryActorEvent,
        name="MemoryActorEventDict",
        summary=(
            "One actor and the instant it acted, the shape of generated and "
            "of each verified entry. An actor reads process:<id> for an "
            "automated producer and human:<id> for a person; wiki writes "
            "process:task-<task id> and never writes verified."
        ),
        descriptions={
            "by": "The actor.",
            "at": "ISO 8601 instant. Absent when the document states none.",
        },
        type_text={"by": "str", "at": "str"},
    )
    # MemoryUsageWindow.from_ is a Python attribute name standing in for the
    # wire field "from" (a Python keyword, so the model cannot name the
    # attribute itself "from"). shape_doc_from_model derives the field
    # inventory from the model, then this one field is renamed back to the
    # wire name it actually carries. Every Agent-visible rendering quotes a
    # dict key (``"from": str``), so the keyword needs no special handling.
    _usage_window_from_model = shape_doc_from_model(
        MemoryUsageWindow,
        name="MemoryUsageWindowDict",
        summary="The range a document's per-source usage_count is counted over.",
        descriptions={
            "from_": "ISO 8601 instant the window starts at.",
            "to": "ISO 8601 instant the window ends at.",
        },
        type_text={"from_": "str", "to": "str"},
    )
    memory_usage_window = _usage_window_from_model.model_copy(
        update={
            "fields": tuple(
                field.model_copy(update={"name": "from"})
                if field.name == "from_"
                else field
                for field in _usage_window_from_model.fields
            )
        }
    )
    _record_from_model = shape_doc_from_model(
        MemoryRecord,
        name="MemoryRecordDict",
        summary=(
            "One whole memory document, returned by wiki.read(). "
            + ", ".join(READ_CORE_MEMBERS[:-1])
            + f" and {READ_CORE_MEMBERS[-1]} are always present; any other "
            "member is present only when the document sets it."
        ),
        descriptions={
            "path": ("The document's name: its path inside its store, ending in .md."),
            "type": (
                "What kind of document this is. wiki writes insight or "
                "diary and reads any value at all."
            ),
            "title": "Concept title.",
            "content": "The whole markdown body.",
            "description": (
                "The condition under which this document applies, in one line: "
                "the directory's index.md shows it beside the title. Required when "
                "perdura writes a document; a document written elsewhere may "
                "have none."
            ),
            "resource": (
                "The asset this document describes, as a followable path "
                "or URL. Never a message id."
            ),
            "tags": ("Free-form cross-cutting labels. A slash makes one hierarchical."),
            "sources": "What this document was derived from.",
            "usage_window": ("The range each source's usage_count is counted over."),
            "generated": "Who last wrote this document's content, and when.",
            "verified": (
                "Who confirmed this document against its sources. wiki never writes one."
            ),
            "status": "draft or deprecated. Absent means stable.",
            "stale_after": (
                "ISO 8601 instant from which this document should be rechecked."
            ),
            "extensions": (
                "Frontmatter keys wiki does not define, preserved "
                "verbatim from whoever wrote the document."
            ),
        },
        type_text={
            "path": "str",
            "type": "str",
            "title": "str",
            "content": "str",
            "description": "str",
            "resource": "str",
            "tags": "list[str]",
            "sources": "list[MemorySourceDict]",
            "usage_window": "MemoryUsageWindowDict",
            "generated": "MemoryActorEventDict",
            "verified": "list[MemoryActorEventDict]",
            "status": "str",
            "stale_after": "str",
            "extensions": "dict[str, object]",
        },
    )
    # The model states which members a record needs to be built; the read
    # states every core member whatever the document sets, so those are the
    # required members of the value the Agent holds.
    memory_record = _record_from_model.model_copy(
        update={
            "fields": tuple(
                field.model_copy(update={"required": field.name in READ_CORE_MEMBERS})
                for field in _record_from_model.fields
            )
        }
    )
    memory_search_hit = shape_doc_from_model(
        WikiSearchHit,
        name="MemorySearchHitDict",
        summary=(
            "One wiki.search hit. Pass the complete hit to wiki.read unchanged; "
            "a path alone also needs context=<AgentHandle> to select its store."
        ),
        descriptions={
            "path": (
                "The document's name inside its store, ending in .md: what "
                "wiki.read takes, and the path joined onto me.jobdir/memory "
                "or me.homedir/memory to edit or delete."
            ),
            "context_id": "The exact Context that owns this memory document.",
            "title": "Concept title.",
            "excerpt": (
                "The body lines the query matched, one per line, at most "
                f"{MEMORY_SEARCH_EXCERPT_CHARS} characters of them; a longer match "
                f"ends with {CELL_MARK!r}. Empty when the query matched only the "
                "title, path, tags or other frontmatter."
            ),
        },
        type_text={
            "path": "str",
            "context_id": "str",
            "title": "str",
            "excerpt": "str",
        },
    )
    return (
        memory_source,
        memory_actor_event,
        memory_usage_window,
        memory_record,
        memory_search_hit,
    )
