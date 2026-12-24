"""Behavior: the user timezone is stored only when a scope set it.

A commit writes `profile.user_timezone` down only when a scope chose it;
the host fills the timezone of an instance that chose none, and that value is
never pinned into the log.
"""

from __future__ import annotations

import json

from helpers.instance_state import build_empty_instance_settings
from perdura.kernel.actor.instance_current_state import (
    instance_partition_rows,
    partition_row_delta,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsState,
)
from perdura.kernel.messaging.actor_current_state import ActorStatePartition


def _committed_settings_payload(settings: InstanceSettingsState) -> dict[str, object]:
    """The record a commit writes for these settings.

    Goes through the row writer rather than the private value builder, so it
    asserts what actually reaches the log.
    """
    partition = ActorStatePartition.INSTANCE_SETTINGS
    delta = partition_row_delta(
        partition,
        instance_partition_rows(
            InstanceState(settings=build_empty_instance_settings()), partition
        ),
        instance_partition_rows(InstanceState(settings=settings), partition),
    )
    assert delta is not None, "expected the settings partition to change"
    upserts = delta.upserts
    assert len(upserts) == 1, f"expected one settings record; count={len(upserts)}"
    return json.loads(upserts[0].payload_json)


def test_a_host_supplied_timezone_is_not_written_back() -> None:
    materialized = InstanceSettingsState(
        user_timezone="Asia/Shanghai", explicit_fields=(), seed=7
    )

    assert _committed_settings_payload(materialized)["user_timezone"] is None


def test_a_timezone_a_scope_set_is_written_back() -> None:
    chosen = InstanceSettingsState(
        user_timezone="Asia/Shanghai",
        explicit_fields=(InstanceSettingField.USER_TIMEZONE,),
        seed=7,
    )

    assert _committed_settings_payload(chosen)["user_timezone"] == "Asia/Shanghai"
