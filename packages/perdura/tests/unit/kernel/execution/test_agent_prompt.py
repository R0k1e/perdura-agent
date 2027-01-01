from __future__ import annotations

import itertools

import pytest
from helpers.window_policies import window_policy
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
)
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    AgentProviderMessage,
    AgentProviderRole,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_cache import (
    agent_prompt_cache_prefix,
)
from perdura.kernel.execution.agent_prompt_rendering import (
    render_data_plane_sections,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.primitive.identities import (
    MessageId,
)

# The kind a declared Plugin data-plane surface contributes: the open arm of
# AgentDataPlaneSectionKindValue, which build_data_plane_sections emits verbatim
# for each resolved contribution. A cache-prefix fixture needs one section that
# the boundary set does not name, and this is the only such section a producer
# actually emits -- every built-in kind outside the boundary set is either a
# state-placement section the definition segment never carries or a member no
# renderer constructs at all.
_CONTRIBUTED_SECTION_KIND = "deployment_rules"


def _cache_snapshot(
    sections: tuple[AgentDataPlaneSection, ...],
    *,
    contract_version: int = AGENT_PROMPT_CONTRACT_VERSION,
) -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_visible_messages=(),
        window_policy=window_policy(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=contract_version,
        static_prompt_content="system instructions",
        context_prefix=ContextPrefix(
            sections=sections,
        ),
        retained_turns=(),
        current_mailbox_content="live mailbox",
        current_inbox_message_ids=(MessageId("message-1"),),
        timezone_policy=TimezonePolicy(),
    )


def test_cache_prefix_stops_before_code_history_and_ignores_suffix_changes() -> None:
    stable = (
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.CONTEXT,
            title="Context",
            body="resident Context",
            placement=SectionPlacement.DEFINITION,
        ),
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
            title="Instructions",
            body="resident instructions",
            placement=SectionPlacement.DEFINITION,
        ),
    )
    first = _cache_snapshot(
        (
            *stable,
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CODE_HISTORY,
                title="Code History",
                body="history one",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed one",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )
    second = _cache_snapshot(
        (
            *stable,
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CODE_HISTORY,
                title="Code History",
                body="history two",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed two",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )

    first_prefix = agent_prompt_cache_prefix(first)
    second_prefix = agent_prompt_cache_prefix(second)

    if first_prefix is None or second_prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    stable_text = render_data_plane_sections(stable)
    assert first_prefix.directive.content_characters == len(stable_text)
    assert first_prefix.stable_prompt_characters == len("system instructions") + len(
        stable_text
    )
    assert first_prefix.directive.fingerprint == second_prefix.directive.fingerprint
    assert first.provider_messages[1].content != second.provider_messages[1].content


def test_cache_prefix_without_code_history_stops_before_live_functions() -> None:
    snapshot = _cache_snapshot(
        (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Context",
                body="resident Context",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.FUNCTIONS,
                title="Functions",
                body="live functions",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed notes",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert prefix.directive.content_characters == len(
        render_data_plane_sections(snapshot.data_plane_sections[:1])
    )


def _context_and_history_snapshot(history_body: str) -> AgentPromptSnapshot:
    return _cache_snapshot(
        (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Context",
                body="resident Context",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CODE_HISTORY,
                title="Code History",
                body=history_body,
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed notes",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )


def test_cache_prefix_extended_boundary_ends_immediately_after_code_history() -> None:
    context_section = AgentDataPlaneSection(
        kind=AgentDataPlaneSectionKind.CONTEXT,
        title="Context",
        body="resident Context",
        placement=SectionPlacement.DEFINITION,
    )
    history_section = AgentDataPlaneSection(
        kind=AgentDataPlaneSectionKind.CODE_HISTORY,
        title="Code History",
        body="history one",
        placement=SectionPlacement.DEFINITION,
    )
    snapshot = _cache_snapshot(
        (
            context_section,
            history_section,
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed notes",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    expected_extended_text = render_data_plane_sections(
        (context_section, history_section)
    )
    assert prefix.directive.extended is not None
    assert prefix.directive.extended.content_characters == len(expected_extended_text)
    assert prefix.extended_prompt_characters == len("system instructions") + len(
        expected_extended_text
    )
    # The extended boundary never contributes to the routing identity.
    assert prefix.directive.extended.fingerprint != prefix.directive.fingerprint


def test_cache_prefix_without_code_history_has_no_extended_boundary() -> None:
    snapshot = _cache_snapshot(
        (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Context",
                body="resident Context",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.FUNCTIONS,
                title="Functions",
                body="live functions",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed notes",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert prefix.directive.extended is None
    assert prefix.extended_prompt_characters is None


def test_cache_prefix_treats_a_contributed_section_kind_as_stable_content() -> None:
    """A declared contribution outside volatile kinds stays in the prefix."""

    sections = (
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.CONTEXT,
            title="Context",
            body="resident Context",
            placement=SectionPlacement.DEFINITION,
        ),
        AgentDataPlaneSection(
            kind=_CONTRIBUTED_SECTION_KIND,
            title="Deployment Rules",
            body="a declared contribution's own body",
            placement=SectionPlacement.DEFINITION,
        ),
    )
    snapshot = _cache_snapshot(sections)

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    expected_stable_text = render_data_plane_sections(sections)
    assert prefix.directive.content_characters == len(expected_stable_text)


def test_declared_and_builtin_section_kinds_keep_their_current_identity() -> None:
    contributed = AgentDataPlaneSection.model_validate(
        {
            "kind": "plugin_status",
            "title": "Plugin status",
            "body": "Current status.",
            "placement": SectionPlacement.STATE,
        }
    )
    assert contributed.kind == "plugin_status"
    assert contributed.model_dump(mode="json")["kind"] == "plugin_status"
    assert contributed.placement is SectionPlacement.STATE

    builtin = AgentDataPlaneSection.model_validate(
        {
            "kind": "variables",
            "title": "Variables",
            "body": "rows: list = [1]",
            "placement": SectionPlacement.STATE,
        }
    )
    assert builtin.kind is AgentDataPlaneSectionKind.VARIABLES


@given(
    fragments=st.lists(
        st.text(min_size=1, max_size=12),
        min_size=2,
        max_size=5,
    ),
)
def test_code_history_growth_leaves_the_routing_prefix_unchanged_while_extended_moves(
    fragments: list[str],
) -> None:
    """Appending to Code History must never change the routing prefix, its
    fingerprint, or the key it derives, while the extended fingerprint changes with
    every append."""

    # Cumulative concatenation simulates append-only Code History growth:
    # each body is a strict extension of the previous one.
    bodies = list(itertools.accumulate(fragments))
    prefixes = [
        agent_prompt_cache_prefix(_context_and_history_snapshot(body))
        for body in bodies
    ]
    for prefix in prefixes:
        if prefix is None:
            raise AssertionError("current prompt snapshots must expose a cache prefix")

    routing_fingerprints = {
        prefix.directive.fingerprint for prefix in prefixes if prefix
    }
    routing_characters = {
        prefix.directive.content_characters for prefix in prefixes if prefix
    }
    assert len(routing_fingerprints) == 1
    assert len(routing_characters) == 1

    extended_fingerprints = [
        prefix.directive.extended.fingerprint
        for prefix in prefixes
        if prefix is not None and prefix.directive.extended is not None
    ]
    assert len(extended_fingerprints) == len(bodies)
    # Every distinct body (lengths grow strictly since fragments are non-empty)
    # must project a distinct extended fingerprint.
    assert len(set(extended_fingerprints)) == len(extended_fingerprints)


def test_compaction_changes_the_extended_fingerprint_and_leaves_the_key_unchanged() -> (
    None
):
    """A Compression Step replaces Code History's eligible prefix with a
    range-anchored index rather than appending to it; this must still change
    only the extended fingerprint, never the routing prefix or key."""

    before = _context_and_history_snapshot("step 10 entry\nstep 11 entry")
    after = _context_and_history_snapshot("steps 1-11 compacted; see run log")

    before_prefix = agent_prompt_cache_prefix(before)
    after_prefix = agent_prompt_cache_prefix(after)

    if before_prefix is None or after_prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert before_prefix.directive.fingerprint == after_prefix.directive.fingerprint
    assert (
        before_prefix.directive.content_characters
        == after_prefix.directive.content_characters
    )
    if (
        before_prefix.directive.extended is None
        or after_prefix.directive.extended is None
    ):
        raise AssertionError(
            "code-history-bearing snapshots must expose an extended boundary"
        )
    assert (
        before_prefix.directive.extended.fingerprint
        != after_prefix.directive.extended.fingerprint
    )


def _provider_snapshot(content):
    class RecordedProviderSnapshot(AgentPromptSnapshot):
        @property
        def provider_messages(self):
            return (
                AgentProviderMessage(
                    role=AgentProviderRole.SYSTEM, content="system instructions"
                ),
                AgentProviderMessage(role=AgentProviderRole.USER, content=content),
            )

    section = AgentDataPlaneSection(
        kind=AgentDataPlaneSectionKind.CONTEXT,
        title="Context",
        body="hello",
        placement=SectionPlacement.DEFINITION,
    )
    return RecordedProviderSnapshot.model_validate(
        _cache_snapshot((section,)).model_dump()
    )


def test_cache_prefix_reads_the_leading_text_of_a_multimodal_provider_message() -> None:
    text = render_data_plane_sections(
        (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Context",
                body="hello",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )
    plain = agent_prompt_cache_prefix(_provider_snapshot(text))
    multimodal = agent_prompt_cache_prefix(
        _provider_snapshot(
            (
                {"type": "text", "text": text},
                {"type": "media_ref", "path": "x"},
            )
        )
    )
    assert plain is not None
    assert plain.directive.content_characters == len(text)
    assert multimodal == plain


@pytest.mark.parametrize("content", [({"type": "media_ref", "path": "x"},), ()])
def test_cache_prefix_refuses_provider_content_without_leading_text(content) -> None:
    with pytest.raises(ValueError):
        agent_prompt_cache_prefix(_provider_snapshot(content))


# ---------------------------------------------------------------------------
# The state segment is stated once, then what changed (PROMPT-TAIL-007/009/010)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("offset", (-1, 1))
def test_another_prompt_contract_is_refused(offset: int) -> None:
    snapshot = _cache_snapshot(())
    payload = snapshot.model_dump(mode="json")
    payload["contract_version"] = snapshot.contract_version + offset
    with pytest.raises(ValueError):
        AgentPromptSnapshot.model_validate(payload)
