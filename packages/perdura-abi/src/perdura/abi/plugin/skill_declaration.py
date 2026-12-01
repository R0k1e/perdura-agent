"""Package-relative Skill declaration carried by a Plugin package."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, field_validator

_SKILL_NAME_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")


class PluginSkillDeclaration(BaseModel):
    """Metadata and member identity for one package-owned SKILL.md."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    description: str = Field(min_length=1, max_length=1024)
    entrypoint: str = Field(min_length=1)
    when_to_use: str = ""

    @field_validator("name", "description", "entrypoint")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("PluginSkillDeclaration fields must be non-empty")
        return normalized

    @field_validator("when_to_use")
    @classmethod
    def _strip_optional_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("name")
    @classmethod
    def _validate_uri_authority_name(cls, value: str) -> str:
        if _SKILL_NAME_PATTERN.fullmatch(value) is None:
            raise ValueError(
                "PluginSkillDeclaration.name must follow the Agent Skills name grammar; "
                f"value={value!r} pattern={_SKILL_NAME_PATTERN.pattern!r}"
            )
        if "--" in value:
            raise ValueError(
                "PluginSkillDeclaration.name must not contain consecutive hyphens; "
                f"value={value!r}"
            )
        return value

    @field_validator("entrypoint")
    @classmethod
    def _validate_package_member(cls, value: str) -> str:
        member = PurePosixPath(value)
        if (
            member.is_absolute()
            or "\\" in value
            or any(part in {"", ".", ".."} for part in member.parts)
        ):
            raise ValueError(
                "PluginSkillDeclaration.entrypoint must be one safe "
                f"package-relative member; value={value!r}"
            )
        return member.as_posix()


__all__ = ["PluginSkillDeclaration"]
