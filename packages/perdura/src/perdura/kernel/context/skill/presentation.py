"""What a Task reads when its own Skill set changes, and that the change wakes it.

A Skill's instructions enter the next Step's [Instructions], so a Task that
activates or deactivates a Skill and then parks has changed what its next Step
reads. The fact is delivered to its own Run as one small mailbox item, and the
delivery is a wake: the Task is never parked on a change nothing else will
report.
"""

from __future__ import annotations

from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OwnRunAudience,
    WakeAlways,
)

SKILL_CHANGE_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    wake=WakeAlways(),
)
