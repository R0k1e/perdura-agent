"""Recorded Message names decide which Dashboard query families a change names."""

from perdura.abi.notice.message_name import parse_message_name
from perdura.app.dashboard_projection_families import (
    CONTEXT_FAMILIES,
    families_for_message_names,
)
from perdura.contracts.dashboard.projection import DashboardQueryFamily as Family
from perdura.kernel.run.change_names import STEP_EXIT_CONTINUED


def test_a_step_that_continues_the_run_changes_only_execution_evidence() -> None:
    families = set(families_for_message_names([STEP_EXIT_CONTINUED]))
    assert {Family.CODE_RUNS, Family.PROGRESS, Family.INFERENCES} <= families
    assert not families & {
        Family.FILES,
        Family.CONVERSATION,
        Family.ATTENTION,
        Family.RESULTS,
        Family.SETTINGS,
        Family.BACKEND,
    }


def test_a_step_that_settles_or_parks_the_run_also_changes_what_waits_on_it() -> None:
    families = set(
        families_for_message_names([parse_message_name("step.exit_recorded")])
    )
    assert {Family.RESULTS, Family.ATTENTION, Family.CONVERSATION} <= families


def test_files_change_only_where_a_write_is_recorded() -> None:
    assert Family.FILES in families_for_message_names(
        [parse_message_name("step.write_receipt")]
    )
    assert Family.FILES not in families_for_message_names(
        [parse_message_name("step.started")]
    )


def test_several_messages_change_the_union_of_their_families() -> None:
    families = set(
        families_for_message_names(
            [
                parse_message_name("step.started"),
                parse_message_name("context.settings_changed"),
            ]
        )
    )
    assert {Family.CODE_RUNS, Family.SETTINGS} <= families
    assert Family.FILES not in families


def test_a_name_nobody_listed_changes_every_context_family() -> None:
    assert set(
        families_for_message_names([parse_message_name("future.unlisted_record")])
    ) == set(CONTEXT_FAMILIES)
    assert set(families_for_message_names([])) == set(CONTEXT_FAMILIES)
    assert Family.BACKEND not in CONTEXT_FAMILIES
