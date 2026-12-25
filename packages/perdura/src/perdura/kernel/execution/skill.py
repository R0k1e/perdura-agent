"""One Skill lifecycle mechanism and Run-local references to frozen Plugin pins."""

from __future__ import annotations

from enum import StrEnum

from perdura.kernel.execution.skill_pin import ExecutionSkillPin as ExecutionSkillPin


class SkillState(StrEnum):
    INACTIVE = "inactive"
    ACTIVE = "active"
