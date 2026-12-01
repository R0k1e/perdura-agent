"""Controlled package fixtures a sandboxed package manager installs from.

A local HTTP server serves a directory as an apt (or Homebrew bottle)
repository, and the builders write a minimal Debian package and the apt index
that names it. Nothing here reaches the internet: a Task reaches the server
only through the endpoint grants its test states.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import socket
import tarfile
from pathlib import Path

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


def controlled_package_host_address() -> str:
    """The Host's own non-loopback address, which a Task reaches by its grant."""

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        return str(probe.getsockname()[0])
    finally:
        probe.close()


class ControlledPackageServer:
    """Serve one directory over HTTP/1.1, optionally redirecting one suffix."""

    def __init__(
        self,
        root: Path,
        *,
        redirect_port: int | None = None,
        redirect_suffix: str = "Packages",
        bind_host: str | None = None,
        redirect_host: str | None = None,
    ) -> None:
        self._root = root
        self._redirect_port = redirect_port
        self._redirect_suffix = redirect_suffix
        self._server: asyncio.AbstractServer | None = None
        self.host = bind_host or controlled_package_host_address()
        self._redirect_host = redirect_host or self.host
        self.port = 0
        self.requests: list[str] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, self.host, 0)
        sockets = self._server.sockets
        if sockets is None or len(sockets) != 1:
            raise RuntimeError("controlled package server exposed no socket")
        self.port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        await self._server.wait_closed()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        request = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        path = request.split(b" ", 2)[1].decode("ascii")
        self.requests.append(path)
        if path.endswith(self._redirect_suffix) and self._redirect_port is not None:
            location = f"http://{self._redirect_host}:{self._redirect_port}{path}"
            response = (
                "HTTP/1.1 302 Found\r\n"
                f"Location: {location}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
        else:
            candidate = self._root / path.lstrip("/")
            if candidate.is_file():
                body = candidate.read_bytes()
                response = (
                    f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii") + body
            else:
                response = b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        writer.write(response)
        await writer.drain()
        writer.close()
        await writer.wait_closed()


def build_controlled_deb(root: Path, package: str) -> Path:
    """Write `<package>.deb`, which installs `/usr/bin/<package>` printing `installed`."""

    package_root = root / f"{package}-tree"
    control = package_root / "DEBIAN" / "control"
    executable = package_root / "usr" / "bin" / package
    control.parent.mkdir(parents=True)
    executable.parent.mkdir(parents=True)
    control.write_text(
        f"Package: {package}\nVersion: 1.0\nArchitecture: all\n"
        "Maintainer: Perdura Tests <tests@example.invalid>\nDescription: controlled apt proof\n",
        encoding="utf-8",
    )
    executable.write_text("#!/bin/sh\nprintf installed\n", encoding="utf-8")
    executable.chmod(0o755)
    deb = root / f"{package}.deb"
    control_archive = io.BytesIO()
    with tarfile.open(
        fileobj=control_archive, mode="w:gz", format=tarfile.USTAR_FORMAT
    ) as archive:
        archive.add(control, arcname="./control")
    data_archive = io.BytesIO()
    with tarfile.open(
        fileobj=data_archive, mode="w:gz", format=tarfile.USTAR_FORMAT
    ) as archive:
        archive.add(package_root / "usr", arcname="./usr")
    members = (
        ("debian-binary", b"2.0\n"),
        ("control.tar.gz", control_archive.getvalue()),
        ("data.tar.gz", data_archive.getvalue()),
    )
    body = bytearray(b"!<arch>\n")
    for name, payload in members:
        header = (
            f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{0o100644:<8o}{len(payload):<10}`\n"
        ).encode("ascii")
        body.extend(header)
        body.extend(payload)
        if len(payload) % 2:
            body.extend(b"\n")
    deb.write_bytes(body)
    return deb


def build_controlled_apt_repository(
    root: Path, package: str = "perdura-apt-proof"
) -> None:
    """Write a flat apt repository at `root` whose index names one package."""

    deb = build_controlled_deb(root, package)
    body = deb.read_bytes()
    (root / "Packages").write_text(
        f"Package: {package}\nVersion: 1.0\nArchitecture: all\n"
        f"Filename: {deb.name}\nSize: {len(body)}\n"
        f"SHA256: {hashlib.sha256(body).hexdigest()}\n"
        "Description: controlled apt proof\n",
        encoding="utf-8",
    )


def require_ordinary_credential_traversal(root: Path) -> None:
    """Make the gate-owned fixture ancestry traversable before sandbox startup."""

    for fixture_root in (root.parent.parent, root.parent, root):
        fixture_root.chmod(fixture_root.stat().st_mode | 0o111)
        if fixture_root.stat().st_mode & 0o111 != 0o111:
            raise AssertionError(
                "controlled package fixture root must be traversable by ordinary "
                f"credential; path={fixture_root} mode={fixture_root.stat().st_mode:o}"
            )


__all__ = [
    "ControlledPackageServer",
    "build_controlled_apt_repository",
    "build_controlled_deb",
    "controlled_package_host_address",
    "require_ordinary_credential_traversal",
]
