"""Damage what a Context's store holds of one ended Run's configuration."""

from helpers.http_sdk_lane_app import LaneHost, headers


async def admit_later_runs_under_another_configuration(host: LaneHost) -> None:
    """Keep a later Run from recording, or needing, the configuration to damage.

    A Host that stops may already have admitted the Run that answers the end of
    its code, and Runs with equal settings share one stored configuration.
    """

    changed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"profile": {"user_timezone": "Asia/Tokyo"}},
        headers=headers("another-configuration", "another-configuration"),
    )
    assert changed.status_code == 200, changed.text


__all__ = [
    "admit_later_runs_under_another_configuration",
]
