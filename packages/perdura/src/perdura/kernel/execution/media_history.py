"""What a Task's earlier requests settled about the media a prompt carries.

Every retained turn carries the completion its Step committed, and a
completion that sent media reports what it sent and what it withheld after a
provider's rejection. Folding those reports for the model a request is made
for answers, for each item of the prompt, whether that model has accepted it,
refused it, or never been offered it. The fold reads committed completions and
nothing else, so it gives the same answer after a restart, takes nothing from
another Task, and takes nothing from a request made to another model
(decision a-rejected-image-does-not-rewrite-a-stated-capability).

A native inference folds its own earlier requests the same way: each one's
committed completion, and the media blocks the request itself carried. Its
conversation only grows, so an earlier request's showings of an item are the
oldest showings of it in a later one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from perdura.abi.notice.message_transform import AgentContentBlockKind, MediaRefBlock
from perdura.abi.plugin.media import MediaPresentationKind
from perdura.abi.plugin.media_delivery import (
    MediaDeliveryReport,
    MediaHistory,
    MediaItemHistory,
    MediaRefusal,
)
from perdura.abi.plugin.provider import LLMMessage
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
    requests: list[tuple[Mapping[str, int], MediaDeliveryReport | None]] = []
    for turn in turns:
        for block in _turn_media(turn):
            shown[block.sha256] = shown.get(block.sha256, 0) + 1
        report = None if turn.completion is None else turn.completion.media_delivery
        requests.append((dict(shown), report))
    return fold_media_reports(requests, model=model)


def request_media_showings(messages: Sequence[LLMMessage]) -> dict[str, int]:
    """How many times one request carries each item's bytes, by their hash."""

    shown: dict[str, int] = {}
    for message in messages:
        content = message["content"]
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") != AgentContentBlockKind.MEDIA_REF:
                continue
            sha256 = block.get("sha256")
            if isinstance(sha256, str) and sha256:
                shown[sha256] = shown.get(sha256, 0) + 1
    return shown


def fold_media_reports(
    requests: Sequence[tuple[Mapping[str, int], MediaDeliveryReport | None]],
    *,
    model: str,
) -> MediaHistory | None:
    """Fold committed reports, oldest first, for one model; None when empty.

    Each entry is what one earlier request carried, as showings per item, and
    the report its committed completion made; the request's showings of an
    item are the oldest ones of it in a later request.
    """

    states: dict[str, _ItemState] = {}
    for shown, report in requests:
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


__all__ = ["fold_media_reports", "media_history", "request_media_showings"]
