"""What a Task's earlier requests settled about the media a prompt carries.

Every retained turn carries the completion its Step committed, and a
completion that sent media reports what it sent and what it withheld after a
provider's rejection. Folding those reports for the model a request is made
for answers, for each item of the prompt, whether that model has accepted it,
refused it, or never been offered it. The fold reads committed completions and
nothing else, so it gives the same answer after a restart, takes nothing from
another Task, and takes nothing from a request made to another model
(decision a-rejected-image-does-not-rewrite-a-stated-capability).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.abi.plugin.media import MediaPresentationKind
from perdura.abi.plugin.media_delivery import (
    MediaHistory,
    MediaItemHistory,
    MediaRefusal,
)
from perdura.kernel.execution.agent_prompt_media import require_media_segments
from perdura.kernel.execution.agent_prompt_segments import AgentGenerationTurn


@dataclass
class _ItemState:
    showings: int = 0
    proven: list[MediaPresentationKind] = field(default_factory=list)
    refused: dict[MediaPresentationKind, MediaRefusal] = field(default_factory=dict)


def _turn_media(turn: AgentGenerationTurn) -> tuple[MediaRefBlock, ...]:
    """The media carried by the retained turn's recorded item segments."""
    return require_media_segments(
        (*turn.mailbox_segments, *turn.observation_segments),
        (*turn.mailbox_media, *turn.observations_media),
    )


def media_history(
    turns: Sequence[AgentGenerationTurn], *, model: str
) -> MediaHistory | None:
    """Fold the retained turns' media reports for one model; None when empty.

    A turn's media was first sent by that turn's own request, so a report
    covers every showing of an item's bytes up to and including its own turn.
    A later report that the bytes were sent in a presentation clears an earlier
    refusal of it. A showing after the last report that names the bytes is
    left out of `showings`, and so is new to the adapter.
    """

    shown: dict[str, int] = {}
    states: dict[str, _ItemState] = {}
    for turn in turns:
        for block in _turn_media(turn):
            shown[block.sha256] = shown.get(block.sha256, 0) + 1
        report = None if turn.completion is None else turn.completion.media_delivery
        if report is None or report.model != model:
            continue
        for item in report.sent:
            state = states.setdefault(item.sha256, _ItemState())
            state.showings = shown.get(item.sha256, 0)
            state.refused.pop(item.kind, None)
            if item.kind not in state.proven:
                state.proven.append(item.kind)
        if report.rejection is None:
            continue
        withdrawn_with = tuple(item.sha256 for item in report.refused)
        for item in report.refused:
            state = states.setdefault(item.sha256, _ItemState())
            state.showings = shown.get(item.sha256, 0)
            if item.kind in state.proven:
                state.proven.remove(item.kind)
            state.refused[item.kind] = MediaRefusal(
                kind=item.kind,
                rejection=report.rejection,
                withdrawn_with=withdrawn_with,
            )
    items = tuple(
        MediaItemHistory(
            sha256=sha256,
            showings=state.showings,
            proven=tuple(state.proven),
            refused=tuple(state.refused.values()),
        )
        for sha256, state in states.items()
        if state.showings > 0
    )
    return MediaHistory(items=items) if items else None


__all__ = ["media_history"]
