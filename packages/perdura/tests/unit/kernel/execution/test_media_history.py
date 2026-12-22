"""What earlier requests settled about a prompt's media is read from its turns.

Contract (decision a-rejected-image-does-not-rewrite-a-stated-capability,
clause RIS-THE-RECORD-IS-THE-STEPS-COMPLETION): the fold is a function of the
retained turns, or of a native inference's earlier requests, and the model a
request is made for, and of nothing else.
"""

from __future__ import annotations

import pytest
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.abi.plugin.media import MediaPresentationKind
from perdura.abi.plugin.media_delivery import (
    MediaDeliveryReport,
    MediaHistory,
    MediaItemPresentation,
    MediaRejection,
)
from perdura.abi.plugin.provider import LLMMessage, ModelCompletion, UsageMetrics
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.agent_prompt_segments import AgentGenerationTurn
from perdura.kernel.execution.media_history import (
    fold_media_reports,
    media_history,
    request_media_showings,
)
from perdura.primitive.identities import StepId, StepSeq

_IMAGE = MediaPresentationKind.DIRECT_IMAGE
_X = "x" * 64
_Y = "y" * 64
_P = "p" * 64
_REJECTION = MediaRejection(status=400, message="fixture refusal")


def _block(sha256: str) -> MediaRefBlock:
    return MediaRefBlock(
        source_path=f"/task/workdir/{sha256[:4]}.png",
        resource_id="resource:shown",
        path=f"/task/workdir/{sha256[:4]}.png",
        filename=f"{sha256[:4]}.png",
        media_type="image/png",
        sha256=sha256,
    )


def _report(
    model: str,
    *,
    sent: tuple[str, ...] = (),
    refused: tuple[str, ...] = (),
) -> MediaDeliveryReport:
    return MediaDeliveryReport(
        model=model,
        sent=tuple(MediaItemPresentation(sha256=item, kind=_IMAGE) for item in sent),
        refused=tuple(
            MediaItemPresentation(sha256=item, kind=_IMAGE) for item in refused
        ),
        rejection=_REJECTION if refused else None,
    )


def _turn(
    index: int,
    *shown: str,
    report: MediaDeliveryReport | None = None,
    collapsed: bool = False,
) -> AgentGenerationTurn:
    blocks = tuple(_block(item) for item in shown)
    completion = ModelCompletion(
        content="decided",
        usage=UsageMetrics(),
        finish_reason="stop",
        media_delivery=report,
    )
    return AgentGenerationTurn(
        step_id=StepId(f"step-{index}"),
        step_index=StepSeq(index),
        mailbox_content="mailbox",
        observations_media=blocks,
        observation_segments=()
        if collapsed
        else (PromptContentSegment(text="shown", media=blocks),),
        completion=completion,
    )


def _entry(history: MediaHistory | None, sha256: str):
    assert history is not None
    (entry,) = [item for item in history.items if item.sha256 == sha256]
    return entry


def test_turns_that_report_nothing_settle_nothing() -> None:
    assert media_history((_turn(0, _X), _turn(1)), model="m") is None


def test_a_sent_item_is_proven_and_a_refused_one_is_refused() -> None:
    history = media_history(
        (
            _turn(0, _P, report=_report("m", sent=(_P,))),
            _turn(1, _X, report=_report("m", sent=(_P,), refused=(_X,))),
        ),
        model="m",
    )

    proven = _entry(history, _P)
    assert (proven.showings, proven.proven, proven.refused) == (1, (_IMAGE,), ())
    refused = _entry(history, _X)
    assert refused.showings == 1
    assert refused.proven == ()
    (refusal,) = refused.refused
    assert refusal.kind is _IMAGE
    assert refusal.rejection == _REJECTION
    assert refusal.withdrawn_with == (_X,)


def test_items_refused_by_one_report_name_each_other() -> None:
    history = media_history(
        (_turn(0, _X, _Y, report=_report("m", refused=(_X, _Y))),), model="m"
    )

    assert _entry(history, _X).refused[0].withdrawn_with == (_X, _Y)
    assert _entry(history, _Y).refused[0].withdrawn_with == (_X, _Y)


def test_a_refusal_is_one_models() -> None:
    turns = (
        _turn(0, _X, report=_report("m", refused=(_X,))),
        _turn(1, report=_report("n", sent=(_X,))),
    )

    assert _entry(media_history(turns, model="m"), _X).refused != ()
    other = _entry(media_history(turns, model="n"), _X)
    assert (other.proven, other.refused) == ((_IMAGE,), ())
    assert media_history(turns, model="never-asked") is None


def test_a_showing_after_the_refusing_report_is_not_covered() -> None:
    history = media_history(
        (_turn(0, _X, report=_report("m", refused=(_X,))), _turn(1, _X)),
        model="m",
    )

    # Two showings are rendered and the history covers the first only.
    assert _entry(history, _X).showings == 1


def test_a_later_report_that_the_bytes_were_sent_clears_the_refusal() -> None:
    history = media_history(
        (
            _turn(0, _X, _Y, report=_report("m", refused=(_X, _Y))),
            _turn(1, _Y, report=_report("m", sent=(_Y,))),
        ),
        model="m",
    )

    cleared = _entry(history, _Y)
    assert (cleared.showings, cleared.proven, cleared.refused) == (2, (_IMAGE,), ())
    assert _entry(history, _X).refused != ()


def test_a_report_about_bytes_no_retained_turn_shows_is_dropped() -> None:
    assert (
        media_history((_turn(5, report=_report("m", sent=(_P,))),), model="m") is None
    )


def test_media_without_recorded_segments_is_refused() -> None:
    with pytest.raises(ValueError, match="segments"):
        media_history(
            (_turn(0, _P, report=_report("m", sent=(_P,)), collapsed=True),), model="m"
        )


def test_the_fold_survives_the_committed_form_of_its_completions() -> None:
    turns = (
        _turn(0, _P, report=_report("m", sent=(_P,))),
        _turn(1, _X, report=_report("m", sent=(_P,), refused=(_X,))),
    )
    recovered = tuple(
        AgentGenerationTurn.model_validate_json(turn.model_dump_json())
        for turn in turns
    )

    assert media_history(recovered, model="m") == media_history(turns, model="m")


def test_a_completion_recorded_before_the_report_decodes() -> None:
    recorded = {"content": "decided", "usage": {}, "finish_reason": "stop"}

    assert ModelCompletion.model_validate(recorded).media_delivery is None


def _request(*shown: str) -> list[LLMMessage]:
    """One native request: a growing conversation whose results carry media."""

    return [
        {"role": "user", "content": "the input"},
        *(
            {
                "role": "tool",
                "content": [
                    {"type": "text", "text": "shown"},
                    _block(item).model_dump(mode="json"),
                ],
            }
            for item in shown
        ),
    ]


def test_a_native_inference_folds_the_media_its_own_requests_carried() -> None:
    first = _request(_P)
    second = _request(_P, _X)
    history = fold_media_reports(
        (
            (request_media_showings(first), _report("m", sent=(_P,))),
            (
                request_media_showings(second),
                _report("m", sent=(_P,), refused=(_X,)),
            ),
        ),
        model="m",
    )

    # The third request carries both again and a new showing of the refused
    # bytes: the history covers the showings the earlier requests made.
    assert request_media_showings(_request(_P, _X, _X)) == {_P: 1, _X: 2}
    proven = _entry(history, _P)
    assert (proven.showings, proven.proven, proven.refused) == (1, (_IMAGE,), ())
    refused = _entry(history, _X)
    assert (refused.showings, refused.proven) == (1, ())
    assert refused.refused[0].rejection == _REJECTION
    # A request whose completion reported nothing settles nothing.
    assert (
        fold_media_reports(((request_media_showings(first), None),), model="m") is None
    )
