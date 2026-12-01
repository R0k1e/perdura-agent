"""Owner-scoped runtime bindings acquired from stored data-plane metadata."""

from __future__ import annotations

from typing import Annotated, Literal

from perdura.abi.notice.agent_context import (
    AgentDataPlaneSectionKindValue,
    SectionPlacement,
    normalize_data_plane_section_kind,
)
from perdura.abi.plugin.data_plane import (
    DataPlanePathsSource,
    DataPlaneResidentContentProvider,
    DataPlaneSourceKind,
)
from pydantic import BaseModel, ConfigDict, Field, SkipValidation, field_validator


class DataPlaneProviderBinding(BaseModel):
    """A callable the host invokes at assembly time with the Job it serves."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    kind: Literal[DataPlaneSourceKind.PROVIDER] = DataPlaneSourceKind.PROVIDER
    provider: SkipValidation[DataPlaneResidentContentProvider]


type DataPlaneContentSource = Annotated[
    DataPlanePathsSource | DataPlaneProviderBinding,
    Field(discriminator="kind"),
]


class DataPlaneSurfaceBinding(BaseModel):
    """One runtime binding of resident content in the Agent Data Plane.

    Resident means present in every Step's context without the Agent asking,
    as opposed to a tool that answers only when called. Neither source kind is
    privileged: whether the content is a file on disk or computed per Step is
    an implementation detail of one contributor.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    section_kind: AgentDataPlaneSectionKindValue = Field(min_length=1)
    title: str = Field(min_length=1)
    source: DataPlaneContentSource
    # Resident text is a definition by default: the common declared source is
    # a file, which does not change with the Step. A contributor whose content
    # is re-derived per Step declares STATE here, which is how the host's own
    # Memory Index reaches the state segment with no host-side branch.
    placement: SectionPlacement = SectionPlacement.DEFINITION

    @field_validator("section_kind", mode="before")
    @classmethod
    def _prefer_builtin_kind(cls, value: object) -> object:
        return normalize_data_plane_section_kind(value)


class OwnedDataPlaneSurfaceBinding(BaseModel):
    """One data-plane runtime binding paired with its owning contribution.

    A built-in reaches the Agent through this same pairing: what a built-in
    keeps is authorship, not privilege.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    owner: str = Field(min_length=1)
    declaration: DataPlaneSurfaceBinding
