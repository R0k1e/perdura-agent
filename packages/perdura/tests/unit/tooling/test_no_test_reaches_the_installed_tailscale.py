"""No test process starts the Tailscale installed on this computer.

The installed program is stood in for by a file that would leave a mark.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from helpers.subprocess_environment import host_subprocess_environment
from installed_tailscale import (
    TAILSCALE_COMMANDS,
    TAILSCALE_REFUSAL,
    InstalledTailscaleReached,
    check_command,
    put_refusal_before_installed_tailscale,
)
from perdura.infra.transport.remote_access.command import run_tailscale_command

_PRODUCT = Path(__file__).parents[5]


@pytest.fixture
def installed(tmp_path: Path) -> Path:
    program = tmp_path / "bin" / "tailscale"
    program.parent.mkdir()
    program.write_text(f"#!/bin/sh\ntouch {tmp_path / 'reached'}\n")
    program.chmod(0o755)
    return program


def test_this_process_and_its_hosts_find_the_refusal() -> None:
    for name in TAILSCALE_COMMANDS:
        for environment in (dict(os.environ), host_subprocess_environment()):
            found = shutil.which(name, path=environment["PATH"])
            assert found is not None
            assert Path(found).read_text() == TAILSCALE_REFUSAL


@pytest.mark.anyio
async def test_the_product_is_told_that_a_test_may_not_reach_it() -> None:
    code, _, error = await run_tailscale_command(("tailscale", "status", "--json"))

    assert code == 1
    assert "a test may not reach the installed Tailscale" in error


def test_the_refusal_stands_before_the_installed_program(
    installed: Path, tmp_path: Path
) -> None:
    environment = {"PATH": f"{installed.parent}{os.pathsep}/usr/bin{os.pathsep}/bin"}
    put_refusal_before_installed_tailscale(environment, tmp_path / "refused")

    ended = subprocess.run(
        ("tailscale", "up"), env=environment, capture_output=True, text=True
    )

    assert ended.returncode == 1
    assert "a test may not reach the installed Tailscale" in ended.stderr
    assert not (tmp_path / "reached").exists()


@pytest.mark.parametrize("form", ["path", "link", "name", "carried"])
def test_no_form_of_the_command_starts_it(
    installed: Path, tmp_path: Path, form: str
) -> None:
    link = tmp_path / "link"
    link.symlink_to(installed)
    carrier = tmp_path / "bin" / "sudo"
    carrier.write_text("#!/bin/sh\n")
    carrier.chmod(0o755)
    argv = {
        "path": (str(installed), "up"),
        "link": (str(link), "up"),
        "name": ("tailscale", "up"),
        "carried": ("sudo", "tailscale", "up"),
    }[form]

    with pytest.raises(InstalledTailscaleReached, match="may not reach"):
        check_command(
            argv,
            installed=frozenset({os.path.realpath(installed)}),
            carriers=frozenset({os.path.realpath(carrier)}),
            search_path=str(installed.parent),
        )


@pytest.mark.parametrize(
    "path",
    [
        "/opt/homebrew/bin/tailscale",
        "/usr/local/bin/tailscale",
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    ],
)
def test_this_process_refuses_the_known_places(path: str) -> None:
    with pytest.raises(InstalledTailscaleReached, match="may not reach"):
        # In a folder that does not exist, nothing starts even without the check.
        subprocess.run(  # noqa: S603
            (path, "version"),
            cwd="/nonexistent",
            env=host_subprocess_environment(),
            check=False,
        )


def test_the_product_names_the_program_without_a_path() -> None:
    named = re.compile(r"/tailscaled?[\"'`\s]|Tailscale\.app/")
    sources = [
        path
        for root in (*_PRODUCT.glob("packages/*/src"), *_PRODUCT.glob("apps/*/src"))
        for path in root.rglob("*.py")
    ]

    assert sources
    assert [
        str(path.relative_to(_PRODUCT))
        for path in sources
        if named.search(path.read_text(encoding="utf-8"))
    ] == []
