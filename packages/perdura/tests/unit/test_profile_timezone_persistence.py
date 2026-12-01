"""Behavior: the user timezone is stored only when a scope set it.

A commit plan writes `profile.user_timezone` down only when a scope chose it;
the host fills the timezone of an instance that chose none, and that value is
never pinned into the log.
"""

from __future__ import annotations

import json

from helpers.instance_state import build_empty_instance_settings
from perdura.kernel.actor.instance_current_state import plan_instance_state_commit
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsState,
)
from perdura.kernel.messaging.actor_current_state import ActorStatePartition
from perdura.primitive.identities import LogPosition


def _committed_settings_payload(settings: InstanceSettingsState) -> dict[str, object]:
    """The record a commit plan would write for these settings.

    Goes through the public commit planner rather than the private value
    builder, so it asserts what actually reaches the log.
    """
    previous = InstanceState(settings=build_empty_instance_settings())
    plan = plan_instance_state_commit(
        previous,
        InstanceState(settings=settings),
        resulting_position=LogPosition(2),
    )
    settings_deltas = [
        delta
        for delta in plan.partition_deltas
        if delta.partition is ActorStatePartition.INSTANCE_SETTINGS
    ]
    assert len(settings_deltas) == 1, (
        "expected the settings partition to change; "
        f"partitions={[d.partition for d in plan.partition_deltas]}"
    )
    upserts = settings_deltas[0].upserts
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
