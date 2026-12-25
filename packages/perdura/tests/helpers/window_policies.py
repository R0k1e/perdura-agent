"""The window policy of a prompt, from the window it retains."""

from perdura.abi.notice.agent_context import (
    AgentPromptWindowPolicy,
    RetainedTurnWindow,
    TranscriptPresentation,
)


def window_policy(
    window: RetainedTurnWindow,
    *,
    replay_retained_calls: bool,
    transcript_presentation: TranscriptPresentation = (
        TranscriptPresentation.STATE_PROJECTING
    ),
) -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=window.bound or 0,
        code_context_keep_steps=0,
        retained_turn_window_mode=window.mode,
        ceiling=window.ceiling,
        floor=window.floor,
        replay_retained_calls=replay_retained_calls,
        transcript_presentation=transcript_presentation,
    )
