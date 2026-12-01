#!/usr/bin/env python3
"""Verify the Dashboard package through its real HTTP boundary."""

from __future__ import annotations

from typing import Annotated

import httpx
import typer
from perdura.infra.diagnostics.dashboard_http_surface import (
    verify_dashboard_http_surface,
)


def main(
    base_url: Annotated[
        str,
        typer.Option(help="Origin of a running packaged Perdura HTTP server."),
    ],
) -> None:
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        result = verify_dashboard_http_surface(client=client, base_url=base_url)
    typer.echo(
        f"Dashboard HTTP surface verified: {len(result.fetched_paths)} resources"
    )


if __name__ == "__main__":
    typer.run(main)
