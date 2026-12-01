"""Literal path-token check for a done_when revision that drops a required path."""

from perdura.kernel.context.work.claim_revision import dropped_required_goal_tokens


def test_dropping_a_path_still_in_the_task_goal_is_reported() -> None:
    dropped = dropped_required_goal_tokens(
        old_claim="report.md exists and is non-empty",
        new_claim="the work is done",
        task_goal="write report.md for the requester",
    )
    assert dropped == ("report.md",)


def test_keeping_the_required_path_is_admitted() -> None:
    dropped = dropped_required_goal_tokens(
        old_claim="report.md exists and is non-empty",
        new_claim="report.md contains the four requested sections",
        task_goal="write report.md for the requester",
    )
    assert dropped == ()


def test_a_path_only_in_the_old_claim_is_not_required() -> None:
    dropped = dropped_required_goal_tokens(
        old_claim="scratch.txt is cleaned up",
        new_claim="the report is ready",
        task_goal="write report.md for the requester",
    )
    assert dropped == ()
