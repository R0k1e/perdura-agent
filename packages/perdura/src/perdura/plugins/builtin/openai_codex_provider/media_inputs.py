"""Codex Responses media input assembly.

Provider-specific: turns a planned media presentation into Codex Responses
`input_image` / `input_text` parts, planning against `CODEX_MEDIA_CAPABILITIES`.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.media import (
    MediaBoundaryError,
    MediaPresentationKind,
    MediaProviderDiagnostic,
)
from perdura.abi.plugin.media_capabilities import MediaCapabilityRegistry
from perdura.abi.plugin.media_models import (
    MediaPlanningContext,
    MediaPresentationPlan,
)
from perdura.abi.plugin.media_planner import MediaPresentationPlanner
from perdura.plugins.builtin.openai_codex_provider.capabilities import (
    CODEX_MEDIA_CAPABILITIES,
)
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER
from perdura.plugins.media_renderer import (
    media_input_ref,
    prepare_media_bytes,
    render_presentation_artifacts,
)

_CODEX_MEDIA_REGISTRY = MediaCapabilityRegistry.from_capabilities(
    OPENAI_CODEX_PROVIDER, CODEX_MEDIA_CAPABILITIES
)


def codex_responses_parts_from_media_ref(
    part: dict[str, object], *, model: str
) -> tuple[dict[str, object], ...]:
    source = media_input_ref(part)
    planner = MediaPresentationPlanner(_CODEX_MEDIA_REGISTRY)
    plan = planner.plan(
        source,
        MediaPlanningContext(provider=OPENAI_CODEX_PROVIDER, model=model),
    )
    if plan.kind == MediaPresentationKind.DIRECT_IMAGE:
        return (_codex_input_image_part(plan, source.path),)
    if plan.kind == MediaPresentationKind.PDF_EXTRACTED_MARKDOWN:
        rendered = render_presentation_artifacts(plan)
        return tuple(_codex_input_text_part(artifact.path) for artifact in rendered)
    if plan.kind == MediaPresentationKind.PDF_RENDERED_PAGES:
        rendered = render_presentation_artifacts(plan)
        return tuple(
            _codex_input_image_part(plan, artifact.path) for artifact in rendered
        )
    raise MediaBoundaryError(
        _diagnostic(
            plan,
            path=source.path,
            expected_media_type=source.media_type,
            reason="unsupported media presentation for Codex Responses input",
            location="codex_responses_parts_from_media_ref",
        )
    )


def _codex_input_text_part(path: str) -> dict[str, object]:
    return {
        "type": "input_text",
        "text": prepare_media_bytes(path).raw.decode("utf-8"),
    }


def _codex_input_image_part(
    plan: MediaPresentationPlan,
    path: str,
) -> dict[str, object]:
    source_path = Path(path)
    if not source_path.is_file():
        raise MediaBoundaryError(
            _diagnostic(
                plan,
                path=path,
                expected_media_type=plan.output_media_type or plan.source.media_type,
                reason="media path is not a file",
                location="_codex_input_image_part",
            )
        )
    prepared = prepare_media_bytes(path)
    _verify_source_hash(plan, path=path, actual=prepared.sha256)
    media_type = plan.output_media_type or plan.source.media_type
    if not media_type.startswith("image/"):
        raise MediaBoundaryError(
            _diagnostic(
                plan,
                path=path,
                expected_media_type="image/*",
                reason="Codex input_image requires image media type",
                location="_codex_input_image_part",
            )
        )
    return {
        "type": "input_image",
        "image_url": f"data:{media_type};base64,{prepared.base64}",
    }


def _verify_source_hash(
    plan: MediaPresentationPlan,
    *,
    path: str,
    actual: str,
) -> None:
    if path != plan.source.path:
        return
    if actual == plan.source.sha256:
        return
    raise MediaBoundaryError(
        _diagnostic(
            plan,
            path=path,
            expected_media_type=plan.source.media_type,
            reason=f"source sha256 mismatch: expected={plan.source.sha256} actual={actual}",
            location="_verify_source_hash",
        )
    )


def _diagnostic(
    plan: MediaPresentationPlan,
    *,
    path: str,
    expected_media_type: str,
    reason: str,
    location: str,
) -> MediaProviderDiagnostic:
    return MediaProviderDiagnostic(
        location=location,
        reason=reason,
        path=path,
        expected_media_type=expected_media_type,
        actual_media_type=plan.source.media_type,
        plan_kind=plan.kind,
    )


__all__ = [
    "codex_responses_parts_from_media_ref",
]
