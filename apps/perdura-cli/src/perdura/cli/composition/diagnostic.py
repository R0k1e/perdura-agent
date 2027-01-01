"""`perdura export diagnose`: the sole local redacted support exporter."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import typer
from perdura.cli.protocol_stdout import protocol_stdout
from perdura.infra.config.paths import (
    PerduraPaths,
    ensure_instance_dir,
    resolve_perdura_paths,
)
from perdura.infra.diagnostics.bundle import (
    DiagnosticBundleError,
    build_diagnostic_bundle,
    build_failed_diagnostic_bundle,
    write_diagnostic_bundle,
)

CONTEXT_ID_OPTION = typer.Option(
    None,
    "--context-id",
    help="Context id to diagnose.",
)
OUTPUT_OPTION = typer.Option(
    None,
    "--output",
    help="Diagnosis ZIP output path.",
)
INCLUDE_DESCENDANTS_OPTION = typer.Option(
    False,
    "--include-descendants",
    help=(
        "Diagnose this Context and every descendant recorded in the Instance directory."
    ),
)


def _default_output_path(context_id: str | None) -> Path:
    if context_id is not None:
        return Path(f"perdura-diagnosis-{context_id}.zip")
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    return Path(f"perdura-diagnosis-{timestamp}.zip")


def _emit_error(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)


def run_diagnose(
    *,
    paths: PerduraPaths,
    context_id: str | None,
    output: Path | None,
    include_descendants: bool = False,
) -> int:
    resolved_output = output or _default_output_path(context_id)
    if include_descendants and context_id is None:
        _emit_error(
            {
                "context_id": context_id,
                "instance_dir": str(paths.instance_dir),
                "output": str(resolved_output),
                "error_code": "subtree_requires_context",
                "diagnostics_path": None,
                "reason": "Subtree diagnosis requires a root context_id.",
            }
        )
        return 1
    selected_paths = ensure_instance_dir(paths)
    try:
        bundle = build_diagnostic_bundle(
            store_root=selected_paths.instance_dir,
            context_id=context_id,
            include_descendants=include_descendants,
        )
        written_path = write_diagnostic_bundle(bundle, resolved_output)
    except DiagnosticBundleError as exc:
        diagnostics_path: str | None = None
        selected_error = exc
        if exc.diagnostics is not None:
            try:
                partial_bundle = build_failed_diagnostic_bundle(exc.diagnostics)
                partial_path = write_diagnostic_bundle(partial_bundle, resolved_output)
            except DiagnosticBundleError as write_exc:
                selected_error = write_exc
            else:
                diagnostics_path = str(partial_path)
        _emit_error(
            {
                "context_id": context_id,
                "instance_dir": str(selected_paths.instance_dir),
                "output": str(resolved_output),
                "error_code": selected_error.code.value,
                "diagnostics_path": diagnostics_path,
                "reason": str(selected_error),
            }
        )
        return 1
    except Exception as exc:
        _emit_error(
            {
                "context_id": context_id,
                "instance_dir": str(selected_paths.instance_dir),
                "output": str(resolved_output),
                "error_code": "unexpected_diagnosis_failure",
                "diagnostics_path": None,
                "reason": str(exc),
            }
        )
        return 1

    print(
        json.dumps({"output": str(written_path)}, ensure_ascii=False),
        file=protocol_stdout(),
    )
    return 0


def diagnose_command(
    context_id: str | None = CONTEXT_ID_OPTION,
    output: Path | None = OUTPUT_OPTION,
    include_descendants: bool = INCLUDE_DESCENDANTS_OPTION,
) -> int:
    """Write one versioned redacted diagnosis ZIP without network upload."""
    return run_diagnose(
        paths=resolve_perdura_paths(),
        context_id=context_id,
        output=output,
        include_descendants=include_descendants,
    )


__all__ = ["diagnose_command", "run_diagnose"]
