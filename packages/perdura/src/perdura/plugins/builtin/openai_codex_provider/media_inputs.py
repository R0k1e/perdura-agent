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
    MediaInputRef,
    MediaPlanningContext,
    MediaPresentationPlan,
)
from perdura.abi.plugin.media_planner import MediaPresentationPlanner
from perdura.plugins.builtin.openai_codex_provider.capabilities import (
    CODEX_MEDIA_CAPABILITIES,
)
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER
from perdura.plugins.media_renderer import (
    prepare_media_bytes,
    render_presentation_artifacts,
)

_CODEX_MEDIA_REGISTRY = MediaCapabilityRegistry.from_capabilities(
    OPENAI_CODEX_PROVIDER, CODEX_MEDIA_CAPABILITIES
)


def codex_responses_parts_from_media_ref(
    part: dict[str, object], *, model: str
) -> tuple[dict[str, object], ...]:
    source = _media_input_ref_from_part(part)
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


def _media_input_ref_from_part(part: dict[str, object]) -> MediaInputRef:
    media_type = _required_str(part, "media_type")
    return MediaInputRef(
        path=_required_str(part, "path"),
        filename=_optional_str(part, "filename"),
        media_type=media_type,
        sha256=_required_str(part, "sha256"),
        source_path=_required_str(part, "source_path"),
        resource_id=_required_str(part, "resource_id"),
        page=_optional_int(part, "page"),
        page_count=_optional_int(part, "page_count"),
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


def _required_str(part: dict[str, object], field: str) -> str:
    value = part.get(field)
    if isinstance(value, str) and value.strip():
        return value
    raise ValueError(
        "media_ref is missing required string field: "
        f"field={field!r} keys={sorted(part)}"
    )


def _optional_str(part: dict[str, object], field: str) -> str:
    value = part.get(field)
    return value if isinstance(value, str) else ""


def _optional_int(part: dict[str, object], field: str) -> int | None:
    value = part.get(field)
    return value if isinstance(value, int) else None


__all__ = [
    "codex_responses_parts_from_media_ref",
]
