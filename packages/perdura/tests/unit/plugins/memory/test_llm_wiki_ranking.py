"""Relevance ranking and retrieval filters, stated against the public search.

The properties bind what an agent observes over a real store on disk rather
than a private scorer. The filter cases pin the one rule that makes a tag a
navigation handle instead of a label: a filter tag names a subtree.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from perdura.abi.plugin.memory_records import MemoryRecord, MemorySearchFilters
from perdura.plugins.builtin.llm_wiki.format import serialize_document
from perdura.plugins.builtin.llm_wiki.models import WikiFieldWeights
from perdura.plugins.builtin.llm_wiki.query_segmentation import segment_query_terms

_VOCABULARY = ("deploy", "checklist", "runtime", "mailbox", "vendor", "onboarding")
_WEIGHT_FIELDS = tuple(WikiFieldWeights.model_fields)

_words = st.lists(st.sampled_from(_VOCABULARY), min_size=0, max_size=4).map(" ".join)
_queries = st.lists(st.sampled_from(_VOCABULARY), min_size=1, max_size=5).map(" ".join)


def _store_root(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    return root


@st.composite
def _records(draw: st.DrawFn) -> tuple[MemoryRecord, ...]:
    count = draw(st.integers(min_value=1, max_value=4))
    return tuple(
        MemoryRecord(
            path=f"c{index}.md",
            type=draw(st.sampled_from(("insight", "diary"))),
            title=draw(_words) or "untitled",
            description=draw(_words),
            resource=draw(_words),
            tags=tuple(draw(st.lists(st.sampled_from(_VOCABULARY), max_size=2))),
            content=draw(_words),
        )
        for index in range(count)
    )


def _seed(root: Path, records: tuple[MemoryRecord, ...]) -> None:
    for record in records:
        file_path = root / record.path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(serialize_document(record), encoding="utf-8")


def _ranked(
    root: Path,
    records: tuple[MemoryRecord, ...],
    query: str,
    weights: WikiFieldWeights,
) -> tuple[tuple[str, float], ...]:
    store_root = _store_root(root)
    _seed(store_root, records)
    store = AuthorizedMemoryStore(
        store_root,
        field_weights=weights,
        implementations=builtin_implementations("llm-wiki"),
    )
    hits = asyncio.run(store.search(query, limit=len(records) + 1))
    return tuple((hit.record.path, hit.score) for hit in hits)


def _record_text(record: MemoryRecord) -> str:
    return " ".join(
        (
            record.title,
            " ".join(record.tags),
            record.path,
            record.description,
            record.content,
            record.type,
            record.resource,
        )
    ).casefold()


@settings(deadline=None, max_examples=40, suppress_health_check=[HealthCheck.too_slow])
@given(records=_records(), query=_queries)
def test_every_score_lies_on_the_relevance_scale(
    records: tuple[MemoryRecord, ...],
    query: str,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        ranked = _ranked(Path(directory), records, query, WikiFieldWeights())

    for _path, score in ranked:
        assert 0.0 < score <= 1.0


@settings(deadline=None, max_examples=40, suppress_health_check=[HealthCheck.too_slow])
@given(records=_records(), query=_queries)
def test_a_record_matching_no_term_is_absent(
    records: tuple[MemoryRecord, ...],
    query: str,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        ranked = _ranked(Path(directory), records, query, WikiFieldWeights())

    returned = {path for path, _score in ranked}
    terms = segment_query_terms(query)
    for record in records:
        text = _record_text(record)
        if not any(term in text for term in terms):
            assert record.path not in returned


@settings(deadline=None, max_examples=40, suppress_health_check=[HealthCheck.too_slow])
@given(records=_records(), query=_queries)
def test_ordering_is_total_and_stable(
    records: tuple[MemoryRecord, ...],
    query: str,
) -> None:
    with (
        tempfile.TemporaryDirectory() as first,
        tempfile.TemporaryDirectory() as second,
    ):
        one = _ranked(Path(first), records, query, WikiFieldWeights())
        two = _ranked(Path(second), records, query, WikiFieldWeights())

    assert one == two
    keys = [(-score, path) for path, score in one]
    assert keys == sorted(keys)


@settings(deadline=None, max_examples=40, suppress_health_check=[HealthCheck.too_slow])
@given(
    records=_records(),
    query=_queries,
    field=st.sampled_from(_WEIGHT_FIELDS),
)
def test_raising_one_weight_never_lowers_a_record(
    records: tuple[MemoryRecord, ...],
    query: str,
    field: str,
) -> None:
    base = WikiFieldWeights(
        title=0.5,
        tags=0.5,
        path=0.5,
        description=0.5,
        body=0.5,
        type=0.5,
        resource=0.5,
    )
    raised = base.model_copy(update={field: 1.0})

    with (
        tempfile.TemporaryDirectory() as first,
        tempfile.TemporaryDirectory() as second,
    ):
        before = dict(_ranked(Path(first), records, query, base))
        after = dict(_ranked(Path(second), records, query, raised))

    for path, score in before.items():
        assert after[path] >= score


def _tagged_corpus(root: Path) -> AuthorizedMemoryStore:
    """Four concepts whose bodies all match one term, so a filter is the variable."""

    _seed(
        root,
        (
            MemoryRecord(
                path="plain.md",
                type="insight",
                title="plain",
                content="corpus prose",
                tags=("project",),
            ),
            MemoryRecord(
                path="perdura.md",
                type="insight",
                title="perdura",
                content="corpus prose",
                tags=("project/perdura",),
            ),
            MemoryRecord(
                path="core.md",
                type="insight",
                title="core",
                content="corpus prose",
                tags=("project/perdura/core",),
            ),
            MemoryRecord(
                path="other.md",
                type="insight",
                title="other",
                content="corpus prose",
                tags=("projectX",),
            ),
        ),
    )
    return AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )


def _filtered(store: AuthorizedMemoryStore, tag: str) -> set[str]:
    hits = asyncio.run(
        store.search(
            "corpus",
            filters=MemorySearchFilters(tags=(tag,)),
            limit=100,
        )
    )
    return {hit.record.path for hit in hits}


def test_a_tag_filter_names_a_subtree_and_folds_case() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _tagged_corpus(_store_root(Path(directory) / "vault"))

        beneath_project = _filtered(store, "project")
        beneath_project_cased = _filtered(store, "Project")
        beneath_perdura = _filtered(store, "project/perdura")

    assert beneath_project == {"plain.md", "perdura.md", "core.md"}
    assert beneath_project_cased == beneath_project
    assert beneath_perdura == {"perdura.md", "core.md"}


def test_ranking_and_filtering_agree_about_case() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        _seed(
            root,
            (
                MemoryRecord(
                    path="upper.md",
                    type="insight",
                    title="upper",
                    content="corpus",
                    tags=("OKF",),
                ),
                MemoryRecord(
                    path="lower.md",
                    type="insight",
                    title="lower",
                    content="corpus",
                    tags=("okf",),
                ),
            ),
        )
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        filtered = _filtered(store, "Okf")
        ranked = asyncio.run(store.search("okf", limit=10))
        on_disk = {
            path.name: path.read_text(encoding="utf-8") for path in root.glob("*.md")
        }

    assert filtered == {"upper.md", "lower.md"}
    assert {hit.record.path for hit in ranked} == {"upper.md", "lower.md"}
    assert len({hit.score for hit in ranked}) == 1
    assert "tags:\n- OKF\n" in on_disk["upper.md"]
    assert "tags:\n- okf\n" in on_disk["lower.md"]
