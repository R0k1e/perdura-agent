from __future__ import annotations

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.plugin.runtime_settings import (
    MCPServerConfig,
    MCPTextValue,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.contracts.public.context_completion import (
    ContextCompletionReport,
    ContextPendingInteraction,
)
from perdura.contracts.public.context_creation import ContextCreateSpec
from pydantic import ValidationError


def test_context_spec_requires_explicit_reproducible_controls() -> None:
    with pytest.raises(ValidationError):
        ContextCreateSpec.model_validate({})


def test_context_spec_defaults_to_interactive_and_accepts_non_interactive_mode() -> (
    None
):
    assert (
        ContextCreateSpec(model_id="fake-model", mcp_servers=()).interaction_mode
        is RunInteractionMode.INTERACTIVE
    )
    assert (
        ContextCreateSpec(
            model_id="fake-model",
            mcp_servers=(),
            interaction_mode=RunInteractionMode.NON_INTERACTIVE,
        ).interaction_mode
        is RunInteractionMode.NON_INTERACTIVE
    )


def test_waiting_completion_may_wait_on_the_requester_alone() -> None:
    waiting = ContextCompletionReport(
        context_id="context-1",
        status="pending",
        execution_status="waiting",
        own_step_count=0,
        step_count=0,
        usage={},
        active_duration_ms=0,
        retry_count=0,
    )
    assert waiting.interaction is None
    assert waiting.duration_ms is None
    interaction = ContextPendingInteraction(
        message_id="request-1",
        channel_id="channel-1",
        intent="confirmation",
        title="Confirm",
        body="Proceed?",
    )
    result = waiting.model_copy(update={"interaction": interaction})
    assert result.interaction == interaction
    assert result.duration_ms is None


def test_nonempty_mcp_catalog_needs_no_broad_network_capability() -> None:
    spec = ContextCreateSpec(
        model_id="fake-model",
        mcp_servers=(MCPServerConfig(name="local", command="mcp-server"),),
    )

    assert spec.mcp_servers[0].name == "local"


def test_context_mcp_catalog_distinguishes_text_and_secret_references() -> None:
    spec = ContextCreateSpec(
        model_id="fake-model",
        mcp_servers=(
            MCPServerConfig(
                name="remote",
                transport="streamable-http",
                url="https://example.test/mcp",
                env={"LOG_LEVEL": MCPTextValue(value="info")},
                headers={"Authorization": OpaqueSecretRef(name="mcp-auth-token")},
            ),
        ),
    )

    dumped = spec.model_dump(mode="json")["mcp_servers"][0]
    assert dumped["env"]["LOG_LEVEL"] == {"kind": "text", "value": "info"}
    assert dumped["headers"]["Authorization"] == {
        "kind": "opaque_secret_ref",
        "name": "mcp-auth-token",
    }


def test_context_mcp_catalog_rejects_untyped_plaintext_carriers() -> None:
    with pytest.raises(ValidationError):
        MCPServerConfig(
            name="remote",
            transport="streamable-http",
            url="https://example.test/mcp",
            headers={"Authorization": "Bearer secret"},
        )


def test_context_spec_accepts_absolute_package_source_paths() -> None:
    spec = ContextCreateSpec(
        model_id="fake-model",
        mcp_servers=(),
        plugins=("/srv/skills/vendor-onboarding", "/srv/skills/bundle.zip"),
    )

    assert [str(source) for source in spec.plugins] == [
        "/srv/skills/vendor-onboarding",
        "/srv/skills/bundle.zip",
    ]


def test_context_spec_defaults_to_no_declared_packages() -> None:
    spec = ContextCreateSpec(model_id="fake-model", mcp_servers=())

    assert spec.plugins == ()


@given(
    source=st.one_of(
        st.just(""),
        st.from_regex(r"[a-zA-Z0-9_.-][a-zA-Z0-9_./-]{0,30}", fullmatch=True),
    )
)
@example(source="vendor-onboarding")
@example(source="")
def test_context_spec_rejects_nonabsolute_package_sources(source: str) -> None:
    with pytest.raises(ValidationError, match="absolute host source path"):
        ContextCreateSpec(model_id="fake-model", mcp_servers=(), plugins=(source,))
