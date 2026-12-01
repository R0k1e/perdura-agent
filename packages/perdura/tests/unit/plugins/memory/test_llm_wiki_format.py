"""Behavior of the permissive OKF v0.2 reader and the strict writer."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from perdura.abi.plugin.memory_path import (
    INDEX_FILE_NAME,
    MemoryNameMissingSuffix,
    MemoryOwnerRequired,
    MemoryPathKind,
    admit_memory_path,
    document_name,
)
from perdura.abi.plugin.memory_records import (
    MemoryActorEvent,
    MemoryConceptType,
    MemoryRecord,
    MemorySource,
    MemoryStatus,
    MemoryTrustTier,
)
from perdura.plugins.builtin.llm_wiki.format import (
    index_row,
    parse_document,
    resolve_store_link,
    serialize_document,
)
from perdura.primitive.identities import ContextId


def _frontmatter_keys(document: str) -> tuple[str, ...]:
    lines = document.split("\n")
    if lines[0] != "---":
        raise AssertionError(f"document has no frontmatter block: {document!r}")
    keys: list[str] = []
    for line in lines[1:]:
        if line == "---":
            return tuple(keys)
        if line.startswith((" ", "-")) or ":" not in line:
            continue
        keys.append(line.split(":", 1)[0])
    raise AssertionError(f"frontmatter block is unterminated: {document!r}")


def test_a_name_is_the_store_relative_path_ending_in_md() -> None:
    assert document_name("notes/systems/runtime/dispatch.md") == (
        "notes/systems/runtime/dispatch.md"
    )


def test_admit_memory_path_reads_a_name_a_link_a_directory_and_a_file(
    tmp_path: Path,
) -> None:
    context = ContextId("research")
    other_context = ContextId("library")
    root = tmp_path / "context" / "memory"
    other_root = tmp_path / "other-context" / "memory"
    root.mkdir(parents=True)
    other_root.mkdir(parents=True)
    file_path = root / "projects" / "roadmap.md"
    file_path.parent.mkdir()
    file_path.write_text("body\n", encoding="utf-8")
    roots = {context: root, other_context: other_root}

    name = admit_memory_path(
        "projects/roadmap.md",
        owner=context,
        roots=roots,
        as_file=False,
        operation="wiki.read",
    )
    link = admit_memory_path(
        "/projects/roadmap.md",
        owner=context,
        roots=roots,
        as_file=False,
        operation="wiki.read",
    )
    directory = admit_memory_path(
        "projects/",
        owner=context,
        roots=roots,
        as_file=False,
        operation="wiki.read",
    )
    held = admit_memory_path(
        str(file_path),
        owner=None,
        roots=roots,
        as_file=True,
        operation="wiki.read",
    )

    assert name.name == "projects/roadmap.md"
    assert name.kind is MemoryPathKind.DOCUMENT
    assert name.context_id == context
    assert link == name
    assert directory.name == "projects/index.md"
    assert directory.kind is MemoryPathKind.INDEX
    assert held.name == "projects/roadmap.md"
    assert held.context_id == context


def test_a_name_without_the_suffix_is_refused_with_the_name() -> None:
    context = ContextId("research")
    roots = {context: Path("/context/memory")}

    with pytest.raises(MemoryNameMissingSuffix) as refusal:
        admit_memory_path(
            "glossary",
            owner=context,
            roots=roots,
            as_file=False,
            operation="wiki.read",
        )

    assert refusal.value.name == "glossary.md"
    assert refusal.value.agent_sentence.startswith("the name is glossary.md")


def test_a_name_without_owner_is_refused() -> None:
    context = ContextId("research")
    roots = {context: Path("/context/memory")}

    with pytest.raises(MemoryOwnerRequired):
        admit_memory_path(
            "glossary.md",
            owner=None,
            roots=roots,
            as_file=False,
            operation="wiki.read",
        )


def test_a_rooted_link_resolves_against_the_store_and_a_relative_against_the_file() -> (
    None
):
    assert (
        resolve_store_link("/glossary.md", from_directory="projects") == "glossary.md"
    )
    assert (
        resolve_store_link("perdura/okf-gaps.md", from_directory="projects")
        == "projects/perdura/okf-gaps.md"
    )
    assert resolve_store_link("projects/", from_directory="") == "projects/index.md"


def test_an_index_row_is_a_relative_list_item() -> None:
    assert (
        index_row(title="Kickoff", target="kickoff.md", description="what was agreed")
        == "* [Kickoff](kickoff.md) - what was agreed"
    )
    assert index_row(title="\n", target="alpha.md", description="") == (
        "* [alpha.md](alpha.md)"
    )
    assert INDEX_FILE_NAME == "index.md"


def test_only_type_is_required_and_every_other_field_defaults() -> None:
    content = "---\ntype: Reference\n---\n\nOne paragraph of prose.\n"

    record = parse_document(content, path="notes/research/okf.md")

    assert record.type == "Reference"
    assert record.title == "okf"
    assert record.content == "One paragraph of prose."
    assert record.description == ""
    assert record.resource == ""
    assert record.tags == ()
    assert record.sources == ()
    assert record.verified == ()
    assert record.generated is None
    assert record.status is MemoryStatus.STABLE
    assert record.stale_after is None
    assert record.extensions == {}
    assert record.trust_tier is MemoryTrustTier.UNVERIFIED


def test_document_without_frontmatter_is_consumed_whole() -> None:
    content = "Perdura is a runtime for long-running agent work.\n"

    record = parse_document(content, path="notes/projects/perdura.md")

    assert record.content == "Perdura is a runtime for long-running agent work."
    assert record.type == MemoryConceptType.INSIGHT.value
    assert record.title == "perdura"
    assert record.extensions == {}


def test_body_horizontal_rule_is_not_frontmatter() -> None:
    content = "Intro paragraph.\n\n---\n\ntype: not-frontmatter\n"

    record = parse_document(content, path="notes/rules.md")

    assert record.content == "Intro paragraph.\n\n---\n\ntype: not-frontmatter"
    assert record.type == MemoryConceptType.INSIGHT.value
    assert record.extensions == {}


def test_document_whose_frontmatter_is_never_closed_is_body() -> None:
    content = "---\ntype: insight\nstill unterminated\n"

    record = parse_document(content, path="notes/unterminated.md")

    assert record.content == content.strip("\n")
    assert record.type == MemoryConceptType.INSIGHT.value


def test_unknown_frontmatter_keys_round_trip_verbatim_and_in_order() -> None:
    content = (
        "---\n"
        "type: insight\n"
        "acme_owner: team:data\n"
        "title: Reader defects\n"
        "acme_review:\n"
        "  cadence: monthly\n"
        "  reviewers:\n"
        "  - 中文\n"
        "---\n"
        "\n"
        "Body.\n"
    )

    record = parse_document(content, path="memory/reader-defects.md")

    assert record.extensions == {
        "acme_owner": "team:data",
        "acme_review": {"cadence": "monthly", "reviewers": ("中文",)},
    }
    assert tuple(record.extensions) == ("acme_owner", "acme_review")

    rewritten = serialize_document(record.model_copy(update={"title": "Renamed"}))

    assert _frontmatter_keys(rewritten) == (
        "type",
        "title",
        "status",
        "acme_owner",
        "acme_review",
    )
    assert "中文" in rewritten
    reread = parse_document(rewritten, path="memory/reader-defects.md")
    assert reread.extensions == record.extensions
    assert reread.title == "Renamed"


def test_attested_computation_keys_are_only_unknown_keys() -> None:
    content = (
        "---\n"
        "type: Attested Computation\n"
        "runtime: duckdb-1.1\n"
        "parameters:\n"
        "  window: 30d\n"
        "executor: process:nightly\n"
        "attester: process:auditor\n"
        "---\n"
        "\n"
        "Body.\n"
    )

    record = parse_document(content, path="notes/attested.md")

    assert record.type == "Attested Computation"
    assert record.extensions == {
        "runtime": "duckdb-1.1",
        "parameters": {"window": "30d"},
        "executor": "process:nightly",
        "attester": "process:auditor",
    }
    assert parse_document(serialize_document(record), path=record.path) == record


def test_unknown_timestamp_is_preserved_without_synthesizing_generation() -> None:
    content = (
        "---\n"
        "type: insight\n"
        "title: Legacy\n"
        "timestamp: 2026-01-02T03:04:05+00:00\n"
        "perdura.created_at: 2026-01-01T00:00:00+00:00\n"
        "perdura.updated_at: 2026-01-02T03:04:05+00:00\n"
        "---\n"
        "\n"
        "Body.\n"
    )

    record = parse_document(content, path="memory/legacy.md")

    assert record.generated is None
    assert record.extensions == {
        "timestamp": "2026-01-02T03:04:05+00:00",
        "perdura.created_at": "2026-01-01T00:00:00+00:00",
        "perdura.updated_at": "2026-01-02T03:04:05+00:00",
    }

    rewritten = serialize_document(record)

    assert set(_frontmatter_keys(rewritten)) == {
        "type",
        "title",
        "status",
        "timestamp",
        "perdura.created_at",
        "perdura.updated_at",
    }


def test_explicit_generated_is_independent_of_an_unknown_timestamp() -> None:
    content = (
        "---\n"
        "type: insight\n"
        "timestamp: 2020-01-01T00:00:00+00:00\n"
        "generated:\n"
        "  by: process:task-5108f9d2\n"
        "  at: 2026-08-07T12:00:00+00:00\n"
        "---\n"
        "\n"
        "Body.\n"
    )

    record = parse_document(content, path="memory/generated.md")

    assert record.generated == MemoryActorEvent(
        by="process:task-5108f9d2",
        at=datetime(2026, 8, 7, 12, 0, 0, tzinfo=UTC),
    )


def test_bare_verified_mapping_is_read_as_one_element() -> None:
    content = (
        "---\n"
        "type: insight\n"
        "verified:\n"
        "  by: human:ahormati\n"
        "  at: 2026-06-25T09:00:00+00:00\n"
        "---\n"
        "\n"
        "Body.\n"
    )

    record = parse_document(content, path="memory/verified.md")

    assert record.verified == (
        MemoryActorEvent(
            by="human:ahormati", at=datetime(2026, 6, 25, 9, 0, 0, tzinfo=UTC)
        ),
    )
    assert record.trust_tier is MemoryTrustTier.HUMAN_REVIEWED


def test_trust_tier_is_derived_from_verified_and_never_stored() -> None:
    unverified = parse_document(
        "---\ntype: insight\n---\n\nBody.\n", path="memory/a.md"
    )
    machine = parse_document(
        "---\ntype: insight\nverified:\n"
        "- by: process:nightly\n  at: 2026-06-25T09:00:00+00:00\n---\n\nBody.\n",
        path="memory/b.md",
    )
    human = parse_document(
        "---\ntype: insight\nverified:\n"
        "- by: human:why\n  at: 2026-06-25T09:00:00+00:00\n---\n\nBody.\n",
        path="memory/c.md",
    )

    assert unverified.trust_tier is MemoryTrustTier.UNVERIFIED
    assert machine.trust_tier is MemoryTrustTier.MACHINE_CONFIRMED
    assert human.trust_tier is MemoryTrustTier.HUMAN_REVIEWED


def test_absent_status_is_stable_and_a_declared_status_is_kept() -> None:
    stable = parse_document("---\ntype: insight\n---\n\nBody.\n", path="memory/a.md")
    draft = parse_document(
        "---\ntype: insight\nstatus: draft\n---\n\nBody.\n", path="memory/b.md"
    )

    assert stable.status is MemoryStatus.STABLE
    assert draft.status is MemoryStatus.DRAFT


def test_lifecycle_and_provenance_families_round_trip() -> None:
    content = (
        "---\n"
        "type: insight\n"
        "title: Provenance\n"
        "description: Everything OKF defines beside the body.\n"
        "resource: /tables/customers.md\n"
        "tags:\n"
        "- okf\n"
        "- memory\n"
        "status: deprecated\n"
        "stale_after: 2027-01-31\n"
        "generated:\n"
        "  by: process:task-5108f9d2\n"
        "  at: 2026-08-07T12:00:00+00:00\n"
        "usage_window:\n"
        "  from: 2026-01-01\n"
        "  to: 2026-06-30\n"
        "sources:\n"
        "- id: origin\n"
        "  resource: message:01J8XQ4M7B9K2VNPZR3TDYW6HC\n"
        "  title: The request that established this\n"
        "  usage_count: 3\n"
        "---\n"
        "\n"
        "Body.\n"
    )

    record = parse_document(content, path="memory/provenance.md")

    assert record.stale_after == datetime(2027, 1, 31, tzinfo=UTC)
    assert record.status is MemoryStatus.DEPRECATED
    assert record.tags == ("okf", "memory")
    assert record.sources == (
        MemorySource(
            id="origin",
            resource="message:01J8XQ4M7B9K2VNPZR3TDYW6HC",
            title="The request that established this",
            usage_count=3,
        ),
    )
    assert record.usage_window is not None
    assert record.usage_window.from_ == datetime(2026, 1, 1, tzinfo=UTC)
    assert record.usage_window.to == datetime(2026, 6, 30, tzinfo=UTC)
    assert parse_document(serialize_document(record), path=record.path) == record


def test_writer_emits_type_first_then_present_fields_then_extensions() -> None:
    record = MemoryRecord(
        path="memory/order.md",
        type=MemoryConceptType.INSIGHT.value,
        title="Order",
        content="Body.",
        tags=("okf",),
        generated=MemoryActorEvent(
            by="process:task-5108f9d2", at=datetime(2026, 8, 7, 12, 0, tzinfo=UTC)
        ),
        sources=(MemorySource(resource="https://example.invalid/spec"),),
        extensions={"acme_owner": "team:data"},
    )

    document = serialize_document(record)

    assert _frontmatter_keys(document) == (
        "type",
        "title",
        "tags",
        "status",
        "generated",
        "sources",
        "acme_owner",
    )
    assert document.startswith("---\ntype: insight\n")


def test_writer_refuses_an_extension_key_the_format_defines() -> None:
    record = MemoryRecord(
        path="memory/conflict.md",
        type="insight",
        title="Conflict",
        content="Body.",
        extensions={"status": "archived"},
    )

    with pytest.raises(ValueError, match="serialize_document"):
        serialize_document(record)


@pytest.mark.parametrize(
    "target",
    [
        "../../../elsewhere.md",
        "../../elsewhere.md",
        "sibling.md",
        "/tables/customers.md#columns",
        "https://example.invalid/doc.md",
        "data/runtime.png",
    ],
)
def test_a_body_link_never_makes_a_document_unreadable(target: str) -> None:
    body = f"See [there]({target}) for context."

    record = parse_document(body, path="notes/projects/perdura.md")

    assert record.content == body
    assert serialize_document(record).endswith(body)


def test_obsidian_syntax_is_not_interpreted() -> None:
    body = "Sees [[Another Note]] and ![[image.png]] and an inline #project token."

    record = parse_document(body, path="notes/obsidian.md")

    assert record.content == body
    assert record.tags == ()


def test_blank_tags_are_preserved_on_read() -> None:
    content = "---\ntype: insight\ntags:\n- ''\n- '   '\n- okf\n---\n\nBody.\n"

    record = parse_document(content, path="notes/blank-tags.md")

    assert record.tags == ("", "   ", "okf")


def test_a_bare_tag_scalar_is_read_as_one_tag() -> None:
    content = "---\ntype: insight\ntags: okf\n---\n\nBody.\n"

    record = parse_document(content, path="notes/one-tag.md")

    assert record.tags == ("okf",)


def test_a_date_shaped_extension_value_survives_unquoted() -> None:
    content = "---\ntype: insight\nacme_reviewed_on: 2026-01-31\n---\n\nBody.\n"

    record = parse_document(content, path="notes/dated.md")

    assert record.extensions == {"acme_reviewed_on": "2026-01-31"}
    assert "acme_reviewed_on: 2026-01-31\n" in serialize_document(record)


def test_frontmatter_that_is_not_a_mapping_is_reported() -> None:
    content = "---\n- one\n- two\n---\n\nBody.\n"

    with pytest.raises(ValueError, match="must be a YAML mapping"):
        parse_document(content, path="notes/sequence.md")


def test_a_memory_path_may_not_contain_traversal_segments() -> None:
    with pytest.raises(ValueError, match=r"empty, '\.' or '\.\.'"):
        document_name("notes/../secrets.md")
