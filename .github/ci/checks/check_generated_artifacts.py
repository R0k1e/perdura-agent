"""Fail when a generated artifact no longer matches the contracts it derives from.

The boundary OpenAPI document and the Remote SDK are produced from the contract
models, and the browser Locator surface from the installed Playwright. Nothing recomputes them on a contract change: both generators are run by
hand, and the only automated judgement lives in a CI job that runs on `main`
alone. Between those two facts, a contract change reaches `product` while the
document, the SDK and every client generated from them still describe the shape
the server stopped serving. That is not hypothetical -- the tree this check was
added to carried an OpenAPI document missing a whole schema and several fields.

Regeneration is idempotent, so this is safe to run repeatedly: an up-to-date tree
is left byte-identical, and a stale one is left holding the correct output rather
than only a complaint about it. The author commits the result.

Runnable directly, and invoked by the shared quality gate:
    ``uv run python .github/ci/checks/check_generated_artifacts.py``
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Annotated

    from tools.perdura_development.scripts.validation.local_launch_contract import (
        LaunchEffect,
        local_launch_effect,
    )

REPO_ROOT = Path(__file__).resolve().parents[3]
GENERATION_ROOT = Path("tools/perdura_development/scripts/generation")
GENERATORS = (
    GENERATION_ROOT / "generate_boundary_openapi.py",
    GENERATION_ROOT / "generate_remote_sdk.py",
    GENERATION_ROOT / "generate_browser_locator_surface.py",
    GENERATION_ROOT / "generate_settings_field_table.py",
)
# Written by the generators above, and by nothing else.
GENERATED_PATHS = (
    "schemas/openapi",
    "packages/perdura-sdk/src/perdura/sdk/_generated",
    "packages/perdura/src/perdura/plugins/builtin/browser/locator_surface_generated.py",
    "docs/architecture/settings-fields.md",
)
DASHBOARD_DERIVATIVE_PATH = "apps/dashboard-web/src/generated"
BUILTIN_DECLARATIONS_PATH = "packages/perdura/src/perdura/plugins/builtin_declarations"


def _run(
    arguments: tuple[str, ...],
) -> Annotated[
    subprocess.CompletedProcess[str],
    local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="Private callsites run git inventory/diff or fixed --no-sync source generators; no dependency synchronization or installer is selected.",
    ),
]:
    return subprocess.run(
        arguments,
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def main() -> int:
    for untracked_root, cause, expected in (
        (
            DASHBOARD_DERIVATIVE_PATH,
            "disposable Dashboard client is tracked context=generated "
            "TypeScript must be recreated by the fingerprinted Dashboard preparation",
            "remove every tracked path below the derivative root",
        ),
        (
            BUILTIN_DECLARATIONS_PATH,
            "digest-keyed Builtin declaration documents are tracked "
            "context=they are a build output of workspace-open, install, "
            "wheel and DMG and must match the current Builtin sources",
            "remove every tracked path below the declaration document root",
        ),
    ):
        tracked = _run(("git", "ls-files", "--", untracked_root))
        if tracked.returncode != 0:
            print(
                "[check_generated_artifacts] location="
                f"{untracked_root} cause=git inventory failed "
                f"context={tracked.stderr.strip()[-2000:]} "
                "expected=git inventory is readable",
                file=sys.stderr,
            )
            return 1
        if tracked.stdout.strip():
            print(
                "[check_generated_artifacts] location="
                f"{untracked_root} cause={cause} expected={expected}",
                file=sys.stderr,
            )
            print(tracked.stdout, end="", file=sys.stderr)
            return 1

    for generator in GENERATORS:
        completed = _run(("uv", "run", "--no-sync", "python", str(generator)))
        if completed.returncode != 0:
            print(
                f"[check_generated_artifacts] location={generator} "
                f"cause=generator failed context={completed.stderr.strip()[-2000:]} "
                "expected=the generator runs against the current contracts",
                file=sys.stderr,
            )
            return 1

    diff = _run(("git", "diff", "--exit-code", "--", *GENERATED_PATHS))
    if diff.returncode != 0:
        print(diff.stdout, end="")
        print(
            "[check_generated_artifacts] location="
            f"{', '.join(GENERATED_PATHS)} "
            "cause=generated artifacts did not match the contracts they derive "
            "from context=they have been regenerated above "
            "expected=commit the regenerated result",
            file=sys.stderr,
        )
        return 1

    print("[check_generated_artifacts] OK: generated artifacts match the contracts.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
