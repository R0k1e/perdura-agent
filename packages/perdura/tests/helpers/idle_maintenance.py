"""A conversation long enough for idle Maintenance to fold."""

from __future__ import annotations

from perdura.kernel.config import ExecutionConfig

from helpers.http_sdk_lane_app import LaneHost, headers

_FILLER = "Keep these ledger notes for later. "


def worth_folding(request: str) -> str:
    """*request* padded past idle Maintenance's minimum tail size."""

    minimum = ExecutionConfig.model_fields["maintenance_idle_min_tail_chars"].default
    return f"{request}. " + _FILLER * (minimum // len(_FILLER) + 1)


async def one_step_window(host: LaneHost) -> None:
    changed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"observation_window": 1}},
        headers=headers("one-step-window", "one-step-window"),
    )
    assert changed.status_code == 200, changed.text


def answer_for_idle(text: str) -> str:
    return f"await me.get(me.context.tail[-2]['sources'][0]).reply({text!r})"
