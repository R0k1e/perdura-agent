"""The Results read orders heads by last update and filters, searches and pages them."""

from __future__ import annotations

import pytest
from perdura.abi.context import ContextLifecycle
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_result_page import ResultSource, read_result_page
from perdura.contracts.dashboard.contexts import (
    DashboardContextAvailability,
    DashboardContextDirectoryItemView,
    DashboardContextResourceRefView,
    DashboardContextResultView,
)
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
    WorkItemId,
)

OBSERVED = OccurredAt(1000)


def head(
    context: str, result: str, *, at: float, title: str, file: str = "report.md"
) -> DashboardContextResultView:
    return DashboardContextResultView(
        context_id=ContextId(context),
        result_id=MessageId(result),
        source_context_id=None,
        source_inference_id=None,
        title=title,
        resources=(
            DashboardContextResourceRefView(resource_id=ResourceId(result), name=file),
        ),
        primary_resource_id=None,
        work_item_id=WorkItemId(f"work-{result}"),
        version=1,
        committed_at=OccurredAt(at),
    )


def source(
    context: str,
    title: str,
    heads: tuple[DashboardContextResultView, ...],
    *,
    lifecycle: ContextLifecycle = ContextLifecycle.OPEN,
    reclaimed: bool = False,
    parent: str | None = None,
) -> ResultSource:
    return ResultSource(
        item=DashboardContextDirectoryItemView(
            context_id=ContextId(context),
            parent_context_id=None if parent is None else ContextId(parent),
            layer=AgentRole.WORKSPACE if parent is None else AgentRole.CHILD,
            title=title,
            instructions="Goal",
            lifecycle=lifecycle,
            revision=0,
            availability=DashboardContextAvailability.AVAILABLE,
            cursor=MessageLogCursor("ml1.MQ"),
        ),
        heads=heads,
        reclaimed=reclaimed,
    )


SOURCES = (
    source(
        "research",
        "Research",
        (
            head("research", "old", at=10, title="Quarterly review"),
            head(
                "research", "revised", at=90, title="Vendor table", file="vendors.csv"
            ),
        ),
    ),
    source("sales", "Sales desk", (head("sales", "mid", at=50, title="Pipeline"),)),
    source(
        "archive",
        "Old project",
        (head("archive", "gone", at=70, title="Retired plan"),),
        lifecycle=ContextLifecycle.CLOSED,
    ),
    source(
        "returned",
        "Finished study",
        (head("returned", "kept", at=60, title="Study summary"),),
        lifecycle=ContextLifecycle.CLOSED,
        reclaimed=True,
    ),
    source(
        "returned-helper",
        "Helper",
        (head("returned-helper", "helper", at=40, title="Helper notes"),),
        lifecycle=ContextLifecycle.CLOSED,
        parent="returned",
    ),
    source(
        "archive-helper",
        "Helper",
        (head("archive-helper", "dropped", at=30, title="Dropped notes"),),
        lifecycle=ContextLifecycle.CLOSED,
        parent="archive",
    ),
)


def read(**filters: object):
    arguments: dict[str, object] = {
        "query": None,
        "context_id": None,
        "include_archived": False,
        "limit": 30,
        "cursor": None,
        **filters,
    }
    return read_result_page(SOURCES, unreadable=0, observed_at=OBSERVED, **arguments)  # type: ignore[arg-type]


def ids(page) -> list[str]:
    return [str(item.result_id) for item in page.items]


def test_a_revised_result_sorts_by_its_latest_version_and_archived_workspaces_wait() -> (
    None
):
    page = read()
    assert ids(page) == ["revised", "kept", "mid", "helper", "old"]
    assert page.total_count == 5
    assert ids(read(include_archived=True)) == [
        "revised",
        "gone",
        "kept",
        "mid",
        "helper",
        "dropped",
        "old",
    ]


def test_a_reclaimed_workspace_stays_listed_and_a_person_archived_one_does_not() -> (
    None
):
    listed = ids(read())
    # Perdura reclaimed "returned"; a person archived "archive". Each Context
    # inside a workspace follows that workspace.
    assert {"kept", "helper"} <= set(listed)
    assert not {"gone", "dropped"} & set(listed)


def test_search_matches_title_file_name_and_source_workspace() -> None:
    assert ids(read(query="PIPELINE")) == ["mid"]
    assert ids(read(query="vendors.csv")) == ["revised"]
    assert ids(read(query="sales desk")) == ["mid"]
    assert ids(read(query="nothing like this")) == []


def test_a_workspace_filter_shows_that_workspace_even_when_archived() -> None:
    assert ids(read(context_id=ContextId("archive"))) == ["gone"]
    assert ids(read(context_id=ContextId("research"))) == ["revised", "old"]


def test_pages_continue_after_their_cursor_without_repeats() -> None:
    first = read(limit=4, include_archived=True)
    assert ids(first) == ["revised", "gone", "kept", "mid"]
    assert first.next_cursor is not None
    second = read(limit=4, include_archived=True, cursor=first.next_cursor)
    assert ids(second) == ["helper", "dropped", "old"]
    assert second.next_cursor is None
    assert second.total_count == 7


def test_a_cursor_that_was_not_issued_is_refused() -> None:
    with pytest.raises(ValueError):
        read(cursor="bm90IGEgY3Vyc29y")
