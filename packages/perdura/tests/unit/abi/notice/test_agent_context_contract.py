from __future__ import annotations

import pytest
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentCapabilityMember,
    AgentCapabilityMemberKind,
    AgentDataPlaneSection,
    AgentPromptWindowPolicy,
    SectionPlacement,
)
from perdura.abi.notice.data_plane_observation import AgentDataPlaneFunction
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.primitive.identities import StepId
from pydantic import ValidationError


def test_agent_capability_members_name_tool_and_handle_identities_with_a_closed_kind() -> (
    None
):
    capability = AgentCapability(
        kind="module",
        name="shell",
        description="Run managed commands.",
        members=(
            AgentCapabilityMember(
                kind=AgentCapabilityMemberKind.HANDLE,
                name="ShellSessionHandle",
            ),
            AgentCapabilityMember(
                kind=AgentCapabilityMemberKind.TOOL,
                name="external",
                signature="await shell.external(command: str) -> str",
                description="Run one external command.",
            ),
        ),
    )

    assert capability.model_dump(mode="json")["members"] == [
        {
            "kind": "handle",
            "name": "ShellSessionHandle",
            "signature": None,
            "description": None,
            "shared_with": None,
            "catalog_signed": False,
            "members": [],
        },
        {
            "kind": "tool",
            "name": "external",
            "signature": "await shell.external(command: str) -> str",
            "description": "Run one external command.",
            "shared_with": None,
            "catalog_signed": False,
            "members": [],
        },
    ]
    with pytest.raises(ValidationError, match="Input should be"):
        AgentCapability.model_validate(
            {
                "kind": "module",
                "name": "shell",
                "description": "Run managed commands.",
                "members": [{"kind": "protocol", "name": "spawn"}],
            }
        )


def test_a_handle_member_carries_the_methods_called_on_it() -> None:
    """CAT-RECEIVER-001: a method and a shape nest under the Handle they belong to."""

    handle = AgentCapabilityMember(
        kind=AgentCapabilityMemberKind.HANDLE,
        name="WorkItemHandle",
        members=(
            AgentCapabilityMember(
                kind=AgentCapabilityMemberKind.SHAPE,
                name="WorkItemStateDict",
                signature='WorkItemStateDict = {"phase": str}',
            ),
            AgentCapabilityMember(
                kind=AgentCapabilityMemberKind.METHOD,
                name="start",
                signature="async def start() -> WorkItemStateDict",
                description="Start this ready WorkItem.",
            ),
        ),
    )

    assert [member.name for member in handle.members] == ["WorkItemStateDict", "start"]


@pytest.mark.parametrize(
    ("outer", "inner"),
    [
        (AgentCapabilityMemberKind.TOOL, AgentCapabilityMemberKind.METHOD),
        (AgentCapabilityMemberKind.METHOD, AgentCapabilityMemberKind.SHAPE),
        (AgentCapabilityMemberKind.HANDLE, AgentCapabilityMemberKind.HANDLE),
        (AgentCapabilityMemberKind.HANDLE, AgentCapabilityMemberKind.TOOL),
    ],
)
def test_only_a_handle_nests_and_only_methods_and_shapes(
    outer: AgentCapabilityMemberKind, inner: AgentCapabilityMemberKind
) -> None:
    with pytest.raises(ValidationError, match="nest"):
        AgentCapabilityMember(
            kind=outer,
            name="Outer",
            members=(AgentCapabilityMember(kind=inner, name="inner"),),
        )


@pytest.mark.parametrize("coroutine", [False, True])
def test_current_function_observation_states_its_coroutine_annotation(
    coroutine: bool,
) -> None:
    payload = {
        "public_path": "transform",
        "signature": "transform(value)",
        "documentation_summary": "Transform one value.",
        "is_coroutine": coroutine,
        "created_step_id": StepId("step-1"),
        "last_modified_step_id": StepId("step-1"),
    }
    observed = AgentDataPlaneFunction.model_validate(payload)
    assert observed.is_coroutine is coroutine
    with pytest.raises(ValidationError, match="is_coroutine"):
        AgentDataPlaneFunction.model_validate(
            {name: value for name, value in payload.items() if name != "is_coroutine"}
        )
    with pytest.raises(ValidationError, match="is_coroutine"):
        AgentDataPlaneFunction.model_validate({**payload, "is_coroutine": None})


@pytest.mark.parametrize("placement", tuple(SectionPlacement))
def test_current_rendered_section_requires_its_placement(
    placement: SectionPlacement,
) -> None:
    payload = {
        "kind": "contributed_section",
        "title": "Contributed section",
        "body": "Current content.",
        "placement": placement,
    }
    section = AgentDataPlaneSection.model_validate(payload)
    assert section.placement is placement
    with pytest.raises(ValidationError, match="placement"):
        AgentDataPlaneSection.model_validate(
            {name: value for name, value in payload.items() if name != "placement"}
        )


@pytest.mark.parametrize(
    "field", ["retained_turn_window_mode", "replay_retained_calls"]
)
def test_current_window_policy_requires_explicit_mode_and_replay(field: str) -> None:
    payload = {
        "observation_window": 2,
        "code_context_keep_steps": 0,
        "retained_turn_window_mode": RetainedTurnWindowMode.BOUNDED,
        "replay_retained_calls": True,
    }
    policy = AgentPromptWindowPolicy.model_validate(payload)
    assert policy.retained_turn_window_mode is RetainedTurnWindowMode.BOUNDED
    assert policy.replay_retained_calls is True
    with pytest.raises(ValidationError, match=field):
        AgentPromptWindowPolicy.model_validate(
            {name: value for name, value in payload.items() if name != field}
        )
