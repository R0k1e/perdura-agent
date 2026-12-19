"""Functional rendering of authored instructions and callable contracts."""

from __future__ import annotations

from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentCapabilityMember,
    AgentCapabilityMemberKind,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.kernel.execution.agent_capability_block import (
    render_static_prompt,
)


def _definition(
    *,
    base_instructions: tuple[str, ...] = (),
    capability_instruction: str = "",
    capabilities: tuple[AgentCapability, ...] = (),
) -> AgentDefinition:
    return AgentDefinition(
        base_instructions=base_instructions,
        capability_instruction=capability_instruction,
        capabilities=capabilities,
    )


def _data_plane() -> AgentDataPlane:
    return AgentDataPlane(
        context=AgentDataPlaneContext(context_id="context-1", instructions="Goal"),
        skills=(),
        timezone_policy=TimezonePolicy(),
    )


def _capability() -> AgentCapability:
    return AgentCapability(kind="primitive", name="noop", description="No-op.")


def test_both_authored_and_capabilities_empty() -> None:
    prompt = render_static_prompt(_definition(), data_plane=_data_plane())

    assert prompt == ""


def test_authored_present_capabilities_empty() -> None:
    prompt = render_static_prompt(
        _definition(base_instructions=("Follow the mission.",)),
        data_plane=_data_plane(),
    )

    assert prompt == "Follow the mission."


def test_authored_empty_capabilities_present() -> None:
    prompt = render_static_prompt(
        _definition(capabilities=(_capability(),)),
        data_plane=_data_plane(),
    )

    assert prompt == ("[Capabilities]\nprimitive noop: No-op.")


def test_authored_and_capabilities_both_present() -> None:
    prompt = render_static_prompt(
        _definition(
            base_instructions=("Follow the mission.",),
            capabilities=(_capability(),),
        ),
        data_plane=_data_plane(),
    )

    assert prompt == ("Follow the mission.\n\n[Capabilities]\nprimitive noop: No-op.")


def _call(name: str, *, shared_with: str | None = None) -> AgentCapabilityMember:
    return AgentCapabilityMember(
        kind=AgentCapabilityMemberKind.METHOD,
        name=name,
        signature=f"async def {name}(text)",
        shared_with=shared_with,
    )


def _handle(name: str, members: tuple[AgentCapabilityMember, ...]) -> AgentCapability:
    return AgentCapability(
        kind="handle",
        name=name,
        description=f"{name} fixture.",
        members=members,
    )


def _capability_lines(*capabilities: AgentCapability) -> list[str]:
    prompt = render_static_prompt(
        _definition(capabilities=capabilities), data_plane=_data_plane()
    )
    return prompt.split("[Capabilities]\n", 1)[1].splitlines()


def _top_level_handles(lines: list[str]) -> list[str]:
    return [line.split(":", 1)[0] for line in lines if line.startswith("handle ")]


def test_a_handle_lists_its_method_names_without_signatures() -> None:
    lines = _capability_lines(_handle("TargetHandle", (_call("read"), _call("ask"))))

    assert lines == ["handle TargetHandle: TargetHandle fixture.", "  read, ask"]


def test_a_handle_sharing_a_listed_handles_methods_is_written_inside_its_entry() -> (
    None
):
    target = _handle("TargetHandle", (_call("ask"), _call("send"), _call("read")))
    sharer = _handle(
        "SharerHandle",
        (
            _call("ask", shared_with="TargetHandle"),
            _call("read", shared_with="TargetHandle"),
            _call("reply"),
        ),
    )

    lines = _capability_lines(target, sharer)

    assert _top_level_handles(lines) == ["handle TargetHandle"]
    nested = next(
        index
        for index, line in enumerate(lines)
        if line.startswith("  handle SharerHandle")
    )
    folded = lines[nested + 1].strip()
    assert folded.startswith("TargetHandle's")
    assert "send" in folded and "reply" in folded
    assert "ask" not in folded and "read" not in folded
    assert not any("async def" in line for line in lines)


def test_a_handle_sharing_an_unlisted_handles_methods_keeps_its_own_entry() -> None:
    sharer = _handle(
        "SharerHandle", (_call("ask", shared_with="TargetHandle"), _call("reply"))
    )

    lines = _capability_lines(sharer)

    assert _top_level_handles(lines) == ["handle SharerHandle"]
    assert lines[-1] == "  ask, reply"
