"""Work Activity transport refuses facts outside its frozen, typed scope."""

from __future__ import annotations

import pytest
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityCreation,
    DashboardWorkActivityPage,
)
from pydantic import ValidationError


def associations() -> dict[str, object]:
    return {
        "plans": {"availability": "available", "references": []},
        "results": {"availability": "available", "references": []},
    }


def creation_page() -> dict[str, object]:
    return {
        "context_id": "work",
        "filter": "all",
        "creation_evidence": "available",
        "source_high_water": 10,
        "items": [
            {
                "kind": "creation",
                "associations": associations(),
                "context_id": "work",
                "message_id": "opened",
                "source_seq": 1,
                "recorded_at": 100,
                "detail": {"context_id": "work", "message_id": "opened"},
            }
        ],
    }


def test_creation_retains_immutable_fact_and_explicit_current_detail() -> None:
    page = DashboardWorkActivityPage.model_validate(creation_page())
    assert page.items[0].message_id == "opened"
    assert page.items[0].detail.observation.value == "current"
    assert page.ordering.value == "recorded_time_desc_with_creation_anchor"
    assert DashboardWorkActivityPage.model_validate_json(page.model_dump_json()) == page
    with pytest.raises(ValidationError):
        page.__setattr__("source_high_water", 11)


@pytest.mark.parametrize(
    ("field", "value"),
    [("context_id", "foreign"), ("filter", "results"), ("source_high_water", 0)],
)
def test_page_refuses_foreign_filtered_or_future_fact(
    field: str, value: object
) -> None:
    payload = creation_page()
    payload[field] = value
    with pytest.raises(ValidationError):
        DashboardWorkActivityPage.model_validate(payload)


def test_terminal_after_high_water_cannot_enrich_a_started_code_run() -> None:
    payload = creation_page()
    payload["items"] = [
        {
            "kind": "code_run",
            "associations": associations(),
            "context_id": "work",
            "message_id": "started",
            "source_seq": 2,
            "recorded_at": 101,
            "inference_id": "run",
            "code_run_id": "code",
            "number": 1,
            "origin": "inference",
            "title": "Inspect input",
            "terminal": {
                "message_id": "ended",
                "source_seq": 11,
                "recorded_at": 102,
                "status": "succeeded",
            },
            "detail": {
                "kind": "code_run",
                "context_id": "work",
                "inference_id": "run",
                "code_run_id": "code",
            },
        }
    ]
    with pytest.raises(ValidationError):
        DashboardWorkActivityPage.model_validate(payload)
    payload["source_high_water"] = 11
    page = DashboardWorkActivityPage.model_validate(payload)
    assert page.items[0].kind.value == "code_run"


@pytest.mark.parametrize(
    "forbidden_field", ["answers", "comment", "custom_text", "selected_value"]
)
def test_secret_summary_refuses_response_contents(forbidden_field: str) -> None:
    payload = creation_page()
    payload["items"] = [
        {
            "kind": "interaction_response",
            "associations": associations(),
            "context_id": "work",
            "message_id": "answer",
            "source_seq": 3,
            "recorded_at": 102,
            "channel_id": "channel",
            "request_message_id": "request",
            "summary": {
                "intent": "collect_secret",
                "rejected": False,
                forbidden_field: "private",
            },
            "detail": {
                "context_id": "work",
                "channel_id": "channel",
                "message_id": "answer",
            },
        }
    ]
    with pytest.raises(ValidationError):
        DashboardWorkActivityPage.model_validate(payload)


def test_association_read_is_explicit_and_retains_unavailable_exact_identity() -> None:
    item = DashboardWorkActivityCreation.model_validate(
        {
            "kind": "creation",
            "context_id": "work",
            "message_id": "opened",
            "source_seq": 1,
            "recorded_at": 100,
            "detail": {"context_id": "work", "message_id": "opened"},
            "associations": {
                "plans": {
                    "availability": "unavailable",
                    "references": [
                        {
                            "context_id": "work",
                            "work_item_id": "recorded-plan",
                            "title": None,
                        }
                    ],
                },
                "results": {"availability": "available", "references": []},
            },
        }
    )
    page = DashboardWorkActivityPage.model_validate(
        {
            "context_id": "work",
            "filter": "all",
            "creation_evidence": "available",
            "source_high_water": 1,
            "items": (item,),
        }
    )
    assert (
        page.items[0].associations.plans.references[0].work_item_id == "recorded-plan"
    )
    assert page.items[0].associations.plans.availability.value == "unavailable"
    missing_associations = item.model_dump(exclude={"associations"})
    with pytest.raises(ValidationError):
        DashboardWorkActivityCreation.model_validate(missing_associations)


def test_foreign_association_does_not_expand_activity_owner() -> None:
    payload = creation_page()
    payload["items"] = [
        {
            "kind": "creation",
            "context_id": "work",
            "message_id": "opened",
            "source_seq": 1,
            "recorded_at": 100,
            "detail": {"context_id": "work", "message_id": "opened"},
            "associations": {
                "plans": {"availability": "available", "references": []},
                "results": {
                    "availability": "available",
                    "references": [
                        {
                            "context_id": "foreign",
                            "result_id": "result",
                            "title": None,
                            "version": None,
                        }
                    ],
                },
            },
        }
    ]
    with pytest.raises(ValidationError):
        DashboardWorkActivityPage.model_validate(payload)


@pytest.mark.parametrize(
    ("filter", "creation_evidence"),
    [
        ("all", "not_applicable"),
        ("work", "not_applicable"),
        ("results", "available"),
        ("decisions", "unavailable"),
    ],
)
def test_creation_evidence_must_match_filter(
    filter: str, creation_evidence: str
) -> None:
    payload = creation_page()
    payload.update(filter=filter, creation_evidence=creation_evidence, items=[])
    with pytest.raises(ValidationError):
        DashboardWorkActivityPage.model_validate(payload)


def test_unavailable_creation_evidence_is_explicit_for_empty_progress() -> None:
    payload = creation_page()
    payload.update(filter="work", creation_evidence="unavailable", items=[])
    page = DashboardWorkActivityPage.model_validate(payload)
    assert page.creation_evidence.value == "unavailable"
    assert page.items == ()
