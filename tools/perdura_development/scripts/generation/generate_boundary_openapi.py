"""Generate deterministic OpenAPI documents for every HTTP plane."""

from __future__ import annotations

import argparse
from pathlib import Path

from perdura.api.http.app import plane_openapi_document
from perdura.api.http.router_catalog import HttpPlane

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
OUTPUT_DIRECTORY = REPOSITORY_ROOT / "schemas" / "openapi"
OUTPUT_NAMES = {
    HttpPlane.PUBLIC: "public-v1.json",
    HttpPlane.DASHBOARD: "ui-v1.json",
    HttpPlane.INGRESS: "ingress-v1.json",
    HttpPlane.BRIDGE: "bridge-v1.json",
    HttpPlane.HOST: "host-v1.json",
}


def _document(plane: HttpPlane) -> str:
    return plane_openapi_document(plane)


def _generate(*, check: bool) -> tuple[Path, ...]:
    stale: list[Path] = []
    OUTPUT_DIRECTORY.mkdir(parents=True, exist_ok=True)
    for plane, output_name in OUTPUT_NAMES.items():
        output_path = OUTPUT_DIRECTORY / output_name
        expected = _document(plane)
        current = (
            output_path.read_text(encoding="utf-8") if output_path.exists() else None
        )
        if current == expected:
            continue
        if check:
            stale.append(output_path)
            continue
        output_path.write_text(expected, encoding="utf-8")
    return tuple(stale)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    arguments = parser.parse_args()
    stale = _generate(check=arguments.check)
    if not stale:
        return 0
    rendered = ", ".join(path.relative_to(REPOSITORY_ROOT).as_posix() for path in stale)
    raise SystemExit(f"OpenAPI documents are stale: {rendered}")


if __name__ == "__main__":
    raise SystemExit(main())
