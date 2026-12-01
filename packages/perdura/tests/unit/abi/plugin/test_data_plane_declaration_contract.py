"""What a data-plane surface declaration accepts, and what it refuses outright.

Two facts are settled here rather than at resolution time, because they are
properties of the declared value and nothing about the Job can change them: a
declared location names a root and stays inside it, and a declaration always
names at least one source of content.

The section kind is the third: built-in kinds resolve to their enum member so
one kind never has two in-memory identities, while a name the runtime does not
own is carried as text.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.agent_context import AgentDataPlaneSectionKind
from perdura.abi.plugin.data_plane import (
    DataPlaneContentPath,
    DataPlaneContentRoot,
    DataPlanePathsSource,
    DataPlaneResidentContentRequest,
    DataPlaneSourceKind,
)
from perdura.abi.plugin.data_plane_binding import (
    DataPlaneProviderBinding,
    DataPlaneSurfaceBinding,
)
from perdura.primitive.identities import ContextId, RunId
from pydantic import ValidationError

_SEGMENT = st.text(
    alphabet=st.characters(
        min_codepoint=0x21,
        max_codepoint=0x7E,
        blacklist_characters="/",
    ),
    min_size=1,
    max_size=8,
).filter(lambda part: part not in {"..", "."})


@given(segments=st.lists(_SEGMENT, min_size=1, max_size=4))
def test_a_contained_relative_path_is_accepted_unchanged(
    segments: list[str],
) -> None:
    relative_path = "/".join(segments)

    declared = DataPlaneContentPath(
        root=DataPlaneContentRoot.CONTEXT_SHARED,
        relative_path=relative_path,
    )

    assert declared.relative_path == relative_path
    assert declared.root is DataPlaneContentRoot.CONTEXT_SHARED


@given(
    prefix=st.lists(_SEGMENT, max_size=2),
    suffix=st.lists(_SEGMENT, max_size=2),
)
def test_a_path_escaping_through_a_parent_segment_is_refused(
    prefix: list[str],
    suffix: list[str],
) -> None:
    relative_path = "/".join([*prefix, "..", *suffix])

    with pytest.raises(ValidationError) as failure:
        DataPlaneContentPath(
            root=DataPlaneContentRoot.RUN_WORKDIR,
            relative_path=relative_path,
        )

    # The refusal names the path it refused, so a Plugin author can find it.
    assert repr(relative_path) in str(failure.value)


@given(segments=st.lists(_SEGMENT, min_size=1, max_size=3))
def test_an_absolute_path_is_refused(segments: list[str]) -> None:
    relative_path = "/" + "/".join(segments)

    with pytest.raises(ValidationError) as failure:
        DataPlaneContentPath(
            root=DataPlaneContentRoot.CONTEXT_SHARED,
            relative_path=relative_path,
        )

    assert repr(relative_path) in str(failure.value)


def test_an_empty_relative_path_is_refused() -> None:
    with pytest.raises(ValidationError):
        DataPlaneContentPath(
            root=DataPlaneContentRoot.CONTEXT_SHARED,
            relative_path="",
        )


def test_a_paths_source_must_name_at_least_one_location() -> None:
    """A declaration naming nothing is not a declaration."""

    with pytest.raises(ValidationError):
        DataPlanePathsSource(paths=())


def test_a_builtin_section_kind_resolves_to_its_enum_member() -> None:
    """One kind, one in-memory identity: a smart union would leave the text."""

    declaration = DataPlaneSurfaceBinding(
        section_kind="instructions",
        title="Instructions",
        source=DataPlanePathsSource(
            paths=(
                DataPlaneContentPath(
                    root=DataPlaneContentRoot.CONTEXT_SHARED,
                    relative_path="AGENTS.md",
                ),
            )
        ),
    )

    assert declaration.section_kind is AgentDataPlaneSectionKind.INSTRUCTIONS


def test_a_kind_the_runtime_does_not_own_is_carried_as_text() -> None:
    declaration = DataPlaneSurfaceBinding(
        section_kind="deployment_rules",
        title="Deployment Rules",
        source=DataPlanePathsSource(
            paths=(
                DataPlaneContentPath(
                    root=DataPlaneContentRoot.RUN_WORKDIR,
                    relative_path="docs/deploy.md",
                ),
            )
        ),
    )

    assert declaration.section_kind == "deployment_rules"
    assert not isinstance(declaration.section_kind, AgentDataPlaneSectionKind)


@pytest.mark.anyio
async def test_a_provider_source_is_discriminated_from_a_paths_source() -> None:
    async def _provider(request: DataPlaneResidentContentRequest) -> str | None:
        return f"resident text for {request.context_id}/{request.run_id}"

    declaration = DataPlaneSurfaceBinding(
        section_kind="deployment_rules",
        title="Deployment Rules",
        source=DataPlaneProviderBinding(provider=_provider),
    )

    assert declaration.source.kind is DataPlaneSourceKind.PROVIDER
    answered = await declaration.source.provider(
        DataPlaneResidentContentRequest(
            context_id=ContextId("context-3"),
            run_id=RunId("run-9"),
        )
    )
    assert answered == "resident text for context-3/run-9"
