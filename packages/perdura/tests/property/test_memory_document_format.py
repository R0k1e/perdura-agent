"""Properties of the OKF v0.2 memory document reader and writer."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from perdura.abi.plugin.memory_records import (
    FrozenMemoryValue,
    MemoryActorEvent,
    MemoryRecord,
    MemorySource,
    MemoryStatus,
    MemoryUsageWindow,
)
from perdura.plugins.builtin.llm_wiki.format import (
    parse_document,
    serialize_document,
)
from perdura.plugins.builtin.llm_wiki.frontmatter import (
    dump_frontmatter,
    load_frontmatter,
)

_YAML_LINE_BREAK_CHARACTERS = "\x7f\x85\u2028\u2029"
"""Characters PyYAML re-reads as line breaks rather than as themselves."""

_DEFINED_KEYS = frozenset(
    {
        "type",
        "title",
        "description",
        "resource",
        "tags",
        "sources",
        "usage_window",
        "generated",
        "verified",
        "status",
        "stale_after",
        "timestamp",
        "perdura.created_at",
        "perdura.updated_at",
    }
)

_keys = st.text(
    alphabet=st.characters(
        min_codepoint=0x20,
        blacklist_categories=("Cs",),
        blacklist_characters=_YAML_LINE_BREAK_CHARACTERS,
    ),
    min_size=1,
    max_size=12,
).filter(lambda key: key not in _DEFINED_KEYS and key == key.strip())

_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(10**9), max_value=10**9),
    st.floats(allow_nan=False, allow_infinity=False, width=32),
    st.text(
        alphabet=st.characters(
            min_codepoint=0x20,
            blacklist_categories=("Cs",),
            blacklist_characters=_YAML_LINE_BREAK_CHARACTERS,
        ),
        max_size=20,
    ),
)


def _frozen_values() -> st.SearchStrategy[FrozenMemoryValue]:
    return st.recursive(
        _scalars,
        lambda children: st.one_of(
            st.lists(children, max_size=4).map(tuple),
            st.dictionaries(_keys, children, max_size=4),
        ),
        max_leaves=8,
    )


_text = st.text(
    alphabet=st.characters(
        min_codepoint=0x20,
        blacklist_categories=("Cs",),
        blacklist_characters=_YAML_LINE_BREAK_CHARACTERS,
    ),
    max_size=24,
)
_stripped_text = _text.map(str.strip)
_non_empty_text = _stripped_text.filter(lambda value: value != "")
_actors = st.text(
    alphabet=st.characters(
        min_codepoint=0x21,
        blacklist_categories=("Cs",),
        blacklist_characters=_YAML_LINE_BREAK_CHARACTERS,
    ),
    min_size=1,
    max_size=16,
).filter(lambda value: value == value.strip())
_segments = st.text(
    alphabet=st.characters(
        whitelist_categories=("Ll", "Lu", "Nd"), whitelist_characters="-_"
    ),
    min_size=1,
    max_size=8,
).filter(lambda segment: not segment.endswith(".md"))
_paths = st.lists(_segments, min_size=1, max_size=4).map(
    lambda parts: "/".join(parts) + ".md"
)
_bodies = st.lists(
    st.one_of(
        _text,
        st.builds(
            lambda label, target: f"[{label}]({target}.md)",
            _segments,
            st.one_of(_paths, _paths.map(lambda path: f"/{path}")),
        ),
    ),
    max_size=5,
).map(lambda lines: "\n".join(lines).strip("\n"))


# Instants with a clock time, as the format states its timestamp-valued keys.
_instants = st.datetimes(
    min_value=datetime(1971, 1, 1),
    max_value=datetime(2100, 1, 1),
    timezones=st.just(UTC),
)


def _usage_window(first_day: datetime, last_day: datetime) -> MemoryUsageWindow:
    return MemoryUsageWindow(from_=first_day, to=last_day)


def _actor_events() -> st.SearchStrategy[MemoryActorEvent]:
    return st.builds(MemoryActorEvent, by=_actors, at=st.datetimes())


def _sources() -> st.SearchStrategy[MemorySource]:
    return st.builds(
        MemorySource,
        resource=_non_empty_text,
        id=st.none() | _non_empty_text,
        title=st.none() | _non_empty_text,
        author=st.none() | _non_empty_text,
        usage_count=st.none() | st.integers(min_value=0, max_value=10**6),
        last_modified=st.none() | _instants,
    )


@st.composite
def _records(draw: st.DrawFn) -> MemoryRecord:
    path = draw(_paths)
    content = draw(_bodies)
    return MemoryRecord(
        path=path,
        type=draw(_non_empty_text),
        title=draw(_non_empty_text),
        content=content,
        description=draw(_stripped_text),
        resource=draw(_stripped_text),
        tags=tuple(draw(st.lists(_text, max_size=4))),
        sources=tuple(draw(st.lists(_sources(), max_size=3))),
        usage_window=draw(st.none() | st.builds(_usage_window, _instants, _instants)),
        generated=draw(st.none() | _actor_events()),
        verified=tuple(draw(st.lists(_actor_events(), max_size=3))),
        status=draw(st.sampled_from(MemoryStatus)),
        stale_after=draw(st.none() | _instants),
        extensions=draw(st.dictionaries(_keys, _frozen_values(), max_size=4)),
    )


@given(mapping=st.dictionaries(_keys, _frozen_values(), max_size=6))
@settings(suppress_health_check=[HealthCheck.too_slow])
def test_frontmatter_round_trip_preserves_every_key_in_order(
    mapping: Mapping[str, FrozenMemoryValue],
) -> None:
    reloaded = load_frontmatter(dump_frontmatter(mapping))

    assert reloaded == mapping
    assert tuple(reloaded) == tuple(mapping)


@given(record=_records())
@settings(suppress_health_check=[HealthCheck.too_slow])
def test_parse_of_serialize_is_the_same_record(record: MemoryRecord) -> None:
    reparsed = parse_document(serialize_document(record), path=record.path)

    assert reparsed == record


@given(
    content=st.text(max_size=200).filter(
        lambda value: value.split("\n")[0].rstrip() != "---"
    ),
    path=_paths,
)
def test_every_document_is_parseable_when_it_has_no_frontmatter(
    content: str, path: str
) -> None:
    record = parse_document(content, path=path)

    assert record.content == content.strip("\n")
    assert record.type != ""
