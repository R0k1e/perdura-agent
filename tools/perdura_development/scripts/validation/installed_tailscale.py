"""Keep every test process away from the Tailscale installed on this computer.

It would open the computer to the internet, or change what its owner chose. The
rule is that of the isolated home: a test is unable to reach it.

Two parts do this. A `tailscale` that refuses stands before the installed one on
PATH, for this process and every process that inherits its environment, a Host
and its process broker included. And this process refuses to start the installed
program itself, whatever path names it, or through the installed `sudo` or
`brew`. A Host in a process of its own has only the first part, which is enough
while the product names the program without a path; a test holds it to that.
"""

from __future__ import annotations

import functools
import os
import subprocess
from collections.abc import Mapping, MutableMapping, Sequence
from pathlib import Path

# By name: a test may replace `shutil.which`, and the guard must not see that.
from shutil import which

TAILSCALE_COMMANDS = ("tailscale", "tailscaled")
TAILSCALE_REFUSAL = """#!/bin/sh
echo "a test may not reach the installed Tailscale: $0 $*" >&2
exit 1
"""
_CARRIERS = ("sudo", "brew")
_KNOWN_LOCATIONS = (
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/opt/homebrew/bin/tailscale",
    "/opt/homebrew/bin/tailscaled",
    "/usr/bin/tailscale",
    "/usr/local/bin/tailscale",
    "/usr/local/bin/tailscaled",
    "/usr/sbin/tailscaled",
)


class InstalledTailscaleReached(AssertionError):
    """A test tried to start the installed Tailscale."""


def _is_refusal(path: str) -> bool:
    try:
        with open(path, "rb") as file:
            return file.read(len(TAILSCALE_REFUSAL) + 1) == TAILSCALE_REFUSAL.encode()
    except OSError:
        return False


def _installed(name: str, search_path: str) -> list[str]:
    """Every file called ``name`` on ``search_path`` that is not a refusal."""

    found = (which(name, path=folder) for folder in search_path.split(os.pathsep))
    return [path for path in found if path is not None and not _is_refusal(path)]


def put_refusal_before_installed_tailscale(
    environment: MutableMapping[str, str], folder: Path
) -> None:
    """Make ``folder`` hold the refusing commands and stand first on PATH."""

    folder.mkdir(parents=True)
    for name in TAILSCALE_COMMANDS:
        command = folder / name
        command.write_text(TAILSCALE_REFUSAL)
        command.chmod(0o755)
    environment["PATH"] = os.pathsep.join(
        (str(folder), environment.get("PATH") or os.defpath)
    )


def check_command(
    argv: Sequence[str],
    *,
    installed: frozenset[str],
    carriers: frozenset[str],
    search_path: str,
) -> None:
    """Raise when ``argv`` would start one of the ``installed`` programs."""

    if not argv:
        return
    program = which(argv[0], path=search_path) or argv[0]
    named = {os.path.realpath(word) for word in (program, *argv) if os.path.isabs(word)}
    carried = os.path.realpath(program) in carriers and any(
        os.path.basename(word) in TAILSCALE_COMMANDS for word in argv[1:]
    )
    if carried or named & installed:
        raise InstalledTailscaleReached(
            f"a test may not reach the installed Tailscale: {' '.join(argv)}"
        )


def refuse_to_start_installed_tailscale(environment: Mapping[str, str]) -> None:
    """Check every program this process starts from now on."""

    search_path = environment.get("PATH", "")
    installed = frozenset(
        os.path.realpath(path)
        for path in (
            *_KNOWN_LOCATIONS,
            *(p for name in TAILSCALE_COMMANDS for p in _installed(name, search_path)),
        )
    )
    carriers = frozenset(
        os.path.realpath(path)
        for name in _CARRIERS
        for path in _installed(name, search_path)
    )
    start = subprocess.Popen.__init__

    @functools.wraps(start)
    def checked(self, args, *rest, **options):
        words = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
        if options.get("shell"):
            words = os.fsdecode(words[0]).split()
        env = options.get("env")
        check_command(
            [os.fsdecode(word) for word in words],
            installed=installed,
            carriers=carriers,
            search_path=(os.environ if env is None else env).get("PATH", os.defpath),
        )
        return start(self, args, *rest, **options)

    type.__setattr__(subprocess.Popen, "__init__", checked)
