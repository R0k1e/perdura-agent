"""Retain the media the conversation's newest recorded prompt still replays."""

from __future__ import annotations

from helpers.long_context_history import long_context
from helpers.namespace_snapshots import namespace_observation, namespace_snapshot
from helpers.step_prompts import step_prompt_state
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.kernel.execution.agent_prompt import AgentGenerationTurn
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.media_retention import referenced_media_digests
from perdura.kernel.execution.step_prompt_state import StepPromptState


def _block(prefix: str) -> MediaRefBlock:
    return MediaRefBlock(
        source_path=f"/context/media-inputs/{prefix}/input",
        resource_id="resource:shown",
        path=f"/context/media-inputs/{prefix}/input",
        media_type="image/png",
        sha256=prefix + "0" * (64 - len(prefix)),
    )


def test_referenced_media_digests_is_empty_before_any_prompt() -> None:
    assert referenced_media_digests((), StepPromptState()) == frozenset()


def test_referenced_media_digests_unions_current_and_retained_turn_media() -> None:
    steps = long_context(runs=1, steps_per_run=2, messages_per_run=0).state.steps
    earlier, newest = steps
    snapshot = namespace_snapshot(
        observation=namespace_observation(total_bytes=0),
        step_index=int(newest.seq),
        mailbox='{"text":"look at this"}',
        retained=(
            AgentGenerationTurn(
                step_id=earlier.step_id,
                step_index=earlier.seq,
                mailbox_content='{"text":"earlier"}',
                mailbox_media=(_block("bbbb111111111111"),),
                mailbox_segments=(
                    PromptContentSegment(
                        text='{"text":"earlier"}', media=(_block("bbbb111111111111"),)
                    ),
                ),
                completion=None,
            ),
        ),
    ).model_copy(
        update={
            "current_mailbox_media": (_block("aaaa000000000000"),),
            "current_mailbox_segments": (
                PromptContentSegment(
                    text='{"text":"look at this"}', media=(_block("aaaa000000000000"),)
                ),
            ),
        }
    )

    digests = referenced_media_digests(
        steps, step_prompt_state((newest.step_id, snapshot))
    )

    assert digests == {"aaaa000000000000", "bbbb111111111111"}


def test_referenced_media_digests_reads_only_the_newest_prompt() -> None:
    steps = long_context(runs=1, steps_per_run=2, messages_per_run=0).state.steps
    older, newer = steps
    older_media = (_block("cccc222222222222"),)
    older_snapshot = namespace_snapshot(
        observation=namespace_observation(total_bytes=0),
        step_index=int(older.seq),
    ).model_copy(
        update={
            "current_mailbox_media": older_media,
            "current_mailbox_segments": (
                PromptContentSegment(text='{"text":"hello"}', media=older_media),
            ),
        }
    )
    prompts = step_prompt_state(
        (older.step_id, older_snapshot),
        (
            newer.step_id,
            namespace_snapshot(
                observation=namespace_observation(total_bytes=0),
                step_index=int(newer.seq),
            ),
        ),
    )

    # The newest prompt carries no media, so the older prompt's digest is no
    # longer replayed by anything.
    assert referenced_media_digests(steps, prompts) == frozenset()


def test_a_later_runs_prompt_keeps_media_an_earlier_run_showed() -> None:
    steps = long_context(runs=2, steps_per_run=1, messages_per_run=0).state.steps
    shown, later = steps
    assert shown.run_id != later.run_id
    shown_media = (_block("dddd333333333333"),)
    shown_mailbox = '{"text":"the image"}'
    shown_snapshot = namespace_snapshot(
        observation=namespace_observation(total_bytes=0),
        step_index=int(shown.seq),
        mailbox=shown_mailbox,
    ).model_copy(
        update={
            "current_mailbox_media": shown_media,
            "current_mailbox_segments": (
                PromptContentSegment(text=shown_mailbox, media=shown_media),
            ),
        }
    )
    later_snapshot = namespace_snapshot(
        observation=namespace_observation(total_bytes=0),
        step_index=int(later.seq),
        retained=(
            AgentGenerationTurn(
                step_id=shown.step_id,
                step_index=shown.seq,
                mailbox_content=shown_mailbox,
                mailbox_media=shown_media,
                mailbox_segments=(
                    PromptContentSegment(text=shown_mailbox, media=shown_media),
                ),
                completion=None,
            ),
        ),
    )

    digests = referenced_media_digests(
        steps,
        step_prompt_state(
            (shown.step_id, shown_snapshot), (later.step_id, later_snapshot)
        ),
    )

    assert digests == {"dddd333333333333"}
