"""Read persisted Sandbox profile, boot-state and core-dump evidence."""

from __future__ import annotations

import json
from collections.abc import Collection
from pathlib import Path

from perdura.infra.diagnostics.diagnostic_bundle_observability import (
    ObservabilityCollectionResult,
    ObservabilityFileContentType,
    ObservabilityFilePayload,
    ObservabilityWarning,
)
from perdura.infra.persistence.context.layout import (
    BOOT_PROFILE_FILENAME,
    context_runtime_artifacts_root,
    runtime_boot_root,
)
from perdura.kernel.execution.termination import (
    CoreDump,
    core_dump_path,
    core_dumps_root,
)
from perdura.primitive.identities import ContextId

_SANDBOX_COLLECTOR_PRODUCER = "sb5_sandbox_collector"
_MAX_PROFILE_BYTES = 256 * 1024


def collect_diagnostic_bundle_sandbox(
    *, store_root: Path, context_id: str
) -> ObservabilityCollectionResult:
    """Collect the sandbox-boot section of a diagnostic bundle."""
    runtime_artifacts_root = context_runtime_artifacts_root(
        store_root.resolve(strict=False), ContextId(context_id)
    )
    profile = _collect_sandbox_profile(runtime_artifacts_root=runtime_artifacts_root)
    # An Inference records no execution attempt of its own.
    boot_state = _boot_state_placeholder(
        code="sandbox_boot_not_started",
        reason="An Inference records no sandbox boot state.",
    )
    return ObservabilityCollectionResult(
        files=(*profile.files, *boot_state.files),
        warnings=(*profile.warnings, *boot_state.warnings),
    )


def collect_context_core_dumps(
    *,
    store_root: Path,
    context_id: str,
    code_run_ids: Collection[str],
) -> tuple[tuple[CoreDump, ...], tuple[ObservabilityWarning, ...]]:
    """The dumps dying sandboxes of one Context left for the named CodeRuns.

    Each resident process writes at most one dump, under its own runtime
    identity, naming the CodeRun whose code was on the stack when it died; the
    CodeRun, not the process, selects it. Absence is the normal case and is
    not an anomaly: code that never died writes no dump, and neither does a
    process killed by a signal no handler can observe.
    """

    runtime_artifacts_root = context_runtime_artifacts_root(
        store_root.resolve(strict=False), ContextId(context_id)
    )
    dumps_root = core_dumps_root(runtime_artifacts_root)
    if not dumps_root.is_dir():
        return (), ()
    dumps: list[CoreDump] = []
    warnings: list[ObservabilityWarning] = []
    for residency in sorted(dumps_root.iterdir()):
        try:
            dump_path = core_dump_path(runtime_artifacts_root, residency.name)
        except ValueError:
            continue
        try:
            content = dump_path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            warnings.append(
                ObservabilityWarning(
                    code="agent_core_dump_unreadable",
                    message=(
                        "An agent core dump could not be read at "
                        f"{dump_path.resolve(strict=False).as_posix()}: {exc}"
                    ),
                )
            )
            continue
        try:
            dump = CoreDump.model_validate_json(content)
            if dump.context_id != context_id:
                raise ValueError("Core dump does not belong to the selected Context")
        except ValueError as exc:
            warnings.append(
                ObservabilityWarning(
                    code="agent_core_dump_invalid",
                    message=(
                        "An agent core dump failed schema validation at "
                        f"{dump_path.resolve(strict=False).as_posix()}: {exc}"
                    ),
                )
            )
            continue
        if dump.code_run_id in code_run_ids:
            dumps.append(dump)
    dumps.sort(key=lambda item: item.timestamp)
    return tuple(dumps), tuple(warnings)


def _collect_sandbox_profile(
    *, runtime_artifacts_root: Path
) -> ObservabilityCollectionResult:
    runtime_dir = runtime_artifacts_root
    boot_root = runtime_boot_root(runtime_dir)
    # Every boot under this Run's runtime root gets its own directory now
    # (`boot/<runtime-identity>/sandbox-profile.txt`) rather than a filename
    # prefix, so this still surfaces both the Run's own sandbox and any
    # nested check-script sandbox that ran under it, sorted by identity.
    profile_paths = (
        tuple(sorted(boot_root.glob(f"*/{BOOT_PROFILE_FILENAME}")))
        if boot_root.exists()
        else ()
    )
    if not profile_paths:
        return _profile_placeholder(
            code="sandbox_profile_missing",
            reason=(
                "No rendered sandbox profile was found under "
                f"{boot_root.resolve(strict=False).as_posix()}; it is written at "
                "sandbox start, so a run that never launched a sandbox has none."
            ),
        )
    fragments: list[str] = []
    for profile_path in profile_paths:
        try:
            text = profile_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fragments.append(f"===== {profile_path.parent.name} =====\n")
        fragments.append(text if text.endswith("\n") else text + "\n")
    body = "".join(fragments) or "No readable sandbox profile files.\n"
    encoded = body.encode("utf-8")
    if len(encoded) > _MAX_PROFILE_BYTES:
        encoded = encoded[-_MAX_PROFILE_BYTES:]
    return ObservabilityCollectionResult(
        files=(
            ObservabilityFilePayload(
                relative_path="profile",
                content_type=ObservabilityFileContentType.PLAIN_TEXT,
                producer_collector_name=_SANDBOX_COLLECTOR_PRODUCER,
                content=encoded,
            ),
        ),
        warnings=(),
    )


def _profile_placeholder(*, code: str, reason: str) -> ObservabilityCollectionResult:
    body = f"No sandbox profile captured.\n{reason}\n"
    return ObservabilityCollectionResult(
        files=(
            ObservabilityFilePayload(
                relative_path="profile",
                content_type=ObservabilityFileContentType.PLAIN_TEXT,
                producer_collector_name=_SANDBOX_COLLECTOR_PRODUCER,
                content=body.encode("utf-8"),
            ),
        ),
        warnings=(ObservabilityWarning(code=code, message=reason),),
    )


def _boot_state_placeholder(
    *,
    code: str,
    reason: str,
) -> ObservabilityCollectionResult:
    content = (
        json.dumps(
            {
                "schema_version": 1,
                "available": False,
                "reason": reason,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")
    return ObservabilityCollectionResult(
        files=(
            ObservabilityFilePayload(
                relative_path="boot_state",
                content_type=ObservabilityFileContentType.JSON,
                producer_collector_name=_SANDBOX_COLLECTOR_PRODUCER,
                content=content,
            ),
        ),
        warnings=(ObservabilityWarning(code=code, message=reason),),
    )


__all__ = ["collect_context_core_dumps", "collect_diagnostic_bundle_sandbox"]
