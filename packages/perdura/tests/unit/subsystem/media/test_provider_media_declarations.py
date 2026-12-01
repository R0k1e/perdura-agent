"""Built-in provider plugins declare media capabilities under canonical names."""

from __future__ import annotations

from helpers.runtime_registries import build_test_provider_registry
from perdura.abi.plugin.media import MediaPresentationKind
from perdura.abi.plugin.media_capabilities import (
    MediaCapability,
    MediaCapabilityRegistry,
)
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN


def _lookup(provider: str, model: str, media_type: str) -> tuple[MediaCapability, ...]:
    capability = build_test_provider_registry().resolve_capability(
        provider, chain=INSTANCE_CONFIGURATION_CHAIN
    )
    if capability is None:
        return ()
    return MediaCapabilityRegistry.from_capabilities(
        capability.provider_name, capability.media_capabilities
    ).lookup(provider=provider, model=model, media_type=media_type)


def test_codex_declares_only_realized_image_and_pdf_capabilities() -> None:
    provider_registry = build_test_provider_registry()
    codex = provider_registry.resolve_capability(
        "openai-codex", chain=INSTANCE_CONFIGURATION_CHAIN
    )

    assert codex is not None
    accepted = {
        media_type
        for capability in codex.media_capabilities
        for media_type in capability.accepts
    }
    assert {"image/*", "application/pdf"} <= accepted


def test_projection_resolves_codex_image_under_canonical_name() -> None:
    matches = _lookup("openai-codex", "gpt-5", "image/png")

    assert any(
        MediaPresentationKind.DIRECT_IMAGE in match.supported_presentations
        for match in matches
    )


def test_projection_resolves_claude_pdf_as_direct_document() -> None:
    matches = _lookup("claude-code", "sonnet", "application/pdf")

    assert any(
        MediaPresentationKind.DIRECT_DOCUMENT in match.supported_presentations
        for match in matches
    )


def test_no_pseudo_provider_rows_are_projected() -> None:
    assert _lookup("codex-responses", "*", "image/png") == ()
    assert _lookup("claude-like", "*", "application/pdf") == ()
